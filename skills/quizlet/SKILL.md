---
name: quizlet
description: "Fetch Quizlet sets, folders, classes, and TTS audio."
version: 2.1.0
author: Clover Levens (cl0vrfi3ld), Hermes Agent
license: MIT
platforms: [linux, macos, windows]
metadata:
  hermes:
    tags: [Education, Studying, Quizlet, Flashcards, Study, Vocab, Scraping, Cloudflare, Anki, TTS]
    related_skills: [obsidian]
    requires_toolsets: [terminal]
---

# Quizlet

Fetch flashcards, folder and class set lists, and TTS pronunciation audio from Quizlet, or format local cards for Quizlet's web importer. Quizlet sits behind Cloudflare TLS fingerprinting, so standard HTTP clients and `web_extract` fail with HTTP 403. The bundled scripts use the `curl_cffi` Python package (`impersonate="chrome"`) to reproduce Chrome's TLS handshake against Quizlet's internal `webapi/3.4` endpoints, falling back to the server-rendered set page, with a browser-based parser for private or login-walled sets.

## When to Use

- The user shares a Quizlet set, folder, or class link (or numeric set ID) and wants its cards, set list, or audio.
- The user asks to find Quizlet sets on a topic and export them to JSON, Anki (`.tsv`), or Obsidian (`.md`).
- The user wants to turn local notes or vocabulary into a Quizlet-ready import file.
- Another workflow needs flashcards as input or output, such as note-taking (`obsidian`). Use `--json` for machine-readable handoff.
- Don't use for: running interactive flashcard quizzes once the cards are already local.

## Prerequisites

Python 3.9 or newer. Fetching and audio need the `curl_cffi` Python package installed for the same interpreter `terminal` runs as `python3`; without it those scripts exit `3`. Public sets, folders, and classes need no Quizlet account, cookies, or API key. `quizlet_build.py`, `quizlet_parse.py`, and the self-test use only the standard library.

## How to Run

Run the bundled CLI scripts directly via `terminal` (do not read the script source into context unless extending them):

```bash
python3 ${HERMES_SKILL_DIR}/scripts/quizlet_fetch.py <set-url-or-id>
```

If the skill-directory variable is not substituted (when `skills.template_vars` is `false`), use `skill_dir` from the `skill_view` response. On Windows, use `python` or `py` instead of `python3`.

### Bundled Scripts

| Script | Role | Interface |
|---|---|---|
| `scripts/quizlet_fetch.py` | Primary CLI | Fetches a set's cards or lists the sets in a folder/class (`--json`, `--tsv`, `--md`, `--audio`, `--api-only`). |
| `scripts/quizlet_audio.py` | Audio CLI | Downloads per-side TTS MP3s (`--out`, `--side word\|definition\|both`, `--slow`, `--limit N`). |
| `scripts/quizlet_build.py` | Import CLI | Validates TSV/JSON cards against the chosen delimiters (`--check`, `--strict`) and emits Quizlet web-import text (`--term-sep`, `--card-sep`, `--out`). |
| `scripts/quizlet_parse.py` | Fallback CLI | Parses visible page text captured from a logged-in browser (`--json`, `--tsv`, `--md`). |
| `scripts/self_test.py` | Offline check | Exercises every script against a fake HTTP session; no network or `curl_cffi` needed. |
| `scripts/fetcher.py` | Library only | `Fetcher` session (`curl_cffi` Chrome impersonation + jittered backoff), `FetchError`, `describe`, `parse_set_id`, `set_url`. |
| `scripts/container.py` | Library only | Folder (`folder_sets`) and class (`class_sets`, `class_set_ids`, `sets_by_id`) contents; container URL detection (`container_kind`). |

## Quick Reference

`scripts/<name>.py` below is short for `python3 ${HERMES_SKILL_DIR}/scripts/<name>.py`.

```bash
scripts/quizlet_fetch.py <set-url-or-id>                  # fetch cards as JSON (default)
scripts/quizlet_fetch.py <set-url-or-id> --audio          # include TTS URLs per side in JSON
scripts/quizlet_fetch.py <set-url-or-id> --tsv            # Anki-ready term<tab>definition, one row per card
scripts/quizlet_fetch.py <set-url-or-id> --md             # Markdown table, pipes escaped
scripts/quizlet_fetch.py <set-url-or-id> --api-only       # webapi only; no set-page fallback
scripts/quizlet_fetch.py <folder-or-class-url>            # list sets in a folder or class (JSON or --tsv)
scripts/quizlet_audio.py <set-url-or-id> --out ./audio    # download term TTS MP3s (normal speed)
scripts/quizlet_audio.py <set-url-or-id> --out ./audio --side both --slow --limit 20
scripts/quizlet_build.py cards.tsv --check --out import.txt
scripts/quizlet_build.py cards.json --check --term-sep dash --card-sep semicolon
scripts/quizlet_parse.py dumped_page.txt --json           # parse browser-captured text (fallback)
scripts/self_test.py                                      # offline checks
```

All CLI scripts send structured data to `stdout` and diagnostics (`75 cards`, `folder: 12 set(s)`, warnings, errors) to `stderr`. For large sets, redirect `stdout` to a file (`> cards.json`) so tool output truncation never clips card records while `stderr` still shows the count. Exit codes: `0` success, `1` fetch or validation failure, `2` unparseable URL/ID or missing input file, `3` `curl_cffi` not installed.

`--json` keeps card text exactly as Quizlet stores it, line breaks included. `--tsv` turns line breaks inside a card into ` / ` and tabs into spaces so every card stays on one row; `--md` turns line breaks into `<br>`.

### URL Anatomy & Data Model

A **set** is the only object that holds cards: an ordered list of items, each with a `word` (term) side and a `definition` side. Everything else is a container of sets or a UI view over one set:

```
https://quizlet.com/<set-id>/cell-biology-unit-1-flash-cards/?i=<share>&x=<share>
                    └─ set id └─ slug (decorative)            └─ share tracking
https://quizlet.com/en-gb/<set-id>/...           optional locale prefix
https://quizlet.com/user/<name>/folders/<slug>   folder
https://quizlet.com/class/<class-id>             class
```

- **Set URLs:** only the numeric `<set-id>` matters. The slug, study-mode suffix (`/flashcards`, `/learn`, `/test`, `/match`), locale prefix (`/de/`, `/en-gb/`), and share-tracking query parameters (`?i=`, `?x=`) can all be ignored. `https://quizlet.com/<set-id>/x/` (`set_url(set_id)` in `scripts/fetcher.py`) redirects to the canonical URL.
- **Containers vs sets:** `/class/<class-id>` contains digits but is a class, not a set. `container_kind(url)` returns `'folder'`, `'class'`, or `None`; always check it before `parse_set_id(url)` when handling arbitrary URLs (`quizlet_fetch.py` does this automatically).

### JSON Output (`--json`)

| Target | Field | Type | Meaning |
|---|---|---|---|
| Set cards | `term` | string | Term-side (`label == "word"`) plain text, or `"[IMAGE]"` if image-only. |
| Set cards | `term_lang` | string \| null | Quizlet language code for the term (e.g. `"en"`, `"de"`). |
| Set cards | `definition` | string | Definition-side (`label == "definition"`) plain text, or `"[IMAGE]"`. |
| Set cards | `def_lang` | string \| null | Quizlet language code for the definition. |
| Set cards | `term_audio` | object | Added with `--audio`: `{"tts": "<url>", "tts_slow": "<url>"}` when available. |
| Set cards | `def_audio` | object | Added with `--audio`: `{"tts": "<url>", "tts_slow": "<url>"}` when available. |
| Container | `id` | int | Numeric set ID (pass back to `quizlet_fetch.py` or `Fetcher`). |
| Container | `title` | string \| null | Set title (`null` if metadata lookup failed on a class). |
| Container | `num_terms` | int \| null | Card count reported by the set record. |
| Container | `url` | string \| null | Canonical `_webUrl` for the set. |
| Container | `creator_id` | int \| null | Numeric Quizlet user ID of the set author. |

## Procedure

1. **Resolve or discover the target URL.** If the user provides a URL or set ID, pass it directly to `quizlet_fetch.py`. If the user provides only a topic or course name, run `web_search(query='site:quizlet.com "<topic>" flash cards')` and pass candidate URLs to `quizlet_fetch.py` (never pass Quizlet URLs to `web_extract`, which hits Cloudflare 403). Done when you have at least one set ID or container URL.
2. **Fetch cards or enumerate the container.**
   - **Single set:** run `quizlet_fetch.py <set>` (default `--json`, or `--tsv` / `--md`, plus `--audio` if TTS URLs are needed). It asks the webapi first and only falls back to the set page if the webapi is refused. Done when the command exits `0` and `stderr` prints `<N> cards` with no `warning: got M of N cards` line. If `stderr` says `card count not verified (page fallback)`, report the count as unverified.
   - **Folder or class (plan -> filter -> fetch):** run `quizlet_fetch.py <container-url>` first to inspect the container's set list (`id`, `title`, `num_terms`). Filter to the sets the user actually wants before fetching cards, or batch-fetch them in Python with a single shared `Fetcher(delay=0.5)` session (see below). Done when every target set is fetched and its card count matches `num_terms`.
3. **Branch on non-zero exit codes.**
   - On exit `3`, `curl_cffi` is missing. Tell the user to install the `curl_cffi` Python package for the interpreter `terminal` uses, or use the authenticated browser fallback below.
   - On exit `2`, check the URL shape with `container_kind(url)` and `parse_set_id(url)`, or verify the input file path for `quizlet_build.py` / `quizlet_parse.py`.
   - On exit `1` with `error: set <id> does not exist` (HTTP 404), report that the set ID is dead and stop.
   - On exit `1` with `error: <kind> lists no public sets`, report that the folder or class is empty or contains only private sets.
   - On exit `1` with `blocked by Cloudflare`, the set may well be public: Cloudflare is throttling this connection. Wait a few minutes and rerun once; if it is still blocked, tell the user rather than retrying in a loop.
   - On exit `1` with `error: set <id> is private or login-walled` (Quizlet's own HTTP 403), switch to the authenticated browser fallback below.
4. **Download audio (`quizlet_audio.py`) or build import text (`quizlet_build.py`) when requested.**
   - **Audio:** run `quizlet_audio.py <set> --out <dir> [--side word|definition|both] [--slow] [--limit N]`. Files are named `<rank:03d>_<side>_<slug>.mp3` (e.g. `002_term_der-spass.mp3`, where `<side>` is `term` or `definition` and `<slug>` is ASCII-folded). Existing files are skipped so interrupted runs resume cleanly. Done when `stderr` reports `0 failed`.
   - **Import text (write -> validate -> emit):** write cards as TSV (`term<tab>definition`) or fetcher JSON, then run `quizlet_build.py <input> --check --out import.txt`, passing the same `--term-sep` / `--card-sep` the user will choose in Quizlet. If `--check` exits `1`, inspect each `error card <N> [<term>]: <message>` line on `stderr` (empty side, duplicate term, line break, or a character that matches the chosen delimiter), fix the input, and re-run `--check` until it exits `0`. Tell the user to paste `import.txt` into Quizlet's web UI (`Create` -> `Flashcard set` -> `Import`, website-only) with matching delimiters (default: tab + newline) and to set the term and definition languages before saving so Quizlet attaches the right TTS voices. Done when `--check` exits `0` and `import.txt` is written.

### Batching a folder or class in Python

When fetching multiple sets from a container, import the helpers in `scripts/` and share one `Fetcher(delay=0.5)` session so cookies, connections, and backoff state are reused. `fetch_items` is the same webapi-then-page logic the CLI uses:

```python
import sys
sys.path.insert(0, "${HERMES_SKILL_DIR}/scripts")

from container import class_set_ids, folder_sets, parse_class_id
from fetcher import FetchError, Fetcher, describe
from quizlet_fetch import cards_from_items, fetch_items

fetcher = Fetcher(delay=0.5)  # retries 403/429/500/502/503/504 with jittered backoff

# Folders embed full set metadata in the folder page HTML (1 request)
for s in folder_sets("https://quizlet.com/user/<name>/folders/<slug>", fetcher):
    try:
        cards = cards_from_items(fetch_items(s["id"], fetcher), audio=True)
    except FetchError as exc:
        print(describe(exc, f"set {s['id']}"))

# Classes: call class_set_ids() directly to skip N per-set metadata lookups
for set_id in class_set_ids(parse_class_id("https://quizlet.com/class/<class-id>/"), fetcher):
    cards = cards_from_items(fetch_items(set_id, fetcher))
```

### Authenticated browser fallback (`quizlet_parse.py`)

For private or login-walled sets, or when `curl_cffi` can't be installed, read the rendered set page in a browser that holds the user's logged-in Quizlet session and parse its visible text:

1. **Open the set URL.** In Hermes Desktop, use `desktop_preview(action="open", url="<set URL>")`. Elsewhere, use `browser_exec` (`new_tab("<set URL>")`, then `wait_for_load()`). If the browser isn't logged in to Quizlet, a private set won't render and step 3 reports a missing anchor; ask the user to log in there first.
2. **Let the page settle.** Wait about 20 seconds for ad and tracker scripts, then dismiss any cookie or promo banner. In Desktop, send `Escape` to `body` once (`drive_preview(action="press", key="Escape", selector="body")`).
3. **Capture the visible text to a file in `$TMPDIR`.** In Desktop, read in chunks (`desktop_preview(action="read", start=0, count=5000)`, advancing `start` until past the `About us` footer) and join them. With `browser_exec`, `js("document.body.innerText")` returns it in one call.
4. **Parse it.** Run `python3 ${HERMES_SKILL_DIR}/scripts/quizlet_parse.py <dumped-text-file> [--json|--tsv|--md]`. The parser skips UI noise before `Terms in this set (N)`, stops at `About us`, pairs alternating non-empty lines into `{term, definition}`, and checks `len(cards) == N`. If it exits `1` with `WARNING: parsed M cards, header says N`, inspect the dumped text file with `read_file`. If the card list simply stops early, the page hasn't rendered every card (a logged-out page can show about half): scroll to the end of the list or expand it, then capture again. If a card wrapped onto extra lines, join the wrapped line. Re-run until it exits `0` with `OK: N/N cards`.

Endpoint URLs, pagination tokens and payload paths are in `references/endpoints.md`; read it only when extending the scripts or when a payload seems to have changed.

## Pitfalls

- **Custom headers with `curl_cffi` trigger immediate HTTP 403s:** `curl_cffi` pairs its Chrome TLS fingerprint with Chrome's matching header set and order; overriding `User-Agent` or other headers desynchronises the two. Always call `Fetcher.get()` without custom browser headers.
- **Cloudflare 403s are not private sets:** Cloudflare refuses bursts and some fingerprints with an HTML 403 page, and it refuses set pages more readily than the webapi. Bursts of refused requests from one connection can get later requests refused too, even fresh ones. The scripts report these as `blocked by Cloudflare`, separately from Quizlet's own JSON 403 for private sets. Wait rather than hammering, and keep `Fetcher(delay=0.5)` for batches.
- **Plain HTTP clients (`urllib`, `requests`, `curl`, `web_extract`), Wayback, and minimal-sandbox Playwright fail:** Cloudflare rejects non-browser TLS handshakes on both HTML pages and `webapi/3.4/*` (returning 403 or Captcha HTML even for Googlebot/bingbot UAs), Wayback does not archive set pages, and headless Chromium in minimal sandboxes often lacks `libnspr4`/`libnss3`/`libgbm`. Always use `Fetcher` or the authenticated browser fallback.
- **`class_sets()` makes `1 + N` requests before fetching any cards:** `webapi/3.4/sets` rejects all bulk queries with HTTP 400, so `sets_by_id()` costs one request per set. Use `class_sets()` only when you need a table of set titles; when batch-fetching cards for a class, call `class_set_ids()` and fetch each set with `fetch_items`.
- **`desktop_preview(action="read")` times out on a fresh Quizlet tab:** heavy ad and tracker requests block the initial read until the page receives an interaction. Send `Escape` to `body` once via `drive_preview` instead of re-opening the tab; subsequent reads succeed. Both tools exist only in Hermes Desktop sessions.
- **Delimiters in card text split cards on import:** vocabulary entries often contain commas, hyphens, semicolons, or line breaks. Keep `quizlet_build.py`'s default `--term-sep tab --card-sep newline` and run `--check` with the delimiters you will actually use. It exits `1` on empty sides, duplicate terms (case-insensitive), line breaks, and any character that matches the chosen delimiters, and warns on definitions over 120 chars or 4+ comma/semicolon list items, which fail only under `--strict`. Fetcher JSON keeps Quizlet's line breaks, so cards from it may need joining before they pass.
- **Image-only sides, mixed term shapes, and unsafe set titles:** image-only sides (`media` type `2` without type `1`) emit `"[IMAGE]"` and have no `ttsUrl`; one set often mixes lemmas, noun plurals, and verb principal parts on the term side; and set titles regularly contain slashes or emoji. Inspect a card sample before transforming terms, and name local files by numeric `set_id` or `slugify()`.

## Verification

```bash
# 1. Offline: every script against a fake HTTP session (no network, no curl_cffi)
python3 ${HERMES_SKILL_DIR}/scripts/self_test.py

# 2. Online (requires curl_cffi): fetch a public set found with web_search
python3 ${HERMES_SKILL_DIR}/scripts/quizlet_fetch.py <set-url-or-id> --tsv
```

Expect `OK: quizlet self-test passed (...)` and exit `0` from the self-test, and `<N> cards` on `stderr` (with no `warning:` line) plus one tab-separated `term\tdefinition` row per card on `stdout` from `quizlet_fetch.py`.
