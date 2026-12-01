#!/usr/bin/env python3
"""Offline unit and security self-test for the TIDAL skill scripts.

Exercises URL/reference parsing, SSRF/scheme guards, secret redaction, WiMP
markup cleaning, timezone conversion, OAuth2 client-credentials and token
refresh flows, JSON:API compound document resolution, pagination, and playlist
or collection mutations against an in-memory mock transport. Needs no network,
credentials, or timezone database.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import pathlib
import sys
import urllib.parse
from typing import Any

_SCRIPT_DIR = str(pathlib.Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import tidal  # noqa: E402
import tidal_ops as ops  # noqa: E402
from tidal_api import (  # noqa: E402
    ConfigError,
    RefError,
    TidalClient,
    TidalError,
    build_pkce_auth_url,
    clean_tidal_text,
    decode_jwt_claims,
    default_transport,
    expect_ref,
    fmt_duration,
    format_timestamp,
    image_url,
    parse_duration_seconds,
    parse_ref,
    resolve_tz,
    validate_isrc,
    validate_tidal_url,
    validate_upc,
)


class _TestEastern(dt.tzinfo):
    """US Eastern with post-2007 DST rules, independent of OS zoneinfo files."""

    _STD = dt.timedelta(hours=-5)

    def _is_dst(self, d: dt.datetime) -> bool:
        y = d.year
        start = dt.datetime(y, 3, 8 + (6 - dt.date(y, 3, 8).weekday()) % 7, 2)
        end = dt.datetime(y, 11, 1 + (6 - dt.date(y, 11, 1).weekday()) % 7, 1)
        return start <= d.replace(tzinfo=None) < end

    def utcoffset(self, d):  # noqa: ANN001
        return self._STD + self.dst(d)

    def dst(self, d):  # noqa: ANN001
        return dt.timedelta(hours=1) if d is not None and self._is_dst(d) else dt.timedelta(0)

    def tzname(self, d):  # noqa: ANN001
        return "EDT" if d is not None and self._is_dst(d) else "EST"


def _make_jwt(payload: dict[str, Any]) -> str:
    hdr = base64.urlsafe_b64encode(b'{"alg":"none"}').rstrip(b"=").decode("ascii")
    body = base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).rstrip(b"=").decode("ascii")
    return f"{hdr}.{body}.sig"


def run_self_test() -> int:
    checks = 0

    def check(cond: bool, msg: str) -> None:
        nonlocal checks
        if not cond:
            raise AssertionError(msg)
        checks += 1

    # 1. Reference and URL parsing across every TIDAL link shape
    pl_uuid = "26591fd0-cc2b-47ff-b4ec-30d2c98c127e"
    check(expect_ref("251380837", "track") == "251380837", "bare track id")
    check(expect_ref("https://tidal.com/browse/track/251380837", "track") == "251380837", "browse track url")
    check(expect_ref("https://tidal.com/track/251380837/u", "track") == "251380837", "mobile /u track url")
    check(expect_ref("https://listen.tidal.com/album/251380836/track/251380837", "track") == "251380837", "nested album/track url")
    check(expect_ref("https://embed.tidal.com/tracks/251380837", "track") == "251380837", "embed plural track url")
    check(expect_ref("tidal://track/251380837", "track") == "251380837", "tidal:// deep link")
    check(expect_ref("trn:playlist:" + pl_uuid.upper(), "playlist") == pl_uuid, "trn playlist")
    check(expect_ref(pl_uuid, "playlist") == pl_uuid, "bare playlist uuid")
    check(expect_ref("https://tidal.com/@cl0vr", "user") == "@cl0vr", "@handle url for user")
    check(expect_ref("https://tidal.com/@jayz", "artist") == "@jayz", "@handle url for artist")
    check(expect_ref("me", "user") == "me", "me user literal")
    check(expect_ref("https://tidal.com/browse/mix/0017159e6a1f34ae3d981792d72ecf", "mix") == "0017159e6a1f34ae3d981792d72ecf", "mix url")
    check(validate_isrc("us-sm1-22-09515") == "USSM12209515", "ISRC normalisation")
    check(validate_upc("196589-525444") == "196589525444", "UPC normalisation")

    # Wrong-kind URL gives a helpful redirect error (exit 2 via RefError)
    try:
        expect_ref("https://tidal.com/browse/album/251380836", "track")
        raise AssertionError("album URL accepted as track")
    except RefError as exc:
        check("album link (251380836)" in str(exc) and "use the album command" in str(exc), f"unexpected RefError: {exc}")

    # Non-TIDAL host rejected
    try:
        parse_ref("https://example.com/track/251380837")
        raise AssertionError("non-TIDAL domain accepted")
    except RefError:
        checks += 1

    # 2. SSRF, scheme downgrade, and secret non-leakage checks
    for bad_url in (
        "file:///nonexistent/secret.txt?token=TOPSECRET",
        "ftp://api.tidal.com/v1/tracks/1?token=TOPSECRET",
        "http://api.tidal.com/v1/tracks/1?token=TOPSECRET",
        "https://evil.example/v1/tracks/1?token=TOPSECRET",
        "https://api.tidal.com:badport/v1/tracks/1?token=TOPSECRET",
        "https://api.tidal.com/v1/tracks/1?token=TOPSECRET extra",
        "https://api.tidal.com/v1/tracks/1\n?token=TOPSECRET",
    ):
        try:
            default_transport("GET", bad_url, {})
            raise AssertionError(f"default_transport accepted {bad_url!r}")
        except (ValueError, TidalError) as exc:
            check("TOPSECRET" not in str(exc) and "secret.txt" not in str(exc), f"leaked URL secret: {exc}")

    check(validate_tidal_url("https://api.tidal.com/v1/tracks/1").hostname == "api.tidal.com", "valid tidal url")

    # 3. WiMP markup, HTML stripping, durations, timezones, JWT, and PKCE S256
    clean_txt, wlinks = clean_tidal_text(
        'Lead single off [wimpLink albumId="240189283"]Renaissance[/wimpLink] by '
        '[wimpLink artistId="1566"]Beyonc&eacute;[/wimpLink].<br/>&lt;3'
    )
    check(clean_txt == "Lead single off Renaissance by Beyoncé.\n<3", f"wimpLink clean failed: {clean_txt!r}")
    check(
        wlinks == [
            {"kind": "album", "id": "240189283", "label": "Renaissance"},
            {"kind": "artist", "id": "1566", "label": "Beyoncé"},
        ],
        f"wimpLink extraction failed: {wlinks!r}",
    )
    check(parse_duration_seconds("PT1H2M5S") == 3725, "ISO duration hours")
    check(parse_duration_seconds("PT3M28.4S") == 208, "ISO duration float seconds")
    check(fmt_duration(208) == "3:28" and fmt_duration(3725) == "1:02:05", "fmt_duration")

    tz = _TestEastern()
    iso_est, disp_est = format_timestamp("2026-11-16T19:09:13.123+0000", tz)
    check(disp_est == "Mon 16 Nov 2026, 14:09 EST" and iso_est is not None, f"timestamp tz failed: {disp_est!r}")
    check(resolve_tz("UTC") is dt.timezone.utc, "UTC override")
    check(resolve_tz("-05:00") == dt.timezone(dt.timedelta(hours=-5)), "offset override")
    check(
        image_url("d3c4372b-a652-40e0-bdb1-fc8d032708f6", "1280x1280")
        == "https://resources.tidal.com/images/d3c4372b/a652/40e0/bdb1/fc8d032708f6/1280x1280.jpg",
        "image_url format",
    )

    pkce = build_pkce_auth_url(
        "cid_123",
        "http://localhost:8989/callback",
        code_verifier="fixed_verifier_for_deterministic_pkce_check_0123456789",
    )
    expected_chal = base64.urlsafe_b64encode(
        hashlib.sha256(b"fixed_verifier_for_deterministic_pkce_check_0123456789").digest()
    ).rstrip(b"=").decode("ascii")
    check(pkce["code_challenge"] == expected_chal, "PKCE S256 challenge mismatch")
    check("code_challenge_method=S256" in pkce["authorize_url"], "PKCE authorize_url missing S256")

    # 4. End-to-end mocked HTTP transport across public v1, OpenAPI v2, and OAuth2 refresh
    recorded_Write_calls: list[tuple[str, str, dict[str, str], dict[str, Any]]] = []
    fresh_jwt = _make_jwt({"uid": 777, "cc": "GB", "exp": 4102444800, "scp": ["user.read", "playlists.write", "collection.write"]})
    expired_jwt = _make_jwt({"uid": 777, "cc": "GB", "exp": 1000000000, "scp": ["user.read"]})
    check(decode_jwt_claims(fresh_jwt).get("uid") == 777, "JWT uid decode")

    def fake_transport(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, dict[str, str], bytes]:
        sp = urllib.parse.urlsplit(url)
        qs = urllib.parse.parse_qs(sp.query)
        path = sp.path

        def ok(obj: Any) -> tuple[int, dict[str, str], bytes]:
            return 200, {"content-type": "application/json"}, json.dumps(obj).encode("utf-8")

        # OAuth2 token endpoint
        if sp.hostname == "auth.tidal.com" and path == "/v1/oauth2/token":
            form = urllib.parse.parse_qs((body or b"").decode("utf-8"))
            gt = (form.get("grant_type") or [""])[0]
            if gt == "client_credentials":
                return ok({"access_token": "app_tok_xyz", "token_type": "Bearer", "expires_in": 3600})
            if gt == "refresh_token":
                return ok({"access_token": fresh_jwt, "refresh_token": "rot_ref_2", "token_type": "Bearer", "expires_in": 3600})

        # oEmbed
        if sp.hostname == "oembed.tidal.com":
            return ok({"title": "Satellites - Frost Children", "provider_name": "TIDAL", "thumbnail_url": "https://resources.tidal.com/x.jpg", "html": "<iframe/>"})

        # Public v1 endpoints
        if sp.hostname == "api.tidal.com":
            if path == "/v1/tracks/101":
                return ok({
                    "id": 101,
                    "title": "Satellites",
                    "duration": 215,
                    "trackNumber": 2,
                    "volumeNumber": 1,
                    "isrc": "USAAA2600101",
                    "bpm": 142,
                    "key": "FSharp",
                    "keyScale": "MAJOR",
                    "popularity": 71,
                    "explicit": False,
                    "ai": False,
                    "audioQuality": "LOSSLESS",
                    "audioModes": ["STEREO"],
                    "mediaMetadata": {"tags": ["LOSSLESS", "HIRES_LOSSLESS"]},
                    "artists": [{"id": 55, "name": "Frost Children", "type": "MAIN"}],
                    "album": {"id": 300, "title": "SISTER", "cover": "d3c4372b-a652-40e0-bdb1-fc8d032708f6", "releaseDate": "2025-09-12"},
                    "mixes": {"TRACK_MIX": "mix001122334455"},
                })
            if path == "/v1/tracks/101/contributors":
                return ok({"totalNumberOfItems": 2, "items": [{"name": "Angel Prost", "role": "Producer", "id": 901}, {"name": "Lulu Prost", "role": "Producer", "id": 902}]})
            if path == "/v1/tracks/101/radio":
                return ok({"totalNumberOfItems": 1, "items": [{"id": 102, "title": "FLATLINE", "duration": 180, "artists": [{"id": 55, "name": "Frost Children"}]}]})
            if path == "/v1/albums/300":
                return ok({
                    "id": 300,
                    "title": "SISTER",
                    "type": "ALBUM",
                    "numberOfTracks": 2,
                    "numberOfVolumes": 1,
                    "duration": 395,
                    "releaseDate": "2025-09-12",
                    "upc": "196589525444",
                    "cover": "d3c4372b-a652-40e0-bdb1-fc8d032708f6",
                    "artists": [{"id": 55, "name": "Frost Children"}],
                    "mediaMetadata": {"tags": ["LOSSLESS"]},
                })
            if path == "/v1/albums/300/items":
                return ok({
                    "totalNumberOfItems": 2,
                    "items": [
                        {"type": "track", "item": {"id": 101, "title": "Satellites", "trackNumber": 1, "duration": 215, "artists": [{"id": 55, "name": "Frost Children"}]}},
                        {"type": "track", "item": {"id": 102, "title": "FLATLINE", "trackNumber": 2, "duration": 180, "artists": [{"id": 55, "name": "Frost Children"}]}},
                    ],
                })
            if path == "/v1/albums/300/review":
                return ok({"source": "TIDAL", "lastUpdated": "2025-09-12T00:00:00.000+0000", "text": 'Frenetic follow-up by [wimpLink artistId="55"]Frost Children[/wimpLink].'})
            if path == "/v1/albums/300/items/credits":
                return ok({
                    "totalNumberOfItems": 2,
                    "items": [
                        {"item": {"id": 101, "title": "Satellites", "trackNumber": 1}, "credits": [{"type": "Producer", "contributors": [{"name": "Angel Prost", "id": 901}]}]},
                        {"item": {"id": 102, "title": "FLATLINE", "trackNumber": 2}, "credits": [{"type": "Producer", "contributors": [{"name": "Angel Prost", "id": 901}]}]},
                    ],
                })
            if path == f"/v1/playlists/{pl_uuid}":
                return ok({
                    "uuid": pl_uuid,
                    "title": "Rotation",
                    "description": "Late semester repeats",
                    "type": "USER",
                    "publicPlaylist": True,
                    "numberOfTracks": 2,
                    "numberOfVideos": 0,
                    "duration": 395,
                    "creator": {"id": 777, "name": "Clover"},
                    "lastItemAddedAt": "2026-11-26T23:00:00.000+0000",
                    "squareImage": "77040b77-27ca-4540-aa33-f86662f594b5",
                })
            if path == f"/v1/playlists/{pl_uuid}/items":
                offset = int((qs.get("offset") or ["0"])[0])
                all_rows = [
                    {
                        "type": "track",
                        "item": {
                            "id": 101,
                            "title": "Satellites",
                            "duration": 215,
                            "index": 10000,
                            "itemUuid": "item-uuid-1",
                            "dateAdded": "2026-11-20T12:00:00.000+0000",
                            "artists": [{"id": 55, "name": "Frost Children"}],
                            "album": {"id": 300, "title": "SISTER"},
                        },
                    },
                    {
                        "type": "track",
                        "item": {
                            "id": 102,
                            "title": "TENSIONNN",
                            "duration": 160,
                            "index": 20000,
                            "itemUuid": "item-uuid-2",
                            "dateAdded": "2026-11-26T23:00:00.000+0000",
                            "artists": [{"id": 88, "name": "webcage"}],
                            "album": {"id": 301, "title": "peer2peer"},
                        },
                    },
                ]
                limit_q = int((qs.get("limit") or ["100"])[0])
                return ok({"totalNumberOfItems": 2, "items": all_rows[offset : offset + limit_q]})
            if path == "/v1/artists/901":
                return ok({"id": 901, "name": "Angel Prost", "popularity": 50, "artistRoles": [{"category": "Producer"}]})
            if path == "/v1/pages/artist":
                return ok({
                    "title": "Angel Prost",
                    "rows": [{
                        "modules": [{
                            "type": "ITEM_LIST_WITH_ROLES",
                            "title": "Credits",
                            "pagedList": {
                                "totalNumberOfItems": 2,
                                "dataApiPath": "pages/data/mod-credits?artistId=901",
                                "items": [{
                                    "type": "track",
                                    "roles": [{"name": "Producer", "category": "Producer"}],
                                    "item": {"id": 101, "title": "Satellites", "duration": 215, "artists": [{"id": 55, "name": "Frost Children"}]},
                                }],
                            },
                        }]
                    }],
                })
            if path == "/v1/pages/data/mod-credits":
                # Mirrors TIDAL: `pages/data/*` rejects page sizes over 50.
                if int((qs.get("limit") or ["0"])[0]) > 50:
                    return 400, {"content-type": "application/json"}, b'{"status":400,"userMessage":"Too big page, max page size is [50]"}'
                return ok({
                    "totalNumberOfItems": 2,
                    "items": [
                        {"type": "track", "roles": [{"name": "Producer"}], "item": {"id": 101, "title": "Satellites", "duration": 215, "artists": [{"id": 55, "name": "Frost Children"}]}},
                        {"type": "track", "roles": [{"name": "Mixer"}], "item": {"id": 102, "title": "FLATLINE", "duration": 180, "artists": [{"id": 55, "name": "Frost Children"}]}},
                    ],
                })

        # OpenAPI v2 endpoints
        if sp.hostname == "openapi.tidal.com":
            if method in ("POST", "PATCH", "DELETE"):
                parsed_body = json.loads((body or b"{}").decode("utf-8"))
                recorded_Write_calls.append((method, path, dict(headers), parsed_body))
                if method == "POST" and path == "/v2/playlists":
                    attrs = parsed_body["data"]["attributes"]
                    return ok({
                        "data": {
                            "type": "playlists",
                            "id": pl_uuid,
                            "attributes": {
                                "name": attrs["name"],
                                "description": attrs.get("description") or "",
                                "accessType": attrs.get("accessType", "UNLISTED"),
                                "playlistType": "USER",
                                "numberOfItems": 0,
                                "numberOfFollowers": 0,
                                "duration": "PT0S",
                                "createdAt": "2026-11-26T23:00:00Z",
                                "lastModifiedAt": "2026-11-26T23:00:00Z",
                            },
                        }
                    })
                return ok({"data": [], "meta": {"skipped": []}})

            if path == "/v2/tracks/101/relationships/lyrics":
                return ok({
                    "data": [{"type": "lyrics", "id": "lyr-101"}],
                    "included": [{
                        "type": "lyrics",
                        "id": "lyr-101",
                        "attributes": {
                            "text": "Spinning in orbit\nSignals in the snow",
                            "lrcText": "[00:12.40] Spinning in orbit\n[00:16.10] Signals in the snow",
                            "direction": "LEFT_TO_RIGHT",
                            "provider": {"name": "Musixmatch"},
                        },
                    }],
                })
            if path == "/v2/searchResults":
                return ok({
                    "data": [{
                        "type": "searchResults",
                        "id": "sr-1",
                        "relationships": {
                            "topHits": {"data": [{"type": "artists", "id": "55"}]},
                            "tracks": {"data": [{"type": "tracks", "id": "101"}]},
                        },
                    }],
                    "included": [
                        {"type": "artists", "id": "55", "attributes": {"name": "Frost Children", "handle": "frostchildren", "popularity": 0.71}},
                        {"type": "tracks", "id": "101", "attributes": {"title": "Satellites", "duration": "PT3M35S", "isrc": "USAAA2600101", "explicit": False, "popularity": 0.71}},
                    ],
                })
            if path == "/v2/tracks":
                if "filter[isrc]" in qs:
                    return ok({
                        "data": [{
                            "type": "tracks",
                            "id": "101",
                            "attributes": {"title": "Satellites", "duration": "PT3M35S", "isrc": qs["filter[isrc]"][0], "explicit": False, "popularity": 0.71},
                            "relationships": {"artists": {"data": [{"type": "artists", "id": "55"}]}},
                        }],
                        "included": [{"type": "artists", "id": "55", "attributes": {"name": "Frost Children"}}],
                    })
                # Hydration call for search tracks
                return ok({
                    "data": [{
                        "type": "tracks",
                        "id": "101",
                        "attributes": {"title": "Satellites", "duration": "PT3M35S", "isrc": "USAAA2600101", "explicit": False, "popularity": 0.71},
                        "relationships": {"artists": {"data": [{"type": "artists", "id": "55"}]}},
                    }],
                    "included": [{"type": "artists", "id": "55", "attributes": {"name": "Frost Children"}}],
                })
            if path == "/v2/artists" and qs.get("filter[handle]") == ["cl0vr"]:
                return ok({
                    "data": [{
                        "type": "artists",
                        "id": "prof-777",
                        "attributes": {
                            "name": "Clover",
                            "handle": "cl0vr",
                            "ownerType": "USER",
                            "numberOfFollowers": 14,
                            "numberOfFollowing": 42,
                            "popularity": 0.0,
                        },
                        "relationships": {"owners": {"data": [{"type": "users", "id": "777"}]}},
                    }],
                })
            if path == "/v2/playlists" and qs.get("filter[owners.id]") == ["777"]:
                return ok({
                    "data": [{
                        "type": "playlists",
                        "id": pl_uuid,
                        "attributes": {
                            "name": "Rotation",
                            "description": "Late semester repeats",
                            "accessType": "PUBLIC",
                            "playlistType": "USER",
                            "numberOfItems": 2,
                            "duration": "PT6M35S",
                            "createdAt": "2026-11-01T00:00:00Z",
                            "lastModifiedAt": "2026-11-26T23:00:00Z",
                        },
                        "relationships": {"owners": {"data": [{"type": "users", "id": "777"}]}},
                    }],
                })
            if path == "/v2/users/me":
                return ok({
                    "data": {
                        "type": "users",
                        "id": "777",
                        "attributes": {"username": "cl0vr", "firstName": "Clover", "lastName": "Levens", "country": "US"},
                        "relationships": {"artist": {"data": {"type": "artists", "id": "prof-777"}}},
                    },
                    "included": [{
                        "type": "artists",
                        "id": "prof-777",
                        "attributes": {"name": "Clover", "handle": "cl0vr", "ownerType": "USER", "numberOfFollowers": 14, "numberOfFollowing": 42, "popularity": 0.0},
                    }],
                })
            if path == "/v2/userCollectionTracks/777/relationships/items":
                cursor = (qs.get("page[cursor]") or [None])[0]
                if not cursor:
                    return ok({
                        "data": [{"type": "tracks", "id": "101", "meta": {"addedAt": "2026-11-25T05:00:00Z"}}],
                        "links": {"next": "/v2/userCollectionTracks/777/relationships/items?page%5Bcursor%5D=cur2"},
                        "included": [
                            {"type": "tracks", "id": "101", "attributes": {"title": "Satellites", "duration": "PT3M35S", "explicit": False, "popularity": 0.7}, "relationships": {"artists": {"data": [{"type": "artists", "id": "55"}]}}},
                            {"type": "artists", "id": "55", "attributes": {"name": "Frost Children"}},
                        ],
                    })
                return ok({
                    "data": [{"type": "tracks", "id": "102", "meta": {"addedAt": "2026-11-20T05:00:00Z"}}],
                    "links": {},
                    "included": [
                        {"type": "tracks", "id": "102", "attributes": {"title": "TENSIONNN", "duration": "PT2M40S", "explicit": False, "popularity": 0.6}, "relationships": {"artists": {"data": [{"type": "artists", "id": "88"}]}}},
                        {"type": "artists", "id": "88", "attributes": {"name": "webcage"}},
                    ],
                })

        return 404, {"content-type": "application/json"}, b'{"userMessage":"Resource not found"}'

    # Tier 0 checks
    pub_client = TidalClient(target_tz=tz, delay=0, transport=fake_transport, use_env=False)
    check(pub_client.active_tier() == "public-v1", "Tier 0 detection")

    tr = ops.cmd_track(pub_client, "https://tidal.com/track/101/u", with_credits=True, with_radio=True)
    check(tr["title"] == "Satellites" and tr["artist_names"] == "Frost Children", "track metadata")
    check(tr["credits"][0]["role"] == "Producer" and len(tr["credits"][0]["contributors"]) == 2, "track credits")
    check(len(tr["radio_tracks"]) == 1 and tr["radio_tracks"][0]["title"] == "FLATLINE", "track radio")
    check("Producer: Angel Prost [901]" in tidal.render_text("track", tr), "track text render")

    alb = ops.cmd_album(pub_client, "300", with_review=True, with_credits=True)
    check(len(alb["items"]) == 2 and alb["review"]["text"] == "Frenetic follow-up by Frost Children.", "album + wimpLink review")
    check(alb["role_summary"][0]["contributors"][0]["track_count"] == 2, "album credit summary")

    prod_cr = ops.cmd_credits(pub_client, "901", kind="artist", role_filter="producer", limit=10)
    check(len(prod_cr["items"]) == 1 and prod_cr["items"][0]["credited_roles"] == ["Producer"], "artist producer credits pagination + role filter")
    # The default `--limit 50` with `--role` fetches up to 150 rows: pages must stay within the 50-row cap.
    prod_cr_50 = ops.cmd_credits(pub_client, "901", kind="artist", role_filter="producer", limit=50)
    check(len(prod_cr_50["items"]) == 1, "artist credits page size capped at 50")

    # `--sort added` orders by instant: 01:10 EST (06:10Z) is newer than 01:30 EDT (05:30Z) at the fall-back.
    dst_entries = [
        {"position": 1, "added_iso": "2026-11-01T01:30:00-04:00"},
        {"position": 2, "added_iso": "2026-11-01T01:10:00-05:00"},
        {"position": 3, "added_iso": None},
    ]
    dst_sorted = sorted(dst_entries, key=ops._added_sort_key, reverse=True)
    check([e["position"] for e in dst_sorted] == [2, 1, 3], "sort added across DST fall-back")

    # `track --similar` needs credentials at Tier 0 instead of passing track radio off as similar tracks
    try:
        ops.cmd_track(pub_client, "101", with_similar=True)
        raise AssertionError("Tier 0 track --similar should require credentials")
    except ConfigError:
        checks += 1

    # 429 retries back off even when request pacing is off (`--delay 0`)
    retry_calls: list[int] = []
    retry_sleeps: list[float] = []

    def flaky_transport(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, dict[str, str], bytes]:
        retry_calls.append(1)
        if len(retry_calls) == 1:
            return 429, {"retry-after": "2"}, b""
        return fake_transport(method, url, headers, body)

    retry_client = TidalClient(target_tz=tz, delay=0, transport=flaky_transport, use_env=False)
    retry_client._sleep = retry_sleeps.append
    check(ops.cmd_track(retry_client, "101")["title"] == "Satellites" and retry_sleeps == [2.0], f"429 backoff under delay 0: {retry_sleeps!r}")

    pl = ops.cmd_playlist(pub_client, pl_uuid, sort_by="added", reverse=True, limit=1)
    check([e["item"]["title"] for e in pl["items"]] == ["TENSIONNN"], "playlist sort added reverse scans all items before limit")
    pl_q = ops.cmd_playlist(pub_client, pl_uuid, query="webcage")
    check(len(pl_q["items"]) == 1 and pl_q["items"][0]["item_id"] == "item-uuid-2", "playlist query filter")

    oe = pub_client.get_oembed("https://tidal.com/track/101/u")
    check(oe["canonical_url"] == "https://tidal.com/browse/track/101", "oEmbed canonical URL")

    # Missing credentials on Tier 0 raises ConfigError cleanly
    try:
        ops.cmd_search(pub_client, "Frost Children")
        raise AssertionError("Tier 0 search should require credentials")
    except ConfigError:
        checks += 1

    # Tier 1 checks (`app-openapi-v2`)
    app_client = TidalClient(
        client_id="app_id",
        client_secret="app_secret",
        target_tz=tz,
        delay=0,
        transport=fake_transport,
        use_env=False,
    )
    check(app_client.active_tier() == "app-openapi-v2", "Tier 1 detection")
    sr = ops.cmd_search(app_client, "Satellites", scope="all", limit=5)
    check(sr["tracks"][0]["artist_names"] == "Frost Children", "OpenAPI search + artist hydration")
    lyr = ops.cmd_lyrics(app_client, "101")
    check("[00:12.40]" in lyr["lrc_text"] and "Spinning" in tidal.render_text("lyrics", lyr, lrc=True), "synced LRC lyrics")
    lu = ops.cmd_lookup(app_client, isrc="US-AAA-26-00101")
    check(len(lu["tracks"]) == 1 and lu["tracks"][0]["id"] == "101", "ISRC lookup")
    u_pub = ops.cmd_user(app_client, "https://tidal.com/@cl0vr")
    check(u_pub["handle"] == "cl0vr" and u_pub["followers"] == 14 and len(u_pub["playlists"]) == 1, "@handle profile + public playlists")

    # Tier 2 checks (`user-oauth`: expired JWT auto-refresh, `user me`, cursor collection, playlist writes)
    usr_client = TidalClient(
        client_id="app_id",
        client_secret="app_secret",
        access_token=expired_jwt,
        refresh_token="ref_1",
        target_tz=tz,
        delay=0,
        transport=fake_transport,
        use_env=False,
    )
    me = ops.cmd_user(usr_client, "me")
    check(usr_client.user_refresh_token == "rot_ref_2", "rotated refresh_token preserved")
    check(me["username"] == "cl0vr" and me["handle"] == "cl0vr", "user me resolution")

    coll = ops.cmd_collection(usr_client, "tracks", limit=10)
    check([x["item"]["title"] for x in coll["items"]] == ["Satellites", "TENSIONNN"], "cursor-paginated collection tracks")

    created_pl = ops.cmd_playlist_create(usr_client, "Night Drive", description="Synth cuts", visibility="unlisted")
    check(created_pl["title"] == "Night Drive", "playlist-create")
    added_res = ops.cmd_playlist_add(usr_client, pl_uuid, ["101", "https://tidal.com/browse/video/359878202"], on_duplicates="skip")
    check(added_res["added"] == 2, "playlist-add")
    add_posts = [b for m, p, _, b in recorded_Write_calls if m == "POST" and p.endswith("/relationships/items")]
    check(
        len(add_posts) == 1 and all(set(item["meta"]) == {"addedAt"} for item in add_posts[0]["data"]),
        "playlist-add sends only the spec's addedAt meta",
    )
    rem_res = ops.cmd_playlist_remove(usr_client, pl_uuid, track_refs=["102"])
    check(rem_res["removed"] == 1, "playlist-remove by track ID resolving itemUuid")

    # Verify JSON:API write headers (`Idempotency-Key` and `application/vnd.api+json`)
    for method, _, hdrs, _ in recorded_Write_calls:
        check("Idempotency-Key" in hdrs and hdrs.get("Content-Type") == "application/vnd.api+json", f"missing JSON:API headers on {method}")

    # Verify `status_report()` never exposes secret strings
    st_dump = json.dumps(usr_client.status_report())
    check("app_secret" not in st_dump and "rot_ref_2" not in st_dump and fresh_jwt not in st_dump, "status_report leaked a secret")

    print(
        f"OK: tidal.py self-test passed ({checks} checks: URL/TRN parsing, SSRF guards, "
        "wimpLink/HTML cleaning, DST timezones, PKCE S256, OAuth2 refresh, v1 + OpenAPI v2 JSON:API)."
    )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(run_self_test())
    except AssertionError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        sys.exit(1)
