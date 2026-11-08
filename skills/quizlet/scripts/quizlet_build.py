#!/usr/bin/env python3
"""Build and lint Quizlet import text.

Quizlet's import box takes plain text: a delimiter between term and
definition, another between cards. This turns TSV/JSON into that text and
flags cards that would break the import or are hard to memorise.

    python3 quizlet_build.py cards.tsv --check
    python3 quizlet_build.py cards.tsv --term-sep tab --card-sep newline
    python3 quizlet_build.py cards.json --check --strict

Input: TSV (term<tab>definition) or the JSON this skill's fetcher emits.
Exit codes: 0 ok, 1 unreadable input or --check errors, 2 missing/empty input.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

# Quizlet's documented import delimiters.
# https://help.quizlet.com/hc/en-us/articles/360029977151
TERM_SEPS = {"tab": "\t", "comma": ",", "dash": " - "}
CARD_SEPS = {"newline": "\n", "semicolon": ";\n"}
# What actually splits a card on import, per separator choice. Line breaks
# split cards whichever card separator is chosen, since Quizlet reads rows.
TERM_SEP_HAZARD = {"tab": "\t", "comma": ",", "dash": " - "}
CARD_SEP_HAZARD = {"newline": None, "semicolon": ";"}

# Heuristics, tuned to catch the failure modes that actually hurt recall.
LONG_DEFINITION = 120       # chars; past this a card tests reading, not recall
ENUMERATION_ITEMS = 4       # comma/semicolon-separated items on one side
LIST_MARKERS = re.compile(r"(?:^|\s)(?:\d+[.)]|[-*\u2022])\s")
_SEP_LABEL = {"\t": "a tab", ",": "a comma", " - ": "' - '", ";": "a semicolon"}


class InputError(Exception):
    """The input file could not be read as cards."""


def _text(value) -> str:
    return "" if value is None else str(value)


def load_cards(path: Path) -> list[dict[str, str]]:
    """Read TSV or JSON into [{term, definition}]."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise InputError(f"{path}: cannot read ({type(exc).__name__})") from None
    if path.suffix.lower() == ".json":
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise InputError(f"{path}: invalid JSON ({exc})") from None
        if not isinstance(data, list) or not all(isinstance(c, dict) for c in data):
            raise InputError(f"{path}: expected a JSON list of card objects")
        return [
            {"term": _text(c.get("term")), "definition": _text(c.get("definition"))}
            for c in data
        ]
    cards = []
    for line_no, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        if "\t" not in line:
            raise InputError(f"{path}:{line_no}: no tab separator in TSV line")
        term, definition = line.split("\t", 1)
        cards.append({"term": term.strip(), "definition": definition.strip()})
    return cards


def _count_items(text: str) -> int:
    parts = [p for p in re.split(r"[,;]", text) if p.strip()]
    return len(parts)


def lint(
    cards: list[dict[str, str]], term_sep: str = "tab", card_sep: str = "newline"
) -> list[tuple[int, str, str]]:
    """Return (card_number, severity, message) for questionable cards.

    Severity is 'error' for things that break the import or the set, and
    'warn' for things that merely make recall harder. Separator checks follow
    the delimiters the import text will actually use.
    """
    problems: list[tuple[int, str, str]] = []
    seen_terms: dict[str, int] = {}
    hazards = [h for h in (TERM_SEP_HAZARD[term_sep], CARD_SEP_HAZARD[card_sep]) if h]

    for n, card in enumerate(cards, 1):
        term = card["term"].strip()
        definition = card["definition"].strip()

        if not term:
            problems.append((n, "error", "empty term"))
        if not definition:
            problems.append((n, "error", "empty definition"))

        # A duplicated term makes two cards compete for one cue: the classic
        # interference problem. Quizlet will happily import both.
        key = term.casefold()
        if term and key in seen_terms:
            problems.append(
                (n, "error", f"duplicate term (also card {seen_terms[key]})")
            )
        elif term:
            seen_terms[key] = n

        if len(definition) > LONG_DEFINITION:
            problems.append(
                (n, "warn", f"definition is {len(definition)} chars; split it")
            )
        if _count_items(definition) >= ENUMERATION_ITEMS:
            problems.append(
                (n, "warn", "definition is an enumeration; one item per card")
            )
        if LIST_MARKERS.search(definition):
            problems.append((n, "warn", "definition contains a list; split it"))

        # Anything that matches a delimiter silently splits the card on import.
        for side, text in (("term", term), ("definition", definition)):
            if "\n" in text or "\r" in text:
                problems.append((n, "error", f"{side} contains a line break"))
            for hazard in hazards:
                if hazard in text:
                    problems.append((
                        n, "error",
                        f"{side} contains {_SEP_LABEL[hazard]}, which is a "
                        "delimiter here; use --term-sep tab --card-sep newline "
                        "or edit the card",
                    ))

    return problems


def build(cards, term_sep: str, card_sep: str) -> str:
    rows = [f"{c['term'].strip()}{term_sep}{c['definition'].strip()}" for c in cards]
    return card_sep.join(rows)


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("input", help="cards.tsv or cards.json")
    ap.add_argument(
        "--term-sep", choices=sorted(TERM_SEPS), default="tab",
        help="delimiter between term and definition (default: tab)",
    )
    ap.add_argument(
        "--card-sep", choices=sorted(CARD_SEPS), default="newline",
        help="delimiter between cards (default: newline)",
    )
    ap.add_argument("--check", action="store_true", help="lint and report")
    ap.add_argument(
        "--strict", action="store_true", help="with --check, warnings also fail"
    )
    ap.add_argument("--out", help="write import text here instead of stdout")
    args = ap.parse_args()

    path = Path(args.input)
    if not path.is_file():
        print(f"error: {path} not found", file=sys.stderr)
        return 2
    try:
        cards = load_cards(path)
    except InputError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if not cards:
        print("error: no cards found", file=sys.stderr)
        return 2

    if args.check:
        problems = lint(cards, args.term_sep, args.card_sep)
        errors = [p for p in problems if p[1] == "error"]
        warns = [p for p in problems if p[1] == "warn"]
        for n, severity, message in problems:
            label = cards[n - 1]["term"].strip()[:40] or "(empty)"
            print(f"{severity:5} card {n:>3} [{label}]: {message}", file=sys.stderr)
        print(
            f"{len(cards)} cards, {len(errors)} error(s), {len(warns)} warning(s)",
            file=sys.stderr,
        )
        if errors or (args.strict and warns):
            return 1
        if not args.out:
            return 0

    text = build(cards, TERM_SEPS[args.term_sep], CARD_SEPS[args.card_sep])
    if args.out:
        try:
            Path(args.out).write_text(text, encoding="utf-8")
        except OSError as exc:
            print(f"error: cannot write {args.out} ({type(exc).__name__})", file=sys.stderr)
            return 1
        print(f"wrote {len(cards)} cards -> {args.out}", file=sys.stderr)
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
