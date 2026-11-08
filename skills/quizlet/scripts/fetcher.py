"""HTTP access to quizlet.com.

Quizlet sits behind Cloudflare, which fingerprints the TLS handshake: a plain
``requests`` call gets a captcha challenge no matter what headers it sends.
``curl_cffi`` reproduces Chrome's handshake, which gets through.

The impersonation is all-or-nothing: curl_cffi ships Chrome's own header set to
match the handshake it forges, and overriding the User-Agent desyncs the two,
which Cloudflare rejects just as fast as a plain ``requests`` call. So nothing
here sets identifying headers. Quizlet also rate-limits bursts with a transient
403, so requests are retried with backoff.

Every failure (HTTP status, network error, unexpected payload, missing
curl_cffi) surfaces as ``FetchError``, so callers need one ``except``.
"""

from __future__ import annotations

import random
import re
import time
from typing import Any
from urllib.parse import quote

try:
    from curl_cffi import requests
except ImportError:  # reported by Fetcher() as a FetchError, not a traceback
    requests = None

IMPERSONATE = "chrome"
WEBAPI_URL = "https://quizlet.com/webapi/3.4/studiable-item-documents"
RETRYABLE = (403, 429, 500, 502, 503, 504)

# Exit code every CLI script uses when curl_cffi is missing.
EXIT_NO_CURL_CFFI = 3

# Matches https://quizlet.com/<locale>/<id>/<slug>, the same without a locale,
# and a bare set id.
_SET_ID_RE = re.compile(
    r"quizlet\.com/(?:[a-z]{2}(?:-[a-z]{2})?/)?(\d+)", re.IGNORECASE
)


class FetchError(Exception):
    """A request to Quizlet failed.

    ``status`` is the HTTP status, or None for network and payload errors.
    ``blocked`` is True when the refusal came from Cloudflare (an HTML page)
    rather than from Quizlet itself (a JSON error body): throttling or a
    fingerprint rejection, not a private set.
    ``missing_dependency`` is True when curl_cffi is not installed.
    """

    def __init__(
        self,
        message: str,
        status: int | None = None,
        *,
        blocked: bool = False,
        missing_dependency: bool = False,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.blocked = blocked
        self.missing_dependency = missing_dependency


def describe(exc: FetchError, what: str = "request") -> str:
    """One-line diagnosis for stderr; the wording matches the SKILL.md branches."""
    if exc.missing_dependency:
        return str(exc)
    if exc.status == 404:
        return f"{what} does not exist"
    if exc.status in (403, 429) and exc.blocked:
        return (
            f"{what} blocked by Cloudflare (HTTP {exc.status}, rate limit or "
            "fingerprint); wait a few minutes and retry"
        )
    if exc.status == 403:
        return f"{what} is private or login-walled"
    return str(exc)


def exit_code(exc: FetchError) -> int:
    """CLI exit code for a FetchError: 3 for a missing curl_cffi, else 1."""
    return EXIT_NO_CURL_CFFI if exc.missing_dependency else 1


def parse_set_id(url_or_id: str) -> int:
    """Extract the numeric set id from a Quizlet URL (or accept a bare id)."""
    text = url_or_id.strip()
    if text.isdigit():
        return int(text)
    match = _SET_ID_RE.search(text)
    if match is None:
        raise ValueError(f"could not find a Quizlet set id in {url_or_id!r}")
    return int(match.group(1))


def set_url(set_id: int) -> str:
    """Canonical set URL; Quizlet redirects to the real slug on its own."""
    return f"https://quizlet.com/{set_id}/x/"


def first_response(response: Any) -> dict[str, Any]:
    """The ``responses[0]`` object every webapi/3.4 endpoint wraps its data in."""
    try:
        payload = response.json()["responses"][0]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise FetchError(f"unexpected webapi response ({type(exc).__name__})") from None
    if not isinstance(payload, dict):
        raise FetchError("unexpected webapi response (not an object)")
    return payload


class Fetcher:
    """A Chrome-impersonating session with retry/backoff built in."""

    def __init__(
        self,
        *,
        retries: int = 4,
        timeout: int = 45,
        delay: float = 0.0,
        impersonate: str = IMPERSONATE,
    ) -> None:
        if requests is None:
            raise FetchError(
                "the curl_cffi Python package is not installed for this interpreter",
                missing_dependency=True,
            )
        if retries < 1:
            raise ValueError("retries must be at least 1")
        self.retries = retries
        self.timeout = timeout
        self.delay = delay
        self.impersonate = impersonate
        self._session = requests.Session()
        # Card count the webapi reported on the last get_studiable_items call.
        self.last_total: int | None = None

    def get(self, url: str, **kwargs: Any) -> Any:
        """GET ``url``, retrying the throttling responses Quizlet hands out."""
        calls = 0
        for attempt in range(self.retries):
            if attempt or self.delay:
                # Jittered backoff: Cloudflare's 403s clear after a short wait.
                time.sleep(self.delay + (2**attempt - 1) * random.uniform(0.5, 1.5))
            try:
                response = self._session.get(
                    url,
                    impersonate=self.impersonate,
                    timeout=self.timeout,
                    **kwargs,
                )
            except OSError as exc:  # curl_cffi's errors all subclass OSError
                raise FetchError(f"network error ({type(exc).__name__})") from None
            calls += 1
            if response.status_code == 200:
                return response
            # A non-retryable status is the real answer (404 = no such set);
            # report it rather than a stale 403 from an earlier attempt.
            if response.status_code not in RETRYABLE:
                break
        content_type = (response.headers.get("content-type") or "").lower()
        raise FetchError(
            f"GET {url} failed with HTTP {response.status_code} "
            f"after {calls} request(s)",
            status=response.status_code,
            # Quizlet's own errors are JSON; Cloudflare's are HTML pages.
            blocked="json" not in content_type,
        )

    def get_set_page(self, set_id: int) -> str:
        return self.get(set_url(set_id)).text

    def get_studiable_items(
        self, set_id: int, *, per_page: int = 500
    ) -> list[dict[str, Any]]:
        """Page through Quizlet's internal API for a set's cards.

        Sets ``self.last_total`` to the card count the API reports, so callers
        can tell a complete set from a truncated one.
        """
        items: list[dict[str, Any]] = []
        page, token = 1, None
        self.last_total = None
        while True:
            query = (
                f"filters{quote('[studiableContainerId]')}={set_id}"
                f"&filters{quote('[studiableContainerType]')}=1"
                f"&perPage={per_page}&page={page}"
            )
            if token:
                # Every page past the first needs the token the previous
                # response handed back; it is regenerated on each request.
                query += f"&pagingToken={quote(token)}"
            payload = first_response(self.get(f"{WEBAPI_URL}?{query}"))
            items.extend((payload.get("models") or {}).get("studiableItem") or [])
            paging = payload.get("paging") or {}
            token = paging.get("token")
            total = paging.get("total")
            if total is not None:
                self.last_total = total
            if not token or total is None or len(items) >= total:
                return items
            page += 1
