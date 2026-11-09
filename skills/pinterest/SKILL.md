---
name: pinterest
description: "Read public Pinterest pins, boards, search and similar pins."
version: 0.1.0
author: Clover Levens (cl0vrfi3ld), Hermes Agent
license: MIT
platforms: [linux, macos, windows]
metadata:
  hermes:
    tags: [Search, Pinterest, Moodboard, Inspiration, Images, Design, Scraping]
    related_skills: []
    requires_toolsets: [terminal]
---

# Pinterest

Read public pins, boards, board sections, profiles, search results and "More like this" related pins. The bundled script uses only the Python standard library. It calls the same unauthenticated web resource API that pinterest.com uses for logged-out visitors, plus the embed widget API, and never sends a write request. There is no login, so private profiles and secret boards are unavailable through this skill. The official v5 API needs an approved OAuth app and isn't used.

## When to Use

- The user shares a pin, board, section, profile or `pin.it` link and wants to know what's on it.
- The user wants pins similar to a given pin, or wants to find pins, videos, boards or people on a topic.
- The user wants a moodboard described, summarised or turned into notes: fetch the pins, then look at the images with `vision_analyze`.
- Don't use for: saving, pinning, following, commenting, or anything else that needs a Pinterest account.

## Prerequisites

Python 3.9 or newer. No account, API key or cookies.

## How to Run

Run the script via `terminal`. Don't read its source unless you're extending it.

```bash
python3 ${HERMES_SKILL_DIR}/scripts/pinterest.py pin https://pin.it/1I8EjfvXA
```

If `${HERMES_SKILL_DIR}` shows up literally as an env var and not a path (when `skills.template_vars` is `false`), use `skill_dir` from the `skill_view` response. On Windows, use `python` or `py` instead of `python3`.

## Quick Reference

`pinterest.py` below is short for `python3 ${HERMES_SKILL_DIR}/scripts/pinterest.py`.

```bash
pinterest.py pin <pin-url|pin.it|id>             # one pin, full description and alt text
pinterest.py related <pin-url|pin.it|id>         # similar pins (--limit, default 25)
pinterest.py board <board-url|user/slug>         # board details + every pin (--limit, default 50)
pinterest.py board <board-url> --widget          # up to 50 pins with numeric IDs
pinterest.py board <board-url> --section <slug>  # one section (or pass the section URL)
pinterest.py sections <board-url|user/slug>      # list sections with slugs and pin counts
pinterest.py boards <user|profile-url>           # a user's public boards (default 50)
pinterest.py user <user|profile-url>             # profile and counts
pinterest.py saved <user|profile-url>            # pins the user saved most recently (default 25)
pinterest.py search <words...> [--scope pins|videos|boards|users]
pinterest.py <cmd> ... --json                    # machine-readable output
pinterest.py <cmd> ... --full                    # untruncated descriptions in text mode
pinterest.py --self-test                         # offline checks
```

Data goes to `stdout` and a count (`50 pins from feed (50 with opaque ids)`) goes to `stderr`. Exit codes: `0` success, `1` fetch failure or not found (the message names the resource, such as `BoardResource: HTTP 404: Board not found.`), `2` unparseable reference.

References can be full URLs on any Pinterest domain (`uk.pinterest.com`, `pinterest.co.uk`), `pin.it` short links, a bare numeric pin ID, `user/board-slug`, or `@user`. A section URL is `/<user>/<board>/<section>/`.

### JSON Output (`--json`)

`pin`, `related`, `saved`, `search --scope pins|videos`, and the `pins` list inside `board` all use one pin shape:

| Field | Meaning |
|---|---|
| `id`, `url` | Numeric pin ID and pin page URL, or `null` when Pinterest returned an opaque ID (see Pitfalls). |
| `opaque_id` | The `e1_…` token when `id` is `null`. Only useful for deduplicating within one run. |
| `title`, `description`, `alt_text` | Text as Pinterest has it. `alt_text` is often Pinterest's own auto-generated caption. |
| `image` | `{"url": ...}` for the full-size original on `i.pinimg.com`, plus `width`/`height` when known. |
| `video` | Best MP4 rendition, else an HLS `.m3u8` playlist, else `null`. |
| `link`, `domain` | Outbound source link and its domain. |
| `board` | `{"name", "url"}` of the board the pin is saved to, when present. |
| `pinner`, `saves`, `created_at`, `dominant_color` | Saver's username, save count, timestamp, hex colour. |

`board --json` returns `{"board": {...}, "section": {...}|null, "source": "feed"|"widget"|"section", "pins": [...]}`. Boards carry `id`, `name`, `url`, `owner`, `description`, `pin_count`, `section_count`, `follower_count`, `cover`. Users carry `username`, `url`, `full_name`, `about`, `website`, `followers`, `following`, `boards`, `pins`, `private`.

## Procedure

1. **Pick the command from what the user gave you.** Pin link: `pin`. Board link: `board` (or `sections` first if `section_count` is non-zero and the user cares about one part). Profile: `user`, then `boards` or `saved`. A topic: `search`. A `pin.it` link can point to a pin or a board; if `pin` exits `2` with `that's a board link`, rerun it with `board`. Done when the command exits `0`.
2. **For large boards, fetch to a file.** Pass `--json --limit <pin_count>` and redirect `stdout` to a file in the scratch directory, then read it back with `read_file` or `execute_code`. The `stderr` count tells you how many came back. Expect a little under `pin_count` (Pitfalls).
3. **Look at images when the content matters.** Text fields are often empty or hashtag soup. Pass `image.url` to `vision_analyze`; `i.pinimg.com` needs no auth or referrer. For a board, sample across the whole list rather than only the first few pins. Done when every claim you make about the board's look is grounded in an image you actually viewed.
4. **For similar pins, start from a numeric ID.** `related` only accepts numeric IDs. These come from `pin`, `saved`, `board --widget` and `board --section`. A pin from `board`, `related` or `search` has `id: null`: use its `board.url` with `board --widget`, or ask the user for the pin's own link. Done when `related` exits `0`.
5. **On exit `1`**, read the message. `Board not found.` or `User not found.` on a link the user can open means it's secret, private or misspelt; say so rather than retrying. `HTTP 403` on every call means Pinterest changed its API (Pitfalls).

## Pitfalls

- **Opaque `e1_…` pin IDs:** for logged-out sessions, Pinterest replaces pin IDs in board feeds, related feeds and search results with per-session encrypted tokens. The same pin gets a different token on every run, no endpoint accepts one back, and `/pin/e1_…/` redirects a browser to `/ideas/`. The script reports these as `id: null` and keeps the token in `opaque_id`. `pin`, `saved`, section pins and the widget API return real numeric IDs.
- **`--widget` is capped at 50 pins**, in a different order from the board page, and can't filter by section. Use it to get related-ready IDs, not to read a whole board.
- **The board feed returns slightly fewer pins than `pin_count`.** One test board returned 411 of 446. Logged-out views leave out some pins (probably removed or restricted ones). Report the shortfall; it isn't a bug.
- **Pagination needs session cookies.** Without the anonymous cookies Pinterest sets on any page, the API sometimes ends a feed after the first page. `Client.warm()` collects them from `robots.txt` before the first call, so always use the script rather than raw requests.
- **Every resource call needs an `X-Pinterest-PWS-Handler` header.** It gets HTTP 403 `Invalid Resource Request` without one. If every command starts failing with 403, this header or the endpoint names have changed. Fall back to `browser_exec` on the public page and report the breakage.
- **`web_extract` gets nothing useful from pinterest.com.** Pages are rendered client-side and the server HTML contains no pin data.
- **User search wants one distinctive word.** `search risograph --scope users` finds accounts; `search risograph poster --scope users` returns nothing.
- **Search counts pins, not page items.** Search pages mix in "Shop" upsells and separators. The script drops those, so `--limit 25` can take two requests.
- **Video pins often only have HLS.** `video` may be an `.m3u8` playlist that `vision_analyze` can't open. Use the pin's `image` (the video's poster frame) instead.
- **Out of scope logged out:** visual search, "Shop the look", comments, and the newer related-modules endpoint (`RelatedModulesResource` returns `Login required`). `related` uses the older `RelatedPinFeedResource`, which still works logged out.
- **Be gentle with request rate.** The default `--delay 0.5` spaces requests; 5xx and 429 responses are retried with backoff. Don't run several `pinterest.py` processes in parallel against the same profile or board.

## Verification

```bash
python3 ${HERMES_SKILL_DIR}/scripts/pinterest.py --self-test
python3 ${HERMES_SKILL_DIR}/scripts/pinterest.py pin 99360735500167749
```

Expect `OK: pinterest.py self-test passed (...)` with exit `0`, then a pin titled `Next stop: Pinterest!` by `kentbrew` with an `i.pinimg.com/originals/...` image URL.
