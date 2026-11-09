#!/usr/bin/env python3
"""Read-only Pinterest client: pins, boards, sections, users, search, related pins.

Standard library only. Uses Pinterest's unauthenticated web resource API
(www.pinterest.com/resource/<Name>/get/) and the embed widget API
(widgets.pinterest.com/v3/pidgets/...). Never sends a write request.

Data on stdout, diagnostics on stderr.
Exit codes: 0 ok, 1 fetch failure or not found, 2 unparseable reference.
"""
from __future__ import annotations

import argparse
import http.cookiejar
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

WEB = "https://www.pinterest.com"
WIDGETS = "https://widgets.pinterest.com/v3/pidgets"
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
# First path segments that are Pinterest routes, not usernames.
RESERVED = {
    "pin", "search", "ideas", "today", "explore", "settings", "business",
    "categories", "topics", "videos", "shopping", "news_hub", "login",
    "signup", "_", "resource", "oembed.json", "answers", "discover",
}
SEARCH_SCOPES = {"pins": "pin", "videos": "pin", "boards": "board", "users": "user"}


class PinterestError(Exception):
    """Fetch or API failure (exit 1)."""


class RefError(Exception):
    """Unparseable pin, board or user reference (exit 2)."""


# --------------------------------------------------------------------------
# HTTP


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # noqa: D401
        return None


class Client:
    """Cookie-holding session. Pinterest only paginates reliably once the
    request carries the anonymous session cookies it hands out on any page."""

    def __init__(self, delay: float = 0.5, retries: int = 3):
        self.delay = delay
        self.retries = retries
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar))
        self._warm = False
        self._last = 0.0

    def _open(self, req: urllib.request.Request, opener=None):
        opener = opener or self.opener
        wait = self.delay - (time.time() - self._last)
        if wait > 0:
            time.sleep(wait)
        for attempt in range(self.retries + 1):
            self._last = time.time()
            try:
                with opener.open(req, timeout=30) as r:
                    return r.status, r.read(), r.headers
            except urllib.error.HTTPError as e:
                body = e.read()
                if e.code in (429, 500, 502, 503, 504) and attempt < self.retries:
                    time.sleep((2 ** attempt) + random.random())
                    continue
                return e.code, body, e.headers
            except urllib.error.URLError as e:
                if attempt < self.retries:
                    time.sleep((2 ** attempt) + random.random())
                    continue
                raise PinterestError(f"network error: {e.reason}") from None
        raise PinterestError("retries exhausted")  # pragma: no cover

    def warm(self) -> None:
        if not self._warm:
            # robots.txt is small and still sets csrftoken/_pinterest_sess.
            self._open(urllib.request.Request(WEB + "/robots.txt",
                                              headers={"User-Agent": UA}))
            self._warm = True

    def resource(self, name: str, options: dict, source_url: str = "/") -> dict:
        self.warm()
        q = urllib.parse.urlencode({
            "source_url": source_url,
            "data": json.dumps({"options": options, "context": {}},
                               separators=(",", ":")),
        })
        req = urllib.request.Request(f"{WEB}/resource/{name}/get/?{q}", headers={
            "User-Agent": UA,
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "X-Requested-With": "XMLHttpRequest",
            "X-Pinterest-AppState": "active",
            "X-Pinterest-Source-Url": source_url,
            # Without this header every resource call returns 403.
            "X-Pinterest-PWS-Handler": "www/[username].js",
        })
        status, body, _ = self._open(req)
        try:
            j = json.loads(body)
        except ValueError:
            raise PinterestError(f"{name}: HTTP {status}, non-JSON response "
                                 f"({body[:80]!r})") from None
        rr = j.get("resource_response") or {}
        if status != 200 or rr.get("error"):
            err = rr.get("error") or {}
            msg = err.get("message_detail") or err.get("message") or "unknown error"
            raise PinterestError(f"{name}: HTTP {status}: {msg}")
        return rr

    def paged(self, name: str, options: dict, source_url: str, limit: int,
              want_type: str | None = "pin", page_size: int = 25) -> list:
        """Follow bookmarks until `limit` items of `want_type` or the end."""
        out, seen, bookmark = [], set(), None
        while len(out) < limit:
            opts: dict = dict(options)
            opts["page_size"] = min(page_size, max(limit - len(out), 5))
            if bookmark:
                opts["bookmarks"] = [bookmark]
            rr = self.resource(name, opts, source_url)
            data = rr.get("data") or []
            if isinstance(data, dict):  # search wraps items in "results"
                data = data.get("results") or []
            for item in data:
                if want_type and item.get("type") != want_type:
                    continue  # story modules, "shop" upsells, separators
                key = item.get("id")
                if key in seen:
                    continue
                seen.add(key)
                out.append(item)
            bookmark = rr.get("bookmark")
            if not data or not bookmark or bookmark == "-end-":
                break
        return out[:limit]

    def widget(self, path: str) -> dict:
        req = urllib.request.Request(f"{WIDGETS}/{path}", headers={"User-Agent": UA})
        status, body, _ = self._open(req)
        try:
            j = json.loads(body)
        except ValueError:
            raise PinterestError(f"widget {path}: HTTP {status}, non-JSON") from None
        if status != 200 or j.get("status") != "success":
            raise PinterestError(f"widget {path}: HTTP {status}: "
                                 f"{j.get('message_detail') or j.get('message')}")
        return j.get("data") or {}

    def expand_short(self, url: str) -> str:
        """Follow pin.it redirects by hand (urllib rejects 308 before 3.11)."""
        opener = urllib.request.build_opener(_NoRedirect)
        for _ in range(5):
            status, _, headers = self._open(
                urllib.request.Request(url, headers={"User-Agent": UA}), opener)
            loc = headers.get("Location") if headers else None
            if status not in (301, 302, 303, 307, 308) or not loc:
                break
            url = urllib.parse.urljoin(url, loc)
            host = urllib.parse.urlsplit(url).hostname or ""
            if "pinterest." in host and not host.startswith("api."):
                return url
        raise RefError("short link did not resolve to a Pinterest page "
                       "(expired or invalid pin.it code)")


# --------------------------------------------------------------------------
# References


def _path_parts(ref: str) -> list | None:
    """Path segments of a Pinterest URL, or None if `ref` isn't a URL."""
    if "://" not in ref and not ref.startswith(("www.", "pinterest.")):
        return None
    if "://" not in ref:
        ref = "https://" + ref
    u = urllib.parse.urlsplit(ref)
    host = (u.hostname or "").lower()
    if "pinterest." not in host:
        raise RefError(f"not a Pinterest URL: {ref}")
    return [p for p in u.path.split("/") if p]


def is_short(ref: str) -> bool:
    return bool(re.match(r"^(https?://)?pin\.it/\w+", ref.strip()))


def parse_pin(ref: str) -> str:
    ref = ref.strip()
    if re.fullmatch(r"\d{5,25}", ref):
        return ref
    parts = _path_parts(ref)
    if parts and len(parts) >= 2 and parts[0] == "pin":
        pid = parts[1].split("--")[-1]  # /pin/some-slug--12345/ form
        if re.fullmatch(r"\d{5,25}", pid):
            return pid
        if pid.startswith("e1_"):
            raise RefError("opaque e1_ pin ID: Pinterest only issues these to "
                           "logged-out sessions and won't accept them back")
    if parts:
        try:
            board = parse_board(ref)
        except RefError:
            board = None
        if board:
            raise RefError(f"that's a board link ({board[0]}/{board[1]}), not a pin; "
                           f"use the board command")
        if parts[0] not in RESERVED:
            raise RefError(f"that's a profile link ({parts[0]}), not a pin; "
                           f"use the user, boards or saved command")
    raise RefError(f"can't find a numeric pin ID in: {ref}")


def parse_board(ref: str) -> tuple:
    """Return (username, slug, section_slug_or_None)."""
    ref = ref.strip()
    parts = _path_parts(ref)
    if parts is None:
        parts = [p for p in ref.split("/") if p]
    if len(parts) >= 2 and parts[0] not in RESERVED and not parts[1].startswith("_"):
        section = parts[2] if len(parts) >= 3 and not parts[2].startswith("_") else None
        return parts[0], urllib.parse.unquote(parts[1]), (
            urllib.parse.unquote(section) if section else None)
    raise RefError(f"expected a board URL or user/board-slug, got: {ref}")


def parse_user(ref: str) -> str:
    ref = ref.strip().lstrip("@")
    parts = _path_parts(ref)
    if parts is None:
        parts = [p for p in ref.split("/") if p]
    if parts and parts[0] not in RESERVED and re.fullmatch(r"[\w.\-]+", parts[0]):
        return parts[0]
    raise RefError(f"expected a username or profile URL, got: {ref}")


# --------------------------------------------------------------------------
# Slimming


def _abs(url: str | None) -> str | None:
    if not url:
        return None
    return url if url.startswith("http") else WEB + url


def best_image(images: dict | None) -> dict | None:
    if not images:
        return None
    for k in ("orig", "736x", "564x", "474x", "236x", "237x", "170x"):
        im = images.get(k)
        if isinstance(im, list):
            im = im[0] if im else None
        if im and im.get("url"):
            url = im["url"]
            if k != "orig":
                # Same hash under /originals/ serves the full-size upload.
                url = re.sub(r"/\d+x\d*/", "/originals/", url, count=1)
            out = {"url": url}
            if k == "orig" and im.get("width"):
                out.update(width=im["width"], height=im.get("height"))
            return out
    return None


def best_video(pin: dict) -> str | None:
    """Prefer an MP4 rendition; fall back to HLS. Looks in idea-pin pages too."""
    lists = []

    def walk(o, depth=0):
        if depth > 6:
            return
        if isinstance(o, dict):
            if isinstance(o.get("video_list"), dict):
                lists.append(o["video_list"])
            for v in o.values():
                walk(v, depth + 1)
        elif isinstance(o, list):
            for v in o:
                walk(v, depth + 1)

    walk({"videos": pin.get("videos"), "story": pin.get("story_pin_data")})
    renditions = [v for vl in lists for v in vl.values() if isinstance(v, dict) and v.get("url")]
    if not renditions:
        return None
    mp4 = [v for v in renditions if ".mp4" in v["url"]]
    pool = mp4 or renditions
    return max(pool, key=lambda v: v.get("width") or 0)["url"]


def slim_pin(p: dict) -> dict:
    pid = str(p.get("id") or "")
    numeric = pid.isdigit()
    board = p.get("board") or {}
    pinner = p.get("pinner") or p.get("native_creator") or {}
    username = pinner.get("username")
    if not username and pinner.get("profile_url"):
        username = pinner["profile_url"].rstrip("/").rsplit("/", 1)[-1]
    stats = ((p.get("aggregated_pin_data") or {}).get("aggregated_stats") or {})
    desc = (p.get("description") or p.get("closeup_unified_description")
            or p.get("closeup_description") or "").strip()
    return {
        "id": pid if numeric else None,
        "opaque_id": None if numeric else pid,
        "url": f"{WEB}/pin/{pid}/" if numeric else None,
        "title": (p.get("title") or p.get("grid_title") or "").strip(),
        "description": desc,
        "alt_text": p.get("alt_text") or p.get("auto_alt_text"),
        "image": best_image(p.get("images")),
        "video": best_video(p),
        "link": p.get("link"),
        "domain": p.get("domain"),
        "board": ({"name": board.get("name"), "url": _abs(board.get("url"))}
                  if board.get("url") else None),
        "pinner": username,
        "saves": stats.get("saves", p.get("repin_count")),
        "created_at": p.get("created_at"),
        "dominant_color": p.get("dominant_color"),
    }


def slim_board(b: dict) -> dict:
    owner = b.get("owner") or {}
    return {
        "id": str(b.get("id")),
        "name": b.get("name"),
        "url": _abs(b.get("url")),
        "owner": owner.get("username"),
        "description": (b.get("description") or "").strip(),
        "pin_count": b.get("pin_count"),
        "section_count": b.get("section_count"),
        "follower_count": b.get("follower_count"),
        "collaborative": b.get("is_collaborative"),
        "cover": b.get("image_cover_hd_url") or b.get("image_cover_url"),
    }


def slim_section(s: dict, board_url: str) -> dict:
    return {
        "id": str(s.get("id")),
        "title": s.get("title"),
        "slug": s.get("slug"),
        "url": f"{board_url.rstrip('/')}/{s.get('slug')}/",
        "pin_count": s.get("pin_count"),
    }


def slim_user(u: dict) -> dict:
    return {
        "id": str(u.get("id")),
        "username": u.get("username"),
        "url": f"{WEB}/{u.get('username')}/",
        "full_name": u.get("full_name"),
        "about": (u.get("about") or "").strip(),
        "website": u.get("website_url") or u.get("domain_url"),
        "followers": u.get("follower_count"),
        "following": u.get("following_count"),
        "boards": u.get("board_count"),
        "pins": u.get("pin_count"),
        "private": u.get("is_private_profile"),
    }


# --------------------------------------------------------------------------
# Commands


def cmd_pin(c: Client, a) -> dict:
    pid = parse_pin(c.expand_short(a.ref) if is_short(a.ref) else a.ref)
    rr = c.resource("PinResource", {"id": pid, "field_set_key": "detailed"},
                    f"/pin/{pid}/")
    return slim_pin(rr["data"])


def cmd_related(c: Client, a) -> list:
    pid = parse_pin(c.expand_short(a.ref) if is_short(a.ref) else a.ref)
    items = c.paged("RelatedPinFeedResource",
                    {"pin": pid, "add_vase": True, "field_set_key": "unauth_react"},
                    f"/pin/{pid}/", a.limit)
    return [slim_pin(p) for p in items]


def _board(c: Client, user: str, slug: str) -> dict:
    rr = c.resource("BoardResource",
                    {"username": user, "slug": slug, "field_set_key": "detailed"},
                    f"/{user}/{urllib.parse.quote(slug)}/")
    return rr["data"]


def _sections(c: Client, board: dict) -> list:
    rr = c.resource("BoardSectionsResource", {"board_id": board["id"]}, board["url"])
    return rr.get("data") or []


def cmd_board(c: Client, a) -> dict:
    ref = c.expand_short(a.ref) if is_short(a.ref) else a.ref
    user, slug, section = parse_board(ref)
    section = a.section or section
    b = _board(c, user, slug)
    out = {"board": slim_board(b), "section": None, "source": None, "pins": []}
    if section:
        if a.widget:
            raise RefError("--widget can't filter by section; drop one of them")
        secs = _sections(c, b)
        want = section.lower()
        match = next((s for s in secs if want in ((s.get("slug") or "").lower(),
                                                   (s.get("title") or "").lower())), None)
        if not match:
            names = ", ".join(s.get("slug") or "?" for s in secs) or "none"
            raise PinterestError(f"no section {section!r} on this board (sections: {names})")
        out["section"] = slim_section(match, out["board"]["url"])
        out["source"] = "section"
        items = c.paged("BoardSectionPinsResource", {"section_id": match["id"]},
                        out["section"]["url"].replace(WEB, ""), a.limit)
    elif a.widget:
        out["source"] = "widget"
        data = c.widget(f"boards/{urllib.parse.quote(user)}/"
                        f"{urllib.parse.quote(slug)}/pins/")
        items = (data.get("pins") or [])[:a.limit]
    else:
        out["source"] = "feed"
        items = c.paged("BoardFeedResource",
                        {"board_id": b["id"], "board_url": b["url"]},
                        b["url"], a.limit)
    out["pins"] = [slim_pin(p) for p in items]
    return out


def cmd_sections(c: Client, a) -> list:
    user, slug, _ = parse_board(c.expand_short(a.ref) if is_short(a.ref) else a.ref)
    b = _board(c, user, slug)
    return [slim_section(s, _abs(b["url"]) or "") for s in _sections(c, b)]


def cmd_boards(c: Client, a) -> list:
    user = parse_user(a.ref)
    items = c.paged("BoardsResource",
                    {"username": user, "privacy_filter": "all", "sort": "last_pinned_to",
                     "field_set_key": "profile_grid_item"},
                    f"/{user}/boards/", a.limit, want_type="board")
    return [slim_board(b) for b in items]


def cmd_user(c: Client, a) -> dict:
    user = parse_user(a.ref)
    rr = c.resource("UserResource", {"username": user, "field_set_key": "profile"},
                    f"/{user}/")
    return slim_user(rr["data"])


def cmd_saved(c: Client, a) -> list:
    user = parse_user(a.ref)
    items = c.paged("UserPinsResource", {"username": user}, f"/{user}/_saved/", a.limit)
    return [slim_pin(p) for p in items]


def cmd_search(c: Client, a) -> list:
    query = " ".join(a.query)
    src = f"/search/{a.scope}/?" + urllib.parse.urlencode({"q": query})
    items = c.paged("BaseSearchResource", {"query": query, "scope": a.scope},
                    src, a.limit, want_type=SEARCH_SCOPES[a.scope])
    slim = {"pin": slim_pin, "board": slim_board, "user": slim_user}[SEARCH_SCOPES[a.scope]]
    return [slim(x) for x in items]


# --------------------------------------------------------------------------
# Text output


def _trunc(s: str | None, n: int) -> str:
    s = re.sub(r"\s+", " ", s or "").strip()
    return s if len(s) <= n else s[:n - 1].rstrip() + "…"


def fmt_pin(p: dict, i: int | None = None, full: bool = False) -> str:
    head = f"{i}. " if i is not None else ""
    title = p["title"] or _trunc(p["description"], 60) or "(untitled)"
    ident = p["id"] or "opaque id"
    lines = [f"{head}{title}  [{ident}]"]
    pad = " " * len(head)
    if p["url"]:
        lines.append(f"{pad}{p['url']}")
    im = p["image"]
    if im:
        size = f" ({im['width']}x{im['height']})" if im.get("width") else ""
        lines.append(f"{pad}image {im['url']}{size}")
    if p["video"]:
        lines.append(f"{pad}video {p['video']}")
    meta = []
    if p["pinner"]:
        meta.append(p["pinner"])
    if p["board"]:
        meta.append(f"board \"{p['board']['name']}\" {p['board']['url']}")
    if p["saves"] is not None:
        meta.append(f"{p['saves']} saves")
    if p["link"]:
        meta.append(f"source {p['link']}")
    if meta:
        lines.append(pad + " · ".join(meta))
    desc = p["description"] if p["title"] and p["description"] != p["title"] else ""
    if desc:
        lines.append(pad + (re.sub(r"\s+", " ", desc) if full else _trunc(desc, 240)))
    if full and p["alt_text"]:
        lines.append(f"{pad}alt: {p['alt_text']}")
    return "\n".join(lines)


def fmt_board(b: dict, i: int | None = None) -> str:
    head = f"{i}. " if i is not None else ""
    pad = " " * len(head)
    lines = [f"{head}{b['name']}  ({b['pin_count']} pins, {b['section_count'] or 0} sections)",
             f"{pad}{b['url']}"]
    if b["description"]:
        lines.append(pad + _trunc(b["description"], 200))
    return "\n".join(lines)


def fmt_user(u: dict, i: int | None = None) -> str:
    head = f"{i}. " if i is not None else ""
    pad = " " * len(head)
    lines = [f"{head}{u['full_name'] or u['username']} (@{u['username']})  {u['url']}"]
    counts = [f"{u[k]} {k}" for k in ("followers", "following", "boards", "pins")
              if u.get(k) is not None]
    if counts:
        lines.append(pad + ", ".join(counts))
    if u["about"]:
        lines.append(pad + _trunc(u["about"], 200))
    if u.get("website"):
        lines.append(f"{pad}website {u['website']}")
    return "\n".join(lines)


def render(cmd: str, result, full: bool) -> str:
    if cmd == "pin":
        return fmt_pin(result, full=True)
    if cmd == "user":
        return fmt_user(result)
    if cmd == "board":
        parts = [fmt_board(result["board"])]
        if result["section"]:
            s = result["section"]
            parts.append(f"section: {s['title']} ({s['pin_count']} pins) {s['url']}")
        parts += [fmt_pin(p, i, full) for i, p in enumerate(result["pins"], 1)]
        return "\n\n".join(parts)
    if cmd == "sections":
        return "\n".join(f"{s['title']}  [{s['slug']}]  {s['pin_count']} pins  {s['url']}"
                         for s in result) or "(no sections)"
    fn = {"boards": fmt_board}.get(cmd)
    if not result:
        return "(no results)"
    if fn is None:
        kind = result[0]
        fn = (fmt_board if "section_count" in kind else
              fmt_user if "username" in kind else
              (lambda p, i: fmt_pin(p, i, full)))
    return "\n\n".join(fn(x, i) for i, x in enumerate(result, 1))


def summary(cmd: str, result) -> str:
    if cmd in ("pin", "user"):
        return "1 " + cmd
    if cmd == "board":
        pins = result["pins"]
        opaque = sum(1 for p in pins if not p["id"])
        note = f" ({opaque} with opaque ids)" if opaque else ""
        return f"{len(pins)} pins from {result['source']}{note}"
    noun = {"boards": "boards", "sections": "sections"}.get(cmd, "results")
    return f"{len(result)} {noun}"


# --------------------------------------------------------------------------
# Self-test (offline)


def self_test() -> int:
    checks = 0

    def eq(got, want):
        nonlocal checks
        assert got == want, f"{got!r} != {want!r}"
        checks += 1

    def raises(fn, *args):
        nonlocal checks
        try:
            fn(*args)
        except RefError:
            checks += 1
            return
        raise AssertionError(f"{fn.__name__}{args} did not raise")

    eq(parse_pin("99360735500167749"), "99360735500167749")
    eq(parse_pin("https://www.pinterest.com/pin/99360735500167749/"), "99360735500167749")
    eq(parse_pin("https://uk.pinterest.com/pin/99360735500167749/?mt=login"), "99360735500167749")
    eq(parse_pin("https://www.pinterest.co.uk/pin/some-slug--99360735500167749/"), "99360735500167749")
    eq(parse_pin("pinterest.com/pin/597571444322585367/sent/?invite_code=x"), "597571444322585367")
    raises(parse_pin, "https://www.pinterest.com/pin/e1_AfqPShz/")
    raises(parse_pin, "https://example.com/pin/123456789/")
    raises(parse_pin, "kentbrew")
    try:
        parse_pin("https://www.pinterest.com/kentbrew/adventures-at-pinterest/?invite_code=x")
        raise AssertionError("board URL accepted as pin")
    except RefError as e:
        assert "board link (kentbrew/adventures-at-pinterest)" in str(e), e
        checks += 1
    eq(parse_board("https://www.pinterest.com/pinterest/easy-%2B-chic-holiday-nail-ideas/"),
       ("pinterest", "easy-+-chic-holiday-nail-ideas", None))
    eq(parse_board("r_m_z_/zine-layout"), ("r_m_z_", "zine-layout", None))
    eq(parse_board("https://fr.pinterest.com/r_m_z_/zine-layout/olivias/"),
       ("r_m_z_", "zine-layout", "olivias"))
    raises(parse_board, "https://www.pinterest.com/kentbrew/")
    raises(parse_board, "https://www.pinterest.com/kentbrew/_saved/")
    raises(parse_board, "https://www.pinterest.com/search/pins/?q=x")
    eq(parse_user("@kentbrew"), "kentbrew")
    eq(parse_user("https://www.pinterest.com/kentbrew/_saved/"), "kentbrew")
    raises(parse_user, "https://www.pinterest.com/pin/123456/")
    eq(is_short("https://pin.it/1I8EjfvXA"), True)
    eq(is_short("pin.it/1I8EjfvXA"), True)

    eq(best_image({"564x": {"url": "https://i.pinimg.com/564x/d2/af/98/x.jpg"}}),
       {"url": "https://i.pinimg.com/originals/d2/af/98/x.jpg"})
    eq(best_image({"orig": {"url": "u", "width": 640, "height": 478}}),
       {"url": "u", "width": 640, "height": 478})
    eq(best_video({"videos": {"video_list": {
        "V_HLSV4": {"url": "a.m3u8", "width": 720},
        "V_720P": {"url": "b.mp4", "width": 720},
        "V_360P": {"url": "c.mp4", "width": 360}}}}), "b.mp4")
    eq(best_video({"story_pin_data": {"pages": [{"blocks": [{"video": {"video_list": {
        "V_EXP7": {"url": "d.mp4", "width": 1080}}}}]}]}}), "d.mp4")
    eq(best_video({"videos": None}), None)

    sp = slim_pin({"id": "e1_Abc", "type": "pin", "grid_title": "T", "images": {}})
    eq((sp["id"], sp["opaque_id"], sp["url"], sp["title"]), (None, "e1_Abc", None, "T"))
    sp = slim_pin({"id": "123456789", "board": {"name": "B", "url": "/u/b/"},
                   "pinner": {"profile_url": "https://www.pinterest.com/kentbrew/"},
                   "aggregated_pin_data": {"aggregated_stats": {"saves": 7}}})
    eq((sp["url"], sp["board"]["url"], sp["pinner"], sp["saves"]),
       ("https://www.pinterest.com/pin/123456789/", "https://www.pinterest.com/u/b/",
        "kentbrew", 7))
    assert "opaque id" in fmt_pin(slim_pin({"id": "e1_x", "images": {}}))
    checks += 1

    print(f"OK: pinterest.py self-test passed ({checks} checks)")
    return 0


# --------------------------------------------------------------------------
# CLI


def main(argv=None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    if "--self-test" in argv:
        return self_test()

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="machine-readable output")
    common.add_argument("--full", action="store_true", help="don't truncate descriptions")
    common.add_argument("--delay", type=float, default=0.5,
                        help="seconds between requests (default 0.5)")

    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument("--self-test", action="store_true", help="offline checks")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add(name, help_, ref_help, limit=None):
        p = sub.add_parser(name, help=help_, parents=[common])
        p.add_argument("ref", help=ref_help)
        if limit:
            p.add_argument("--limit", type=int, default=limit,
                           help=f"max items (default {limit})")
        return p

    add("pin", "one pin's details", "pin URL, pin.it link, or numeric ID")
    add("related", "similar pins (More like this)", "pin URL, pin.it link, or numeric ID", 25)
    b = add("board", "board details and its pins", "board URL or user/slug", 50)
    b.add_argument("--section", help="section slug or title")
    b.add_argument("--widget", action="store_true",
                   help="widget API: ~50 pins with numeric IDs (usable with pin/related)")
    add("sections", "list a board's sections", "board URL or user/slug")
    add("boards", "a user's public boards", "username or profile URL", 50)
    add("user", "a user's profile", "username or profile URL")
    add("saved", "a user's recently saved pins", "username or profile URL", 25)
    s = sub.add_parser("search", help="search pins, videos, boards, or users",
                       parents=[common])
    s.add_argument("query", nargs="+")
    s.add_argument("--scope", choices=sorted(SEARCH_SCOPES), default="pins")
    s.add_argument("--limit", type=int, default=25, help="max items (default 25)")

    a = ap.parse_args(argv)
    if getattr(a, "limit", 1) < 1:
        ap.error("--limit must be at least 1")
    c = Client(delay=a.delay)
    fn = globals()[f"cmd_{a.cmd}"]
    try:
        result = fn(c, a)
    except RefError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except PinterestError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if a.json:
        json.dump(result, sys.stdout, ensure_ascii=False, indent=1)
        sys.stdout.write("\n")
    else:
        print(render(a.cmd, result, a.full))
    print(summary(a.cmd, result), file=sys.stderr)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except BrokenPipeError:
        os._exit(0)
