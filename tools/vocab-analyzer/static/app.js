// vocab-analyzer/app.js —— 前端:贴文本 → 分析 → 左文本(高亮+点词卡片)/ 右词汇面板(四排序)
const $ = (id) => document.getElementById(id);
const state = { text: "", words: [], byLemma: new Map(), sort: "learn", counts: {}, preheat: 1000 };

const STATUS_LABEL = { known: "认识", learning: "学习中", skipped: "忽略", new: "不认识" };
const BUCKET_COLOR = { "1-100": "var(--b1)", "101-500": "var(--b2)", "501-1000": "var(--b3)",
  "1001-3000": "var(--b4)", "3001-8000": "var(--b5)", "8001+": "var(--b6)", unknown: "var(--b6)" };

async function api(path, body) {
  const res = await fetch(path, body === undefined ? { cache: "no-store" } : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  const data = await res.json().catch(() => ({ ok: false, error: `HTTP ${res.status}` }));
  if (!res.ok || !data.ok) throw new Error(data.error || "请求失败");
  return data;
}

// ---------- 输入态 ----------
async function analyze() {
  const text = $("text-input").value.trim();
  if (!text) return alert("先粘贴一段文本");
  const btn = $("btn-analyze"); btn.disabled = true; btn.textContent = "分析中…";
  try {
    const data = await api("/api/analyze", { text });
    await savePreheat();
    state.text = text; state.words = data.words; state.counts = data.counts;
    state.byLemma = new Map(data.words.map((w) => [w.lemma, w]));
    $("input-view").hidden = true; $("reader").hidden = false; $("btn-back").hidden = false;
    renderText(); renderCounts(); renderVocab();
  } catch (e) { alert(e.message); }
  finally { btn.disabled = false; btn.textContent = "分析"; }
}

async function loadSettings() {
  try { const s = await api("/api/settings"); state.preheat = s.preheat_rank; $("preheat").value = s.preheat_rank; } catch {}
}
async function savePreheat() {
  const v = Number($("preheat").value) || 0;
  if (v === state.preheat) return;
  const s = await api("/api/settings", { preheat_rank: v });
  state.preheat = v;
  if (s.words) { state.words = s.words; state.byLemma = new Map(s.words.map((w) => [w.lemma, w])); state.counts = s.counts; }
}
async function loadRecent() {
  try {
    const d = await api("/api/texts");
    if (!d.texts.length) return;
    $("recent-wrap").hidden = false;
    $("recent-list").replaceChildren(...d.texts.map((t) => {
      const div = document.createElement("div"); div.className = "recent-item";
      div.innerHTML = `<span2>${esc(t.preview)}…</span2><span>${(t.size / 1024).toFixed(1)}k</span>`;
      div.onclick = async () => {
        const r = await api(`/api/texts/${t.id}/open`, {});
        state.text = r.text; state.words = r.words; state.counts = r.counts;
        state.byLemma = new Map(r.words.map((w) => [w.lemma, w]));
        $("input-view").hidden = true; $("reader").hidden = false; $("btn-back").hidden = false;
        renderText(); renderCounts(); renderVocab();
      };
      return div;
    }));
  } catch {}
}

// ---------- 文本渲染:按词切,每个词带状态 class ----------
const WORD_SPLIT = /([A-Za-z]+(?:'[A-Za-z]+)?)/g;
function renderText() {
  const html = state.text.split(/(\n+)/).map((line) => {
    if (/^\n+$/.test(line)) return line;
    return line.split(WORD_SPLIT).map((part) => {
      if (!/^[A-Za-z]/.test(part)) return esc(part);
      const key = lookupKey(part);
      const w = key && state.byLemma.get(key);
      const cls = w ? `w st-${w.status}` : "w";
      return `<span class="${cls}" data-lemma="${key || ""}">${esc(part)}</span>`;
    }).join("");
  }).join("");
  $("rich-text").innerHTML = html;
  $("rich-text").querySelectorAll(".w").forEach((el) => el.addEventListener("click", () => openCard(el.dataset.lemma, el)));
}
// 文本里的词形可能不是原形:用 forms 反查
function lookupKey(token) {
  const t = token.toLowerCase();
  if (state.byLemma.has(t)) return t;
  for (const [lemma, w] of state.byLemma) if (w.forms.includes(t)) return lemma;
  return t;
}

// ---------- 词汇面板 ----------
function renderCounts() {
  $("c-known").textContent = state.counts.known || 0;
  $("c-learning").textContent = state.counts.learning || 0;
  $("c-skipped").textContent = state.counts.skipped || 0;
  $("c-total").textContent = state.counts.known + state.counts.learning + state.counts.skipped + state.counts.new;
}

function renderVocab() {
  const list = $("vocab-list"); list.replaceChildren();
  const ws = state.words;
  if (state.sort === "learn") {
    const learn = ws.filter((w) => w.status === "learning" || w.status === "new");
    group(list, "● 学习中", learn.filter((w) => w.status === "learning"), "var(--learning)");
    const un = learn.filter((w) => w.status === "new");
    group(list, "● 不认识(按排名)", un, "var(--new)");
    group(list, "○ 已忽略", ws.filter((w) => w.status === "skipped"), "var(--skipped)");
  } else if (state.sort === "rank") {
    const order = ["1-100", "101-500", "501-1000", "1001-3000", "3001-8000", "8001+", "unknown"];
    for (const b of order) {
      const g = ws.filter((w) => w.bucket === b).sort((x, y) => (x.rank ?? 1e9) - (y.rank ?? 1e9));
      if (g.length) group(list, `● 排名 ${b}`, g, BUCKET_COLOR[b]);
    }
  } else if (state.sort === "count") {
    // 出现次数分档(模仿 LR):≥50 / ≥20 / ≥10 / ≥5 / 4 / 3 / 2 / 1
    const tiers = [[50, "≥50×"], [20, "≥20×"], [10, "≥10×"], [5, "≥5×"], [4, "4×"], [3, "3×"], [2, "2×"], [1, "1×"]];
    for (let i = 0; i < tiers.length; i++) {
      const [n, label] = tiers[i];
      const upper = i === 0 ? Infinity : tiers[i - 1][0];   // 该档上界(不含)
      const g = ws.filter((w) => w.count >= n && w.count < upper).sort((x, y) => (x.rank ?? 1e9) - (y.rank ?? 1e9));
      if (g.length) group(list, `● ${label}`, g, "var(--accent)");
    }
  } else {
    // A-Z
    const byLetter = new Map();
    for (const w of ws) { const L = w.lemma[0].toUpperCase(); if (!byLetter.has(L)) byLetter.set(L, []); byLetter.get(L).push(w); }
    for (const L of [...byLetter.keys()].sort()) {
      const row = document.createElement("div"); row.className = "alpha-row";
      row.innerHTML = `<span class="badge">${L}</span><span class="ws"></span>`;
      const wsEl = row.querySelector(".ws");
      byLetter.get(L).sort((x, y) => x.lemma.localeCompare(y.lemma)).forEach((w) => wsEl.append(wordEl(w)));
      list.append(row);
    }
  }
}
function group(list, title, ws, color) {
  if (!ws.length) return;
  const head = document.createElement("div"); head.className = "group-head";
  head.innerHTML = `<span class="dot" style="background:${color}"></span>${esc(title)}<span class="n">${ws.length}</span>`;
  list.append(head);
  // 档内按首字母分组(LR 效果):同首字母的词排在一行
  const byLetter = new Map();
  ws.forEach((w) => { const L = w.lemma[0].toUpperCase(); if (!byLetter.has(L)) byLetter.set(L, []); byLetter.get(L).push(w); });
  for (const L of [...byLetter.keys()].sort()) {
    const r = document.createElement("div"); r.className = "alpha-row";
    r.innerHTML = `<span class="badge">${L}</span><span class="ws"></span>`;
    byLetter.get(L).forEach((w) => r.querySelector(".ws").append(wordEl(w)));
    list.append(r);
  }
}
function wordEl(w) {
  const el = document.createElement("span");
  el.className = `vw st-${w.status}`; el.dataset.bucket = w.bucket; el.dataset.lemma = w.lemma;
  el.innerHTML = `${esc(w.lemma)}${w.count > 1 ? `<span class="cnt">${w.count}</span>` : ""}`;
  el.addEventListener("click", () => openCard(w.lemma, el));
  return el;
}

// ---------- 点词卡片 ----------
let currentLemma = "";
async function openCard(lemma, anchorEl) {
  const w = state.byLemma.get(lemma); if (!w) return;
  currentLemma = lemma;
  const card = $("word-card");
  const bucketLabel = w.rank ? `排名 ${w.rank.toLocaleString()} · ${w.bucket}` : "排名未知(低频/未收录)";
  card.innerHTML = `
    <div class="hd"><span class="lemma">${esc(w.lemma)}</span><span class="phon">${esc(w.phon || "")}</span>
      <span class="spk" title="有道真人发音(美音)">🔊</span></div>
    <div class="meta"><span class="rk">${bucketLabel}</span><span>本篇出现 ${w.count} 次</span>${w.pos ? `<span>${esc(w.pos)}</span>` : ""}${w.tag ? `<span>${esc(w.tag)}</span>` : ""}</div>
    <div class="trans">${esc(w.translation || "")}</div>
    ${w.forms.length > 1 ? `<div class="forms">文中词形:${w.forms.map(esc).join(", ")}</div>` : ""}
    <div class="acts">
      <button class="a-known ${w.status === "known" ? "on" : ""}" data-s="known">✓ 认识</button>
      <button class="a-learning ${w.status === "learning" ? "on" : ""}" data-s="learning">📖 学习中</button>
      <button class="a-skipped ${w.status === "skipped" ? "on" : ""}" data-s="skipped">⊘ 忽略</button>
      <button class="a-new ${w.status === "new" ? "on" : ""}" data-s="new">✗ 不认识</button>
    </div>`;
  card.querySelector(".spk").onclick = () => {
    const a = new Audio(`https://dict.youdao.com/dictvoice?audio=${encodeURIComponent(w.lemma)}&type=2`);
    a.play().catch(() => {});
  };
  card.querySelectorAll(".acts button").forEach((b) => b.onclick = () => mark(w.lemma, b.dataset.s));
  $("card-backdrop").hidden = false;
}
async function mark(lemma, status) {
  try {
    const r = await api("/api/mark", { lemma, status });
    const i = state.words.findIndex((w) => w.lemma === lemma);
    if (i >= 0 && r.word) { state.words[i] = r.word; state.byLemma.set(lemma, r.word); }
    state.counts = r.counts || state.counts;
    $("card-backdrop").hidden = true;
    renderCounts(); renderVocab(); renderText();
  } catch (e) { alert(e.message); }
}
$("card-backdrop").addEventListener("click", (e) => { if (e.target === $("card-backdrop")) $("card-backdrop").hidden = true; });
document.addEventListener("keydown", (e) => { if (e.key === "Escape") $("card-backdrop").hidden = true; });

// ---------- 排序标签 / 导航 ----------
$("tabs").addEventListener("click", (e) => {
  const b = e.target.closest("button"); if (!b) return;
  state.sort = b.dataset.sort;
  $("tabs").querySelectorAll("button").forEach((x) => x.classList.toggle("active", x === b));
  renderVocab();
});
$("btn-analyze").addEventListener("click", analyze);
$("btn-back").addEventListener("click", () => { $("reader").hidden = true; $("input-view").hidden = false; $("btn-back").hidden = true; });
$("preheat").addEventListener("change", async () => { await savePreheat(); if (state.text) { renderCounts(); renderVocab(); renderText(); } });

function esc(s) { return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;"); }

loadSettings(); loadRecent();
