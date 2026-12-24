"use strict";

const $ = id => document.getElementById(id);

function refreshStatus() {
  chrome.runtime.sendMessage({ type: "POPUP_STATUS" }, resp => {
    const pill = $("statusPill");
    if (!resp) {
      pill.textContent = "Error";
      pill.className = "pill bad";
      return;
    }
    if (resp.cfg) {
      $("enabledChk").checked = resp.cfg.enabled;
      $("muteChk").checked = resp.cfg.muteTab;
      $("serverUrl").value = resp.cfg.serverUrl;
      $("hostToken").value = resp.cfg.hostToken || "";
    }
    if (resp.ok) {
      const ver = resp.state && resp.state.page_ver ? resp.state.page_ver : "ok";
      const clients = resp.state ? resp.state.clients : 0;
      pill.textContent = `Connected (${ver} · ${clients})`;
      pill.className = "pill ok";
    } else {
      pill.textContent = "Offline";
      pill.className = "pill bad";
    }
  });
}

function saveSettings() {
  const cfg = {
    enabled: $("enabledChk").checked,
    muteTab: $("muteChk").checked,
    serverUrl: $("serverUrl").value.trim() || "http://127.0.0.1:8765",
    hostToken: $("hostToken").value.trim(),
  };
  chrome.runtime.sendMessage({ type: "POPUP_SAVE", cfg }, () => {
    $("msg").textContent = "Saved! Refresh or play a YouTube video to sync.";
    refreshStatus();
  });
}

$("saveBtn").onclick = saveSettings;
$("enabledChk").onchange = saveSettings;
$("muteChk").onchange = saveSettings;
$("openHostBtn").onclick = () => {
  const url = ($("serverUrl").value.trim() || "http://127.0.0.1:8765").replace(/\/+$/, "");
  const tok = $("hostToken").value.trim();
  const target = tok ? `${url}/?host=${encodeURIComponent(tok)}` : `${url}/`;
  chrome.tabs.create({ url: target });
};

refreshStatus();
