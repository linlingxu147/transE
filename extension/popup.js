// transE 扩展弹窗：状态展示 + 开关 + 设置。翻译动作全部委托给内容脚本，
// 弹窗只发消息、读状态，不碰页面 DOM。
"use strict";

const $ = (id) => document.getElementById(id);
let tabId = null;
let settings = null;
let pageState = null;
let health = null;

const send = (m) => new Promise((res) => {
  chrome.runtime.sendMessage(m, (r) => { void chrome.runtime.lastError; res(r || null); });
});
const sendTab = (m) => new Promise((res) => {
  if (tabId == null) return res(null);
  chrome.tabs.sendMessage(tabId, m, (r) => { void chrome.runtime.lastError; res(r || null); });
});

function renderConn() {
  const el = $("conn");
  if (health && health.ok) {
    el.dataset.state = "ok";
    const eng = health.model || health.engine || "词表";
    const backend = health.backend ? " · " + String(health.backend).toUpperCase() : "";
    const loading = health.loading ? "（加载中）" : "";
    $("connText").textContent = eng + backend + loading;
    $("errBox").hidden = true;
  } else {
    el.dataset.state = "bad";
    $("connText").textContent = "未连接";
    $("errBox").hidden = false;
    $("errText").textContent = "连不上 " + (settings ? settings.bridgeUrl : "") +
      "：" + ((health && health.error) || "服务未启动");
  }
}

function renderState() {
  const t = $("toggle");
  if (!pageState || !pageState.ok) {
    $("main").hidden = true;
    $("unsupported").hidden = false;
    $("stats").textContent = "—";
    return;
  }
  $("main").hidden = false;
  $("unsupported").hidden = true;
  t.disabled = false;
  t.dataset.on = pageState.enabled ? "1" : "0";
  t.textContent = pageState.enabled ? "恢复原文" : "翻译本页";
  const s = pageState.stats || {};
  const parts = [];
  if (pageState.enabled) parts.push("已译 " + (s.segments || 0) + " 段");
  if (s.lastEngine) parts.push(s.lastEngine + " · " + Math.round(s.lastMs || 0) + "ms");
  if (health && health.ok && health.cache_entries != null) parts.push("缓存 " + health.cache_entries + " 条");
  $("stats").textContent = parts.join(" · ") || "就绪";
}

function renderSettings() {
  for (const b of $("modeSeg").querySelectorAll("button")) {
    b.classList.toggle("on", b.dataset.mode === settings.mode);
  }
  $("target").value = settings.target;
  $("selection").checked = !!settings.selection;
  $("bridgeUrl").value = settings.bridgeUrl;
}

async function refreshHealth() {
  health = await send({ type: "health" });
  renderConn();
}

async function init() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  tabId = tab && tab.id != null ? tab.id : null;
  const s = await send({ type: "getSettings" });
  settings = (s && s.settings) || {
    bridgeUrl: "http://127.0.0.1:18765", mode: "bilingual", target: "zh", selection: true,
  };
  renderSettings();
  pageState = await sendTab({ type: "getState" });
  renderState();
  await refreshHealth();
  renderState();
}

$("toggle").addEventListener("click", async () => {
  const r = await sendTab({ type: "toggle" });
  if (r && r.ok) {
    pageState = await sendTab({ type: "getState" });
    renderState();
  }
});

$("modeSeg").addEventListener("click", async (e) => {
  const b = e.target.closest("button[data-mode]");
  if (!b || b.dataset.mode === settings.mode) return;
  settings.mode = b.dataset.mode;
  renderSettings();
  await send({ type: "setSettings", patch: { mode: settings.mode } });
  // 内容脚本监听 storage 变化，自动恢复原文并按新模式重扫
});

$("target").addEventListener("change", async () => {
  settings.target = $("target").value;
  await send({ type: "setSettings", patch: { target: settings.target } });
});

$("selection").addEventListener("change", async () => {
  settings.selection = $("selection").checked;
  await send({ type: "setSettings", patch: { selection: settings.selection } });
});

$("saveUrl").addEventListener("click", async () => {
  const v = $("bridgeUrl").value.trim().replace(/\/+$/, "");
  // 只允许本机回环：与桌面版"模型来源白名单"同一思路，不接受任意远端
  if (!/^http:\/\/(127\.0\.0\.1|localhost)(:\d+)?$/.test(v)) {
    $("errBox").hidden = false;
    $("errText").textContent = "地址仅限 http://127.0.0.1:端口 或 http://localhost:端口";
    return;
  }
  settings.bridgeUrl = v;
  await send({ type: "setSettings", patch: { bridgeUrl: v } });
  await refreshHealth();
  renderState();
});

$("retry").addEventListener("click", async () => {
  await refreshHealth();
  const r = await sendTab({ type: "retry" });
  if (r && r.ok) pageState = await sendTab({ type: "getState" });
  renderState();
});

init();