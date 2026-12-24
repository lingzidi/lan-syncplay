# LAN SyncPlay

![LAN SyncPlay — every device on your Wi-Fi, playing the same song in sync](docs/images/banner.svg)


English | [繁體中文](README.zh.md)

Synchronized multi-device audio playback over your local Wi-Fi network — zero mobile apps, zero cloud servers, and a single Python file.

Turn laptops, iPhones, iPads, and Android phones on the same Wi-Fi into a synchronized multi-speaker system using only their built-in web browsers.

## Features

- **YouTube Auto-Sync (Chrome / Edge Extension + Built-in `yt-dlp`)**:
  - Paste any YouTube video or playlist URL directly in the Host web UI, **or** install the bundled Chrome/Edge extension (`extension/`) for zero-paste auto-sync.
  - When you play, pause, seek, or adjust volume on YouTube on PC A, the extension automatically mutes the YouTube tab (no double-audio echo), extracts the audio on SyncPlay, visually aligns the video, and plays/pauses/seeks PC A, PC B, and every connected phone in sync.
- **Zero-Install Browser Clients**: Open the guest URL or scan the built-in offline **QR Code** from any phone, tablet, or computer (Safari / Chrome).
- **Direct Local Folder Scanning (No Manual Uploading)**:
  - Launch with `--dir /path/to/music`, drag and drop a music folder onto `start-uv-windows.bat`, or place tracks in a `songs/` folder next to `syncplay.py`.
  - Or browse/select any local folder directly from the Host web UI (`📂 Browse`, `🏠 System Music`).
  - **Lazy Transcode & Cache**: Scanning hundreds of tracks takes milliseconds. Audio files (`.m4a`, `.mp3`, `.flac`, `.aac`, `.ogg`, `.opus`, etc.) are automatically transcoded on demand via `ffmpeg` to standard stereo 16-bit PCM WAV in a temporary cache (pre-warming the current and next tracks) — your original files are never modified or deleted.
- **Multi-Track Playlist & Volume Sync**:
  - Previous/Next, track selection, reordering, removal, and 4 playback modes (`Repeat All`, `Repeat One`, `Shuffle`, `Stop After Last`) with automatic track advancement and background preloading of the next track.
  - Real-time **Sync Volume** slider and mute toggle (`0%–100%`) applied smoothly via Web Audio `GainNode` across all devices without interrupting playback.
- **Precision Sync & Per-Device Calibration**:
  - Unix-epoch-aligned monotonic clocks (`time.monotonic()` / `performance.now()`), NTP-style lowest-RTT cluster median offset estimation, `TCP_NODELAY`, instant queue-backed SSE, scheduled Web Audio playback, and piecewise `playbackRate` drift correction.
  - Per-device **Latency Trim** slider (`-500ms` to `+500ms`, saved in `localStorage`) so mixed phones or Bluetooth speakers can be aligned by ear.
- **iOS Lock-Screen Playback**:
  - Configures `navigator.audioSession.type = "playback"`, a silent looping `<audio>` keep-alive anchor, and `navigator.mediaSession` lock-screen metadata/controls so iPhones keep playing when the screen is locked.
- **Bilingual Web UI**: English by default with a one-click **`EN / 繁中`** toggle in the top-right corner.

| Host (desktop) | Guest (phone) |
| --- | --- |
| ![LAN SyncPlay host UI: folder playlist, sync volume and playback controls](docs/images/host-ui.png) | ![LAN SyncPlay guest UI on a phone: Join Sync, playlist and latency trim](docs/images/guest-ui.png) |

## Quick Start

### 1. Start the Host Server

Using **[uv](https://docs.astral.sh/uv/)** (recommended — automatically provisions Python, `imageio-ffmpeg`, and `yt-dlp`):

```bash
uv run syncplay.py
# Or load a local music folder on startup:
uv run syncplay.py --dir "/path/to/Music"
```

- **Windows**: Double-click `start-uv-windows.bat`, or **drag and drop any music folder onto `start-uv-windows.bat`**.
- **Standard Python 3** (no external packages required; install `ffmpeg` on PATH if using M4A/FLAC/MP3):

```bash
python3 syncplay.py --dir ~/Music
```

- **Android Host (Termux)**: Install Python & ffmpeg (`pkg install python ffmpeg`), run `termux-setup-storage`, start `python syncplay.py --dir /sdcard/Music`, and enable *Acquire wakelock* in the Termux notification.

### 2. Connect & Play

1. Allow Private network access if Windows Firewall prompts on first run.
2. Open the **Host URL** (`http://<lan-ip>:8765/?host=<token>`) printed in your terminal.
3. On phones/tablets on the same Wi-Fi, scan the **QR Code** shown on the Host page (or open `http://<lan-ip>:8765/`).
4. Tap **Join Sync** on each device that should play audio.
5. Press **▶ Play** on the Host — all devices start at the exact scheduled timestamp.

Typical LAN sync accuracy is within **±10–30 ms**.

### 3. YouTube Auto-Sync (Chrome / Edge Extension)

Want to watch/play YouTube on PC A and have PC B (and phones) play/pause/seek in sync automatically — without pasting URLs?

1. Keep `uv run syncplay.py` running on PC A, and open SyncPlay (tap **Join Sync**) on PC A, PC B, and any phones that should output audio.
2. In Chrome or Edge on PC A, open `chrome://extensions` (or `edge://extensions`).
3. Turn on **Developer mode** (top-right).
4. Click **Load unpacked** and select the `extension` folder in this repository.
5. Open any video on `youtube.com` or `music.youtube.com` — the extension auto-pairs with your local SyncPlay server, mutes the YouTube tab to avoid echo, and forwards **Play / Pause / Seek / Volume** in real time.

> You can also paste any YouTube video or playlist URL directly into the **YouTube** input box on the Host web UI without the extension.

## How Synchronization Works

![How synchronization works: clock sync, scheduled start, local playback, drift correction](docs/images/how-it-works.svg)

1. **Clock Sync**: Each client runs `/api/time` bursts, filters congested Wi-Fi outliers, and uses the median of the lowest-RTT cluster to estimate `server_ms - client_ms` (avoiding audio download bursts and validating sudden jumps after mobile sleep).
2. **Scheduled Start**: Rather than "play now", the server schedules `start_server_ms` 1.0–1.5 seconds in the future and pushes state over `TCP_NODELAY` SSE. Each client compensates for `baseLatency + outputLatency` plus its own manual trim.
3. **Drift Correction**: Every second during playback, each device compares its piecewise-integrated playback position (`playSegments`) against the synchronized server clock, applying gentle `playbackRate` nudges (`0.97x–1.03x`) for small drift or rescheduling if drift exceeds `100 ms`.

## Notes

- **iOS Devices**: Open the page in **Safari** (not in-app WebViews like WeChat/LINE) and disable Low Power Mode for reliable lock-screen playback.
- **Bluetooth Audio**: Bluetooth codecs introduce 50–250 ms of variable latency; use wired/built-in speakers or dial in each device's **Latency Trim** slider.
- **Security**: Only the `?host=<token>` URL (stored locally in `.syncplay-token`, which is listed in `.gitignore`) can control playback, upload files, or scan host folders. Do not share your Host URL publicly.

## License

[MIT](LICENSE)
