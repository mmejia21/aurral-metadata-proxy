"""Aurral Metadata Fallback Proxy (data.aurral.org -> Spotify API -> Deezer).

Transparently proxies https://data.aurral.org and falls back to Spotify Web API
(when Client ID & Secret are configured) and Deezer (free, no key) whenever
data.aurral.org/MusicBrainz is down (5xx) or returns missing/sparse results.
"""

from __future__ import annotations

import base64
import json
import os
import re
import sqlite3
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

import httpx
from fastapi import FastAPI, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

UPSTREAM_BASE = os.environ.get("UPSTREAM_METADATA_URL", "https://data.aurral.org").rstrip("/")
CONFIG_DIR = os.environ.get("CONFIG_DIR", "/config")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")
IDMAP_DB = os.path.join(CONFIG_DIR, "idmap.db")
UA_HEADER = {"User-Agent": "Aurral/3.5.2 (https://aurral.org)"}

app = FastAPI(title="Aurral Metadata Fallback Proxy")

_SPOTIFY_TOKEN: Dict[str, Any] = {"token": "", "expires_at": 0.0, "cred_key": ""}


def _init_db() -> None:
    os.makedirs(CONFIG_DIR, exist_ok=True)
    with sqlite3.connect(IDMAP_DB) as con:
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS id_map (
                uuid TEXT PRIMARY KEY,
                provider TEXT NOT NULL,
                kind TEXT NOT NULL,
                external_id TEXT NOT NULL,
                extra_json TEXT DEFAULT '{}'
            )
            """
        )
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS apple_artist_cache (
                norm_name TEXT PRIMARY KEY,
                itunes_artist_id TEXT NOT NULL,
                artist_link_url TEXT DEFAULT '',
                portrait_url TEXT DEFAULT '',
                backdrop_url TEXT DEFAULT '',
                updated_at REAL NOT NULL
            )
            """
        )


def _load_config() -> Dict[str, Any]:
    defaults = {
        "spotify_client_id": os.environ.get("SPOTIFY_CLIENT_ID", ""),
        "spotify_client_secret": os.environ.get("SPOTIFY_CLIENT_SECRET", ""),
        "spotify_enabled": True,
        "deezer_enabled": True,
    }
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH) as f:
                saved = json.load(f)
            if isinstance(saved, dict):
                defaults.update(saved)
        except Exception:
            pass
    return defaults


def _save_config(cfg: Dict[str, Any]) -> None:
    os.makedirs(CONFIG_DIR, exist_ok=True)
    with open(CONFIG_PATH, "w") as f:
        json.dump(cfg, f, indent=2)


def _make_uuid(provider: str, kind: str, external_id: str, extra: Optional[Dict[str, Any]] = None) -> str:
    u = str(uuid.uuid5(uuid.NAMESPACE_URL, f"aurral-proxy:{provider}:{kind}:{external_id}"))
    with sqlite3.connect(IDMAP_DB) as con:
        con.execute(
            "INSERT OR REPLACE INTO id_map (uuid, provider, kind, external_id, extra_json) VALUES (?, ?, ?, ?, ?)",
            (u, provider, kind, str(external_id), json.dumps(extra or {})),
        )
    return u


def _lookup_uuid(u: str) -> Optional[Tuple[str, str, str, Dict[str, Any]]]:
    with sqlite3.connect(IDMAP_DB) as con:
        row = con.execute(
            "SELECT provider, kind, external_id, extra_json FROM id_map WHERE uuid = ?",
            (u,),
        ).fetchone()
    if not row:
        return None
    try:
        extra = json.loads(row[3] or "{}")
    except Exception:
        extra = {}
    return row[0], row[1], row[2], extra


async def _get_spotify_token(cfg: Dict[str, Any]) -> Optional[str]:
    if not cfg.get("spotify_enabled"):
        return None
    cid = (cfg.get("spotify_client_id") or "").strip()
    csec = (cfg.get("spotify_client_secret") or "").strip()
    if not cid or not csec:
        return None
    cred_key = f"{cid}:{csec}"
    now = time.time()
    if _SPOTIFY_TOKEN["token"] and _SPOTIFY_TOKEN["cred_key"] == cred_key and now < _SPOTIFY_TOKEN["expires_at"] - 60:
        return str(_SPOTIFY_TOKEN["token"])
    basic = base64.b64encode(cred_key.encode("utf-8")).decode("ascii")
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.post(
            "https://accounts.spotify.com/api/token",
            headers={"Authorization": f"Basic {basic}", "Content-Type": "application/x-www-form-urlencoded"},
            data={"grant_type": "client_credentials"},
        )
    if r.status_code != 200:
        return None
    body = r.json()
    tok = body.get("access_token")
    if not tok:
        return None
    _SPOTIFY_TOKEN["token"] = tok
    _SPOTIFY_TOKEN["cred_key"] = cred_key
    _SPOTIFY_TOKEN["expires_at"] = now + int(body.get("expires_in") or 3600)
    return tok


def _norm_album_type(raw: str) -> str:
    low = (raw or "").strip().lower()
    if low == "single":
        return "Single"
    if low == "ep":
        return "EP"
    return "Album"


# ---------------- Spotify fallback helpers ---------------- #

async def _spotify_search(q: str, cfg: Dict[str, Any], limit: int = 8) -> Dict[str, List[Dict[str, Any]]]:
    tok = await _get_spotify_token(cfg)
    if not tok:
        return {"artists": [], "albums": [], "tracks": []}
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.get(
            "https://api.spotify.com/v1/search",
            headers={"Authorization": f"Bearer {tok}"},
            params={"q": q, "type": "artist,album,track", "limit": str(limit)},
        )
    if r.status_code != 200:
        return {"artists": [], "albums": [], "tracks": []}
    data = r.json()

    artists = []
    for a in (data.get("artists") or {}).get("items") or []:
        if not a or not a.get("id"):
            continue
        imgs = a.get("images") or []
        img = imgs[0]["url"] if imgs else ""
        aid = _make_uuid("spotify", "artist", a["id"], {"name": a.get("name", ""), "image": img})
        artists.append({
            "id": aid,
            "name": a.get("name", ""),
            "sortName": a.get("name", ""),
            "type": "Person",
            "disambiguation": "Spotify",
            "genres": a.get("genres") or [],
            "aliases": [],
            "image": img,
            "listeners": int((a.get("followers") or {}).get("total") or 0),
        })

    albums = []
    for al in (data.get("albums") or {}).get("items") or []:
        if not al or not al.get("id"):
            continue
        imgs = al.get("images") or []
        cover = imgs[0]["url"] if imgs else ""
        prim_art = (al.get("artists") or [{}])[0]
        art_ext = prim_art.get("id") or "unknown"
        art_name = prim_art.get("name") or "Unknown Artist"
        art_uuid = _make_uuid("spotify", "artist", art_ext, {"name": art_name})
        alb_uuid = _make_uuid("spotify", "album", al["id"], {"title": al.get("name", ""), "cover": cover})
        albums.append({
            "id": alb_uuid,
            "title": al.get("name", ""),
            "artistId": art_uuid,
            "artistName": art_name,
            "type": _norm_album_type(al.get("album_type", "album")),
            "secondaryTypes": [],
            "releaseDate": al.get("release_date") or "",
            "cover": cover,
            "listeners": 0,
        })

    tracks = []
    for tr in (data.get("tracks") or {}).get("items") or []:
        if not tr or not tr.get("id"):
            continue
        al = tr.get("album") or {}
        imgs = al.get("images") or []
        cover = imgs[0]["url"] if imgs else ""
        prim_art = (tr.get("artists") or [{}])[0]
        art_uuid = _make_uuid("spotify", "artist", prim_art.get("id") or "unknown", {"name": prim_art.get("name") or ""})
        alb_uuid = _make_uuid("spotify", "album", al.get("id") or tr["id"], {"title": al.get("name") or "", "cover": cover})
        rec_uuid = _make_uuid("spotify", "track", tr["id"], {"title": tr.get("name") or ""})
        tracks.append({
            "recordingId": rec_uuid,
            "title": tr.get("name", ""),
            "artistId": art_uuid,
            "artistName": prim_art.get("name") or "Unknown Artist",
            "albumId": alb_uuid,
            "albumTitle": al.get("name") or "",
            "cover": cover,
            "durationMs": int(tr.get("duration_ms") or 0),
            "listeners": 0,
        })

    return {"artists": artists, "albums": albums, "tracks": tracks}


async def _spotify_artist_detail(ext_id: str, aid: str, cfg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    tok = await _get_spotify_token(cfg)
    if not tok:
        return None
    hdr = {"Authorization": f"Bearer {tok}"}
    async with httpx.AsyncClient(timeout=12.0) as client:
        ra = await client.get(f"https://api.spotify.com/v1/artists/{ext_id}", headers=hdr)
        if ra.status_code != 200:
            return None
        a = ra.json()
        ral = await client.get(
            f"https://api.spotify.com/v1/artists/{ext_id}/albums",
            headers=hdr,
            params={"include_groups": "album,single", "limit": "50"},
        )
        alb_items = (ral.json().get("items") or []) if ral.status_code == 200 else []

    imgs = a.get("images") or []
    img_url = imgs[0]["url"] if imgs else ""
    albums = []
    seen_titles = set()
    for al in alb_items:
        if not al or not al.get("id"):
            continue
        t_low = (al.get("name") or "").strip().lower()
        if t_low in seen_titles:
            continue
        seen_titles.add(t_low)
        c_imgs = al.get("images") or []
        cover = c_imgs[0]["url"] if c_imgs else ""
        alb_uuid = _make_uuid("spotify", "album", al["id"], {"title": al.get("name", ""), "cover": cover})
        albums.append({
            "id": alb_uuid,
            "title": al.get("name", ""),
            "type": _norm_album_type(al.get("album_type", "album")),
            "secondaryTypes": [],
            "releaseStatuses": ["Official"],
            "firstReleaseDate": al.get("release_date") or "",
            "rating": None,
            "cover": cover,
            "trackCount": int(al.get("total_tracks") or 0),
            "listeners": 0,
        })

    return {
        "id": aid,
        "name": a.get("name", ""),
        "sortName": a.get("name", ""),
        "type": "Person",
        "status": "active",
        "disambiguation": "Spotify fallback",
        "overview": "",
        "genres": a.get("genres") or [],
        "aliases": [],
        "images": [{"kind": "Poster", "url": img_url}] if img_url else [],
        "links": [],
        "rating": None,
        "relations": [],
        "listeners": int((a.get("followers") or {}).get("total") or 0),
        "albums": albums,
        "appearsOn": [],
        "topTracks": [],
        "similar": [],
    }


async def _spotify_album_detail(ext_id: str, albid: str, cfg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    tok = await _get_spotify_token(cfg)
    if not tok:
        return None
    hdr = {"Authorization": f"Bearer {tok}"}
    async with httpx.AsyncClient(timeout=12.0) as client:
        r = await client.get(f"https://api.spotify.com/v1/albums/{ext_id}", headers=hdr)
    if r.status_code != 200:
        return None
    al = r.json()
    imgs = al.get("images") or []
    cover = imgs[0]["url"] if imgs else ""
    artists_out = []
    prim_art_uuid = ""
    for a in al.get("artists") or []:
        au = _make_uuid("spotify", "artist", a["id"], {"name": a.get("name", "")})
        if not prim_art_uuid:
            prim_art_uuid = au
        artists_out.append({
            "id": au,
            "name": a.get("name", ""),
            "sortName": a.get("name", ""),
            "aliases": [],
            "disambiguation": "",
        })

    tracks_out = []
    for idx, tr in enumerate((al.get("tracks") or {}).get("items") or [], start=1):
        tr_art = (tr.get("artists") or [{}])[0]
        tr_art_uuid = _make_uuid("spotify", "artist", tr_art["id"], {"name": tr_art.get("name", "")}) if tr_art.get("id") else prim_art_uuid
        tid = _make_uuid("spotify", "track-item", f"{ext_id}:{tr['id']}")
        rid = _make_uuid("spotify", "track", tr["id"], {"title": tr.get("name", "")})
        tnum = int(tr.get("track_number") or idx)
        tracks_out.append({
            "id": tid,
            "recordingId": rid,
            "oldRecordingIds": [],
            "title": tr.get("name", ""),
            "trackNumber": tnum,
            "trackPosition": tnum,
            "mediumNumber": int(tr.get("disc_number") or 1),
            "durationMs": int(tr.get("duration_ms") or 0),
            "artistId": tr_art_uuid,
        })

    rel_uuid = _make_uuid("spotify", "release", ext_id)
    label_name = (al.get("label") or "").strip()
    return {
        "id": albid,
        "title": al.get("name", ""),
        "artistId": prim_art_uuid,
        "artists": artists_out,
        "type": _norm_album_type(al.get("album_type", "album")),
        "secondaryTypes": [],
        "releaseDate": al.get("release_date") or "",
        "genres": al.get("genres") or [],
        "aliases": [],
        "overview": "",
        "images": [{"kind": "Cover", "url": cover}] if cover else [],
        "cover": cover,
        "links": [],
        "releases": [{
            "id": rel_uuid,
            "title": al.get("name", ""),
            "status": "Official",
            "country": ["[Worldwide]"],
            "label": [label_name] if label_name else [],
            "media": [{"format": "Digital Media", "name": "", "position": 1}],
            "trackCount": len(tracks_out),
            "tracks": tracks_out,
            "releaseDate": al.get("release_date") or "",
            "disambiguation": "Spotify",
            "labels": [{"id": _make_uuid("spotify", "label", label_name), "name": label_name}] if label_name else [],
        }],
        "rating": None,
        "listeners": 0,
        "labels": [{"id": _make_uuid("spotify", "label", label_name), "name": label_name}] if label_name else [],
    }


# ---------------- Deezer fallback helpers (free, zero API key) ---------------- #

async def _deezer_search(q: str, cfg: Dict[str, Any], limit: int = 8) -> Dict[str, List[Dict[str, Any]]]:
    if not cfg.get("deezer_enabled", True):
        return {"artists": [], "albums": [], "tracks": []}
    async with httpx.AsyncClient(timeout=10.0) as client:
        ra, ral, rt = (
            await client.get("https://api.deezer.com/search/artist", params={"q": q, "limit": str(limit)}),
            await client.get("https://api.deezer.com/search/album", params={"q": q, "limit": str(limit)}),
            await client.get("https://api.deezer.com/search/track", params={"q": q, "limit": str(limit)}),
        )

    artists = []
    if ra.status_code == 200:
        for a in ra.json().get("data") or []:
            img = a.get("picture_xl") or a.get("picture_big") or a.get("picture_medium") or ""
            aid = _make_uuid("deezer", "artist", str(a["id"]), {"name": a.get("name", ""), "image": img})
            artists.append({
                "id": aid,
                "name": a.get("name", ""),
                "sortName": a.get("name", ""),
                "type": "Person",
                "disambiguation": "Deezer",
                "genres": [],
                "aliases": [],
                "image": img,
                "listeners": int(a.get("nb_fan") or 0),
            })

    albums = []
    if ral.status_code == 200:
        for al in ral.json().get("data") or []:
            cover = al.get("cover_xl") or al.get("cover_big") or al.get("cover_medium") or ""
            art = al.get("artist") or {}
            art_uuid = _make_uuid("deezer", "artist", str(art.get("id") or "0"), {"name": art.get("name") or ""})
            alb_uuid = _make_uuid("deezer", "album", str(al["id"]), {"title": al.get("title", ""), "cover": cover})
            albums.append({
                "id": alb_uuid,
                "title": al.get("title", ""),
                "artistId": art_uuid,
                "artistName": art.get("name") or "Unknown Artist",
                "type": _norm_album_type(al.get("record_type", "album")),
                "secondaryTypes": [],
                "releaseDate": "",
                "cover": cover,
                "listeners": 0,
            })

    tracks = []
    if rt.status_code == 200:
        for tr in rt.json().get("data") or []:
            al = tr.get("album") or {}
            art = tr.get("artist") or {}
            cover = al.get("cover_xl") or al.get("cover_big") or al.get("cover_medium") or ""
            art_uuid = _make_uuid("deezer", "artist", str(art.get("id") or "0"), {"name": art.get("name") or ""})
            alb_uuid = _make_uuid("deezer", "album", str(al.get("id") or tr["id"]), {"title": al.get("title") or "", "cover": cover})
            rec_uuid = _make_uuid("deezer", "track", str(tr["id"]), {"title": tr.get("title") or ""})
            tracks.append({
                "recordingId": rec_uuid,
                "title": tr.get("title", ""),
                "artistId": art_uuid,
                "artistName": art.get("name") or "Unknown Artist",
                "albumId": alb_uuid,
                "albumTitle": al.get("title") or "",
                "cover": cover,
                "durationMs": int(tr.get("duration") or 0) * 1000,
                "listeners": 0,
            })

    return {"artists": artists, "albums": albums, "tracks": tracks}


async def _deezer_artist_detail(ext_id: str, aid: str) -> Optional[Dict[str, Any]]:
    async with httpx.AsyncClient(timeout=12.0) as client:
        ra = await client.get(f"https://api.deezer.com/artist/{ext_id}")
        if ra.status_code != 200:
            return None
        a = ra.json()
        if a.get("error"):
            return None
        ral = await client.get(f"https://api.deezer.com/artist/{ext_id}/albums", params={"limit": "50"})
        alb_items = (ral.json().get("data") or []) if ral.status_code == 200 else []

    img_url = a.get("picture_xl") or a.get("picture_big") or a.get("picture_medium") or ""
    albums = []
    for al in alb_items:
        cover = al.get("cover_xl") or al.get("cover_big") or al.get("cover_medium") or ""
        alb_uuid = _make_uuid("deezer", "album", str(al["id"]), {"title": al.get("title", ""), "cover": cover})
        albums.append({
            "id": alb_uuid,
            "title": al.get("title", ""),
            "type": _norm_album_type(al.get("record_type", "album")),
            "secondaryTypes": [],
            "releaseStatuses": ["Official"],
            "firstReleaseDate": al.get("release_date") or "",
            "rating": None,
            "cover": cover,
            "trackCount": int(al.get("nb_tracks") or 0),
            "listeners": 0,
        })

    return {
        "id": aid,
        "name": a.get("name", ""),
        "sortName": a.get("name", ""),
        "type": "Person",
        "status": "active",
        "disambiguation": "Deezer fallback",
        "overview": "",
        "genres": [],
        "aliases": [],
        "images": [{"kind": "Poster", "url": img_url}] if img_url else [],
        "links": [],
        "rating": None,
        "relations": [],
        "listeners": int(a.get("nb_fan") or 0),
        "albums": albums,
        "appearsOn": [],
        "topTracks": [],
        "similar": [],
    }


async def _deezer_album_detail(ext_id: str, albid: str) -> Optional[Dict[str, Any]]:
    async with httpx.AsyncClient(timeout=12.0) as client:
        r = await client.get(f"https://api.deezer.com/album/{ext_id}")
    if r.status_code != 200:
        return None
    al = r.json()
    if al.get("error"):
        return None
    cover = al.get("cover_xl") or al.get("cover_big") or al.get("cover_medium") or ""
    art = al.get("artist") or {}
    art_uuid = _make_uuid("deezer", "artist", str(art.get("id") or "0"), {"name": art.get("name") or ""})
    artists_out = [{
        "id": art_uuid,
        "name": art.get("name") or "Unknown Artist",
        "sortName": art.get("name") or "Unknown Artist",
        "aliases": [],
        "disambiguation": "",
    }]
    tracks_out = []
    for idx, tr in enumerate((al.get("tracks") or {}).get("data") or [], start=1):
        tr_art = tr.get("artist") or art
        tr_art_uuid = _make_uuid("deezer", "artist", str(tr_art.get("id") or "0"), {"name": tr_art.get("name") or ""})
        tid = _make_uuid("deezer", "track-item", f"{ext_id}:{tr['id']}")
        rid = _make_uuid("deezer", "track", str(tr["id"]), {"title": tr.get("title", "")})
        tnum = int(tr.get("track_position") or idx)
        tracks_out.append({
            "id": tid,
            "recordingId": rid,
            "oldRecordingIds": [],
            "title": tr.get("title", ""),
            "trackNumber": tnum,
            "trackPosition": tnum,
            "mediumNumber": int(tr.get("disk_number") or 1),
            "durationMs": int(tr.get("duration") or 0) * 1000,
            "artistId": tr_art_uuid,
        })

    rel_uuid = _make_uuid("deezer", "release", ext_id)
    label_name = (al.get("label") or "").strip()
    genres = [g.get("name") for g in ((al.get("genres") or {}).get("data") or []) if g.get("name")]
    return {
        "id": albid,
        "title": al.get("title", ""),
        "artistId": art_uuid,
        "artists": artists_out,
        "type": _norm_album_type(al.get("record_type", "album")),
        "secondaryTypes": [],
        "releaseDate": al.get("release_date") or "",
        "genres": genres,
        "aliases": [],
        "overview": "",
        "images": [{"kind": "Cover", "url": cover}] if cover else [],
        "cover": cover,
        "links": [],
        "releases": [{
            "id": rel_uuid,
            "title": al.get("title", ""),
            "status": "Official",
            "country": ["[Worldwide]"],
            "label": [label_name] if label_name else [],
            "media": [{"format": "Digital Media", "name": "", "position": 1}],
            "trackCount": len(tracks_out),
            "tracks": tracks_out,
            "releaseDate": al.get("release_date") or "",
            "disambiguation": "Deezer",
            "labels": [{"id": _make_uuid("deezer", "label", label_name), "name": label_name}] if label_name else [],
        }],
        "rating": None,
        "listeners": int(al.get("fans") or 0),
        "labels": [{"id": _make_uuid("deezer", "label", label_name), "name": label_name}] if label_name else [],
    }


# ---------------- iTunes / Apple Music fallback (free, zero API key) ---------------- #

def _itunes_hires_art(url: str) -> str:
    if not url:
        return ""
    return url.replace("100x100bb", "600x600bb").replace("60x60bb", "600x600bb")


def _norm_title_key(title: str) -> str:
    t = (title or "").strip().lower()
    t = re.sub(r"\s*-\s*(single|ep)$", "", t)
    t = re.sub(r"[^a-z0-9\u00c0-\u024f]+", " ", t).strip()
    return t


def _apple_mzstatic_variants(raw_url: str) -> Tuple[str, str]:
    """Derive high-res square portrait and wide backdrop URLs from an Apple Music artist image URL."""
    u = (raw_url or "").strip()
    if not u:
        return "", ""
    # e.g. https://is1-ssl.mzstatic.com/image/thumb/AMCArtistImages.../file_cropped.png/1200x630cw.png
    m = re.match(r"^(https://is\d+-ssl\.mzstatic\.com/image/thumb/.+?)/\d+x\d+[a-z]*\.[a-z]+$", u)
    if m:
        base = m.group(1)
        return f"{base}/800x800cc.jpg", f"{base}/1200x630cw.jpg"
    return u, u


async def _fetch_apple_artist_art_from_page(artist_link_url: str) -> Tuple[str, str]:
    """Extract the artist-uploaded Apple Music portrait & backdrop from the public Apple Music artist page."""
    url = (artist_link_url or "").strip()
    if not url:
        return "", ""
    try:
        async with httpx.AsyncClient(
            timeout=8.0,
            follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15"},
        ) as client:
            r = await client.get(url)
        if r.status_code != 200:
            return "", ""
        html = r.text
        # Prefer AMCArtistImages (actual artist-uploaded profile photo on Apple Music)
        amc = re.findall(r'https://is\d+-ssl\.mzstatic\.com/image/thumb/AMCArtistImages[^\s"\'<>]+', html)
        if amc:
            return _apple_mzstatic_variants(amc[0])
        og = re.search(r'property=["\']og:image["\'][^>]*content=["\']([^"\']+)["\']', html)
        if not og:
            og = re.search(r'content=["\']([^"\']+)["\'][^>]*property=["\']og:image["\']', html)
        if og and "mzstatic.com/image/thumb/" in og.group(1):
            return _apple_mzstatic_variants(og.group(1))
    except Exception:
        pass
    return "", ""


async def _resolve_apple_artist(
    artist_name: str,
    itunes_artist_id: str = "",
    artist_link_url: str = "",
) -> Tuple[str, str, str]:
    """Resolve (itunes_artist_id, portrait_url, backdrop_url) for an artist via Apple Music, with 7-day SQLite cache."""
    q = (artist_name or "").strip()
    norm = q.lower()
    now = time.time()
    if norm:
        with sqlite3.connect(IDMAP_DB) as con:
            row = con.execute(
                "SELECT itunes_artist_id, artist_link_url, portrait_url, backdrop_url, updated_at FROM apple_artist_cache WHERE norm_name = ?",
                (norm,),
            ).fetchone()
        if row and (now - float(row[4] or 0)) < 7 * 86400:
            return row[0], row[2], row[3]

    aid = (itunes_artist_id or "").strip()
    link = (artist_link_url or "").strip()
    if not aid or not link:
        if q:
            try:
                async with httpx.AsyncClient(timeout=8.0) as client:
                    r = await client.get(
                        "https://itunes.apple.com/search",
                        params={"term": q, "entity": "musicArtist", "limit": "5"},
                    )
                if r.status_code == 200:
                    candidates = r.json().get("results") or []
                    chosen = None
                    for c in candidates:
                        cname = (c.get("artistName") or "").strip().lower()
                        if cname == norm:
                            chosen = c
                            break
                    if not chosen and candidates:
                        c0 = candidates[0]
                        c0n = (c0.get("artistName") or "").strip().lower()
                        if norm in c0n or c0n in norm:
                            chosen = c0
                    if chosen:
                        aid = aid or str(chosen.get("artistId") or "")
                        link = link or (chosen.get("artistLinkUrl") or "")
            except Exception:
                pass
    if aid and not link:
        link = f"https://music.apple.com/us/artist/{aid}"

    portrait, backdrop = await _fetch_apple_artist_art_from_page(link) if link else ("", "")
    if norm and aid:
        with sqlite3.connect(IDMAP_DB) as con:
            con.execute(
                "INSERT OR REPLACE INTO apple_artist_cache (norm_name, itunes_artist_id, artist_link_url, portrait_url, backdrop_url, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (norm, aid, link, portrait, backdrop, now),
            )
    return aid, portrait, backdrop


def _prioritize_apple_images(existing: List[Dict[str, Any]], portrait: str, backdrop: str) -> List[Dict[str, Any]]:
    """Prepend Apple Music artist portrait (Poster) and wide backdrop (Fanart/Background) ahead of existing images."""
    out: List[Dict[str, Any]] = []
    seen = set()
    if portrait:
        out.append({"kind": "Poster", "url": portrait})
        seen.add(("poster", portrait))
    if backdrop:
        out.append({"kind": "Fanart", "url": backdrop})
        out.append({"kind": "Background", "url": backdrop})
        seen.add(("fanart", backdrop))
        seen.add(("background", backdrop))
    for img in existing or []:
        k = (str(img.get("kind") or "").strip().lower(), str(img.get("url") or "").strip())
        if k[1] and k not in seen:
            seen.add(k)
            out.append(img)
    return out


async def _itunes_search_albums_for_artist(
    artist_name: str,
    limit: int = 200,
    parent_artist_id: str = "",
) -> Tuple[List[Dict[str, Any]], str, str]:
    """Fetch ALL albums & singles for an artist via iTunes lookup (by exact artistId) + official Apple Music artist photos."""
    q = (artist_name or "").strip()
    if not q:
        return [], "", ""
    itunes_aid, portrait, backdrop = await _resolve_apple_artist(q)

    results: List[Dict[str, Any]] = []
    try:
        async with httpx.AsyncClient(timeout=12.0) as client:
            if itunes_aid:
                r = await client.get(
                    "https://itunes.apple.com/lookup",
                    params={"id": itunes_aid, "entity": "album", "limit": str(limit)},
                )
                if r.status_code == 200:
                    results = [x for x in (r.json().get("results") or []) if x.get("wrapperType") == "collection"]
            if not results:
                r = await client.get(
                    "https://itunes.apple.com/search",
                    params={"term": q, "entity": "album", "attribute": "artistTerm", "limit": "50"},
                )
                if r.status_code == 200:
                    results = r.json().get("results") or []
    except Exception:
        return [], portrait, backdrop

    q_low = q.lower()
    albums: List[Dict[str, Any]] = []
    seen = set()
    first_cover = ""
    for al in results:
        aname = (al.get("artistName") or "").strip()
        if not itunes_aid and q_low not in aname.lower() and aname.lower() not in q_low:
            continue
        cid = al.get("collectionId")
        title = (al.get("collectionName") or "").strip()
        if not cid or not title:
            continue
        t_low = title.lower()
        if t_low in seen:
            continue
        seen.add(t_low)
        cover = _itunes_hires_art(al.get("artworkUrl100") or "")
        if not first_cover and cover:
            first_cover = cover
        tcount = int(al.get("trackCount") or 0)
        is_single = tcount <= 2 or title.lower().endswith(" - single")
        is_ep = (not is_single) and (title.lower().endswith(" - ep") or tcount <= 6)
        alb_type = "Single" if is_single else ("EP" if is_ep else "Album")
        alb_uuid = _make_uuid(
            "itunes",
            "album",
            str(cid),
            {"title": title, "cover": cover, "artistName": aname, "artistId": parent_artist_id},
        )
        albums.append({
            "id": alb_uuid,
            "title": title,
            "type": alb_type,
            "secondaryTypes": [],
            "releaseStatuses": ["Official"],
            "firstReleaseDate": (al.get("releaseDate") or "")[:10],
            "rating": None,
            "cover": cover,
            "trackCount": tcount,
            "listeners": 0,
        })
    return albums, (portrait or first_cover), backdrop


async def _itunes_search(q: str, limit: int = 8) -> Dict[str, List[Dict[str, Any]]]:
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r_art = await client.get("https://itunes.apple.com/search", params={"term": q, "entity": "musicArtist", "limit": str(limit)})
            r_alb = await client.get("https://itunes.apple.com/search", params={"term": q, "entity": "album", "limit": str(limit)})
    except Exception:
        return {"artists": [], "albums": [], "tracks": []}

    artists = []
    if r_art.status_code == 200:
        for a in r_art.json().get("results") or []:
            aid_raw = a.get("artistId")
            aname = (a.get("artistName") or "").strip()
            if not aid_raw or not aname:
                continue
            aid = _make_uuid("itunes", "artist", str(aid_raw), {"name": aname})
            genre = (a.get("primaryGenreName") or "").strip()
            artists.append({
                "id": aid,
                "name": aname,
                "sortName": aname,
                "type": "Person",
                "disambiguation": "Apple Music",
                "genres": [genre] if genre else [],
                "aliases": [],
                "image": "",
                "listeners": 0,
            })

    albums = []
    if r_alb.status_code == 200:
        for al in r_alb.json().get("results") or []:
            cid = al.get("collectionId")
            title = (al.get("collectionName") or "").strip()
            aname = (al.get("artistName") or "").strip()
            if not cid or not title:
                continue
            cover = _itunes_hires_art(al.get("artworkUrl100") or "")
            art_uuid = _make_uuid("itunes", "artist", str(al.get("artistId") or aname), {"name": aname})
            alb_uuid = _make_uuid(
                "itunes",
                "album",
                str(cid),
                {"title": title, "cover": cover, "artistName": aname, "artistId": art_uuid},
            )
            tcount = int(al.get("trackCount") or 0)
            alb_type = "Single" if (tcount <= 2 or title.lower().endswith(" - single")) else ("EP" if title.lower().endswith(" - ep") else "Album")
            albums.append({
                "id": alb_uuid,
                "title": title,
                "artistId": art_uuid,
                "artistName": aname or "Unknown Artist",
                "type": alb_type,
                "secondaryTypes": [],
                "releaseDate": (al.get("releaseDate") or "")[:10],
                "cover": cover,
                "listeners": 0,
            })

    return {"artists": artists, "albums": albums, "tracks": []}


async def _itunes_artist_detail(ext_id: str, aid: str, extra: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    name = (extra.get("name") or "").strip()
    try:
        async with httpx.AsyncClient(timeout=12.0) as client:
            r = await client.get("https://itunes.apple.com/lookup", params={"id": ext_id, "entity": "album", "limit": "200"})
        results = (r.json().get("results") or []) if r.status_code == 200 else []
    except Exception:
        results = []

    genres = []
    albums = []
    first_cover = ""
    artist_link = ""
    for row in results:
        wtype = row.get("wrapperType")
        if wtype == "artist":
            name = (row.get("artistName") or name).strip()
            artist_link = (row.get("artistLinkUrl") or artist_link).strip()
            g = (row.get("primaryGenreName") or "").strip()
            if g and g not in genres:
                genres.append(g)
        elif wtype == "collection" and row.get("collectionId"):
            title = (row.get("collectionName") or "").strip()
            cover = _itunes_hires_art(row.get("artworkUrl100") or "")
            if not first_cover and cover:
                first_cover = cover
            tcount = int(row.get("trackCount") or 0)
            alb_type = "Single" if (tcount <= 2 or title.lower().endswith(" - single")) else ("EP" if title.lower().endswith(" - ep") else "Album")
            alb_uuid = _make_uuid(
                "itunes",
                "album",
                str(row["collectionId"]),
                {"title": title, "cover": cover, "artistName": name, "artistId": aid},
            )
            albums.append({
                "id": alb_uuid,
                "title": title,
                "type": alb_type,
                "secondaryTypes": [],
                "releaseStatuses": ["Official"],
                "firstReleaseDate": (row.get("releaseDate") or "")[:10],
                "rating": None,
                "cover": cover,
                "trackCount": tcount,
                "listeners": 0,
            })

    if not name and not albums:
        return None
    _, portrait, backdrop = await _resolve_apple_artist(name, itunes_artist_id=ext_id, artist_link_url=artist_link)
    images = _prioritize_apple_images([], portrait or first_cover, backdrop)
    return {
        "id": aid,
        "name": name or "Unknown Artist",
        "sortName": name or "Unknown Artist",
        "type": "Person",
        "status": "active",
        "disambiguation": "Apple Music fallback",
        "overview": "",
        "genres": genres,
        "aliases": [],
        "images": images,
        "links": [],
        "rating": None,
        "relations": [],
        "listeners": 0,
        "albums": albums,
        "appearsOn": [],
        "topTracks": [],
        "similar": [],
    }


async def _itunes_album_detail(ext_id: str, albid: str, extra: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    try:
        async with httpx.AsyncClient(timeout=12.0) as client:
            r = await client.get("https://itunes.apple.com/lookup", params={"id": ext_id, "entity": "song", "limit": "200"})
        if r.status_code != 200:
            return None
        results = r.json().get("results") or []
    except Exception:
        return None

    col = next((x for x in results if x.get("wrapperType") == "collection"), None)
    if not col:
        return None
    aname = (col.get("artistName") or "Unknown Artist").strip()
    parent_aid = ((extra or {}).get("artistId") or "").strip()
    art_uuid = parent_aid or _make_uuid("itunes", "artist", str(col.get("artistId") or aname), {"name": aname})
    cover = _itunes_hires_art(col.get("artworkUrl100") or "")
    title = (col.get("collectionName") or "").strip()
    rel_date = (col.get("releaseDate") or "")[:10]
    genre = (col.get("primaryGenreName") or "").strip()

    tracks_out = []
    for idx, tr in enumerate([x for x in results if x.get("wrapperType") == "track"], start=1):
        tr_id = str(tr.get("trackId") or idx)
        tid = _make_uuid("itunes", "track-item", f"{ext_id}:{tr_id}")
        rid = _make_uuid("itunes", "track", tr_id, {"title": tr.get("trackName") or ""})
        tnum = int(tr.get("trackNumber") or idx)
        tracks_out.append({
            "id": tid,
            "recordingId": rid,
            "oldRecordingIds": [],
            "title": (tr.get("trackName") or "").strip(),
            "trackNumber": tnum,
            "trackPosition": tnum,
            "mediumNumber": int(tr.get("discNumber") or 1),
            "durationMs": int(tr.get("trackTimeMillis") or 0),
            "artistId": art_uuid,
        })

    rel_uuid = _make_uuid("itunes", "release", ext_id)
    tcount = len(tracks_out) or int(col.get("trackCount") or 0)
    alb_type = "Single" if (tcount <= 2 or title.lower().endswith(" - single")) else ("EP" if title.lower().endswith(" - ep") else "Album")
    return {
        "id": albid,
        "title": title,
        "artistId": art_uuid,
        "artists": [{"id": art_uuid, "name": aname, "sortName": aname, "aliases": [], "disambiguation": ""}],
        "type": alb_type,
        "secondaryTypes": [],
        "releaseDate": rel_date,
        "genres": [genre] if genre else [],
        "aliases": [],
        "overview": "",
        "images": [{"kind": "Cover", "url": cover}] if cover else [],
        "cover": cover,
        "links": [],
        "releases": [{
            "id": rel_uuid,
            "title": title,
            "status": "Official",
            "country": ["[Worldwide]"],
            "label": [],
            "media": [{"format": "Digital Media", "name": "", "position": 1}],
            "trackCount": tcount,
            "tracks": tracks_out,
            "releaseDate": rel_date,
            "disambiguation": "Apple Music",
            "labels": [],
        }],
        "rating": None,
        "listeners": 0,
        "labels": [],
    }


def _merge_unique(base: List[Dict[str, Any]], extra: List[Dict[str, Any]], key_fn) -> List[Dict[str, Any]]:
    seen = {key_fn(x) for x in base}
    out = list(base)
    for item in extra:
        k = key_fn(item)
        if k and k not in seen:
            seen.add(k)
            out.append(item)
    return out


async def _upstream_json(path: str, params: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    try:
        async with httpx.AsyncClient(timeout=8.0, headers=UA_HEADER) as client:
            r = await client.get(f"{UPSTREAM_BASE}{path}", params=params)
        if r.status_code == 200:
            return r.json()
    except Exception:
        pass
    return None


@app.on_event("startup")
def _startup() -> None:
    _init_db()


@app.get("/health")
def health() -> Dict[str, Any]:
    cfg = _load_config()
    return {
        "status": "ok",
        "upstream": UPSTREAM_BASE,
        "spotify_configured": bool(cfg.get("spotify_client_id") and cfg.get("spotify_client_secret")),
        "deezer_enabled": bool(cfg.get("deezer_enabled", True)),
    }


@app.get("/settings", response_class=HTMLResponse)
def settings_page(saved: str = "") -> str:
    cfg = _load_config()
    cid = cfg.get("spotify_client_id", "")
    has_sec = bool(cfg.get("spotify_client_secret"))
    sp_chk = "checked" if cfg.get("spotify_enabled", True) else ""
    dz_chk = "checked" if cfg.get("deezer_enabled", True) else ""
    banner = '<div style="padding:10px;background:#065f46;color:#fff;border-radius:8px;margin-bottom:14px;">Settings saved!</div>' if saved else ""
    return f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Aurral Metadata Fallback Settings</title>
<style>body{{font-family:system-ui,-apple-system,sans-serif;max-width:560px;margin:32px auto;padding:0 16px;background:#0f1115;color:#f3f4f6}}
input[type=text],input[type=password]{{width:100%;padding:9px 10px;border-radius:8px;border:1px solid #374151;background:#1f2937;color:#fff;box-sizing:border-box;margin-top:4px}}
label{{display:block;margin:14px 0;font-size:14px}} button{{padding:10px 16px;border-radius:8px;border:none;background:#2563eb;color:#fff;font-weight:600;cursor:pointer}}
.card{{background:#161922;border:1px solid #262b36;border-radius:12px;padding:20px}}</style></head><body>
<h2>Aurral Metadata Fallback Proxy</h2>
<p style="color:#9ca3af;font-size:13px">Proxies <code>data.aurral.org</code> and automatically falls back to <strong>Spotify</strong> + <strong>Deezer</strong> when MusicBrainz is down (503) or missing indie artists.</p>
{banner}
<div class="card"><form method="post" action="/settings">
<label><input type="checkbox" name="spotify_enabled" value="1" {sp_chk}> Enable Spotify Web API fallback</label>
<label>Spotify Client ID<input type="text" name="spotify_client_id" value="{cid}" placeholder="Paste Spotify Client ID"></label>
<label>Spotify Client Secret<input type="password" name="spotify_client_secret" value="" placeholder="{'Saved (leave blank to keep)' if has_sec else 'Paste Spotify Client Secret'}"></label>
<label><input type="checkbox" name="deezer_enabled" value="1" {dz_chk}> Enable Deezer fallback (free, no API key needed)</label>
<div style="display:flex;gap:10px;margin-top:16px">
<button type="submit">Save Settings</button>
<button type="button" style="background:#374151" onclick="fetch('/settings/test-spotify').then(r=>r.json()).then(d=>alert(d.message))">Test Spotify</button>
</div></form></div></body></html>"""


@app.post("/settings")
def save_settings_form(
    spotify_client_id: str = Form(default=""),
    spotify_client_secret: str = Form(default=""),
    spotify_enabled: Optional[str] = Form(default=None),
    deezer_enabled: Optional[str] = Form(default=None),
) -> Response:
    cfg = _load_config()
    cfg["spotify_client_id"] = spotify_client_id.strip()
    if spotify_client_secret.strip():
        cfg["spotify_client_secret"] = spotify_client_secret.strip()
    cfg["spotify_enabled"] = spotify_enabled is not None
    cfg["deezer_enabled"] = deezer_enabled is not None
    _save_config(cfg)
    _SPOTIFY_TOKEN["token"] = ""
    return Response(status_code=303, headers={"Location": "/settings?saved=1"})


@app.get("/settings/test-spotify")
async def test_spotify() -> Dict[str, Any]:
    cfg = _load_config()
    tok = await _get_spotify_token(cfg)
    if not tok:
        return {"ok": False, "message": "Spotify auth failed — check Client ID and Client Secret."}
    return {"ok": True, "message": "Connected to Spotify Web API!"}


@app.get("/v1/search")
async def search_all(q: str = Query(default=""), request: Request = None) -> Dict[str, Any]:
    params = dict(request.query_params) if request else {"q": q}
    up = await _upstream_json("/v1/search", params=params)
    res: Dict[str, Any] = {
        "artists": list((up or {}).get("artists") or []),
        "albums": list((up or {}).get("albums") or []),
        "tracks": list((up or {}).get("tracks") or []),
        "labels": list((up or {}).get("labels") or []),
    }
    if not q.strip():
        return res

    # Fall back to Spotify (if Premium) + Apple Music/iTunes (free) + Deezer (free) when upstream is sparse/down
    need_fb = (up is None) or (len(res["artists"]) < 2) or (len(res["albums"]) < 3)
    if need_fb:
        cfg = _load_config()
        sp = await _spotify_search(q, cfg, limit=6)
        res["artists"] = _merge_unique(res["artists"], sp["artists"], lambda x: (x.get("name") or "").strip().lower())
        res["albums"] = _merge_unique(res["albums"], sp["albums"], lambda x: f"{(x.get('artistName') or '').lower()}::{(x.get('title') or '').lower()}")
        res["tracks"] = _merge_unique(res["tracks"], sp["tracks"], lambda x: f"{(x.get('artistName') or '').lower()}::{(x.get('title') or '').lower()}")

        if len(res["artists"]) < 2 or len(res["albums"]) < 3:
            it = await _itunes_search(q, limit=6)
            res["artists"] = _merge_unique(res["artists"], it["artists"], lambda x: (x.get("name") or "").strip().lower())
            res["albums"] = _merge_unique(res["albums"], it["albums"], lambda x: f"{(x.get('artistName') or '').lower()}::{(x.get('title') or '').lower()}")

        if len(res["artists"]) < 2 or len(res["albums"]) < 3:
            dz = await _deezer_search(q, cfg, limit=6)
            res["artists"] = _merge_unique(res["artists"], dz["artists"], lambda x: (x.get("name") or "").strip().lower())
            res["albums"] = _merge_unique(res["albums"], dz["albums"], lambda x: f"{(x.get('artistName') or '').lower()}::{(x.get('title') or '').lower()}")
            res["tracks"] = _merge_unique(res["tracks"], dz["tracks"], lambda x: f"{(x.get('artistName') or '').lower()}::{(x.get('title') or '').lower()}")

    # Prioritize Apple Music's official artist-updated portrait for the top matched artist(s) in search results
    # and ensure the top matched artist's full Apple Music albums appear in search results
    q_norm = q.strip().lower()
    for idx, art in enumerate(res["artists"][:2]):
        aname = (art.get("name") or "").strip()
        if not aname:
            continue
        _, portrait, _ = await _resolve_apple_artist(aname)
        if portrait:
            art["image"] = portrait
        if idx == 0 and (q_norm in aname.lower() or aname.lower() in q_norm):
            it_albs, _, _ = await _itunes_search_albums_for_artist(aname, limit=50, parent_artist_id=art["id"])
            if it_albs:
                # Prefer full Albums first (newest first), then EPs, then Singles
                type_rank = {"Album": 0, "EP": 1, "Single": 2}
                it_albs.sort(key=lambda a: (type_rank.get(a.get("type", "Album"), 3), -(int((a.get("firstReleaseDate") or "0000")[:4] or 0))))
                # Give injected Apple Music full Albums a realistic listener floor so Aurral's rankAlbums
                # doesn't bury them behind 1-track singles and slice them off at the search bucket limit
                max_up_listeners = max([int(x.get("listeners") or 0) for x in res["albums"]] or [0])
                alb_base = max(max_up_listeners + 50, 500)
                search_albs = []
                for pos, a in enumerate(it_albs[:15]):
                    t = a["type"]
                    score_listeners = (alb_base - pos) if t == "Album" else (max(200 - pos, 10) if t == "EP" else max(50 - pos, 1))
                    search_albs.append({
                        "id": a["id"],
                        "title": a["title"],
                        "artistId": art["id"],
                        "artistName": aname,
                        "type": t,
                        "secondaryTypes": a.get("secondaryTypes") or [],
                        "releaseDate": a.get("firstReleaseDate") or "",
                        "cover": a.get("cover") or "",
                        "listeners": score_listeners,
                    })
                # Keep upstream albums first (preserving real MBIDs), then append missing Apple Music albums,
                # and score full Albums by newest releaseDate first so recent drops aren't buried behind old albums/singles
                res["albums"] = _merge_unique(
                    res["albums"],
                    search_albs,
                    lambda x: f"{(x.get('artistName') or '').lower()}::{_norm_title_key(x.get('title') or '')}::{(x.get('type') or 'album').lower()}",
                )
                full_albums = [x for x in res["albums"] if (x.get("type") or "").strip().lower() == "album"]
                full_albums.sort(key=lambda x: (x.get("releaseDate") or ""), reverse=True)
                for rank_idx, alb in enumerate(full_albums):
                    alb["listeners"] = alb_base + 500 - rank_idx
    return res


@app.get("/v1/search/{kind}")
async def search_kind(kind: str, q: str = Query(default=""), request: Request = None) -> Any:
    params = dict(request.query_params) if request else {"q": q}
    up = await _upstream_json(f"/v1/search/{kind}", params=params)
    if kind not in ("artist", "album", "track"):
        return up or []
    key = {"artist": "artists", "album": "albums", "track": "tracks"}[kind]
    items = up if isinstance(up, list) else list((up or {}).get(key) or (up or {}).get("results") or [])
    if q.strip() and len(items) < 5:
        cfg = _load_config()
        sp = await _spotify_search(q, cfg, limit=8)
        it = await _itunes_search(q, limit=12) if kind in ("artist", "album") else {"artists": [], "albums": [], "tracks": []}
        dz = await _deezer_search(q, cfg, limit=8)
        if kind == "album":
            # Also pull full Apple Music discography if q matches an artist name
            it_aid, _, _ = await _resolve_apple_artist(q)
            if it_aid:
                it_albs, _, _ = await _itunes_search_albums_for_artist(q, limit=50)
                type_rank = {"Album": 0, "EP": 1, "Single": 2}
                it_albs.sort(key=lambda a: (type_rank.get(a.get("type", "Album"), 3), -(int((a.get("firstReleaseDate") or "0000")[:4] or 0))))
                it["albums"] = [
                    {
                        "id": a["id"],
                        "title": a["title"],
                        "artistId": _make_uuid("itunes", "artist", it_aid, {"name": q}),
                        "artistName": q,
                        "type": a["type"],
                        "secondaryTypes": a.get("secondaryTypes") or [],
                        "releaseDate": a.get("firstReleaseDate") or "",
                        "cover": a.get("cover") or "",
                        "listeners": 0,
                    }
                    for a in it_albs[:20]
                ] + it["albums"]
        kfn = (
            (lambda x: (x.get("name") or "").lower())
            if kind == "artist"
            else (lambda x: f"{(x.get('artistName') or '').lower()}::{_norm_title_key(x.get('title') or '')}::{(x.get('type') or 'album').lower()}")
        )
        items = _merge_unique(items, sp[key], kfn)
        items = _merge_unique(items, it[key], kfn)
        items = _merge_unique(items, dz[key], kfn)
    if kind == "artist":
        for art in items[:2]:
            aname = (art.get("name") or "").strip()
            if aname:
                _, portrait, _ = await _resolve_apple_artist(aname)
                if portrait:
                    art["image"] = portrait
    if isinstance(up, dict) and key in up:
        out = dict(up)
        out[key] = items
        return out
    return items


@app.get("/v1/artist/{artist_id}")
async def get_artist(artist_id: str) -> Any:
    mapped = _lookup_uuid(artist_id)
    if mapped and mapped[1] == "artist":
        provider, _, ext_id, extra = mapped
        cfg = _load_config()
        if provider == "spotify":
            detail = await _spotify_artist_detail(ext_id, artist_id, cfg)
            if detail:
                return detail
        elif provider == "itunes":
            detail = await _itunes_artist_detail(ext_id, artist_id, extra)
            if detail:
                return detail
        elif provider == "deezer":
            detail = await _deezer_artist_detail(ext_id, artist_id)
            if detail:
                return detail
    up = await _upstream_json(f"/v1/artist/{artist_id}")
    if up is not None:
        # Always merge missing albums/singles from Apple Music AND prioritize Apple Music's official artist portrait + backdrop
        up_albums = list(up.get("albums") or [])
        aname = (up.get("name") or "").strip()
        if aname:
            it_albums, portrait, backdrop = await _itunes_search_albums_for_artist(aname, limit=200, parent_artist_id=artist_id)
            if it_albums:
                merged_albs = _merge_unique(
                    up_albums,
                    it_albums,
                    lambda x: f"{_norm_title_key(x.get('title') or '')}::{(x.get('type') or 'album').strip().lower()}",
                )
                # Ensure recent full Albums (2025/2026+) aren't buried behind older releases on the Artist page's
                # popularity-sorted Albums shelf
                max_l = max([int(x.get("listeners") or 0) for x in merged_albs] or [0])
                full_albs = [x for x in merged_albs if (x.get("type") or "").strip().lower() == "album"]
                full_albs.sort(key=lambda x: (x.get("firstReleaseDate") or ""), reverse=True)
                for rank_idx, alb in enumerate(full_albs):
                    alb["listeners"] = max_l + 500 - rank_idx
                merged_albs.sort(key=lambda x: (x.get("firstReleaseDate") or ""), reverse=True)
                up["albums"] = merged_albs
            if portrait or backdrop:
                up["images"] = _prioritize_apple_images(list(up.get("images") or []), portrait, backdrop)
        return up
    return JSONResponse(status_code=404, content={"error": "Artist not found"})


@app.get("/v1/album/{album_id}")
async def get_album(album_id: str) -> Any:
    mapped = _lookup_uuid(album_id)
    if mapped and mapped[1] == "album":
        provider, _, ext_id, extra = mapped
        cfg = _load_config()
        if provider == "spotify":
            detail = await _spotify_album_detail(ext_id, album_id, cfg)
            if detail:
                return detail
        elif provider == "itunes":
            detail = await _itunes_album_detail(ext_id, album_id, extra)
            if detail:
                return detail
        elif provider == "deezer":
            detail = await _deezer_album_detail(ext_id, album_id)
            if detail:
                return detail
    up = await _upstream_json(f"/v1/album/{album_id}")
    if up is not None:
        return up
    return JSONResponse(status_code=404, content={"error": "Album not found"})


@app.api_route("/{full_path:path}", methods=["GET", "POST"])
async def proxy_passthrough(full_path: str, request: Request) -> Response:
    url = f"{UPSTREAM_BASE}/{full_path}"
    body = await request.body() if request.method == "POST" else None
    async with httpx.AsyncClient(timeout=15.0, headers=UA_HEADER) as client:
        r = await client.request(request.method, url, params=dict(request.query_params), content=body)
    ct = r.headers.get("content-type", "application/json")
    return Response(content=r.content, status_code=r.status_code, media_type=ct.split(";")[0])
