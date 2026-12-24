#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["imageio-ffmpeg", "yt-dlp"]
# ///
"""LAN SyncPlay — Synchronized multi-device audio playback over a local network.

Zero external dependencies (Python standard library; optional imageio-ffmpeg via uv).
Usage:  python3 syncplay.py [--port 8765] [--dir /path/to/music]
Host opens the ?host=... URL to load music and control playback; other devices scan
the QR code or open the guest URL and tap "Join Sync".
How it works: Epoch-aligned NTP clock sync + scheduled Web Audio start + drift control.
"""
import argparse
import atexit
import json
import mimetypes
import os
import queue
import secrets
import shutil
import subprocess
import socket
import tempfile
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

def _host_token():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".syncplay-token")
    try:
        tok = open(path).read().strip()
        if len(tok) >= 12:
            return tok
    except Exception:
        pass
    tok = secrets.token_urlsafe(12)
    try:
        open(path, "w").write(tok)
    except Exception:
        pass
    return tok


HOST_TOKEN = _host_token()
SERVER_ID = secrets.token_hex(6)
PAGE_VER = "v15"
_EPOCH_ORIGIN_MS = time.time() * 1000.0
_MONO_ORIGIN = time.monotonic()
START_DELAY_MS = 1500  # Scheduled start delay so all devices prepare together
AUDIO_EXTS = (".m4a", ".mp3", ".flac", ".wav", ".aac", ".ogg", ".opus", ".aiff", ".aif", ".alac", ".webm", ".wma")
CONVERT_EXTS = (".m4a", ".mp3", ".flac", ".aac", ".ogg", ".opus", ".aiff", ".aif", ".alac", ".webm", ".wma")
CACHE_DIR = tempfile.mkdtemp(prefix="syncplay-cache-")
MAX_SCAN_FILES = 500
MAX_CACHE_FILES = 6

state_lock = threading.Lock()
playlist = []               # list of track dicts
current_index = -1
next_index = -1
play_mode = "repeat_all"    # repeat_all | repeat_one | shuffle | list
music_dir = ""
transcode_events = {}       # version -> threading.Event
state = {
    "track": None,          # {id, name, size, version, duration}
    "next_track": None,     # {id, name, size, version, duration}
    "playlist": [],         # [{id, name, size, version, duration}, ...]
    "current_index": -1,
    "play_mode": play_mode,
    "music_dir": "",
    "default_music_dir": os.path.expanduser("~/Music"),
    "volume": 100,          # 0..100
    "muted": False,
    "status": "paused",     # playing | paused
    "position": 0.0,        # position (sec) at start_server_ms
    "start_server_ms": None,
    "seq": 0,
}
sse_clients = []            # list of queues
ready_clients = {}          # client_id -> {version, ts, ...}
sse_lock = threading.Lock()


def _cleanup_all_files():
    with state_lock:
        uploaded = [t.get("source_path") for t in playlist if t.get("is_uploaded")]
    for p in uploaded:
        _remove_file_safe(p)
    shutil.rmtree(CACHE_DIR, ignore_errors=True)


atexit.register(_cleanup_all_files)


def _public_track(t):
    if not t:
        return None
    return {
        "id": t["id"],
        "name": t["name"],
        "size": t["size"],
        "version": t["version"],
        "duration": t.get("duration"),
    }


def _pick_next_index_locked():
    n = len(playlist)
    if n == 0 or current_index < 0 or current_index >= n:
        return -1
    if play_mode == "repeat_one":
        return current_index
    if play_mode == "list":
        return current_index + 1 if current_index + 1 < n else -1
    if play_mode == "shuffle":
        if n == 1:
            return 0
        choices = [i for i in range(n) if i != current_index]
        return secrets.choice(choices)
    # repeat_all
    return (current_index + 1) % n


def _sync_playlist_state_locked(recompute_next=True):
    global current_index, next_index
    n = len(playlist)
    if n == 0:
        current_index = -1
        next_index = -1
        state["track"] = None
        state["next_track"] = None
    else:
        if current_index < 0 or current_index >= n:
            current_index = 0
        state["track"] = _public_track(playlist[current_index])
        if recompute_next or next_index < 0 or next_index >= n or (play_mode == "shuffle" and n > 1 and next_index == current_index):
            next_index = _pick_next_index_locked()
        state["next_track"] = _public_track(playlist[next_index]) if 0 <= next_index < n else None
    state["playlist"] = [_public_track(t) for t in playlist]
    state["current_index"] = current_index
    state["play_mode"] = play_mode
    state["music_dir"] = music_dir


def _item_files_to_remove(item):
    out = []
    if item.get("is_uploaded") and item.get("source_path"):
        out.append(item["source_path"])
    if item.get("path") and item["path"] != item.get("source_path"):
        out.append(item["path"])
    return out


def _remove_file_safe(path):
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass


def get_audio_duration(path):
    try:
        with wave.open(path, "rb") as wf:
            fr = wf.getframerate()
            if fr > 0:
                return round(wf.getnframes() / float(fr), 3)
    except Exception:
        pass
    return None


def ffmpeg_exe():
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return shutil.which("ffmpeg")


def now_ms():
    return round(_EPOCH_ORIGIN_MS + (time.monotonic() - _MONO_ORIGIN) * 1000.0, 3)


def _ready_count_locked():
    cur_ms = now_ms()
    stale = [cid for cid, r in ready_clients.items() if cur_ms - r["ts"] >= 12000]
    for cid in stale:
        del ready_clients[cid]
    if not state["track"]:
        return 0
    ver = state["track"]["version"]
    return sum(1 for r in ready_clients.values() if r["version"] == ver)


def public_state():
    with state_lock:
        return {
            "server_id": SERVER_ID,
            "page_ver": PAGE_VER,
            "track": state["track"],
            "next_track": state["next_track"],
            "playlist": state["playlist"],
            "current_index": state["current_index"],
            "play_mode": state["play_mode"],
            "music_dir": state["music_dir"],
            "default_music_dir": state["default_music_dir"],
            "volume": state["volume"],
            "muted": state["muted"],
            "status": state["status"],
            "position": state["position"],
            "start_server_ms": state["start_server_ms"],
            "seq": state["seq"],
            "server_ms": now_ms(),
            "clients": len(sse_clients),
            "ready": _ready_count_locked(),
        }


# ---------- Pure-stdlib offline QR Code SVG generator (Versions 1-4, ECC-L, Byte mode) ----------
_QR_GF_EXP = [0] * 512
_QR_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _QR_GF_EXP[_i] = _x
    _QR_GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _QR_GF_EXP[_i] = _QR_GF_EXP[_i - 255]


def _qr_rs_ec(data_bytes, ec_len):
    gen = [1]
    for i in range(ec_len):
        nxt = [0] * (len(gen) + 1)
        f = _QR_GF_EXP[i]
        for j, g in enumerate(gen):
            nxt[j] ^= g
            nxt[j + 1] ^= _QR_GF_EXP[_QR_GF_LOG[g] + _QR_GF_LOG[f]] if g else 0
        gen = nxt
    msg = list(data_bytes) + [0] * ec_len
    for i in range(len(data_bytes)):
        coef = msg[i]
        if coef:
            lc = _QR_GF_LOG[coef]
            for j in range(1, len(gen)):
                msg[i + j] ^= _QR_GF_EXP[lc + _QR_GF_LOG[gen[j]]]
    return msg[len(data_bytes):]


def _qr_matrix(text):
    raw = text.encode("utf-8")
    specs = (
        (1, 21, 19, 7, ()),
        (2, 25, 34, 10, (18,)),
        (3, 29, 55, 15, (22,)),
        (4, 33, 80, 20, (26,)),
    )
    chosen = None
    for sp in specs:
        if len(raw) <= sp[2] - 2:
            chosen = sp
            break
    if not chosen:
        return None
    ver, n, data_cw, ec_cw, aligns = chosen
    bits = [0, 1, 0, 0] + [(len(raw) >> b) & 1 for b in range(7, -1, -1)]
    for ch in raw:
        for b in range(7, -1, -1):
            bits.append((ch >> b) & 1)
    max_bits = data_cw * 8
    bits.extend([0] * min(4, max_bits - len(bits)))
    while len(bits) % 8:
        bits.append(0)
    codewords = [sum(bits[i + b] << (7 - b) for b in range(8)) for i in range(0, len(bits), 8)]
    pad = (0xEC, 0x11)
    pi = 0
    while len(codewords) < data_cw:
        codewords.append(pad[pi])
        pi ^= 1
    full_cw = codewords + _qr_rs_ec(codewords, ec_cw)
    all_bits = [(cw >> b) & 1 for cw in full_cw for b in range(7, -1, -1)]

    base = [[0] * n for _ in range(n)]
    res = [[False] * n for _ in range(n)]

    def put_finder(r0, c0):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = r0 + dr, c0 + dc
                if 0 <= r < n and 0 <= c < n:
                    res[r][c] = True
                    dark = (0 <= dr <= 6 and 0 <= dc <= 6) and (
                        dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4)
                    )
                    base[r][c] = 1 if dark else 0

    put_finder(0, 0)
    put_finder(0, n - 7)
    put_finder(n - 7, 0)
    for ac in aligns:
        for dr in range(-2, 3):
            for dc in range(-2, 3):
                r, c = ac + dr, ac + dc
                res[r][c] = True
                base[r][c] = 1 if (abs(dr) == 2 or abs(dc) == 2 or (dr == 0 and dc == 0)) else 0
    for i in range(8, n - 8):
        res[6][i] = res[i][6] = True
        base[6][i] = base[i][6] = 1 - (i & 1)
    res[4 * ver + 9][8] = True
    base[4 * ver + 9][8] = 1
    for i in range(9):
        if i != 6:
            res[8][i] = res[i][8] = True
    for i in range(n - 8, n):
        res[8][i] = True
    for i in range(n - 7, n):
        res[i][8] = True

    idx = 0
    up = True
    col = n - 1
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(n - 1, -1, -1) if up else range(n)
        for r in rows:
            for c in (col, col - 1):
                if not res[r][c]:
                    base[r][c] = all_bits[idx] if idx < len(all_bits) else 0
                    idx += 1
        up = not up
        col -= 2

    masks = (
        lambda r, c: (r + c) % 2 == 0,
        lambda r, c: r % 2 == 0,
        lambda r, c: c % 3 == 0,
        lambda r, c: (r + c) % 3 == 0,
        lambda r, c: ((r // 2) + (c // 3)) % 2 == 0,
        lambda r, c: (r * c) % 2 + (r * c) % 3 == 0,
        lambda r, c: ((r * c) % 2 + (r * c) % 3) % 2 == 0,
        lambda r, c: ((r + c) % 2 + (r * c) % 3) % 2 == 0,
    )

    def penalty(m):
        score = 0
        for r in range(n):
            run = 1
            for c in range(1, n):
                if m[r][c] == m[r][c - 1]:
                    run += 1
                else:
                    if run >= 5:
                        score += run - 2
                    run = 1
            if run >= 5:
                score += run - 2
        for c in range(n):
            run = 1
            for r in range(1, n):
                if m[r][c] == m[r - 1][c]:
                    run += 1
                else:
                    if run >= 5:
                        score += run - 2
                    run = 1
            if run >= 5:
                score += run - 2
        for r in range(n - 1):
            for c in range(n - 1):
                if m[r][c] == m[r][c + 1] == m[r + 1][c] == m[r + 1][c + 1]:
                    score += 3
        p1, p2 = (1, 0, 1, 1, 1, 0, 1, 0, 0, 0, 0), (0, 0, 0, 0, 1, 0, 1, 1, 1, 0, 1)
        for r in range(n):
            row = tuple(m[r])
            for c in range(n - 10):
                sl = row[c:c + 11]
                if sl == p1 or sl == p2:
                    score += 40
        for c in range(n):
            colv = tuple(m[r][c] for r in range(n))
            for r in range(n - 10):
                sl = colv[r:r + 11]
                if sl == p1 or sl == p2:
                    score += 40
        dark = sum(sum(r) for r in m)
        score += abs((dark * 100 // (n * n)) - 50) // 5 * 10
        return score

    best_m, best_s = None, 10**9
    for mi, fn in enumerate(masks):
        m = [[base[r][c] ^ (1 if (not res[r][c] and fn(r, c)) else 0) for c in range(n)] for r in range(n)]
        fmt_d = (0b01 << 3) | mi
        rem = fmt_d << 10
        for b in range(14, 9, -1):
            if rem & (1 << b):
                rem ^= 0x537 << (b - 10)
        fmt_bits = ((fmt_d << 10) | rem) ^ 0x5412
        fb = [(fmt_bits >> b) & 1 for b in range(14, -1, -1)]
        tl_c = ((8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8), (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8))
        for k, (r, c) in enumerate(tl_c):
            m[r][c] = fb[k]
        for k in range(7):
            m[n - 1 - k][8] = fb[k]
        for k in range(8):
            m[8][n - 8 + k] = fb[7 + k]
        s = penalty(m)
        if s < best_s:
            best_s, best_m = s, m
    return best_m


def qr_svg(text):
    m = _qr_matrix(text)
    if not m:
        return ""
    n = len(m)
    rects = "".join(f'<rect x="{c + 2}" y="{r + 2}" width="1" height="1"/>' for r in range(n) for c in range(n) if m[r][c])
    vb = n + 4
    return f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {vb} {vb}" shape-rendering="crispEdges"><rect width="{vb}" height="{vb}" fill="#fff"/><g fill="#111">{rects}</g></svg>'


def _trim_cache_locked():
    cached = [
        (i, t) for i, t in enumerate(playlist)
        if t.get("path") and t.get("path") != t.get("source_path") and not t.get("is_uploaded")
    ]
    if len(cached) <= MAX_CACHE_FILES:
        return []
    to_remove = []
    for i, t in cached:
        if len(cached) - len(to_remove) <= MAX_CACHE_FILES:
            break
        if i in (current_index, next_index):
            continue
        to_remove.append(t["path"])
        t["path"] = None
        t["needs_transcode"] = True
    return to_remove


def _yt_dlp_mod():
    try:
        import yt_dlp
        return yt_dlp
    except Exception:
        return None


def _ensure_track_ready(ver):
    with state_lock:
        item = next((t for t in playlist if t["version"] == ver), None)
        if not item:
            return None, None
        if item.get("path") and os.path.exists(item["path"]):
            return item["path"], item["mime"]
        if ver in transcode_events:
            ev = transcode_events[ver]
            leader = False
        else:
            ev = threading.Event()
            transcode_events[ver] = ev
            leader = True
        src_path = item.get("source_path")
        yt_url = item.get("yt_url")
        need_tc = item.get("needs_transcode")
        orig_mime = item["mime"]

    if not leader:
        ev.wait(timeout=180)
        with state_lock:
            item = next((t for t in playlist if t["version"] == ver), None)
            if item and item.get("path") and os.path.exists(item["path"]):
                return item["path"], item["mime"]
        return None, None

    out_path = src_path
    out_mime = orig_mime
    out_size = os.path.getsize(src_path) if (src_path and os.path.exists(src_path)) else 0
    out_dur = get_audio_duration(src_path) if (src_path and not need_tc) else None
    ff = ffmpeg_exe()
    tmp_yt_raw = None

    if yt_url:
        yt_dlp = _yt_dlp_mod()
        if yt_dlp:
            out_tmpl = os.path.join(CACHE_DIR, f"{ver}.raw.%(ext)s")
            opts = {
                "format": "bestaudio/best",
                "outtmpl": out_tmpl,
                "noplaylist": True,
                "quiet": True,
                "no_warnings": True,
                "nocheckcertificate": True,
            }
            if ff:
                opts["ffmpeg_location"] = os.path.dirname(ff)
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(yt_url, download=True)
                    if info:
                        cand = ydl.prepare_filename(info)
                        if os.path.exists(cand):
                            tmp_yt_raw = cand
                        else:
                            prefix = f"{ver}.raw."
                            for fn in os.listdir(CACHE_DIR):
                                if fn.startswith(prefix):
                                    tmp_yt_raw = os.path.join(CACHE_DIR, fn)
                                    break
                        if tmp_yt_raw and os.path.exists(tmp_yt_raw):
                            src_path = tmp_yt_raw
                            out_path = tmp_yt_raw
                            out_mime = mimetypes.guess_type(tmp_yt_raw)[0] or "audio/mp4"
                            out_size = os.path.getsize(tmp_yt_raw)
            except Exception:
                pass

    if need_tc and ff and src_path and os.path.exists(src_path):
        wav_path = os.path.join(CACHE_DIR, f"{ver}.wav")
        try:
            r = subprocess.run(
                [ff, "-y", "-v", "error", "-i", src_path, "-vn",
                 "-ac", "2", "-c:a", "pcm_s16le", wav_path],
                timeout=180, capture_output=True)
            if r.returncode == 0 and os.path.exists(wav_path) and os.path.getsize(wav_path) > 0:
                out_path = wav_path
                out_mime = "audio/wav"
                out_size = os.path.getsize(wav_path)
                out_dur = get_audio_duration(wav_path)
                if tmp_yt_raw and tmp_yt_raw != wav_path:
                    _remove_file_safe(tmp_yt_raw)
        except Exception:
            pass

    stale_cache = []
    with state_lock:
        item = next((t for t in playlist if t["version"] == ver), None)
        if item:
            if out_path and os.path.exists(out_path):
                item["path"] = out_path
                item["mime"] = out_mime
                item["size"] = out_size
                if out_dur is not None:
                    item["duration"] = out_dur
                item["needs_transcode"] = False
            _sync_playlist_state_locked(recompute_next=False)
            stale_cache = _trim_cache_locked()
        transcode_events.pop(ver, None)
        ev.set()
    for p in stale_cache:
        _remove_file_safe(p)
    broadcast()
    return out_path, out_mime


def add_youtube(url, single_only=False, select=False, auto_play=False, position=0.0, paused=False, wait_ready=False):
    global current_index, next_index
    yt_dlp = _yt_dlp_mod()
    if not yt_dlp:
        return 0, None, "yt-dlp is not installed. Run with 'uv run syncplay.py' or install yt-dlp."
    url = (url or "").strip()
    if not url:
        return 0, None, "Please enter a YouTube URL."

    opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": "in_playlist",
        "noplaylist": bool(single_only),
        "nocheckcertificate": True,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:
        return 0, None, f"Failed to load YouTube info: {exc}"
    if not info:
        return 0, None, "Could not extract YouTube info."

    entries = []
    if info.get("_type") == "playlist" and info.get("entries") and not single_only:
        for ent in list(info["entries"])[:100]:
            if not ent:
                continue
            vid = ent.get("id")
            vurl = ent.get("url") or (f"https://www.youtube.com/watch?v={vid}" if vid else None)
            if vurl and not vurl.startswith("http") and vid:
                vurl = f"https://www.youtube.com/watch?v={vid}"
            if not vurl:
                continue
            entries.append({
                "yt_id": vid or vurl,
                "yt_url": vurl,
                "title": (ent.get("title") or vid or "YouTube Track")[:180],
                "duration": float(ent["duration"]) if ent.get("duration") else None,
            })
    else:
        vid = info.get("id")
        vurl = info.get("webpage_url") or (f"https://www.youtube.com/watch?v={vid}" if vid else url)
        entries.append({
            "yt_id": vid or vurl,
            "yt_url": vurl,
            "title": (info.get("title") or vid or "YouTube Track")[:180],
            "duration": float(info["duration"]) if info.get("duration") else None,
        })

    if not entries:
        return 0, None, "No playable YouTube tracks found."

    added_count = 0
    selected_ver = None
    with state_lock:
        first_idx = None
        for ent in entries:
            existing_idx = next((i for i, t in enumerate(playlist) if t.get("yt_id") == ent["yt_id"]), -1)
            if existing_idx >= 0:
                if first_idx is None:
                    first_idx = existing_idx
                continue
            ver = f"{SERVER_ID}-{int(time.time() * 1000)}-{secrets.token_hex(3)}"
            item = {
                "id": ver,
                "name": f"[YT] {ent['title']}",
                "size": 0,
                "version": ver,
                "duration": ent["duration"],
                "source_path": None,
                "yt_url": ent["yt_url"],
                "yt_id": ent["yt_id"],
                "is_uploaded": False,
                "path": None,
                "mime": "audio/wav",
                "needs_transcode": True,
            }
            playlist.append(item)
            added_count += 1
            if first_idx is None:
                first_idx = len(playlist) - 1

        was_empty = (current_index < 0)
        if select or was_empty:
            current_index = first_idx if first_idx is not None else 0
            next_index = -1
            _sync_playlist_state_locked(recompute_next=True)
            selected_ver = playlist[current_index]["version"]
            if not wait_ready:
                state["position"] = max(0.0, float(position or 0.0))
                if auto_play and not paused:
                    state["status"] = "playing"
                    state["start_server_ms"] = now_ms() + START_DELAY_MS
                else:
                    state["status"] = "paused"
                    state["start_server_ms"] = None
                state["seq"] += 1
        else:
            _sync_playlist_state_locked(recompute_next=(play_mode != "shuffle" or next_index < 0))
            if first_idx is not None:
                selected_ver = playlist[first_idx]["version"]

    if wait_ready and selected_ver:
        ready_path, _ = _ensure_track_ready(selected_ver)
        if not ready_path or not os.path.exists(ready_path):
            return added_count, selected_ver, "Failed to download YouTube audio."
        with state_lock:
            state["position"] = max(0.0, float(position or 0.0))
            if auto_play and not paused:
                state["status"] = "playing"
                state["start_server_ms"] = now_ms() + 1200
            else:
                state["status"] = "paused"
                state["start_server_ms"] = None
            state["seq"] += 1

    broadcast()
    _prewarm_current_and_next()
    return added_count, selected_ver, None


def _prewarm_current_and_next():
    with state_lock:
        targets = []
        if 0 <= current_index < len(playlist):
            targets.append(playlist[current_index]["version"])
        if 0 <= next_index < len(playlist) and next_index != current_index:
            targets.append(playlist[next_index]["version"])
    if not targets:
        return

    def _run():
        for v in targets:
            _ensure_track_ready(v)

    threading.Thread(target=_run, daemon=True).start()


def scan_folder(folder, recursive=True, append=False):
    global current_index, next_index, music_dir
    folder = os.path.abspath(os.path.expanduser(folder.strip().strip('"')))
    if not os.path.isdir(folder):
        return 0, f"Folder not found: {folder}"
    found = []
    if recursive:
        for root, dirs, files in os.walk(folder):
            dirs.sort()
            for fn in sorted(files):
                if os.path.splitext(fn)[1].lower() in AUDIO_EXTS:
                    found.append(os.path.join(root, fn))
                    if len(found) >= MAX_SCAN_FILES:
                        break
            if len(found) >= MAX_SCAN_FILES:
                break
    else:
        for entry in sorted(os.scandir(folder), key=lambda e: e.name.lower()):
            if entry.is_file() and os.path.splitext(entry.name)[1].lower() in AUDIO_EXTS:
                found.append(entry.path)
                if len(found) >= MAX_SCAN_FILES:
                    break
    if not found:
        return 0, f"No supported audio files found in: {folder}"

    ff = ffmpeg_exe()
    new_items = []
    for p in found:
        rel = os.path.relpath(p, folder)
        ext = os.path.splitext(p)[1].lower()
        need_tc = bool(ext in CONVERT_EXTS and ff)
        dur = None if need_tc else get_audio_duration(p)
        ver = f"{SERVER_ID}-{int(time.time() * 1000)}-{secrets.token_hex(3)}"
        disp = os.path.splitext(rel)[0] + ".wav" if need_tc else rel
        mime = "audio/wav" if need_tc else (mimetypes.guess_type(p)[0] or "application/octet-stream")
        new_items.append({
            "id": ver,
            "name": disp.replace("\\", " / "),
            "size": os.path.getsize(p),
            "version": ver,
            "duration": dur,
            "source_path": p,
            "is_uploaded": False,
            "path": None if need_tc else p,
            "mime": mime,
            "needs_transcode": need_tc,
        })

    to_delete = []
    with state_lock:
        music_dir = folder
        if not append:
            for old in playlist:
                to_delete.extend(_item_files_to_remove(old))
            playlist.clear()
            current_index = -1
            next_index = -1
            state["status"] = "paused"
            state["position"] = 0.0
            state["start_server_ms"] = None
        was_empty = (current_index < 0 or not playlist)
        playlist.extend(new_items)
        if was_empty:
            current_index = 0
            next_index = -1
            state["seq"] += 1
            _sync_playlist_state_locked(recompute_next=True)
        else:
            _sync_playlist_state_locked(recompute_next=(play_mode != "shuffle" or next_index < 0))
    for fp in to_delete:
        _remove_file_safe(fp)
    broadcast()
    _prewarm_current_and_next()
    return len(new_items), None


def broadcast():
    payload = "data: " + json.dumps(public_state()) + "\n\n"
    with sse_lock:
        for q in list(sse_clients):
            try:
                q.put_nowait(payload)
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(payload)
                except queue.Full:
                    pass


def current_position_locked():
    if state["status"] == "playing" and state["start_server_ms"]:
        pos = max(0.0, state["position"] + (now_ms() - state["start_server_ms"]) / 1000.0)
        dur = state["track"].get("duration") if state["track"] else None
        if dur:
            return min(pos, dur)
        return pos
    return state["position"]


def _advance_locked(direction=1, auto=False, force_play=None):
    global current_index, next_index
    n = len(playlist)
    if n == 0:
        state["status"] = "paused"
        state["position"] = 0.0
        state["start_server_ms"] = None
        _sync_playlist_state_locked()
        state["seq"] += 1
        return True
    was_playing = (state["status"] == "playing")
    should_play = was_playing if force_play is None else bool(force_play)

    if auto and play_mode == "repeat_one":
        target = current_index
    elif direction > 0 and play_mode == "shuffle" and n > 1 and 0 <= next_index < n and next_index != current_index:
        target = next_index
    elif direction > 0:
        if current_index + 1 >= n:
            if auto and play_mode == "list":
                dur = state["track"].get("duration") if state["track"] else None
                state["position"] = dur or current_position_locked()
                state["status"] = "paused"
                state["start_server_ms"] = None
                state["seq"] += 1
                return True
            target = 0
        else:
            target = current_index + 1
    else:
        if play_mode == "shuffle" and n > 1:
            choices = [i for i in range(n) if i != current_index]
            target = secrets.choice(choices)
        else:
            target = (current_index - 1) % n

    current_index = target
    next_index = -1
    _sync_playlist_state_locked(recompute_next=True)
    state["position"] = 0.0
    if should_play:
        state["status"] = "playing"
        state["start_server_ms"] = now_ms() + 1000
    else:
        state["status"] = "paused"
        state["start_server_ms"] = None
    state["seq"] += 1
    return True


def _auto_advance_worker():
    while True:
        time.sleep(0.25)
        advanced = False
        with state_lock:
            if state["status"] == "playing" and state["track"] and state["start_server_ms"]:
                dur = state["track"].get("duration")
                if dur and dur > 0:
                    raw_pos = state["position"] + (now_ms() - state["start_server_ms"]) / 1000.0
                    if raw_pos >= dur + 0.2:
                        advanced = _advance_locked(direction=1, auto=True)
        if advanced:
            broadcast()
            _prewarm_current_and_next()


threading.Thread(target=_auto_advance_worker, daemon=True).start()


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>LAN SyncPlay</title>
<link rel="icon" href="data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 100 100%22><text y=%22.9em%22 font-size=%2290%22>🎵</text></svg>">
<style>
:root{color-scheme:dark}*{box-sizing:border-box}
body{margin:0;font-family:system-ui,-apple-system,"PingFang HK","Microsoft JhengHei",sans-serif;
background:#101014;color:#f2efe9;display:flex;justify-content:center;padding:20px}
main{width:min(640px,100%)}
h1{font-size:28px;margin:8px 0 2px}.sub{color:#a49f93;margin:0 0 18px;font-size:14px}
.card{background:#1a1a20;border:1px solid #2c2c34;border-radius:16px;padding:18px;margin:14px 0}
#trackName{font-size:20px;font-weight:700;word-break:break-all}
.meta{color:#a49f93;font-size:13px;margin-top:4px}
button{background:#ffd23f;color:#17191f;border:0;border-radius:999px;padding:12px 22px;
font-size:16px;font-weight:800;cursor:pointer;margin:6px 6px 6px 0}
button.secondary{background:#2c2c34;color:#f2efe9}
button:disabled{opacity:.4;cursor:default}
button.mini{padding:6px 12px;font-size:13px;margin:4px 4px 4px 0}
input[type=range]{width:100%;accent-color:#ffd23f}
input[type=text]{background:#101014;color:#f2efe9;border:1px solid #353540;border-radius:8px;padding:8px 10px;font-size:13px;width:100%}
.row{display:flex;align-items:center;gap:10px}.grow{flex:1}
#joinBtn{width:100%;padding:16px;font-size:18px}
.ok{color:#7ee787}.warn{color:#ffb86b}.bad{color:#ff7b72}
code{background:#26262e;padding:2px 7px;border-radius:6px;word-break:break-all}
.small{font-size:13px;color:#a49f93;line-height:1.7}
hr.sep{border:0;border-top:1px solid #2c2c34;margin:10px 0}
.pl-list{display:flex;flex-direction:column;gap:6px;max-height:260px;overflow-y:auto}
.pl-item{display:flex;align-items:center;gap:8px;padding:8px 10px;border-radius:10px;background:#22222a;border:1px solid transparent}
.pl-item.active{border-color:#ffd23f;background:#29261d;color:#f2efe9}
.pl-title{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-weight:600}
.pl-item.clickable .pl-title{cursor:pointer}
.pl-item button.mini{margin:0;padding:4px 8px;font-size:12px}
#qrWrap{display:flex;align-items:center;gap:14px;margin-top:8px;flex-wrap:wrap}
#qrImg{width:128px;height:128px;border-radius:10px;background:#fff;padding:4px}
</style></head><body><main>
<div class="row" style="align-items:flex-start">
  <div class="grow">
    <h1>🎵 LAN SyncPlay</h1>
    <p class="sub" data-i18n="subtitle">Same Wi-Fi · Multi-Device · Folder + YouTube + Volume Sync · v15</p>
  </div>
  <button class="secondary mini" id="langBtn" style="margin-top:10px">繁中</button>
</div>

<div class="card">
  <div id="trackName" data-i18n="noTrack">No track loaded</div>
  <div class="meta" id="trackMeta" data-i18n="waitHostUpload">Waiting for host to load music…</div>
  <div class="row" style="margin-top:14px">
    <span id="cur">0:00</span>
    <input class="grow" type="range" id="seek" min="0" max="100" value="0" step="0.1" disabled>
    <span id="dur">0:00</span>
  </div>
  <div class="row" style="margin-top:10px">
    <button class="secondary mini" id="muteBtn" disabled style="margin:0">🔊</button>
    <span style="font-size:13px;color:#a49f93" data-i18n="syncVolLabel">Sync Volume</span>
    <input class="grow" type="range" id="volSlider" min="0" max="100" step="1" value="100" disabled>
    <span id="volVal" style="min-width:44px;text-align:right;font-size:13px">100%</span>
  </div>
  <div id="hostControls" style="display:none;margin-top:8px">
    <div>
      <button id="prevBtn" class="secondary" data-i18n="prevBtn">⏮ Prev</button>
      <button id="playBtn" data-i18n="playBtn">▶ Play</button>
      <button id="pauseBtn" class="secondary" data-i18n="pauseBtn">⏸ Pause</button>
      <button id="nextBtn" class="secondary" data-i18n="nextBtn">⏭ Next</button>
    </div>
    <div>
      <button id="restartBtn" class="secondary mini" data-i18n="restartBtn">↺ Restart</button>
      <button id="resyncBtn" class="secondary mini" data-i18n="resyncBtn">⟳ Re-sync All</button>
      <button id="modeBtn" class="secondary mini">🔁 Repeat All</button>
    </div>
    <hr class="sep">
    <div class="small" style="color:#f2efe9;font-weight:700" data-i18n="folderHeader">📁 Local Music Folder (No manual upload)</div>
    <div class="row" style="margin-top:6px">
      <input class="grow" type="text" id="dirInput" placeholder="Enter or pick a music folder, e.g. D:\Music">
      <button class="secondary mini" id="pickDirBtn" style="margin:0" data-i18n="pickBtn">📂 Browse</button>
      <button class="mini" id="scanDirBtn" style="margin:0" data-i18n="scanBtn">Load</button>
    </div>
    <div class="row" style="margin-top:6px;flex-wrap:wrap;gap:12px">
      <button class="secondary mini" id="musicQuickBtn" style="margin:0" data-i18n="musicQuickBtn">🏠 System Music</button>
      <label class="small"><input type="checkbox" id="recursiveChk" checked> <span data-i18n="recursiveLbl">Include subfolders</span></label>
      <label class="small"><input type="checkbox" id="appendChk"> <span data-i18n="appendLbl">Append to playlist</span></label>
    </div>
    <div class="meta" id="scanMeta" data-i18n="scanTip">Tip: You can also drag &amp; drop a music folder onto start-uv-windows.bat</div>
    <hr class="sep">
    <div class="small" style="color:#f2efe9;font-weight:700" data-i18n="ytHeader">▶ YouTube Video / Playlist</div>
    <div class="row" style="margin-top:6px">
      <input class="grow" type="text" id="ytInput" placeholder="Paste YouTube video or playlist URL…">
      <button class="mini" id="ytAddBtn" style="margin:0" data-i18n="ytAddBtn">Add</button>
    </div>
    <div class="meta" id="ytMeta" data-i18n="ytTip">Or install the Chrome/Edge extension in extension/ for automatic YouTube sync</div>
    <div style="margin-top:10px">
      <input type="file" id="file" accept="audio/*,.mp3,.m4a,.aac,.ogg,.opus,.wav,.flac" multiple>
      <div class="meta" id="uploadMeta" data-i18n="uploadTip">Or select multiple audio files from browser to add to playlist</div>
    </div>
  </div>
  <button id="joinBtn" data-i18n="joinBtn">Join Sync</button>
  <div class="meta" id="joinState" data-i18n="joinHint">Each device must tap "Join Sync" once (browser audio autoplay policy)</div>
</div>

<div class="card small" id="playlistCard">
  <div class="row" style="margin-bottom:8px">
    <b style="color:#f2efe9;font-size:15px"><span data-i18n="playlistTitle">Playlist</span> (<span id="plCount">0</span>)</b>
    <span class="grow" id="plModeText" style="text-align:right">🔁 Repeat All</span>
    <button class="secondary mini" id="clearPlBtn" style="display:none;margin:0" data-i18n="clearBtn">Clear</button>
  </div>
  <div id="playlistItems" class="pl-list"><div class="meta" data-i18n="plEmpty">No tracks yet — waiting for host…</div></div>
</div>

<div class="card small">
  <div><span data-i18n="lblClients">Connected devices</span>: <b id="clients">–</b></div>
  <div><span data-i18n="lblReady">Synced ready</span>: <b id="ready">–</b></div>
  <div><span data-i18n="lblOffset">Clock offset</span>: <b id="offset">Measuring…</b></div>
  <div><span data-i18n="lblRtt">Network RTT</span>: <b id="rtt">–</b></div>
  <div><span data-i18n="lblSyncState">Sync status</span>: <b id="syncState">Not joined</b></div>
  <div><span data-i18n="lblSyncErr">Sync error</span>: <b id="syncErr">–</b></div>
  <div><span data-i18n="lblEngine">Audio engine</span>: <b id="engineInfo">–</b></div>
  <div><span data-i18n="lblOutLat">Output latency compensation</span>: <b id="outLat">–</b></div>
  <hr class="sep">
  <div><span data-i18n="lblUserOffset">Per-device latency trim (Bluetooth / speaker diff)</span>: <b id="userOffsetVal">0 ms</b></div>
  <div class="row" style="margin-top:6px">
    <span style="font-size:12px">-500</span>
    <input class="grow" type="range" id="userOffset" min="-500" max="500" step="5" value="0">
    <span style="font-size:12px">+500</span>
  </div>
  <div>
    <button class="secondary mini offsetNudge" data-d="-50">-50ms</button>
    <button class="secondary mini offsetNudge" data-d="-10">-10ms</button>
    <button class="secondary mini" id="offsetResetBtn" data-i18n="resetBtn">Reset</button>
    <button class="secondary mini offsetNudge" data-d="10">+10ms</button>
    <button class="secondary mini offsetNudge" data-d="50">+50ms</button>
  </div>
  <div data-i18n="offsetHint">Behind others (late) → positive (+); ahead of others (early) → negative (-)</div>
</div>

<div class="card small" id="devicesCard" style="display:none">
  <div style="font-weight:700;margin-bottom:6px;color:#f2efe9" data-i18n="devicesTitle">Live Device Diagnostics</div>
  <div id="devicesList" data-i18n="loadingTxt">Loading…</div>
</div>

<div class="card small" id="shareCard" style="display:none">
  <div data-i18n="shareHint">Scan QR Code or open this URL on other devices (same Wi-Fi):</div>
  <div id="qrWrap">
    <img id="qrImg" alt="Guest QR Code">
    <div class="grow">
      <div><code id="guestLink"></code></div>
      <button class="secondary mini" id="copyBtn" style="margin-top:8px" data-i18n="copyBtn">Copy Link</button>
    </div>
  </div>
</div>

<p class="small" data-i18n="footerTip">Tip: Bluetooth speakers/headphones add 50–250ms variable delay. Built-in speakers or wired headphones sync tightest, or adjust each device with the latency trim slider above.</p>
</main>
<script>
"use strict";
const PAGE_VER = "v15";
const LANG_STORAGE_KEY = "syncplay_lang";
const I18N = {
  en: {
    pageTitle: "LAN SyncPlay",
    subtitle: "Same Wi-Fi · Multi-Device · Folder + YouTube + Volume Sync · v15",
    langToggle: "繁中",
    noTrack: "No track loaded",
    waitHostUpload: "Waiting for host to load music…",
    hostChooseTracks: "Select a music folder or upload audio files to start",
    syncVolLabel: "Sync Volume",
    muted: "Muted",
    prevBtn: "⏮ Prev",
    playBtn: "▶ Play",
    playPartial: "▶ Play ({ready}/{clients})",
    waitingSync: "⏳ Syncing ({ready}/{clients})",
    pauseBtn: "⏸ Pause",
    nextBtn: "⏭ Next",
    restartBtn: "↺ Restart",
    resyncBtn: "⟳ Re-sync All",
    folderHeader: "📁 Local Music Folder (No manual upload)",
    dirPh: "Enter or pick a music folder, e.g. {def}",
    pickBtn: "📂 Browse",
    scanBtn: "Load",
    musicQuickBtn: "🏠 System Music",
    recursiveLbl: "Include subfolders",
    appendLbl: "Append to playlist",
    scanTip: "Tip: You can also drag & drop a music folder onto start-uv-windows.bat",
    ytHeader: "▶ YouTube Video / Playlist",
    ytAddBtn: "Add",
    ytTip: "Or install the Chrome/Edge extension in extension/ for automatic YouTube sync",
    ytEnterUrl: "Please paste a YouTube URL",
    ytLoading: "Loading YouTube info…",
    ytAdded: "Added {n} YouTube track(s) (downloads on demand)",
    ytExists: "Track already in playlist",
    ytFailed: "YouTube load failed",
    uploadTip: "Or select multiple audio files from browser to add to playlist",
    joinBtn: "Join Sync",
    joinedBtn: "Joined ✓ (Tap to re-align)",
    joinHint: "Each device must tap \"Join Sync\" once (browser audio policy)",
    joinedHint: "Joined — playback will sync automatically when host plays",
    playlistTitle: "Playlist",
    clearBtn: "Clear",
    plEmpty: "No tracks yet — waiting for host…",
    lblClients: "Connected devices",
    lblReady: "Synced ready",
    lblOffset: "Clock offset",
    measuring: "Measuring…",
    lblRtt: "Network RTT",
    lblSyncState: "Sync status",
    notJoined: "Not joined",
    waitingTrack: "Waiting for track",
    lblSyncErr: "Sync error",
    lblEngine: "Audio engine",
    lblOutLat: "Output latency compensation",
    lblUserOffset: "Per-device latency trim (Bluetooth / speaker diff)",
    resetBtn: "Reset",
    offsetHint: "Behind others (late) → positive (+); ahead of others (early) → negative (-)",
    devicesTitle: "Live Device Diagnostics",
    loadingTxt: "Loading…",
    noDevicesJoined: "No devices have tapped \"Join Sync\" yet",
    shareHint: "Scan QR Code or open this URL on other devices (same Wi-Fi):",
    copyBtn: "Copy Link",
    copiedBtn: "Copied ✓",
    footerTip: "Tip: Bluetooth speakers/headphones add 50–250ms variable delay. Built-in speakers or wired headphones sync tightest, or adjust each device with the latency trim slider above.",
    tapJoinToLoad: "Tap \"Join Sync\" below to sync this track from host",
    syncingTrack: "Downloading & decoding track from host…",
    engineWebAudio: "Web Audio (Precise)",
    engineMedia: "Native Audio (Fallback)",
    trackReady: "Ready · duration {dur}{extra}",
    trackReadyNative: " (Native mode)",
    decodeFailed: "Sync failed: unsupported format on this device. Start host with uv run syncplay.py (auto-transcodes via ffmpeg) and reload.",
    ctxSuspended: "Audio paused by browser — tap \"Join Sync\" again to resume",
    paused: "Paused",
    ended: "Ended",
    playingFallback: "Playing in sync (Fallback)",
    playingSync: "Playing in sync",
    enterFolder: "Please enter or browse a folder path first",
    scanning: "Scanning folder…",
    scanFailed: "Scan failed",
    scanLoaded: "Loaded {n} tracks (auto-transcoded to WAV on demand)",
    scanConnErr: "Scan request failed",
    pickOpening: "Waiting for native folder picker…",
    pickPaste: "Paste folder path directly and click Load",
    pickCanceled: "Selection canceled",
    uploading: "Uploading {i}/{tot}: {name} (auto-converting to WAV if needed)…",
    uploadFailed: "Upload failed ({status}): host link may be outdated, open latest host URL from terminal",
    uploadLost: "Upload interrupted: make sure host terminal is still running and refresh this page",
    uploadDone: "Added {n} track(s) to playlist",
    oldPageWarn: "⚠️ Outdated page ({ver}) — please refresh this device!",
    devRow: "{pos} (expected {exp}) · err {err} · RTT {rtt} · lat {lat} · trim {trim}",
    devPos: "pos",
    albumName: "LAN SyncPlay",
    modes: {
      repeat_all: "🔁 Repeat All",
      repeat_one: "🔂 Repeat One",
      shuffle: "🔀 Shuffle",
      list: "➡ Stop After Last",
    },
  },
  zh: {
    pageTitle: "LAN SyncPlay 同步聽歌",
    subtitle: "同一區域網 · 多部裝置 · 資料夾 + YouTube + 音量同步 · v15",
    langToggle: "EN",
    noTrack: "未有歌曲",
    waitHostUpload: "等主機上載或載入歌曲…",
    hostChooseTracks: "請選擇音樂資料夾或上載歌曲加入列表",
    syncVolLabel: "同步音量",
    muted: "靜音",
    prevBtn: "⏮ 上一首",
    playBtn: "▶ 播放",
    playPartial: "▶ 播放（{ready}/{clients}）",
    waitingSync: "⏳ 等同步（{ready}/{clients}）",
    pauseBtn: "⏸ 暫停",
    nextBtn: "⏭ 下一首",
    restartBtn: "↺ 由頭播",
    resyncBtn: "⟳ 重新對齊",
    folderHeader: "📁 本機音樂資料夾（免手動上載）",
    dirPh: "輸入或選擇音樂資料夾，例如 {def}",
    pickBtn: "📂 選擇",
    scanBtn: "載入",
    musicQuickBtn: "🏠 系統 Music",
    recursiveLbl: "包含子資料夾",
    appendLbl: "追加到現有列表",
    scanTip: "貼士：亦可直接將音樂資料夾拖放到 start-uv-windows.bat 啟動",
    ytHeader: "▶ YouTube 影片／播放清單",
    ytAddBtn: "加入",
    ytTip: "或安裝 extension/ 內嘅 Chrome/Edge 擴充功能，喺 YouTube 頁面自動同步播同停",
    ytEnterUrl: "請先貼上 YouTube 連結",
    ytLoading: "正在讀取 YouTube 資訊…",
    ytAdded: "已加入 {n} 首 YouTube 歌曲（播放時按需下載轉檔）",
    ytExists: "呢首歌已經喺播放列表入面",
    ytFailed: "讀取 YouTube 失敗",
    uploadTip: "或從瀏覽器手動揀多首歌加入播放列表",
    joinBtn: "加入同步",
    joinedBtn: "已加入 ✓（撳多次重新對齊）",
    joinHint: "每部裝置都要撳一次「加入同步」（瀏覽器規定，唔撳唔俾出聲）",
    joinedHint: "已加入，之後主機一播就會同步起播",
    playlistTitle: "播放列表",
    clearBtn: "清空",
    plEmpty: "暫未有歌曲，等主機加入歌曲…",
    lblClients: "連線裝置",
    lblReady: "已同步好歌曲",
    lblOffset: "時鐘偏移估計",
    measuring: "量度中…",
    lblRtt: "網絡往返 RTT",
    lblSyncState: "同步狀態",
    notJoined: "未加入",
    waitingTrack: "等待歌曲",
    lblSyncErr: "同步誤差",
    lblEngine: "播放引擎",
    lblOutLat: "裝置輸出延遲補償",
    lblUserOffset: "本機延遲微調（藍牙／唔同手機可微調）",
    resetBtn: "歸零",
    offsetHint: "呢部機慢過人（落後）→ 調正 (+)；快過人（超前）→ 調負 (-)",
    devicesTitle: "各裝置即時狀態（診斷同步用）",
    loadingTxt: "載入中…",
    noDevicesJoined: "暫時未有裝置撳「加入同步」",
    shareHint: "俾其他裝置掃 QR Code 或開呢條連結（同一 Wi-Fi）：",
    copyBtn: "複製連結",
    copiedBtn: "已複製 ✓",
    footerTip: "貼士：藍牙喇叭／耳機本身有幾十至幾百毫秒延遲而且每部唔同，想最齊請用裝置內置喇叭或有線耳機；或用上面微調滑桿拉齊。",
    tapJoinToLoad: "撳下面「加入同步」，就會由主機同步首歌落嚟",
    syncingTrack: "由主機同步歌曲中…",
    engineWebAudio: "Web Audio（精準）",
    engineMedia: "原生模式（後備）",
    trackReady: "已同步好，長度 {dur}{extra}",
    trackReadyNative: "（原生播放模式）",
    decodeFailed: "同步失敗：呢部裝置解唔到呢個格式。主機請用 uv run syncplay.py 啟動（會自動帶 ffmpeg 轉檔），再重新載入。",
    ctxSuspended: "音訊被瀏覽器暫停，請再撳「加入同步」恢復",
    paused: "已暫停",
    ended: "播完",
    playingFallback: "同步播放中（後備）",
    playingSync: "同步播放中",
    enterFolder: "請先輸入或選擇資料夾路徑",
    scanning: "正在掃描資料夾…",
    scanFailed: "掃描失敗",
    scanLoaded: "已載入 {n} 首歌曲（播放時會按需自動轉 WAV）",
    scanConnErr: "掃描連線失敗",
    pickOpening: "等待本機資料夾選擇視窗…",
    pickPaste: "請直接喺輸入框貼上資料夾路徑再撳載入",
    pickCanceled: "已取消選擇",
    uploading: "上載緊 {i}/{tot}：{name}（如有需要會自動轉 WAV）…",
    uploadFailed: "上載失敗（{status}）：主機連結可能已過期，請開終端機最新印出嘅主機連結",
    uploadLost: "上載連線中斷：主機程式可能停咗。請確認終端機仲行緊，再重新整理呢頁",
    uploadDone: "已加入 {n} 首歌曲（可再揀更多歌曲加入列表）",
    oldPageWarn: "⚠️ 舊版網頁（{ver}），請喺呢部裝置重新整理！",
    devRow: "{pos}（理論 {exp}）· 誤差 {err} · RTT {rtt} · 補償 {lat} · 微調 {trim}",
    devPos: "位置",
    albumName: "區域網同步聽歌",
    modes: {
      repeat_all: "🔁 列表循環",
      repeat_one: "🔂 單曲循環",
      shuffle: "🔀 隨機播放",
      list: "➡ 播完即停",
    },
  },
};
let curLang = "en";
try {
  const savedLang = localStorage.getItem(LANG_STORAGE_KEY);
  if (savedLang === "en" || savedLang === "zh") curLang = savedLang;
} catch (e) {}
function t(key, vars) {
  const dict = I18N[curLang] || I18N.en;
  let s = dict[key];
  if (s === undefined) s = I18N.en[key] ?? key;
  if (vars && typeof s === "string") {
    for (const k of Object.keys(vars)) s = s.replaceAll("{" + k + "}", String(vars[k]));
  }
  return s;
}
function applyStaticI18n() {
  document.documentElement.lang = curLang === "zh" ? "zh-HK" : "en";
  document.title = t("pageTitle");
  const lb = document.getElementById("langBtn");
  if (lb) lb.textContent = t("langToggle");
  document.querySelectorAll("[data-i18n]").forEach(el => {
    const k = el.getAttribute("data-i18n");
    if (k) el.textContent = t(k);
  });
}

const params = new URLSearchParams(location.search);
const hostToken = params.get("host");
const isHost = !!hostToken;
if (isHost) {
  document.getElementById("hostControls").style.display = "block";
  document.getElementById("clearPlBtn").style.display = "inline-block";
  document.getElementById("volSlider").disabled = false;
  document.getElementById("muteBtn").disabled = false;
  document.getElementById("devicesCard").style.display = "block";
  document.getElementById("shareCard").style.display = "block";
  const guestUrl = location.origin + "/";
  document.getElementById("guestLink").textContent = guestUrl;
  document.getElementById("qrImg").src = "/api/qr?text=" + encodeURIComponent(guestUrl);
}
const $ = id => document.getElementById(id);
const fmt = s => { s = Math.max(0, Math.floor(s||0)); return Math.floor(s/60) + ":" + String(s%60).padStart(2,"0"); };
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;" }[c]));
applyStaticI18n();
function deviceLabel() {
  const ua = navigator.userAgent || "";
  let os = "Device", br = "";
  if (/iPhone/i.test(ua)) os = "iPhone";
  else if (/iPad/i.test(ua)) os = "iPad";
  else if (/Android/i.test(ua)) os = "Android";
  else if (/Windows/i.test(ua)) os = "Windows";
  else if (/Macintosh|Mac OS/i.test(ua)) os = "Mac";
  if (/Edg\//i.test(ua)) br = "Edge";
  else if (/CriOS|Chrome/i.test(ua)) br = "Chrome";
  else if (/FxiOS|Firefox/i.test(ua)) br = "Firefox";
  else if (/Safari/i.test(ua)) br = "Safari";
  return (os + (br ? " " + br : "") + (isHost ? " (Host)" : "")).trim();
}

// ---------- 時鐘同步（對齊 Unix epoch 單調時鐘 + Promise 排隊 + 休眠跳變確認） ----------
const CLIENT_ORIGIN_MS = (typeof performance.timeOrigin === "number" && performance.timeOrigin > 1e12)
  ? performance.timeOrigin
  : (Date.now() - performance.now());
const clientNowMs = () => CLIENT_ORIGIN_MS + performance.now();
let clockOffset = 0;        // server_ms - clientNowMs()
let bestRtt = Infinity;
let offsetReady = false;
let clockSyncPromise = null;
let clockWarmed = false;
const sleep = ms => new Promise(r => setTimeout(r, ms));
async function probeClockBurst(rounds, gapMs, abortOnDownload) {
  const fresh = [];
  for (let i = 0; i < rounds; i++) {
    if (abortOnDownload && loadingVersion !== null) break;
    const t0 = clientNowMs();
    try {
      const r = await fetch("/api/time", {cache: "no-store"});
      const j = await r.json();
      const t1 = clientNowMs();
      const rtt = t1 - t0;
      const offset = j.server_ms - (t0 + t1) / 2;
      fresh.push({rtt, offset});
    } catch (e) { /* ignore */ }
    if (i + 1 < rounds) await sleep(gapMs);
  }
  return fresh;
}
function summarizeBurst(samples) {
  const fast = samples.filter(s => s.rtt <= 150);
  const valid = (fast.length >= 2 ? fast : samples).slice().sort((a, b) => a.rtt - b.rtt);
  const k = Math.min(4, Math.min(valid.length, Math.max(3, Math.ceil(valid.length / 3))));
  const top = valid.slice(0, k);
  const offs = top.map(s => s.offset).sort((a, b) => a - b);
  const mid = Math.floor(offs.length / 2);
  const medianOff = offs.length % 2 ? offs[mid] : (offs[mid - 1] + offs[mid]) / 2;
  return {minRtt: valid[0].rtt, offset: medianOff};
}
async function syncClock(rounds = 12, force = false) {
  if (loadingVersion !== null && !force) return;
  if (clockSyncPromise) {
    await clockSyncPromise;
    if (!force) return;
  }
  const run = (async () => {
    if (!clockWarmed) {
      try { await fetch("/api/time", {cache: "no-store"}); } catch (e) {}
      clockWarmed = true;
    }
    const fresh = await probeClockBurst(rounds, rounds > 8 ? 15 : 25, !force);
    if (!fresh.length) return;
    const {minRtt: roundMinRtt, offset: roundOffset} = summarizeBurst(fresh);
    // Wi-Fi 偶發嚴重擠塞時唔好污染正常基準
    if (offsetReady && !force && roundMinRtt > Math.max(bestRtt * 3, bestRtt + 25) && roundMinRtt > 40) {
      return;
    }
    const prevOffset = clockOffset;
    if (offsetReady && !force && Math.abs(roundOffset - clockOffset) > 25) {
      // 突然跳變 > 25ms（可能手機鎖屏休眠醒返）：即刻用 4 次短探測核實
      const confirm = await probeClockBurst(4, 15, false);
      if (!confirm.length) return;
      const conf = summarizeBurst(confirm);
      if (Math.abs(conf.offset - roundOffset) <= 20 && conf.minRtt <= Math.max(bestRtt * 4, 80)) {
        clockOffset = conf.offset;
        bestRtt = Math.min(roundMinRtt, conf.minRtt);
      } else {
        return;
      }
    } else if (!offsetReady || force) {
      clockOffset = roundOffset;
      bestRtt = roundMinRtt;
    } else {
      clockOffset = clockOffset * 0.5 + roundOffset * 0.5;
      bestRtt = Math.min(bestRtt * 1.1, roundMinRtt);
    }
    offsetReady = true;
    $("offset").textContent = clockOffset.toFixed(1) + " ms";
    $("rtt").textContent = bestRtt.toFixed(1) + " ms";
    if (joined && lastState && lastState.status === "playing" && Math.abs(clockOffset - prevOffset) > 40) {
      scheduleFromState(lastState);
    }
  })();
  clockSyncPromise = run;
  try { await run; } finally {
    if (clockSyncPromise === run) clockSyncPromise = null;
  }
}
const serverNow = () => clientNowMs() + clockOffset;

// ---------- 本機微調延遲（持久化） ----------
const OFFSET_STORAGE_KEY = "syncplay_user_offset_ms";
let userOffsetMs = 0;
try {
  const savedOffset = parseFloat(localStorage.getItem(OFFSET_STORAGE_KEY) || "0");
  if (Number.isFinite(savedOffset)) userOffsetMs = Math.max(-500, Math.min(500, savedOffset));
} catch (e) {}
function updateUserOffsetUI() {
  const el = $("userOffset"), val = $("userOffsetVal");
  if (el) el.value = String(userOffsetMs);
  if (val) val.textContent = (userOffsetMs > 0 ? "+" : "") + Math.round(userOffsetMs) + " ms";
}
updateUserOffsetUI();

// ---------- 音訊 + 多歌預載 + 音量同步 ----------
let ctx = null, buffer = null, source = null, gainNode = null;
let joined = false, loadedVersion = null, loadingVersion = null, preloadingVersion = null;
let scheduledStartCtx = 0;
let playSegments = [];  // [{ctxT, pos, rate}]
let lastState = null, lastSeq = -1, lastServerId = null, lastPlSig = "";
let scheduleGen = 0, isSeeking = false, isAdjustingVol = false, lastErrMs = null, lastHwLatMs = null;
let syncedVolume = 100, syncedMuted = false;
const bufferCache = new Map();     // version -> AudioBuffer (keep max 2)
const decodeInFlight = new Map();  // version -> Promise<{buffer, arrayBuffer}>
const clientId = Math.random().toString(36).slice(2) + Date.now().toString(36);
let engine = "buffer";           // buffer | media（解唔到時後備）
let mediaEl = null, mediaTimer = null, mediaDuration = 0, mediaStartAtMs = 0;

function linearToGain(vol, muted) {
  if (muted) return 0;
  const v = Math.max(0, Math.min(100, Number.isFinite(vol) ? vol : 100)) / 100;
  return Math.pow(v, 1.8);
}

function applyVolume(vol, muted) {
  syncedVolume = Math.max(0, Math.min(100, Number.isFinite(vol) ? vol : 100));
  syncedMuted = !!muted;
  const slider = $("volSlider"), label = $("volVal"), mBtn = $("muteBtn");
  if (slider && !isAdjustingVol) slider.value = String(Math.round(syncedVolume));
  if (label) label.textContent = syncedMuted ? t("muted") : (Math.round(syncedVolume) + "%");
  if (mBtn) mBtn.textContent = (syncedMuted || syncedVolume <= 0) ? "🔇" : "🔊";
  const g = linearToGain(syncedVolume, syncedMuted);
  if (gainNode && ctx) {
    try { gainNode.gain.setTargetAtTime(g, ctx.currentTime, 0.025); }
    catch (e) { gainNode.gain.value = g; }
  }
  if (mediaEl) {
    mediaEl.muted = syncedMuted;
    try { mediaEl.volume = linearToGain(syncedVolume, false); } catch (e) {}
  }
}

function cacheAudioBuffer(version, audioBuf) {
  if (!audioBuf) return;
  bufferCache.set(version, audioBuf);
  const keepNext = lastState && lastState.next_track ? lastState.next_track.version : null;
  if (bufferCache.size > 2) {
    for (const k of bufferCache.keys()) {
      if (bufferCache.size <= 2) break;
      if (k !== version && k !== loadedVersion && k !== keepNext) bufferCache.delete(k);
    }
    while (bufferCache.size > 2) {
      const oldest = bufferCache.keys().next().value;
      if (oldest === version) break;
      bufferCache.delete(oldest);
    }
  }
}
function reportReady() {
  if (!joined) return;
  const payload = {
    client_id: clientId,
    version: loadedVersion,
    device: deviceLabel(),
    ver: PAGE_VER,
    engine,
    ctx_state: ctx ? ctx.state : "none",
    offset_ready: offsetReady,
    offset_ms: offsetReady ? Math.round(clockOffset * 10) / 10 : null,
    rtt_ms: Number.isFinite(bestRtt) ? Math.round(bestRtt * 10) / 10 : null,
    hw_lat_ms: lastHwLatMs,
    user_offset_ms: userOffsetMs,
    err_ms: lastErrMs,
    pos: Math.round(currentPos() * 100) / 100,
    playing: !!(lastState && lastState.status === "playing" && (source || (mediaEl && !mediaEl.paused))),
  };
  fetch("/api/ready", {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify(payload)})
    .then(r => r.ok ? r.json() : null)
    .then(st => {
      if (!st) return;
      const curMode = lastState ? lastState.play_mode : null;
      if (st.seq !== lastSeq || (st.server_id && st.server_id !== lastServerId) ||
          st.volume !== syncedVolume || !!st.muted !== syncedMuted || st.play_mode !== curMode) {
        applyState(st);
      }
    }).catch(()=>{});
}
setInterval(reportReady, 2500);

// iOS 鎖屏／背景保活：設定 audioSession='playback' + 無聲循環 <audio> 錨點 + MediaSession
let keepAliveEl = null, keepAliveUrl = null, mediaSessionBound = false, lastMediaTitle = "";
function buildSilentWavUrl() {
  if (keepAliveUrl) return keepAliveUrl;
  const samples = 8000; // 1 秒 8kHz 16-bit 單聲道全靜音 WAV
  const dataBytes = samples * 2;
  const buf = new ArrayBuffer(44 + dataBytes);
  const v = new DataView(buf);
  const w = (o, s) => { for (let i = 0; i < s.length; i++) v.setUint8(o + i, s.charCodeAt(i)); };
  w(0, "RIFF"); v.setUint32(4, 36 + dataBytes, true); w(8, "WAVEfmt ");
  v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true);
  v.setUint32(24, 8000, true); v.setUint32(28, 16000, true);
  v.setUint16(32, 2, true); v.setUint16(34, 16, true);
  w(36, "data"); v.setUint32(40, dataBytes, true);
  keepAliveUrl = URL.createObjectURL(new Blob([buf], {type: "audio/wav"}));
  return keepAliveUrl;
}
function startKeepAliveSync() {
  try {
    if (navigator.audioSession && navigator.audioSession.type !== "playback") {
      navigator.audioSession.type = "playback";
    }
  } catch (e) {}
  try {
    if (!keepAliveEl) {
      keepAliveEl = new Audio(buildSilentWavUrl());
      keepAliveEl.loop = true;
      keepAliveEl.preload = "auto";
      keepAliveEl.setAttribute("playsinline", "");
    }
    keepAliveEl.muted = false;
    keepAliveEl.volume = 1;
    if (keepAliveEl.paused) keepAliveEl.play().catch(()=>{});
  } catch (e) {}
}
function updateMediaSession(st) {
  if (!("mediaSession" in navigator)) return;
  try {
    if (typeof MediaMetadata === "function") {
      const title = (st && st.track && st.track.name) ? st.track.name.replace(/\.wav$/i, "") : "LAN SyncPlay";
      if (title !== lastMediaTitle) {
        lastMediaTitle = title;
        navigator.mediaSession.metadata = new MediaMetadata({
          title,
          artist: "LAN SyncPlay",
          album: t("albumName"),
        });
      }
    }
    navigator.mediaSession.playbackState = (st && st.status === "playing") ? "playing" : "paused";
    if (!mediaSessionBound && joined) {
      mediaSessionBound = true;
      const safeSet = (act, fn) => { try { navigator.mediaSession.setActionHandler(act, fn); } catch (e) {} };
      safeSet("play", () => {
        startKeepAliveSync();
        if (isHost) control({action: "play"});
        else ensureCtx().then(() => { if (lastState) scheduleFromState(lastState); });
      });
      if (isHost) {
        safeSet("pause", () => control({action: "pause"}));
        safeSet("nexttrack", () => control({action: "next", play: true}));
        safeSet("previoustrack", () => control({action: "prev", play: true}));
      }
    }
  } catch (e) {}
}

async function ensureCtx() {
  startKeepAliveSync();
  if (!ctx) {
    ctx = new (window.AudioContext || window.webkitAudioContext)();
    gainNode = ctx.createGain();
    gainNode.gain.value = linearToGain(syncedVolume, syncedMuted);
    gainNode.connect(ctx.destination);
    ctx.onstatechange = () => {
      if (!joined) return;
      if ((ctx.state === "suspended" || ctx.state === "interrupted") && lastState && lastState.status === "playing") {
        startKeepAliveSync();
        ctx.resume().catch(()=>{});
      } else if (ctx.state === "running" && lastState && lastState.status === "playing" && !source && engine === "buffer") {
        scheduleFromState(lastState);
      }
    };
  }
  if (ctx.state !== "running") {
    try { await ctx.resume(); } catch (e) {}
  }
  applyVolume(syncedVolume, syncedMuted);
}

// 純 JS 解析標準 WAV PCM（解決部分手機/Safari 對 24-bit WAV 喺 decodeAudioData 失敗問題）
function decodeWavPcm(arrayBuffer, audioCtx) {
  if (!arrayBuffer || arrayBuffer.byteLength < 44) return null;
  const view = new DataView(arrayBuffer);
  const tag = o => String.fromCharCode(view.getUint8(o), view.getUint8(o+1), view.getUint8(o+2), view.getUint8(o+3));
  if (tag(0) !== "RIFF" || tag(8) !== "WAVE") return null;
  let fmt = null, dataOff = 0, dataSize = 0;
  let pos = 12;
  while (pos + 8 <= view.byteLength) {
    const id = tag(pos);
    const sz = view.getUint32(pos + 4, true);
    const body = pos + 8;
    if (body + sz > view.byteLength) break;
    if (id === "fmt " && sz >= 16) {
      let audioFormat = view.getUint16(body, true);
      const channels = view.getUint16(body + 2, true);
      const sampleRate = view.getUint32(body + 4, true);
      const blockAlign = view.getUint16(body + 12, true);
      const bitsPerSample = view.getUint16(body + 14, true);
      if (audioFormat === 0xFFFE && sz >= 40) {
        audioFormat = view.getUint16(body + 24, true);
      }
      fmt = {audioFormat, channels, sampleRate, blockAlign, bitsPerSample};
    } else if (id === "data") {
      dataOff = body;
      dataSize = sz;
      break;
    }
    pos = body + sz + (sz & 1);
  }
  if (!fmt || !dataOff || !fmt.channels || !fmt.sampleRate || !fmt.blockAlign) return null;
  const isPcmInt = fmt.audioFormat === 1 && (fmt.bitsPerSample === 16 || fmt.bitsPerSample === 24 || fmt.bitsPerSample === 32);
  const isFloat32 = fmt.audioFormat === 3 && fmt.bitsPerSample === 32;
  if (!isPcmInt && !isFloat32) return null;
  const frames = Math.floor(Math.min(dataSize, view.byteLength - dataOff) / fmt.blockAlign);
  if (frames <= 0) return null;
  const buf = audioCtx.createBuffer(fmt.channels, frames, fmt.sampleRate);
  const bytesPerSample = fmt.bitsPerSample >> 3;
  const chArrays = [];
  for (let c = 0; c < fmt.channels; c++) chArrays.push(buf.getChannelData(c));
  if (fmt.audioFormat === 1 && fmt.bitsPerSample === 16) {
    for (let i = 0; i < frames; i++) {
      const base = dataOff + i * fmt.blockAlign;
      for (let c = 0; c < fmt.channels; c++) {
        chArrays[c][i] = view.getInt16(base + c * 2, true) / 32768;
      }
    }
  } else if (fmt.audioFormat === 1 && fmt.bitsPerSample === 24) {
    const bytes = new Uint8Array(arrayBuffer, dataOff);
    const stride = fmt.blockAlign;
    for (let c = 0; c < fmt.channels; c++) {
      const ch = chArrays[c];
      let o = c * 3;
      for (let i = 0; i < frames; i++, o += stride) {
        let v = bytes[o] | (bytes[o + 1] << 8) | (bytes[o + 2] << 16);
        if (v & 0x800000) v |= ~0xffffff;
        ch[i] = v / 8388608;
      }
    }
  } else if (fmt.audioFormat === 1 && fmt.bitsPerSample === 32) {
    for (let i = 0; i < frames; i++) {
      const base = dataOff + i * fmt.blockAlign;
      for (let c = 0; c < fmt.channels; c++) {
        chArrays[c][i] = view.getInt32(base + c * 4, true) / 2147483648;
      }
    }
  } else if (isFloat32) {
    for (let i = 0; i < frames; i++) {
      const base = dataOff + i * fmt.blockAlign;
      for (let c = 0; c < fmt.channels; c++) {
        chArrays[c][i] = view.getFloat32(base + c * 4, true);
      }
    }
  }
  return buf;
}

function fetchAndDecode(version) {
  if (bufferCache.has(version)) {
    return Promise.resolve({decoded: bufferCache.get(version), ab: null});
  }
  if (decodeInFlight.has(version)) return decodeInFlight.get(version);
  const p = (async () => {
    const r = await fetch("/audio?v=" + encodeURIComponent(version));
    if (!r.ok) throw new Error("fetch failed");
    const ab = await r.arrayBuffer();
    await ensureCtx();
    let decoded = null;
    try {
      decoded = await ctx.decodeAudioData(ab.slice(0));
    } catch (e) {
      decoded = decodeWavPcm(ab, ctx);
    }
    if (decoded) cacheAudioBuffer(version, decoded);
    return {decoded, ab};
  })().finally(() => {
    if (decodeInFlight.get(version) === p) decodeInFlight.delete(version);
  });
  decodeInFlight.set(version, p);
  return p;
}

async function preloadTrack(version) {
  if (!joined || !version || version === loadedVersion || version === loadingVersion || version === preloadingVersion) return;
  if (bufferCache.has(version)) return;
  preloadingVersion = version;
  try {
    await fetchAndDecode(version);
  } catch (e) { /* ignore background preload failure */ }
  finally {
    if (preloadingVersion === version) preloadingVersion = null;
  }
}

async function loadTrack(version) {
  if (loadedVersion === version || loadingVersion === version) return;
  if (!joined) { $("trackMeta").textContent = t("tapJoinToLoad"); return; }
  loadingVersion = version;
  const cached = bufferCache.get(version);
  if (!cached) $("trackMeta").textContent = t("syncingTrack");
  try {
    const res = await fetchAndDecode(version);
    // Skip if host already switched away while downloading
    if (lastState && lastState.track && lastState.track.version !== version) return;
    if (res.decoded) {
      buffer = res.decoded;
      engine = "buffer";
      mediaDuration = buffer.duration;
      $("engineInfo").textContent = t("engineWebAudio");
    } else {
      // Fall back to native <audio> if decodeAudioData cannot decode this format
      engine = "media"; buffer = null;
      if (!mediaEl) { mediaEl = new Audio(); mediaEl.preload = "auto"; }
      mediaEl.src = "/audio?v=" + encodeURIComponent(version);
      await new Promise((res2, rej2) => {
        mediaEl.oncanplaythrough = res2;
        mediaEl.onloadedmetadata = () => { if (mediaEl.readyState >= 3) res2(); };
        mediaEl.onerror = rej2;
        setTimeout(res2, 8000);
      });
      mediaDuration = mediaEl.duration || 0;
      $("engineInfo").textContent = t("engineMedia");
    }
    loadedVersion = version;
    loadingVersion = null;
    applyVolume(syncedVolume, syncedMuted);
    if (!offsetReady || bestRtt > 50) {
      await sleep(150);
      await syncClock(10, true);
    }
    $("dur").textContent = fmt(mediaDuration);
    $("seek").max = mediaDuration || 100;
    $("seek").disabled = !isHost;
    $("trackMeta").textContent = t("trackReady", {
      dur: fmt(mediaDuration),
      extra: engine === "media" ? t("trackReadyNative") : "",
    });
    reportReady();
    if (lastState && lastState.track && lastState.track.version === version) {
      scheduleFromState(lastState);
    }
    if (lastState && lastState.next_track && lastState.next_track.version !== version) {
      preloadTrack(lastState.next_track.version);
    }
  } catch (e) {
    if (!lastState || !lastState.track || lastState.track.version === version) {
      $("trackMeta").innerHTML = '<span class="bad">' + esc(t("decodeFailed")) + '</span>';
    }
  } finally { if (loadingVersion === version) loadingVersion = null; }
}
function stopSource() {
  if (source) { try { source.onended = null; source.stop(); } catch(e){} source = null; }
  if (mediaTimer) { clearTimeout(mediaTimer); mediaTimer = null; }
  if (mediaEl && !mediaEl.paused) mediaEl.pause();
  playSegments = [];
  scheduledStartCtx = 0;
}

// 取得實際喇叭出聲時刻（AudioContext 時間軸）及確定性硬件延遲
function getAudioTiming() {
  if (!ctx) return {audibleCtx: 0, speakerCtx: 0, hwLat: 0};
  const hwLat = Math.max(0, Math.min(0.4, (ctx.baseLatency || 0) + (ctx.outputLatency || 0)));
  const audibleCtx = ctx.currentTime - hwLat;
  const speakerCtx = audibleCtx - userOffsetMs / 1000;
  return {audibleCtx, speakerCtx, hwLat};
}

function trackPosAt(speakerCtx) {
  if (!playSegments.length) return 0;
  let seg = playSegments[0];
  for (let i = 1; i < playSegments.length; i++) {
    if (speakerCtx >= playSegments[i].ctxT) seg = playSegments[i];
    else break;
  }
  return Math.max(0, seg.pos + (speakerCtx - seg.ctxT) * seg.rate);
}

function setBufferRate(newRate) {
  if (!source || !ctx || !playSegments.length) return;
  const last = playSegments[playSegments.length - 1];
  if (Math.abs(newRate - last.rate) < 0.0005) return;
  const tChange = Math.max(ctx.currentTime + 0.02, last.ctxT);
  const pChange = last.pos + (tChange - last.ctxT) * last.rate;
  try {
    source.playbackRate.setValueAtTime(newRate, tChange);
  } catch (e) {
    source.playbackRate.value = newRate;
  }
  if (tChange <= last.ctxT + 0.0001) {
    last.rate = newRate;
  } else {
    playSegments.push({ctxT: tChange, pos: pChange, rate: newRate});
    if (playSegments.length > 16) playSegments = playSegments.slice(-8);
  }
}

// 核心：按伺服器單調時間排程起播（補償硬件延遲 + 本機微調）
async function scheduleFromState(st) {
  if (!joined || !loadedVersion || !ctx) return;
  const myGen = ++scheduleGen;
  if (!offsetReady) {
    await syncClock(12, true);
    if (myGen !== scheduleGen || !offsetReady) return;
  }
  if (ctx.state !== "running") {
    try { await ctx.resume(); } catch (e) {}
    if (myGen !== scheduleGen) return;
    if (ctx.state !== "running") {
      stopSource();
      $("syncState").innerHTML = '<span class="warn">' + esc(t("ctxSuspended")) + '</span>';
      return;
    }
  }
  stopSource();
  if (st.status !== "playing") {
    lastErrMs = null;
    $("syncState").innerHTML = '<span class="warn">' + esc(t("paused")) + '</span>';
    $("syncErr").textContent = "–";
    return;
  }
  const nowS = serverNow();
  const timing = getAudioTiming();
  lastHwLatMs = Math.round(timing.hwLat * 1000);
  const minLeadMs = Math.max(250, Math.ceil((timing.hwLat + Math.max(0, userOffsetMs / 1000) + 0.15) * 1000));
  let startServerMs = st.start_server_ms;
  let pos = st.position;
  if (startServerMs <= nowS + minLeadMs) {
    // Late join / re-align: schedule ahead cleanly
    const rescheduleLeadMs = Math.max(600, minLeadMs + 250);
    pos = st.position + (nowS + rescheduleLeadMs - startServerMs) / 1000;
    startServerMs = nowS + rescheduleLeadMs;
  }
  if (mediaDuration && pos >= mediaDuration) {
    $("syncState").textContent = t("ended");
    return;
  }
  if (engine === "media" && mediaEl) {
    mediaEl.playbackRate = 1;
    try { mediaEl.currentTime = Math.max(0, pos); } catch(e){}
    const waitMs = Math.max(0, startServerMs - serverNow() - userOffsetMs);
    mediaStartAtMs = performance.now() + waitMs;
    mediaTimer = setTimeout(() => {
      mediaStartAtMs = performance.now();
      mediaEl.play().catch(()=>{});
    }, waitMs);
    $("syncState").innerHTML = '<span class="ok">' + esc(t("playingFallback")) + '</span>';
    return;
  }
  const delaySec = (startServerMs - nowS) / 1000;
  let ctxStart = timing.speakerCtx + delaySec;
  const minCtxStart = ctx.currentTime + 0.02;
  if (ctxStart < minCtxStart) {
    pos += (minCtxStart - ctxStart);
    ctxStart = minCtxStart;
  }
  if (mediaDuration && pos >= mediaDuration) {
    $("syncState").textContent = t("ended");
    return;
  }
  applyVolume(syncedVolume, syncedMuted);
  const thisSrc = ctx.createBufferSource();
  thisSrc.buffer = buffer;
  thisSrc.connect(gainNode);
  thisSrc.onended = () => {
    if (isHost && source === thisSrc && lastState && lastState.status === "playing" &&
        lastState.track && !lastState.track.duration) {
      control({action: "ended", version: loadedVersion});
    }
  };
  source = thisSrc;
  source.start(ctxStart, Math.max(0, pos));
  scheduledStartCtx = ctxStart;
  playSegments = [{ctxT: ctxStart, pos: Math.max(0, pos), rate: 1.0}];
  $("syncState").innerHTML = '<span class="ok">' + esc(t("playingSync")) + '</span>';
  $("outLat").textContent = lastHwLatMs + " ms";
}

function currentPos() {
  if (engine === "media" && mediaEl && lastState && lastState.status === "playing" && !mediaEl.paused) {
    return mediaEl.currentTime;
  }
  if (playSegments.length && ctx) {
    const timing = getAudioTiming();
    if (timing.speakerCtx >= scheduledStartCtx) return trackPosAt(timing.speakerCtx);
    return playSegments[0].pos;
  }
  if (lastState) {
    if (lastState.status === "playing") {
      return Math.max(0, lastState.position + (serverNow() - lastState.start_server_ms) / 1000);
    }
    return lastState.position;
  }
  return 0;
}

// 漂移修正：每秒核對「實際喇叭出聲時間」，細誤差用 playbackRate 微調並計入分段位置，大誤差先重新排程
setInterval(() => {
  if (!joined || !lastState || lastState.status !== "playing" || !offsetReady) return;
  const nowPerf = performance.now();
  const nowS = CLIENT_ORIGIN_MS + nowPerf + clockOffset;
  const expected = lastState.position + (nowS - lastState.start_server_ms) / 1000;
  if (engine === "media" && mediaEl) {
    if (mediaEl.paused || nowPerf < mediaStartAtMs + 1200) return;
    const actual = mediaEl.currentTime - userOffsetMs / 1000;
    const err = actual - expected;
    const errMs = Math.round(err * 1000);
    lastErrMs = errMs;
    $("syncErr").innerHTML = '<span class="' + (Math.abs(errMs) <= 20 ? "ok" : Math.abs(errMs) <= 60 ? "warn" : "bad") + '">' + (errMs > 0 ? "+" : "") + errMs + " ms</span>";
    if (Math.abs(err) > 0.45) {
      try {
        mediaEl.currentTime = Math.max(0, expected + userOffsetMs / 1000);
        mediaStartAtMs = nowPerf;
      } catch (e) {}
    } else if (Math.abs(err) > 0.015) {
      mediaEl.playbackRate = Math.min(1.06, Math.max(0.94, 1 - err / 2.0));
    } else {
      mediaEl.playbackRate = 1;
    }
    return;
  }
  if (!source || !playSegments.length || !ctx) return;
  const timing = getAudioTiming();
  lastHwLatMs = Math.round(timing.hwLat * 1000);
  $("outLat").textContent = lastHwLatMs + " ms";
  // 萬一舊時鐘錯誤令起播排咗去好遠未來，即刻重新排程
  if (scheduledStartCtx - timing.speakerCtx > 3.0 && (lastState.start_server_ms - nowS) < 2500) {
    scheduleFromState(lastState);
    return;
  }
  // 未正式開聲前唔做修正
  if (timing.speakerCtx < scheduledStartCtx + 0.25) return;
  const actual = trackPosAt(timing.speakerCtx);
  const err = actual - expected;  // 正 = 播快咗（超前）
  const errMs = Math.round(err * 1000);
  lastErrMs = errMs;
  $("syncErr").innerHTML = '<span class="' + (Math.abs(errMs) <= 15 ? "ok" : Math.abs(errMs) <= 50 ? "warn" : "bad") + '">' + (errMs > 0 ? "+" : "") + errMs + " ms</span>";
  if (Math.abs(err) > 0.10) {
    scheduleFromState(lastState);
  } else if (Math.abs(err) > 0.004) {
    const rate = Math.min(1.03, Math.max(0.97, 1 - err / 2.0));
    setBufferRate(rate);
  } else {
    setBufferRate(1.0);
  }
}, 1000);

// 進度顯示
setInterval(() => {
  const p = currentPos();
  $("cur").textContent = fmt(p);
  if (mediaDuration && document.activeElement !== $("seek") && !isSeeking) $("seek").value = Math.min(p, mediaDuration);
}, 250);

// ---------- Playlist + SSE State Sync ----------
const MODE_CYCLE = ["repeat_all", "repeat_one", "shuffle", "list"];
function renderPlaylist(st) {
  const pl = st.playlist || [];
  $("plCount").textContent = String(pl.length);
  const modes = (I18N[curLang] || I18N.en).modes;
  const modeLabel = modes[st.play_mode] || modes.repeat_all;
  $("plModeText").textContent = modeLabel;
  if ($("modeBtn")) $("modeBtn").textContent = modeLabel;
  const sig = curLang + "|" + st.current_index + "|" + st.play_mode + "|" + pl.map(t => t.id + ":" + (t.duration || "")).join(",");
  if (sig === lastPlSig) return;
  lastPlSig = sig;
  const box = $("playlistItems");
  if (!pl.length) {
    box.innerHTML = '<div class="meta">' + esc(t("plEmpty")) + '</div>';
    return;
  }
  box.innerHTML = pl.map((tr, idx) => {
    const active = idx === st.current_index;
    const durTxt = tr.duration ? fmt(tr.duration) : "–:––";
    const controls = isHost
      ? `<button class="secondary mini" data-act="up" data-id="${esc(tr.id)}" ${idx === 0 ? "disabled" : ""}>↑</button>` +
        `<button class="secondary mini" data-act="down" data-id="${esc(tr.id)}" ${idx === pl.length - 1 ? "disabled" : ""}>↓</button>` +
        `<button class="secondary mini" data-act="del" data-id="${esc(tr.id)}">✕</button>`
      : "";
    return `<div class="pl-item${active ? " active" : ""}${isHost ? " clickable" : ""}">` +
      `<span style="width:22px;color:#a49f93">${active ? "▶" : (idx + 1) + "."}</span>` +
      `<span class="pl-title" data-act="${isHost ? "select" : ""}" data-idx="${idx}">${esc(tr.name)}</span>` +
      `<span style="color:#a49f93">${durTxt}</span>` +
      controls + `</div>`;
  }).join("");
}

function applyState(st) {
  if (st.page_ver && st.page_ver !== PAGE_VER) {
    location.reload();
    return;
  }
  if (st.server_id && st.server_id !== lastServerId) {
    const hadServer = lastServerId !== null;
    lastServerId = st.server_id;
    if (hadServer) {
      lastSeq = -1;
      loadedVersion = null;
      bufferCache.clear();
      offsetReady = false;
      syncClock(10, true);
    }
  }
  lastState = st;
  applyVolume(st.volume, st.muted);
  renderPlaylist(st);
  updateMediaSession(st);
  $("clients").textContent = st.clients;
  $("ready").textContent = st.track ? (st.ready + " / " + st.clients) : "–";
  if (isHost) {
    const hasTrack = !!st.track;
    const plLen = (st.playlist || []).length;
    const canPlay = hasTrack && st.ready > 0;
    const allReady = hasTrack && st.clients > 0 && st.ready >= st.clients;
    $("playBtn").disabled = !canPlay;
    $("playBtn").textContent = !hasTrack ? t("playBtn")
      : allReady ? t("playBtn")
      : canPlay ? t("playPartial", {ready: st.ready, clients: st.clients})
      : t("waitingSync", {ready: st.ready, clients: st.clients});
    $("pauseBtn").disabled = !hasTrack;
    $("restartBtn").disabled = !hasTrack;
    $("resyncBtn").disabled = !hasTrack || st.status !== "playing";
    $("prevBtn").disabled = plLen === 0;
    $("nextBtn").disabled = plLen === 0;
    $("clearPlBtn").disabled = plLen === 0;
    if (st.music_dir && $("dirInput") && !$("dirInput").value) $("dirInput").value = st.music_dir;
    if (st.default_music_dir && $("dirInput")) $("dirInput").placeholder = t("dirPh", {def: st.default_music_dir});
  }
  if (st.track) {
    $("trackName").textContent = st.track.name;
    if (st.track.version !== loadedVersion) {
      stopSource();
      if (st.track.version !== loadingVersion) loadTrack(st.track.version);
    } else if (joined && st.next_track && st.next_track.version !== st.track.version) {
      preloadTrack(st.next_track.version);
    }
  } else {
    stopSource();
    loadedVersion = null;
    buffer = null;
    mediaDuration = 0;
    $("trackName").textContent = t("noTrack");
    $("trackMeta").textContent = isHost ? t("hostChooseTracks") : t("waitHostUpload");
    $("dur").textContent = "0:00";
    $("cur").textContent = "0:00";
    $("seek").value = 0;
    $("seek").disabled = true;
    $("syncState").textContent = joined ? t("waitingTrack") : t("notJoined");
    $("syncErr").textContent = "–";
  }
  if (st.seq !== lastSeq) {
    lastSeq = st.seq;
    if (joined && st.track && loadedVersion === st.track.version) scheduleFromState(st);
  }
}
const es = new EventSource("/api/events");
es.onmessage = e => applyState(JSON.parse(e.data));
fetch("/api/state").then(r => r.json()).then(applyState).catch(()=>{});

// 切換 App / 鎖屏返嚟之後即刻重校時鐘同重新對齊
document.addEventListener("visibilitychange", async () => {
  if (document.visibilityState !== "visible" || !joined) return;
  await ensureCtx();
  await syncClock(8, true);
  if (lastState && lastState.status === "playing") {
    const timing = getAudioTiming();
    const expected = lastState.position + (serverNow() - lastState.start_server_ms) / 1000;
    const err = (engine === "buffer" && playSegments.length)
      ? trackPosAt(timing.speakerCtx) - expected
      : 1;
    if (!source || Math.abs(err) > 0.05) scheduleFromState(lastState);
  }
});

// ---------- 操作 ----------
let userOffsetTimer = null;
function setUserOffset(v) {
  const prev = userOffsetMs;
  userOffsetMs = Math.max(-500, Math.min(500, Math.round(v)));
  updateUserOffsetUI();
  try { localStorage.setItem(OFFSET_STORAGE_KEY, String(userOffsetMs)); } catch (e) {}
  if (joined && lastState && lastState.status === "playing" && Math.abs(userOffsetMs - prev) > 60) {
    clearTimeout(userOffsetTimer);
    userOffsetTimer = setTimeout(() => scheduleFromState(lastState), 120);
  }
}
$("userOffset").addEventListener("input", e => setUserOffset(parseFloat(e.target.value) || 0));
$("offsetResetBtn").onclick = () => setUserOffset(0);
document.querySelectorAll(".offsetNudge").forEach(btn => {
  btn.onclick = () => setUserOffset(userOffsetMs + parseInt(btn.dataset.d, 10));
});

$("langBtn").onclick = () => {
  curLang = curLang === "en" ? "zh" : "en";
  try { localStorage.setItem(LANG_STORAGE_KEY, curLang); } catch (e) {}
  applyStaticI18n();
  if (joined) {
    $("joinBtn").textContent = t("joinedBtn");
    $("joinState").textContent = t("joinedHint");
  }
  if (loadedVersion) {
    $("engineInfo").textContent = engine === "media" ? t("engineMedia") : t("engineWebAudio");
    $("trackMeta").textContent = t("trackReady", {
      dur: fmt(mediaDuration),
      extra: engine === "media" ? t("trackReadyNative") : "",
    });
  }
  applyVolume(syncedVolume, syncedMuted);
  lastMediaTitle = "";
  if (lastState) {
    lastPlSig = "";
    applyState(lastState);
    if (joined && lastState.status === "paused") $("syncState").innerHTML = '<span class="warn">' + esc(t("paused")) + '</span>';
    else if (joined && lastState.status === "playing") $("syncState").innerHTML = '<span class="ok">' + esc(engine === "media" ? t("playingFallback") : t("playingSync")) + '</span>';
  }
};

$("joinBtn").onclick = async () => {
  startKeepAliveSync();
  await ensureCtx();
  await syncClock(12, true);
  joined = true;
  updateMediaSession(lastState);
  $("joinBtn").textContent = t("joinedBtn");
  $("joinState").textContent = t("joinedHint");
  if (lastState && lastState.track && loadedVersion !== lastState.track.version) {
    await loadTrack(lastState.track.version);
  } else {
    reportReady();
    if (lastState) scheduleFromState(lastState);
  }
};
async function control(body) {
  await fetch("/api/control?host=" + encodeURIComponent(hostToken), {
    method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify(body)});
}
if (isHost) {
  $("playBtn").onclick = () => control({action: "play"});
  $("pauseBtn").onclick = () => control({action: "pause"});
  $("prevBtn").onclick = () => control({action: "prev", play: true});
  $("nextBtn").onclick = () => control({action: "next", play: true});
  $("restartBtn").onclick = () => control({action: "seek", position: 0, play: true});
  $("resyncBtn").onclick = () => control({action: "resync"});
  $("modeBtn").onclick = () => {
    const curMode = (lastState && lastState.play_mode) || "repeat_all";
    const nxt = MODE_CYCLE[(MODE_CYCLE.indexOf(curMode) + 1) % MODE_CYCLE.length];
    control({action: "mode", mode: nxt});
  };
  $("clearPlBtn").onclick = () => control({action: "clear"});
  async function scanDir(folder) {
    const dir = (folder || $("dirInput").value || "").trim();
    if (!dir) { $("scanMeta").innerHTML = '<span class="warn">' + esc(t("enterFolder")) + '</span>'; return; }
    $("dirInput").value = dir;
    $("scanMeta").textContent = t("scanning");
    try {
      const r = await fetch("/api/scan?host=" + encodeURIComponent(hostToken), {
        method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({
          dir,
          recursive: !!$("recursiveChk").checked,
          append: !!$("appendChk").checked,
        }),
      });
      const j = await r.json();
      if (!r.ok) {
        $("scanMeta").innerHTML = '<span class="bad">' + esc(j.error || t("scanFailed")) + '</span>';
      } else {
        $("scanMeta").innerHTML = '<span class="ok">' + esc(t("scanLoaded", {n: j.count})) + '</span>';
      }
    } catch (e) {
      $("scanMeta").innerHTML = '<span class="bad">' + esc(t("scanConnErr")) + '</span>';
    }
  }
  $("scanDirBtn").onclick = () => scanDir();
  $("dirInput").addEventListener("keydown", e => { if (e.key === "Enter") scanDir(); });
  $("musicQuickBtn").onclick = () => {
    const defDir = (lastState && lastState.default_music_dir) || "";
    if (defDir) scanDir(defDir);
  };
  $("pickDirBtn").onclick = async () => {
    $("scanMeta").textContent = t("pickOpening");
    try {
      const r = await fetch("/api/pick_dir?host=" + encodeURIComponent(hostToken), {method: "POST"});
      const j = await r.json();
      if (!r.ok) {
        $("scanMeta").innerHTML = '<span class="warn">' + esc(j.error || t("pickPaste")) + '</span>';
        return;
      }
      if (j.dir) await scanDir(j.dir);
      else $("scanMeta").textContent = t("pickCanceled");
    } catch (e) {
      $("scanMeta").innerHTML = '<span class="warn">' + esc(t("pickPaste")) + '</span>';
    }
  };
  async function addYoutubeUrl() {
    const url = ($("ytInput").value || "").trim();
    if (!url) { $("ytMeta").innerHTML = '<span class="warn">' + esc(t("ytEnterUrl")) + '</span>'; return; }
    $("ytAddBtn").disabled = true;
    $("ytMeta").textContent = t("ytLoading");
    try {
      const r = await fetch("/api/youtube?host=" + encodeURIComponent(hostToken), {
        method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({url, select: false, auto_play: false}),
      });
      const j = await r.json();
      if (!r.ok) {
        $("ytMeta").innerHTML = '<span class="bad">' + esc(j.error || t("ytFailed")) + '</span>';
      } else {
        $("ytInput").value = "";
        $("ytMeta").innerHTML = '<span class="ok">' + esc(j.added > 0 ? t("ytAdded", {n: j.added}) : t("ytExists")) + '</span>';
      }
    } catch (e) {
      $("ytMeta").innerHTML = '<span class="bad">' + esc(t("ytFailed")) + '</span>';
    } finally {
      $("ytAddBtn").disabled = false;
    }
  }
  $("ytAddBtn").onclick = addYoutubeUrl;
  $("ytInput").addEventListener("keydown", e => { if (e.key === "Enter") addYoutubeUrl(); });
  $("playlistItems").onclick = e => {
    const el = e.target.closest("[data-act]");
    if (!el) return;
    const act = el.dataset.act;
    if (act === "select") control({action: "select", index: parseInt(el.dataset.idx, 10), play: true});
    else if (act === "up") control({action: "move", id: el.dataset.id, delta: -1});
    else if (act === "down") control({action: "move", id: el.dataset.id, delta: 1});
    else if (act === "del") control({action: "remove", id: el.dataset.id});
  };
  let volTimer = null, volResetTimer = null, lastVolSent = 0;
  function sendVolume(val, immediate) {
    const now = performance.now();
    clearTimeout(volTimer);
    if (immediate || now - lastVolSent >= 60) {
      lastVolSent = now;
      control({action: "volume", volume: val});
    } else {
      volTimer = setTimeout(() => {
        lastVolSent = performance.now();
        control({action: "volume", volume: val});
      }, 60);
    }
  }
  $("volSlider").addEventListener("pointerdown", () => { isAdjustingVol = true; clearTimeout(volResetTimer); });
  $("volSlider").addEventListener("input", e => {
    isAdjustingVol = true;
    clearTimeout(volResetTimer);
    const val = parseInt(e.target.value, 10) || 0;
    applyVolume(val, false);
    sendVolume(val, false);
    volResetTimer = setTimeout(() => { isAdjustingVol = false; }, 200);
  });
  $("volSlider").addEventListener("change", e => {
    isAdjustingVol = false;
    const val = parseInt(e.target.value, 10) || 0;
    applyVolume(val, false);
    sendVolume(val, true);
  });
  $("muteBtn").onclick = () => control({action: "volume", muted: !syncedMuted});
  setInterval(async () => {
    try {
      const r = await fetch("/api/devices", {cache: "no-store"});
      if (!r.ok) return;
      const d = await r.json();
      if (!d.devices || !d.devices.length) {
        $("devicesList").textContent = t("noDevicesJoined");
        return;
      }
      $("devicesList").innerHTML = d.devices.map(dev => {
        if (dev.ver !== PAGE_VER) {
          return "<div><b>" + esc(dev.device) + "</b> <span class=\"bad\">" + esc(t("oldPageWarn", {ver: dev.ver})) + "</span></div>";
        }
        const errTxt = dev.err_ms === null || dev.err_ms === undefined ? "–" : ((dev.err_ms > 0 ? "+" : "") + dev.err_ms + "ms");
        const posTxt = dev.pos === null || dev.pos === undefined ? "–" : (dev.pos.toFixed(2) + "s");
        const rttTxt = dev.rtt_ms === null || dev.rtt_ms === undefined ? "–" : (dev.rtt_ms + "ms");
        const latTxt = dev.hw_lat_ms === null || dev.hw_lat_ms === undefined ? "–" : (dev.hw_lat_ms + "ms");
        const offTxt = dev.user_offset_ms ? ((dev.user_offset_ms > 0 ? "+" : "") + dev.user_offset_ms + "ms") : "0";
        return "<div><b>" + esc(dev.device) + "</b> [" + esc(dev.ver) + "/" + esc(dev.engine) + "] · " + esc(t("devPos")) + " <b>" + posTxt +
          "</b> " + esc(t("devRow", {pos: "", exp: d.expected_pos.toFixed(2) + "s", err: errTxt, rtt: rttTxt, lat: latTxt, trim: offTxt})).trim() + "</div>";
      }).join("");
    } catch (e) {}
  }, 2000);
  let seekTimer = null;
  $("seek").addEventListener("pointerdown", () => isSeeking = true);
  $("seek").addEventListener("input", e => {
    isSeeking = true;
    $("cur").textContent = fmt(parseFloat(e.target.value));
    clearTimeout(seekTimer);
    seekTimer = setTimeout(() => {
      isSeeking = false;
      control({action: "seek", position: parseFloat(e.target.value),
               play: lastState && lastState.status === "playing"});
    }, 350);
  });
  $("file").onchange = async e => {
    const files = Array.from(e.target.files || []);
    if (!files.length) return;
    $("file").disabled = true;
    let okCount = 0;
    try {
      for (let i = 0; i < files.length; i++) {
        const f = files[i];
        $("uploadMeta").textContent = t("uploading", {i: i + 1, tot: files.length, name: f.name});
        try {
          const r = await fetch("/api/upload?host=" + encodeURIComponent(hostToken) +
                                 "&name=" + encodeURIComponent(f.name),
                                 {method: "POST", body: f});
          if (!r.ok) {
            $("uploadMeta").innerHTML = '<span class="bad">' + esc(t("uploadFailed", {status: r.status})) + '</span>';
            break;
          }
          okCount++;
        } catch (err) {
          $("uploadMeta").innerHTML = '<span class="bad">' + esc(t("uploadLost")) + '</span>';
          break;
        }
      }
      if (okCount === files.length) {
        $("uploadMeta").textContent = t("uploadDone", {n: okCount});
      }
    } finally {
      $("file").value = "";
      $("file").disabled = false;
    }
  };
  $("copyBtn").onclick = () => {
    if (navigator.clipboard) {
      navigator.clipboard.writeText(location.origin + "/").then(() => {
        $("copyBtn").textContent = t("copiedBtn");
        setTimeout(() => { $("copyBtn").textContent = t("copyBtn"); }, 1500);
      }).catch(()=>{});
    }
  };
}
syncClock(16);
setInterval(() => syncClock(8), 10000);
</script></body></html>
"""


class QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        import sys
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, BrokenPipeError, OSError)):
            return  # Normal disconnect when client closes/refreshes tab
        super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _is_host(self, qs):
        return secrets.compare_digest(qs.get("host", [""])[0], HOST_TOKEN)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/":
            self._send(200, PAGE, "text/html; charset=utf-8")
        elif u.path == "/api/time":
            self._send(200, {"server_ms": now_ms()})
        elif u.path == "/api/state":
            self._send(200, public_state())
        elif u.path == "/api/local_token":
            if self.client_address[0] not in ("127.0.0.1", "::1"):
                self._send(403, {"error": "localhost only"})
                return
            self._send(200, {"host_token": HOST_TOKEN, "page_ver": PAGE_VER, "server_id": SERVER_ID})
        elif u.path == "/api/devices":
            with state_lock:
                _ready_count_locked()
                exp_pos = round(current_position_locked(), 3) if state["track"] else 0.0
                st_status = state["status"]
                cur_ms = now_ms()
                devs = []
                for cid, r in ready_clients.items():
                    devs.append({
                        "cid": cid[:8],
                        "device": r.get("device") or "Unknown Device",
                        "ver": r.get("ver") or "?",
                        "engine": r.get("engine") or "?",
                        "ctx_state": r.get("ctx_state") or "?",
                        "offset_ready": bool(r.get("offset_ready")),
                        "offset_ms": r.get("offset_ms"),
                        "rtt_ms": r.get("rtt_ms"),
                        "hw_lat_ms": r.get("hw_lat_ms"),
                        "user_offset_ms": r.get("user_offset_ms"),
                        "err_ms": r.get("err_ms"),
                        "pos": r.get("pos"),
                        "playing": bool(r.get("playing")),
                        "age_ms": round(cur_ms - r.get("ts", cur_ms)),
                    })
            self._send(200, {
                "server_ms": now_ms(),
                "expected_pos": exp_pos,
                "status": st_status,
                "devices": devs,
            })
        elif u.path == "/api/qr":
            qs = parse_qs(u.query)
            text = qs.get("text", [""])[0].strip()
            if not text:
                host_hdr = self.headers.get("Host") or f"{lan_ip()}:8765"
                text = f"http://{host_hdr}/"
            svg = qr_svg(text)
            if not svg:
                self._send(400, {"error": "text too long"})
                return
            self._send(200, svg, "image/svg+xml; charset=utf-8")
        elif u.path == "/audio":
            qs = parse_qs(u.query)
            req_ver = qs.get("v", [""])[0]
            with state_lock:
                target = None
                if req_ver:
                    for item in playlist:
                        if item["version"] == req_ver:
                            target = item
                            break
                elif 0 <= current_index < len(playlist):
                    target = playlist[current_index]
                target_ver = target["version"] if target else None
            if not target_ver:
                self._send(404, {"error": "no track"})
                return
            t_path, t_mime = _ensure_track_ready(target_ver)
            if not t_path or not os.path.exists(t_path):
                self._send(404, {"error": "no track"})
                return
            size = os.path.getsize(t_path)
            rng = self.headers.get("Range") or ""
            start, end = 0, size - 1
            if rng.startswith("bytes="):
                try:
                    a, _, b = rng[6:].partition("-")
                    if a:
                        start = int(a)
                    if b:
                        end = min(int(b), size - 1)
                except ValueError:
                    start, end = 0, size - 1
            self.send_response(206 if rng else 200)
            self.send_header("Content-Type", t_mime)
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Accept-Ranges", "bytes")
            if rng:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            remaining = end - start + 1
            with open(t_path, "rb") as f:
                f.seek(start)
                while remaining > 0:
                    chunk = f.read(min(262144, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        elif u.path == "/api/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            q = queue.Queue(maxsize=64)
            with sse_lock:
                sse_clients.append(q)
            try:
                self.wfile.write(("data: " + json.dumps(public_state()) + "\n\n").encode())
                self.wfile.flush()
                broadcast()  # Update connected client count
                while True:
                    try:
                        msg = q.get(timeout=15.0)
                        while True:
                            try:
                                msg = q.get_nowait()
                            except queue.Empty:
                                break
                        self.wfile.write(msg.encode())
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            finally:
                self.close_connection = True
                with sse_lock:
                    if q in sse_clients:
                        sse_clients.remove(q)
                broadcast()
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        global current_index, next_index, play_mode
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        length = int(self.headers.get("Content-Length") or 0)
        if u.path == "/api/upload":
            if not self._is_host(qs):
                self.close_connection = True
                self._send(403, {"error": "host only"})
                return
            name = unquote(qs.get("name", ["track"])[0])[:200]
            if not length:
                self._send(400, {"error": "empty"})
                return
            ext = os.path.splitext(name)[1].lower() or ".bin"
            fd, path = tempfile.mkstemp(prefix="syncplay-", suffix=ext)
            remaining = length
            with os.fdopen(fd, "wb") as f:
                while remaining > 0:
                    chunk = self.rfile.read(min(1024 * 256, remaining))
                    if not chunk:
                        break
                    f.write(chunk)
                    remaining -= len(chunk)
            file_size = os.path.getsize(path)
            # Transcode to standard stereo 16-bit PCM WAV (0x0001) for 33% smaller size and identical sample-0 decode across browsers
            convert_exts = (".m4a", ".mp3", ".flac", ".aac", ".ogg", ".opus", ".aiff", ".aif", ".alac", ".webm", ".wma")
            if ext in convert_exts and ffmpeg_exe():
                wav_path = path + ".wav"
                try:
                    r = subprocess.run(
                        [ffmpeg_exe(), "-y", "-v", "error", "-i", path, "-vn",
                         "-ac", "2", "-c:a", "pcm_s16le", wav_path],
                        timeout=180, capture_output=True)
                    if r.returncode == 0 and os.path.getsize(wav_path) > 0:
                        os.remove(path)
                        path = wav_path
                        file_size = os.path.getsize(path)
                        name = os.path.splitext(name)[0] + ".wav"
                except Exception:
                    pass
            dur = get_audio_duration(path)
            mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
            ver = f"{SERVER_ID}-{int(time.time() * 1000)}-{secrets.token_hex(3)}"
            item = {
                "id": ver,
                "name": name,
                "size": file_size,
                "version": ver,
                "duration": dur,
                "source_path": path,
                "is_uploaded": True,
                "path": path,
                "mime": mime,
                "needs_transcode": False,
            }
            with state_lock:
                was_empty = (current_index < 0 or not playlist)
                playlist.append(item)
                if was_empty:
                    current_index = 0
                    next_index = -1
                    state["status"] = "paused"
                    state["position"] = 0.0
                    state["start_server_ms"] = None
                    state["seq"] += 1
                    _sync_playlist_state_locked(recompute_next=True)
                else:
                    _sync_playlist_state_locked(recompute_next=(play_mode != "shuffle" or next_index < 0 or len(playlist) == 2))
            broadcast()
            self._send(200, {"ok": True, "track": _public_track(item)})
        elif u.path == "/api/scan":
            if not self._is_host(qs):
                self.close_connection = True
                self._send(403, {"error": "host only"})
                return
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                body = {}
            folder = str(body.get("dir") or "").strip()
            if not folder:
                self._send(400, {"error": "Please enter a folder path"})
                return
            count, err = scan_folder(
                folder,
                recursive=bool(body.get("recursive", True)),
                append=bool(body.get("append", False)),
            )
            if err:
                self._send(400, {"error": err})
                return
            self._send(200, {"ok": True, "count": count, "state": public_state()})
        elif u.path == "/api/youtube":
            if not self._is_host(qs):
                self.close_connection = True
                self._send(403, {"error": "host only"})
                return
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                body = {}
            url = str(body.get("url") or "").strip()
            cnt, ver, err = add_youtube(
                url,
                single_only=bool(body.get("single_only", False)),
                select=bool(body.get("select", False)),
                auto_play=bool(body.get("auto_play", False)),
                position=float(body.get("position") or 0.0),
                paused=bool(body.get("paused", False)),
                wait_ready=bool(body.get("wait_ready", False)),
            )
            if err:
                self._send(400, {"error": err})
                return
            self._send(200, {"ok": True, "added": cnt, "version": ver, "state": public_state()})
        elif u.path == "/api/pick_dir":
            if not self._is_host(qs):
                self.close_connection = True
                self._send(403, {"error": "host only"})
                return
            try:
                import tkinter as tk
                from tkinter import filedialog
                root = tk.Tk()
                root.withdraw()
                try:
                    root.attributes("-topmost", True)
                except Exception:
                    pass
                init_dir = music_dir or os.path.expanduser("~/Music")
                if not os.path.isdir(init_dir):
                    init_dir = os.path.expanduser("~")
                chosen = filedialog.askdirectory(title="Select Music Folder", initialdir=init_dir)
                root.destroy()
                self._send(200, {"dir": chosen or ""})
            except Exception as exc:
                self._send(501, {"error": f"Cannot open native folder picker (paste folder path directly): {exc}"})
        elif u.path == "/api/ready":
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                body = {}
            cid = str(body.get("client_id") or "")[:64]
            changed = False
            if cid:
                with state_lock:
                    prev_ready = _ready_count_locked()
                    ready_clients[cid] = {
                        "version": body.get("version"),
                        "ts": now_ms(),
                        "device": str(body.get("device") or "")[:48],
                        "ver": str(body.get("ver") or "")[:16],
                        "engine": str(body.get("engine") or "")[:16],
                        "ctx_state": str(body.get("ctx_state") or "")[:16],
                        "offset_ready": bool(body.get("offset_ready")),
                        "offset_ms": body.get("offset_ms"),
                        "rtt_ms": body.get("rtt_ms"),
                        "hw_lat_ms": body.get("hw_lat_ms"),
                        "user_offset_ms": body.get("user_offset_ms"),
                        "err_ms": body.get("err_ms"),
                        "pos": body.get("pos"),
                        "playing": bool(body.get("playing")),
                    }
                    changed = (_ready_count_locked() != prev_ready)
            if changed:
                broadcast()
            self._send(200, public_state())
        elif u.path == "/api/control":
            if not self._is_host(qs):
                self.close_connection = True
                self._send(403, {"error": "host only"})
                return
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                body = {}
            action = body.get("action")
            changed = True
            bump_seq = True
            files_to_remove = []
            with state_lock:
                if action == "play" and state["track"]:
                    if state["status"] == "playing" and not body.get("force"):
                        changed = False
                        bump_seq = False
                    else:
                        pos = current_position_locked()
                        dur = state["track"].get("duration")
                        if dur and pos >= dur - 0.1:
                            pos = 0.0
                        state["position"] = pos
                        state["status"] = "playing"
                        state["start_server_ms"] = now_ms() + START_DELAY_MS
                elif action == "pause":
                    state["position"] = current_position_locked()
                    state["status"] = "paused"
                    state["start_server_ms"] = None
                elif action == "seek" and state["track"]:
                    state["position"] = max(0.0, float(body.get("position") or 0))
                    if body.get("play"):
                        state["status"] = "playing"
                        state["start_server_ms"] = now_ms() + 900
                    else:
                        state["status"] = "paused"
                        state["start_server_ms"] = None
                elif action == "resync" and state["track"] and state["status"] == "playing":
                    state["position"] = current_position_locked()
                    state["start_server_ms"] = now_ms() + 1000
                elif action in ("next", "prev") and playlist:
                    direction = 1 if action == "next" else -1
                    force_play = body.get("play")
                    if force_play is None and not body.get("auto"):
                        force_play = True
                    _advance_locked(direction=direction, auto=bool(body.get("auto")), force_play=force_play)
                    bump_seq = False  # _advance_locked already incremented seq
                elif action == "ended" and state["track"] and state["status"] == "playing":
                    if body.get("version") == state["track"]["version"] and not state["track"].get("duration"):
                        _advance_locked(direction=1, auto=True)
                        bump_seq = False
                    else:
                        changed = False
                        bump_seq = False
                elif action == "select" and playlist:
                    try:
                        idx = int(body.get("index"))
                    except (TypeError, ValueError):
                        idx = -1
                    if 0 <= idx < len(playlist):
                        current_index = idx
                        next_index = -1
                        _sync_playlist_state_locked(recompute_next=True)
                        state["position"] = 0.0
                        should_play = body.get("play", True)
                        if should_play:
                            state["status"] = "playing"
                            state["start_server_ms"] = now_ms() + 1000
                        else:
                            state["status"] = "paused"
                            state["start_server_ms"] = None
                    else:
                        changed = False
                        bump_seq = False
                elif action == "remove" and playlist:
                    tid = body.get("id")
                    rm_idx = next((i for i, t in enumerate(playlist) if t["id"] == tid), -1)
                    if rm_idx >= 0:
                        removed = playlist.pop(rm_idx)
                        files_to_remove.extend(_item_files_to_remove(removed))
                        if not playlist:
                            current_index = -1
                            next_index = -1
                            state["status"] = "paused"
                            state["position"] = 0.0
                            state["start_server_ms"] = None
                            _sync_playlist_state_locked()
                        elif rm_idx == current_index:
                            if current_index >= len(playlist):
                                current_index = 0
                            next_index = -1
                            _sync_playlist_state_locked(recompute_next=True)
                            state["position"] = 0.0
                            if state["status"] == "playing":
                                state["start_server_ms"] = now_ms() + 1000
                        else:
                            if rm_idx < current_index:
                                current_index -= 1
                            next_index = -1
                            _sync_playlist_state_locked(recompute_next=True)
                            bump_seq = False
                    else:
                        changed = False
                        bump_seq = False
                elif action == "move" and playlist:
                    tid = body.get("id")
                    delta = int(body.get("delta") or 0)
                    idx = next((i for i, t in enumerate(playlist) if t["id"] == tid), -1)
                    target_idx = idx + delta
                    if 0 <= idx < len(playlist) and 0 <= target_idx < len(playlist) and delta != 0:
                        playlist[idx], playlist[target_idx] = playlist[target_idx], playlist[idx]
                        if current_index == idx:
                            current_index = target_idx
                        elif current_index == target_idx:
                            current_index = idx
                        next_index = -1
                        _sync_playlist_state_locked(recompute_next=True)
                        bump_seq = False
                    else:
                        changed = False
                        bump_seq = False
                elif action == "clear":
                    for t in playlist:
                        files_to_remove.extend(_item_files_to_remove(t))
                    playlist.clear()
                    current_index = -1
                    next_index = -1
                    state["status"] = "paused"
                    state["position"] = 0.0
                    state["start_server_ms"] = None
                    _sync_playlist_state_locked()
                elif action == "mode":
                    m = body.get("mode")
                    if m in ("repeat_all", "repeat_one", "shuffle", "list"):
                        play_mode = m
                        next_index = -1
                        _sync_playlist_state_locked(recompute_next=True)
                        bump_seq = False
                    else:
                        changed = False
                        bump_seq = False
                elif action == "volume":
                    if "volume" in body and body["volume"] is not None:
                        try:
                            state["volume"] = max(0, min(100, int(round(float(body["volume"])))))
                        except (TypeError, ValueError):
                            pass
                    if "muted" in body and body["muted"] is not None:
                        state["muted"] = bool(body["muted"])
                    bump_seq = False
                else:
                    changed = False
                    bump_seq = False
                if changed and bump_seq:
                    state["seq"] += 1
            for fp in files_to_remove:
                _remove_file_safe(fp)
            if changed:
                broadcast()
                if action in ("next", "prev", "ended", "select", "remove", "mode", "play"):
                    _prewarm_current_and_next()
            self._send(200, public_state())
        else:
            self._send(404, {"error": "not found"})


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def main():
    ap = argparse.ArgumentParser(description="LAN SyncPlay — Multi-device synchronized LAN audio player")
    ap.add_argument("--port", type=int, default=8765, help="HTTP port (default: 8765)")
    ap.add_argument("--dir", "-d", default="", help="Music folder path to scan on startup")
    ap.add_argument("--no-recursive", action="store_true", help="Do not scan subfolders")
    args = ap.parse_args()

    init_dir = args.dir.strip()
    if not init_dir:
        local_songs = os.path.join(os.path.dirname(os.path.abspath(__file__)), "songs")
        if os.path.isdir(local_songs):
            init_dir = local_songs
    if init_dir:
        cnt, err = scan_folder(init_dir, recursive=not args.no_recursive, append=False)
        if err:
            print(f"[!] {err}", flush=True)
        else:
            print(f"[+] Loaded {cnt} tracks from folder: {music_dir}", flush=True)

    try:
        server = QuietServer(("0.0.0.0", args.port), Handler)
    except OSError:
        print(f"[!] Port {args.port} is already in use — an older SyncPlay instance may still be running.", flush=True)
        print("    Press Ctrl+C in the old terminal window to stop it, then start again.", flush=True)
        return
    ip = lan_ip()
    print(f"LAN SyncPlay {PAGE_VER} started (Folder scan + QR Code + Playlist & Volume Sync)", flush=True)
    print(f"  Host (control playback): http://{ip}:{args.port}/?host={HOST_TOKEN}", flush=True)
    print(f"  Guest (same Wi-Fi)     : http://{ip}:{args.port}/", flush=True)
    print("  Tip: Drag any music folder onto start-uv-windows.bat, or pick a folder in the Host page.", flush=True)
    print("  Press Ctrl+C to stop. Allow firewall access on Private networks if prompted.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.", flush=True)


if __name__ == "__main__":
    main()
