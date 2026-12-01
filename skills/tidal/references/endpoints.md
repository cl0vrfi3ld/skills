# TIDAL API surfaces and payload reference

Read this reference when extending `scripts/tidal_api.py` or `scripts/tidal_ops.py`, or when diagnosing an upstream schema change. Normal skill usage goes through `scripts/tidal.py`.

## Two API surfaces

TIDAL exposes two distinct HTTPS JSON surfaces:

1. **Legacy web/app API (`https://api.tidal.com/v1` and `/v2`):**
   - Plain JSON objects; paginated endpoints accept `limit` (max 100 on most routes) and `offset`, returning `{"limit", "offset", "totalNumberOfItems", "items": [...]}`.
   - Accepts the public web client header `x-tidal-token: 49YxDN9a2aFV6RTG` (overridable via `$TIDAL_WEB_TOKEN`) for logged-out reads of tracks, contributor credits, track and artist radio, albums, editorial album reviews, artist bios and discographies, `pages/artist` and `pages/mix` modules, public playlists and items, music videos, genres, and moods.
   - `tidal.com` and `listen.tidal.com` HTML pages sit behind DataDome (`403` JS challenge), whereas `api.tidal.com/v1`, `oembed.tidal.com`, and `resources.tidal.com` serve JSON and images directly.
   - When `x-tidal-token` is rotated in a future web player deploy, `v1` calls return HTTP `401` (`Invalid token`). Extract the replacement public client string from the `tidal.com` main JS bundle (next to `DEVICE_LOGIN`) and set `TIDAL_WEB_TOKEN` until the default is updated. The `embed.tidal.com` `pub...` string is not accepted by `api.tidal.com`.

2. **Official TIDAL OpenAPI v2 (`https://openapi.tidal.com/v2`):**
   - Conforms to [JSON:API](https://jsonapi.org/) (`Accept: application/vnd.api+json`, `Content-Type: application/vnd.api+json`).
   - Spec URL: `https://tidal-music.github.io/tidal-api-reference/tidal-api-oas.json`.
   - Requires `Authorization: Bearer <jwt>` obtained from `https://auth.tidal.com/v1/oauth2/token`:
     - **App tier (`grant_type=client_credentials` with HTTP Basic `client_id:client_secret`):** covers `/searchResults`, `/searchSuggestions`, `/tracks` (including `filter[isrc]`), `/lyrics` and `/tracks/{id}/relationships/lyrics`, `/albums` (including `filter[barcodeId]`), `/artists` (including `filter[handle]` and `filter[owners.id]`), `/playlists` (including `filter[owners.id]`), `/videos`, and `/credits`.
     - **User tier (`Authorization_Code_PKCE` at `https://login.tidal.com/authorize`):** adds `/users/me` (`user.read`), `/userCollection*` (`collection.read` / `collection.write`), `/userDailyMixes` / `/userDiscoveryMixes` / `/userNewReleaseMixes` (`recommendations.read`), and playlist mutations (`playlists.read` / `playlists.write`).
   - Pagination uses opaque cursors: read `links.next` and pass its `page[cursor]` query parameter on the next request.
   - Mutations (`POST`, `PATCH`, `DELETE`) accept an `Idempotency-Key: <uuid>` header and cap relationship item batches at 50 entries per call.

## Key payload quirks

- **Playlist entry `itemId` vs track `id`:** a playlist can hold duplicate copies of a track, so each entry has both a media `id` (for example `"251380837"`) and a per-entry UUID (`item.itemUuid` in v1; `meta.itemId` in OpenAPI v2). `DELETE /v2/playlists/{id}/relationships/items` requires `{"type": "tracks", "id": "<track-id>", "meta": {"itemId": "<entry-uuid>"}}`.
- **Unified `@handle` profiles:** public user and creator profiles at `https://tidal.com/@<handle>` live under OpenAPI v2 `/artists?filter[handle]=<handle>&include=profileArt,biography,owners`. The `attributes.ownerType` field distinguishes `USER` (listener profile), `LABEL` (label-managed artist), and `MIXED` (claimed artist account). The `owners` relationship yields the numeric `users` ID, which then filters `/playlists?filter[owners.id]=<user-id>`.
- **Search hydration on OpenAPI v2:** `GET /v2/searchResults?filter[query]=...&include=topHits,tracks,albums,artists,playlists,videos` returns the matched tracks and albums in `included[]`, but without nested artist names unless hydrated via `GET /v2/tracks?filter[id]=...&include=artists,albums.coverArt` and `GET /v2/albums?filter[id]=...&include=artists,coverArt`. `tidal_ops._hydrate_oa_tracks_and_albums` batches those follow-ups automatically.
- **`pages/artist` module pagination:** `GET /v1/pages/artist?artistId=<id>&countryCode=<cc>&locale=en_<cc>&deviceType=BROWSER` returns rows of modules (`Top Tracks`, `Featured Albums`, `EP & Singles`, `Playlists`, `Appears On`, `Credits` [`ITEM_LIST_WITH_ROLES`], `Fans Also Like`). Each module's `pagedList.dataApiPath` (`pages/data/<uuid>?artistId=<id>`) paginates all remaining rows when called with `countryCode`, `locale`, `deviceType=BROWSER`, `limit`, and `offset`. Omitting `locale` returns HTTP `400` (`locale or deviceType missing`), and so does a `limit` above 50 (`Too big page, max page size is [50]`).
- **WiMP cross-reference tags (`wimpLink`):** biographies and TiVo album reviews embed `[wimpLink artistId="1566"]Beyoncé[/wimpLink]` and `[wimpLink albumId="240189283"]Renaissance[/wimpLink]`. `tidal_api.clean_tidal_text` strips the tags to plain text and returns the linked IDs in `links[]`.
- **Artwork URLs (`resources.tidal.com`):** v1 payloads return dashed UUIDs (`d3c4372b-a652-40e0-bdb1-fc8d032708f6`). Replace `-` with `/` under `https://resources.tidal.com/images/<slashed-uuid>/<size>.jpg` (`1280x1280`, `1080x1080`, `1080x720`, `750x750`, `1280x720`, or `origin.jpg`). No authentication or `Referer` header is needed.
