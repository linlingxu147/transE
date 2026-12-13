// transE 内容脚本：DOM 文本 → 本地桥接 → 原位回填。
//
// 浏览器里拿得到 DOM，就不需要桌面版那条 OCR 链路；翻译决策链不变：
// 桥接那头还是 缓存 → 术语词表 → 本地模型 → 兜底。
//
// 两种渲染模式：
//   bilingual  双语对照（默认）：以"叶子块"为单位整段翻译，译文插在原文块末尾，
//              原文一个字符都不动，零破坏。
//   replace    原位替换：逐文本节点替换 nodeValue，元素/链接/事件全保留，
//              悬停显示原文（title）。段内混排链接会被拆成碎片分别翻译，
//              这是该模式的已知取舍（与桌面版"行内间隔过大就拆区域"同理）。
//
// 节流策略与桌面版同思路——少做无用功：
//   视口优先（IntersectionObserver 标热）→ 24 条/批、2 批并发 → 会话内缓存去重
//   → MutationObserver 防抖重扫 → SPA 换页检测。
(() => {
  "use strict";
  if (window.__transeCS) return;
  window.__transeCS = true;

  const HOST = location.hostname;
  const SITE_KEY = "site:" + HOST;
  const ACCENT = "#CE4A32";
  const DEFAULTS = { bridgeUrl: "http://127.0.0.1:18765", mode: "bilingual", target: "zh", selection: true };

  // ---------------- 过滤规则（移植 vision.should_translate / langdetect.detect） ----------------
  const SKIP_TAGS = new Set([
    "SCRIPT", "STYLE", "NOSCRIPT", "TEXTAREA", "INPUT", "SELECT", "OPTION",
    "CODE", "PRE", "KBD", "SAMP", "VAR", "TIME", "DATA", "SVG", "MATH", "CANVAS",
    "IFRAME", "OBJECT", "EMBED", "AUDIO", "VIDEO", "TEMPLATE", "HEAD", "META",
    "LINK", "TITLE", "BASE",
  ]);
  // 叶子块候选：这些标签且内部不再有块级子元素，才算一个翻译单元
  const LEAF_TAGS = new Set([
    "P", "LI", "H1", "H2", "H3", "H4", "H5", "H6", "TD", "TH", "DT", "DD",
    "BLOCKQUOTE", "FIGCAPTION", "SUMMARY", "DIV", "SECTION", "ARTICLE", "ASIDE",
    "HEADER", "FOOTER", "MAIN", "FIGURE", "DETAILS", "ADDRESS", "LABEL", "LEGEND",
    "CAPTION",
  ]);
  // 判断"还有没有块级孩子"用的选择器。button/input 视作行内：
  // <div><button>Save</button></div> 的 div 仍是叶子，按钮文案随块一起翻。
  const BLOCK_SEL = "p,div,section,article,aside,header,footer,main,nav,ul,ol,li," +
    "table,thead,tbody,tfoot,tr,td,th,caption,h1,h2,h3,h4,h5,h6,blockquote,figure," +
    "figcaption,form,fieldset,details,summary,dl,dt,dd,address,hr,pre,iframe," +
    "object,embed,video,audio,canvas,svg,math,template,noscript";

  const RE_KANA = /[\u3040-\u30ff]/g;
  const RE_HANG = /[\uac00-\ud7af\u1100-\u11ff\u3130-\u318f]/g;
  const RE_CJK = /[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]/g;
  const RE_CYR = /[\u0400-\u04ff]/g;
  const RE_LAT = /[A-Za-z\u00c0-\u024f]/g;
  const RE_LETTER = /[A-Za-z\u00c0-\u024f\u0400-\u04ff\u3040-\u30ff\uac00-\ud7af\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]/;
  const STOP = {
    fr: ["le", "la", "les", "des", "une", "est", "et", "pour", "dans", "avec", "sur", "qui"],
    de: ["der", "die", "das", "und", "ist", "nicht", "mit", "für", "auf", "ein", "eine"],
    es: ["el", "los", "las", "es", "y", "en", "por", "para", "con", "un", "una"],
  };

  function detectLang(t) {
    const s = t.trim();
    if (!s) return "";
    const visible = s.replace(/\s/g, "").length || 1;
    const n = (re) => (s.match(re) || []).length;
    const kana = n(RE_KANA), hang = n(RE_HANG), cjk = n(RE_CJK), cyr = n(RE_CYR), lat = n(RE_LAT);
    if (kana / visible > 0.08 || (kana && cjk && kana / visible > 0.02)) return "ja";
    if (hang / visible > 0.08) return "ko";
    if (cjk / visible > 0.3) return "zh";
    if (cyr / visible > 0.3) return "ru";
    if (lat / visible > 0.5) {
      const low = " " + s.toLowerCase().replace(/[^a-z\u00e0-\u00ff]+/g, " ") + " ";
      for (const lang of Object.keys(STOP)) {
        let hits = 0;
        for (const w of STOP[lang]) if (low.includes(" " + w + " ")) hits++;
        if (hits >= 2) return lang;
      }
      return "en";
    }
    return "";
  }

  function looksLikeCode(t) {
    if (/^\s*["']?[A-Za-z_][A-Za-z0-9_]*["']?\s*[:=]\s*\S/.test(t)) return true;
    if (/^\s*[{\[\]}\],;]+\s*$/.test(t)) return true;
    if ((t.match(/[A-Za-z]+_[A-Za-z0-9_]+/g) || []).length >= 2) return true;
    if (/<\/?[a-z][^>]*>/i.test(t)) return true;
    // 无空格超长单 token：路径 / 文件名 / 哈希
    if (!/\s/.test(t) && t.length > 24 && /^[A-Za-z0-9_\-./:]+$/.test(t)) return true;
    return false;
  }

  function shouldTranslate(text, target) {
    const t = text.trim();
    if (t.length < 2) return false;
    if (!RE_LETTER.test(t)) return false;                    // 纯数字/符号
    const det = detectLang(t);
    if (String(target).startsWith("zh")) {
      if (det === "zh") return false;                        // 已是中文
    } else {
      const cjk = (t.match(RE_CJK) || []).length + (t.match(RE_KANA) || []).length + (t.match(RE_HANG) || []).length;
      const alnum = (t.match(/[A-Za-z0-9]/g) || []).length;
      const visible = t.replace(/\s/g, "").length || 1;
      if (cjk === 0 && alnum / visible > 0.85) return false; // 目标非中文时纯拉丁不翻
    }
    if (t.length <= 4 && /[A-Z]/.test(t) && t === t.toUpperCase()) return false; // HP / LV / EXP
    if (looksLikeCode(t)) return false;
    if (/^(https?:\/\/|www\.)\S+$/i.test(t)) return false;
    if (/^[\w.+-]+@[\w-]+\.[\w.-]+$/.test(t)) return false;
    return true;
  }

  const normKey = (t) => t.replace(/\s+/g, " ").trim().toLowerCase();

  function chunkText(t) {
    // 桥接单条上限 2000 字符；超长按句界切段，译文按序拼回
    if (t.length <= 1800) return [t];
    const parts = [];
    let rest = t;
    while (rest.length > 1800) {
      const win = rest.slice(0, 1800);
      let idx = Math.max(
        win.lastIndexOf(". "), win.lastIndexOf("! "), win.lastIndexOf("? "),
        win.lastIndexOf("。"), win.lastIndexOf("！"), win.lastIndexOf("？"),
        win.lastIndexOf("\n"));
      if (idx < 600) idx = win.lastIndexOf(" ");
      if (idx < 200) idx = 1799;
      parts.push(rest.slice(0, idx + 1).trim());
      rest = rest.slice(idx + 1).trim();
    }
    if (rest) parts.push(rest);
    return parts.filter(Boolean);
  }

  // ---------------- 状态 ----------------
  let settings = { ...DEFAULTS };
  let enabled = false;
  let records = [];                       // 恢复记录：replace / bi / title
  let doneNodes = new WeakSet();          // 已处理文本节点（replace）
  let doneBlocks = new WeakSet();         // 已处理叶子块（bilingual）
  let replacedNodes = new WeakSet();      // 被我们改过值的节点（MO 过滤自写）
  let blockBi = new WeakMap();            // 叶子块 → 译文元素（重译时先撤旧的）
  let titledParents = new WeakMap();      // 父元素 → {prev, parts[]}（悬停原文）
  const sessionCache = new Map();         // normKey → 译文（会话级）
  let queue = [];                         // 待译段 {key,text,unit,idx,hot}
  const waiting = new Map();              // key → 同批等待的段（去重合并）
  let inflight = 0;
  let flushTimer = 0;
  let retryTimer = 0;
  let rescanTimer = 0;
  let failures = 0;
  // 单次翻译请求的等待上限：本地服务正常时最慢也在几秒内，15 秒不回包
  // 基本就是通道断了（后台被回收 / 扩展重载 / 桥接卡死）。
  const REQUEST_TIMEOUT_MS = 15000;
  let mo = null, io = null, spaTimer = 0;
  let observed = new WeakSet();
  const unitsByEl = new Map();
  let stats = { segments: 0, requests: 0, lastMs: 0, lastEngine: "" };
  let lastHref = location.href;
  let visCache = new Map();               // 单次扫描内的可见性 memo

  const msg = (m) => new Promise((resolve) => {
    try {
      chrome.runtime.sendMessage(m, (r) => {
        void chrome.runtime.lastError;    // 吞掉"接收端不存在"，统一走 r 判空
        resolve(r || null);
      });
    } catch (e) { resolve(null); }
  });
  const badge = (text, color) => msg({ type: "badge", text, color });

  function visible(el) {
    if (visCache.has(el)) return visCache.get(el);
    let ok = false;
    try {
      ok = el.getClientRects().length > 0
        && el.getAttribute("aria-hidden") !== "true"
        && getComputedStyle(el).visibility !== "hidden";
    } catch (e) { ok = false; }
    visCache.set(el, ok);
    return ok;
  }

  // ---------------- 扫描 ----------------
  function scan(root) {
    if (!enabled || !root || !root.isConnected) return;
    visCache = new Map();
    try {
      if (settings.mode === "replace") scanReplace(root);
      else scanBilingual(root);
    } finally {
      visCache = new Map();
    }
    flushSoon();
  }

  function scanReplace(root) {
    const w = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
      acceptNode(n) {
        if (doneNodes.has(n) || replacedNodes.has(n)) return NodeFilter.FILTER_REJECT;
        const p = n.parentElement;
        if (!p || SKIP_TAGS.has(p.tagName)) return NodeFilter.FILTER_REJECT;
        if (p.closest("[data-transe]")) return NodeFilter.FILTER_REJECT;
        if (p.isContentEditable) return NodeFilter.FILTER_REJECT;
        if (!visible(p)) return NodeFilter.FILTER_REJECT;
        if (!n.nodeValue || !n.nodeValue.trim()) return NodeFilter.FILTER_REJECT;
        return NodeFilter.FILTER_ACCEPT;
      },
    });
    while (w.nextNode()) {
      const n = w.currentNode;
      const m = n.nodeValue.match(/^(\s*)([\s\S]*?)(\s*)$/);
      const core = m[2];
      doneNodes.add(n);
      if (!shouldTranslate(core, settings.target)) continue;
      addUnit({ kind: "node", node: n, el: n.parentElement, wsPre: m[1], wsPost: m[3], texts: chunkText(core) });
    }
  }

  function blockText(el) {
    let out = "";
    const w = document.createTreeWalker(el, NodeFilter.SHOW_TEXT, {
      acceptNode(n) {
        const p = n.parentElement;
        if (!p || SKIP_TAGS.has(p.tagName) || p.closest("[data-transe]") || p.isContentEditable) {
          return NodeFilter.FILTER_REJECT;
        }
        if (!visible(p)) return NodeFilter.FILTER_REJECT;
        return NodeFilter.FILTER_ACCEPT;
      },
    });
    while (w.nextNode()) out += w.currentNode.nodeValue;
    return out.replace(/\s+/g, " ").trim();
  }

  function isLeafBlock(el) {
    if (el === document.body || el === document.documentElement) return false;
    if (el.closest("[data-transe]")) return false;
    if (SKIP_TAGS.has(el.tagName) || el.isContentEditable || !visible(el)) return false;
    if (!LEAF_TAGS.has(el.tagName)) return false;
    // 自己插的译文 div 不算块级孩子，否则重扫时叶子会被误判成容器。
    // 先 querySelector 快速失败（大容器带块级孩子时不必收集全部匹配）。
    const first = el.querySelector(BLOCK_SEL);
    if (first && !first.hasAttribute("data-transe")) return false;
    if (first) {
      for (const k of el.querySelectorAll(BLOCK_SEL)) {
        if (!k.hasAttribute("data-transe")) return false;
      }
    }
    return true;
  }

  function scanBilingual(root) {
    // 1) 叶子块：整段一个单元。acceptNode 里记录并 REJECT 子树，
    //    保证嵌套块各归各的单元，不会父子重复翻译。
    const leaves = [];
    let rootIsLeaf = false;
    if (root.nodeType === 1 && isLeafBlock(root)) {
      // MO 重扫的根可能本身就是叶子（TreeWalker 不会访问根节点）
      rootIsLeaf = true;
      if (!doneBlocks.has(root)) leaves.push(root);
    }
    if (!rootIsLeaf) {
      const w = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT, {
        acceptNode(el) {
          if (el.closest("[data-transe]")) return NodeFilter.FILTER_REJECT;
          if (SKIP_TAGS.has(el.tagName) || el.isContentEditable) return NodeFilter.FILTER_REJECT;
          if (!visible(el)) return NodeFilter.FILTER_REJECT;
          if (isLeafBlock(el)) {
            if (!doneBlocks.has(el)) leaves.push(el);
            return NodeFilter.FILTER_REJECT;
          }
          return NodeFilter.FILTER_SKIP;
        },
      });
      while (w.nextNode()) { /* 收集在 acceptNode 里完成 */ }
    }
    for (const el of leaves) {
      doneBlocks.add(el);
      const text = blockText(el);
      if (text.length < 2 || !shouldTranslate(text, settings.target)) continue;
      addUnit({ kind: "block", el, texts: chunkText(text) });
    }
    if (rootIsLeaf) return;
    // 2) 孤儿文本：非叶容器直挂的文本节点（<div>text<p>…</p></div> 里的 text），
    //    没有被任何叶子块覆盖，就地插行内小字对照。
    const tw = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
      acceptNode(n) {
        if (doneNodes.has(n)) return NodeFilter.FILTER_REJECT;
        const p = n.parentElement;
        if (!p || SKIP_TAGS.has(p.tagName) || p.closest("[data-transe]") || p.isContentEditable) {
          return NodeFilter.FILTER_REJECT;
        }
        if (!visible(p)) return NodeFilter.FILTER_REJECT;
        if (!n.nodeValue || !n.nodeValue.trim()) return NodeFilter.FILTER_REJECT;
        return NodeFilter.FILTER_ACCEPT;
      },
    });
    while (tw.nextNode()) {
      const n = tw.currentNode;
      let el = n.parentElement, covered = false;
      while (el && el !== document.body) {
        if (doneBlocks.has(el)) { covered = true; break; }
        el = el.parentElement;
      }
      if (covered) continue;
      doneNodes.add(n);
      const core = n.nodeValue.trim();
      if (!shouldTranslate(core, settings.target)) continue;
      addUnit({ kind: "inline", node: n, el: n.parentElement, texts: chunkText(core) });
    }
  }

  // ---------------- 队列 / 批量 ----------------
  function addUnit(u) {
    u.results = new Array(u.texts.length);
    u.remaining = u.texts.length;
    u.hot = false;
    for (let i = 0; i < u.texts.length; i++) {
      const key = normKey(u.texts[i]);
      const hit = sessionCache.get(key);
      if (hit !== undefined) {
        u.results[i] = hit;
        u.remaining--;
        continue;
      }
      queue.push({ key, text: u.texts[i], unit: u, idx: i, hot: false });
    }
    if (u.remaining === 0) { render(u); return; }
    // 视口优先：观察锚点元素， intersect 的标热，flush 时排前
    if (u.el && u.el.isConnected) {
      let list = unitsByEl.get(u.el);
      if (!list) { list = []; unitsByEl.set(u.el, list); }
      list.push(u);
      if (!observed.has(u.el) && io) { observed.add(u.el); io.observe(u.el); }
    }
    flushSoon();
  }

  function flushSoon() {
    if (!flushTimer) flushTimer = setTimeout(flush, 220);
  }

  function flush() {
    flushTimer = 0;
    if (!enabled || queue.length === 0) return;
    if (inflight >= 2) {
      // 并发满了。正常会由在飞请求的完成回调再 flush 一次，但那依赖对方
      // 一定回包——扩展重载后老页面的 sendMessage 回调永远不会来。这里
      // 重新排一次，加上下面的看门狗，队列不会因为并发占满而静止。
      flushSoon();
      return;
    }
    queue.sort((a, b) => (b.unit.hot ? 1 : 0) - (a.unit.hot ? 1 : 0));
    const keys = [];
    while (queue.length && keys.length < 24) {
      const e = queue.shift();
      if (e.unit.results[e.idx] !== undefined) continue;     // 等待期间已被同 key 批次解决
      if (!waiting.has(e.key)) { waiting.set(e.key, []); keys.push(e.key); }
      waiting.get(e.key).push(e);
    }
    if (!keys.length) { if (queue.length) flushSoon(); return; }
    inflight++;
    stats.requests++;
    const texts = keys.map((k) => waiting.get(k)[0].text);
    // 只结算一次：真实回包与看门狗抢同一个 settled。
    let settled = false;
    let watchdog = 0;
    const settle = (resp) => {
      if (settled) return;
      settled = true;
      clearTimeout(watchdog);
      inflight--;
      if (!resp || !resp.ok || !Array.isArray(resp.results)) {
        failures++;
        for (const k of keys) {                              // 回队，可重试
          const es = waiting.get(k) || [];
          waiting.delete(k);
          for (const e of es) if (e.unit.results[e.idx] === undefined) queue.push(e);
        }
        onError(resp && resp.error);
        scheduleRetry();
        return;
      }
      failures = 0;
      stats.lastMs = resp.ms || 0;
      stats.lastEngine = resp.engine || "";
      keys.forEach((k, i) => {
        const val = String(resp.results[i] || "").trim();
        const es = waiting.get(k) || [];
        waiting.delete(k);
        if (val) sessionCache.set(k, val);
        for (const e of es) {
          if (e.unit.results[e.idx] !== undefined) continue;
          e.unit.results[e.idx] = val || e.text;             // 空结果保原文
          e.unit.remaining--;
          if (e.unit.remaining === 0) render(e.unit);
        }
      });
      updateToast();
      if (queue.length) flushSoon();
    };
    // 看门狗：后台/桥接 15 秒不回包就按失败处理。扩展被重载或更新后，
    // 老页面里的 content script 还活着，但 sendMessage 的回调再也不会来——
    // 没有这一道，inflight 会永久占住 2 个并发位，译文停在半译且无任何提示。
    watchdog = setTimeout(() => settle(null), REQUEST_TIMEOUT_MS);
    msg({ type: "translate", texts, target: settings.target }).then(settle);
  }

  // 桥接掉线/超时之后必须自己回来：失败分支只把条目放回队列，下一次 flush
  // 原本要靠 MutationObserver 或 SPA 换页触发——页面静止时这两个都不会发生，
  // 译文就永远停在"半译"。退避是为了别在桌面版没开时每 220ms 打一次请求。
  function scheduleRetry() {
    if (retryTimer) return;
    const wait = Math.min(30000, 800 * Math.pow(2, Math.min(failures - 1, 5)));
    retryTimer = setTimeout(() => { retryTimer = 0; flushSoon(); }, wait);
  }

  function onError(err) {
    badge("!", "#B3261E");
    const hint = failures >= 2
      ? "连不上本地翻译服务：请启动 transE 桌面版，或双击 run_bridge.bat。点击本条重试。"
      : "翻译失败：" + (err || "未知错误") + "（点击重试）";
    toast(hint, "error", 0);
  }

  // ---------------- 渲染 / 恢复 ----------------
  // 译文元素被移除后，对应的恢复记录也失效；不清掉会让 records
  // 在长页面/频繁重扫里无限增长。
  function forgetRecord(el) {
    records = records.filter((r) => !(r.kind === "bi" && r.el === el));
  }

  function render(u) {
    if (!enabled) return;
    const sep = String(settings.target).startsWith("zh") ? "" : " ";
    const val = u.results.join(sep).trim();
    if (!val) return;
    if (normKey(val) === normKey(u.texts.join(" "))) return;  // 引擎判定保持原文
    if (u.kind === "node") {
      if (!u.node.isConnected) return;
      records.push({ kind: "replace", node: u.node, original: u.node.nodeValue });
      replacedNodes.add(u.node);
      u.node.nodeValue = u.wsPre + val + u.wsPost;
      const p = u.node.parentElement;
      if (p) {                                               // 悬停原文
        let rec = titledParents.get(p);
        if (!rec) {
          rec = { prev: p.getAttribute("title"), parts: [] };
          titledParents.set(p, rec);
          records.push({ kind: "title", el: p, prev: rec.prev });
        }
        rec.parts.push(u.texts.join(" "));
        p.setAttribute("title", rec.parts.join(" / "));
      }
      stats.segments++;
    } else if (u.kind === "block") {
      if (!u.el.isConnected) return;
      const old = blockBi.get(u.el);
      if (old) { old.remove(); forgetRecord(old); }
      const d = document.createElement("div");
      d.className = "transe-bi";
      d.setAttribute("data-transe", "1");
      d.textContent = val;
      u.el.appendChild(d);
      blockBi.set(u.el, d);
      records.push({ kind: "bi", el: d });
      stats.segments++;
    } else {                                                 // inline 孤儿
      if (!u.node.isConnected) return;
      const s = document.createElement("span");
      s.className = "transe-bi-inline";
      s.setAttribute("data-transe", "1");
      s.textContent = val;
      u.node.parentNode.insertBefore(s, u.node.nextSibling);
      records.push({ kind: "bi", el: s });
      stats.segments++;
    }
  }

  function restoreAll() {
    for (const r of records) {
      try {
        if (r.kind === "replace") {
          r.node.nodeValue = r.original;
        } else if (r.kind === "bi") {
          r.el.remove();
        } else if (r.kind === "title") {
          if (r.prev === null) r.el.removeAttribute("title");
          else r.el.setAttribute("title", r.prev);
        }
      } catch (e) { /* 节点已被页面移除，忽略 */ }
    }
    records = [];
    doneNodes = new WeakSet();
    doneBlocks = new WeakSet();
    replacedNodes = new WeakSet();
    blockBi = new WeakMap();
    titledParents = new WeakMap();
    unitsByEl.clear();
    queue = [];
    waiting.clear();
    stats.segments = 0;
  }

  // ---------------- 观察器 ----------------
  function startObservers() {
    if (!io) {
      io = new IntersectionObserver((entries) => {
        let touched = false;
        for (const en of entries) {
          if (!en.isIntersecting) continue;
          const list = unitsByEl.get(en.target);
          if (list) for (const u of list) u.hot = true;
          touched = true;
        }
        if (touched) flushSoon();
      }, { rootMargin: "300px 0px" });
    }
    if (!mo) {
      mo = new MutationObserver((muts) => {
        if (!enabled) return;
        const roots = new Set();
        // 原文变了：撤销该链路上叶子块的旧译文，从最上层失效块重扫
        const invalidate = (el) => {
          let top = null;
          while (el && el !== document.body) {
            if (doneBlocks.has(el)) {
              doneBlocks.delete(el);
              const old = blockBi.get(el);
              if (old) { old.remove(); blockBi.delete(el); forgetRecord(old); }
              top = el;
            }
            el = el.parentElement;
          }
          if (top) roots.add(top);
        };
        for (const m of muts) {
          if (m.type === "childList") {
            for (const n of m.addedNodes) {
              if (n.nodeType === 1) {
                if (n.closest("[data-transe]")) continue;    // 自写过滤
                invalidate(n.parentElement);
                roots.add(n);
              } else if (n.nodeType === 3 && n.parentElement && !n.parentElement.closest("[data-transe]")) {
                invalidate(n.parentElement);
                roots.add(n.parentElement);
              }
            }
            for (const n of m.removedNodes) {
              if (n.nodeType === 1 && n.hasAttribute("data-transe")) continue;
              const p = n.parentNode || m.target;
              if (p && p.nodeType === 1 && !p.closest("[data-transe]")) {
                invalidate(p);
                roots.add(p);
              }
            }
          } else if (m.type === "characterData") {
            const n = m.target;
            if (replacedNodes.has(n)) continue;              // 自写过滤
            const p = n.parentElement;
            if (!p || p.closest("[data-transe]")) continue;
            invalidate(p);
            doneNodes.delete(n);
            roots.add(p);
          }
        }
        if (roots.size) {
          clearTimeout(rescanTimer);
          rescanTimer = setTimeout(() => {
            for (const r of roots) if (r.isConnected) scan(r);
          }, 350);
        }
      });
    }
    mo.observe(document.body, { childList: true, subtree: true, characterData: true });
    if (!spaTimer) {
      spaTimer = setInterval(() => {                         // SPA 换页兜底
        if (location.href === lastHref) return;
        lastHref = location.href;
        if (!enabled) return;
        restoreAll();
        scan(document.body);
      }, 1200);
    }
  }

  function stopObservers() {
    if (mo) mo.disconnect();
    if (io) io.disconnect();
    observed = new WeakSet();      // disconnect 后旧标记作废，重开时要重新 observe
    if (spaTimer) { clearInterval(spaTimer); spaTimer = 0; }
    clearTimeout(rescanTimer);
    clearTimeout(flushTimer);
    flushTimer = 0;
    clearTimeout(retryTimer);
    retryTimer = 0;
  }

  // ---------------- 开关 ----------------
  async function enable() {
    if (enabled) return;
    enabled = true;
    chrome.storage.local.set({ [SITE_KEY]: true });
    badge("译", ACCENT);
    toast("transE · 正在连接本地引擎…", "busy", 0);
    const h = await msg({ type: "health" });
    if (!h || !h.ok) {
      onError(h && h.error);
      return;                                                // 保持 enabled，弹窗可重试/关闭
    }
    toast("transE · 引擎就绪（" + (h.model || h.engine || "词表") + "）", "busy", 1600);
    startObservers();
    scan(document.body);
  }

  function disable() {
    if (!enabled) return;
    enabled = false;
    chrome.storage.local.set({ [SITE_KEY]: false });
    stopObservers();
    restoreAll();
    hideToast();
    badge("");
    toast("已恢复原文", "ok", 1400);
  }

  // ---------------- 浮条 ----------------
  let toastEl = null, toastTimer = 0;
  function toast(text, kind, ms) {
    if (!toastEl) {
      toastEl = document.createElement("div");
      toastEl.className = "transe-toast";
      toastEl.setAttribute("data-transe", "1");
      toastEl.addEventListener("click", () => {
        if (toastEl.getAttribute("data-kind") === "error") {
          failures = 0;
          hideToast();
          if (enabled) { startObservers(); scan(document.body); flushSoon(); }
        } else hideToast();
      });
      document.documentElement.appendChild(toastEl);
    }
    toastEl.textContent = text;
    toastEl.setAttribute("data-kind", kind || "ok");
    toastEl.style.display = "block";
    clearTimeout(toastTimer);
    if (ms > 0) toastTimer = setTimeout(hideToast, ms);
  }
  function hideToast() {
    if (toastEl) toastEl.style.display = "none";
    clearTimeout(toastTimer);
  }
  function updateToast() {
    if (!enabled) return;
    if (queue.length || inflight) {
      toast("transE · 翻译中，已完成 " + stats.segments + " 段", "busy", 0);
    } else {
      toast("transE · 本页完成 " + stats.segments + " 段", "ok", 1500);
    }
  }

  // ---------------- 划词翻译 ----------------
  let selBtn = null, bubble = null;
  function hideSelWidgets() {
    if (selBtn) { selBtn.remove(); selBtn = null; }
    if (bubble) { bubble.remove(); bubble = null; }
  }
  function clampPos(x, y, w, h) {
    return [
      Math.max(8, Math.min(x, window.innerWidth - w - 8)),
      Math.max(8, Math.min(y, window.innerHeight - h - 8)),
    ];
  }
  function showSelButton(rect, text) {
    hideSelWidgets();
    selBtn = document.createElement("button");
    selBtn.className = "transe-sel-btn";
    selBtn.setAttribute("data-transe", "1");
    selBtn.textContent = "译";
    selBtn.title = "用 transE 翻译选中文字";
    const [x, y] = clampPos(rect.right + 6, rect.top - 2, 26, 26);
    selBtn.style.left = x + "px";
    selBtn.style.top = y + "px";
    selBtn.addEventListener("mousedown", (e) => { e.preventDefault(); e.stopPropagation(); });
    selBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      const r = selBtn.getBoundingClientRect();
      selBtn.remove(); selBtn = null;
      showBubble(r.left, r.bottom + 6, text);
    });
    document.documentElement.appendChild(selBtn);
  }
  function showBubble(x, y, text) {
    if (bubble) bubble.remove();
    bubble = document.createElement("div");
    bubble.className = "transe-bubble";
    bubble.setAttribute("data-transe", "1");
    const src = document.createElement("div");
    src.className = "transe-bubble-src";
    src.textContent = text;
    const out = document.createElement("div");
    out.className = "transe-bubble-out";
    out.setAttribute("data-state", "loading");
    out.textContent = "翻译中…";
    const xBtn = document.createElement("button");
    xBtn.className = "transe-bubble-x";
    xBtn.textContent = "×";
    xBtn.addEventListener("click", (e) => { e.stopPropagation(); hideSelWidgets(); });
    bubble.append(src, out, xBtn);
    const [px, py] = clampPos(x, y, 340, 140);
    bubble.style.left = px + "px";
    bubble.style.top = py + "px";
    document.documentElement.appendChild(bubble);
    msg({ type: "translate", texts: chunkText(text), target: settings.target }).then((resp) => {
      if (!bubble) return;
      if (!resp || !resp.ok) {
        out.setAttribute("data-state", "error");
        out.textContent = "失败：" + ((resp && resp.error) || "连不上本地服务") + "。请启动 transE 桌面版或 run_bridge.bat。";
        return;
      }
      out.removeAttribute("data-state");
      const sep = String(settings.target).startsWith("zh") ? "" : " ";
      out.textContent = resp.results.join(sep).trim();
      stats.lastMs = resp.ms || 0;
      stats.lastEngine = resp.engine || "";
    });
  }
  document.addEventListener("mouseup", (e) => {
    if (!settings.selection) return;
    if (e.target && e.target.closest && e.target.closest("[data-transe]")) return;
    setTimeout(() => {
      const sel = window.getSelection();
      const text = sel ? String(sel).trim() : "";
      if (!text || text.length < 2 || text.length > 2000 || !shouldTranslate(text, settings.target)) {
        if (selBtn) { selBtn.remove(); selBtn = null; }
        return;
      }
      let rect;
      try { rect = sel.getRangeAt(0).getBoundingClientRect(); } catch (err) { return; }
      if (!rect || (rect.width === 0 && rect.height === 0)) return;
      showSelButton(rect, text);
    }, 10);
  });
  document.addEventListener("mousedown", (e) => {
    if (e.target && e.target.closest && e.target.closest("[data-transe]")) return;
    hideSelWidgets();
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") hideSelWidgets();
  });
  window.addEventListener("scroll", () => { if (selBtn) { selBtn.remove(); selBtn = null; } }, { capture: true, passive: true });

  // ---------------- 消息 / 设置同步 ----------------
  chrome.runtime.onMessage.addListener((m, sender, sendResponse) => {
    if (m.type === "toggle") {
      if (enabled) disable(); else enable();
      sendResponse({ ok: true, enabled });
    } else if (m.type === "getState") {
      sendResponse({ ok: true, supported: true, enabled, host: HOST, mode: settings.mode, target: settings.target, stats });
    } else if (m.type === "retry") {
      failures = 0;
      if (enabled) { startObservers(); scan(document.body); flushSoon(); }
      sendResponse({ ok: true, enabled });
    } else {
      sendResponse({ ok: false, error: "unknown" });
    }
    return false;
  });

  chrome.storage.onChanged.addListener((changes, area) => {
    if (area !== "local") return;
    if (changes.settings) {
      const next = { ...DEFAULTS, ...(changes.settings.newValue || {}) };
      const langChanged = next.target !== settings.target;
      const modeChanged = next.mode !== settings.mode;
      const urlChanged = next.bridgeUrl !== settings.bridgeUrl;
      settings = next;
      if (urlChanged) { sessionCache.clear(); failures = 0; if (enabled) flushSoon(); }
      if (langChanged) sessionCache.clear();
      if ((modeChanged || langChanged) && enabled) {
        restoreAll();
        scan(document.body);
      }
      if (!settings.selection) hideSelWidgets();
    }
    // 站点开关只在页面加载时读取（记住站点），不做跨标签页实时联动：
    // 同站开五个标签，在一个里点翻译不该把另外四个也翻了。
  });

  // ---------------- 启动 ----------------
  chrome.storage.local.get(null, (items) => {
    settings = { ...DEFAULTS, ...((items && items.settings) || {}) };
    if (items && items[SITE_KEY]) enable();                  // 记住站点：上次开过就自动翻
  });
})();
