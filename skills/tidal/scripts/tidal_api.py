#!/usr/bin/env python3
"""Core HTTP, authentication, reference parsing, and data normalisation for TIDAL.

Standard library only. Supports three progressive authentication tiers across
TIDAL's two API surfaces:
  1. Tier 0 (`public-v1`): unauthenticated public reads on `api.tidal.com/v1`
     using TIDAL's public web client token (`x-tidal-token`), plus `oembed.tidal.com`.
  2. Tier 1 (`app-openapi-v2`): OAuth2 `client_credentials` (`TIDAL_CLIENT_ID` and
     `TIDAL_CLIENT_SECRET`) against `openapi.tidal.com/v2` (JSON:API) for catalogue
     search, autocomplete suggestions, synced lyrics, ISRC/UPC lookup, and `@handle`
     or owner-based public user profile resolution.
  3. Tier 2 (`user-oauth`): OAuth2 user bearer token (`TIDAL_ACCESS_TOKEN`, with
     optional in-memory renewal from `TIDAL_REFRESH_TOKEN`) for `me`, saved
     collections, personal mixes, private playlists, and optional user-confirmed
     playlist or collection mutations.

Configuration comes strictly from explicit arguments and process environment
variables; this module never reads `.env` files on disk and never echoes secrets.
"""
from __future__ import annotations

import base64
import dataclasses
import datetime as dt
import hashlib
import html
import html.parser
import http.client
import json
import os
import random
import re
import secrets
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


USER_AGENT = "Hermes-TIDAL-Skill/0.1"
API_V1 = "https://api.tidal.com/v1"
API_V2 = "https://api.tidal.com/v2"
OPENAPI_V2 = "https://openapi.tidal.com/v2"
OAUTH_TOKEN_URL = "https://auth.tidal.com/v1/oauth2/token"
OAUTH_AUTHORIZE_URL = "https://login.tidal.com/authorize"
OEMBED_URL = "https://oembed.tidal.com/"
RESOURCES_BASE = "https://resources.tidal.com/images"
SHARE_BASE = "https://tidal.com/browse"
JSONAPI_MIME = "application/vnd.api+json"

# Public client identifier shipped in tidal.com's web bundle for logged-out reads.
# Overridable via $TIDAL_WEB_TOKEN if TIDAL rotates the web bundle token.
DEFAULT_WEB_TOKEN = "49YxDN9a2aFV6RTG"

MAX_RESPONSE_BYTES = 15 * 1024 * 1024

_ALLOWED_HOSTS = frozenset({
    "api.tidal.com",
    "openapi.tidal.com",
    "auth.tidal.com",
    "login.tidal.com",
    "oembed.tidal.com",
    "resources.tidal.com",
    "tidal.com",
    "www.tidal.com",
    "listen.tidal.com",
    "embed.tidal.com",
})

_TIDAL_WEB_HOSTS = frozenset({
    "tidal.com",
    "www.tidal.com",
    "listen.tidal.com",
    "embed.tidal.com",
})

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.I,
)
_MIX_ID_RE = re.compile(r"^[0-9a-zA-Z_-]{12,48}$")
_HANDLE_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_ISRC_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{3}\d{7}$", re.I)
_UPC_RE = re.compile(r"^\d{8,14}$")
_OFFSET_RE = re.compile(r"^(?:UTC|GMT)?\s*([+-])(\d{1,2}?)(?::?(\d{2}))?$", re.I)
_ISO_DUR_RE = re.compile(
    r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?$",
    re.I,
)
_WIMPLINK_RE = re.compile(
    r"\[wimpLink\s+([A-Za-z]+Id)=\"([^\"]+)\"\](.*?)\[/wimpLink\]",
    re.I | re.S,
)

DEFAULT_PKCE_SCOPES = (
    "user.read",
    "collection.read",
    "playlists.read",
    "recommendations.read",
    "search.read",
)
WRITE_PKCE_SCOPES = (
    "playlists.write",
    "collection.write",
)


# ---------------------------------------------------------------------------
# Exceptions (mapped to CLI exit codes: TidalError -> 1, ConfigError -> 2)
# ---------------------------------------------------------------------------


class TidalError(Exception):
    """Raised when a network request fails, returns an API error, or 404s (exit 1)."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class ConfigError(Exception):
    """Raised on missing credentials for a tier or invalid CLI input (exit 2)."""


class RefError(ConfigError):
    """Raised when a TIDAL URL, URN, handle, or ID cannot be parsed or mismatches."""


@dataclasses.dataclass(frozen=True)
class ParsedRef:
    """A normalised TIDAL resource reference extracted from a URL, TRN, or bare token.

    `kind` is one of: `"track"`, `"album"`, `"artist"`, `"playlist"`, `"mix"`,
    `"video"`, `"user"`, or `"handle"`. `value` holds the canonical ID, UUID,
    `"me"`, or handle string (without a leading `@`).
    """

    kind: str
    value: str


# ---------------------------------------------------------------------------
# Timezone, timestamp, and duration utilities
# ---------------------------------------------------------------------------


def resolve_tz(tz_name: str | None, env_tz: str | None = None) -> dt.tzinfo | None:
    """Resolve display timezone from `--tz` or `$TIDAL_TZ`, or `None` for OS local time."""
    raw = tz_name if tz_name is not None else (env_tz if env_tz is not None else os.environ.get("TIDAL_TZ", ""))
    name = raw.strip()
    if not name:
        return None
    if name.upper() in ("UTC", "GMT", "Z"):
        return dt.timezone.utc
    m = _OFFSET_RE.match(name)
    if m:
        sign = -1 if m.group(1) == "-" else 1
        hours = int(m.group(2))
        minutes = int(m.group(3) or 0)
        if hours < 24 and minutes < 60:
            return dt.timezone(sign * dt.timedelta(hours=hours, minutes=minutes))
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        print(
            f"Warning: timezone {name!r} not found; using system local time instead. "
            "IANA names need a timezone database (on Windows, the `tzdata` Python package); "
            "a fixed offset such as -05:00 always works.",
            file=sys.stderr,
        )
        return None


def format_timestamp(
    raw: str | int | float | None,
    target_tz: dt.tzinfo | None = None,
) -> tuple[str | None, str | None]:
    """Convert a TIDAL UTC timestamp into `(local_iso, human_display)`.

    Accepts ISO-8601 strings (`2026-11-16T19:09:13.123+0000` or `...Z`),
    millisecond epochs, or `YYYY-MM-DD` date strings (returned unchanged).
    """
    if raw is None or raw == "":
        return None, None
    if isinstance(raw, (int, float)):
        sec = raw / 1000.0 if raw > 1e11 else float(raw)
        aware = dt.datetime.fromtimestamp(sec, tz=dt.timezone.utc).astimezone(target_tz)
        return aware.isoformat(), aware.strftime("%a %d %b %Y, %H:%M %Z")

    s = str(raw).strip()
    if not s:
        return None, None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return s, s

    norm = s
    if norm.endswith("Z"):
        norm = norm[:-1] + "+00:00"
    elif re.search(r"[+-]\d{4}$", norm):
        norm = norm[:-2] + ":" + norm[-2:]
    try:
        parsed = dt.datetime.fromisoformat(norm)
    except ValueError:
        return s, s
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    local_dt = parsed.astimezone(target_tz)
    return local_dt.isoformat(), local_dt.strftime("%a %d %b %Y, %H:%M %Z")


def parse_duration_seconds(val: int | float | str | None) -> int | None:
    """Convert integer seconds or an OpenAPI v2 ISO-8601 duration (`PT3M28S`) to seconds."""
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        return max(0, int(round(val)))
    s = str(val).strip()
    if s.isdigit():
        return int(s)
    m = _ISO_DUR_RE.match(s)
    if not m:
        return None
    days = int(m.group(1) or 0)
    hours = int(m.group(2) or 0)
    minutes = int(m.group(3) or 0)
    seconds = float(m.group(4) or 0.0)
    return int(round(days * 86400 + hours * 3600 + minutes * 60 + seconds))


def fmt_duration(seconds: int | None) -> str | None:
    """Format seconds as `M:SS` or `H:MM:SS`."""
    if seconds is None:
        return None
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


# ---------------------------------------------------------------------------
# HTML and WiMP markup cleaning (`[wimpLink artistId="..."]Name[/wimpLink]`)
# ---------------------------------------------------------------------------


class _HTMLTextExtractor(html.parser.HTMLParser):
    """Safe stdlib HTML-to-text converter that handles `>` inside attributes."""

    _BLOCK_TAGS = frozenset({"br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t == "br":
            self._parts.append("\n")
        elif t == "li":
            self._parts.append("\n- ")

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in self._BLOCK_TAGS and tag.lower() != "br":
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        self._parts.append(data)

    def get_text(self) -> str:
        raw = "".join(self._parts)
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in raw.splitlines()]
        return "\n".join(ln for ln in lines if ln).strip()


def strip_html(raw_html: str | None) -> str:
    """Convert HTML snippets into clean plain text using `html.parser`."""
    if not raw_html:
        return ""
    text = raw_html
    if "<" not in text and "&lt;" in text:
        text = html.unescape(text)
    parser = _HTMLTextExtractor()
    parser.feed(text)
    parser.close()
    return parser.get_text()


def clean_tidal_text(raw: str | None) -> tuple[str, list[dict[str, str]]]:
    """Strip TIDAL `[wimpLink ...]` tags and HTML from biographies and reviews.

    `wimpLink` is TIDAL's legacy inline cross-reference tag inherited from WiMP
    (for example `[wimpLink albumId="240189283"]Renaissance[/wimpLink]`). Returns
    `(clean_plain_text, extracted_links)`, where each link entry carries
    `{"kind": "artist"|"album"|"track", "id": "...", "label": "..."}`.
    """
    if not raw:
        return "", []
    links: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    kind_map = {
        "artistid": "artist",
        "albumid": "album",
        "trackid": "track",
        "videoid": "video",
        "playlistuuid": "playlist",
    }

    def _replace(match: re.Match[str]) -> str:
        attr = match.group(1).lower()
        target_id = match.group(2).strip()
        label = strip_html(match.group(3))
        kind = kind_map.get(attr, attr)
        key = (kind, target_id)
        if target_id and key not in seen:
            seen.add(key)
            links.append({"kind": kind, "id": target_id, "label": label})
        return label

    without_wimp = _WIMPLINK_RE.sub(_replace, raw)
    # Catch any unclosed or self-closing wimpLink remnants gracefully.
    without_wimp = re.sub(r"\[/?wimpLink[^\]]*\]", "", without_wimp, flags=re.I)
    return strip_html(without_wimp), links


# ---------------------------------------------------------------------------
# Image URL helper
# ---------------------------------------------------------------------------


def image_url(image_id: str | None, size: str = "1280x1280") -> str | None:
    """Build a direct `resources.tidal.com` JPEG URL from a TIDAL image UUID."""
    if not image_id:
        return None
    s = str(image_id).strip()
    if not s:
        return None
    if s.startswith(("http://", "https://")):
        return s
    path = s.replace("-", "/")
    suffix = "origin.jpg" if size == "origin" else f"{size}.jpg"
    return f"{RESOURCES_BASE}/{path}/{suffix}"


# ---------------------------------------------------------------------------
# Reference and URL parsing
# ---------------------------------------------------------------------------

_SEGMENT_KINDS = {
    "track": "track",
    "tracks": "track",
    "album": "album",
    "albums": "album",
    "artist": "artist",
    "artists": "artist",
    "playlist": "playlist",
    "playlists": "playlist",
    "mix": "mix",
    "mixes": "mix",
    "video": "video",
    "videos": "video",
    "user": "user",
    "users": "user",
    "profile": "user",
    "profiles": "user",
}

_KIND_COMMANDS = {
    "track": "track",
    "album": "album",
    "artist": "artist",
    "playlist": "playlist",
    "mix": "mix",
    "video": "video",
    "user": "user",
    "handle": "user or artist",
}


def parse_ref(raw: str, default_kind: str | None = None) -> ParsedRef:
    """Parse a TIDAL URL, `tidal://` URI, `trn:` identifier, `@handle`, UUID, or ID."""
    ref = (raw or "").strip()
    if not ref:
        raise RefError("empty TIDAL reference")

    # 1. Special literal `me` for user endpoints
    if ref.lower() == "me" and default_kind in (None, "user"):
        return ParsedRef("user", "me")

    # 2. `trn:<kind>:<id>` (TIDAL Resource Name used in v2 collection responses)
    if ref.lower().startswith("trn:"):
        parts = ref.split(":")
        if len(parts) == 3 and parts[1].lower() in _SEGMENT_KINDS and parts[2]:
            return _validate_parsed(_SEGMENT_KINDS[parts[1].lower()], parts[2], ref)
        raise RefError(f"invalid TIDAL resource name: {ref!r}")

    # 3. `tidal://<kind>/<id>` deep link
    if ref.lower().startswith("tidal://"):
        rest = ref[8:].strip("/")
        segs = [p for p in rest.split("/") if p and p != "browse"]
        if len(segs) >= 2 and segs[0].lower() in _SEGMENT_KINDS:
            return _validate_parsed(_SEGMENT_KINDS[segs[0].lower()], segs[1], ref)
        raise RefError(f"unrecognised tidal:// link: {ref!r}")

    # 4. Full or schemeless TIDAL web URLs
    if "://" in ref or ref.lower().startswith(("tidal.com/", "www.tidal.com/", "listen.tidal.com/", "embed.tidal.com/")):
        full = ref if "://" in ref else f"https://{ref}"
        split = urllib.parse.urlsplit(full)
        host = (split.hostname or "").lower()
        if host not in _TIDAL_WEB_HOSTS:
            raise RefError(f"not a TIDAL URL ({host or 'missing host'}): expected tidal.com")
        segs = [urllib.parse.unquote(p) for p in split.path.split("/") if p]
        # Strip leading `/browse` or `/view/pages` chrome and trailing `/u` mobile share marker
        if segs and segs[0].lower() == "browse":
            segs = segs[1:]
        if len(segs) >= 2 and segs[-1].lower() == "u":
            segs = segs[:-1]
        if not segs:
            raise RefError(f"TIDAL URL contains no resource path: {ref!r}")

        # `https://tidal.com/@handle`
        if segs[0].startswith("@") and len(segs[0]) > 1:
            handle = segs[0][1:]
            if not _HANDLE_RE.fullmatch(handle):
                raise RefError(f"invalid handle in URL: {segs[0]!r}")
            if default_kind in ("artist", "user"):
                return ParsedRef(default_kind, f"@{handle}")
            return ParsedRef("handle", handle)

        # Nested `/album/<album-id>/track/<track-id>` links on listen.tidal.com:
        # walk pairs from the right so the leaf resource (`track`) wins.
        pairs: list[tuple[str, str]] = []
        i = 0
        while i + 1 < len(segs):
            k = _SEGMENT_KINDS.get(segs[i].lower())
            if k:
                pairs.append((k, segs[i + 1]))
                i += 2
            else:
                i += 1
        if pairs:
            leaf_kind, leaf_val = pairs[-1]
            return _validate_parsed(leaf_kind, leaf_val, ref)
        raise RefError(f"could not extract a TIDAL resource from URL: {ref!r}")

    # 5. Bare `@handle`
    if ref.startswith("@") and len(ref) > 1:
        handle = ref[1:]
        if not _HANDLE_RE.fullmatch(handle):
            raise RefError(f"invalid TIDAL handle: {ref!r}")
        if default_kind in ("artist", "user"):
            return ParsedRef(default_kind, f"@{handle}")
        return ParsedRef("handle", handle)

    # 6. Bare UUID -> playlist
    if _UUID_RE.fullmatch(ref):
        return ParsedRef("playlist", ref.lower())

    # 7. Bare numeric ID
    if ref.isdigit():
        if default_kind in ("track", "album", "artist", "video", "user"):
            return ParsedRef(default_kind, ref)
        raise RefError(
            f"bare numeric ID {ref} is ambiguous without a resource type; "
            "pass a full tidal.com URL or run track/album/artist/video/user explicitly"
        )

    # 8. Bare mix ID (alphanumeric/hex token such as `0017159e6a1f34ae3d981792d72ecf`)
    if default_kind == "mix" and _MIX_ID_RE.fullmatch(ref):
        return ParsedRef("mix", ref)

    # 9. Bare handle passed explicitly to `user`
    if default_kind == "user" and _HANDLE_RE.fullmatch(ref):
        return ParsedRef("user", f"@{ref}")

    raise RefError(f"unrecognised TIDAL reference: {ref!r}")


def _validate_parsed(kind: str, val: str, raw: str) -> ParsedRef:
    val = val.strip()
    if kind == "playlist":
        if not _UUID_RE.fullmatch(val):
            raise RefError(f"expected a playlist UUID in {raw!r}, got {val!r}")
        return ParsedRef("playlist", val.lower())
    if kind in ("track", "album", "artist", "video", "user"):
        if kind in ("artist", "user") and val.startswith("@") and _HANDLE_RE.fullmatch(val[1:]):
            return ParsedRef(kind, val)
        if not val.isdigit():
            raise RefError(f"expected a numeric {kind} ID in {raw!r}, got {val!r}")
        return ParsedRef(kind, val)
    if kind == "mix":
        if not _MIX_ID_RE.fullmatch(val):
            raise RefError(f"expected a mix ID in {raw!r}, got {val!r}")
        return ParsedRef("mix", val)
    return ParsedRef(kind, val)


def expect_ref(raw: str, expected_kind: str) -> str:
    """Parse `raw` and ensure it matches `expected_kind`, giving a helpful redirect error."""
    parsed = parse_ref(raw, default_kind=expected_kind)
    if parsed.kind == "handle" and expected_kind in ("artist", "user"):
        return f"@{parsed.value}"
    if parsed.kind != expected_kind:
        cmd = _KIND_COMMANDS.get(parsed.kind, parsed.kind)
        art = "an" if parsed.kind[:1].lower() in "aeiou" else "a"
        exp_art = "an" if expected_kind[:1].lower() in "aeiou" else "a"
        raise RefError(
            f"that's {art} {parsed.kind} link ({parsed.value}), not {exp_art} {expected_kind}; "
            f"use the {cmd} command"
        )
    return parsed.value


def validate_isrc(raw: str) -> str:
    cleaned = re.sub(r"[\s-]+", "", (raw or "").strip()).upper()
    if not _ISRC_RE.fullmatch(cleaned):
        raise RefError(
            f"invalid ISRC {raw!r}: expected 12 alphanumeric characters such as USSM12209515"
        )
    return cleaned


def validate_upc(raw: str) -> str:
    cleaned = re.sub(r"[\s-]+", "", (raw or "").strip())
    if not _UPC_RE.fullmatch(cleaned):
        raise RefError(
            f"invalid UPC/EAN barcode {raw!r}: expected 8 to 14 digits such as 196589525444"
        )
    return cleaned


# ---------------------------------------------------------------------------
# JWT inspection and PKCE helper (stdlib only, no secret printing)
# ---------------------------------------------------------------------------


def decode_jwt_claims(token: str | None) -> dict[str, Any]:
    """Decode unverified payload claims (`uid`, `cc`, `exp`, `scp`) from a TIDAL JWT.

    Used strictly to discover the authenticated user's numeric ID, country code,
    and token expiry timestamp locally without an extra network round-trip.
    """
    if not token or "." not in token:
        return {}
    parts = token.split(".")
    if len(parts) != 3:
        return {}
    payload_b64 = parts[1]
    pad = "=" * (-len(payload_b64) % 4)
    try:
        raw = base64.urlsafe_b64decode(payload_b64 + pad)
        obj = json.loads(raw.decode("utf-8"))
        return obj if isinstance(obj, dict) else {}
    except (ValueError, UnicodeDecodeError):
        return {}


def build_pkce_auth_url(
    client_id: str,
    redirect_uri: str,
    scopes: list[str] | tuple[str, ...] = DEFAULT_PKCE_SCOPES,
    code_verifier: str | None = None,
    state: str | None = None,
) -> dict[str, Any]:
    """Generate an OAuth2 Authorization Code + PKCE (`S256`) login URL for TIDAL."""
    cid = (client_id or "").strip()
    if not cid:
        raise ConfigError(
            "TIDAL_CLIENT_ID is required to build a PKCE login URL. "
            "Create an app at https://developer.tidal.com/dashboard and set TIDAL_CLIENT_ID."
        )
    redir = (redirect_uri or "").strip()
    if not redir or urllib.parse.urlsplit(redir).scheme.lower() not in ("http", "https"):
        raise ConfigError("redirect_uri must be a full http:// or https:// callback URL registered on your TIDAL app.")

    verifier = code_verifier or secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    st = state or secrets.token_urlsafe(16)
    scope_list = list(dict.fromkeys(s.strip() for s in scopes if s.strip()))

    query = urllib.parse.urlencode({
        "response_type": "code",
        "client_id": cid,
        "redirect_uri": redir,
        "scope": " ".join(scope_list),
        "code_challenge_method": "S256",
        "code_challenge": challenge,
        "state": st,
    })
    return {
        "authorize_url": f"{OAUTH_AUTHORIZE_URL}?{query}",
        "redirect_uri": redir,
        "scopes": scope_list,
        "state": st,
        "code_challenge_method": "S256",
        "code_challenge": challenge,
        "code_verifier": verifier,
        "token_endpoint": OAUTH_TOKEN_URL,
    }


# ---------------------------------------------------------------------------
# Safe HTTP transport
# ---------------------------------------------------------------------------


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse scheme downgrades, non-HTTP(S) schemes, and off-TIDAL redirects."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        target = urllib.parse.urlsplit(newurl)
        orig = urllib.parse.urlsplit(req.full_url)
        target_scheme = target.scheme.lower()
        target_host = (target.hostname or "").lower()
        if target_scheme != "https" or orig.scheme.lower() != "https":
            raise urllib.error.HTTPError(req.full_url, code, "unsafe redirect scheme", headers, fp)
        if target_host not in _ALLOWED_HOSTS:
            raise urllib.error.HTTPError(req.full_url, code, "redirect to untrusted host", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def validate_tidal_url(url: str, label: str = "TIDAL API") -> urllib.parse.SplitResult:
    """Ensure `url` is a clean `https://` URL targeting an allowlisted TIDAL host."""
    cleaned = (url or "").strip()
    if not cleaned or any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        raise ValueError(f"{label}: invalid URL (contains whitespace or control characters)")
    parts = urllib.parse.urlsplit(cleaned)
    if parts.scheme.lower() != "https":
        raise ValueError(f"{label}: refusing non-HTTPS URL")
    host = (parts.hostname or "").lower()
    if host not in _ALLOWED_HOSTS:
        raise ValueError(f"{label}: refusing untrusted host")
    try:
        _ = parts.port
    except ValueError:
        raise ValueError(f"{label}: invalid port in URL") from None
    return parts


TransportFn = Callable[
    [str, str, dict[str, str], Optional[bytes]],
    tuple[int, dict[str, str], bytes],
]


def default_transport(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None = None,
    timeout: int = 25,
) -> tuple[int, dict[str, str], bytes]:
    """Execute one HTTPS request against an allowlisted TIDAL endpoint."""
    validate_tidal_url(url)
    req = urllib.request.Request(url, data=body, headers=headers, method=method.upper())
    opener = urllib.request.build_opener(_SafeRedirectHandler)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise TidalError("TIDAL response exceeded 15 MB safety limit")
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, hdrs, raw
    except urllib.error.HTTPError as exc:
        raw = exc.read(MAX_RESPONSE_BYTES) if exc.fp else b""
        hdrs = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
        return exc.code, hdrs, raw
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, ssl.SSLCertVerificationError):
            raise TidalError("network error (SSL certificate verification failed)") from None
        raise TidalError(f"network error ({type(exc.reason).__name__})") from None
    except (http.client.HTTPException, OSError) as exc:
        raise TidalError(f"network error ({type(exc).__name__})") from None


# ---------------------------------------------------------------------------
# JSON:API (`openapi.tidal.com/v2`) compound document helper
# ---------------------------------------------------------------------------


class JsonApiDoc:
    """Index over a JSON:API compound document (`data` + `included[]` + `links`).

    TIDAL's OpenAPI v2 returns normalised entity graphs where `relationships` hold
    `{"type", "id", "meta"}` pointers into the top-level `included` array.
    `JsonApiDoc` resolves those pointers into resource objects without mutating
    the raw payload.
    """

    def __init__(self, payload: dict[str, Any]) -> None:
        self.raw = payload
        self.data = payload.get("data")
        self.links = payload.get("links") or {}
        self.meta = payload.get("meta") or {}
        self.by_key: dict[tuple[str, str], dict[str, Any]] = {}
        if isinstance(self.data, dict) and "type" in self.data and "id" in self.data:
            self.by_key[(str(self.data["type"]), str(self.data["id"]))] = self.data
        elif isinstance(self.data, list):
            for item in self.data:
                if isinstance(item, dict) and "type" in item and "id" in item:
                    self.by_key[(str(item["type"]), str(item["id"]))] = item
        for inc in payload.get("included") or []:
            if isinstance(inc, dict) and "type" in inc and "id" in inc:
                self.by_key[(str(inc["type"]), str(inc["id"]))] = inc

    def merge_included(self, other: JsonApiDoc) -> None:
        """Absorb `included` and `data` objects from a paginated follow-up page."""
        self.by_key.update(other.by_key)

    def get(self, res_type: str, res_id: str) -> dict[str, Any] | None:
        return self.by_key.get((str(res_type), str(res_id)))

    def rel_identifiers(self, obj: dict[str, Any], rel_name: str) -> list[dict[str, Any]]:
        rel = ((obj.get("relationships") or {}).get(rel_name) or {}).get("data")
        if isinstance(rel, dict):
            return [rel]
        if isinstance(rel, list):
            return [r for r in rel if isinstance(r, dict)]
        return []

    def rel_objects(self, obj: dict[str, Any], rel_name: str) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        """Return `(resolved_resource, identifier_meta)` pairs for a relationship."""
        out: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for ident in self.rel_identifiers(obj, rel_name):
            rtype = str(ident.get("type") or "")
            rid = str(ident.get("id") or "")
            meta = ident.get("meta") or {}
            resolved = self.get(rtype, rid) or {"type": rtype, "id": rid, "attributes": {}}
            out.append((resolved, meta))
        return out

    def next_cursor(self) -> str | None:
        """Extract `page[cursor]` from JSON:API `links.next` when present."""
        nxt = self.links.get("next")
        if isinstance(nxt, dict):
            nxt = nxt.get("href")
        if not nxt or not isinstance(nxt, str):
            return None
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(nxt).query)
        vals = qs.get("page[cursor]")
        return vals[0] if vals else None


# ---------------------------------------------------------------------------
# Normalisers (`slim_*`) unifying `api.tidal.com/v1` and `openapi.tidal.com/v2`
# ---------------------------------------------------------------------------


def _v1_tags(obj: dict[str, Any]) -> list[str]:
    tags = list(((obj.get("mediaMetadata") or {}).get("tags")) or [])
    for mode in obj.get("audioModes") or []:
        if mode and mode not in tags and mode != "STEREO":
            tags.append(mode)
    return tags


def slim_v1_artist_brief(a: dict[str, Any]) -> dict[str, Any]:
    aid = a.get("id")
    return {
        "id": str(aid) if aid is not None else None,
        "name": a.get("name") or "",
        "role": a.get("type") or "MAIN",
        "handle": a.get("handle"),
    }


def slim_v1_track(
    t: dict[str, Any],
    target_tz: dt.tzinfo | None = None,
) -> dict[str, Any]:
    """Normalise a `v1/tracks` object into the canonical skill track dict."""
    tid = str(t.get("id") or "")
    dur = parse_duration_seconds(t.get("duration"))
    alb = t.get("album") or {}
    artists_raw = t.get("artists") or ([t["artist"]] if t.get("artist") else [])
    artists = [slim_v1_artist_brief(a) for a in artists_raw if isinstance(a, dict)]
    cover_id = alb.get("cover")
    start_iso, _ = format_timestamp(t.get("streamStartDate"), target_tz)
    key = t.get("key")
    if key == "UNKNOWN":
        key = None
    scale = t.get("keyScale")
    if scale == "UNKNOWN":
        scale = None
    pop = t.get("popularity")
    if isinstance(pop, float) and pop <= 1.0:
        pop = int(round(pop * 100))
    return {
        "id": tid,
        "url": f"{SHARE_BASE}/track/{tid}" if tid else None,
        "title": t.get("title") or "",
        "version": t.get("version"),
        "artists": artists,
        "artist_names": ", ".join(a["name"] for a in artists if a.get("name")),
        "album": (
            {
                "id": str(alb["id"]) if alb.get("id") is not None else None,
                "title": alb.get("title") or "",
                "release_date": alb.get("releaseDate"),
                "cover_url": image_url(cover_id, "1280x1280"),
            }
            if alb
            else None
        ),
        "track_number": t.get("trackNumber"),
        "volume_number": t.get("volumeNumber"),
        "duration_sec": dur,
        "duration": fmt_duration(dur),
        "isrc": t.get("isrc"),
        "bpm": t.get("bpm"),
        "key": key,
        "key_scale": scale,
        "replay_gain": t.get("replayGain"),
        "peak": t.get("peak"),
        "popularity": pop,
        "explicit": bool(t.get("explicit")),
        "ai_generated": bool(t.get("ai")),
        "dj_ready": t.get("djReady"),
        "stem_ready": t.get("stemReady"),
        "stream_ready": t.get("streamReady", True),
        "stream_start_iso": start_iso,
        "audio_quality": t.get("audioQuality"),
        "audio_modes": t.get("audioModes") or [],
        "media_tags": _v1_tags(t),
        "copyright": t.get("copyright"),
        "cover_url": image_url(cover_id, "1280x1280"),
        "cover_origin_url": image_url(cover_id, "origin"),
        "mix_ids": t.get("mixes") or {},
    }


def slim_v1_video(
    v: dict[str, Any],
    target_tz: dt.tzinfo | None = None,
) -> dict[str, Any]:
    vid = str(v.get("id") or "")
    dur = parse_duration_seconds(v.get("duration"))
    artists_raw = v.get("artists") or ([v["artist"]] if v.get("artist") else [])
    artists = [slim_v1_artist_brief(a) for a in artists_raw if isinstance(a, dict)]
    rel_iso, _ = format_timestamp(v.get("releaseDate"), target_tz)
    img_id = v.get("imageId")
    return {
        "id": vid,
        "url": f"{SHARE_BASE}/video/{vid}" if vid else None,
        "title": v.get("title") or "",
        "version": v.get("version"),
        "artists": artists,
        "artist_names": ", ".join(a["name"] for a in artists if a.get("name")),
        "release_date": (rel_iso or "")[:10] or None,
        "duration_sec": dur,
        "duration": fmt_duration(dur),
        "quality": v.get("quality"),
        "explicit": bool(v.get("explicit")),
        "popularity": v.get("popularity"),
        "vibrant_color": v.get("vibrantColor"),
        "image_url": image_url(img_id, "1280x720"),
        "image_origin_url": image_url(img_id, "origin"),
    }


def slim_v1_album(a: dict[str, Any]) -> dict[str, Any]:
    aid = str(a.get("id") or "")
    dur = parse_duration_seconds(a.get("duration"))
    artists_raw = a.get("artists") or ([a["artist"]] if a.get("artist") else [])
    artists = [slim_v1_artist_brief(x) for x in artists_raw if isinstance(x, dict)]
    cover_id = a.get("cover")
    return {
        "id": aid,
        "url": f"{SHARE_BASE}/album/{aid}" if aid else None,
        "title": a.get("title") or "",
        "version": a.get("version"),
        "album_type": a.get("type") or "ALBUM",
        "artists": artists,
        "artist_names": ", ".join(x["name"] for x in artists if x.get("name")),
        "release_date": a.get("releaseDate"),
        "upc": a.get("upc"),
        "duration_sec": dur,
        "duration": fmt_duration(dur),
        "track_count": a.get("numberOfTracks"),
        "video_count": a.get("numberOfVideos"),
        "volume_count": a.get("numberOfVolumes"),
        "explicit": bool(a.get("explicit")),
        "ai_generated": bool(a.get("ai")),
        "popularity": a.get("popularity"),
        "audio_quality": a.get("audioQuality"),
        "audio_modes": a.get("audioModes") or [],
        "media_tags": _v1_tags(a),
        "copyright": a.get("copyright"),
        "vibrant_color": a.get("vibrantColor"),
        "cover_url": image_url(cover_id, "1280x1280"),
        "cover_origin_url": image_url(cover_id, "origin"),
    }


def slim_v1_artist(a: dict[str, Any]) -> dict[str, Any]:
    aid = str(a.get("id") or "")
    pic = a.get("picture") or a.get("selectedAlbumCoverFallback")
    roles = [
        r.get("category")
        for r in (a.get("artistRoles") or [])
        if isinstance(r, dict) and r.get("category")
    ]
    handle = a.get("handle")
    return {
        "id": aid,
        "url": f"https://tidal.com/@{handle}" if handle else (f"{SHARE_BASE}/artist/{aid}" if aid else None),
        "name": a.get("name") or "",
        "handle": handle,
        "user_id": str(a["userId"]) if a.get("userId") is not None else None,
        "owner_type": None,
        "artist_types": a.get("artistTypes") or [],
        "roles": roles,
        "popularity": a.get("popularity"),
        "followers": None,
        "following": None,
        "spotlighted": bool(a.get("spotlighted")),
        "picture_url": image_url(pic, "750x750"),
        "picture_origin_url": image_url(pic, "origin"),
        "external_links": [],
        "mix_ids": a.get("mixes") or {},
    }


def slim_v1_playlist(
    p: dict[str, Any],
    target_tz: dt.tzinfo | None = None,
) -> dict[str, Any]:
    uid = str(p.get("uuid") or p.get("id") or "").lower()
    dur = parse_duration_seconds(p.get("duration"))
    creator_raw = p.get("creator") or {}
    cid = creator_raw.get("id")
    ptype = p.get("type") or ""
    creator_name = creator_raw.get("name")
    if not creator_name and (cid == 0 or ptype == "EDITORIAL"):
        creator_name = "TIDAL Editorial"
    created_iso, created_disp = format_timestamp(p.get("created"), target_tz)
    updated_iso, updated_disp = format_timestamp(p.get("lastUpdated"), target_tz)
    added_iso, added_disp = format_timestamp(p.get("lastItemAddedAt"), target_tz)
    sq_id = p.get("squareImage")
    wide_id = p.get("image")
    return {
        "uuid": uid,
        "url": f"{SHARE_BASE}/playlist/{uid}" if uid else None,
        "title": p.get("title") or "",
        "description": (p.get("description") or "").strip(),
        "playlist_type": ptype or None,
        "public": p.get("publicPlaylist"),
        "creator": {
            "id": str(cid) if cid not in (None, 0) else None,
            "name": creator_name,
            "handle": creator_raw.get("handle"),
        },
        "promoted_artists": [
            {"id": str(x["id"]), "name": x.get("name") or ""}
            for x in (p.get("promotedArtists") or [])
            if isinstance(x, dict) and x.get("id") is not None
        ],
        "track_count": p.get("numberOfTracks"),
        "video_count": p.get("numberOfVideos"),
        "duration_sec": dur,
        "duration": fmt_duration(dur),
        "popularity": p.get("popularity"),
        "created_iso": created_iso,
        "created_display": created_disp,
        "last_updated_iso": updated_iso,
        "last_updated_display": updated_disp,
        "last_item_added_iso": added_iso,
        "last_item_added_display": added_disp,
        "square_cover_url": image_url(sq_id, "1080x1080") or p.get("customImageUrl"),
        "cover_url": image_url(wide_id, "1080x720") or image_url(sq_id, "1080x1080"),
    }


def slim_v1_playlist_entry(
    entry: dict[str, Any],
    position: int,
    target_tz: dt.tzinfo | None = None,
) -> dict[str, Any]:
    """Normalise one item row from `v1/playlists/{uuid}/items`."""
    inner = entry.get("item") if isinstance(entry.get("item"), dict) else entry
    kind = (entry.get("type") or inner.get("type") or "track").lower()
    is_video = kind == "video" or "quality" in inner and "audioQuality" not in inner
    media = slim_v1_video(inner, target_tz) if is_video else slim_v1_track(inner, target_tz)
    added_iso, added_disp = format_timestamp(inner.get("dateAdded") or entry.get("created"), target_tz)
    return {
        "position": position,
        "index": inner.get("index"),
        "item_id": inner.get("itemUuid"),
        "item_type": "video" if is_video else "track",
        "added_iso": added_iso,
        "added_display": added_disp,
        "item": media,
    }


def _best_artwork_href(doc: JsonApiDoc, obj: dict[str, Any], rel_name: str) -> str | None:
    for art_obj, _ in doc.rel_objects(obj, rel_name):
        files = (art_obj.get("attributes") or {}).get("files") or []
        best_href = None
        best_w = -1
        for f in files:
            if not isinstance(f, dict) or not f.get("href"):
                continue
            w = int(((f.get("meta") or {}).get("width")) or 0)
            if w > best_w:
                best_w = w
                best_href = f["href"]
        if best_href:
            return best_href
    return None


def _ext_links(attrs: dict[str, Any]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for lk in attrs.get("externalLinks") or []:
        if isinstance(lk, dict) and lk.get("href"):
            ltype = str(((lk.get("meta") or {}).get("type")) or "LINK")
            out.append({"type": ltype, "url": lk["href"]})
    return out


def slim_oa_artist(doc: JsonApiDoc, obj: dict[str, Any]) -> dict[str, Any]:
    aid = str(obj.get("id") or "")
    attrs = obj.get("attributes") or {}
    handle = attrs.get("handle")
    owners = [r.get("id") for r in doc.rel_identifiers(obj, "owners") if r.get("id")]
    pic = _best_artwork_href(doc, obj, "profileArt")
    pop = attrs.get("popularity")
    pop_pct = int(round(pop * 100)) if isinstance(pop, (int, float)) and pop <= 1.0 else pop
    roles = [
        (r.get("attributes") or {}).get("name")
        for r, _ in doc.rel_objects(obj, "roles")
        if (r.get("attributes") or {}).get("name")
    ]
    bio_text = None
    bio_links: list[dict[str, str]] = []
    for bio_obj, _ in doc.rel_objects(obj, "biography"):
        raw_bio = (bio_obj.get("attributes") or {}).get("text")
        if raw_bio:
            bio_text, bio_links = clean_tidal_text(raw_bio)
            break
    res: dict[str, Any] = {
        "id": aid,
        "url": f"https://tidal.com/@{handle}" if handle else (f"{SHARE_BASE}/artist/{aid}" if aid else None),
        "name": attrs.get("name") or "",
        "handle": handle,
        "user_id": str(owners[0]) if owners else None,
        "owner_type": attrs.get("ownerType"),
        "artist_types": [],
        "roles": roles,
        "popularity": pop_pct,
        "followers": attrs.get("numberOfFollowers"),
        "following": attrs.get("numberOfFollowing"),
        "spotlighted": bool(attrs.get("spotlighted")),
        "picture_url": pic,
        "picture_origin_url": pic,
        "external_links": _ext_links(attrs),
        "mix_ids": {},
    }
    if bio_text is not None:
        res["bio"] = bio_text
        res["bio_links"] = bio_links
    return res


def slim_oa_album(doc: JsonApiDoc, obj: dict[str, Any]) -> dict[str, Any]:
    aid = str(obj.get("id") or "")
    attrs = obj.get("attributes") or {}
    dur = parse_duration_seconds(attrs.get("duration"))
    artists = [
        {
            "id": str(a.get("id") or ""),
            "name": (a.get("attributes") or {}).get("name") or "",
            "role": "MAIN",
            "handle": (a.get("attributes") or {}).get("handle"),
        }
        for a, _ in doc.rel_objects(obj, "artists")
    ]
    cover = _best_artwork_href(doc, obj, "coverArt")
    pop = attrs.get("popularity")
    pop_pct = int(round(pop * 100)) if isinstance(pop, (int, float)) and pop <= 1.0 else pop
    cp = attrs.get("copyright")
    cp_text = cp.get("text") if isinstance(cp, dict) else cp
    return {
        "id": aid,
        "url": f"{SHARE_BASE}/album/{aid}" if aid else None,
        "title": attrs.get("title") or "",
        "version": attrs.get("version"),
        "album_type": attrs.get("albumType") or attrs.get("type") or "ALBUM",
        "artists": artists,
        "artist_names": ", ".join(x["name"] for x in artists if x.get("name")),
        "release_date": attrs.get("releaseDate"),
        "upc": attrs.get("barcodeId"),
        "duration_sec": dur,
        "duration": fmt_duration(dur),
        "track_count": attrs.get("numberOfItems"),
        "video_count": None,
        "volume_count": attrs.get("numberOfVolumes"),
        "explicit": bool(attrs.get("explicit")),
        "ai_generated": bool(attrs.get("ai")),
        "popularity": pop_pct,
        "audio_quality": None,
        "audio_modes": [],
        "media_tags": attrs.get("mediaTags") or [],
        "copyright": cp_text,
        "vibrant_color": None,
        "cover_url": cover,
        "cover_origin_url": cover,
    }


def slim_oa_track(
    doc: JsonApiDoc,
    obj: dict[str, Any],
    target_tz: dt.tzinfo | None = None,
) -> dict[str, Any]:
    tid = str(obj.get("id") or "")
    attrs = obj.get("attributes") or {}
    dur = parse_duration_seconds(attrs.get("duration"))
    artists = [
        {
            "id": str(a.get("id") or ""),
            "name": (a.get("attributes") or {}).get("name") or "",
            "role": "MAIN",
            "handle": (a.get("attributes") or {}).get("handle"),
        }
        for a, _ in doc.rel_objects(obj, "artists")
    ]
    alb_pairs = doc.rel_objects(obj, "albums")
    alb_dict = None
    cover = None
    track_num = None
    vol_num = None
    if alb_pairs:
        alb_obj, alb_meta = alb_pairs[0]
        aa = alb_obj.get("attributes") or {}
        cover = _best_artwork_href(doc, alb_obj, "coverArt")
        track_num = alb_meta.get("trackNumber")
        vol_num = alb_meta.get("volumeNumber")
        alb_dict = {
            "id": str(alb_obj.get("id") or ""),
            "title": aa.get("title") or "",
            "release_date": aa.get("releaseDate"),
            "cover_url": cover,
        }
    key = attrs.get("key")
    if key == "UNKNOWN":
        key = None
    scale = attrs.get("keyScale")
    if scale == "UNKNOWN":
        scale = None
    pop = attrs.get("popularity")
    pop_pct = int(round(pop * 100)) if isinstance(pop, (int, float)) and pop <= 1.0 else pop
    cp = attrs.get("copyright")
    cp_text = cp.get("text") if isinstance(cp, dict) else cp
    created_iso, _ = format_timestamp(attrs.get("createdAt"), target_tz)
    return {
        "id": tid,
        "url": f"{SHARE_BASE}/track/{tid}" if tid else None,
        "title": attrs.get("title") or "",
        "version": attrs.get("version"),
        "artists": artists,
        "artist_names": ", ".join(a["name"] for a in artists if a.get("name")),
        "album": alb_dict,
        "track_number": track_num,
        "volume_number": vol_num,
        "duration_sec": dur,
        "duration": fmt_duration(dur),
        "isrc": attrs.get("isrc"),
        "bpm": attrs.get("bpm"),
        "key": key,
        "key_scale": scale,
        "replay_gain": None,
        "peak": None,
        "popularity": pop_pct,
        "explicit": bool(attrs.get("explicit")),
        "ai_generated": bool(attrs.get("ai")),
        "dj_ready": None,
        "stem_ready": None,
        "stream_ready": True,
        "stream_start_iso": created_iso,
        "audio_quality": None,
        "audio_modes": [],
        "media_tags": attrs.get("mediaTags") or [],
        "tone_tags": attrs.get("toneTags") or [],
        "copyright": cp_text,
        "cover_url": cover,
        "cover_origin_url": cover,
        "mix_ids": {},
    }


def slim_oa_video(
    doc: JsonApiDoc,
    obj: dict[str, Any],
    target_tz: dt.tzinfo | None = None,
) -> dict[str, Any]:
    vid = str(obj.get("id") or "")
    attrs = obj.get("attributes") or {}
    dur = parse_duration_seconds(attrs.get("duration"))
    artists = [
        {
            "id": str(a.get("id") or ""),
            "name": (a.get("attributes") or {}).get("name") or "",
            "role": "MAIN",
            "handle": (a.get("attributes") or {}).get("handle"),
        }
        for a, _ in doc.rel_objects(obj, "artists")
    ]
    thumb = _best_artwork_href(doc, obj, "thumbnailArt")
    pop = attrs.get("popularity")
    pop_pct = int(round(pop * 100)) if isinstance(pop, (int, float)) and pop <= 1.0 else pop
    rel_iso, _ = format_timestamp(attrs.get("releaseDate"), target_tz)
    return {
        "id": vid,
        "url": f"{SHARE_BASE}/video/{vid}" if vid else None,
        "title": attrs.get("title") or "",
        "version": attrs.get("version"),
        "artists": artists,
        "artist_names": ", ".join(a["name"] for a in artists if a.get("name")),
        "release_date": (rel_iso or "")[:10] or None,
        "duration_sec": dur,
        "duration": fmt_duration(dur),
        "quality": None,
        "explicit": bool(attrs.get("explicit")),
        "popularity": pop_pct,
        "vibrant_color": None,
        "image_url": thumb,
        "image_origin_url": thumb,
    }


def slim_oa_playlist(
    doc: JsonApiDoc,
    obj: dict[str, Any],
    target_tz: dt.tzinfo | None = None,
) -> dict[str, Any]:
    uid = str(obj.get("id") or "").lower()
    attrs = obj.get("attributes") or {}
    dur = parse_duration_seconds(attrs.get("duration"))
    cover = _best_artwork_href(doc, obj, "coverArt")
    owners = doc.rel_identifiers(obj, "owners")
    owner_id = str(owners[0]["id"]) if owners and owners[0].get("id") else None
    creator_name = None
    creator_handle = None
    for prof_rel in ("curators", "ownerProfiles"):
        profs = doc.rel_objects(obj, prof_rel)
        if profs:
            pa = profs[0][0].get("attributes") or {}
            creator_name = pa.get("name")
            creator_handle = pa.get("handle")
            break
    if not creator_name and attrs.get("playlistType") == "EDITORIAL":
        creator_name = "TIDAL Editorial"
    created_iso, created_disp = format_timestamp(attrs.get("createdAt"), target_tz)
    updated_iso, updated_disp = format_timestamp(attrs.get("lastModifiedAt"), target_tz)
    access = attrs.get("accessType")
    return {
        "uuid": uid,
        "url": f"{SHARE_BASE}/playlist/{uid}" if uid else None,
        "title": attrs.get("name") or "",
        "description": (attrs.get("description") or "").strip(),
        "playlist_type": attrs.get("playlistType"),
        "access_type": access,
        "public": access == "PUBLIC" if access else None,
        "creator": {
            "id": owner_id,
            "name": creator_name,
            "handle": creator_handle,
        },
        "promoted_artists": [],
        "track_count": attrs.get("numberOfItems"),
        "video_count": None,
        "follower_count": attrs.get("numberOfFollowers"),
        "duration_sec": dur,
        "duration": fmt_duration(dur),
        "popularity": None,
        "created_iso": created_iso,
        "created_display": created_disp,
        "last_updated_iso": updated_iso,
        "last_updated_display": updated_disp,
        "last_item_added_iso": updated_iso,
        "last_item_added_display": updated_disp,
        "square_cover_url": cover,
        "cover_url": cover,
    }


def slim_oa_resource(
    doc: JsonApiDoc,
    obj: dict[str, Any],
    target_tz: dt.tzinfo | None = None,
) -> dict[str, Any]:
    rtype = str(obj.get("type") or "")
    if rtype == "tracks":
        out = slim_oa_track(doc, obj, target_tz)
        out["resource_type"] = "track"
        return out
    if rtype == "albums":
        out = slim_oa_album(doc, obj)
        out["resource_type"] = "album"
        return out
    if rtype == "artists":
        out = slim_oa_artist(doc, obj)
        out["resource_type"] = "artist"
        return out
    if rtype == "playlists":
        out = slim_oa_playlist(doc, obj, target_tz)
        out["resource_type"] = "playlist"
        return out
    if rtype == "videos":
        out = slim_oa_video(doc, obj, target_tz)
        out["resource_type"] = "video"
        return out
    return {"resource_type": rtype, "id": obj.get("id"), "attributes": obj.get("attributes") or {}}


# ---------------------------------------------------------------------------
# Dual-surface TIDAL client
# ---------------------------------------------------------------------------


class TidalClient:
    """Client managing TIDAL public v1, OpenAPI v2, and OAuth2 user credentials."""

    def __init__(
        self,
        *,
        client_id: str | None = None,
        client_secret: str | None = None,
        access_token: str | None = None,
        refresh_token: str | None = None,
        web_token: str | None = None,
        country: str | None = None,
        target_tz: dt.tzinfo | None = None,
        delay: float = 0.15,
        retries: int = 3,
        transport: TransportFn | None = None,
        use_env: bool = True,
    ) -> None:
        def _env(name: str) -> str:
            return os.environ.get(name, "") if use_env else ""

        self.client_id = (client_id if client_id is not None else _env("TIDAL_CLIENT_ID")).strip()
        self.client_secret = (client_secret if client_secret is not None else _env("TIDAL_CLIENT_SECRET")).strip()
        self.user_access_token = (access_token if access_token is not None else _env("TIDAL_ACCESS_TOKEN")).strip()
        self.user_refresh_token = (refresh_token if refresh_token is not None else _env("TIDAL_REFRESH_TOKEN")).strip()
        self.web_token = (web_token if web_token is not None else _env("TIDAL_WEB_TOKEN")).strip() or DEFAULT_WEB_TOKEN

        claims = decode_jwt_claims(self.user_access_token)
        jwt_cc = str(claims.get("cc") or "").strip().upper()
        raw_cc = (country if country is not None else _env("TIDAL_COUNTRY")).strip().upper()
        self.country = raw_cc or (jwt_cc if len(jwt_cc) == 2 else "US")
        self.locale = f"en_{self.country}"

        self.target_tz = target_tz
        self.delay = max(0.0, float(delay))
        self.retries = max(0, int(retries))
        self._transport: TransportFn = transport or default_transport
        # Indirected so the self-test can record retry backoff without waiting.
        self._sleep: Callable[[float], None] = time.sleep
        self._last_request_at = 0.0

        self._app_token: str = ""
        self._app_token_exp: float = 0.0
        self._user_token_exp: float = float(claims["exp"]) if isinstance(claims.get("exp"), (int, float)) else 0.0
        uid = claims.get("uid")
        self._cached_user_id: str | None = str(uid) if uid is not None else None

    # -- Auth tier introspection --

    @property
    def has_user_auth(self) -> bool:
        return bool(self.user_access_token or (self.user_refresh_token and self.client_id))

    @property
    def has_app_auth(self) -> bool:
        return bool(self.client_id and self.client_secret)

    def active_tier(self) -> str:
        if self.has_user_auth:
            return "user-oauth"
        if self.has_app_auth:
            return "app-openapi-v2"
        return "public-v1"

    def status_report(self) -> dict[str, Any]:
        """Return safe diagnostic metadata without exposing any credential value."""
        claims = decode_jwt_claims(self.user_access_token)
        scopes: list[str] = []
        raw_scp = claims.get("scp") or claims.get("scope")
        if isinstance(raw_scp, list):
            scopes = [str(s) for s in raw_scp]
        elif isinstance(raw_scp, str):
            scopes = raw_scp.split()
        exp = claims.get("exp")
        token_expired = bool(isinstance(exp, (int, float)) and exp <= time.time())
        return {
            "active_tier": self.active_tier(),
            "country": self.country,
            "environment": {
                "TIDAL_CLIENT_ID": bool(self.client_id),
                "TIDAL_CLIENT_SECRET": bool(self.client_secret),
                "TIDAL_ACCESS_TOKEN": bool(self.user_access_token),
                "TIDAL_REFRESH_TOKEN": bool(self.user_refresh_token),
                "TIDAL_WEB_TOKEN": self.web_token != DEFAULT_WEB_TOKEN,
            },
            "user_token_scopes": scopes,
            "user_token_expired": token_expired if self.user_access_token else None,
            "capabilities": {
                "public_catalogue_and_playlists": True,
                "search_lyrics_isrc_handles": self.has_app_auth or self.has_user_auth,
                "personal_collection_and_mixes": self.has_user_auth,
                "playlist_and_collection_writes": self.has_user_auth,
            },
        }

    # -- Low-level HTTP with pacing and retry --

    def _request_raw(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        label: str = "TIDAL API",
    ) -> tuple[int, dict[str, str], bytes]:
        validate_tidal_url(url, label=label)
        req_headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if headers:
            req_headers.update(headers)

        if self.delay > 0 and self._last_request_at > 0:
            wait = self.delay - (time.monotonic() - self._last_request_at)
            if wait > 0:
                self._sleep(wait)

        for attempt in range(self.retries + 1):
            self._last_request_at = time.monotonic()
            status, resp_headers, raw = self._transport(method, url, req_headers, body)
            if status in (429, 500, 502, 503, 504) and attempt < self.retries:
                retry_after = resp_headers.get("retry-after", "")
                if retry_after.isdigit():
                    backoff = min(float(int(retry_after)), 30.0)
                else:
                    backoff = min((2**attempt) + random.random() * 0.5, 15.0)
                # Back off even under `--delay 0`: that flag only disables pacing between requests.
                self._sleep(backoff)
                continue
            return status, resp_headers, raw
        raise TidalError(f"{label}: retries exhausted")  # pragma: no cover

    @staticmethod
    def _extract_error_detail(raw: bytes) -> str:
        if not raw:
            return ""
        text = raw.decode("utf-8", errors="replace").strip()
        if not text.startswith(("{", "[")):
            return ""
        try:
            obj = json.loads(text)
        except ValueError:
            return ""
        if isinstance(obj, dict):
            if isinstance(obj.get("errors"), list) and obj["errors"]:
                first = obj["errors"][0]
                if isinstance(first, dict):
                    detail = first.get("detail") or first.get("title") or first.get("code")
                    if detail:
                        return str(detail)
            for key in ("userMessage", "error_description", "description", "message", "error"):
                val = obj.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
        return ""

    def _raise_http_error(self, label: str, status: int, raw: bytes) -> None:
        detail = self._extract_error_detail(raw)
        if status == 404:
            msg = f"{label}: not found (HTTP 404)" + (f": {detail}" if detail else "")
        elif status == 401:
            msg = f"{label}: unauthorised (HTTP 401)" + (f": {detail}" if detail else "")
        elif status == 403:
            msg = f"{label}: forbidden (HTTP 403)" + (f": {detail}" if detail else "")
        else:
            msg = f"{label}: HTTP {status}" + (f": {detail}" if detail else "")
        raise TidalError(msg, status=status)

    # -- OAuth2 token exchange and renewal --

    def _fetch_app_token(self) -> str:
        if self._app_token and self._app_token_exp > time.time() + 30:
            return self._app_token
        if not self.has_app_auth:
            raise ConfigError(
                "This operation requires TIDAL_CLIENT_ID and TIDAL_CLIENT_SECRET "
                "(or TIDAL_ACCESS_TOKEN). Create an app at https://developer.tidal.com/dashboard "
                "and add both variables to $HERMES_HOME/.env, then reload the skill."
            )
        basic = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode("utf-8")).decode("ascii")
        form = urllib.parse.urlencode({"grant_type": "client_credentials"}).encode("ascii")
        status, _, raw = self._request_raw(
            "POST",
            OAUTH_TOKEN_URL,
            headers={
                "Authorization": f"Basic {basic}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            body=form,
            label="OAuth2 client_credentials",
        )
        if status != 200:
            self._raise_http_error("OAuth2 client_credentials", status, raw)
        try:
            data = json.loads(raw.decode("utf-8"))
        except ValueError as exc:
            raise TidalError("OAuth2 client_credentials: invalid JSON response") from exc
        tok = str(data.get("access_token") or "").strip()
        if not tok:
            raise TidalError("OAuth2 client_credentials: response lacked access_token")
        expires_in = int(data.get("expires_in") or 3600)
        self._app_token = tok
        self._app_token_exp = time.time() + max(60, expires_in)
        return tok

    def _refresh_user_token(self) -> str:
        if not (self.user_refresh_token and self.client_id):
            raise ConfigError(
                "TIDAL_ACCESS_TOKEN expired and cannot be renewed automatically without "
                "TIDAL_REFRESH_TOKEN and TIDAL_CLIENT_ID."
            )
        params: dict[str, str] = {
            "grant_type": "refresh_token",
            "refresh_token": self.user_refresh_token,
            "client_id": self.client_id,
        }
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        if self.client_secret:
            basic = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode("utf-8")).decode("ascii")
            headers["Authorization"] = f"Basic {basic}"
        body = urllib.parse.urlencode(params).encode("ascii")
        status, _, raw = self._request_raw(
            "POST",
            OAUTH_TOKEN_URL,
            headers=headers,
            body=body,
            label="OAuth2 token refresh",
        )
        if status != 200:
            self._raise_http_error("OAuth2 token refresh", status, raw)
        try:
            data = json.loads(raw.decode("utf-8"))
        except ValueError as exc:
            raise TidalError("OAuth2 token refresh: invalid JSON response") from exc
        tok = str(data.get("access_token") or "").strip()
        if not tok:
            raise TidalError("OAuth2 token refresh: response lacked access_token")
        self.user_access_token = tok
        if data.get("refresh_token"):
            self.user_refresh_token = str(data["refresh_token"]).strip()
        expires_in = int(data.get("expires_in") or 3600)
        self._user_token_exp = time.time() + max(60, expires_in)
        claims = decode_jwt_claims(tok)
        if claims.get("uid") is not None:
            self._cached_user_id = str(claims["uid"])
        return tok

    def get_user_bearer(self) -> str:
        """Return a valid user OAuth2 bearer token, refreshing in memory if expired."""
        if not self.has_user_auth:
            raise ConfigError(
                "This operation accesses personal account data or writes to TIDAL and requires "
                "TIDAL_ACCESS_TOKEN (or TIDAL_REFRESH_TOKEN + TIDAL_CLIENT_ID) in $HERMES_HOME/.env."
            )
        if not self.user_access_token:
            return self._refresh_user_token()
        if self._user_token_exp and self._user_token_exp <= time.time() + 30 and self.user_refresh_token and self.client_id:
            return self._refresh_user_token()
        return self.user_access_token

    def get_catalogue_bearer(self) -> str:
        """Return a bearer token for `openapi.tidal.com/v2` catalogue calls (app or user)."""
        if self.has_app_auth:
            return self._fetch_app_token()
        if self.has_user_auth:
            return self.get_user_bearer()
        raise ConfigError(
            "This operation requires TIDAL OpenAPI v2 credentials: set TIDAL_CLIENT_ID and "
            "TIDAL_CLIENT_SECRET (from https://developer.tidal.com/dashboard), or TIDAL_ACCESS_TOKEN, "
            "in $HERMES_HOME/.env and reload the skill."
        )

    # -- Surface 1: `api.tidal.com/v1` and `v2` --

    def v1_get(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        label: str | None = None,
        use_user_auth: bool = False,
        base: str = API_V1,
    ) -> Any:
        q: dict[str, Any] = {"countryCode": self.country}
        if params:
            for k, v in params.items():
                if v is not None:
                    q[k] = v
        clean_path = path.lstrip("/")
        url = f"{base}/{clean_path}?{urllib.parse.urlencode(q)}"
        lbl = label or f"v1/{clean_path}"
        headers: dict[str, str] = {}
        if use_user_auth:
            headers["Authorization"] = f"Bearer {self.get_user_bearer()}"
        else:
            headers["x-tidal-token"] = self.web_token

        status, _, raw = self._request_raw("GET", url, headers=headers, label=lbl)
        if status == 401 and use_user_auth and self.user_refresh_token and self.client_id:
            headers["Authorization"] = f"Bearer {self._refresh_user_token()}"
            status, _, raw = self._request_raw("GET", url, headers=headers, label=lbl)
        if status != 200:
            self._raise_http_error(lbl, status, raw)
        try:
            return json.loads(raw.decode("utf-8"))
        except ValueError as exc:
            raise TidalError(f"{lbl}: invalid JSON response") from exc

    def v1_paged(
        self,
        path: str,
        *,
        limit: int = 100,
        page_size: int = 100,
        extra_params: dict[str, Any] | None = None,
        label: str | None = None,
        use_user_auth: bool = False,
        base: str = API_V1,
    ) -> tuple[list[dict[str, Any]], int | None]:
        """Paginate an offset/limit `api.tidal.com` list endpoint up to `limit` items."""
        items: list[dict[str, Any]] = []
        offset = 0
        total: int | None = None
        clean_base_path, _, inline_query = path.partition("?")
        merged_extra: dict[str, Any] = {}
        if inline_query:
            for k, vals in urllib.parse.parse_qs(inline_query).items():
                if vals:
                    merged_extra[k] = vals[-1]
        if extra_params:
            merged_extra.update(extra_params)

        while len(items) < limit:
            batch = min(page_size, limit - len(items))
            params = dict(merged_extra)
            params["limit"] = batch
            params["offset"] = offset
            page = self.v1_get(
                clean_base_path,
                params,
                label=label,
                use_user_auth=use_user_auth,
                base=base,
            )
            if isinstance(page, list):
                items.extend(page[: limit - len(items)])
                total = len(items)
                break
            batch_items = page.get("items") or []
            if total is None and page.get("totalNumberOfItems") is not None:
                total = int(page["totalNumberOfItems"])
            if not batch_items:
                break
            items.extend(batch_items)
            offset += len(batch_items)
            if total is not None and offset >= total:
                break
        return items[:limit], total

    # -- Surface 2: `openapi.tidal.com/v2` (JSON:API) --

    def oa_request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
        require_user: bool = False,
        label: str | None = None,
        idempotency_key: str | None = None,
    ) -> JsonApiDoc:
        clean_path = path.lstrip("/")
        lbl = label or f"openapi/{clean_path}"
        q: dict[str, Any] = {}
        if params:
            for k, v in params.items():
                if v is None:
                    continue
                if isinstance(v, (list, tuple)):
                    q[k] = ",".join(str(x) for x in v)
                else:
                    q[k] = v
        url = f"{OPENAPI_V2}/{clean_path}" + (f"?{urllib.parse.urlencode(q)}" if q else "")
        token = self.get_user_bearer() if require_user else self.get_catalogue_bearer()
        headers: dict[str, str] = {
            "Authorization": f"Bearer {token}",
            "Accept": JSONAPI_MIME,
        }
        body: bytes | None = None
        if payload is not None:
            headers["Content-Type"] = JSONAPI_MIME
            body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        if method.upper() in ("POST", "PATCH", "DELETE"):
            headers["Idempotency-Key"] = idempotency_key or str(uuid.uuid4())

        status, _, raw = self._request_raw(method, url, headers=headers, body=body, label=lbl)
        if status == 401 and require_user and self.user_refresh_token and self.client_id:
            headers["Authorization"] = f"Bearer {self._refresh_user_token()}"
            status, _, raw = self._request_raw(method, url, headers=headers, body=body, label=lbl)
        if status not in (200, 201, 202, 204):
            self._raise_http_error(lbl, status, raw)
        if not raw or status == 204:
            return JsonApiDoc({"data": None})
        try:
            return JsonApiDoc(json.loads(raw.decode("utf-8")))
        except ValueError as exc:
            raise TidalError(f"{lbl}: invalid JSON:API response") from exc

    def oa_paged_relationship(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        limit: int = 100,
        require_user: bool = False,
        label: str | None = None,
    ) -> tuple[list[tuple[dict[str, Any], dict[str, Any]]], JsonApiDoc]:
        """Follow `page[cursor]` on an OpenAPI v2 relationship or collection endpoint."""
        collected: list[tuple[dict[str, Any], dict[str, Any]]] = []
        cursor: str | None = None
        master_doc: JsonApiDoc | None = None

        while len(collected) < limit:
            p = dict(params or {})
            if cursor:
                p["page[cursor]"] = cursor
            doc = self.oa_request("GET", path, params=p, require_user=require_user, label=label)
            if master_doc is None:
                master_doc = doc
            else:
                master_doc.merge_included(doc)

            rows = doc.data if isinstance(doc.data, list) else ([doc.data] if isinstance(doc.data, dict) else [])
            if not rows:
                break
            for ident in rows:
                rtype = str(ident.get("type") or "")
                rid = str(ident.get("id") or "")
                meta = ident.get("meta") or {}
                if "attributes" in ident:
                    resolved = ident
                else:
                    resolved = master_doc.get(rtype, rid) or {"type": rtype, "id": rid, "attributes": {}}
                collected.append((resolved, meta))
                if len(collected) >= limit:
                    break
            cursor = doc.next_cursor()
            if not cursor:
                break

        return collected[:limit], (master_doc or JsonApiDoc({"data": []}))

    # -- Authenticated user ID helper --

    def current_user_id(self) -> str:
        """Resolve the numeric TIDAL user ID for the active `TIDAL_ACCESS_TOKEN`."""
        self.get_user_bearer()
        if self._cached_user_id:
            return self._cached_user_id
        doc = self.oa_request("GET", "users/me", require_user=True, label="users/me")
        if isinstance(doc.data, dict) and doc.data.get("id"):
            self._cached_user_id = str(doc.data["id"])
            return self._cached_user_id
        raise TidalError("users/me: could not determine authenticated user ID")

    # -- High-level operations --

    def get_oembed(self, target_url: str) -> dict[str, Any]:
        # Validate that the input URL itself is a genuine TIDAL URL first.
        parsed = parse_ref(target_url)
        canonical = (
            f"https://tidal.com/@{parsed.value}"
            if parsed.kind == "handle"
            else f"{SHARE_BASE}/{parsed.kind}/{parsed.value}"
        )
        url = f"{OEMBED_URL}?{urllib.parse.urlencode({'url': canonical})}"
        status, _, raw = self._request_raw("GET", url, label="oEmbed")
        if status != 200:
            self._raise_http_error("oEmbed", status, raw)
        try:
            data = json.loads(raw.decode("utf-8"))
        except ValueError as exc:
            raise TidalError("oEmbed: invalid JSON response") from exc
        data["canonical_url"] = canonical
        return data
