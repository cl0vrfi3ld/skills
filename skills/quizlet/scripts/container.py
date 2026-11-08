"""Enumerate the sets inside a Quizlet folder or class (library only).

Folders and classes are *containers*: they list sets, they don't hold cards.
Resolve the container to set ids here, then fetch each set normally. The CLI
entry point for containers is ``quizlet_fetch.py <folder-or-class-url>``.

Folders and classes expose their contents differently:

- Folder pages server-render the set records into the page payload, so one
  page fetch is enough.
- Class pages carry only class metadata; the set list comes from the
  ``class-sets`` webapi endpoint, which returns join records (setId only),
  so set titles need a second lookup.
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import quote

from fetcher import FetchError, Fetcher, first_response

_NEXT_DATA_RE = re.compile(
    r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>',
    re.DOTALL,
)

CLASS_SETS_URL = "https://quizlet.com/webapi/3.4/class-sets"
SETS_URL = "https://quizlet.com/webapi/3.4/sets"

# https://quizlet.com/user/<username>/folders/<slug>
FOLDER_RE = re.compile(
    r"quizlet\.com/(?:[a-z]{2}(?:-[a-z]{2})?/)?user/([^/]+)/folders/([^/?#]+)",
    re.IGNORECASE,
)
# https://quizlet.com/class/<numeric id>
CLASS_RE = re.compile(
    r"quizlet\.com/(?:[a-z]{2}(?:-[a-z]{2})?/)?class/(\d+)", re.IGNORECASE
)


def container_kind(url: str) -> str | None:
    """Return 'folder', 'class', or None."""
    if FOLDER_RE.search(url):
        return "folder"
    if CLASS_RE.search(url):
        return "class"
    return None


def parse_class_id(url: str) -> int:
    match = CLASS_RE.search(url)
    if match is None:
        raise ValueError(f"not a Quizlet class URL: {url!r}")
    return int(match.group(1))


def _page_props(html: str) -> dict[str, Any]:
    match = _NEXT_DATA_RE.search(html)
    if not match:
        return {}
    try:
        props = json.loads(match.group(1))["props"]["pageProps"]
    except (KeyError, ValueError, TypeError):
        return {}
    return props if isinstance(props, dict) else {}


def _norm(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": record.get("id"),
        "title": record.get("title"),
        "num_terms": record.get("numTerms"),
        "url": record.get("_webUrl"),
        "creator_id": record.get("creatorId"),
    }


def _unresolved(set_id: int) -> dict[str, Any]:
    return {"id": set_id, "title": None, "num_terms": None, "url": None, "creator_id": None}


def folder_sets(url: str, fetcher: Fetcher | None = None) -> list[dict[str, Any]]:
    """Sets listed on a folder page, from the server-rendered payload."""
    fetcher = fetcher or Fetcher()
    props = _page_props(fetcher.get(url).text)
    # models.set is populated whether or not you are logged in;
    # accessibleSets is empty for logged-out requests.
    records = (props.get("models") or {}).get("set") or props.get("accessibleSets") or []
    return [_norm(r) for r in records]


def class_set_ids(class_id: int, fetcher: Fetcher | None = None) -> list[int]:
    """Set ids attached to a class, paging through the join records."""
    fetcher = fetcher or Fetcher()
    ids: list[int] = []
    page, token = 1, None
    while True:
        query = f"filters{quote('[classId]')}={class_id}&perPage=100&page={page}"
        if token:
            query += f"&pagingToken={quote(token)}"
        payload = first_response(fetcher.get(f"{CLASS_SETS_URL}?{query}"))
        for record in (payload.get("models") or {}).get("classSet") or []:
            if record.get("setId"):
                ids.append(record["setId"])
        paging = payload.get("paging") or {}
        token = paging.get("token")
        total = paging.get("total")
        if not token or total is None or len(ids) >= total:
            return ids
        page += 1


def sets_by_id(
    set_ids: list[int], fetcher: Fetcher | None = None
) -> list[dict[str, Any]]:
    """Look up set metadata (title, numTerms) for a list of set ids.

    There is no bulk filter on ``/sets`` (every ``filters[...]`` variant 400s),
    so this is one request per id. Skip it if you only need the ids.
    """
    if not set_ids:
        return []
    fetcher = fetcher or Fetcher()
    out = []
    for set_id in set_ids:
        try:
            payload = first_response(fetcher.get(f"{SETS_URL}/{set_id}"))
        except FetchError:
            out.append(_unresolved(set_id))
            continue
        records = (payload.get("models") or {}).get("set") or []
        out.append(_norm(records[0]) if records else _unresolved(set_id))
    return out


def class_sets(url: str, fetcher: Fetcher | None = None) -> list[dict[str, Any]]:
    """Sets attached to a class, with metadata resolved where possible."""
    fetcher = fetcher or Fetcher()
    return sets_by_id(class_set_ids(parse_class_id(url), fetcher), fetcher)


def list_sets(url: str, fetcher: Fetcher | None = None) -> list[dict[str, Any]]:
    """Dispatch on container type and return its sets."""
    kind = container_kind(url)
    if kind == "folder":
        return folder_sets(url, fetcher)
    if kind == "class":
        return class_sets(url, fetcher)
    raise ValueError(f"not a folder or class URL: {url!r}")
