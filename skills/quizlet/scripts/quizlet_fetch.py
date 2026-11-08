#!/usr/bin/env python3
"""Fetch a Quizlet set's cards, or list the sets in a folder/class.

    python3 quizlet_fetch.py <set-url-or-id> [--json|--tsv|--md] [--audio] [--api-only]
    python3 quizlet_fetch.py <folder-or-class-url> [--json|--tsv]

Cards come from Quizlet's webapi first (paged, with a total to check
against), then from the set's server-rendered page if the webapi is refused.

Exit codes: 0 ok, 1 fetch failure, 2 unparseable URL/id, 3 curl_cffi missing.
Requires the ``curl_cffi`` Python package, plus fetcher.py and container.py
alongside it.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from typing import Any

from container import container_kind, list_sets
from fetcher import FetchError, Fetcher, describe, exit_code, parse_set_id

_NEXT_DATA_RE = re.compile(
    r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>',
    re.DOTALL,
)
_LINE_BREAKS = re.compile(r"\s*(?:\r\n|\r|\n)+\s*")


def _side_text(side: dict[str, Any]) -> tuple[str, str | None, dict[str, str]]:
    """Return (text, language_code, audio_urls) for one card side."""
    audio: dict[str, str] = {}
    for media in side.get("media") or []:
        if media.get("type") == 1:
            if media.get("ttsUrl"):
                audio["tts"] = media["ttsUrl"]
            if media.get("ttsSlowUrl"):
                audio["tts_slow"] = media["ttsSlowUrl"]
            return media.get("plainText") or "", media.get("languageCode"), audio
        if media.get("type") == 2:
            return "[IMAGE]", None, audio
    return "", None, audio


def cards_from_items(items: list[dict[str, Any]], *, audio: bool = False):
    """Normalise Quizlet studiableItem records into term/definition dicts.

    Sorted by ``rank`` so the output matches the set's on-page order.
    """
    cards = []
    for item in sorted(items, key=lambda i: i.get("rank") or 0):
        card: dict[str, Any] = {"term": "", "definition": ""}
        for side in item.get("cardSides") or []:
            text, lang, urls = _side_text(side)
            label = side.get("label")
            if label == "word":
                card["term"], card["term_lang"] = text, lang
                if audio and urls:
                    card["term_audio"] = urls
            elif label == "definition":
                card["definition"], card["def_lang"] = text, lang
                if audio and urls:
                    card["def_audio"] = urls
        cards.append(card)
    return cards


def cards_from_page(html: str):
    """Pull cards out of the server-rendered page's redux hydration payload.

    Returns None if the payload isn't where we expect it.
    """
    match = _NEXT_DATA_RE.search(html)
    if not match:
        return None
    try:
        props = json.loads(match.group(1))["props"]["pageProps"]
        redux = props.get("dehydratedReduxStateKey")
        if redux is None:
            return None
        state = json.loads(redux) if isinstance(redux, str) else redux
        items = (
            state.get("studyModesCommon", {})
            .get("studiableData", {})
            .get("studiableItems", [])
        )
    except (KeyError, ValueError, TypeError, AttributeError):
        return None
    return items or None


def flatten(text: str, line_break: str) -> str:
    """Make card text safe for one-row-per-card formats.

    Line breaks become ``line_break`` and tabs become spaces, so a multi-line
    definition can't split into extra TSV rows or break a Markdown table.
    """
    return _LINE_BREAKS.sub(line_break, text.strip()).replace("\t", " ")


def emit(cards, fmt: str) -> None:
    if fmt == "tsv":
        for c in cards:
            print(f"{flatten(c['term'], ' / ')}\t{flatten(c['definition'], ' / ')}")
    elif fmt == "md":
        print("| Term | Definition |")
        print("| --- | --- |")
        for c in cards:
            term = flatten(c["term"], "<br>").replace("|", "\\|")
            definition = flatten(c["definition"], "<br>").replace("|", "\\|")
            print(f"| {term} | {definition} |")
    else:
        print(json.dumps(cards, ensure_ascii=False, indent=2))


def fetch_items(set_id: int, fetcher: Fetcher, *, api_only: bool = False):
    """Return a set's studiableItems: webapi first, server-rendered page second.

    Raises the webapi's FetchError when both routes fail, since its diagnosis
    (404, private, Cloudflare) is the more useful one.
    """
    try:
        items = fetcher.get_studiable_items(set_id)
    except FetchError as exc:
        # 404 and a private set are final answers; the page won't differ.
        final = exc.status == 404 or (exc.status == 403 and not exc.blocked)
        if api_only or final:
            raise
        print(f"webapi failed ({describe(exc)}); trying the set page", file=sys.stderr)
        try:
            # Fresh session: one refused request can taint the next in the
            # same session.
            items = cards_from_page(Fetcher().get_set_page(set_id))
        except FetchError:
            raise exc from None
        if items is None:
            raise exc
        print("warning: card count not verified (page fallback)", file=sys.stderr)
        return items
    total = fetcher.last_total
    if total is not None and len(items) < total:
        print(f"warning: got {len(items)} of {total} cards", file=sys.stderr)
    return items


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("set", help="Quizlet set, folder, or class URL (or set id)")
    ap.add_argument("--json", dest="fmt", action="store_const", const="json")
    ap.add_argument("--tsv", dest="fmt", action="store_const", const="tsv")
    ap.add_argument("--md", dest="fmt", action="store_const", const="md")
    ap.add_argument(
        "--audio", action="store_true", help="include Quizlet TTS URLs per side"
    )
    ap.add_argument(
        "--api-only",
        action="store_true",
        help="use only the webapi; don't fall back to the set page",
    )
    args = ap.parse_args()

    kind = container_kind(args.set)
    set_id = None
    if not kind:
        try:
            set_id = parse_set_id(args.set)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    try:
        fetcher = Fetcher()
    except FetchError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return exit_code(exc)

    # Folders and classes are containers: list their sets instead of
    # pretending they hold cards.
    if kind:
        try:
            sets = list_sets(args.set, fetcher)
        except FetchError as exc:
            print(f"error: {describe(exc, kind)}", file=sys.stderr)
            return exit_code(exc)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if not sets:
            print(f"error: {kind} lists no public sets", file=sys.stderr)
            return 1
        print(f"{kind}: {len(sets)} set(s)", file=sys.stderr)
        if args.fmt in (None, "json"):
            print(json.dumps(sets, ensure_ascii=False, indent=2))
        else:
            for s in sets:
                terms = s["num_terms"] if s["num_terms"] is not None else "?"
                print(f"{s['id']}\t{terms}\t{flatten(s['title'] or '', ' ')}")
        return 0

    try:
        items = fetch_items(set_id, fetcher, api_only=args.api_only)
    except FetchError as exc:
        print(f"error: {describe(exc, f'set {set_id}')}", file=sys.stderr)
        return exit_code(exc)

    cards = cards_from_items(items, audio=args.audio)
    if not cards:
        print("error: set returned zero cards", file=sys.stderr)
        return 1

    print(f"{len(cards)} cards", file=sys.stderr)
    emit(cards, args.fmt or "json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
