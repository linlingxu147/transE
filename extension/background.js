// transE 扩展后台：只做三件事——桥接代理、设置存取、徽标。
// 所有 fetch 都从这里走：MV3 后台持 host_permissions，不受页面 CORS 约束；
// 桥接刻意不回 CORS 头，普通网页读不到本地服务，只有扩展能。
"use strict";

const DEFAULTS = {
  bridgeUrl: "http://127.0.0.1:18765",
  mode: "bilingual",   // bilingual 双语对照 | replace 原位替换
  target: "zh",
  selection: true,     // 划词翻译
};

async function getSettings() {
  const { settings } = await chrome.storage.local.get("settings");
  return { ...DEFAULTS, ...(settings || {}) };
}

async function fetchJson(url, opts = {}, timeoutMs = 4000) {
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), timeoutMs);
  try {
    const r = await fetch(url, { ...opts, signal: ctl.signal });
    const data = await r.json().catch(() => null);
    if (!r.ok) return { ok: false, error: (data && data.error) || `HTTP ${r.status}` };
    return data;
  } catch (e) {
    return { ok: false, error: e && e.name === "AbortError" ? "连接超时" : String((e && e.message) || e) };
  } finally {
    clearTimeout(timer);
  }
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  (async () => {
    const s = await getSettings();
    const base = String(s.bridgeUrl || DEFAULTS.bridgeUrl).replace(/\/+$/, "");
    switch (msg.type) {
      case "health":
        return await fetchJson(base + "/health", {}, 3000);
      case "translate":
        // 批量上限与桥接一致（48）；CPU 后端大批量可能要几秒，超时给足
        return await fetchJson(base + "/translate", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ texts: msg.texts, target: msg.target || s.target }),
        }, 60000);
      case "badge": {
        const tabId = sender.tab && sender.tab.id;
        if (tabId != null) {
          await chrome.action.setBadgeText({ tabId, text: msg.text || "" });
          if (msg.color) await chrome.action.setBadgeBackgroundColor({ tabId, color: msg.color });
        }
        return { ok: true };
      }
      case "getSettings":
        return { ok: true, settings: s };
      case "setSettings": {
        const next = { ...s, ...(msg.patch || {}) };
        await chrome.storage.local.set({ settings: next });
        return { ok: true, settings: next };
      }
      default:
        return { ok: false, error: "unknown message: " + msg.type };
    }
  })().then(sendResponse).catch((e) => sendResponse({ ok: false, error: String(e) }));
  return true; // 异步 sendResponse
});

chrome.commands.onCommand.addListener(async (cmd) => {
  if (cmd !== "toggle-page") return;
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (tab && tab.id != null) {
    chrome.tabs.sendMessage(tab.id, { type: "toggle" }).catch(() => {});
  }
});

chrome.runtime.onInstalled.addListener(async () => {
  const { settings } = await chrome.storage.local.get("settings");
  if (!settings) await chrome.storage.local.set({ settings: DEFAULTS });
});