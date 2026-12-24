"use strict";

(() => {
  let cfg = { enabled: true, muteTab: true };
  let hookedVideo = null;
  let activeVid = null;
  let loadedVid = null;
  let isLoadingVid = false;
  let loadGen = 0;
  let suppressUntil = 0;
  let seekTimer = null;
  let volTimer = null;
  let alignTimer = null;
  let badgeEl = null;

  function getVideoId(urlStr = location.href) {
    try {
      const u = new URL(urlStr);
      if (u.pathname === "/watch") return u.searchParams.get("v");
      const m = u.pathname.match(/^\/shorts\/([A-Za-z0-9_-]{6,})/);
      if (m) return m[1];
    } catch (e) {}
    return null;
  }

  function isAdPlaying() {
    const player = document.querySelector(".html5-video-player");
    return !!(player && (player.classList.contains("ad-showing") || player.classList.contains("ad-interrupting")));
  }

  function setBadge(text, cls = "") {
    if (!cfg.enabled) {
      if (badgeEl) badgeEl.style.display = "none";
      return;
    }
    if (!badgeEl) {
      badgeEl = document.createElement("div");
      badgeEl.id = "lan-syncplay-badge";
      Object.assign(badgeEl.style, {
        position: "fixed",
        right: "16px",
        bottom: "16px",
        zIndex: "2147483647",
        background: "rgba(16,16,20,0.92)",
        color: "#f2efe9",
        border: "1px solid #353540",
        borderRadius: "999px",
        padding: "7px 14px",
        fontSize: "13px",
        fontWeight: "700",
        fontFamily: "system-ui,-apple-system,sans-serif",
        boxShadow: "0 4px 16px rgba(0,0,0,0.45)",
        pointerEvents: "none",
      });
      document.documentElement.appendChild(badgeEl);
    }
    badgeEl.style.display = text ? "block" : "none";
    badgeEl.style.borderColor = cls === "ok" ? "#7ee787" : cls === "err" ? "#ff7b72" : "#ffd23f";
    badgeEl.textContent = text;
  }

  function sendBg(msg) {
    return new Promise(resolve => {
      try {
        chrome.runtime.sendMessage(msg, resp => {
          if (chrome.runtime.lastError) resolve({ ok: false, error: chrome.runtime.lastError.message });
          else resolve(resp || { ok: false });
        });
      } catch (e) {
        resolve({ ok: false, error: String(e) });
      }
    });
  }

  function sendControl(payload) {
    if (!cfg.enabled) return;
    sendBg({ type: "YT_CONTROL", payload });
  }

  async function syncVideoToServer(video, vid) {
    if (!cfg.enabled || !video || !vid || isAdPlaying()) return;
    const myGen = ++loadGen;
    activeVid = vid;
    isLoadingVid = true;
    clearTimeout(alignTimer);

    const wantedPlay = !video.paused;
    const wantedPos = Number.isFinite(video.currentTime) ? video.currentTime : 0;

    if (wantedPlay) {
      suppressUntil = Date.now() + 1500;
      try { video.pause(); } catch (e) {}
    }
    setBadge("🎵 SyncPlay: Loading audio…", "warn");

    const cleanUrl = `https://www.youtube.com/watch?v=${encodeURIComponent(vid)}`;
    const resp = await sendBg({
      type: "YT_LOAD",
      url: cleanUrl,
      position: wantedPos,
      paused: !wantedPlay,
    });

    if (myGen !== loadGen) return;
    isLoadingVid = false;

    if (!resp.ok) {
      if (!resp.disabled) setBadge(`🎵 SyncPlay: ${resp.error || "Error"}`, "err");
      return;
    }

    loadedVid = vid;
    const st = resp.state || {};
    const waitMs = Number(resp.waitMs || 0);

    // Sync initial volume from YouTube player
    sendControl({
      action: "volume",
      volume: Math.round((video.volume ?? 1) * 100),
      muted: Boolean(video.muted),
    });

    if (wantedPlay && st.status === "playing") {
      suppressUntil = Date.now() + waitMs + 700;
      try { video.currentTime = Number(st.position ?? wantedPos); } catch (e) {}
      setBadge("🎵 SyncPlay: Syncing start…", "warn");
      alignTimer = setTimeout(() => {
        if (myGen !== loadGen || !cfg.enabled) return;
        suppressUntil = Date.now() + 500;
        video.play().catch(() => {});
        setBadge("🎵 SyncPlay: Synced ✓", "ok");
      }, waitMs);
    } else {
      setBadge("🎵 SyncPlay: Paused", "warn");
    }
  }

  function hookVideo(video) {
    if (!video || hookedVideo === video) return;
    hookedVideo = video;

    video.addEventListener("pause", () => {
      if (!cfg.enabled || isLoadingVid || Date.now() < suppressUntil || video.seeking || video.ended || isAdPlaying()) return;
      const vid = getVideoId();
      if (!vid || vid !== loadedVid) return;
      clearTimeout(alignTimer);
      setBadge("🎵 SyncPlay: Paused", "warn");
      sendControl({ action: "pause" });
    });

    video.addEventListener("play", () => {
      if (!cfg.enabled || isLoadingVid || Date.now() < suppressUntil || isAdPlaying()) return;
      const vid = getVideoId();
      if (!vid) return;
      if (vid !== loadedVid) {
        syncVideoToServer(video, vid);
        return;
      }
      setBadge("🎵 SyncPlay: Synced ✓", "ok");
      sendControl({ action: "seek", position: video.currentTime || 0, play: true });
    });

    video.addEventListener("seeked", () => {
      if (!cfg.enabled || isLoadingVid || Date.now() < suppressUntil || isAdPlaying()) return;
      const vid = getVideoId();
      if (!vid || vid !== loadedVid) return;
      clearTimeout(seekTimer);
      seekTimer = setTimeout(() => {
        if (!cfg.enabled || isLoadingVid || Date.now() < suppressUntil) return;
        sendControl({ action: "seek", position: video.currentTime || 0, play: !video.paused });
      }, 180);
    });

    video.addEventListener("volumechange", () => {
      if (!cfg.enabled || isAdPlaying()) return;
      const vid = getVideoId();
      if (!vid) return;
      clearTimeout(volTimer);
      volTimer = setTimeout(() => {
        sendControl({
          action: "volume",
          volume: Math.round((video.volume ?? 1) * 100),
          muted: Boolean(video.muted),
        });
      }, 100);
    });
  }

  function checkPage() {
    const vid = getVideoId();
    const video = document.querySelector("video.html5-main-video") || document.querySelector("video");
    if (video) hookVideo(video);

    if (!vid) {
      if (loadedVid) {
        loadedVid = null;
        activeVid = null;
        clearTimeout(alignTimer);
        setBadge("");
        if (cfg.enabled) sendControl({ action: "pause" });
      }
      return;
    }

    if (cfg.enabled && video && vid !== activeVid && !isAdPlaying()) {
      syncVideoToServer(video, vid);
    }
  }

  chrome.runtime.onMessage.addListener(msg => {
    if (msg && msg.type === "CFG_UPDATED" && msg.cfg) {
      cfg = msg.cfg;
      if (!cfg.enabled) {
        clearTimeout(alignTimer);
        loadedVid = null;
        activeVid = null;
        setBadge("");
      } else {
        activeVid = null;
        checkPage();
      }
    }
  });

  window.addEventListener("yt-navigate-finish", () => setTimeout(checkPage, 250));
  window.addEventListener("popstate", () => setTimeout(checkPage, 250));
  setInterval(checkPage, 1000);

  sendBg({ type: "GET_CFG" }).then(resp => {
    if (resp && resp.ok && resp.cfg) cfg = resp.cfg;
    checkPage();
  });
})();
