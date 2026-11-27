---
name: tidal
description: "Read and manage TIDAL tracks, playlists, lyrics and users."
version: 0.1.0
author: Clover Levens (cl0vrfi3ld), Hermes Agent
license: MIT
platforms: [linux, macos, windows]
metadata:
  hermes:
    tags: [Music, Streaming, TIDAL, Playlists, Metadata, Lyrics, Credits, Discography]
    related_skills: []
    requires_toolsets: [terminal]
required_environment_variables:
  - name: TIDAL_CLIENT_ID
    prompt: "TIDAL Developer client ID"
    help: "https://developer.tidal.com/dashboard -> Create app -> copy Client ID"
    required_for: "catalogue search, synced lyrics, ISRC/UPC lookup, and @handle user profiles"
    optional: true
  - name: TIDAL_CLIENT_SECRET
    prompt: "TIDAL Developer client secret"
    help: "https://developer.tidal.com/dashboard -> your app -> copy Client Secret"
    required_for: "OAuth2 client-credentials authentication alongside TIDAL_CLIENT_ID"
    optional: true
  - name: TIDAL_ACCESS_TOKEN
    prompt: "TIDAL OAuth2 user access token"
    help: "User bearer token from OAuth2 PKCE login against your developer.tidal.com app"
    required_for: "account profile (me), saved collection, personal mixes, private playlists, and writes"
    optional: true
  - name: TIDAL_REFRESH_TOKEN
    prompt: "TIDAL OAuth2 refresh token"
    help: "Refresh token paired with TIDAL_ACCESS_TOKEN for automatic renewal when expired"
    required_for: "in-memory renewal of expired user access tokens"
    optional: true
  - name: TIDAL_COUNTRY
    prompt: "Two-letter ISO 3166-1 country code (default: US)"
    help: "Catalogue market such as US, GB, DE, FR, or CA"
    required_for: "regional catalogue availability outside the US when no user token is set"
    optional: true
  - name: TIDAL_TZ
    prompt: "Display timezone override, e.g. America/New_York, UTC, or -05:00"
    help: "Only needed when Hermes runs on a host whose clock is set to UTC"
    required_for: "local wall-clock times on playlist and collection additions"
    optional: true
---

# TIDAL

Query TIDAL tracks, contributor and producer credits, synced lyrics, albums, editorial reviews, artist discographies, playlists, mixes, music videos, and user profiles, with optional user-confirmed playlist and collection management. `tidal.com` and `listen.tidal.com` HTML pages sit behind DataDome bot protection (`HTTP 403`), so `web_extract` cannot read them. The bundled standard-library Python client talks directly to TIDAL's JSON APIs across three progressive authentication tiers: public reads work out of the box with no account or keys, app credentials unlock search, lyrics, ISRC/UPC lookup, and `@handle` profiles, and a user OAuth2 token unlocks personal collections, algorithmic mixes, and playlist edits.

## When to Use

- The user shares any `tidal.com`, `listen.tidal.com`, `embed.tidal.com`, `tidal://`, or `@handle` link and asks what is on it.
- The user wants song metadata (ISRC, BPM, key, ReplayGain, Dolby Atmos or HiRes Lossless tags), full producer/songwriter/engineer credits, album reviews, or an artist's discography and production tree.
- The user wants to inspect a TIDAL playlist (including sorting by `dateAdded` to see recent additions), search the catalogue, fetch plain or synced `.lrc` lyrics, or read a user profile and its public playlists.
- The user asks to check their saved TIDAL collection, personal mixes, or create/update playlists.
- Don't use for: audio stream ripping, DRM decryption, or scrobble play-count history (TIDAL playlists record `dateAdded`, not play counts).

## Prerequisites

Python 3.9 or newer (standard library only; no third-party packages). Credentials are optional and scale with what you need (`status` reports which tier is active without printing any secret):

| Tier | Variables in `$HERMES_HOME/.env` (or `.env` inside `~/.hermes/`) | Unlocks |
|---|---|---|
| `public-v1` | None (zero setup) | Public `track`, `credits` (track/album/video/producer), `album` (+ review, similar), `artist` (by ID/URL: bio, top tracks, albums, singles, videos, similar, radio, appears-on, playlists), `playlist` (+ full paginated items and `dateAdded`), `mix`, `video`, `radio`, `genres`, `moods`, `oembed`. |
| `app-openapi-v2` | `TIDAL_CLIENT_ID` + `TIDAL_CLIENT_SECRET` | Everything above, plus `search`, `suggest`, `lyrics` (plain + synced LRC), `lookup` (`--isrc` / `--upc`), and `user` (`@handle` or user ID profiles + public playlists) via TIDAL's official OpenAPI v2. |
| `user-oauth` | `TIDAL_ACCESS_TOKEN` (+ optional `TIDAL_REFRESH_TOKEN`, `TIDAL_CLIENT_ID`, `TIDAL_CLIENT_SECRET`) | Everything above, plus `user me`, `collection` (`tracks`, `albums`, `artists`, `playlists`, `videos`, `mixes`, `folders`), `my-mixes`, private playlists, and user-confirmed playlist/collection writes. |

```dotenv
TIDAL_CLIENT_ID="..."
TIDAL_CLIENT_SECRET="..."
# Optional user OAuth2 tokens (for `user me`, `collection`, `my-mixes`, and writes):
# TIDAL_ACCESS_TOKEN="..."
# TIDAL_REFRESH_TOKEN="..."
# Optional overrides:
# TIDAL_COUNTRY="US"
# TIDAL_TZ="America/New_York"
```

### Obtaining TIDAL Developer credentials

1. **App credentials (`TIDAL_CLIENT_ID` / `TIDAL_CLIENT_SECRET`):** sign in at `https://developer.tidal.com/dashboard` with any TIDAL account, create an app, and copy the Client ID and Client Secret into `.env`. Self-serve `THIRD_PARTY` apps activate immediately with no manual review.
2. **User OAuth2 token (`TIDAL_ACCESS_TOKEN` / `TIDAL_REFRESH_TOKEN`, optional):** add a redirect URI (such as `http://localhost:8989/callback`) and the scopes you want (`user.read`, `collection.read`, `playlists.read`, `recommendations.read`, `search.read`, plus `playlists.write` and `collection.write` if managing playlists) in your app settings on `developer.tidal.com`. Run `tidal.py auth-url --redirect-uri http://localhost:8989/callback` (add `--write` for write scopes) to generate the PKCE `S256` login URL and `code_verifier`. The user then approves in their browser and exchanges the callback `code` against `https://auth.tidal.com/v1/oauth2/token` themselves, in their own terminal, and pastes the tokens straight into `.env`. The agent never runs this exchange: its response contains the tokens, which would land in the chat transcript.

```bash
curl -sS -X POST https://auth.tidal.com/v1/oauth2/token \
  -u "$TIDAL_CLIENT_ID:$TIDAL_CLIENT_SECRET" \
  -d "grant_type=authorization_code" \
  --data-urlencode "code=<CODE_FROM_CALLBACK_URL>" \
  --data-urlencode "redirect_uri=http://localhost:8989/callback" \
  --data-urlencode "code_verifier=<VERIFIER_FROM_AUTH_URL>"
```

Never read `.env`, echo credential variables, or dump the process environment in `terminal` or `execute_code`. Use `tidal.py status` to check which variables are set.

## How to Run

Always load the skill with `skill_view(name="tidal")` first so Hermes injects any configured `TIDAL_*` variables into `terminal`. Run `scripts/tidal.py` via `terminal` (do not read the script source into context unless extending it):

```bash
python3 ${HERMES_SKILL_DIR}/scripts/tidal.py status
```

If `${HERMES_SKILL_DIR}` is not substituted (`skills.template_vars: false`), use `skill_dir` from the `skill_view` response. On Windows, invoke `python` or `py` instead of `python3`.

### Bundled Files

| File | Role |
|---|---|
| `scripts/tidal.py` | Primary CLI entrypoint, argument parser, text renderer, and `--json` serialiser. |
| `scripts/tidal_ops.py` | Subcommand implementations across catalogue, search, profile, collection, and playlist operations. |
| `scripts/tidal_api.py` | Safe HTTPS client, OAuth2 token exchange/renewal, URL/TRN parser, `wimpLink` cleaner, and v1 + OpenAPI v2 JSON:API normalisers. |
| `scripts/self_test.py` | Offline unit and security test suite (`tidal.py --self-test`). |
| `references/endpoints.md` | Maintainer reference for TIDAL v1/v2 vs OpenAPI v2 endpoints, cursors, and payload quirks. |

## Quick Reference

`tidal.py` below is short for `python3 ${HERMES_SKILL_DIR}/scripts/tidal.py`.

```bash
# Diagnostics & universal URL inspector
tidal.py status [--ping]                                  # active auth tier & connectivity check (prints no secrets)
tidal.py inspect <any-tidal-url|trn|uuid|@handle>         # auto-detect resource type and inspect it

# Catalogue metadata, lyrics, credits & discovery (Tier 0 public, except lyrics/search/lookup/@handle)
tidal.py track <url|id> [--credits] [--lyrics] [--radio] [--similar]   # --lyrics and --similar need Tier 1+
tidal.py lyrics <track-url|id> [--lrc]                    # plain text or timestamped [mm:ss.xx] LRC (Tier 1+)
tidal.py credits <url|id> [--kind auto|track|album|video|artist] [--role producer] [--limit 50]
tidal.py album <url|id> [--review] [--credits] [--similar] [--no-tracks]
tidal.py artist <url|id|@handle> [--all] [--bio] [--top] [--albums] [--singles] [--videos] [--similar] [--appears-on] [--credits]
tidal.py playlist <url|uuid> [--limit 500] [--sort index|added] [--reverse] [--query <text>]
tidal.py mix <url|id> [--limit 100]
tidal.py video <url|id> [--credits]
tidal.py radio <track-or-artist-url|id> [--kind auto|track|artist] [--limit 50]
tidal.py genres [<genre-path>] [--kind playlists|tracks|albums]
tidal.py moods [<mood-path>] [--limit 25]
tidal.py oembed <url>

# Search, ISRC/UPC lookup & user profiles (Tier 1 app credentials or Tier 2 user token)
tidal.py search <words...> [--type all|top|tracks|albums|artists|playlists|videos] [--limit 10]
tidal.py suggest <words...>
tidal.py lookup --isrc USSM12209515                       # or: --upc 196589525444
tidal.py user <me|@handle|user-id|url> [--no-playlists] [--limit 50]

# Personal library & user-confirmed writes (Tier 2 user token)
tidal.py collection <tracks|albums|artists|playlists|videos|mixes|folders> [--limit 50] [--query <text>]
tidal.py my-mixes
tidal.py playlist-create "Playlist Name" [--description "..."] [--visibility unlisted|public]
tidal.py playlist-edit <playlist-url|uuid> [--name "..."] [--description "..."] [--visibility unlisted|public]
tidal.py playlist-add <playlist-url|uuid> <track-or-video-ref...> [--on-duplicates skip|add|fail]
tidal.py playlist-remove <playlist-url|uuid> --track <id-or-url>   # or: --item-id <entry-uuid>
tidal.py collection-add <tracks|albums|artists|playlists|videos> <ref...>
tidal.py collection-remove <tracks|albums|artists|playlists|videos> <ref...>

# Global output & locale flags (valid before or after any subcommand)
tidal.py <cmd> ... --json --country GB --tz America/New_York --full
tidal.py --self-test                                      # offline unit & security suite
```

### Accepted Reference Formats

Every resource command accepts full web links (`https://tidal.com/browse/track/251380837`, mobile `/u` share links such as `https://tidal.com/track/251380837/u`, nested `https://listen.tidal.com/album/<aid>/track/<tid>`, `https://embed.tidal.com/tracks/<tid>`), `tidal://` deep links, `trn:<kind>:<id>` TIDAL Resource Names (used in v2 collection APIs), `@handle` profile links (`https://tidal.com/@handle`), playlist UUIDs, or bare IDs. Passing the wrong link kind (for instance an album link to `track`) exits `2` naming the right subcommand.

### JSON Output (`--json`)

Structured data prints to `stdout` and summary counts print to `stderr`. Key normalised fields across both API surfaces:

| Object | Fields |
|---|---|
| Track | `id`, `url`, `title`, `version`, `artists[]`, `artist_names`, `album`, `track_number`, `volume_number`, `duration_sec`, `duration`, `isrc` (12-char International Standard Recording Code), `bpm`, `key`, `key_scale`, `replay_gain`, `peak`, `popularity` (0-100), `explicit`, `ai_generated`, `dj_ready`, `stem_ready`, `audio_quality`, `audio_modes[]`, `media_tags[]` (`LOSSLESS`, `HIRES_LOSSLESS`, `DOLBY_ATMOS`), `copyright`, `cover_url`, `cover_origin_url`, `mix_ids`. |
| Album | `id`, `url`, `title`, `version`, `album_type` (`ALBUM`/`EP`/`SINGLE`), `artists[]`, `release_date`, `upc`, `duration_sec`, `track_count`, `volume_count`, `explicit`, `ai_generated`, `media_tags[]`, `copyright`, `cover_url`, `items[]`, plus optional `review` (`source`, `text`, `links[]`), `role_summary[]`, `similar_albums[]`. |
| Artist | `id`, `url`, `name`, `handle`, `user_id`, `owner_type` (`LABEL`/`USER`/`MIXED`), `roles[]`, `popularity`, `followers`, `following`, `picture_url`, `external_links[]`, `mix_ids`, plus requested sections (`bio`, `top_tracks`, `albums`, `eps_and_singles`, `compilations`, `videos`, `playlists`, `appears_on`, `credited_tracks`, `similar_artists`, `radio_tracks`). |
| Playlist | `uuid`, `url`, `title`, `description`, `playlist_type`, `public`, `creator` (`id`, `name`, `handle`), `track_count`, `video_count`, `duration_sec`, `created_iso`, `last_updated_iso`, `last_item_added_iso`, `last_item_added_display`, `square_cover_url`, `total_items`, `items[]` (each entry carries `position`, `index`, `item_id` [per-entry UUID], `item_type`, `added_iso`, `added_display`, and `item`). |
| User | `user_id`, `profile_id`, `username`, `name` / `full_name`, `handle`, `country`, `owner_type`, `followers`, `following`, `bio`, `url`, `picture_url`, `external_links[]`, `playlists[]`. |

Exit codes: `0` success, `1` network/API error or `404` not found, `2` missing credentials or invalid reference/flag.

## Procedure

1. **Pick the subcommand from what the user gave you.** For an unfamiliar TIDAL link, run `inspect <url>`. For recent additions on a playlist, run `playlist <url|uuid> --sort added --reverse`. To trace a producer or engineer across artists, run `album <id> --credits` or `track <id> --credits` to get the contributor's numeric `id`, then `credits <contributor-id> --kind artist --role producer`. Done when the command exits `0`.
2. **Redirect large payloads to a file.** Playlists with hundreds of items and full artist credit catalogues exceed comfortable inline output. For a playlist, pass `--json --limit 0` (every item, up to 10,000). Every other command needs `--limit` of at least 1: for an artist's credits, read `total_credits` from a first run and re-run with `--limit` set to it. Redirect `stdout` to a scratch JSON file, check the item count on `stderr`, and analyse the file with `execute_code` or `read_file`. Done when `stderr` confirms the expected total.
3. **Inspect cover art with `vision_analyze` when visual details matter.** `cover_url`, `cover_origin_url`, `square_cover_url`, and `picture_url` point directly at `resources.tidal.com` and require no authentication headers.
4. **Handle exit `2` (missing credentials) cleanly.** Run `tidal.py status` to confirm which tier is active. If the user asked for `search`, `lyrics`, `lookup`, or an `@handle` profile without app credentials, explain that setting `TIDAL_CLIENT_ID` and `TIDAL_CLIENT_SECRET` from `developer.tidal.com/dashboard` unlocks those endpoints, or ask the user for the direct `tidal.com` track/album/playlist/artist URL (which works at Tier 0).
5. **Gate every write behind explicit user confirmation.** Before running `playlist-create`, `playlist-edit`, `playlist-add`, `playlist-remove`, `collection-add`, or `collection-remove`, state the exact target playlist or collection and the items that will be added, edited, or removed, and wait for a clear yes.

## Pitfalls

- **`web_extract` and plain HTML curl fail on `tidal.com`:** both `tidal.com` and `listen.tidal.com` serve a DataDome `403` interstitial to non-browser clients, and even rendered playlist HTML only carries the title and item count. Always go through `tidal.py` (`api.tidal.com` and `openapi.tidal.com`).
- **Playlist `dateAdded` is addition time, not listening history:** TIDAL's API does not expose per-track play history. Sorting a playlist with `--sort added --reverse` shows what the user added recently, not what they streamed most often.
- **Timestamps are stored in UTC:** `dateAdded` and `lastItemAddedAt` arrive in UTC (`+0000`). Always quote `added_display` / `added_iso` (which `tidal.py` converts to local time or `--tz` / `$TIDAL_TZ`), or pass `--tz <IANA-zone>` on UTC containers so evening additions do not shift onto the next calendar day.
- **`itemId` vs track `id` when removing from playlists:** OpenAPI v2 requires the per-entry `item_id` UUID (not the track ID alone) to delete a playlist row. `tidal.py playlist-remove --track <id>` fetches the playlist and resolves matching `item_id` values automatically; pass `--item-id <uuid>` when removing one specific duplicate occurrence.
- **Regional availability (`countryCode`):** tracks and albums carry regional streaming rights. When a valid track returns `stream_ready: false` or `404` under the default `US` market, re-run with `--country <ISO-code>` matching the user's region.
- **Rotated public web token (`HTTP 401: Invalid token` on Tier 0):** if every unauthenticated `v1` command begins failing with `401`, TIDAL rotated the web client string. Set `TIDAL_CLIENT_ID` + `TIDAL_CLIENT_SECRET` (unaffected) or override `TIDAL_WEB_TOKEN` (see `references/endpoints.md`).
- **Editorial links inside bios and reviews (`[wimpLink ...]`):** raw TIDAL text embeds legacy WiMP tags such as `[wimpLink artistId="1566"]Beyoncé[/wimpLink]`. `tidal.py` strips them automatically and exposes the referenced IDs in `bio.links` / `review.links`.

## Verification

Run the offline self-test (no network, credentials, or timezone database needed), then verify a live public track read:

```bash
python3 ${HERMES_SKILL_DIR}/scripts/tidal.py --self-test
python3 ${HERMES_SKILL_DIR}/scripts/tidal.py track 251380837 --credits
```

Expect `OK: tidal.py self-test passed (...)` with exit `0`, followed by track metadata and producer credits for `Beyoncé - I'M THAT GIRL [251380837]` from `RENAISSANCE`.
