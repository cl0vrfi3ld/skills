#!/usr/bin/env python3
"""High-level TIDAL catalogue, profile, collection, and playlist operations.

Consumes `TidalClient` from `tidal_api.py` and returns normalised Python dicts
and lists suitable for both `--json` output and human-readable CLI rendering.
"""
from __future__ import annotations

import datetime as dt
from typing import Any

from tidal_api import (
    API_V2,
    ConfigError,
    DEFAULT_PKCE_SCOPES,
    JsonApiDoc,
    ParsedRef,
    RefError,
    TidalClient,
    TidalError,
    WRITE_PKCE_SCOPES,
    build_pkce_auth_url,
    clean_tidal_text,
    expect_ref,
    format_timestamp,
    image_url,
    parse_ref,
    slim_oa_album,
    slim_oa_artist,
    slim_oa_playlist,
    slim_oa_resource,
    slim_oa_track,
    slim_oa_video,
    slim_v1_album,
    slim_v1_artist,
    slim_v1_playlist,
    slim_v1_playlist_entry,
    slim_v1_track,
    slim_v1_video,
    validate_isrc,
    validate_upc,
)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

# Largest `limit` the public `v1/pages/data/*` module endpoints accept.
PAGES_DATA_MAX_PAGE = 50


def _added_sort_key(entry: dict[str, Any]) -> tuple[float, int]:
    """Order playlist entries by the instant they were added, not by local wall-clock text.

    `added_iso` carries a UTC offset, so comparing the parsed instants keeps the
    repeated hour at a DST fall-back in true order. Entries with no usable
    timestamp sort as the oldest.
    """
    raw = entry.get("added_iso")
    stamp = float("-inf")
    if raw:
        try:
            parsed = dt.datetime.fromisoformat(raw)
        except ValueError:
            parsed = None
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt.timezone.utc)
            stamp = parsed.timestamp()
    return stamp, entry["position"]


def _group_credits(flat_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group flat `{name, role, id?}` rows by role while preserving first-seen order."""
    by_role: dict[str, list[dict[str, Any]]] = {}
    for row in flat_rows:
        role = (row.get("role") or "Contributor").strip()
        name = (row.get("name") or "").strip()
        if not name:
            continue
        cid = row.get("id")
        entry: dict[str, Any] = {"name": name}
        if cid is not None:
            entry["id"] = str(cid)
        bucket = by_role.setdefault(role, [])
        if entry not in bucket:
            bucket.append(entry)
    return [{"role": role, "contributors": people} for role, people in by_role.items()]


def _fetch_track_credits_v1(c: TidalClient, track_id: str, limit: int = 200) -> list[dict[str, Any]]:
    rows, _ = c.v1_paged(
        f"tracks/{track_id}/contributors",
        limit=limit,
        page_size=100,
        label=f"track {track_id} credits",
    )
    return _group_credits(rows)


def _fetch_lyrics(c: TidalClient, track_id: str) -> dict[str, Any]:
    """Fetch plain and synced LRC lyrics via OpenAPI v2 (preferred) or `v1/tracks/{id}/lyrics`."""
    if c.has_app_auth or c.has_user_auth:
        try:
            doc = c.oa_request(
                "GET",
                f"tracks/{track_id}/relationships/lyrics",
                params={"include": "lyrics"},
                label=f"track {track_id} lyrics",
            )
            rows = doc.data if isinstance(doc.data, list) else ([doc.data] if isinstance(doc.data, dict) else [])
            for ident in rows:
                lyr = doc.get("lyrics", str(ident.get("id") or "")) or ident
                attrs = lyr.get("attributes") or {}
                prov = attrs.get("provider")
                prov_name = prov.get("name") if isinstance(prov, dict) else prov
                return {
                    "track_id": track_id,
                    "text": attrs.get("text") or "",
                    "lrc_text": attrs.get("lrcText") or "",
                    "provider": prov_name,
                    "right_to_left": attrs.get("direction") == "RIGHT_TO_LEFT",
                }
            raise TidalError(f"track {track_id} lyrics: no lyrics available", status=404)
        except TidalError as exc:
            if not c.has_user_auth or exc.status == 404:
                raise

    if c.has_user_auth:
        raw = c.v1_get(
            f"tracks/{track_id}/lyrics",
            use_user_auth=True,
            label=f"track {track_id} lyrics",
        )
        return {
            "track_id": str(raw.get("trackId") or track_id),
            "text": raw.get("lyrics") or "",
            "lrc_text": raw.get("subtitles") or "",
            "provider": raw.get("lyricsProvider"),
            "right_to_left": bool(raw.get("isRightToLeft")),
        }

    raise ConfigError(
        "TIDAL restricts lyrics to authenticated API clients. Set TIDAL_CLIENT_ID and "
        "TIDAL_CLIENT_SECRET (or TIDAL_ACCESS_TOKEN) in $HERMES_HOME/.env and reload the skill."
    )


def _page_module_items(
    c: TidalClient,
    mod: dict[str, Any],
    limit: int,
) -> tuple[list[dict[str, Any]], int | None]:
    """Read items from a `v1/pages/*` module, following `dataApiPath` if more pages exist."""
    pl = mod.get("pagedList") or {}
    initial = list(pl.get("items") or [])
    total = pl.get("totalNumberOfItems")
    api_path = pl.get("dataApiPath")
    if len(initial) >= limit or not api_path or (total is not None and len(initial) >= int(total)):
        return initial[:limit], (int(total) if total is not None else len(initial))
    fetched, total_out = c.v1_paged(
        api_path,
        limit=limit,
        # `pages/data/*` rejects page sizes over 50 with HTTP 400.
        page_size=min(PAGES_DATA_MAX_PAGE, max(25, limit)),
        extra_params={"locale": c.locale, "deviceType": "BROWSER"},
        label=f"page module {mod.get('title') or 'items'}",
    )
    return fetched, total_out


def _resolve_artist_id(c: TidalClient, ref_val: str) -> tuple[str, dict[str, Any] | None]:
    """Resolve `@handle` or numeric artist ID into `(numeric_id, optional_oa_artist_dict)`."""
    if not ref_val.startswith("@"):
        return ref_val, None
    handle = ref_val[1:]
    doc = c.oa_request(
        "GET",
        "artists",
        params={
            "countryCode": c.country,
            "filter[handle]": handle,
            "include": "profileArt,biography,owners,roles",
        },
        label=f"artist @{handle}",
    )
    rows = doc.data if isinstance(doc.data, list) else []
    if not rows:
        raise TidalError(f"artist @{handle}: not found (HTTP 404)", status=404)
    oa_artist = slim_oa_artist(doc, rows[0])
    return oa_artist["id"], oa_artist


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------


def cmd_status(c: TidalClient, ping: bool = False) -> dict[str, Any]:
    report = c.status_report()
    if ping:
        checks: dict[str, Any] = {}
        try:
            genres = c.v1_get("genres", label="public v1 ping")
            checks["public_v1"] = f"ok ({len(genres)} genres)"
        except TidalError as exc:
            checks["public_v1"] = f"failed ({exc})"
        if c.has_app_auth:
            try:
                c._fetch_app_token()
                checks["app_openapi_v2"] = "ok (client_credentials token acquired)"
            except (TidalError, ConfigError) as exc:
                checks["app_openapi_v2"] = f"failed ({exc})"
        if c.has_user_auth:
            try:
                uid = c.current_user_id()
                checks["user_oauth"] = f"ok (user_id={uid})"
            except (TidalError, ConfigError) as exc:
                checks["user_oauth"] = f"failed ({exc})"
        report["ping"] = checks
    return report


def cmd_track(
    c: TidalClient,
    ref: str,
    *,
    with_credits: bool = False,
    with_lyrics: bool = False,
    with_radio: bool = False,
    with_similar: bool = False,
    limit: int = 20,
) -> dict[str, Any]:
    tid = expect_ref(ref, "track")
    if with_similar and not (c.has_app_auth or c.has_user_auth):
        raise ConfigError(
            "TIDAL similar tracks require authentication (use --radio for public track radio). "
            "Set TIDAL_CLIENT_ID and TIDAL_CLIENT_SECRET (from https://developer.tidal.com/dashboard), "
            "or TIDAL_ACCESS_TOKEN, in $HERMES_HOME/.env and reload the skill."
        )
    try:
        raw = c.v1_get(f"tracks/{tid}", label=f"track {tid}")
        track = slim_v1_track(raw, c.target_tz)
    except TidalError as exc:
        if exc.status in (401, 403, 404) and (c.has_app_auth or c.has_user_auth):
            doc = c.oa_request(
                "GET",
                f"tracks/{tid}",
                params={
                    "countryCode": c.country,
                    "include": "artists,albums.coverArt",
                },
                require_user=c.has_user_auth and not c.has_app_auth,
                label=f"track {tid}",
            )
            if not isinstance(doc.data, dict):
                raise
            track = slim_oa_track(doc, doc.data, c.target_tz)
        else:
            raise

    if with_credits:
        track["credits"] = _fetch_track_credits_v1(c, tid)
    if with_lyrics:
        track["lyrics"] = _fetch_lyrics(c, tid)
    if with_similar:
        pairs, doc = c.oa_paged_relationship(
            f"tracks/{tid}/relationships/similarTracks",
            params={
                "countryCode": c.country,
                "include": "similarTracks.artists,similarTracks.albums.coverArt",
            },
            limit=limit,
            label=f"track {tid} similar",
        )
        track["similar_tracks"] = [slim_oa_track(doc, obj, c.target_tz) for obj, _ in pairs]
    if with_radio:
        rows, _ = c.v1_paged(
            f"tracks/{tid}/radio",
            limit=limit,
            page_size=min(100, max(10, limit)),
            label=f"track {tid} radio",
        )
        track["radio_tracks"] = [slim_v1_track(r, c.target_tz) for r in rows]
    return track


def cmd_lyrics(c: TidalClient, ref: str) -> dict[str, Any]:
    tid = expect_ref(ref, "track")
    return _fetch_lyrics(c, tid)


def cmd_credits(
    c: TidalClient,
    ref: str,
    *,
    kind: str = "auto",
    role_filter: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    if kind == "auto":
        try:
            parsed = parse_ref(ref)
            resolved_kind = "artist" if parsed.kind == "handle" else parsed.kind
            val = f"@{parsed.value}" if parsed.kind == "handle" else parsed.value
        except RefError:
            resolved_kind = "track"
            val = expect_ref(ref, "track")
    else:
        resolved_kind = kind
        val = expect_ref(ref, kind)

    rf = role_filter.strip().lower() if role_filter else None

    if resolved_kind == "track":
        tr = slim_v1_track(c.v1_get(f"tracks/{val}", label=f"track {val}"), c.target_tz)
        groups = _fetch_track_credits_v1(c, val, limit=max(limit, 200))
        if rf:
            groups = [g for g in groups if rf in g["role"].lower()]
        return {"kind": "track", "subject": {"id": tr["id"], "title": tr["title"], "artist_names": tr["artist_names"]}, "credits": groups}

    if resolved_kind == "video":
        vid = slim_v1_video(c.v1_get(f"videos/{val}", label=f"video {val}"), c.target_tz)
        rows, _ = c.v1_paged(f"videos/{val}/contributors", limit=max(limit, 200), label=f"video {val} credits")
        groups = _group_credits(rows)
        if rf:
            groups = [g for g in groups if rf in g["role"].lower()]
        return {"kind": "video", "subject": {"id": vid["id"], "title": vid["title"], "artist_names": vid["artist_names"]}, "credits": groups}

    if resolved_kind == "album":
        alb = slim_v1_album(c.v1_get(f"albums/{val}", label=f"album {val}"))
        rows, _ = c.v1_paged(f"albums/{val}/items/credits", limit=max(limit, 200), label=f"album {val} credits")
        per_track: list[dict[str, Any]] = []
        role_counts: dict[str, dict[tuple[str, str | None], int]] = {}
        for entry in rows:
            inner = entry.get("item") or {}
            raw_credits = entry.get("credits") or []
            norm_groups: list[dict[str, Any]] = []
            for cg in raw_credits:
                role_name = (cg.get("type") or "Contributor").strip()
                if rf and rf not in role_name.lower():
                    continue
                people = []
                for p in cg.get("contributors") or []:
                    nm = (p.get("name") or "").strip()
                    pid = str(p["id"]) if p.get("id") is not None else None
                    if nm:
                        person: dict[str, Any] = {"name": nm}
                        if pid:
                            person["id"] = pid
                        people.append(person)
                        bucket = role_counts.setdefault(role_name, {})
                        bucket[(nm, pid)] = bucket.get((nm, pid), 0) + 1
                if people:
                    norm_groups.append({"role": role_name, "contributors": people})
            per_track.append({
                "track_number": inner.get("trackNumber"),
                "volume_number": inner.get("volumeNumber"),
                "id": str(inner.get("id") or ""),
                "title": inner.get("title") or "",
                "credits": norm_groups,
            })
        summary = [
            {
                "role": rname,
                "contributors": [
                    {"name": nm, **({"id": pid} if pid else {}), "track_count": cnt}
                    for (nm, pid), cnt in sorted(cmap.items(), key=lambda kv: (-kv[1], kv[0][0]))
                ],
            }
            for rname, cmap in role_counts.items()
        ]
        return {
            "kind": "album",
            "subject": {"id": alb["id"], "title": alb["title"], "artist_names": alb["artist_names"]},
            "role_summary": summary,
            "tracks": per_track,
        }

    if resolved_kind == "artist":
        aid, _ = _resolve_artist_id(c, val)
        art = slim_v1_artist(c.v1_get(f"artists/{aid}", label=f"artist {aid}"))
        page = c.v1_get(
            "pages/artist",
            {"artistId": aid, "locale": c.locale, "deviceType": "BROWSER"},
            label=f"artist {aid} page",
        )
        credit_mod = None
        for row in page.get("rows") or []:
            for mod in row.get("modules") or []:
                if mod.get("type") == "ITEM_LIST_WITH_ROLES":
                    credit_mod = mod
                    break
        if not credit_mod:
            return {"kind": "artist", "subject": {"id": art["id"], "name": art["name"]}, "total_credits": 0, "items": []}
        fetch_cap = limit * 3 if rf else limit
        raw_items, total = _page_module_items(c, credit_mod, fetch_cap)
        credited_tracks: list[dict[str, Any]] = []
        for entry in raw_items:
            roles = [
                r.get("name") or r.get("category")
                for r in (entry.get("roles") or [])
                if isinstance(r, dict) and (r.get("name") or r.get("category"))
            ]
            if rf and not any(rf in rl.lower() for rl in roles):
                continue
            inner = entry.get("item") if isinstance(entry.get("item"), dict) else entry
            tr = slim_v1_track(inner, c.target_tz)
            tr["credited_roles"] = roles
            credited_tracks.append(tr)
            if len(credited_tracks) >= limit:
                break
        return {
            "kind": "artist",
            "subject": {"id": art["id"], "name": art["name"]},
            "total_credits": total,
            "items": credited_tracks,
        }

    raise RefError(f"credits supports track, album, video, or artist references, not {resolved_kind}")


def cmd_album(
    c: TidalClient,
    ref: str,
    *,
    include_tracks: bool = True,
    with_credits: bool = False,
    with_review: bool = False,
    with_similar: bool = False,
    limit: int = 200,
) -> dict[str, Any]:
    aid = expect_ref(ref, "album")
    raw = c.v1_get(f"albums/{aid}", label=f"album {aid}")
    album = slim_v1_album(raw)

    if include_tracks:
        t_cap = max(limit, int(album.get("track_count") or 0) + int(album.get("video_count") or 0), 100)
        rows, _ = c.v1_paged(f"albums/{aid}/items", limit=t_cap, page_size=100, label=f"album {aid} items")
        tracks: list[dict[str, Any]] = []
        for r in rows:
            inner = r.get("item") if isinstance(r.get("item"), dict) else r
            rtype = (r.get("type") or inner.get("type") or "track").lower()
            if rtype == "video":
                v = slim_v1_video(inner, c.target_tz)
                v["item_type"] = "video"
                tracks.append(v)
            else:
                t = slim_v1_track(inner, c.target_tz)
                t["item_type"] = "track"
                tracks.append(t)
        album["items"] = tracks

    if with_review:
        try:
            rev = c.v1_get(f"albums/{aid}/review", label=f"album {aid} review")
            text, links = clean_tidal_text(rev.get("text"))
            upd_iso, _ = format_timestamp(rev.get("lastUpdated"), c.target_tz)
            album["review"] = {
                "source": rev.get("source"),
                "last_updated_iso": upd_iso,
                "text": text,
                "links": links,
            }
        except TidalError as exc:
            if exc.status == 404:
                album["review"] = None
            else:
                raise

    if with_credits:
        cred = cmd_credits(c, aid, kind="album", limit=limit)
        album["role_summary"] = cred["role_summary"]
        album["track_credits"] = cred["tracks"]

    if with_similar:
        try:
            rows, _ = c.v1_paged(f"albums/{aid}/similar", limit=min(limit, 50), label=f"album {aid} similar")
            album["similar_albums"] = [slim_v1_album(x) for x in rows]
        except TidalError as exc:
            if exc.status == 404:
                album["similar_albums"] = []
            else:
                raise

    return album


def cmd_artist(
    c: TidalClient,
    ref: str,
    *,
    with_bio: bool = False,
    with_top: bool = False,
    with_albums: bool = False,
    with_singles: bool = False,
    with_compilations: bool = False,
    with_videos: bool = False,
    with_similar: bool = False,
    with_radio: bool = False,
    with_playlists: bool = False,
    with_appears_on: bool = False,
    with_credits: bool = False,
    with_all: bool = False,
    limit: int = 25,
) -> dict[str, Any]:
    raw_ref = expect_ref(ref, "artist")
    aid, oa_artist = _resolve_artist_id(c, raw_ref)

    try:
        v1_art = slim_v1_artist(c.v1_get(f"artists/{aid}", label=f"artist {aid}"))
    except TidalError:
        if oa_artist is not None:
            v1_art = oa_artist
        else:
            raise

    if oa_artist is not None:
        for k in ("handle", "user_id", "owner_type", "followers", "following", "external_links"):
            if oa_artist.get(k) and not v1_art.get(k):
                v1_art[k] = oa_artist[k]
        if oa_artist.get("handle"):
            v1_art["url"] = f"https://tidal.com/@{oa_artist['handle']}"

    if with_all:
        with_bio = with_top = with_albums = with_singles = with_similar = True

    if with_bio:
        try:
            bio_raw = c.v1_get(f"artists/{aid}/bio", label=f"artist {aid} bio")
            text, links = clean_tidal_text(bio_raw.get("text"))
            upd_iso, _ = format_timestamp(bio_raw.get("lastUpdated"), c.target_tz)
            v1_art["bio"] = {
                "source": bio_raw.get("source"),
                "last_updated_iso": upd_iso,
                "text": text,
                "links": links,
            }
        except TidalError as exc:
            if exc.status == 404:
                v1_art["bio"] = (
                    {"source": "TIDAL", "last_updated_iso": None, "text": oa_artist["bio"], "links": oa_artist.get("bio_links", [])}
                    if oa_artist and oa_artist.get("bio")
                    else None
                )
            else:
                raise
        try:
            lks = c.v1_get(f"artists/{aid}/links", label=f"artist {aid} links")
            ext = [
                {"type": x.get("siteName") or "LINK", "url": x["url"]}
                for x in (lks.get("items") or [])
                if isinstance(x, dict) and x.get("url")
            ]
            if ext:
                v1_art["external_links"] = ext
        except TidalError as exc:
            if exc.status != 404:
                raise

    if with_top:
        rows, _ = c.v1_paged(f"artists/{aid}/toptracks", limit=limit, label=f"artist {aid} top tracks")
        v1_art["top_tracks"] = [slim_v1_track(r, c.target_tz) for r in rows]

    if with_albums:
        rows, _ = c.v1_paged(f"artists/{aid}/albums", limit=limit, label=f"artist {aid} albums")
        v1_art["albums"] = [slim_v1_album(r) for r in rows]

    if with_singles:
        rows, _ = c.v1_paged(
            f"artists/{aid}/albums",
            limit=limit,
            extra_params={"filter": "EPSANDSINGLES"},
            label=f"artist {aid} singles",
        )
        v1_art["eps_and_singles"] = [slim_v1_album(r) for r in rows]

    if with_compilations:
        rows, _ = c.v1_paged(
            f"artists/{aid}/albums",
            limit=limit,
            extra_params={"filter": "COMPILATIONS"},
            label=f"artist {aid} compilations",
        )
        v1_art["compilations"] = [slim_v1_album(r) for r in rows]

    if with_videos:
        rows, _ = c.v1_paged(f"artists/{aid}/videos", limit=limit, label=f"artist {aid} videos")
        v1_art["videos"] = [slim_v1_video(r, c.target_tz) for r in rows]

    if with_radio:
        rows, _ = c.v1_paged(f"artists/{aid}/radio", limit=limit, label=f"artist {aid} radio")
        v1_art["radio_tracks"] = [slim_v1_track(r, c.target_tz) for r in rows]

    need_page = with_playlists or with_appears_on or with_credits
    page_data: dict[str, Any] | None = None

    if with_similar:
        try:
            rows, _ = c.v1_paged(f"artists/{aid}/similar", limit=limit, label=f"artist {aid} similar")
            v1_art["similar_artists"] = [slim_v1_artist(r) for r in rows]
        except TidalError as exc:
            if exc.status == 404:
                v1_art["similar_artists"] = []
                need_page = True
            else:
                raise

    if need_page:
        page_data = c.v1_get(
            "pages/artist",
            {"artistId": aid, "locale": c.locale, "deviceType": "BROWSER"},
            label=f"artist {aid} page",
        )
        for row in page_data.get("rows") or []:
            for mod in row.get("modules") or []:
                mtitle = (mod.get("title") or "").strip().lower()
                mtype = mod.get("type") or ""
                if with_playlists and mtitle == "playlists":
                    raw_pl, _ = _page_module_items(c, mod, limit)
                    pls = []
                    for entry in raw_pl:
                        inner = entry.get("item") if isinstance(entry.get("item"), dict) else entry
                        if inner.get("uuid"):
                            pls.append(slim_v1_playlist(inner, c.target_tz))
                    v1_art["playlists"] = pls
                elif with_appears_on and "appears on" in mtitle:
                    raw_ap, _ = _page_module_items(c, mod, limit)
                    v1_art["appears_on"] = [
                        slim_v1_album(e.get("item") if isinstance(e.get("item"), dict) else e)
                        for e in raw_ap
                    ]
                elif with_credits and mtype == "ITEM_LIST_WITH_ROLES":
                    raw_cr, total_cr = _page_module_items(c, mod, limit)
                    cr_list = []
                    for entry in raw_cr:
                        roles = [
                            r.get("name") or r.get("category")
                            for r in (entry.get("roles") or [])
                            if isinstance(r, dict) and (r.get("name") or r.get("category"))
                        ]
                        inner = entry.get("item") if isinstance(entry.get("item"), dict) else entry
                        tr = slim_v1_track(inner, c.target_tz)
                        tr["credited_roles"] = roles
                        cr_list.append(tr)
                    v1_art["credited_tracks_total"] = total_cr
                    v1_art["credited_tracks"] = cr_list
                elif with_similar and not v1_art.get("similar_artists") and mtype == "ARTIST_LIST":
                    raw_sim, _ = _page_module_items(c, mod, limit)
                    v1_art["similar_artists"] = [slim_v1_artist(r) for r in raw_sim]

    return v1_art


def cmd_playlist(
    c: TidalClient,
    ref: str,
    *,
    include_items: bool = True,
    limit: int = 500,
    sort_by: str = "index",
    reverse: bool = False,
    query: str | None = None,
) -> dict[str, Any]:
    uid = expect_ref(ref, "playlist")
    effective_limit = 10000 if limit <= 0 else min(limit, 10000)

    use_oa_fallback = False
    use_v1_user = False
    try:
        raw_pl = c.v1_get(f"playlists/{uid}", label=f"playlist {uid}")
        pl = slim_v1_playlist(raw_pl, c.target_tz)
    except TidalError as exc:
        if exc.status in (401, 403, 404) and c.has_user_auth:
            try:
                raw_pl = c.v1_get(f"playlists/{uid}", use_user_auth=True, label=f"playlist {uid}")
                pl = slim_v1_playlist(raw_pl, c.target_tz)
                use_v1_user = True
            except TidalError:
                use_oa_fallback = True
        elif exc.status in (401, 403, 404) and c.has_app_auth:
            use_oa_fallback = True
        else:
            raise

    entries: list[dict[str, Any]] = []
    total_items: int | None = None

    # When sorting by `dateAdded`, reversing, or filtering by `--query`, we must
    # read the full playlist before slicing to `effective_limit`, because `v1`
    # paginates strictly in playlist index order and newest additions sit at the end.
    need_full_scan = bool(query or sort_by == "added" or reverse)
    fetch_cap = 10000 if need_full_scan else effective_limit

    if use_oa_fallback:
        doc = c.oa_request(
            "GET",
            f"playlists/{uid}",
            params={
                "countryCode": c.country,
                "include": "coverArt,owners,ownerProfiles,curators",
            },
            require_user=c.has_user_auth,
            label=f"playlist {uid}",
        )
        if not isinstance(doc.data, dict):
            raise TidalError(f"playlist {uid}: not found", status=404)
        pl = slim_oa_playlist(doc, doc.data, c.target_tz)
        if include_items:
            pairs, items_doc = c.oa_paged_relationship(
                f"playlists/{uid}/relationships/items",
                params={
                    "countryCode": c.country,
                    "include": "items.artists,items.albums.coverArt",
                },
                limit=fetch_cap,
                require_user=c.has_user_auth,
                label=f"playlist {uid} items",
            )
            for pos, (obj, meta) in enumerate(pairs, 1):
                rtype = str(obj.get("type") or "tracks")
                is_vid = rtype == "videos"
                media = slim_oa_video(items_doc, obj, c.target_tz) if is_vid else slim_oa_track(items_doc, obj, c.target_tz)
                added_iso, added_disp = format_timestamp(meta.get("addedAt"), c.target_tz)
                entries.append({
                    "position": pos,
                    "index": pos,
                    "item_id": meta.get("itemId"),
                    "item_type": "video" if is_vid else "track",
                    "added_iso": added_iso,
                    "added_display": added_disp,
                    "item": media,
                })
            total_items = pl.get("track_count") or len(entries)
    elif include_items:
        raw_rows, total_items = c.v1_paged(
            f"playlists/{uid}/items",
            limit=fetch_cap,
            page_size=100,
            use_user_auth=use_v1_user,
            label=f"playlist {uid} items",
        )
        entries = [
            slim_v1_playlist_entry(row, idx, c.target_tz)
            for idx, row in enumerate(raw_rows, 1)
        ]

    if include_items:
        if query:
            q = query.strip().lower()
            entries = [
                e for e in entries
                if q in (e["item"].get("title") or "").lower()
                or q in (e["item"].get("artist_names") or "").lower()
                or q in ((e["item"].get("album") or {}).get("title") or "").lower()
            ]
        if sort_by == "added":
            entries.sort(key=_added_sort_key, reverse=reverse)
        elif reverse:
            entries.reverse()
        entries = entries[:effective_limit]

    out = dict(pl)
    if include_items:
        out["total_items"] = total_items if total_items is not None else len(entries)
        out["items"] = entries
    return out


def cmd_mix(c: TidalClient, ref: str, *, limit: int = 100) -> dict[str, Any]:
    mid = expect_ref(ref, "mix")
    header: dict[str, Any] = {
        "id": mid,
        "url": f"https://tidal.com/browse/mix/{mid}",
        "title": None,
        "subtitle": None,
        "mix_type": None,
        "updated_iso": None,
        "cover_url": None,
    }
    try:
        page = c.v1_get(
            "pages/mix",
            {"mixId": mid, "locale": c.locale, "deviceType": "BROWSER"},
            label=f"mix {mid} page",
        )
        header["title"] = page.get("title")
        for row in page.get("rows") or []:
            for mod in row.get("modules") or []:
                mx = mod.get("mix")
                if isinstance(mx, dict):
                    header["title"] = mx.get("title") or header["title"]
                    header["subtitle"] = mx.get("subTitle") or mx.get("shortSubtitle")
                    header["mix_type"] = mx.get("mixType")
                    upd_iso, _ = format_timestamp(mx.get("updated"), c.target_tz)
                    header["updated_iso"] = upd_iso
                    imgs = mx.get("images") or {}
                    for sz in ("LARGE", "MEDIUM", "SMALL"):
                        if isinstance(imgs.get(sz), dict) and imgs[sz].get("url"):
                            header["cover_url"] = imgs[sz]["url"]
                            break
    except TidalError as exc:
        if exc.status not in (400, 404):
            raise

    rows, total = c.v1_paged(f"mixes/{mid}/items", limit=limit, page_size=100, label=f"mix {mid} items")
    items = []
    for r in rows:
        inner = r.get("item") if isinstance(r.get("item"), dict) else r
        rtype = (r.get("type") or inner.get("type") or "track").lower()
        items.append(slim_v1_video(inner, c.target_tz) if rtype == "video" else slim_v1_track(inner, c.target_tz))
    header["total_items"] = total if total is not None else len(items)
    header["items"] = items
    return header


def cmd_video(c: TidalClient, ref: str, *, with_credits: bool = False) -> dict[str, Any]:
    vid = expect_ref(ref, "video")
    video = slim_v1_video(c.v1_get(f"videos/{vid}", label=f"video {vid}"), c.target_tz)
    if with_credits:
        rows, _ = c.v1_paged(f"videos/{vid}/contributors", limit=200, label=f"video {vid} credits")
        video["credits"] = _group_credits(rows)
    return video


def cmd_radio(c: TidalClient, ref: str, *, kind: str = "auto", limit: int = 50) -> dict[str, Any]:
    if kind == "auto":
        try:
            parsed = parse_ref(ref)
            resolved_kind = "artist" if parsed.kind in ("artist", "handle") else parsed.kind
            val = f"@{parsed.value}" if parsed.kind == "handle" else parsed.value
        except RefError:
            resolved_kind = "track"
            val = expect_ref(ref, "track")
    else:
        resolved_kind = kind
        val = expect_ref(ref, kind)

    if resolved_kind == "track":
        rows, total = c.v1_paged(f"tracks/{val}/radio", limit=limit, label=f"track {val} radio")
    elif resolved_kind == "artist":
        aid, _ = _resolve_artist_id(c, val)
        val = aid
        rows, total = c.v1_paged(f"artists/{aid}/radio", limit=limit, label=f"artist {aid} radio")
    else:
        raise RefError(f"radio requires a track or artist reference, got {resolved_kind}")

    return {
        "seed_kind": resolved_kind,
        "seed_id": val,
        "total_items": total,
        "items": [slim_v1_track(r, c.target_tz) for r in rows],
    }


def cmd_genres(
    c: TidalClient,
    genre_path: str | None = None,
    *,
    kind: str = "playlists",
    limit: int = 25,
) -> Any:
    if not genre_path:
        raw = c.v1_get("genres", label="genres")
        return [
            {
                "name": g.get("name") or "",
                "path": g.get("path") or "",
                "has_playlists": bool(g.get("hasPlaylists")),
                "has_albums": bool(g.get("hasAlbums")),
                "has_tracks": bool(g.get("hasTracks")),
                "image_url": image_url(g.get("image"), "640x640"),
            }
            for g in (raw if isinstance(raw, list) else [])
        ]
    rows, total = c.v1_paged(f"genres/{genre_path}/{kind}", limit=limit, label=f"genre {genre_path} {kind}")
    if kind == "playlists":
        items = [slim_v1_playlist(r, c.target_tz) for r in rows]
    elif kind == "albums":
        items = [slim_v1_album(r) for r in rows]
    else:
        items = [slim_v1_track(r, c.target_tz) for r in rows]
    return {"genre": genre_path, "kind": kind, "total_items": total, "items": items}


def cmd_moods(c: TidalClient, mood_path: str | None = None, *, limit: int = 25) -> Any:
    if not mood_path:
        raw = c.v1_get("moods", label="moods")
        return [
            {
                "name": m.get("name") or "",
                "path": m.get("path") or "",
                "has_playlists": bool(m.get("hasPlaylists")),
                "image_url": image_url(m.get("image"), "640x640"),
            }
            for m in (raw if isinstance(raw, list) else [])
        ]
    rows, total = c.v1_paged(f"moods/{mood_path}/playlists", limit=limit, label=f"mood {mood_path} playlists")
    return {
        "mood": mood_path,
        "total_items": total,
        "items": [slim_v1_playlist(r, c.target_tz) for r in rows],
    }


def _hydrate_oa_tracks_and_albums(c: TidalClient, doc: JsonApiDoc) -> None:
    """Hydrate missing artist/album names on OpenAPI v2 search results in bulk."""
    track_ids = [
        rid for (rtype, rid), obj in doc.by_key.items()
        if rtype == "tracks" and not doc.rel_identifiers(obj, "artists")
    ][:20]
    if track_ids:
        hdoc = c.oa_request(
            "GET",
            "tracks",
            params={
                "countryCode": c.country,
                "filter[id]": ",".join(track_ids),
                "include": "artists,albums.coverArt",
            },
            label="hydrate search tracks",
        )
        doc.merge_included(hdoc)

    album_ids = [
        rid for (rtype, rid), obj in doc.by_key.items()
        if rtype == "albums" and not doc.rel_identifiers(obj, "artists")
    ][:20]
    if album_ids:
        adoc = c.oa_request(
            "GET",
            "albums",
            params={
                "countryCode": c.country,
                "filter[id]": ",".join(album_ids),
                "include": "artists,coverArt",
            },
            label="hydrate search albums",
        )
        doc.merge_included(adoc)


def cmd_search(
    c: TidalClient,
    query: str,
    *,
    scope: str = "all",
    limit: int = 10,
    explicit_filter: str = "INCLUDE",
) -> dict[str, Any]:
    q = (query or "").strip()
    if not q:
        raise ConfigError("search query cannot be empty")

    # Prefer OpenAPI v2 searchResults when app credentials or user token are set.
    if c.has_app_auth or c.has_user_auth:
        rel_map = {
            "tracks": "tracks",
            "albums": "albums",
            "artists": "artists",
            "playlists": "playlists",
            "videos": "videos",
            "top": "topHits",
        }
        inc = (
            rel_map[scope]
            if scope in rel_map
            else "topHits,tracks,albums,artists,playlists,videos"
        )
        try:
            doc = c.oa_request(
                "GET",
                "searchResults",
                params={
                    "filter[query]": q,
                    "countryCode": c.country,
                    "explicitFilter": explicit_filter.upper(),
                    "include": inc,
                },
                label="search",
            )
            sr = doc.data[0] if isinstance(doc.data, list) and doc.data else (doc.data if isinstance(doc.data, dict) else {})
            _hydrate_oa_tracks_and_albums(c, doc)

            def _take(rel: str, fn) -> list[dict[str, Any]]:
                return [fn(obj) for obj, _ in doc.rel_objects(sr, rel)[:limit]]

            out: dict[str, Any] = {"query": q}
            if scope in ("all", "top"):
                out["top_hits"] = [slim_oa_resource(doc, obj, c.target_tz) for obj, _ in doc.rel_objects(sr, "topHits")[:limit]]
            if scope in ("all", "tracks"):
                out["tracks"] = _take("tracks", lambda o: slim_oa_track(doc, o, c.target_tz))
            if scope in ("all", "albums"):
                out["albums"] = _take("albums", lambda o: slim_oa_album(doc, o))
            if scope in ("all", "artists"):
                out["artists"] = _take("artists", lambda o: slim_oa_artist(doc, o))
            if scope in ("all", "playlists"):
                out["playlists"] = _take("playlists", lambda o: slim_oa_playlist(doc, o, c.target_tz))
            if scope in ("all", "videos"):
                out["videos"] = _take("videos", lambda o: slim_oa_video(doc, o, c.target_tz))
            return out
        except TidalError:
            if not c.has_user_auth:
                raise

    # Fallback: `api.tidal.com/v1/search` with a user bearer token
    if c.has_user_auth:
        type_map = {
            "all": "ARTISTS,ALBUMS,TRACKS,VIDEOS,PLAYLISTS",
            "top": "ARTISTS,ALBUMS,TRACKS,VIDEOS,PLAYLISTS",
            "tracks": "TRACKS",
            "albums": "ALBUMS",
            "artists": "ARTISTS",
            "playlists": "PLAYLISTS",
            "videos": "VIDEOS",
        }
        raw = c.v1_get(
            "search",
            {"query": q, "limit": limit, "offset": 0, "types": type_map[scope]},
            use_user_auth=True,
            label="v1/search",
        )
        out_v1: dict[str, Any] = {"query": q}
        if scope in ("all", "top") and raw.get("topHit"):
            th = raw["topHit"]
            tht = (th.get("type") or "").upper()
            val = th.get("value") or {}
            if tht == "TRACKS":
                hit = {**slim_v1_track(val, c.target_tz), "resource_type": "track"}
            elif tht == "ALBUMS":
                hit = {**slim_v1_album(val), "resource_type": "album"}
            elif tht == "ARTISTS":
                hit = {**slim_v1_artist(val), "resource_type": "artist"}
            elif tht == "PLAYLISTS":
                hit = {**slim_v1_playlist(val, c.target_tz), "resource_type": "playlist"}
            else:
                hit = {**slim_v1_video(val, c.target_tz), "resource_type": "video"}
            out_v1["top_hits"] = [hit]
        if scope in ("all", "tracks"):
            out_v1["tracks"] = [slim_v1_track(x, c.target_tz) for x in ((raw.get("tracks") or {}).get("items") or [])[:limit]]
        if scope in ("all", "albums"):
            out_v1["albums"] = [slim_v1_album(x) for x in ((raw.get("albums") or {}).get("items") or [])[:limit]]
        if scope in ("all", "artists"):
            out_v1["artists"] = [slim_v1_artist(x) for x in ((raw.get("artists") or {}).get("items") or [])[:limit]]
        if scope in ("all", "playlists"):
            out_v1["playlists"] = [slim_v1_playlist(x, c.target_tz) for x in ((raw.get("playlists") or {}).get("items") or [])[:limit]]
        if scope in ("all", "videos"):
            out_v1["videos"] = [slim_v1_video(x, c.target_tz) for x in ((raw.get("videos") or {}).get("items") or [])[:limit]]
        return out_v1

    raise ConfigError(
        "TIDAL catalogue search requires authentication. Set TIDAL_CLIENT_ID and "
        "TIDAL_CLIENT_SECRET (from https://developer.tidal.com/dashboard), or TIDAL_ACCESS_TOKEN, "
        "in $HERMES_HOME/.env and reload the skill."
    )


def cmd_suggest(c: TidalClient, query: str, *, limit: int = 10) -> dict[str, Any]:
    q = (query or "").strip()
    if not q:
        raise ConfigError("suggestion query cannot be empty")
    doc = c.oa_request(
        "GET",
        "searchSuggestions",
        params={
            "filter[query]": q,
            "countryCode": c.country,
            "include": "directHits",
        },
        label="searchSuggestions",
    )
    row = doc.data[0] if isinstance(doc.data, list) and doc.data else (doc.data if isinstance(doc.data, dict) else {})
    attrs = row.get("attributes") or {}
    history = [s.get("query") for s in (attrs.get("history") or []) if isinstance(s, dict) and s.get("query")]
    suggestions = [s.get("query") for s in (attrs.get("suggestions") or []) if isinstance(s, dict) and s.get("query")]
    direct_hits = [slim_oa_resource(doc, obj, c.target_tz) for obj, _ in doc.rel_objects(row, "directHits")[:limit]]
    return {
        "query": q,
        "suggestions": suggestions[:limit],
        "history": history[:limit],
        "direct_hits": direct_hits,
    }


def cmd_lookup(
    c: TidalClient,
    *,
    isrc: str | None = None,
    upc: str | None = None,
) -> dict[str, Any]:
    if bool(isrc) == bool(upc):
        raise ConfigError("pass exactly one of --isrc or --upc")
    if isrc:
        code = validate_isrc(isrc)
        doc = c.oa_request(
            "GET",
            "tracks",
            params={
                "countryCode": c.country,
                "filter[isrc]": code,
                "include": "artists,albums.coverArt",
            },
            label=f"ISRC {code}",
        )
        rows = doc.data if isinstance(doc.data, list) else []
        return {"isrc": code, "tracks": [slim_oa_track(doc, r, c.target_tz) for r in rows]}
    code = validate_upc(upc or "")
    doc = c.oa_request(
        "GET",
        "albums",
        params={
            "countryCode": c.country,
            "filter[barcodeId]": code,
            "include": "artists,coverArt",
        },
        label=f"UPC {code}",
    )
    rows = doc.data if isinstance(doc.data, list) else []
    return {"upc": code, "albums": [slim_oa_album(doc, r) for r in rows]}


def cmd_user(
    c: TidalClient,
    ref: str,
    *,
    with_playlists: bool = True,
    limit: int = 50,
) -> dict[str, Any]:
    target = expect_ref(ref, "user")

    # 1. `me` -> authenticated user's account + linked profile + playlists
    if target.lower() == "me":
        c.get_user_bearer()
        profile: dict[str, Any] = {
            "user_id": None,
            "username": None,
            "first_name": None,
            "last_name": None,
            "full_name": None,
            "email": None,
            "country": c.country,
            "handle": None,
            "profile_id": None,
            "owner_type": None,
            "followers": None,
            "following": None,
            "url": None,
            "picture_url": None,
            "external_links": [],
        }
        try:
            doc = c.oa_request(
                "GET",
                "users/me",
                params={"include": "artist"},
                require_user=True,
                label="users/me",
            )
            if isinstance(doc.data, dict):
                uid = str(doc.data.get("id") or "")
                ua = doc.data.get("attributes") or {}
                profile["user_id"] = uid or profile["user_id"]
                profile["username"] = ua.get("username")
                profile["first_name"] = ua.get("firstName")
                profile["last_name"] = ua.get("lastName")
                profile["email"] = ua.get("email")
                profile["country"] = ua.get("country") or profile["country"]
                art_rels = doc.rel_objects(doc.data, "artist")
                if art_rels:
                    oa_p = slim_oa_artist(doc, art_rels[0][0])
                    profile["handle"] = oa_p.get("handle")
                    profile["profile_id"] = oa_p.get("id")
                    profile["owner_type"] = oa_p.get("owner_type")
                    profile["followers"] = oa_p.get("followers")
                    profile["following"] = oa_p.get("following")
                    profile["picture_url"] = oa_p.get("picture_url")
                    profile["external_links"] = oa_p.get("external_links") or []
        except TidalError:
            uid = c.current_user_id()
            raw_u = c.v1_get(f"users/{uid}", use_user_auth=True, label=f"users/{uid}")
            profile["user_id"] = str(raw_u.get("id") or uid)
            profile["username"] = raw_u.get("username")
            profile["first_name"] = raw_u.get("firstName")
            profile["last_name"] = raw_u.get("lastName")
            profile["email"] = raw_u.get("email")
            profile["country"] = raw_u.get("countryCode") or profile["country"]
            profile["picture_url"] = image_url(raw_u.get("picture"), "750x750")

        names = [x for x in (profile["first_name"], profile["last_name"]) if x]
        profile["full_name"] = " ".join(names) if names else None
        if profile["handle"]:
            profile["url"] = f"https://tidal.com/@{profile['handle']}"
        elif profile["user_id"]:
            profile["url"] = f"https://tidal.com/browse/user/{profile['user_id']}"

        if with_playlists and profile["user_id"]:
            profile["playlists"] = _fetch_user_public_playlists(c, profile["user_id"], limit=limit, include_own=True)
        return profile

    # 2. `@handle` -> public profile via OpenAPI v2 `artists?filter[handle]=...`
    if target.startswith("@"):
        handle = target[1:]
        doc = c.oa_request(
            "GET",
            "artists",
            params={
                "countryCode": c.country,
                "filter[handle]": handle,
                "include": "profileArt,biography,owners",
            },
            label=f"profile @{handle}",
        )
        rows = doc.data if isinstance(doc.data, list) else []
        if not rows:
            raise TidalError(f"profile @{handle}: not found (HTTP 404)", status=404)
        oa_p = slim_oa_artist(doc, rows[0])
        out = {
            "user_id": oa_p.get("user_id"),
            "profile_id": oa_p.get("id"),
            "name": oa_p.get("name"),
            "handle": oa_p.get("handle") or handle,
            "owner_type": oa_p.get("owner_type"),
            "followers": oa_p.get("followers"),
            "following": oa_p.get("following"),
            "bio": oa_p.get("bio"),
            "url": f"https://tidal.com/@{oa_p.get('handle') or handle}",
            "picture_url": oa_p.get("picture_url"),
            "external_links": oa_p.get("external_links") or [],
        }
        if with_playlists and out["user_id"]:
            out["playlists"] = _fetch_user_public_playlists(c, out["user_id"], limit=limit)
        elif with_playlists:
            out["playlists"] = []
        return out

    # 3. Numeric `<user-id>` -> OpenAPI v2 `artists?filter[owners.id]=...` + `playlists?filter[owners.id]=...`
    #    plus `v1/users/{id}` / `v2/user-playlists/{id}/public` when user auth is active.
    uid = target
    out_num: dict[str, Any] = {
        "user_id": uid,
        "profile_id": None,
        "name": None,
        "handle": None,
        "owner_type": None,
        "followers": None,
        "following": None,
        "url": f"https://tidal.com/browse/user/{uid}",
        "picture_url": None,
        "external_links": [],
    }
    found_any = False

    if c.has_app_auth or c.has_user_auth:
        try:
            doc = c.oa_request(
                "GET",
                "artists",
                params={
                    "countryCode": c.country,
                    "filter[owners.id]": uid,
                    "include": "profileArt,biography",
                },
                label=f"user {uid} profile",
            )
            rows = doc.data if isinstance(doc.data, list) else []
            if rows:
                found_any = True
                oa_p = slim_oa_artist(doc, rows[0])
                out_num.update({
                    "profile_id": oa_p.get("id"),
                    "name": oa_p.get("name"),
                    "handle": oa_p.get("handle"),
                    "owner_type": oa_p.get("owner_type"),
                    "followers": oa_p.get("followers"),
                    "following": oa_p.get("following"),
                    "bio": oa_p.get("bio"),
                    "picture_url": oa_p.get("picture_url"),
                    "external_links": oa_p.get("external_links") or [],
                })
                if oa_p.get("handle"):
                    out_num["url"] = f"https://tidal.com/@{oa_p['handle']}"
        except TidalError as exc:
            if exc.status not in (400, 403, 404) and not c.has_user_auth:
                raise

    if c.has_user_auth:
        try:
            raw_u = c.v1_get(f"users/{uid}", use_user_auth=True, label=f"users/{uid}")
            found_any = True
            fn = " ".join(x for x in (raw_u.get("firstName"), raw_u.get("lastName")) if x).strip()
            out_num["name"] = out_num["name"] or fn or raw_u.get("username")
            out_num["picture_url"] = out_num["picture_url"] or image_url(raw_u.get("picture"), "750x750")
        except TidalError as exc:
            if exc.status not in (403, 404):
                raise

    if not (c.has_app_auth or c.has_user_auth):
        raise ConfigError(
            "Reading TIDAL user profiles requires TIDAL_CLIENT_ID and TIDAL_CLIENT_SECRET "
            "(or TIDAL_ACCESS_TOKEN) in $HERMES_HOME/.env."
        )

    if with_playlists:
        pls = _fetch_user_public_playlists(c, uid, limit=limit)
        if pls:
            found_any = True
        out_num["playlists"] = pls

    if not found_any:
        raise TidalError(f"user {uid}: not found or has no public profile/playlists", status=404)
    return out_num


def _fetch_user_public_playlists(
    c: TidalClient,
    user_id: str,
    *,
    limit: int = 50,
    include_own: bool = False,
) -> list[dict[str, Any]]:
    if c.has_app_auth or c.has_user_auth:
        try:
            pairs, doc = c.oa_paged_relationship(
                "playlists",
                params={
                    "countryCode": c.country,
                    "filter[owners.id]": user_id,
                    "include": "coverArt,curators",
                },
                limit=limit,
                require_user=include_own and c.has_user_auth,
                label=f"user {user_id} playlists",
            )
            return [slim_oa_playlist(doc, obj, c.target_tz) for obj, _ in pairs]
        except TidalError:
            if not c.has_user_auth:
                raise

    if c.has_user_auth:
        if include_own:
            rows, _ = c.v1_paged(
                f"users/{user_id}/playlistsAndFavoritePlaylists",
                limit=limit,
                page_size=min(50, limit),
                use_user_auth=True,
                label=f"user {user_id} playlists",
            )
            return [
                slim_v1_playlist(r.get("playlist") if isinstance(r.get("playlist"), dict) else r, c.target_tz)
                for r in rows
            ]
        rows, _ = c.v1_paged(
            f"user-playlists/{user_id}/public",
            limit=limit,
            page_size=min(50, limit),
            use_user_auth=True,
            base=API_V2,
            label=f"user {user_id} public playlists",
        )
        return [
            slim_v1_playlist(r["playlist"], c.target_tz)
            for r in rows
            if isinstance(r.get("playlist"), dict)
        ]
    return []


def cmd_collection(
    c: TidalClient,
    kind: str,
    *,
    limit: int = 50,
    sort: str | None = None,
    query: str | None = None,
) -> dict[str, Any]:
    uid = c.current_user_id()
    norm_kind = "playlists" if kind in ("playlists", "favourites", "favorites") else kind

    if norm_kind == "mixes":
        rows, total = c.v1_paged(
            "favorites/mixes",
            limit=limit,
            page_size=min(50, limit),
            use_user_auth=True,
            base=API_V2,
            label="saved mixes",
        )
        items = [
            {
                "id": r.get("id"),
                "title": r.get("title") or ((r.get("titleTextInfo") or {}).get("text")),
                "subtitle": r.get("subTitle") or ((r.get("subTitleTextInfo") or {}).get("text")),
                "mix_type": r.get("mixType") or r.get("type"),
                "added_iso": format_timestamp(r.get("dateAdded"), c.target_tz)[0],
                "url": f"https://tidal.com/browse/mix/{r['id']}" if r.get("id") else None,
            }
            for r in rows
        ]
        return {"kind": "mixes", "user_id": uid, "total_items": total or len(items), "items": items}

    if norm_kind == "folders":
        pairs, _ = c.oa_paged_relationship(
            "userCollectionFolders",
            params={"filter[owners.id]": uid} if False else None,
            limit=limit,
            require_user=True,
            label="collection folders",
        )
        folders = [
            {
                "id": obj.get("id"),
                "name": (obj.get("attributes") or {}).get("name"),
                "item_count": (obj.get("attributes") or {}).get("numberOfItems"),
                "created_iso": format_timestamp((obj.get("attributes") or {}).get("createdAt"), c.target_tz)[0],
            }
            for obj, _ in pairs
        ]
        return {"kind": "folders", "user_id": uid, "items": folders}

    oa_map = {
        "tracks": ("userCollectionTracks", "items.artists,items.albums.coverArt", lambda d, o: slim_oa_track(d, o, c.target_tz)),
        "albums": ("userCollectionAlbums", "items.artists,items.coverArt", slim_oa_album),
        "artists": ("userCollectionArtists", "items.profileArt", slim_oa_artist),
        "playlists": ("userCollectionPlaylists", "items.coverArt,items.curators", lambda d, o: slim_oa_playlist(d, o, c.target_tz)),
        "videos": ("userCollectionVideos", "items.artists,items.thumbnailArt", lambda d, o: slim_oa_video(d, o, c.target_tz)),
    }
    coll_res, inc, slimmer = oa_map[norm_kind]
    params: dict[str, Any] = {"include": inc}
    if sort:
        params["sort"] = sort
    if query:
        params["filter[self][matchesQuery]"] = query

    try:
        pairs, doc = c.oa_paged_relationship(
            f"{coll_res}/{uid}/relationships/items",
            params=params,
            limit=limit,
            require_user=True,
            label=f"collection {norm_kind}",
        )
        out_items = []
        for obj, meta in pairs:
            slimmed = slimmer(doc, obj)
            added_iso, added_disp = format_timestamp(meta.get("addedAt"), c.target_tz)
            out_items.append({"added_iso": added_iso, "added_display": added_disp, "item": slimmed})
        return {"kind": norm_kind, "user_id": uid, "items": out_items}
    except TidalError:
        # Fallback to v1 favourites when token holds legacy `r_usr` instead of `collection.read`
        v1_map = {
            "tracks": ("tracks", lambda x: slim_v1_track(x, c.target_tz)),
            "albums": ("albums", slim_v1_album),
            "artists": ("artists", slim_v1_artist),
            "playlists": ("playlists", lambda x: slim_v1_playlist(x, c.target_tz)),
            "videos": ("videos", lambda x: slim_v1_video(x, c.target_tz)),
        }
        seg, v1_slim = v1_map[norm_kind]
        rows, total = c.v1_paged(
            f"users/{uid}/favorites/{seg}",
            limit=limit,
            page_size=min(100, limit),
            extra_params={"order": "DATE", "orderDirection": "DESC"},
            use_user_auth=True,
            label=f"v1 favourites {seg}",
        )
        out_v1 = []
        for r in rows:
            inner = r.get("item") if isinstance(r.get("item"), dict) else r
            added_iso, added_disp = format_timestamp(r.get("created"), c.target_tz)
            out_v1.append({"added_iso": added_iso, "added_display": added_disp, "item": v1_slim(inner)})
        return {"kind": norm_kind, "user_id": uid, "total_items": total, "items": out_v1}


def cmd_my_mixes(c: TidalClient) -> dict[str, Any]:
    uid = c.current_user_id()
    mixes: list[dict[str, Any]] = []
    for res_name, mix_kind in (
        ("userDailyMixes", "DAILY_MIX"),
        ("userDiscoveryMixes", "DISCOVERY_MIX"),
        ("userNewReleaseMixes", "NEW_RELEASE_MIX"),
    ):
        try:
            doc = c.oa_request("GET", f"{res_name}/{uid}", require_user=True, label=res_name)
            rows = doc.data if isinstance(doc.data, list) else ([doc.data] if isinstance(doc.data, dict) else [])
            for obj in rows:
                attrs = obj.get("attributes") or {}
                mixes.append({
                    "id": obj.get("id"),
                    "mix_type": mix_kind,
                    "title": attrs.get("name") or attrs.get("title") or mix_kind,
                    "description": attrs.get("description"),
                    "url": f"https://tidal.com/browse/mix/{obj['id']}" if obj.get("id") else None,
                })
        except TidalError as exc:
            if exc.status not in (403, 404):
                raise

    if not mixes:
        page = c.v1_get(
            "pages/my_collection_my_mixes",
            {"locale": c.locale, "deviceType": "BROWSER"},
            use_user_auth=True,
            label="my mixes page",
        )
        for row in page.get("rows") or []:
            for mod in row.get("modules") or []:
                for m in ((mod.get("pagedList") or {}).get("items") or []):
                    if isinstance(m, dict) and m.get("id"):
                        mixes.append({
                            "id": m["id"],
                            "mix_type": m.get("mixType"),
                            "title": m.get("title"),
                            "description": m.get("subTitle"),
                            "url": f"https://tidal.com/browse/mix/{m['id']}",
                        })
    return {"user_id": uid, "mixes": mixes}


# ---------------------------------------------------------------------------
# Write operations (Tier 2 user OAuth2; require explicit user confirmation)
# ---------------------------------------------------------------------------


def cmd_playlist_create(
    c: TidalClient,
    name: str,
    *,
    description: str | None = None,
    visibility: str = "unlisted",
) -> dict[str, Any]:
    title = (name or "").strip()
    if not title:
        raise ConfigError("playlist name cannot be empty")
    attrs: dict[str, Any] = {
        "name": title,
        "accessType": visibility.upper(),
    }
    if description is not None:
        attrs["description"] = description
    doc = c.oa_request(
        "POST",
        "playlists",
        payload={"data": {"type": "playlists", "attributes": attrs}},
        require_user=True,
        label="create playlist",
    )
    if not isinstance(doc.data, dict):
        raise TidalError("create playlist: unexpected empty response")
    return slim_oa_playlist(doc, doc.data, c.target_tz)


def cmd_playlist_edit(
    c: TidalClient,
    playlist_ref: str,
    *,
    name: str | None = None,
    description: str | None = None,
    visibility: str | None = None,
) -> dict[str, Any]:
    pid = expect_ref(playlist_ref, "playlist")
    attrs: dict[str, Any] = {}
    if name is not None:
        attrs["name"] = name.strip()
    if description is not None:
        attrs["description"] = description
    if visibility is not None:
        attrs["accessType"] = visibility.upper()
    if not attrs:
        raise ConfigError("pass at least one of --name, --description, or --visibility")
    c.oa_request(
        "PATCH",
        f"playlists/{pid}",
        payload={"data": {"type": "playlists", "id": pid, "attributes": attrs}},
        require_user=True,
        label=f"edit playlist {pid}",
    )
    return cmd_playlist(c, pid, include_items=False)


def cmd_playlist_add(
    c: TidalClient,
    playlist_ref: str,
    item_refs: list[str],
    *,
    on_duplicates: str = "skip",
) -> dict[str, Any]:
    pid = expect_ref(playlist_ref, "playlist")
    if not item_refs:
        raise ConfigError("pass at least one track or video ID/URL to add")
    now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    data_items: list[dict[str, Any]] = []
    for raw in item_refs:
        try:
            parsed = parse_ref(raw)
        except RefError:
            parsed = ParsedRef("track", expect_ref(raw, "track"))
        if parsed.kind not in ("track", "video"):
            raise RefError(f"playlist-add accepts tracks or videos, got {parsed.kind}: {raw!r}")
        data_items.append({
            "type": "videos" if parsed.kind == "video" else "tracks",
            "id": parsed.value,
            "meta": {"addedAt": now_iso},
        })

    # OpenAPI v2 caps each add batch at 50 items.
    skipped: list[Any] = []
    added = 0
    for i in range(0, len(data_items), 50):
        batch = data_items[i : i + 50]
        doc = c.oa_request(
            "POST",
            f"playlists/{pid}/relationships/items",
            payload={"data": batch, "meta": {"onDuplicates": on_duplicates.upper()}},
            require_user=True,
            label=f"playlist {pid} add items",
        )
        batch_skipped = doc.meta.get("skipped") or []
        skipped.extend(batch_skipped)
        added += len(batch) - len(batch_skipped)
    return {
        "playlist_uuid": pid,
        "requested": len(data_items),
        "added": added,
        "skipped": skipped,
    }


def cmd_playlist_remove(
    c: TidalClient,
    playlist_ref: str,
    *,
    item_ids: list[str] | None = None,
    track_refs: list[str] | None = None,
) -> dict[str, Any]:
    pid = expect_ref(playlist_ref, "playlist")
    if not item_ids and not track_refs:
        raise ConfigError("pass --item-id <uuid> (from `playlist --json`) or --track <track-id-or-url>")

    pl_data = cmd_playlist(c, pid, include_items=True, limit=10000)
    want_item_ids = {x.strip().lower() for x in (item_ids or []) if x.strip()}
    want_track_ids = {expect_ref(x, "track") for x in (track_refs or []) if x.strip()}

    to_delete: list[dict[str, Any]] = []
    for entry in pl_data.get("items") or []:
        iid = (entry.get("item_id") or "").lower()
        mid = str(entry["item"].get("id") or "")
        if (iid and iid in want_item_ids) or (mid in want_track_ids and entry.get("item_id")):
            to_delete.append({
                "type": "videos" if entry["item_type"] == "video" else "tracks",
                "id": mid,
                "meta": {"itemId": entry["item_id"]},
            })

    if not to_delete:
        raise TidalError(f"playlist {pid}: no matching playlist entries found to remove", status=404)

    for i in range(0, len(to_delete), 50):
        batch = to_delete[i : i + 50]
        c.oa_request(
            "DELETE",
            f"playlists/{pid}/relationships/items",
            payload={"data": batch},
            require_user=True,
            label=f"playlist {pid} remove items",
        )
    return {"playlist_uuid": pid, "removed": len(to_delete)}


def cmd_collection_modify(
    c: TidalClient,
    action: str,
    kind: str,
    refs: list[str],
) -> dict[str, Any]:
    uid = c.current_user_id()
    singular_map = {
        "tracks": ("userCollectionTracks", "track", "tracks"),
        "albums": ("userCollectionAlbums", "album", "albums"),
        "artists": ("userCollectionArtists", "artist", "artists"),
        "playlists": ("userCollectionPlaylists", "playlist", "playlists"),
        "videos": ("userCollectionVideos", "video", "videos"),
    }
    coll_res, ref_kind, oa_type = singular_map[kind]
    ids = [expect_ref(r, ref_kind) for r in refs]
    if not ids:
        raise ConfigError("pass at least one resource ID or URL")

    method = "POST" if action == "add" else "DELETE"
    data = [{"type": oa_type, "id": rid} for rid in ids]
    for i in range(0, len(data), 50):
        c.oa_request(
            method,
            f"{coll_res}/{uid}/relationships/items",
            payload={"data": data[i : i + 50]},
            require_user=True,
            label=f"collection {action} {kind}",
        )
    return {"action": action, "kind": kind, "count": len(ids), "ids": ids}


def cmd_auth_url(
    c: TidalClient,
    redirect_uri: str,
    *,
    include_write: bool = False,
) -> dict[str, Any]:
    scopes = list(DEFAULT_PKCE_SCOPES)
    if include_write:
        scopes.extend(WRITE_PKCE_SCOPES)
    return build_pkce_auth_url(c.client_id, redirect_uri, scopes=scopes)


def cmd_inspect(c: TidalClient, ref: str, *, limit: int = 25) -> tuple[str, Any]:
    """Auto-detect any TIDAL URL, TRN, UUID, or `@handle` and run the matching read."""
    parsed = parse_ref(ref)
    if parsed.kind == "track":
        return "track", cmd_track(c, parsed.value, with_credits=True)
    if parsed.kind == "album":
        return "album", cmd_album(c, parsed.value, include_tracks=True)
    if parsed.kind == "artist":
        return "artist", cmd_artist(c, parsed.value, with_bio=True, with_top=True, limit=limit)
    if parsed.kind == "playlist":
        return "playlist", cmd_playlist(c, parsed.value, limit=limit)
    if parsed.kind == "mix":
        return "mix", cmd_mix(c, parsed.value, limit=limit)
    if parsed.kind == "video":
        return "video", cmd_video(c, parsed.value, with_credits=True)
    if parsed.kind in ("user", "handle"):
        u_ref = f"@{parsed.value}" if parsed.kind == "handle" else parsed.value
        return "user", cmd_user(c, u_ref, with_playlists=True, limit=limit)
    raise RefError(f"unsupported TIDAL resource kind: {parsed.kind}")
