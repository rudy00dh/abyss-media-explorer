# Media Explorer

A lightweight, self-hosted local movie, TV series, and anime library browser styled with the **Abyss** dark-neon theme and **Google Sans** typography. Organize local video folders, fetch rich metadata and streaming availability, track watch progress automatically, and broadcast what you're watching to Discord.

## Features

- **Smart Library Organization:** Automatic folder-based TV series grouping and movie indexing with custom poster override support.
- **Top Suggestions Strip:** Horizontal recommendation bar with **For You**, **Trending**, and **From Library** tabs, refresh & scroll controls, and a collapsible toggle.
- **Multi-API Metadata & Streaming Info:**
  - **TMDB** (v3 API keys & v4 Bearer tokens) for posters, synopses, personalized recommendations, trending titles, and watch providers.
  - **JustWatch**, **OMDb**, and **Watchmode** for IMDb/Rotten Tomatoes scores and streaming availability across regions.
  - **Jikan / MyAnimeList** built-in (zero API key required) for anime metadata and recommendations.
- **Automatic Watch Tracking (`tracker.py`):** Monitors active media players, marks files watched at **90%** completion, and detects playlist episode switches automatically. Supports exact position reading for **PotPlayer** and **MPC-HC/BE** (Web Interface on port `13579`), plus elapsed-time estimation (via `ffprobe`) for **VLC**, **mpv**, **IINA**, and system players.
- **Discord Rich Presence:** Pushes live playback status directly through local Discord IPC with zero external dependencies.
- **Letterboxd Integration:** One-click Letterboxd links under each synopsis (exact film page for movies, instant search for series).

## Project Structure

```text
media-explorer/
├── .gitignore
├── README.md
├── requirements.txt
├── config.json
├── app.py
├── tracker.py
├── scripts/
│   ├── run.bat
│   ├── run.command
│   └── run.sh
├── static/
│   ├── index.html
│   └── custom.css
└── data/
    └── posters/
        └── .gitkeep
```

## Quick Start

### 1. Clone the repository
```bash
git clone https://github.com/rudy00dh/abyss-media-explorer.git
cd abyss-media-explorer
```

### 2. Requirements
- **Python 3.8+** (uses only Python's standard library — no `pip install` needed)
- Optional: `ffprobe` (part of FFmpeg) for duration detection on players without a built-in position API

### 3. Launch the app
- **Windows:** Double-click `scripts/run.bat` (or run `python app.py` from the root directory)
- **macOS:** Double-click `scripts/run.command`
- **Linux:** Run `./scripts/run.sh` (or `python3 app.py`)

Your browser will automatically open `http://127.0.0.1:5000`.

### 4. Add your media folders
Click **`+ Folders & APIs`** in the top bar of the web UI to add your local movie/series directories, select your preferred media player, and configure your watch region or API keys.
