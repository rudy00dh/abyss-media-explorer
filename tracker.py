"""Playback tracker for Media Explorer.

- Detects which library file is playing in an external player (window title).
- Reads position/duration when the player allows it (PotPlayer API, MPC-HC web
  interface); otherwise estimates progress from elapsed play time.
- Marks a file as watched at >= 90 % and follows episode switches made from the
  player's own playlist.
- Pushes Discord Rich Presence through the local Discord IPC (no dependency).
"""
import json
import os
import platform
import re
import shutil
import socket
import struct
import subprocess
import threading
import time
import urllib.request
import uuid
from pathlib import Path

IS_WIN = platform.system() == "Windows"
THRESHOLD = 0.90
POLL_SECONDS = 1.0
INDEX_REFRESH = 15.0
DISCORD_MIN_INTERVAL = 4.0

PLAYER_EXES = {
    "potplayermini64.exe": "potplayer", "potplayermini.exe": "potplayer",
    "potplayer64.exe": "potplayer", "potplayer.exe": "potplayer",
    "vlc.exe": "vlc",
    "mpc-hc64.exe": "mpc", "mpc-hc.exe": "mpc",
    "mpc-be64.exe": "mpc", "mpc-be.exe": "mpc",
    "mpv.exe": "mpv",
}


def _norm(text):
    return re.sub(r"\s+", " ", (text or "").replace("_", " ")).strip().lower()


# ------------------------------------------------------------------ Windows --
if IS_WIN:
    import ctypes
    from ctypes import wintypes

    _user32 = ctypes.windll.user32
    _kernel32 = ctypes.windll.kernel32
    _EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    _user32.SendMessageTimeoutW.argtypes = [
        wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
        wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]
    _user32.SendMessageTimeoutW.restype = ctypes.c_size_t
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    def _exe_of(pid):
        h = _kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not h:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(1024)
            if _kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                return os.path.basename(buf.value).lower()
        finally:
            _kernel32.CloseHandle(h)
        return ""

    def list_player_windows():
        out = []

        def cb(hwnd, _):
            try:
                if not _user32.IsWindowVisible(hwnd):
                    return True
                n = _user32.GetWindowTextLengthW(hwnd)
                if n <= 0:
                    return True
                buf = ctypes.create_unicode_buffer(n + 1)
                _user32.GetWindowTextW(hwnd, buf, n + 1)
                pid = wintypes.DWORD()
                _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                exe = _exe_of(pid.value)
                kind = PLAYER_EXES.get(exe)
                if kind:
                    out.append({"hwnd": hwnd, "title": buf.value, "pid": pid.value, "kind": kind})
            except Exception:
                pass
            return True

        _user32.EnumWindows(_EnumProc(cb), 0)
        return out

    def _pot_send(hwnd, wparam):
        res = ctypes.c_size_t(0)
        ok = _user32.SendMessageTimeoutW(hwnd, 0x400, wparam, 0, 2, 300, ctypes.byref(res))
        return int(res.value) if ok else None

    def potplayer_state(windows):
        """PotPlayer exposes WM_USER messages: 0x5002 total ms, 0x5004 current ms, 0x5006 status."""
        for w in windows:
            total = _pot_send(w["hwnd"], 0x5002)
            if not total or total > 10 ** 9:
                continue
            cur = _pot_send(w["hwnd"], 0x5004)
            status = _pot_send(w["hwnd"], 0x5006)
            if cur is None or cur > 10 ** 9:
                continue
            return cur / 1000.0, total / 1000.0, status == 1
        return None
else:
    def list_player_windows():
        return []

    def potplayer_state(windows):
        return None


def mpc_state():
    """MPC-HC / MPC-BE web interface (Options > Player > Web Interface, port 13579)."""
    try:
        with urllib.request.urlopen("http://127.0.0.1:13579/variables.html", timeout=0.6) as r:
            html = r.read().decode("utf-8", errors="ignore")
        vals = dict(re.findall(r'<p id="(\w+)">(.*?)</p>', html))
        pos = int(vals.get("position", "0")) / 1000.0
        dur = int(vals.get("duration", "0")) / 1000.0
        if dur <= 0:
            return None
        return pos, dur, vals.get("state") == "1"
    except Exception:
        return None


def probe_seconds(path, _cache={}):
    if path in _cache:
        return _cache[path]
    val = None
    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        try:
            out = subprocess.check_output(
                [ffprobe, "-v", "quiet", "-print_format", "json", "-show_format", path],
                stderr=subprocess.DEVNULL, timeout=8)
            val = float(json.loads(out.decode("utf-8", errors="ignore"))["format"]["duration"])
        except Exception:
            val = None
    _cache[path] = val
    return val


# ------------------------------------------------------------------ Discord --
class DiscordRPC:
    def __init__(self):
        self.io = None
        self.client_id = None
        self.last_try = 0.0

    def _open(self):
        if IS_WIN:
            for i in range(10):
                try:
                    return open(rf"\\.\pipe\discord-ipc-{i}", "r+b", buffering=0)
                except OSError:
                    continue
            return None
        bases = [os.environ.get(k) for k in ("XDG_RUNTIME_DIR", "TMPDIR", "TMP", "TEMP")]
        bases = [b for b in bases if b] + ["/tmp"]
        for base in bases:
            for sub in ("", "snap.discord/", "app/com.discordapp.Discord/"):
                for i in range(10):
                    p = os.path.join(base, sub, f"discord-ipc-{i}")
                    if os.path.exists(p):
                        try:
                            s = socket.socket(socket.AF_UNIX)
                            s.connect(p)
                            return s
                        except OSError:
                            continue
        return None

    def _send(self, op, payload):
        data = json.dumps(payload).encode("utf-8")
        frame = struct.pack("<II", op, len(data)) + data
        if IS_WIN:
            self.io.write(frame)
        else:
            self.io.sendall(frame)

    def _recv_exact(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.io.read(n - len(buf)) if IS_WIN else self.io.recv(n - len(buf))
            if not chunk:
                raise OSError("Discord pipe closed")
            buf += chunk
        return buf

    def _recv(self):
        op, length = struct.unpack("<II", self._recv_exact(8))
        return op, json.loads(self._recv_exact(length).decode("utf-8", errors="ignore") or "{}")

    def close(self):
        try:
            if self.io:
                self.io.close()
        except Exception:
            pass
        self.io = None

    def _ensure(self, client_id):
        if self.io and self.client_id == client_id:
            return True
        self.close()
        if time.time() - self.last_try < 10:
            return False
        self.last_try = time.time()
        self.io = self._open()
        if not self.io:
            return False
        try:
            self.client_id = client_id
            self._send(0, {"v": 1, "client_id": client_id})
            self._recv()  # READY
            return True
        except Exception:
            self.close()
            return False

    def set_activity(self, client_id, activity):
        if not client_id:
            return False
        if not self._ensure(client_id):
            return False
        try:
            for attempt in (0, 1):
                act = dict(activity) if activity else None
                if act and attempt == 1:
                    act.pop("type", None)
                self._send(1, {"cmd": "SET_ACTIVITY", "nonce": str(uuid.uuid4()),
                               "args": {"pid": os.getpid(), "activity": act}})
                _, resp = self._recv()
                if resp.get("evt") != "ERROR":
                    return True
            return False
        except Exception:
            self.close()
            return False


# ------------------------------------------------------------------ Tracker --
class Tracker:
    def __init__(self, data_dir, load_config, load_library, load_overrides, poster_resolver=None):
        self.poster_resolver = poster_resolver
        self.path = Path(data_dir) / "watched.json"
        self.load_config = load_config
        self.load_library = load_library
        self.load_overrides = load_overrides
        self.lock = threading.Lock()
        self.version = 0
        self.watched = {}
        try:
            self.watched = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            self.watched = {}
        self.index = []
        self.index_ts = 0.0
        self.current = None
        self.rpc = DiscordRPC()
        self.rpc_sent = {"key": None, "ts": 0.0, "start": 0.0}

    # ---- persistence / public API
    def _save(self):
        try:
            self.path.write_text(json.dumps(self.watched, indent=1), encoding="utf-8")
        except Exception:
            pass

    def get_watched(self):
        with self.lock:
            return json.loads(json.dumps(self.watched))

    def set_watched(self, item_id, value):
        with self.lock:
            rec = self.watched.setdefault(item_id, {})
            rec["watched"] = bool(value)
            rec["manual"] = True
            rec["updated"] = time.time()
            if not value:
                rec["position"] = 0
            self.version += 1
            self._save()

    def snapshot(self):
        c = self.current
        if not c:
            return None
        return {"id": c["id"], "title": c["title"], "state": c["state"], "position": c["pos"],
                "duration": c["dur"], "paused": c["paused"], "source": c["source"],
                "player": c["kind"]}

    # ---- library index
    def _refresh_index(self):
        if time.time() - self.index_ts < INDEX_REFRESH and self.index:
            return
        self.index_ts = time.time()
        lib = self.load_library()
        ov = self.load_overrides()
        idx = []
        for it in lib.get("items", []):
            fn = it.get("filename") or os.path.basename(it.get("path", ""))
            stem = os.path.splitext(fn)[0]
            key = it.get("series_id") or it["id"]
            title = (ov.get(key, {}).get("title") or it.get("series_title") or it.get("title") or stem)
            idx.append({"item": it, "stem": _norm(stem), "fn": _norm(fn), "title": title})
        self.index = idx

    def _match(self, title):
        t = _norm(title)
        best = None
        for e in self.index:
            s = e["stem"]
            if not s:
                continue
            hit = (s in t) if len(s) >= 6 else t.startswith(s)
            if hit and (best is None or len(s) > len(best["stem"])):
                best = e
        return best

    # ---- Discord
    def _activity(self, c):
        it = c["item"]
        if it.get("media_type") == "tv":
            details = c["title"]
            ep = it.get("episode")
            code = f"S{(it.get('season') or 1):02d}E{ep:02d}" if ep is not None else ""
            name = it.get("episode_title") or ""
            state = " · ".join(x for x in (code, name) if x) or "Watching"
        else:
            details = c["title"] + (f" ({it['year']})" if it.get("year") else "")
            state = "Watching"
        if c["paused"]:
            state += " (paused)"
        act = {"type": 3, "details": details[:128].ljust(2), "state": state[:128].ljust(2)}
        if not c["paused"]:
            start = int(time.time() - c["pos"])
            ts = {"start": start}
            if c["dur"]:
                ts["end"] = int(start + c["dur"])
            act["timestamps"] = ts
        poster = c.get("poster") or ""
        if poster.startswith("http"):
            act["assets"] = {"large_image": poster, "large_text": c["title"][:128]}
        return act

    def _discord_sync(self, force=False):
        cid = (self.load_config().get("discord_client_id") or "").strip()
        if not cid:
            return
        c = self.current
        now = time.time()
        if not c:
            if self.rpc_sent["key"] is not None:
                self.rpc.set_activity(cid, None)
                self.rpc_sent.update(key=None, ts=now)
            return
        key = (c["id"], c["paused"])
        start = now - c["pos"]
        changed = key != self.rpc_sent["key"]
        drift = (not c["paused"]) and abs(start - self.rpc_sent["start"]) > 2.5
        if not (force or changed or drift):
            return
        if not changed and now - self.rpc_sent["ts"] < DISCORD_MIN_INTERVAL:
            return
        if self.rpc.set_activity(cid, self._activity(c)):
            self.rpc_sent.update(key=key, ts=now, start=start)

    # ---- progress
    def _record(self, c):
        dur, pos = c["dur"], c["pos"]
        if not dur or dur <= 0:
            return
        with self.lock:
            rec = self.watched.setdefault(c["id"], {})
            rec["duration"] = dur
            rec["position"] = max(pos, rec.get("position", 0)) if not rec.get("watched") else rec.get("position", pos)
            rec["updated"] = time.time()
            if pos / dur >= THRESHOLD and not rec.get("watched"):
                rec["watched"] = True
                rec["watched_at"] = time.time()
                rec["manual"] = False
                self.version += 1
                self._save()
            elif int(pos) % 20 < POLL_SECONDS + 0.5:
                self._save()

    def _tick(self):
        self._refresh_index()
        wins = list_player_windows()
        found = None
        for w in wins:
            e = self._match(w["title"])
            if e:
                found = (e, w)
                break

        if not found:
            if self.current:
                self.current = None
                self._discord_sync()
            return

        e, w = found
        it = e["item"]
        now = time.time()
        c = self.current
        if not c or c["id"] != it["id"]:
            c = {"id": it["id"], "item": it, "title": e["title"], "kind": w["kind"],
                 "acc": 0.0, "last": now, "pos": 0.0, "dur": None, "paused": False,
                 "source": "estimate", "state": ""}
            try:
                c["poster"] = self.poster_resolver(it) if self.poster_resolver else it.get("poster")
            except Exception:
                c["poster"] = None
            self.current = c  # episode switched (or new playback)

        same_player = [x for x in wins if x["kind"] == w["kind"]]
        st = None
        if w["kind"] == "potplayer":
            st = potplayer_state(same_player)
        elif w["kind"] == "mpc":
            st = mpc_state()

        dt = now - c["last"]
        c["last"] = now
        if st:
            c["pos"], c["dur"], c["paused"] = st
            c["source"] = w["kind"] + "-api"
        else:
            c["dur"] = c["dur"] or probe_seconds(it["path"])
            c["acc"] += min(dt, POLL_SECONDS * 3)
            c["pos"] = c["acc"]
            c["paused"] = False
            c["source"] = "estimate"
        c["state"] = "paused" if c["paused"] else "playing"
        self._record(c)
        self._discord_sync()

    def _loop(self):
        while True:
            try:
                self._tick()
            except Exception:
                pass
            time.sleep(POLL_SECONDS)

    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()
