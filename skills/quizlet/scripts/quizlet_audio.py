#!/usr/bin/env python3
"""Download Quizlet TTS audio for a set's cards.

    python3 quizlet_audio.py <set-url-or-id> --out ./audio [--side word|definition|both] [--slow] [--limit N]

Files are named ``<rank>_<side>_<slug>.mp3`` so they sort in set order.
Exit codes: 0 ok, 1 fetch failure, 2 unparseable URL/id, 3 curl_cffi missing.
"""

from __future__ import annotations

import argparse
import re
import sys
import unicodedata
from pathlib import Path

from fetcher import FetchError, Fetcher, describe, exit_code, parse_set_id
from quizlet_fetch import cards_from_items


def slugify(text: str, limit: int = 40) -> str:
    """Filesystem-safe ASCII slug that keeps words readable.

    Casefolding first spells out letters with no ASCII decomposition
    (``Spaß`` -> ``spass``); accents are then dropped (``Mädchen`` ->
    ``madchen``). Card text itself is never modified.
    """
    normalised = unicodedata.normalize("NFKD", text.casefold())
    stripped = normalised.encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^\w\s-]", "", stripped).strip()
    slug = re.sub(r"[\s_-]+", "-", slug)
    return slug[:limit].strip("-") or "card"


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("set", help="Quizlet set URL or numeric id")
    ap.add_argument("--out", default="./audio", help="output directory")
    ap.add_argument(
        "--side",
        choices=("word", "definition", "both"),
        default="word",
        help="which side's audio to fetch (default: word, i.e. the term)",
    )
    ap.add_argument(
        "--slow", action="store_true", help="fetch the 70%%-speed variant"
    )
    ap.add_argument(
        "--limit", type=int, default=0, help="stop after N cards (0 = all)"
    )
    args = ap.parse_args()

    try:
        set_id = parse_set_id(args.set)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.limit < 0:
        print("error: --limit must be 0 or more", file=sys.stderr)
        return 2

    try:
        fetcher = Fetcher()
        # Audio URLs only come from the webapi, so there is no page fallback.
        items = fetcher.get_studiable_items(set_id)
    except FetchError as exc:
        print(f"error: {describe(exc, f'set {set_id}')}", file=sys.stderr)
        return exit_code(exc)

    cards = cards_from_items(items, audio=True)
    if args.limit:
        cards = cards[: args.limit]

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    key = "tts_slow" if args.slow else "tts"
    sides = ("term", "definition") if args.side == "both" else (
        "term" if args.side == "word" else "definition",
    )

    written = skipped = failed = 0
    for rank, card in enumerate(cards, 1):
        for side in sides:
            urls = card.get(f"{'term' if side == 'term' else 'def'}_audio") or {}
            url = urls.get(key)
            if not url:
                skipped += 1
                continue
            name = f"{rank:03d}_{side}_{slugify(card[side])}.mp3"
            path = out_dir / name
            # Re-runs are cheap and resumable: never refetch what exists.
            if path.exists():
                skipped += 1
                continue
            try:
                path.write_bytes(fetcher.get(url).content)
                written += 1
            except FetchError as exc:
                print(f"  failed {name}: {exc}", file=sys.stderr)
                failed += 1

    print(
        f"{written} written, {skipped} skipped, {failed} failed -> {out_dir}",
        file=sys.stderr,
    )
    return 1 if failed and not written else 0


if __name__ == "__main__":
    raise SystemExit(main())
