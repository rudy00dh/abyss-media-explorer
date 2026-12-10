#!/usr/bin/env python3
"""Media Explorer v5 - Local Jellyfin-style media browser (Abyss Theme) with Multi-API Keys & Top Suggestions."""

import base64
import hashlib
import http.server
import json
import mimetypes
import os
import platform
import random
import re
import shutil
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path

import tracker

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DATA_DIR = BASE_DIR / "data"
POSTERS_DIR = DATA_DIR / "posters"
CONFIG_PATH = BASE_DIR / "config.json"
LIBRARY_PATH = DATA_DIR / "library.json"
OVERRIDES_PATH = DATA_DIR / "overrides.json"

VIDEO_EXTS = {
    ".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv",
    ".webm", ".m4v", ".ts", ".mpg", ".mpeg", ".3gp"
}

DEFAULT_CONFIG = {
    "folders": [],
    "tmdb_api_key": "",
    "justwatch_api_key": "",
    "omdb_api_key": "",
    "watchmode_api_key": "",
    "watch_region": "US",
    "default_player": "auto",
    "custom_players": [],
    "discord_client_id": ""
}

TRACKER = None

# In-memory TTL cache for external API responses (suggestions, watch providers, ratings)
API_CACHE = {}
API_CACHE_TTL = 900  # 15 minutes


def cache_get(key):
    entry = API_CACHE.get(key)
    if not entry:
        return None
    ts, val = entry
    if time.time() - ts > API_CACHE_TTL:
        API_CACHE.pop(key, None)
        return None
    return val


def cache_set(key, val):
    if len(API_CACHE) > 250:
        API_CACHE.clear()
    API_CACHE[key] = (time.time(), val)


def ensure_dirs():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    POSTERS_DIR.mkdir(parents=True, exist_ok=True)
    if not CONFIG_PATH.exists():
        CONFIG_PATH.write_text(json.dumps(DEFAULT_CONFIG, indent=2), encoding="utf-8")
    if not LIBRARY_PATH.exists():
        LIBRARY_PATH.write_text(json.dumps({"items": [], "last_scan": None}, indent=2), encoding="utf-8")
    if not OVERRIDES_PATH.exists():
        OVERRIDES_PATH.write_text(json.dumps({}, indent=2), encoding="utf-8")


def load_config():
    ensure_dirs()
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        cfg = dict(DEFAULT_CONFIG)
        cfg.update(data)
        return cfg
    except Exception:
        return dict(DEFAULT_CONFIG)


def save_config(cfg):
    ensure_dirs()
    region = (cfg.get("watch_region") or "US").strip().upper()
    if not re.match(r"^[A-Z]{2}$", region):
        region = "US"
    clean = {
        "folders": [f.strip().strip('"') for f in cfg.get("folders", []) if f and f.strip()],
        "tmdb_api_key": (cfg.get("tmdb_api_key") or "").strip(),
        "justwatch_api_key": (cfg.get("justwatch_api_key") or "").strip(),
        "omdb_api_key": (cfg.get("omdb_api_key") or "").strip(),
        "watchmode_api_key": (cfg.get("watchmode_api_key") or "").strip(),
        "watch_region": region,
        "default_player": (cfg.get("default_player") or "auto").strip(),
        "custom_players": [p.strip() for p in cfg.get("custom_players", []) if p and "=" in p],
        "discord_client_id": re.sub(r"\D", "", str(cfg.get("discord_client_id") or ""))
    }
    CONFIG_PATH.write_text(json.dumps(clean, indent=2), encoding="utf-8")
    API_CACHE.clear()
    return clean


def load_library():
    ensure_dirs()
    try:
        return json.loads(LIBRARY_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {"items": [], "last_scan": None}


def save_library(lib):
    ensure_dirs()
    LIBRARY_PATH.write_text(json.dumps(lib, indent=2), encoding="utf-8")


def load_overrides():
    ensure_dirs()
    try:
        return json.loads(OVERRIDES_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_overrides(overrides):
    ensure_dirs()
    OVERRIDES_PATH.write_text(json.dumps(overrides, indent=2), encoding="utf-8")


def stable_id(prefix, text):
    digest = hashlib.md5(text.encode("utf-8", errors="ignore")).hexdigest()[:12]
    return f"{prefix}_{digest}"


def detect_players(config=None):
    """Auto-detect installed media players + custom players from config."""
    system = platform.system()
    players = [{"id": "default", "name": "System Default", "path": ""}]

    candidates = []
    if system == "Windows":
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        local = os.environ.get("LOCALAPPDATA", "")
        candidates = [
            ("vlc", "VLC Media Player", [
                os.path.join(pf, "VideoLAN", "VLC", "vlc.exe"),
                os.path.join(pf86, "VideoLAN", "VLC", "vlc.exe"),
            ]),
            ("potplayer", "PotPlayer", [
                os.path.join(pf, "DAUM", "PotPlayer", "PotPlayerMini64.exe"),
                os.path.join(pf, "DAUM", "PotPlayer", "PotPlayerMini.exe"),
                os.path.join(pf86, "DAUM", "PotPlayer", "PotPlayerMini.exe"),
            ]),
            ("mpchc", "MPC-HC", [
                os.path.join(pf, "MPC-HC", "mpc-hc64.exe"),
                os.path.join(pf86, "MPC-HC", "mpc-hc.exe"),
                os.path.join(pf, "K-Lite Codec Pack", "MPC-HC64", "mpc-hc64.exe"),
            ]),
            ("mpv", "mpv", [
                shutil.which("mpv") or "",
                os.path.join(pf, "mpv", "mpv.exe"),
                os.path.join(local, "Programs", "mpv", "mpv.exe"),
            ]),
        ]
    elif system == "Darwin":
        candidates = [
            ("iina", "IINA", ["/Applications/IINA.app/Contents/MacOS/iina-cli", "/Applications/IINA.app"]),
            ("vlc", "VLC", ["/Applications/VLC.app/Contents/MacOS/VLC", "/Applications/VLC.app"]),
            ("mpv", "mpv", [shutil.which("mpv") or "", "/opt/homebrew/bin/mpv", "/usr/local/bin/mpv"]),
        ]
    else:
        candidates = [
            ("vlc", "VLC", [shutil.which("vlc") or ""]),
            ("mpv", "mpv", [shutil.which("mpv") or ""]),
            ("smplayer", "SMPlayer", [shutil.which("smplayer") or ""]),
            ("celluloid", "Celluloid", [shutil.which("celluloid") or ""]),
            ("totem", "Videos (Totem)", [shutil.which("totem") or ""]),
        ]

    for pid, name, paths in candidates:
        for p in paths:
            if p and os.path.exists(p):
                players.append({"id": pid, "name": name, "path": p})
                break

    if config:
        for idx, entry in enumerate(config.get("custom_players", [])):
            if "=" in entry:
                cname, cpath = entry.split("=", 1)
                cname, cpath = cname.strip(), cpath.strip().strip('"')
                if cname and cpath:
                    players.append({
                        "id": f"custom_{idx}",
                        "name": f"{cname} (Custom)",
                        "path": cpath
                    })

    return players


def launch_player(file_path, player_id="auto", config=None):
    if not os.path.exists(file_path):
        return False, f"File not found: {file_path}"

    players = detect_players(config)
    chosen = None

    if player_id == "auto":
        non_default = [p for p in players if p["id"] != "default"]
        chosen = non_default[0] if non_default else players[0]
    else:
        for p in players:
            if p["id"] == player_id:
                chosen = p
                break
        if not chosen:
            chosen = players[0]

    try:
        system = platform.system()
        if chosen["id"] == "default" or not chosen["path"]:
            if system == "Windows":
                os.startfile(file_path)
            elif system == "Darwin":
                subprocess.Popen(["open", file_path])
            else:
                subprocess.Popen(["xdg-open", file_path])
        else:
            p_path = chosen["path"]
            if system == "Darwin" and p_path.endswith(".app"):
                subprocess.Popen(["open", "-a", p_path, file_path])
            else:
                subprocess.Popen([p_path, file_path], close_fds=True)
        return True, f"Playing in {chosen['name']}"
    except Exception as exc:
        return False, str(exc)


def pick_folder_dialog():
    """Open native OS folder picker in a clean subprocess."""
    code = (
        "import tkinter as tk; from tkinter import filedialog; "
        "root = tk.Tk(); root.withdraw(); root.attributes('-topmost', True); "
        "p = filedialog.askdirectory(title='Select Media Folder'); "
        "print(p or '')"
    )
    try:
        out = subprocess.check_output([sys.executable, "-c", code], stderr=subprocess.DEVNULL, timeout=120)
        return out.decode("utf-8", errors="ignore").strip()
    except Exception:
        return ""


def strip_release_tags(text):
    """Strip anime fansub group tags like [Anime Time], trailing hashes [A1B2C3D4], and quality tags."""
    s = text.strip()
    s = re.sub(r"^(?:\s*(?:\[[^\]]+\]|\([^)]+\))\s*)+", "", s)
    s = re.sub(r"(?:\s*\[[^\]]+\]\s*)+$", "", s)
    s = re.sub(r"(?i)(?:\s*\((?:1080p|720p|480p|2160p|4k|bd|web|hevc|x264|x265|dual[\s-]*audio|sub|dub|uncensored)[^)]*\)\s*)+$", "", s)
    return s.strip()


def clean_name(raw):
    s = strip_release_tags(raw)
    s = re.sub(
        r"(?i)(?:^|[\W_])(1080p|720p|480p|2160p|4k|bluray|bdrip|brrip|webrip|web-dl|hdtv|dvdrip|x264|x265|hevc|10bit|aac|flac|dts|remux|proper|repack|amzn|nf|dsnp|dual[\s._-]*audio)(?:$|[\W_]).*",
        "",
        s,
    )
    s = re.sub(r"\[[^\]]*\]", " ", s)
    s = re.sub(r"[._]+", " ", s)
    s = re.sub(r"\s{2,}", " ", s).strip(" -_[]()")
    return s


def parse_media_item(filepath, root_folder, folder_video_counts):
    """Parse movie or TV/Anime episode and group all episodes of a series under one Series ID."""
    path = Path(filepath)
    root = Path(root_folder).resolve()
    parent = path.parent.resolve()
    raw_stem = path.stem

    stem = strip_release_tags(raw_stem)

    tv_match = re.search(r"(?i)(?:^|[\W_])(?:s(\d{1,2})e(\d{1,4})|(\d{1,2})x(\d{2,4}))(?:$|[\W_])", stem)
    ep_only_match = re.search(r"(?i)(?:^|[\W_])(?:ep(?:isode)?\.?\s*(\d{1,4})|-\s*e(\d{1,4}))(?:$|[\W_])", stem)
    anime_dash_match = re.search(r"^(.+?)\s+-\s+(\d{1,4})(?:v\d+)?(?:\s+-\s+(.*))?$", stem)
    leading_num_match = re.match(r"^(\d{1,4})(?:v\d+)?(?:[\s._-]+(.*))?$", stem)
    season_folder_match = re.match(r"(?i)^(?:season|saison|s)\s*0*(\d{1,2})$", parent.name.strip())

    in_subfolder = parent != root
    sibling_videos = folder_video_counts.get(str(parent), 1)
    is_folder_series = in_subfolder and (sibling_videos >= 2 or season_folder_match is not None)

    is_tv = (
        (tv_match is not None)
        or (ep_only_match is not None)
        or (anime_dash_match is not None)
        or is_folder_series
    )

    season = None
    episode = None
    episode_title = None
    parsed_show_from_file = None

    if is_tv:
        if tv_match:
            season = int(tv_match.group(1) or tv_match.group(3))
            episode = int(tv_match.group(2) or tv_match.group(4))
            parsed_show_from_file = clean_name(stem[:tv_match.start()])
            ep_clean = clean_name(stem[tv_match.end():])
            if ep_clean:
                episode_title = ep_clean
        elif ep_only_match:
            season = int(season_folder_match.group(1)) if season_folder_match else 1
            episode = int(ep_only_match.group(1) or ep_only_match.group(2))
            parsed_show_from_file = clean_name(stem[:ep_only_match.start()])
            ep_clean = clean_name(stem[ep_only_match.end():])
            if ep_clean:
                episode_title = ep_clean
        elif anime_dash_match:
            season = int(season_folder_match.group(1)) if season_folder_match else 1
            parsed_show_from_file = clean_name(anime_dash_match.group(1))
            episode = int(anime_dash_match.group(2))
            if anime_dash_match.group(3):
                ep_clean = clean_name(anime_dash_match.group(3))
                if ep_clean:
                    episode_title = ep_clean
        elif leading_num_match:
            season = int(season_folder_match.group(1)) if season_folder_match else 1
            episode = int(leading_num_match.group(1))
            if leading_num_match.group(2):
                ep_clean = clean_name(leading_num_match.group(2))
                if ep_clean:
                    episode_title = ep_clean
        else:
            season = int(season_folder_match.group(1)) if season_folder_match else 1
            trail_num = re.search(r"^(.*?)\s+(\d{1,4})$", clean_name(stem))
            if trail_num and trail_num.group(1):
                parsed_show_from_file = trail_num.group(1).strip()
                episode = int(trail_num.group(2))

        if season_folder_match and parent.parent.resolve() != root:
            show_folder = parent.parent.resolve()
        elif in_subfolder:
            show_folder = parent
        else:
            show_folder = None

        if show_folder is not None:
            raw_show = strip_release_tags(show_folder.name)
            year_m = re.search(r"(?:^|[\W_])(19\d{2}|20\d{2})(?:$|[\W_])", raw_show)
            year = int(year_m.group(1)) if year_m else None
            show_clean = clean_name(raw_show[:year_m.start()] if year_m else raw_show) or clean_name(raw_show)
            if show_clean.lower() in {"downloads", "videos", "anime", "series", "tv", "tv shows", "new folder"} and parsed_show_from_file:
                show_clean = parsed_show_from_file
                series_id = stable_id("tv", f"{str(show_folder).lower()}::{show_clean.lower()}")
            else:
                series_id = stable_id("tv", str(show_folder).lower())
        else:
            raw_before = parsed_show_from_file or clean_name(stem)
            year_m = re.search(r"(?:^|[\W_])(19\d{2}|20\d{2})(?:$|[\W_])", raw_before)
            year = int(year_m.group(1)) if year_m else None
            show_clean = clean_name(raw_before[:year_m.start()] if year_m else raw_before) or raw_before
            series_id = stable_id("tv", show_clean.lower())

        if not episode_title:
            if episode is not None:
                episode_title = f"Episode {episode:02d}"
            else:
                episode_title = clean_name(stem) or stem

        return {
            "media_type": "tv",
            "series_id": series_id,
            "series_title": show_clean,
            "title": show_clean,
            "episode_title": episode_title,
            "year": year,
            "season": season if season is not None else 1,
            "episode": episode,
        }

    year_match = re.search(r"(?:^|[\W_])(19\d{2}|20\d{2})(?:$|[\W_])", stem)
    year = int(year_match.group(1)) if year_match else None
    raw = stem[:year_match.start()] if year_match else stem
    title = clean_name(raw) or clean_name(stem) or stem

    return {
        "media_type": "movie",
        "series_id": None,
        "series_title": None,
        "title": title,
        "episode_title": None,
        "year": year,
        "season": None,
        "episode": None,
    }


def probe_video(filepath):
    """Optional ffprobe metadata extraction."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return {}
    try:
        cmd = [
            ffprobe, "-v", "quiet", "-print_format", "json",
            "-show_format", "-show_streams", filepath
        ]
        out = subprocess.check_output(cmd, stderr=subprocess.DEVNULL, timeout=8)
        info = json.loads(out.decode("utf-8", errors="ignore"))
        duration = None
        if "format" in info and "duration" in info["format"]:
            secs = int(float(info["format"]["duration"]))
            mins = secs // 60
            duration = f"{mins // 60}h {mins % 60}m" if mins >= 60 else f"{mins}m"

        resolution = None
        codec = None
        for stream in info.get("streams", []):
            if stream.get("codec_type") == "video":
                w = stream.get("width")
                h = stream.get("height")
                if w and h:
                    if h >= 2100:
                        resolution = "4K"
                    elif h >= 1000:
                        resolution = "1080p"
                    elif h >= 700:
                        resolution = "720p"
                    else:
                        resolution = f"{w}x{h}"
                codec = (stream.get("codec_name") or "").upper()
                break
        return {"duration": duration, "resolution": resolution, "codec": codec}
    except Exception:
        return {}


# ==============================================================================
# MULTI-API INTEGRATIONS (TMDB, JustWatch, OMDb, Watchmode, Jikan/MAL)
# ==============================================================================

def http_get_json(url, headers=None, timeout=6):
    req_headers = {"User-Agent": "MediaExplorer/5.0", "Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="ignore"))


def http_post_json(url, payload, headers=None, timeout=6):
    req_headers = {
        "User-Agent": "MediaExplorer/5.0",
        "Accept": "application/json",
        "Content-Type": "application/json"
    }
    if headers:
        req_headers.update(headers)
    raw = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=raw, headers=req_headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="ignore"))


def tmdb_get(endpoint_path, api_key, params=None):
    """Supports both TMDB v3 API keys and v4 Bearer Read Access Tokens."""
    if not api_key:
        return None
    q = dict(params or {})
    headers = {}
    if api_key.startswith("eyJ"):
        headers["Authorization"] = f"Bearer {api_key}"
    else:
        q["api_key"] = api_key
    qs = urllib.parse.urlencode(q)
    url = f"https://api.themoviedb.org/3{endpoint_path}" + (f"?{qs}" if qs else "")
    try:
        return http_get_json(url, headers=headers, timeout=6)
    except Exception:
        return None


def search_tmdb(query, media_type, api_key, year=None):
    """Search TMDB and return up to 8 candidate results with poster URLs."""
    if not api_key or not query:
        return []
    endpoint = "tv" if media_type == "tv" else "movie"
    params = {"query": query}
    if year and endpoint == "movie":
        params["year"] = str(year)
    data = tmdb_get(f"/search/{endpoint}", api_key, params)
    if not data:
        return []
    out = []
    for row in (data.get("results") or [])[:8]:
        rel = row.get("release_date") or row.get("first_air_date") or ""
        yr = int(rel[:4]) if len(rel) >= 4 and rel[:4].isdigit() else None
        p_path = row.get("poster_path")
        out.append({
            "tmdb_id": row.get("id"),
            "title": row.get("title") or row.get("name") or query,
            "year": yr,
            "overview": row.get("overview") or "",
            "rating": round(float(row.get("vote_average", 0)), 1) or None,
            "poster_path": p_path,
            "poster_preview": f"https://image.tmdb.org/t/p/w342{p_path}" if p_path else None,
        })
    return out


def download_poster_to_local(img_url, target_id):
    if not img_url or not img_url.startswith(("http://", "https://")):
        return None
    local_poster = POSTERS_DIR / f"{target_id}.jpg"
    if not local_poster.exists():
        try:
            req = urllib.request.Request(img_url, headers={"User-Agent": "MediaExplorer/5.0"})
            with urllib.request.urlopen(req, timeout=8) as resp:
                local_poster.write_bytes(resp.read())
        except Exception:
            return None
    if local_poster.exists():
        return f"/posters/{target_id}.jpg?t={int(local_poster.stat().st_mtime)}"
    return None


def fetch_tmdb_metadata(title, year, media_type, api_key, target_id):
    """Fetch top TMDB match and cache its poster locally."""
    results = search_tmdb(title, media_type, api_key, year=year)
    if not results:
        return {}
    best = results[0]
    poster_url = None
    if best.get("poster_path"):
        poster_url = download_poster_to_local(
            f"https://image.tmdb.org/t/p/w500{best['poster_path']}",
            target_id
        )
    return {
        "tmdb_id": best.get("tmdb_id"),
        "title": best["title"],
        "year": best["year"] or year,
        "overview": best["overview"],
        "rating": best["rating"],
        "poster": poster_url,
    }


def fetch_omdb_metadata(title, year, media_type, omdb_key, target_id=None):
    """Fetch metadata and IMDb/Rotten Tomatoes ratings from OMDb API."""
    if not omdb_key or not title:
        return {}
    params = {"apikey": omdb_key, "t": title, "plot": "short"}
    if year:
        params["y"] = str(year)
    if media_type == "tv":
        params["type"] = "series"
    elif media_type == "movie":
        params["type"] = "movie"
    url = f"https://www.omdbapi.com/?{urllib.parse.urlencode(params)}"
    try:
        data = http_get_json(url, timeout=6)
        if data.get("Response") != "True":
            return {}
        yr_raw = (data.get("Year") or "")[:4]
        yr = int(yr_raw) if yr_raw.isdigit() else year
        imdb_r = data.get("imdbRating")
        rating = float(imdb_r) if imdb_r and imdb_r != "N/A" else None
        poster_remote = data.get("Poster") if data.get("Poster") and data.get("Poster") != "N/A" else None
        poster_local = download_poster_to_local(poster_remote, target_id) if (target_id and poster_remote) else None
        rt_score = None
        for r in data.get("Ratings") or []:
            if r.get("Source") == "Rotten Tomatoes":
                rt_score = r.get("Value")
        overview = data.get("Plot") if data.get("Plot") and data.get("Plot") != "N/A" else ""
        return {
            "imdb_id": data.get("imdbID"),
            "title": data.get("Title") or title,
            "year": yr,
            "overview": overview,
            "rating": rating,
            "rt_score": rt_score,
            "poster": poster_local or poster_remote,
        }
    except Exception:
        return {}


def fetch_jikan_metadata(title, media_type, target_id=None):
    """Zero-key anime metadata lookup via Jikan (MyAnimeList) API."""
    if not title:
        return {}
    qs = urllib.parse.urlencode({"q": title, "limit": 1})
    url = f"https://api.jikan.moe/v4/anime?{qs}"
    try:
        data = http_get_json(url, timeout=5)
        rows = data.get("data") or []
        if not rows:
            return {}
        top = rows[0]
        jpg = ((top.get("images") or {}).get("jpg") or {})
        poster_remote = jpg.get("large_image_url") or jpg.get("image_url")
        poster_local = download_poster_to_local(poster_remote, target_id) if (target_id and poster_remote) else None
        return {
            "mal_id": top.get("mal_id"),
            "title": top.get("title_english") or top.get("title") or title,
            "year": top.get("year"),
            "overview": top.get("synopsis") or "",
            "rating": round(float(top["score"]), 1) if top.get("score") else None,
            "poster": poster_local or poster_remote,
        }
    except Exception:
        return {}


_REMOTE_POSTER_CACHE = {}


def remote_poster_url(item):
    """Public poster URL for Discord (it cannot load local /posters/ files)."""
    poster = item.get("poster") or ""
    if poster.startswith("http"):
        return poster
    key = item.get("series_id") or item.get("id")
    if key in _REMOTE_POSTER_CACHE:
        return _REMOTE_POSTER_CACHE[key]
    cfg = load_config()
    url = None
    kind = "tv" if item.get("media_type") == "tv" else "movie"
    title = item.get("series_title") or item.get("title")
    try:
        api = cfg.get("tmdb_api_key")
        if api:
            path = None
            if item.get("tmdb_id"):
                d = tmdb_get(f"/{kind}/{item['tmdb_id']}", api)
                path = (d or {}).get("poster_path")
            if not path:
                res = search_tmdb(title, kind, api, year=item.get("year"))
                path = res[0].get("poster_path") if res else None
            if path:
                url = f"https://image.tmdb.org/t/p/w500{path}"
        if not url:
            qs = urllib.parse.urlencode({"q": title, "limit": 1})
            rows = (http_get_json(f"https://api.jikan.moe/v4/anime?{qs}", timeout=5).get("data") or [])
            if rows:
                jpg = (rows[0].get("images") or {}).get("jpg") or {}
                url = jpg.get("large_image_url") or jpg.get("image_url")
    except Exception:
        url = None
    _REMOTE_POSTER_CACHE[key] = url
    return url


def fetch_justwatch_offers(title, media_type, tmdb_id, jw_token, region="US"):
    """Query JustWatch Partner API (with token) or JustWatch GraphQL fallback for streaming offers."""
    locale_map = {
        "US": "en_US", "GB": "en_GB", "CA": "en_CA", "AU": "en_AU",
        "FR": "fr_FR", "MA": "fr_MA", "DE": "de_DE", "ES": "es_ES",
        "IT": "it_IT", "JP": "ja_JP", "BR": "pt_BR", "IN": "en_IN"
    }
    locale = locale_map.get(region.upper(), f"en_{region.upper()}")
    jw_obj = "show" if media_type == "tv" else "movie"

    # 1. Official JustWatch Content Partner API if token & tmdb_id are available
    if jw_token and tmdb_id:
        partner_url = (
            f"https://apis.justwatch.com/contentpartner/v2/content/offers/"
            f"object_type/{jw_obj}/id_type/tmdb/id/{tmdb_id}/locale/{locale}"
            f"?token={urllib.parse.quote(jw_token)}"
        )
        try:
            data = http_get_json(partner_url, timeout=6)
            offers = data.get("offers") or []
            seen = set()
            providers = []
            for off in offers:
                name = off.get("provider_name") or str(off.get("provider_id") or "")
                mtype = off.get("monetization_type") or "stream"
                key = (name.lower(), mtype)
                if name and key not in seen:
                    seen.add(key)
                    providers.append({
                        "name": name,
                        "type": mtype,
                        "url": (off.get("urls") or {}).get("standard_web") or f"https://www.justwatch.com/",
                        "source": "JustWatch API"
                    })
            if providers:
                return providers[:12]
        except Exception:
            pass

    # 2. JustWatch GraphQL query (works with or without partner token)
    if title:
        gql_query = """
        query GetSuggestedTitles($country: Country!, $language: Language!, $first: Int!, $filter: TitleFilter) {
          popularTitles(country: $country, first: $first, filter: $filter) {
            edges {
              node {
                content(country: $country, language: $language) {
                  title
                  fullPath
                }
                offers(country: $country, platform: WEB) {
                  monetizationType
                  standardWebURL
                  package {
                    clearName
                  }
                }
              }
            }
          }
        }
        """
        payload = {
            "operationName": "GetSuggestedTitles",
            "variables": {
                "country": region.upper(),
                "language": locale.split("_")[0],
                "first": 1,
                "filter": {"searchQuery": title}
            },
            "query": gql_query
        }
        headers = {}
        if jw_token:
            headers["Authorization"] = f"Bearer {jw_token}"
        try:
            resp = http_post_json("https://apis.justwatch.com/graphql", payload, headers=headers, timeout=6)
            edges = (((resp.get("data") or {}).get("popularTitles") or {}).get("edges") or [])
            if edges:
                node = edges[0].get("node") or {}
                full_path = ((node.get("content") or {}).get("fullPath") or "")
                jw_link = f"https://www.justwatch.com{full_path}" if full_path else "https://www.justwatch.com"
                seen = set()
                providers = []
                for off in node.get("offers") or []:
                    pkg = off.get("package") or {}
                    name = pkg.get("clearName")
                    mtype = (off.get("monetizationType") or "FLATRATE").lower()
                    key = (str(name).lower(), mtype)
                    if name and key not in seen:
                        seen.add(key)
                        providers.append({
                            "name": name,
                            "type": mtype,
                            "url": off.get("standardWebURL") or jw_link,
                            "source": "JustWatch"
                        })
                return providers[:12]
        except Exception:
            pass
    return []


def fetch_tmdb_watch_providers(tmdb_id, media_type, api_key, region="US"):
    """Fetch JustWatch-backed streaming providers from TMDB /watch/providers."""
    if not api_key or not tmdb_id:
        return []
    endpoint = "tv" if media_type == "tv" else "movie"
    data = tmdb_get(f"/{endpoint}/{tmdb_id}/watch/providers", api_key)
    if not data:
        return []
    reg = (data.get("results") or {}).get(region.upper()) or (data.get("results") or {}).get("US") or {}
    link = reg.get("link") or "https://www.themoviedb.org/"
    providers = []
    seen = set()
    for bucket, label in [("flatrate", "stream"), ("free", "free"), ("ads", "ads"), ("rent", "rent"), ("buy", "buy")]:
        for p in reg.get(bucket) or []:
            name = p.get("provider_name")
            if name and (name.lower(), label) not in seen:
                seen.add((name.lower(), label))
                providers.append({
                    "name": name,
                    "type": label,
                    "url": link,
                    "source": "TMDB / JustWatch"
                })
    return providers[:12]


def fetch_watchmode_providers(title, media_type, wm_key, region="US"):
    """Fetch streaming sources via Watchmode API if key is provided."""
    if not wm_key or not title:
        return []
    try:
        s_url = f"https://api.watchmode.com/v1/search/?{urllib.parse.urlencode({'apiKey': wm_key, 'search_field': 'name', 'search_value': title})}"
        s_data = http_get_json(s_url, timeout=5)
        results = s_data.get("title_results") or []
        if not results:
            return []
        wm_id = results[0].get("id")
        if not wm_id:
            return []
        src_url = f"https://api.watchmode.com/v1/title/{wm_id}/sources/?{urllib.parse.urlencode({'apiKey': wm_key, 'regions': region.upper()})}"
        sources = http_get_json(src_url, timeout=5)
        if not isinstance(sources, list):
            return []
        seen = set()
        providers = []
        for s in sources:
            name = s.get("name")
            stype = s.get("type") or "stream"
            if name and (name.lower(), stype) not in seen:
                seen.add((name.lower(), stype))
                providers.append({
                    "name": name,
                    "type": stype,
                    "url": s.get("web_url") or "https://www.watchmode.com/",
                    "source": "Watchmode"
                })
        return providers[:12]
    except Exception:
        return []


def resolve_providers_and_ratings(title, media_type, year, tmdb_id, cfg):
    """Aggregate streaming availability (JustWatch / TMDB / Watchmode) and ratings (OMDb)."""
    region = cfg.get("watch_region", "US")
    cache_key = f"prov::{title.lower()}::{media_type}::{year}::{tmdb_id}::{region}"
    cached = cache_get(cache_key)
    if cached is not None:
        return cached

    tmdb_key = cfg.get("tmdb_api_key", "")
    jw_key = cfg.get("justwatch_api_key", "")
    omdb_key = cfg.get("omdb_api_key", "")
    wm_key = cfg.get("watchmode_api_key", "")

    if not tmdb_id and tmdb_key and title:
        hits = search_tmdb(title, media_type, tmdb_key, year=year)
        if hits:
            tmdb_id = hits[0].get("tmdb_id")

    providers = []
    if jw_key:
        providers = fetch_justwatch_offers(title, media_type, tmdb_id, jw_key, region=region)
    if not providers and tmdb_key and tmdb_id:
        providers = fetch_tmdb_watch_providers(tmdb_id, media_type, tmdb_key, region=region)
    if not providers and wm_key:
        providers = fetch_watchmode_providers(title, media_type, wm_key, region=region)
    if not providers and title:
        # Try JustWatch public GraphQL even without a token
        providers = fetch_justwatch_offers(title, media_type, tmdb_id, "", region=region)

    omdb_info = fetch_omdb_metadata(title, year, media_type, omdb_key) if omdb_key else {}

    result = {
        "providers": providers,
        "region": region,
        "imdb_rating": omdb_info.get("rating"),
        "rt_score": omdb_info.get("rt_score"),
        "imdb_id": omdb_info.get("imdb_id"),
        "justwatch_search_url": f"https://www.justwatch.com/us/search?q={urllib.parse.quote(title)}",
    }
    cache_set(cache_key, result)
    return result


def build_suggestions(mode, cfg, catalog, force_refresh=False):
    """Build top suggestion strip items across TMDB, Jikan (Anime), and local library."""
    tmdb_key = cfg.get("tmdb_api_key", "")
    cache_key = f"sugg::{mode}::{bool(tmdb_key)}::{len(catalog)}"
    if not force_refresh:
        cached = cache_get(cache_key)
        if cached is not None:
            return cached

    local_by_title = {}
    for item in catalog:
        t = (item.get("title") or "").strip().lower()
        if t:
            local_by_title[t] = item["id"]

    def tag_local(sugg_list):
        for s in sugg_list:
            key = (s.get("title") or "").strip().lower()
            s["local_id"] = local_by_title.get(key)
        return sugg_list

    suggestions = []
    source_label = "Library Picks"

    # Mode 3: Pure local library highlights
    if mode == "library":
        pool = list(catalog)
        random.shuffle(pool)
        pool.sort(key=lambda x: (x.get("rating") or 0), reverse=True)
        for item in pool[:16]:
            suggestions.append({
                "id": item["id"],
                "local_id": item["id"],
                "tmdb_id": item.get("tmdb_id"),
                "media_type": item.get("media_type", "movie"),
                "title": item.get("title"),
                "year": item.get("year"),
                "rating": item.get("rating"),
                "overview": item.get("overview") or "",
                "poster": item.get("poster"),
                "reason": "In Your Library"
            })
        source_label = "From Your Library"
        res = {"items": suggestions, "source": source_label, "mode": mode}
        cache_set(cache_key, res)
        return res

    # Mode 1 ("foryou") or Mode 2 ("trending") with TMDB API key
    if tmdb_key:
        seen_ids = set()
        if mode == "foryou" and catalog:
            seeds = [c for c in catalog if c.get("tmdb_id")]
            if not seeds:
                # Resolve up to 3 library titles to TMDB IDs on the fly
                sample_cards = random.sample(catalog, min(3, len(catalog)))
                for sc in sample_cards:
                    hits = search_tmdb(sc["title"], sc.get("media_type", "movie"), tmdb_key, year=sc.get("year"))
                    if hits and hits[0].get("tmdb_id"):
                        seeds.append({
                            "tmdb_id": hits[0]["tmdb_id"],
                            "media_type": sc.get("media_type", "movie"),
                            "title": sc["title"]
                        })
            else:
                seeds = random.sample(seeds, min(3, len(seeds)))

            for seed in seeds:
                ep = "tv" if seed.get("media_type") == "tv" else "movie"
                data = tmdb_get(f"/{ep}/{seed['tmdb_id']}/recommendations", tmdb_key)
                for row in (data or {}).get("results") or []:
                    tid = f"{ep}_{row.get('id')}"
                    if tid in seen_ids or not row.get("poster_path"):
                        continue
                    seen_ids.add(tid)
                    rel = row.get("release_date") or row.get("first_air_date") or ""
                    yr = int(rel[:4]) if len(rel) >= 4 and rel[:4].isdigit() else None
                    suggestions.append({
                        "id": tid,
                        "tmdb_id": row.get("id"),
                        "media_type": ep,
                        "title": row.get("title") or row.get("name"),
                        "year": yr,
                        "rating": round(float(row.get("vote_average", 0)), 1) or None,
                        "overview": row.get("overview") or "",
                        "poster": f"https://image.tmdb.org/t/p/w342{row['poster_path']}",
                        "reason": f"Because you have {seed['title']}"
                    })
                    if len(suggestions) >= 18:
                        break
                if len(suggestions) >= 18:
                    break
            source_label = "TMDB Personalized"

        if not suggestions or mode == "trending":
            data = tmdb_get("/trending/all/week", tmdb_key)
            for row in (data or {}).get("results") or []:
                mtype = row.get("media_type")
                if mtype not in {"movie", "tv"} or not row.get("poster_path"):
                    continue
                tid = f"{mtype}_{row.get('id')}"
                if tid in seen_ids:
                    continue
                seen_ids.add(tid)
                rel = row.get("release_date") or row.get("first_air_date") or ""
                yr = int(rel[:4]) if len(rel) >= 4 and rel[:4].isdigit() else None
                suggestions.append({
                    "id": tid,
                    "tmdb_id": row.get("id"),
                    "media_type": mtype,
                    "title": row.get("title") or row.get("name"),
                    "year": yr,
                    "rating": round(float(row.get("vote_average", 0)), 1) or None,
                    "overview": row.get("overview") or "",
                    "poster": f"https://image.tmdb.org/t/p/w342{row['poster_path']}",
                    "reason": "Trending This Week"
                })
                if len(suggestions) >= 18:
                    break
            source_label = "TMDB Trending"

    # Zero-key fallback: Jikan (MyAnimeList) top/airing + local library picks
    if not suggestions:
        try:
            jikan_ep = "https://api.jikan.moe/v4/top/anime?filter=airing&limit=12" if mode == "trending" else "https://api.jikan.moe/v4/top/anime?filter=bypopularity&limit=12"
            jdata = http_get_json(jikan_ep, timeout=5)
            for row in jdata.get("data") or []:
                jpg = ((row.get("images") or {}).get("jpg") or {})
                poster = jpg.get("large_image_url") or jpg.get("image_url")
                if not poster:
                    continue
                suggestions.append({
                    "id": f"mal_{row.get('mal_id')}",
                    "tmdb_id": None,
                    "media_type": "tv",
                    "title": row.get("title_english") or row.get("title"),
                    "year": row.get("year"),
                    "rating": round(float(row["score"]), 1) if row.get("score") else None,
                    "overview": row.get("synopsis") or "",
                    "poster": poster,
                    "reason": "MyAnimeList Top Pick"
                })
            if suggestions:
                source_label = "MyAnimeList (Free)"
        except Exception:
            pass

    # Blend in local library items if suggestions are still light
    if len(suggestions) < 8 and catalog:
        pool = list(catalog)
        random.shuffle(pool)
        for item in pool[:10]:
            suggestions.append({
                "id": item["id"],
                "local_id": item["id"],
                "tmdb_id": item.get("tmdb_id"),
                "media_type": item.get("media_type", "movie"),
                "title": item.get("title"),
                "year": item.get("year"),
                "rating": item.get("rating"),
                "overview": item.get("overview") or "",
                "poster": item.get("poster"),
                "reason": "From Your Library"
            })
        if source_label == "Library Picks":
            source_label = "From Your Library"

    tag_local(suggestions)
    res = {"items": suggestions[:18], "source": source_label, "mode": mode}
    cache_set(cache_key, res)
    return res


def scan_library(config):
    existing = {item["path"]: item for item in load_library().get("items", [])}
    items = []
    seen_paths = set()
    tmdb_key = config.get("tmdb_api_key", "")
    omdb_key = config.get("omdb_api_key", "")
    meta_cache = {}

    def lookup_metadata(q_title, q_year, q_type, target_id):
        if target_id in meta_cache:
            return meta_cache[target_id]
        meta = {}
        if tmdb_key:
            meta = fetch_tmdb_metadata(q_title, q_year, q_type, tmdb_key, target_id)
        if (not meta or not meta.get("poster")) and omdb_key:
            omdb = fetch_omdb_metadata(q_title, q_year, q_type, omdb_key, target_id=target_id)
            if omdb:
                for k, v in omdb.items():
                    if v and not meta.get(k):
                        meta[k] = v
        meta_cache[target_id] = meta
        return meta

    for folder in config.get("folders", []):
        if not os.path.isdir(folder):
            continue

        folder_video_counts = {}
        all_video_files = []
        for root, _, files in os.walk(folder):
            vids = [f for f in sorted(files) if os.path.splitext(f)[1].lower() in VIDEO_EXTS]
            if vids:
                resolved_root = str(Path(root).resolve())
                folder_video_counts[resolved_root] = len(vids)
                for fname in vids:
                    all_video_files.append(os.path.abspath(os.path.join(root, fname)))

        for full_path in all_video_files:
            if full_path in seen_paths:
                continue
            seen_paths.add(full_path)

            item_id = stable_id("mov", full_path)
            parsed = parse_media_item(full_path, folder, folder_video_counts)
            lookup_id = parsed["series_id"] or item_id

            if full_path in existing:
                item = existing[full_path]
                item["media_type"] = parsed["media_type"]
                item["series_id"] = parsed["series_id"]
                item["season"] = parsed["season"]
                item["episode"] = parsed["episode"]
                item["episode_title"] = parsed["episode_title"]
                if not item.get("tmdb_matched"):
                    item["title"] = parsed["title"]
                    item["series_title"] = parsed["series_title"]
                    if parsed["year"]:
                        item["year"] = parsed["year"]

                if (tmdb_key or omdb_key) and (not item.get("overview") or not item.get("poster")):
                    meta = lookup_metadata(
                        parsed["series_title"] or item["title"],
                        parsed["year"] or item.get("year"),
                        parsed["media_type"],
                        lookup_id,
                    )
                    if meta:
                        item.update({k: v for k, v in meta.items() if v is not None})
                        if meta.get("title"):
                            item["series_title"] = meta["title"]
                        item["tmdb_matched"] = True
                items.append(item)
                continue

            size_mb = round(os.path.getsize(full_path) / (1024 * 1024), 1)
            probe = probe_video(full_path)

            meta = lookup_metadata(
                parsed["series_title"] or parsed["title"],
                parsed["year"],
                parsed["media_type"],
                lookup_id,
            )

            item = {
                "id": item_id,
                "path": full_path,
                "filename": os.path.basename(full_path),
                "title": meta.get("title") or parsed["title"],
                "series_id": parsed["series_id"],
                "series_title": meta.get("title") or parsed["series_title"],
                "episode_title": parsed["episode_title"],
                "year": meta.get("year") or parsed["year"],
                "media_type": parsed["media_type"],
                "season": parsed["season"],
                "episode": parsed["episode"],
                "tmdb_id": meta.get("tmdb_id"),
                "imdb_id": meta.get("imdb_id"),
                "overview": meta.get("overview", ""),
                "rating": meta.get("rating"),
                "poster": meta.get("poster"),
                "tmdb_matched": bool(meta),
                "duration": probe.get("duration"),
                "resolution": probe.get("resolution"),
                "codec": probe.get("codec"),
                "size_mb": size_mb,
                "added_at": int(os.path.getmtime(full_path)),
            }
            items.append(item)

    lib = {"items": items, "last_scan": int(time.time())}
    save_library(lib)
    API_CACHE.clear()
    return lib


def build_catalog(lib, overrides):
    """Group TV episodes into single Series cards while keeping Movies as individual cards."""
    raw_items = lib.get("items", [])
    series_map = {}
    cards = []

    for item in raw_items:
        if item.get("media_type") == "tv" and item.get("series_id"):
            sid = item["series_id"]
            if sid not in series_map:
                ov = overrides.get(sid, {})
                series_map[sid] = {
                    "id": sid,
                    "media_type": "tv",
                    "tmdb_id": item.get("tmdb_id"),
                    "imdb_id": item.get("imdb_id"),
                    "title": ov.get("title") or item.get("series_title") or item.get("title"),
                    "year": item.get("year"),
                    "overview": ov.get("overview") or item.get("overview", ""),
                    "rating": item.get("rating"),
                    "poster": ov.get("poster") or item.get("poster"),
                    "added_at": item.get("added_at", 0),
                    "episodes": [],
                }
            grp = series_map[sid]
            grp["added_at"] = max(grp["added_at"], item.get("added_at", 0))
            if not grp["poster"] and item.get("poster"):
                grp["poster"] = item["poster"]
            if not grp["overview"] and item.get("overview"):
                grp["overview"] = item["overview"]
            if not grp["year"] and item.get("year"):
                grp["year"] = item["year"]
            if not grp["tmdb_id"] and item.get("tmdb_id"):
                grp["tmdb_id"] = item["tmdb_id"]
            grp["episodes"].append({
                "id": item["id"],
                "path": item["path"],
                "filename": item["filename"],
                "episode_title": item.get("episode_title") or item["filename"],
                "season": item.get("season") or 1,
                "episode": item.get("episode"),
                "duration": item.get("duration"),
                "resolution": item.get("resolution"),
                "codec": item.get("codec"),
                "size_mb": item.get("size_mb"),
            })
        else:
            mid = item["id"]
            ov = overrides.get(mid, {})
            cards.append({
                "id": mid,
                "media_type": "movie",
                "tmdb_id": item.get("tmdb_id"),
                "imdb_id": item.get("imdb_id"),
                "title": ov.get("title") or item.get("title"),
                "year": item.get("year"),
                "overview": ov.get("overview") or item.get("overview", ""),
                "rating": item.get("rating"),
                "poster": ov.get("poster") or item.get("poster"),
                "duration": item.get("duration"),
                "resolution": item.get("resolution"),
                "codec": item.get("codec"),
                "size_mb": item.get("size_mb"),
                "path": item.get("path"),
                "filename": item.get("filename"),
                "added_at": item.get("added_at", 0),
            })

    for grp in series_map.values():
        grp["episodes"].sort(
            key=lambda e: (
                e["season"] if e["season"] is not None else 999,
                e["episode"] if e["episode"] is not None else 9999,
                e["filename"].lower(),
            )
        )
        seasons = sorted({e["season"] for e in grp["episodes"] if e["season"] is not None})
        grp["seasons"] = seasons
        grp["episode_count"] = len(grp["episodes"])
        cards.append(grp)

    return cards


def save_custom_cover_bytes(target_id, raw_bytes, ext=".jpg"):
    ensure_dirs()
    for old in POSTERS_DIR.glob(f"custom_{target_id}.*"):
        old.unlink(missing_ok=True)

    safe_ext = ext.lower() if ext.lower() in {".jpg", ".jpeg", ".png", ".webp"} else ".jpg"
    filename = f"custom_{target_id}{safe_ext}"
    out_path = POSTERS_DIR / filename
    out_path.write_bytes(raw_bytes)

    poster_url = f"/posters/{filename}?t={int(time.time())}"
    overrides = load_overrides()
    entry = overrides.get(target_id, {})
    entry["poster"] = poster_url
    overrides[target_id] = entry
    save_overrides(overrides)
    return poster_url


class ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class MediaHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send_json(self, payload, status=200):
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self):
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        body = self.rfile.read(length).decode("utf-8")
        return json.loads(body)

    def _build_full_state(self):
        cfg = load_config()
        lib = load_library()
        overrides = load_overrides()
        catalog = build_catalog(lib, overrides)
        players = detect_players(cfg)
        active_apis = ["MyAnimeList (Free)"]
        if cfg.get("tmdb_api_key"):
            active_apis.insert(0, "TMDB")
        if cfg.get("justwatch_api_key"):
            active_apis.insert(0, "JustWatch")
        if cfg.get("omdb_api_key"):
            active_apis.append("OMDb")
        if cfg.get("watchmode_api_key"):
            active_apis.append("Watchmode")
        return {
            "config": cfg,
            "catalog": catalog,
            "total_files": len(lib.get("items", [])),
            "players": players,
            "active_apis": active_apis,
            "ffprobe": bool(shutil.which("ffprobe")),
            "watched": TRACKER.get_watched() if TRACKER else {},
        }

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/state":
            self._send_json(self._build_full_state())
            return

        if path == "/api/progress":
            self._send_json({
                "version": TRACKER.version if TRACKER else 0,
                "watched": TRACKER.get_watched() if TRACKER else {},
                "now_playing": TRACKER.snapshot() if TRACKER else None,
            })
            return

        if path == "/api/suggestions":
            qs = urllib.parse.parse_qs(parsed.query)
            mode = (qs.get("mode") or ["foryou"])[0].strip()
            refresh = (qs.get("refresh") or ["0"])[0] == "1"
            cfg = load_config()
            lib = load_library()
            overrides = load_overrides()
            catalog = build_catalog(lib, overrides)
            data = build_suggestions(mode, cfg, catalog, force_refresh=refresh)
            self._send_json(data)
            return

        if path == "/api/providers":
            qs = urllib.parse.parse_qs(parsed.query)
            title = (qs.get("title") or [""])[0].strip()
            mtype = (qs.get("type") or ["movie"])[0].strip()
            year_s = (qs.get("year") or [""])[0].strip()
            tmdb_s = (qs.get("tmdb_id") or [""])[0].strip()
            year = int(year_s) if year_s.isdigit() else None
            tmdb_id = int(tmdb_s) if tmdb_s.isdigit() else None
            cfg = load_config()
            data = resolve_providers_and_ratings(title, mtype, year, tmdb_id, cfg)
            self._send_json(data)
            return

        if path == "/api/tmdb/search":
            qs = urllib.parse.parse_qs(parsed.query)
            q = (qs.get("q") or [""])[0].strip()
            mtype = (qs.get("type") or ["movie"])[0].strip()
            cfg = load_config()
            results = search_tmdb(q, mtype, cfg.get("tmdb_api_key", ""))
            if not results and cfg.get("omdb_api_key"):
                om = fetch_omdb_metadata(q, None, mtype, cfg.get("omdb_api_key"))
                if om and om.get("poster"):
                    results = [{
                        "tmdb_id": None,
                        "title": om["title"],
                        "year": om.get("year"),
                        "overview": om.get("overview", ""),
                        "rating": om.get("rating"),
                        "poster_path": None,
                        "poster_preview": om["poster"],
                    }]
            if not results:
                jk = fetch_jikan_metadata(q, mtype)
                if jk and jk.get("poster"):
                    results = [{
                        "tmdb_id": None,
                        "title": jk["title"],
                        "year": jk.get("year"),
                        "overview": jk.get("overview", ""),
                        "rating": jk.get("rating"),
                        "poster_path": None,
                        "poster_preview": jk["poster"],
                    }]
            self._send_json({"results": results})
            return

        if path.startswith("/posters/"):
            fname = os.path.basename(path)
            target = POSTERS_DIR / fname
            if target.is_file():
                ctype, _ = mimetypes.guess_type(str(target))
                data = target.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", ctype or "image/jpeg")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_error(404)
            return

        if path == "/custom.css":
            css_file = STATIC_DIR / "custom.css"
            data = css_file.read_bytes() if css_file.exists() else b""
            self.send_response(200)
            self.send_header("Content-Type", "text/css; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/" or path == "/index.html":
            index_file = STATIC_DIR / "index.html"
            data = index_file.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        rel = path.lstrip("/")
        target = (STATIC_DIR / rel).resolve()
        if str(target).startswith(str(STATIC_DIR.resolve())) and target.is_file():
            ctype, _ = mimetypes.guess_type(str(target))
            data = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype or "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        self.send_error(404)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/pick-folder":
            folder = pick_folder_dialog()
            self._send_json({"ok": bool(folder), "folder": folder})
            return

        if path == "/api/settings":
            body = self._read_json()
            cfg = save_config(body)
            missing = [f for f in cfg["folders"] if not os.path.isdir(f)]
            scan_library(cfg)
            st = self._build_full_state()
            st["ok"] = True
            st["missing_folders"] = missing
            self._send_json(st)
            return

        if path == "/api/scan":
            cfg = load_config()
            scan_library(cfg)
            st = self._build_full_state()
            st["ok"] = True
            self._send_json(st)
            return

        if path == "/api/title/edit":
            body = self._read_json()
            target_id = body.get("target_id", "").strip()
            new_title = body.get("title", "").strip()
            if target_id and new_title:
                overrides = load_overrides()
                entry = overrides.get(target_id, {})
                entry["title"] = new_title
                overrides[target_id] = entry
                save_overrides(overrides)
            st = self._build_full_state()
            st["ok"] = True
            self._send_json(st)
            return

        if path == "/api/cover/upload":
            body = self._read_json()
            target_id = body.get("target_id", "").strip()
            data_url = body.get("image_data", "")
            if not target_id or ";base64," not in data_url:
                self._send_json({"ok": False, "message": "Invalid image upload"}, status=400)
                return
            header, b64 = data_url.split(";base64,", 1)
            ext = ".jpg"
            if "png" in header:
                ext = ".png"
            elif "webp" in header:
                ext = ".webp"
            raw_bytes = base64.b64decode(b64)
            poster_url = save_custom_cover_bytes(target_id, raw_bytes, ext=ext)
            st = self._build_full_state()
            st["ok"] = True
            st["poster"] = poster_url
            self._send_json(st)
            return

        if path == "/api/cover/url":
            body = self._read_json()
            target_id = body.get("target_id", "").strip()
            img_url = body.get("url", "").strip()
            if not target_id or not img_url.startswith(("http://", "https://")):
                self._send_json({"ok": False, "message": "Enter a valid http(s) image URL"}, status=400)
                return
            try:
                req = urllib.request.Request(img_url, headers={"User-Agent": "MediaExplorer/5.0"})
                with urllib.request.urlopen(req, timeout=10) as resp:
                    raw_bytes = resp.read()
                    ctype = resp.headers.get("Content-Type", "")
                ext = ".png" if "png" in ctype else (".webp" if "webp" in ctype else ".jpg")
                poster_url = save_custom_cover_bytes(target_id, raw_bytes, ext=ext)
                st = self._build_full_state()
                st["ok"] = True
                st["poster"] = poster_url
                self._send_json(st)
            except Exception as exc:
                self._send_json({"ok": False, "message": f"Download failed: {exc}"}, status=400)
            return

        if path == "/api/cover/reset":
            body = self._read_json()
            target_id = body.get("target_id", "").strip()
            for old in POSTERS_DIR.glob(f"custom_{target_id}.*"):
                old.unlink(missing_ok=True)
            overrides = load_overrides()
            if target_id in overrides:
                overrides[target_id].pop("poster", None)
                if not overrides[target_id]:
                    overrides.pop(target_id, None)
                save_overrides(overrides)
            st = self._build_full_state()
            st["ok"] = True
            self._send_json(st)
            return

        if path == "/api/watched":
            body = self._read_json()
            if TRACKER and body.get("id"):
                TRACKER.set_watched(str(body["id"]), bool(body.get("watched")))
            self._send_json({"ok": True, "watched": TRACKER.get_watched() if TRACKER else {}})
            return

        if path == "/api/play":
            body = self._read_json()
            file_path = body.get("path", "")
            cfg = load_config()
            player_id = body.get("player_id") or cfg.get("default_player", "auto")
            ok, msg = launch_player(file_path, player_id, cfg)
            self._send_json({"ok": ok, "message": msg}, status=200 if ok else 400)
            return

        self.send_error(404)


def find_free_port(start_port):
    port = start_port
    while port < start_port + 100:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return port
        port += 1
    return start_port


def main():
    global TRACKER
    ensure_dirs()
    TRACKER = tracker.Tracker(DATA_DIR, load_config, load_library, load_overrides, remote_poster_url)
    TRACKER.start()
    start_port = int(os.environ.get("PORT", "5000"))
    port = find_free_port(start_port)
    url = f"http://127.0.0.1:{port}"

    server = ThreadedHTTPServer(("127.0.0.1", port), MediaHandler)
    print("==========================================")
    print(f" Media Explorer v5 running at: {url}")
    print(" Press Ctrl+C in this window to stop.")
    print("==========================================")

    if os.environ.get("NO_BROWSER") != "1":
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down Media Explorer...")
        server.server_close()


if __name__ == "__main__":
    main()
