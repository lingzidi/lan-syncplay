"use strict";

const DEFAULT_CFG = {
  enabled: true,
  serverUrl: "http://127.0.0.1:8765",
  hostToken: "",
  muteTab: true,
};

async function getCfg() {
  const data = await chrome.storage.local.get(DEFAULT_CFG);
  const url = String(data.serverUrl || DEFAULT_CFG.serverUrl).replace(/\/+$/, "");
  return {
    enabled: Boolean(data.enabled),
    serverUrl: url,
    hostToken: String(data.hostToken || "").trim(),
    muteTab: Boolean(data.muteTab),
  };
}

async function fetchLocalToken(serverUrl) {
  try {
    const r = await fetch(`${serverUrl}/api/local_token`, { cache: "no-store" });
    if (!r.ok) return "";
    const j = await r.json();
    if (j && j.host_token) {
      await chrome.storage.local.set({ hostToken: j.host_token });
      return j.host_token;
    }
  } catch (e) {}
  return "";
}

async function postHostApi(path, body) {
  const cfg = await getCfg();
  let token = cfg.hostToken;
  if (!token) token = await fetchLocalToken(cfg.serverUrl);
  if (!token) return { ok: false, error: "No host token (is LAN SyncPlay running?)" };

  const doPost = async tok => {
    const sep = path.includes("?") ? "&" : "?";
    const r = await fetch(`${cfg.serverUrl}${path}${sep}host=${encodeURIComponent(tok)}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const j = await r.json().catch(() => ({}));
    return { status: r.status, ok: r.ok, data: j };
  };

  let res = await doPost(token);
  if (res.status === 403) {
    const fresh = await fetchLocalToken(cfg.serverUrl);
    if (fresh && fresh !== token) res = await doPost(fresh);
  }
  if (!res.ok) return { ok: false, error: res.data.error || `HTTP ${res.status}` };
  return { ok: true, data: res.data };
}

async function setAllYtTabsMuted(muted) {
  try {
    const tabs = await chrome.tabs.query({
      url: ["https://www.youtube.com/*", "https://music.youtube.com/*"],
    });
    for (const tab of tabs) {
      if (tab.id) chrome.tabs.update(tab.id, { muted: Boolean(muted) }).catch(() => {});
    }
  } catch (e) {}
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  (async () => {
    try {
      const cfg = await getCfg();
      if (msg.type === "GET_CFG") {
        sendResponse({ ok: true, cfg });
        return;
      }
      if (msg.type === "YT_LOAD") {
        if (!cfg.enabled) {
          sendResponse({ ok: false, disabled: true });
          return;
        }
        if (cfg.muteTab && sender.tab && sender.tab.id) {
          chrome.tabs.update(sender.tab.id, { muted: true }).catch(() => {});
        }
        const res = await postHostApi("/api/youtube", {
          url: msg.url,
          single_only: true,
          select: true,
          auto_play: !msg.paused,
          position: Number(msg.position || 0),
          paused: Boolean(msg.paused),
          wait_ready: true,
        });
        if (!res.ok) {
          sendResponse(res);
          return;
        }
        const st = res.data.state || {};
        const waitMs = (st.status === "playing" && st.start_server_ms && st.server_ms)
          ? Math.max(0, Math.round(st.start_server_ms - st.server_ms))
          : 0;
        sendResponse({ ok: true, state: st, waitMs });
        return;
      }
      if (msg.type === "YT_CONTROL") {
        if (!cfg.enabled) {
          sendResponse({ ok: false, disabled: true });
          return;
        }
        if (cfg.muteTab && sender.tab && sender.tab.id && msg.payload && msg.payload.action !== "pause") {
          chrome.tabs.update(sender.tab.id, { muted: true }).catch(() => {});
        }
        const res = await postHostApi("/api/control", msg.payload || {});
        sendResponse(res);
        return;
      }
      if (msg.type === "YT_UNMUTE_SELF") {
        if (sender.tab && sender.tab.id) {
          chrome.tabs.update(sender.tab.id, { muted: false }).catch(() => {});
        }
        sendResponse({ ok: true });
        return;
      }
      if (msg.type === "POPUP_STATUS") {
        let token = cfg.hostToken;
        if (!token) token = await fetchLocalToken(cfg.serverUrl);
        try {
          const r = await fetch(`${cfg.serverUrl}/api/state`, { cache: "no-store" });
          if (!r.ok) throw new Error(`HTTP ${r.status}`);
          const st = await r.json();
          sendResponse({ ok: true, state: st, cfg: { ...cfg, hostToken: token } });
        } catch (err) {
          sendResponse({ ok: false, error: "Server offline", cfg: { ...cfg, hostToken: token } });
        }
        return;
      }
      if (msg.type === "POPUP_SAVE") {
        const next = {
          enabled: Boolean(msg.cfg.enabled),
          serverUrl: String(msg.cfg.serverUrl || DEFAULT_CFG.serverUrl).replace(/\/+$/, ""),
          hostToken: String(msg.cfg.hostToken || "").trim(),
          muteTab: Boolean(msg.cfg.muteTab),
        };
        await chrome.storage.local.set(next);
        if (!next.enabled || !next.muteTab) {
          await setAllYtTabsMuted(false);
        }
        // Notify all open YouTube tabs of config change
        const tabs = await chrome.tabs.query({
          url: ["https://www.youtube.com/*", "https://music.youtube.com/*"],
        });
        for (const tab of tabs) {
          if (tab.id) chrome.tabs.sendMessage(tab.id, { type: "CFG_UPDATED", cfg: next }).catch(() => {});
        }
        sendResponse({ ok: true, cfg: next });
        return;
      }
      sendResponse({ ok: false, error: "unknown message" });
    } catch (err) {
      sendResponse({ ok: false, error: String(err) });
    }
  })();
  return true;
});
