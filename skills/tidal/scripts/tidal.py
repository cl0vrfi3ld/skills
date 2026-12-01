#!/usr/bin/env python3
"""TIDAL CLI client: tracks, lyrics, credits, albums, artists, playlists, mixes, search, and profiles.

Standard library only. Data is written to stdout and concise counts or warnings
go to stderr. Exit codes: 0 success, 1 network/API failure or not found,
2 missing credentials or invalid reference/arguments.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import sys
from typing import Any

_SCRIPT_DIR = str(pathlib.Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from tidal_api import ConfigError, RefError, TidalClient, TidalError, resolve_tz  # noqa: E402
import tidal_ops as ops  # noqa: E402


# ---------------------------------------------------------------------------
# Human-readable text formatting
# ---------------------------------------------------------------------------


def _trunc(text: str | None, limit: int = 240, full: bool = False) -> str:
    cleaned = re.sub(r"\s+", " ", (text or "")).strip()
    if full or len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 3].rstrip() + "..."


def _ver_suffix(title: str | None, version: str | None) -> str:
    if not version:
        return ""
    if title and version.lower() in title.lower():
        return ""
    return f" ({version})"


def fmt_track_line(t: dict[str, Any], idx: int | None = None) -> str:
    prefix = f"{idx}. " if idx is not None else ""
    ver = _ver_suffix(t.get("title"), t.get("version"))
    exp = " [E]" if t.get("explicit") else ""
    dur = t.get("duration") or "?:??"
    artists = t.get("artist_names") or "(unknown artist)"
    alb = (t.get("album") or {}).get("title")
    alb_part = f" | {alb}" if alb else ""
    tags = ", ".join(t.get("media_tags") or [])
    tag_part = f" [{tags}]" if tags else ""
    roles = t.get("credited_roles")
    role_part = f" (roles: {', '.join(roles)})" if roles else ""
    return f"{prefix}{artists} - {t.get('title')}{ver}{exp} ({dur}) [{t.get('id')}]{alb_part}{tag_part}{role_part}"


def fmt_track_detail(t: dict[str, Any], full: bool = False) -> str:
    ver = _ver_suffix(t.get("title"), t.get("version"))
    exp = " [Explicit]" if t.get("explicit") else ""
    lines = [
        f"{t.get('artist_names') or '(unknown)'} - {t.get('title')}{ver}{exp}  [{t.get('id')}]",
        f"  URL: {t.get('url')}",
    ]
    alb = t.get("album")
    if alb:
        pos = ""
        if t.get("track_number"):
            vol = f"disc {t['volume_number']}, " if (t.get("volume_number") or 1) > 1 else ""
            pos = f" ({vol}track {t['track_number']})"
        rel = f", {alb['release_date']}" if alb.get("release_date") else ""
        lines.append(f"  Album: {alb.get('title')} [{alb.get('id')}]{pos}{rel}")
    meta = []
    if t.get("duration"):
        meta.append(f"duration {t['duration']}")
    if t.get("isrc"):
        meta.append(f"ISRC {t['isrc']}")
    if t.get("bpm"):
        meta.append(f"{t['bpm']} BPM")
    if t.get("key"):
        sc = f" {t['key_scale'].lower()}" if t.get("key_scale") else ""
        meta.append(f"key {t['key']}{sc}")
    if t.get("popularity") is not None:
        meta.append(f"popularity {t['popularity']}")
    if meta:
        lines.append("  " + " | ".join(meta))

    audio = []
    if t.get("audio_quality"):
        audio.append(f"quality {t['audio_quality']}")
    if t.get("media_tags"):
        audio.append("tags " + ", ".join(t["media_tags"]))
    if t.get("replay_gain") is not None:
        audio.append(f"replayGain {t['replay_gain']} dB")
    if t.get("ai_generated"):
        audio.append("AI-generated")
    if audio:
        lines.append("  " + " | ".join(audio))

    if t.get("copyright"):
        lines.append(f"  Copyright: {t['copyright']}")
    if t.get("cover_url"):
        lines.append(f"  Cover: {t['cover_url']}")
    if t.get("mix_ids"):
        mix_str = ", ".join(f"{k}={v}" for k, v in t["mix_ids"].items())
        lines.append(f"  Mixes: {mix_str}")

    if t.get("credits"):
        lines.append("  Credits:")
        for grp in t["credits"]:
            who = ", ".join(
                f"{p['name']} [{p['id']}]" if p.get("id") else p["name"]
                for p in grp["contributors"]
            )
            lines.append(f"    {grp['role']}: {who}")

    if t.get("lyrics"):
        lyr = t["lyrics"]
        prov = f" ({lyr['provider']})" if lyr.get("provider") else ""
        lines.append(f"  Lyrics{prov}:")
        body = lyr.get("text") or lyr.get("lrc_text") or "(empty)"
        if full:
            for ln in body.splitlines():
                lines.append(f"    {ln}")
        else:
            preview = body.splitlines()[:12]
            for ln in preview:
                lines.append(f"    {ln}")
            if len(body.splitlines()) > 12:
                lines.append("    ... (pass --full or use `lyrics` for full text)")

    for rel_key, heading in (("similar_tracks", "Similar tracks"), ("radio_tracks", "Track radio")):
        if t.get(rel_key):
            lines.append(f"  {heading} ({len(t[rel_key])}):")
            for idx, rt in enumerate(t[rel_key], 1):
                lines.append("    " + fmt_track_line(rt, idx))

    return "\n".join(lines)


def fmt_album_line(a: dict[str, Any], idx: int | None = None) -> str:
    prefix = f"{idx}. " if idx is not None else ""
    ver = _ver_suffix(a.get("title"), a.get("version"))
    rel = a.get("release_date") or "n/a"
    cnt = f"{a['track_count']} tracks" if a.get("track_count") is not None else ""
    atype = a.get("album_type") or "ALBUM"
    return f"{prefix}{a.get('artist_names') or '(unknown)'} - {a.get('title')}{ver} [{atype}, {rel}, {cnt}] [{a.get('id')}]"


def fmt_album_detail(a: dict[str, Any], full: bool = False) -> str:
    ver = _ver_suffix(a.get("title"), a.get("version"))
    exp = " [Explicit]" if a.get("explicit") else ""
    lines = [
        f"{a.get('artist_names') or '(unknown)'} - {a.get('title')}{ver}{exp}  [{a.get('id')}]",
        f"  URL: {a.get('url')}",
    ]
    meta = [a.get("album_type") or "ALBUM"]
    if a.get("release_date"):
        meta.append(f"released {a['release_date']}")
    if a.get("track_count") is not None:
        meta.append(f"{a['track_count']} tracks")
    if a.get("duration"):
        meta.append(a["duration"])
    if a.get("upc"):
        meta.append(f"UPC {a['upc']}")
    if a.get("media_tags"):
        meta.append(", ".join(a["media_tags"]))
    lines.append("  " + " | ".join(meta))
    if a.get("copyright"):
        lines.append(f"  Copyright: {a['copyright']}")
    if a.get("cover_url"):
        lines.append(f"  Cover: {a['cover_url']}")

    if a.get("review"):
        rev = a["review"]
        src = f" ({rev['source']})" if rev.get("source") else ""
        lines.append(f"  Review{src}:")
        txt = rev["text"] if full else _trunc(rev["text"], 420, full=False)
        for ln in txt.splitlines():
            lines.append(f"    {ln}")

    if a.get("items"):
        lines.append(f"  Tracklist ({len(a['items'])}):")
        multi_vol = (a.get("volume_count") or 1) > 1
        for item in a["items"]:
            tno = item.get("track_number") or "-"
            vprefix = f"{item.get('volume_number', 1)}-" if multi_vol else ""
            ver_i = f" ({item['version']})" if item.get("version") else ""
            exp_i = " [E]" if item.get("explicit") else ""
            lines.append(f"    {vprefix}{tno:>2}. {item.get('title')}{ver_i}{exp_i} ({item.get('duration') or '?:??'}) [{item.get('id')}]")

    if a.get("role_summary"):
        lines.append("  Album credit summary:")
        for grp in a["role_summary"]:
            who = ", ".join(
                f"{p['name']}{' [' + p['id'] + ']' if p.get('id') else ''} ({p['track_count']}t)"
                for p in grp["contributors"][:10]
            )
            lines.append(f"    {grp['role']}: {who}")

    if a.get("similar_albums"):
        lines.append(f"  Similar albums ({len(a['similar_albums'])}):")
        for idx, sa in enumerate(a["similar_albums"], 1):
            lines.append("    " + fmt_album_line(sa, idx))

    return "\n".join(lines)


def fmt_artist_detail(a: dict[str, Any], full: bool = False) -> str:
    h = f" (@{a['handle']})" if a.get("handle") else ""
    lines = [
        f"{a.get('name')}{h}  [{a.get('id')}]",
        f"  URL: {a.get('url')}",
    ]
    meta = []
    if a.get("roles"):
        meta.append("roles: " + ", ".join(a["roles"]))
    if a.get("popularity") is not None:
        meta.append(f"popularity {a['popularity']}")
    if a.get("followers") is not None:
        meta.append(f"{a['followers']} followers")
    if a.get("following") is not None:
        meta.append(f"{a['following']} following")
    if a.get("owner_type"):
        meta.append(f"owner {a['owner_type']}")
    if meta:
        lines.append("  " + " | ".join(meta))
    if a.get("picture_url"):
        lines.append(f"  Picture: {a['picture_url']}")
    if a.get("external_links"):
        lstr = ", ".join(f"{x['type']}: {x['url']}" for x in a["external_links"])
        lines.append(f"  Links: {lstr}")

    bio = a.get("bio")
    if isinstance(bio, dict) and bio.get("text"):
        src = f" ({bio['source']})" if bio.get("source") else ""
        lines.append(f"  Biography{src}:")
        txt = bio["text"] if full else _trunc(bio["text"], 420, full=False)
        for ln in txt.splitlines():
            lines.append(f"    {ln}")
    elif isinstance(bio, str) and bio:
        lines.append("  Biography: " + _trunc(bio, 420, full=full))

    if a.get("top_tracks"):
        lines.append(f"  Top tracks ({len(a['top_tracks'])}):")
        for i, t in enumerate(a["top_tracks"], 1):
            lines.append("    " + fmt_track_line(t, i))
    for key, label in (
        ("albums", "Albums"),
        ("eps_and_singles", "EPs & singles"),
        ("compilations", "Compilations"),
        ("appears_on", "Appears on"),
    ):
        if a.get(key):
            lines.append(f"  {label} ({len(a[key])}):")
            for i, alb in enumerate(a[key], 1):
                lines.append("    " + fmt_album_line(alb, i))
    if a.get("videos"):
        lines.append(f"  Videos ({len(a['videos'])}):")
        for i, v in enumerate(a["videos"], 1):
            lines.append(f"    {i}. {v.get('title')} ({v.get('duration') or '?:??'}, {v.get('release_date') or 'n/a'}) [{v.get('id')}]")
    if a.get("playlists"):
        lines.append(f"  Playlists ({len(a['playlists'])}):")
        for i, p in enumerate(a["playlists"], 1):
            lines.append("    " + fmt_playlist_line(p, i))
    if a.get("credited_tracks"):
        tot = a.get("credited_tracks_total") or len(a["credited_tracks"])
        lines.append(f"  Credited tracks ({len(a['credited_tracks'])} of {tot}):")
        for i, t in enumerate(a["credited_tracks"], 1):
            lines.append("    " + fmt_track_line(t, i))
    if a.get("similar_artists"):
        lines.append(f"  Similar artists ({len(a['similar_artists'])}):")
        names = ", ".join(f"{sa['name']} [{sa['id']}]" for sa in a["similar_artists"])
        lines.append(f"    {names}")
    if a.get("radio_tracks"):
        lines.append(f"  Artist radio ({len(a['radio_tracks'])}):")
        for i, t in enumerate(a["radio_tracks"], 1):
            lines.append("    " + fmt_track_line(t, i))
    return "\n".join(lines)


def fmt_playlist_line(p: dict[str, Any], idx: int | None = None) -> str:
    prefix = f"{idx}. " if idx is not None else ""
    cnt = p.get("track_count")
    cnt_str = f"{cnt} tracks" if cnt is not None else "playlist"
    creator = (p.get("creator") or {}).get("name") or (p.get("creator") or {}).get("handle")
    by = f" by {creator}" if creator else ""
    return f"{prefix}{p.get('title')}{by} ({cnt_str}) [{p.get('uuid')}]"


def fmt_playlist_detail(p: dict[str, Any], full: bool = False) -> str:
    lines = [
        f"{p.get('title')}  [{p.get('uuid')}]",
        f"  URL: {p.get('url')}",
    ]
    meta = []
    if p.get("playlist_type"):
        meta.append(p["playlist_type"])
    if p.get("track_count") is not None:
        meta.append(f"{p['track_count']} tracks")
    if p.get("video_count"):
        meta.append(f"{p['video_count']} videos")
    if p.get("duration"):
        meta.append(p["duration"])
    cr = p.get("creator") or {}
    if cr.get("name") or cr.get("handle") or cr.get("id"):
        who = cr.get("name") or (f"@{cr['handle']}" if cr.get("handle") else f"user {cr['id']}")
        meta.append(f"creator {who}")
    if p.get("last_item_added_display"):
        meta.append(f"last addition {p['last_item_added_display']}")
    if meta:
        lines.append("  " + " | ".join(meta))
    if p.get("description"):
        lines.append("  Description: " + _trunc(p["description"], 320, full=full))
    if p.get("square_cover_url") or p.get("cover_url"):
        lines.append(f"  Cover: {p.get('square_cover_url') or p.get('cover_url')}")

    if "items" in p:
        tot = p.get("total_items")
        shown = len(p["items"])
        hdr = f"{shown} of {tot}" if tot is not None and tot != shown else str(shown)
        lines.append(f"  Items ({hdr}):")
        for entry in p["items"]:
            added = f" | added {entry['added_display']}" if entry.get("added_display") else ""
            line = fmt_track_line(entry["item"], entry["position"])
            lines.append(f"    {line}{added}")
    return "\n".join(lines)


def fmt_user_detail(u: dict[str, Any]) -> str:
    label = u.get("name") or u.get("full_name") or u.get("username") or f"User {u.get('user_id')}"
    h = f" (@{u['handle']})" if u.get("handle") else ""
    uid = u.get("user_id") or u.get("profile_id") or "?"
    lines = [f"{label}{h}  [id={uid}]"]
    if u.get("url"):
        lines.append(f"  URL: {u['url']}")
    meta = []
    if u.get("country"):
        meta.append(f"country {u['country']}")
    if u.get("owner_type"):
        meta.append(f"type {u['owner_type']}")
    if u.get("followers") is not None:
        meta.append(f"{u['followers']} followers")
    if u.get("following") is not None:
        meta.append(f"{u['following']} following")
    if meta:
        lines.append("  " + " | ".join(meta))
    if u.get("picture_url"):
        lines.append(f"  Picture: {u['picture_url']}")
    if u.get("bio"):
        lines.append("  Bio: " + _trunc(u["bio"], 320))
    if u.get("external_links"):
        lines.append("  Links: " + ", ".join(f"{x['type']}: {x['url']}" for x in u["external_links"]))
    if u.get("playlists") is not None:
        pls = u["playlists"]
        lines.append(f"  Public playlists ({len(pls)}):")
        for i, pl in enumerate(pls, 1):
            lines.append("    " + fmt_playlist_line(pl, i))
    return "\n".join(lines)


def render_text(cmd: str, result: Any, *, full: bool = False, lrc: bool = False) -> str:
    if cmd == "status":
        env_parts = [f"{k}={'set' if v else 'unset'}" for k, v in result["environment"].items()]
        lines = [
            f"Active tier: {result['active_tier']}  (country: {result['country']})",
            "Environment: " + ", ".join(env_parts),
        ]
        if result.get("user_token_scopes"):
            lines.append("User token scopes: " + ", ".join(result["user_token_scopes"]))
        if result.get("ping"):
            for k, v in result["ping"].items():
                lines.append(f"Ping {k}: {v}")
        return "\n".join(lines)

    if cmd == "track":
        return fmt_track_detail(result, full=full)

    if cmd == "lyrics":
        if lrc and result.get("lrc_text"):
            return result["lrc_text"]
        if lrc and not result.get("lrc_text"):
            print("Note: synced LRC timestamps unavailable; showing plain lyrics.", file=sys.stderr)
        return result.get("text") or result.get("lrc_text") or "(no lyrics text)"

    if cmd == "credits":
        k = result["kind"]
        subj = result["subject"]
        if k in ("track", "video"):
            lines = [f"Credits for {subj.get('artist_names')} - {subj.get('title')} [{subj.get('id')}]:"]
            for grp in result["credits"]:
                who = ", ".join(f"{p['name']}{' [' + p['id'] + ']' if p.get('id') else ''}" for p in grp["contributors"])
                lines.append(f"  {grp['role']}: {who}")
            return "\n".join(lines)
        if k == "album":
            lines = [f"Album credits for {subj.get('artist_names')} - {subj.get('title')} [{subj.get('id')}]:"]
            for grp in result["role_summary"]:
                who = ", ".join(
                    f"{p['name']}{' [' + p['id'] + ']' if p.get('id') else ''} ({p['track_count']}t)"
                    for p in grp["contributors"]
                )
                lines.append(f"  {grp['role']}: {who}")
            return "\n".join(lines)
        tot = result.get("total_credits") or len(result["items"])
        lines = [f"Credited tracks for {subj.get('name')} [{subj.get('id')}] ({len(result['items'])} of {tot}):"]
        for i, t in enumerate(result["items"], 1):
            lines.append("  " + fmt_track_line(t, i))
        return "\n".join(lines)

    if cmd == "album":
        return fmt_album_detail(result, full=full)

    if cmd == "artist":
        return fmt_artist_detail(result, full=full)

    if cmd == "playlist":
        return fmt_playlist_detail(result, full=full)

    if cmd == "mix":
        sub = f" ({result['subtitle']})" if result.get("subtitle") else ""
        lines = [
            f"{result.get('title') or 'TIDAL Mix'}{sub}  [{result.get('id')}]",
            f"  URL: {result.get('url')}",
            f"  Items ({len(result['items'])} of {result.get('total_items')}):",
        ]
        for i, item in enumerate(result["items"], 1):
            lines.append("    " + fmt_track_line(item, i))
        return "\n".join(lines)

    if cmd == "video":
        lines = [
            f"{result.get('artist_names')} - {result.get('title')}  [{result.get('id')}]",
            f"  URL: {result.get('url')}",
            f"  Duration: {result.get('duration') or '?:??'} | Released: {result.get('release_date') or 'n/a'} | Quality: {result.get('quality') or 'n/a'}",
        ]
        if result.get("image_url"):
            lines.append(f"  Thumbnail: {result['image_url']}")
        if result.get("credits"):
            lines.append("  Credits:")
            for grp in result["credits"]:
                who = ", ".join(p["name"] for p in grp["contributors"])
                lines.append(f"    {grp['role']}: {who}")
        return "\n".join(lines)

    if cmd == "radio":
        lines = [f"Radio for {result['seed_kind']} {result['seed_id']} ({len(result['items'])} tracks):"]
        for i, t in enumerate(result["items"], 1):
            lines.append("  " + fmt_track_line(t, i))
        return "\n".join(lines)

    if cmd in ("genres", "moods"):
        if isinstance(result, list):
            return "\n".join(f"- {g['name']}  [path={g['path']}]" for g in result)
        key = "genre" if "genre" in result else "mood"
        lines = [f"{key.capitalize()} '{result[key]}' ({len(result['items'])} items):"]
        for i, x in enumerate(result["items"], 1):
            if "uuid" in x:
                lines.append("  " + fmt_playlist_line(x, i))
            elif "album_type" in x:
                lines.append("  " + fmt_album_line(x, i))
            else:
                lines.append("  " + fmt_track_line(x, i))
        return "\n".join(lines)

    if cmd == "oembed":
        head = result.get("title") or f"{result.get('provider_name', 'TIDAL')} oEmbed ({result.get('width', '?')}x{result.get('height', '?')})"
        lines = [head, f"  Canonical: {result.get('canonical_url')}"]
        if result.get("thumbnail_url"):
            lines.append(f"  Thumbnail: {result['thumbnail_url']}")
        lines.append(f"  Embed HTML: {result.get('html')}")
        return "\n".join(lines)

    if cmd == "search":
        lines = [f"Search results for {result['query']!r}:"]
        if result.get("top_hits"):
            lines.append("  Top hits:")
            for i, h in enumerate(result["top_hits"], 1):
                rt = h.get("resource_type")
                ident = h.get("uuid") or h.get("id")
                label = h.get("title") or h.get("name")
                by = f" - {h['artist_names']}" if h.get("artist_names") else ""
                lines.append(f"    {i}. [{rt}] {label}{by} [{ident}]")
        if result.get("tracks"):
            lines.append(f"  Tracks ({len(result['tracks'])}):")
            for i, t in enumerate(result["tracks"], 1):
                lines.append("    " + fmt_track_line(t, i))
        if result.get("albums"):
            lines.append(f"  Albums ({len(result['albums'])}):")
            for i, a in enumerate(result["albums"], 1):
                lines.append("    " + fmt_album_line(a, i))
        if result.get("artists"):
            lines.append(f"  Artists ({len(result['artists'])}):")
            for i, a in enumerate(result["artists"], 1):
                h = f" (@{a['handle']})" if a.get("handle") else ""
                lines.append(f"    {i}. {a['name']}{h} [{a['id']}]")
        if result.get("playlists"):
            lines.append(f"  Playlists ({len(result['playlists'])}):")
            for i, p in enumerate(result["playlists"], 1):
                lines.append("    " + fmt_playlist_line(p, i))
        if result.get("videos"):
            lines.append(f"  Videos ({len(result['videos'])}):")
            for i, v in enumerate(result["videos"], 1):
                lines.append(f"    {i}. {v.get('artist_names')} - {v.get('title')} ({v.get('duration') or '?:??'}) [{v.get('id')}]")
        return "\n".join(lines)

    if cmd == "suggest":
        lines = [f"Suggestions for {result['query']!r}:"]
        if result.get("suggestions"):
            lines.append("  Queries: " + ", ".join(result["suggestions"]))
        if result.get("direct_hits"):
            lines.append("  Direct hits:")
            for i, h in enumerate(result["direct_hits"], 1):
                lines.append(f"    {i}. [{h.get('resource_type')}] {h.get('title') or h.get('name')} [{h.get('uuid') or h.get('id')}]")
        return "\n".join(lines)

    if cmd == "lookup":
        if "tracks" in result:
            lines = [f"ISRC {result['isrc']} ({len(result['tracks'])} matching tracks):"]
            for i, t in enumerate(result["tracks"], 1):
                lines.append("  " + fmt_track_line(t, i))
            return "\n".join(lines)
        lines = [f"UPC {result['upc']} ({len(result['albums'])} matching albums):"]
        for i, a in enumerate(result["albums"], 1):
            lines.append("  " + fmt_album_line(a, i))
        return "\n".join(lines)

    if cmd == "user":
        return fmt_user_detail(result)

    if cmd == "collection":
        k = result["kind"]
        lines = [f"Saved {k} ({len(result['items'])}):"]
        for i, entry in enumerate(result["items"], 1):
            if k in ("mixes", "folders"):
                label = entry.get("title") or entry.get("name")
                lines.append(f"  {i}. {label} [{entry.get('id')}]")
                continue
            inner = entry["item"]
            added = f" | added {entry['added_display']}" if entry.get("added_display") else ""
            if k == "tracks":
                lines.append("  " + fmt_track_line(inner, i) + added)
            elif k == "albums":
                lines.append("  " + fmt_album_line(inner, i) + added)
            elif k == "playlists":
                lines.append("  " + fmt_playlist_line(inner, i) + added)
            elif k == "artists":
                lines.append(f"  {i}. {inner.get('name')} [{inner.get('id')}]{added}")
            else:
                lines.append(f"  {i}. {inner.get('artist_names')} - {inner.get('title')} [{inner.get('id')}]{added}")
        return "\n".join(lines)

    if cmd == "my-mixes":
        lines = [f"Personal mixes ({len(result['mixes'])}):"]
        for i, m in enumerate(result["mixes"], 1):
            desc = f" - {m['description']}" if m.get("description") else ""
            lines.append(f"  {i}. {m.get('title')} [{m.get('mix_type')}] [{m.get('id')}]{desc}")
        return "\n".join(lines)

    if cmd in ("playlist-create", "playlist-edit"):
        return fmt_playlist_detail(result, full=full)

    if cmd == "playlist-add":
        return f"Playlist {result['playlist_uuid']}: added {result['added']} of {result['requested']} items."

    if cmd == "playlist-remove":
        return f"Playlist {result['playlist_uuid']}: removed {result['removed']} item(s)."

    if cmd in ("collection-add", "collection-remove"):
        verb = "Saved" if result["action"] == "add" else "Removed"
        return f"{verb} {result['count']} {result['kind']} item(s)."

    if cmd == "auth-url":
        return "\n".join([
            "Open this URL in a browser to authorise your TIDAL Developer app:",
            f"  {result['authorize_url']}",
            f"Redirect URI: {result['redirect_uri']}",
            f"Scopes: {' '.join(result['scopes'])}",
            f"State: {result['state']}",
            f"PKCE code_verifier (keep private; pass to {result['token_endpoint']}): {result['code_verifier']}",
        ])

    return json.dumps(result, indent=2, ensure_ascii=False)


def summary_line(cmd: str, result: Any) -> str | None:
    if cmd == "playlist" and isinstance(result, dict) and "items" in result:
        return f"{len(result['items'])} of {result.get('total_items')} playlist items"
    if cmd == "album" and isinstance(result, dict) and "items" in result:
        return f"album with {len(result['items'])} items"
    if cmd == "mix" and isinstance(result, dict) and "items" in result:
        return f"mix with {len(result['items'])} items"
    if cmd == "radio" and isinstance(result, dict):
        return f"{len(result['items'])} radio tracks"
    if cmd == "collection" and isinstance(result, dict):
        return f"{len(result['items'])} saved {result['kind']}"
    return None


# ---------------------------------------------------------------------------
# Argument parser and CLI entrypoint
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Read and manage TIDAL tracks, lyrics, credits, albums, artists, playlists, mixes, and profiles."
    )
    ap.add_argument("--self-test", action="store_true", help="Run offline unit and security checks and exit.")
    ap.add_argument("--json", action="store_true", help="Emit machine-readable JSON on stdout.")
    ap.add_argument("--full", action="store_true", help="Show untruncated biographies, reviews, and lyrics previews.")
    ap.add_argument("--country", default=None, help="Two-letter ISO country code override (default: $TIDAL_COUNTRY, token country, or US).")
    ap.add_argument("--tz", default=None, help="Display timezone override, e.g. America/New_York, UTC, or -05:00.")
    ap.add_argument("--delay", type=float, default=0.15, help="Minimum seconds between HTTP requests (default: 0.15).")

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    common.add_argument("--full", action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    common.add_argument("--country", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    common.add_argument("--tz", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    common.add_argument("--delay", type=float, default=argparse.SUPPRESS, help=argparse.SUPPRESS)

    sub = ap.add_subparsers(dest="cmd")

    p_st = sub.add_parser("status", parents=[common], help="Report configured auth tier and capabilities without printing secrets.")
    p_st.add_argument("--ping", action="store_true", help="Verify live connectivity against active TIDAL surfaces.")

    p_in = sub.add_parser("inspect", parents=[common], help="Auto-detect any TIDAL URL, TRN, UUID, or @handle and inspect it.")
    p_in.add_argument("ref", help="TIDAL URL, tidal:// URI, trn:, playlist UUID, or @handle.")
    p_in.add_argument("--limit", type=int, default=25, help="Max child items to fetch (default: 25).")

    p_tr = sub.add_parser("track", parents=[common], help="Read song metadata, audio tags, credits, lyrics, or radio.")
    p_tr.add_argument("ref", help="Track URL or numeric ID.")
    p_tr.add_argument("--credits", action="store_true", help="Include producer, songwriter, and engineer credits.")
    p_tr.add_argument("--lyrics", action="store_true", help="Include lyrics (requires app or user credentials).")
    p_tr.add_argument("--radio", action="store_true", help="Include track radio recommendations.")
    p_tr.add_argument("--similar", action="store_true", help="Include similar tracks (requires app or user credentials).")
    p_tr.add_argument("--limit", type=int, default=20, help="Max radio/similar tracks (default: 20).")

    p_ly = sub.add_parser("lyrics", parents=[common], help="Read plain or synced LRC lyrics for a track.")
    p_ly.add_argument("ref", help="Track URL or numeric ID.")
    p_ly.add_argument("--lrc", action="store_true", help="Prefer timestamped [mm:ss.xx] LRC output in text mode.")

    p_cr = sub.add_parser("credits", parents=[common], help="Read contributor credits for a track, album, video, or artist/producer.")
    p_cr.add_argument("ref", help="Resource URL, @handle, or numeric ID.")
    p_cr.add_argument("--kind", choices=["auto", "track", "album", "video", "artist"], default="auto")
    p_cr.add_argument("--role", default=None, help="Case-insensitive role substring filter, e.g. producer or mix.")
    p_cr.add_argument("--limit", type=int, default=50, help="Max items for album or artist credit lists (default: 50).")

    p_al = sub.add_parser("album", parents=[common], help="Read album metadata, tracklist, review, credits, or similar albums.")
    p_al.add_argument("ref", help="Album URL or numeric ID.")
    p_al.add_argument("--no-tracks", action="store_true", help="Omit the album tracklist.")
    p_al.add_argument("--credits", action="store_true", help="Include per-track and summarised album credits.")
    p_al.add_argument("--review", action="store_true", help="Include editorial album review.")
    p_al.add_argument("--similar", action="store_true", help="Include similar albums.")
    p_al.add_argument("--limit", type=int, default=200, help="Max tracklist or credit rows (default: 200).")

    p_ar = sub.add_parser("artist", parents=[common], help="Read artist profile, biography, discography, top tracks, credits, or radio.")
    p_ar.add_argument("ref", help="Artist URL, numeric ID, or @handle.")
    p_ar.add_argument("--bio", action="store_true", help="Include biography and external links.")
    p_ar.add_argument("--top", action="store_true", help="Include top tracks.")
    p_ar.add_argument("--albums", action="store_true", help="Include studio albums.")
    p_ar.add_argument("--singles", action="store_true", help="Include EPs and singles.")
    p_ar.add_argument("--compilations", action="store_true", help="Include compilations.")
    p_ar.add_argument("--videos", action="store_true", help="Include music videos.")
    p_ar.add_argument("--similar", action="store_true", help="Include similar artists.")
    p_ar.add_argument("--radio", action="store_true", help="Include artist radio tracks.")
    p_ar.add_argument("--playlists", action="store_true", help="Include editorial/featured playlists for the artist.")
    p_ar.add_argument("--appears-on", action="store_true", help="Include releases the artist appears on.")
    p_ar.add_argument("--credits", action="store_true", help="Include tracks across TIDAL crediting this artist/producer.")
    p_ar.add_argument("--all", action="store_true", help="Fetch bio, top tracks, albums, singles, and similar artists.")
    p_ar.add_argument("--limit", type=int, default=25, help="Max items per section (default: 25).")

    p_pl = sub.add_parser("playlist", parents=[common], help="Read a playlist's metadata and paginated items.")
    p_pl.add_argument("ref", help="Playlist URL or UUID.")
    p_pl.add_argument("--no-items", action="store_true", help="Fetch playlist header metadata only.")
    p_pl.add_argument("--limit", type=int, default=500, help="Max playlist items to fetch (default: 500; 0 = all up to 10000).")
    p_pl.add_argument("--sort", choices=["index", "added"], default="index", help="Sort items by playlist order or dateAdded.")
    p_pl.add_argument("--reverse", action="store_true", help="Reverse item order (with --sort added, newest additions first).")
    p_pl.add_argument("--query", default=None, help="Filter playlist items by title, artist, or album substring.")

    p_mx = sub.add_parser("mix", parents=[common], help="Read a TIDAL track, artist, discovery, or daily mix.")
    p_mx.add_argument("ref", help="Mix URL or mix ID.")
    p_mx.add_argument("--limit", type=int, default=100, help="Max mix items (default: 100).")

    p_vi = sub.add_parser("video", parents=[common], help="Read music video metadata and optional credits.")
    p_vi.add_argument("ref", help="Video URL or numeric ID.")
    p_vi.add_argument("--credits", action="store_true", help="Include video contributor credits.")

    p_ra = sub.add_parser("radio", parents=[common], help="Fetch radio tracks seeded from a track or artist.")
    p_ra.add_argument("ref", help="Track/artist URL, @handle, or numeric ID.")
    p_ra.add_argument("--kind", choices=["auto", "track", "artist"], default="auto")
    p_ra.add_argument("--limit", type=int, default=50, help="Max radio tracks (default: 50).")

    p_ge = sub.add_parser("genres", parents=[common], help="List catalogue genres or browse a genre's playlists/tracks/albums.")
    p_ge.add_argument("genre_path", nargs="?", default=None, help="Optional genre path slug from `genres`, e.g. Hiphop.")
    p_ge.add_argument("--kind", choices=["playlists", "tracks", "albums"], default="playlists")
    p_ge.add_argument("--limit", type=int, default=25, help="Max items when browsing a genre (default: 25).")

    p_mo = sub.add_parser("moods", parents=[common], help="List catalogue moods or browse a mood's playlists.")
    p_mo.add_argument("mood_path", nargs="?", default=None, help="Optional mood path slug from `moods`, e.g. relax.")
    p_mo.add_argument("--limit", type=int, default=25, help="Max playlists when browsing a mood (default: 25).")

    p_oe = sub.add_parser("oembed", parents=[common], help="Fetch embed metadata and iframe HTML for a TIDAL URL.")
    p_oe.add_argument("url", help="TIDAL track, album, playlist, or video URL.")

    p_se = sub.add_parser("search", parents=[common], help="Search TIDAL catalogue (requires app or user credentials).")
    p_se.add_argument("query", nargs="+", help="Search keywords.")
    p_se.add_argument("--type", dest="scope", choices=["all", "top", "tracks", "albums", "artists", "playlists", "videos"], default="all")
    p_se.add_argument("--limit", type=int, default=10, help="Max items per category (default: 10).")
    p_se.add_argument("--explicit", choices=["include", "exclude"], default="include")

    p_su = sub.add_parser("suggest", parents=[common], help="Fetch search autocomplete suggestions and direct hits.")
    p_su.add_argument("query", nargs="+", help="Partial search query.")
    p_su.add_argument("--limit", type=int, default=10, help="Max suggestions (default: 10).")

    p_lu = sub.add_parser("lookup", parents=[common], help="Look up exact tracks by ISRC or albums by UPC/EAN barcode.")
    p_lu.add_argument("--isrc", default=None, help="12-character recording ISRC, e.g. USSM12209515.")
    p_lu.add_argument("--upc", default=None, help="8-to-14 digit album UPC/EAN barcode, e.g. 196589525444.")

    p_us = sub.add_parser("user", parents=[common], help="Read `me`, a public @handle profile, or a user ID and their playlists.")
    p_us.add_argument("ref", help="`me`, `@handle`, `https://tidal.com/@handle`, or numeric user ID.")
    p_us.add_argument("--no-playlists", action="store_true", help="Omit public/personal playlist listing.")
    p_us.add_argument("--limit", type=int, default=50, help="Max playlists to list (default: 50).")

    p_co = sub.add_parser("collection", parents=[common], help="Read saved items in the authenticated user's My Collection.")
    p_co.add_argument("kind", choices=["tracks", "albums", "artists", "playlists", "favourites", "favorites", "videos", "mixes", "folders"])
    p_co.add_argument("--limit", type=int, default=50, help="Max collection items (default: 50).")
    p_co.add_argument("--sort", default=None, help="OpenAPI sort key such as -addedAt or title.")
    p_co.add_argument("--query", default=None, help="Filter collection items matching query text.")

    sub.add_parser("my-mixes", parents=[common], help="List the authenticated user's personal daily, discovery, and new-release mixes.")

    p_pc = sub.add_parser("playlist-create", parents=[common], help="Create a new user playlist (requires user write confirmation).")
    p_pc.add_argument("name", help="Playlist title.")
    p_pc.add_argument("--description", default=None, help="Playlist description.")
    p_pc.add_argument("--visibility", choices=["public", "unlisted"], default="unlisted")

    p_pe = sub.add_parser("playlist-edit", parents=[common], help="Rename, describe, or change visibility of a user playlist.")
    p_pe.add_argument("ref", help="Playlist URL or UUID.")
    p_pe.add_argument("--name", default=None, help="New playlist title.")
    p_pe.add_argument("--description", default=None, help="New playlist description.")
    p_pe.add_argument("--visibility", choices=["public", "unlisted"], default=None)

    p_pa = sub.add_parser("playlist-add", parents=[common], help="Add tracks or videos to a user playlist.")
    p_pa.add_argument("playlist", help="Target playlist URL or UUID.")
    p_pa.add_argument("items", nargs="+", help="Track/video URLs or numeric track IDs to append.")
    p_pa.add_argument("--on-duplicates", choices=["skip", "add", "fail"], default="skip")

    p_pr = sub.add_parser("playlist-remove", parents=[common], help="Remove entries from a user playlist by item UUID or track ID.")
    p_pr.add_argument("playlist", help="Target playlist URL or UUID.")
    p_pr.add_argument("--item-id", action="append", default=[], help="Entry `item_id` from `playlist --json` (repeatable).")
    p_pr.add_argument("--track", action="append", default=[], help="Track ID or URL to remove (repeatable).")

    p_ca = sub.add_parser("collection-add", parents=[common], help="Save items to the authenticated user's collection.")
    p_ca.add_argument("kind", choices=["tracks", "albums", "artists", "playlists", "videos"])
    p_ca.add_argument("refs", nargs="+", help="Resource URLs or IDs to save.")

    p_crm = sub.add_parser("collection-remove", parents=[common], help="Remove items from the authenticated user's collection.")
    p_crm.add_argument("kind", choices=["tracks", "albums", "artists", "playlists", "videos"])
    p_crm.add_argument("refs", nargs="+", help="Resource URLs or IDs to remove.")

    p_au = sub.add_parser("auth-url", parents=[common], help="Generate an OAuth2 PKCE S256 login URL for your TIDAL Developer app.")
    p_au.add_argument("--redirect-uri", required=True, help="Callback URL registered on your developer.tidal.com app.")
    p_au.add_argument("--write", action="store_true", help="Include playlists.write and collection.write scopes.")

    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)

    if args.self_test:
        import self_test
        return self_test.run_self_test()

    if not args.cmd:
        ap.print_help(sys.stderr)
        return 2

    if hasattr(args, "limit") and args.cmd != "playlist" and args.limit < 1:
        print("Error: --limit must be at least 1.", file=sys.stderr)
        return 2

    target_tz = resolve_tz(args.tz)
    client = TidalClient(country=args.country, target_tz=target_tz, delay=args.delay)

    render_cmd = args.cmd
    try:
        if args.cmd == "status":
            result = ops.cmd_status(client, ping=args.ping)
        elif args.cmd == "inspect":
            render_cmd, result = ops.cmd_inspect(client, args.ref, limit=args.limit)
        elif args.cmd == "track":
            result = ops.cmd_track(
                client,
                args.ref,
                with_credits=args.credits,
                with_lyrics=args.lyrics,
                with_radio=args.radio,
                with_similar=args.similar,
                limit=args.limit,
            )
        elif args.cmd == "lyrics":
            result = ops.cmd_lyrics(client, args.ref)
        elif args.cmd == "credits":
            result = ops.cmd_credits(client, args.ref, kind=args.kind, role_filter=args.role, limit=args.limit)
        elif args.cmd == "album":
            result = ops.cmd_album(
                client,
                args.ref,
                include_tracks=not args.no_tracks,
                with_credits=args.credits,
                with_review=args.review,
                with_similar=args.similar,
                limit=args.limit,
            )
        elif args.cmd == "artist":
            result = ops.cmd_artist(
                client,
                args.ref,
                with_bio=args.bio,
                with_top=args.top,
                with_albums=args.albums,
                with_singles=args.singles,
                with_compilations=args.compilations,
                with_videos=args.videos,
                with_similar=args.similar,
                with_radio=args.radio,
                with_playlists=args.playlists,
                with_appears_on=args.appears_on,
                with_credits=args.credits,
                with_all=args.all,
                limit=args.limit,
            )
        elif args.cmd == "playlist":
            result = ops.cmd_playlist(
                client,
                args.ref,
                include_items=not args.no_items,
                limit=args.limit,
                sort_by=args.sort,
                reverse=args.reverse,
                query=args.query,
            )
        elif args.cmd == "mix":
            result = ops.cmd_mix(client, args.ref, limit=args.limit)
        elif args.cmd == "video":
            result = ops.cmd_video(client, args.ref, with_credits=args.credits)
        elif args.cmd == "radio":
            result = ops.cmd_radio(client, args.ref, kind=args.kind, limit=args.limit)
        elif args.cmd == "genres":
            result = ops.cmd_genres(client, args.genre_path, kind=args.kind, limit=args.limit)
        elif args.cmd == "moods":
            result = ops.cmd_moods(client, args.mood_path, limit=args.limit)
        elif args.cmd == "oembed":
            result = client.get_oembed(args.url)
        elif args.cmd == "search":
            result = ops.cmd_search(
                client,
                " ".join(args.query),
                scope=args.scope,
                limit=args.limit,
                explicit_filter=args.explicit,
            )
        elif args.cmd == "suggest":
            result = ops.cmd_suggest(client, " ".join(args.query), limit=args.limit)
        elif args.cmd == "lookup":
            result = ops.cmd_lookup(client, isrc=args.isrc, upc=args.upc)
        elif args.cmd == "user":
            result = ops.cmd_user(client, args.ref, with_playlists=not args.no_playlists, limit=args.limit)
        elif args.cmd == "collection":
            result = ops.cmd_collection(client, args.kind, limit=args.limit, sort=args.sort, query=args.query)
        elif args.cmd == "my-mixes":
            result = ops.cmd_my_mixes(client)
        elif args.cmd == "playlist-create":
            result = ops.cmd_playlist_create(client, args.name, description=args.description, visibility=args.visibility)
        elif args.cmd == "playlist-edit":
            result = ops.cmd_playlist_edit(client, args.ref, name=args.name, description=args.description, visibility=args.visibility)
        elif args.cmd == "playlist-add":
            result = ops.cmd_playlist_add(client, args.playlist, args.items, on_duplicates=args.on_duplicates)
        elif args.cmd == "playlist-remove":
            result = ops.cmd_playlist_remove(client, args.playlist, item_ids=args.item_id, track_refs=args.track)
        elif args.cmd == "collection-add":
            result = ops.cmd_collection_modify(client, "add", args.kind, args.refs)
        elif args.cmd == "collection-remove":
            result = ops.cmd_collection_modify(client, "remove", args.kind, args.refs)
        elif args.cmd == "auth-url":
            result = ops.cmd_auth_url(client, args.redirect_uri, include_write=args.write)
        else:
            ap.print_help(sys.stderr)
            return 2
    except (ConfigError, RefError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except TidalError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        json.dump(result, sys.stdout, indent=2, ensure_ascii=False)
        sys.stdout.write("\n")
    else:
        print(render_text(render_cmd, result, full=args.full, lrc=getattr(args, "lrc", False)))

    note = summary_line(render_cmd, result)
    if note:
        print(note, file=sys.stderr)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except BrokenPipeError:
        os._exit(0)
