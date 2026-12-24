# LAN SyncPlay — 零安裝區域網多裝置同步聽歌

![LAN SyncPlay — 同一 Wi-Fi 所有裝置同步播放同一首歌](docs/images/banner.svg)


[English](README.md) | 繁體中文

同一 Wi-Fi／區域網下，將手頭上嘅 **電腦、iPhone、iPad、Android 手機／平板** 變成同步播放嘅多聲道音響。  
無需安裝手機 App、無需帳號或外部伺服器——**單一 Python 檔案 + 瀏覽器打開即用**（網頁右上角支援一鍵切換 `EN / 繁中`）。

## 特色功能

- **YouTube 自動同步（Chrome / Edge 擴充功能 + 內建 `yt-dlp`）**：
  - 主機網頁可直接貼入 YouTube 影片／播放清單連結；更可載入內附嘅 **Chrome / Edge 擴充功能（`extension/`）**，連貼上都省返！
  - 喺電腦 A 打開 YouTube 播歌、暫停、拖動進度條或調音量時，擴充功能會自動靜音 YouTube 分頁（避免重疊回音）、自動叫 SyncPlay 載入音軌並對齊畫面，令電腦 A、電腦 B 同所有手機完全同步播放／暫停。
- **零安裝跨平台**：任何手機／平板／電腦打開瀏覽器或掃描畫面 **QR Code** 即刻加入同步（建議用 Safari / Chrome）。
- **免手動上載（本機資料夾直接載入）**：
  - 支援 `--dir "D:\Music"` 啟動參數、將資料夾直接拖放到 `start-uv-windows.bat`，或放喺同目錄 `songs/` 自動載入。
  - 主機網頁亦可直接「選擇資料夾」或一鍵載入系統 `Music` 資料夾。
  - **按需背景轉檔 + 快取**：掃描幾百首歌只需幾十毫秒，播放時先按需用 `ffmpeg` 轉成統一 16-bit PCM WAV（同時背景預轉下一首），絕唔會修改或刪除你原本嘅音樂檔。
- **多首歌播放列表 + 音量同步**：
  - 支援上一首／下一首、點歌切換、排序、移除、4 種模式（列表循環／單曲循環／隨機播放／播完即停），同埋背景預載下一首歌。
  - 主機調校「同步音量」／靜音時，所有裝置 Web Audio 即時平滑跟隨，唔會中斷播放。
- **高精度同步與單機微調**：
  - 對齊 Unix Epoch 嘅單調時鐘 + NTP 最低 RTT 群集估計 + `TCP_NODELAY` + 未來時間點排程 + 分段速率微調漂移修正。
  - 每部裝置都有獨立「本機延遲微調（`-500ms` 至 `+500ms`）」滑桿，藍牙喇叭或唔同機型可手動微調到完全合拍。
- **iOS 鎖屏背景播放支援**：
  - 啟用 `navigator.audioSession = "playback"`、無聲循環保活音軌同 `MediaSession` 鎖屏控制，iPhone 鎖屏後仍可繼續同步播歌。

| 主機（桌面） | 訪客（手機） |
| --- | --- |
| ![LAN SyncPlay 主機介面：資料夾播放列表、同步音量同播放控制](docs/images/host-ui.png) | ![LAN SyncPlay 手機訪客介面：加入同步、播放列表同延遲微調](docs/images/guest-ui.png) |

## 快速開始

### 1. 啟動主機
- **uv（推薦，自動帶 Python、約 25MB ffmpeg 同 `yt-dlp`）**：
  ```bash
  uv run syncplay.py
  # 或者直接指定音樂資料夾：
  uv run syncplay.py --dir "D:\Music"
  ```
  Windows 可雙擊 `start-uv-windows.bat`，或者**直接將音樂資料夾拖到 `start-uv-windows.bat` 上面放開**。
- **原生 Python 3**：
  ```bash
  python3 syncplay.py --dir ~/Music
  ```
  （Windows 可雙擊或拖放資料夾到 `start-windows.bat`；如系統未裝 `ffmpeg`，建議用 `uv` 啟動以確保 M4A/ALAC/MP3 全裝置解碼時序一致。）
- **Android 手機做主機（Termux）**：安裝 Python 同 ffmpeg（`pkg install python ffmpeg`），執行 `termux-setup-storage` 授權讀取儲存空間，再執行 `python syncplay.py --dir /sdcard/Music`（記得喺 Termux 通知欄開啟 *Acquire wakelock*）。

### 2. 連線同播放
1. Windows 防火牆彈窗請揀「允許存取」（私人網絡）。
2. 主機打開終端機印出嘅 **Host URL**（`http://<區域網IP>:8765/?host=<token>`）。
3. 其他手機／平板連去同一 Wi-Fi，用相機掃描主機網頁顯示嘅 **QR Code**（或輸入 `http://<區域網IP>:8765/`）。
4. 每部要出聲嘅裝置都撳一次 **「加入同步」**（可於右上角切換 `繁中`／`EN`）。
5. 主機撳 **「▶ 播放」**，全部裝置會喺約定時間點一齊準確開聲。

典型區域網同步誤差約 **±10–30 ms**。

### 3. YouTube 自動同步（Chrome / Edge 擴充功能）

想喺電腦 A 直接開 YouTube 播歌，電腦 B（同手機）一齊出聲，電腦 A 一按暫停／跳時間就全部自動跟住停／跳，連貼連結都唔使？

1. 喺電腦 A 啟動 `uv run syncplay.py`，並喺電腦 A、電腦 B 同其他要出聲嘅裝置打開 SyncPlay 網頁並各撳一次 **「加入同步」**。
2. 喺電腦 A 嘅 Chrome 或 Edge 地址欄輸入 `chrome://extensions`（Edge 用 `edge://extensions`）。
3. 開啟右上角 **「開發者模式」**。
4. 撳 **「載入未封裝項目」**，揀呢個專案入面嘅 `extension` 資料夾。
5. 直接打開 `youtube.com` 或 `music.youtube.com` 播片——擴充功能會自動配對本機 SyncPlay、靜音 YouTube 分頁（免回音），並即時同步 **播放／暫停／進度／音量** 到全部裝置！

> 如果唔裝擴充功能，亦可以直接喺主機網頁嘅 YouTube 輸入框貼入單條影片或 Playlist 連結。

## 同步原理

![同步原理：時鐘對齊、排程起播、本機播放、漂移修正](docs/images/how-it-works.svg)

1. **時鐘對齊**：伺服器以 `time.monotonic()` 維持對齊 Unix Epoch 嘅單調毫秒時鐘，瀏覽器進行多次 `/api/time` 探測，剔除 Wi-Fi 擠塞離群值後取最低 RTT 群集中位數，並於下載音訊期間自動避讓。
2. **排程起播**：主機唔係廣播「而家播」，而係透過 `TCP_NODELAY` + SSE 廣播約定 1.0–1.5 秒後嘅伺服器精確起播時間點，各裝置扣除自身 `baseLatency + outputLatency` 同本機微調後以 Web Audio 精準排程。
3. **漂移修正**：播放中每秒核對實際輸出進度並追蹤每次 `playbackRate` 變化；細誤差平滑微調（`0.97x`–`1.03x`），大誤差自動重新排程。

## 注意事項

- **iPhone / iPad 鎖屏**：請用內置 **Safari** 開網頁（唔好用微信／LINE 等 App 內置瀏覽器），並關閉「低電量模式」。
- **藍牙喇叭**：藍牙本身有幾十至幾百毫秒延遲，建議用有線／內置喇叭，或者用各裝置頁面上「本機延遲微調」滑桿手動拉齊。
- **安全性**：只有帶有 `?host=<token>`（儲存於 `.syncplay-token`，已列入 `.gitignore`）嘅連結可以控制播放、掃描資料夾或上載；切勿公開主機連結。

## 開源授權

本專案採用 [MIT License](LICENSE) 開源。
