#!/usr/bin/env python3
"""Parse a Quizlet set from text captured off a rendered set page.

FALLBACK ONLY. Prefer quizlet_fetch.py; use this when curl_cffi is
unavailable or the set is private or login-walled. Feed it the page's visible
text (desktop_preview reads, or document.body.innerText via browser_exec),
concatenated if you needed several chunks.

    python3 quizlet_parse.py <dumped-text-file> [--json|--tsv|--md]

Exit codes: 0 ok (count matches), 1 no card list found or count mismatch,
2 missing input file. Standard library only.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

from quizlet_fetch import emit

FOOTER = "About us"
_ANCHOR = re.compile(r"Terms in this set \((\d+)\)")


def parse(text: str) -> tuple[int, list[dict[str, str]]] | None:
    """Return (expected_count, cards), or None if the anchor is missing."""
    match = _ANCHOR.search(text)
    if not match:
        return None
    expected = int(match.group(1))
    body = text[match.end():]
    cut = body.find("\n" + FOOTER + "\n")
    if cut != -1:
        body = body[:cut]
    lines = [ln.strip() for ln in body.split("\n") if ln.strip()]
    cards = [
        {"term": lines[i], "definition": lines[i + 1]}
        for i in range(0, len(lines) - 1, 2)
    ]
    return expected, cards


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("input", help="text file holding the captured page text")
    ap.add_argument("--json", dest="fmt", action="store_const", const="json")
    ap.add_argument("--tsv", dest="fmt", action="store_const", const="tsv")
    ap.add_argument("--md", dest="fmt", action="store_const", const="md")
    args = ap.parse_args()

    path = Path(args.input)
    if not path.is_file():
        print(f"error: {path} not found", file=sys.stderr)
        return 2
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        print(f"error: cannot read {path} ({type(exc).__name__})", file=sys.stderr)
        return 1

    parsed = parse(text)
    if parsed is None:
        print(
            "error: no 'Terms in this set (N)' anchor found; the page never "
            "finished rendering, or the set is private and the browser isn't "
            "logged in",
            file=sys.stderr,
        )
        return 1
    expected, cards = parsed

    # The header count is free validation; always let it run.
    if len(cards) != expected:
        print(
            f"WARNING: parsed {len(cards)} cards, header says {expected}. "
            "A card probably wrapped onto extra lines; check by hand.",
            file=sys.stderr,
        )
        status = 1
    else:
        print(f"OK: {len(cards)}/{expected} cards", file=sys.stderr)
        status = 0

    emit(cards, args.fmt or "json")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
