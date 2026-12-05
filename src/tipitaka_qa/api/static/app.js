"use strict";

const $ = (sel, el = document) => el.querySelector(sel);
const messagesEl = $("#messages");
const input = $("#q");
const sendBtn = $("#send");

const EXAMPLES = [
  "โกรธง่าย ต้องทำยังไง",
  "สติปัฏฐาน ๔ มีอะไรบ้าง",
  "เวรย่อมระงับด้วยอะไร",
];
const STATUS_LABEL = {
  verified: "อ่านตัวบทแล้ว",
  outline: "อ้างทั้งหมวด (ตรงกับโครงสร้าง)",
  seen: "เห็นเพียงบางส่วน",
  unread: "ไม่ได้เปิดอ่าน",
  invalid: "ไม่มีอยู่จริง",
};
// line icons (one set: 24 grid, 1.6 stroke, text colour)
const ICON = {
  soundOn: '<svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M11 5 6 9H3v6h3l5 4z"/><path d="M15.5 8.5a5 5 0 0 1 0 7M18.5 5.5a9 9 0 0 1 0 13"/></svg>',
  soundOff: '<svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M11 5 6 9H3v6h3l5 4z"/><path d="m16 9 6 6M22 9l-6 6"/></svg>',
  book: '<svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 6.5C10 5 7 4.5 3 5v13c4-.5 7 0 9 1.5 2-1.5 5-2 9-1.5V5c-4-.5-7 0-9 1.5zM12 6.5v13"/></svg>',
};
const state = { history: [], busy: false, cards: {} };
const welcomeHTML = $("#welcome").outerHTML;

// ---------- helpers ----------
function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
}
function md(text) {
  if (window.marked && window.DOMPurify) {
    return DOMPurify.sanitize(marked.parse(text, { breaks: true, gfm: true }));
  }
  return esc(text).replace(/\n/g, "<br>");   // CDN unavailable: plain text
}
function keyLabel(key) {
  return "ข้อ " + key.split(":")[1].replace("-", "–");
}
function pathText(card) {
  return (card.path && card.path.length ? card.path : [card.sutta, ...(card.section_path || [])])
    .filter(Boolean).join(" › ");
}
function unitName(card) {
  // Units without a sutta name in the source are named after their วรรค ("อนนุสสุตวรรคที่ ๔"):
  // put the นิกาย / book in front so readers know where it is.
  const ctx = card.context || [];
  if (card.sutta && ctx.length && ctx[ctx.length - 1] === card.sutta) {
    return `${ctx[0].split(" ")[0]} · ${card.sutta}`;
  }
  return card.sutta;
}
function citeLabel(card) {
  const num = card.citation.replace(/^เล่ม\s*\d+\s*/, "");          // "ข้อ 274" or "พุทธวงศ์ ข้อ 5"
  const name = unitName(card);
  if (!name) return num;
  return num.startsWith("ข้อ") ? `${name} ${num}` : `${name} · ${num}`;
}
function pages(a, b) {
  if (!a) return "";
  return "หน้า " + a + (b && b !== a ? "–" + b : "");
}
function nearBottom() {
  return messagesEl.scrollHeight - messagesEl.scrollTop - messagesEl.clientHeight < 120;
}
function scrollDown(force = false) {
  if (force || nearBottom()) messagesEl.scrollTop = messagesEl.scrollHeight;
}

function chip(key, card) {
  const status = card ? card.status : "pending";
  const title = card ? `${card.citation} · ${pathText(card)} · ${STATUS_LABEL[card.status] || card.status_label}` : key;
  // "มหาสติปัฏฐานสูตร ข้อ 274" / "สุเมธกถา · พุทธวงศ์ ข้อ 5": always say which sutta it comes from
  const label = card ? citeLabel(card) : keyLabel(key);
  return `<button type="button" class="cite s-${status}" data-open="${esc(key)}" title="${esc(title)}">${esc(label)}</button>`;
}

function groupChips(keys, cards) {
  const groups = [];
  for (const k of [...new Set(keys)]) {
    const c = cards[k];
    const name = c ? unitName(c) || c.citation : k;
    const g = groups.find((x) => x.name === name);
    if (g) g.keys.push(k); else groups.push({ name, keys: [k] });
  }
  return groups.map((g) => {
    if (g.keys.length === 1) return chip(g.keys[0], cards[g.keys[0]]);
    // worst status of the group decides the colour; the chip opens the first passage
    const order = ["invalid", "unread", "seen", "outline", "verified"];
    const status = g.keys.map((k) => cards[k]?.status || "pending").sort((a, b) => order.indexOf(a) - order.indexOf(b))[0];
    const nums = g.keys.map((k) => k.split(":")[1].replace("-", "–")).join(", ");
    const title = g.keys.map((k) => cards[k]?.citation || k).join(" · ");
    return `<button type="button" class="cite s-${status}" data-open="${esc(g.keys[0])}" title="${esc(title)}">${esc(g.name)} ข้อ ${esc(nums)}</button>`;
  }).join("");
}

// ---------- SSE over fetch (POST) ----------
async function* readSSE(response) {
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    let i;
    while ((i = buf.indexOf("\n\n")) >= 0) {
      const raw = buf.slice(0, i);
      buf = buf.slice(i + 2);
      let event = "message";
      let data = "";
      for (const line of raw.split("\n")) {
        if (line.startsWith("event:")) event = line.slice(6).trim();
        else if (line.startsWith("data:")) data += line.slice(5).trim();
      }
      if (data) yield { event, data: JSON.parse(data) };
    }
  }
}

// ---------- chat ----------
function addUser(text) {
  const el = document.createElement("div");
  el.className = "msg user";
  el.innerHTML = `<div class="bubble">${esc(text)}</div>`;
  messagesEl.append(el);
}

function addBot() {
  const el = document.createElement("div");
  el.className = "msg bot";
  el.innerHTML = `
    <div class="card">
      <details class="steps" open><summary>กำลังค้นคว้า…</summary><ol></ol></details>
      <div class="answer"><span class="typing">กำลังค้นตัวบท</span></div>
      <div class="sources" hidden></div>
      <div class="warnings"></div>
    </div>`;
  messagesEl.append(el);
  return {
    steps: $(".steps", el), stepList: $(".steps ol", el), answer: $(".answer", el),
    sources: $(".sources", el), warnings: $(".warnings", el),
  };
}

let draftFrame = 0;
function showDraft(ui, draft) {
  cancelAnimationFrame(draftFrame);
  draftFrame = requestAnimationFrame(() => {
    // citations show as grey "pending" chips until the verifier has checked them
    ui.answer.innerHTML = md(draft).replace(/\[เล่ม\s*[0-9๐-๙]+\s*ข้อ[^\]]*\]/g, (m) => `<span class="cite">${m.slice(1, -1)}</span>`);
    scrollDown();
  });
}

function renderFinal(ui, d) {
  cancelAnimationFrame(draftFrame);
  ui.answer.classList.remove("checking");
  Object.assign(state.cards, d.cards);
  // adjacent citations become one chip per sutta: "มหาสติปัฏฐานสูตร ข้อ 274, 275"
  ui.answer.innerHTML = md(d.answer).replace(/(?:⟦\d+⟧\s*)+/g, (run) => {
    const keys = [...run.matchAll(/⟦(\d+)⟧/g)].flatMap((m) => d.citations[Number(m[1])] || []);
    return groupChips(keys, d.cards) + " ";
  });

  const n = ui.stepList.children.length;
  ui.steps.querySelector("summary").textContent = n ? `ดูขั้นตอนการค้น (${n} ขั้น)` : "ตอบโดยไม่ได้ค้นตัวบท";
  ui.steps.open = false;

  const keys = Object.keys(d.cards);
  if (keys.length) {
    ui.sources.hidden = false;
    ui.sources.innerHTML = `<details><summary>แหล่งอ้างอิง (${keys.length}) — กดเพื่อดู</summary><ul>` + keys.map((k) => {
      const c = d.cards[k];
      return `<li>${chip(k, c)}<span class="where"><span class="status s-${esc(c.status)}">${esc(STATUS_LABEL[c.status] || c.status_label)}</span><br><small>${esc(pathText(c))}</small></span></li>`;
    }).join("") + "</ul></details>";
  }
  if (d.warnings.length) {
    ui.warnings.innerHTML = "<strong>ข้อสังเกตจากระบบตรวจอ้างอิง</strong><ul>" +
      d.warnings.map((w) => `<li>${esc(w)}</li>`).join("") + "</ul>";
  }
}

// ---------- an answer whose stream dropped (a phone put the browser to sleep): fetch it by its job id ----------
const PENDING = "pendingAsk";
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const whenVisible = () => document.visibilityState === "visible" ? Promise.resolve() : new Promise((r) => {
  const f = () => { if (document.visibilityState === "visible") { document.removeEventListener("visibilitychange", f); r(); } };
  document.addEventListener("visibilitychange", f);
});
function savePending(p) { try { localStorage.setItem(PENDING, JSON.stringify(p)); } catch { /* storage unavailable */ } }
function clearPending() { try { localStorage.removeItem(PENDING); } catch { /* ignore */ } }
function showSteps(ui, steps) {
  ui.stepList.replaceChildren(...steps.map((s) => { const li = document.createElement("li"); li.textContent = s.text; return li; }));
}

// asks the server for the job's answer until it is done; waits while the page is hidden, retries when the network fails
async function recover(ui, p) {
  ui.answer.innerHTML = '<span class="typing">กำลังดึงคำตอบที่ค้นค้างไว้</span>';
  for (let tries = 0; tries < 40; tries++) {
    await whenVisible();
    let d;
    try {
      const res = await fetch(`/api/chat/${p.id}`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ question: p.question, history: p.history }),
      });
      if (res.status === 404) throw new Error((await res.json().catch(() => ({}))).detail || "คำตอบนี้หมดอายุแล้ว กรุณาถามใหม่");
      if (!res.ok) { await sleep(3000); continue; }
      d = await res.json();
    } catch (e) {
      if (e instanceof TypeError) { await sleep(3000); continue; }   // the network: try again
      throw e;
    }
    if (d.steps?.length) showSteps(ui, d.steps);
    if (d.status === "done") return d.final;
    if (d.status === "error") throw new Error(d.error || "เกิดข้อผิดพลาด");
  }
  throw new Error("ยังไม่ได้คำตอบ กรุณาลองใหม่");
}

function setBusy(busy) {
  state.busy = busy;
  sendBtn.disabled = busy;
  sendBtn.textContent = busy ? "กำลังค้น…" : "ถาม";
}

async function ask(question) {
  question = question.trim();
  if (!question || state.busy) return;
  setBusy(true);
  $("#welcome")?.remove();
  addUser(question);
  const ui = addBot();
  scrollDown(true);
  let draft = "", pending = null, serverError = false;
  const history = state.history.slice(-8);
  try {
    const res = await fetch("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question, history }),
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(typeof err.detail === "string" ? err.detail : `เชื่อมต่อไม่สำเร็จ (${res.status})`);
    }
    let finished = false;
    for await (const ev of readSSE(res)) {
      if (ev.event === "job") {
        pending = { id: ev.data.id, question, history, at: Date.now() };
        savePending(pending);
      } else if (ev.event === "step") {
        const li = document.createElement("li");
        li.textContent = ev.data.text;
        ui.stepList.append(li);
        if (ev.data.tool === "notice" && draft.trim()) {
          // the draft is being checked against the scripture: keep it visible until the checked version arrives
          ui.answer.classList.add("checking");
          ui.answer.dataset.note = ev.data.text;
        } else {
          ui.answer.innerHTML = '<span class="typing">กำลังค้นตัวบท</span>';
        }
        draft = "";
        scrollDown();
      } else if (ev.event === "token") {
        ui.answer.classList.remove("checking");
        draft += ev.data.text;
        showDraft(ui, draft);
      } else if (ev.event === "final") {
        renderFinal(ui, ev.data);
        state.history.push({ role: "user", content: question }, { role: "assistant", content: ev.data.history_text });
        finished = true;
      } else if (ev.event === "error") {
        serverError = true;
        throw new Error(ev.data.message);
      }
    }
    if (!finished) throw new Error("การเชื่อมต่อขาดก่อนได้คำตอบ กรุณาลองใหม่");
    clearPending();
  } catch (e) {
    cancelAnimationFrame(draftFrame);
    // the stream dropped but the server is still writing: fetch the answer by its job id
    if (pending && !serverError) await finishPending(ui, pending);
    else showFailure(ui, e);
  } finally {
    setBusy(false);
    scrollDown();
    loadStats();
  }
}

function showFailure(ui, e) {
  ui.answer.classList.remove("checking");
  ui.answer.innerHTML = `<p class="error">${esc(e.message || "เกิดข้อผิดพลาด")}</p>`;
  ui.steps.querySelector("summary").textContent = "ไม่สำเร็จ";
}

async function finishPending(ui, p) {
  try {
    const d = await recover(ui, p);
    renderFinal(ui, d);
    state.history.push({ role: "user", content: p.question }, { role: "assistant", content: d.history_text });
  } catch (e) {
    showFailure(ui, e);
  }
  clearPending();
}

// a question asked before the page was closed or reloaded (within 15 minutes): show it and fetch its answer
async function resumePending() {
  let p = null;
  try { p = JSON.parse(localStorage.getItem(PENDING) || "null"); } catch { /* ignore */ }
  if (!p || !p.id || Date.now() - (p.at || 0) > 15 * 60 * 1000) { clearPending(); return; }
  setBusy(true);
  $("#welcome")?.remove();
  state.history = p.history || [];
  addUser(p.question);
  const ui = addBot();
  scrollDown(true);
  await finishPending(ui, p);
  setBusy(false);
  scrollDown();
  loadStats();
}

// ---------- reader ----------
const reader = $("#reader");
const readerBody = $("#reader-body");

async function openReader(key) {
  reader.hidden = false;
  $("#reader-title").textContent = keyLabel(key);
  readerBody.innerHTML = '<p class="muted">กำลังโหลด…</p>';
  readerBody.scrollTop = 0;
  let res;
  try {
    res = await fetch(`/api/passage/${encodeURIComponent(key)}`);
  } catch {
    readerBody.innerHTML = '<p class="error">โหลดไม่สำเร็จ</p>';
    return;
  }
  if (!res.ok) {
    const flagged = state.cards[key]?.status === "invalid";
    readerBody.innerHTML = `<p class="error">${res.status === 404 ? "ไม่พบข้อนี้ในฐานข้อมูล" : "โหลดไม่สำเร็จ"}</p>` +
      (flagged ? '<p class="muted">อ้างอิงนี้ถูกระบบตรวจตั้งธงไว้ว่าไม่มีอยู่จริง</p>' : "");
    return;
  }
  const d = await res.json();
  if (d.kind === "range") renderRange(d); else renderPassage(d);
}

function statusBadge(key) {
  const c = state.cards[key];
  return c && c.status !== "invalid" ? `<span class="badge s-${c.status}">${esc(STATUS_LABEL[c.status])}</span>` : "";
}

function outlineHTML(d) {
  if (!d.outline || !d.outline.length) return "";
  const pre = d.key.split(":")[0];   // "10" or "33.2"
  const items = d.outline.map((o) => {
    const key = o.start_para === o.end_para ? `${pre}:${o.start_para}` : `${pre}:${o.start_para}-${o.end_para}`;
    const cur = d.para_no >= o.start_para && d.para_no <= o.end_para ? " current" : "";
    const sub = o.kind === "pabba" ? " sub" : "";
    return `<li class="${sub}${cur}"><button type="button" data-open="${key}">${esc(o.title)}</button><span>ข้อ ${o.start_para}${o.end_para !== o.start_para ? "–" + o.end_para : ""}</span></li>`;
  }).join("");
  return `<details class="outline" open><summary>โครงสร้าง${esc(d.sutta.title)}</summary><ul>${items}</ul></details>`;
}

function crumbsHTML(path, volume) {
  return `<div class="crumbs"><button type="button" class="linklike" data-toc="${volume}">เล่ม ${volume}</button> › ` +
    path.map(esc).join(" › ") + "</div>";
}

function renderPassage(d) {
  $("#reader-title").textContent = d.sutta.title;
  const meta = [pages(d.page_start, d.page_end), d.sutta.nikaya_no ? `ลำดับในนิกาย: สูตรที่ ${d.sutta.nikaya_no}` : ""]
    .filter(Boolean).join(" · ");
  const prev = d.prev ? `<button type="button" class="ghost" data-open="${d.prev.ref}">← ${esc(keyLabel(d.prev.ref))}</button>` : "";
  const next = d.next ? `<button type="button" class="ghost next" data-open="${d.next.ref}">${esc(keyLabel(d.next.ref))} →</button>` : "";
  const whole = d.unit_range && d.unit_range.split("-")[1] - d.unit_range.split(":")[1].split("-")[0] < 200
    ? `<button type="button" class="ghost" data-open="${d.unit_range}">ดูทุกข้อใน${esc(d.sutta.title)}</button>` : "";
  const trailer = d.trailer
    ? `<details class="trailer"><summary>ท้ายสูตร (อุททาน / สารบัญ)</summary><div class="scripture small">${esc(d.trailer)}</div></details>` : "";
  readerBody.innerHTML = `
    <h2 class="sutta-title">${esc(d.sutta.title)}</h2>
    <div class="cite-line">${esc(d.citation)}</div>
    ${crumbsHTML(d.path, d.volume)}
    <div class="meta">${esc(meta)}</div>
    ${statusBadge(d.key)}
    <div class="scripture">${esc(d.text)}</div>
    ${trailer}
    <nav class="pager">${prev}${next}</nav>
    ${whole ? `<p>${whole}</p>` : ""}
    ${outlineHTML(d)}`;
  readerBody.scrollTop = 0;
}

function renderRange(d) {
  const unitName = d.path.length ? d.path[d.path.length - 1] : d.citation;
  $("#reader-title").textContent = unitName;
  const items = d.items.map((i) => `
    <li><button type="button" data-open="${i.ref}">
      <b>${esc(keyLabel(i.ref))}</b>${esc(i.snippet)}…
      ${i.path.length ? `<small>${esc(i.path.join(" › "))}</small>` : ""}
    </button></li>`).join("");
  readerBody.innerHTML = `
    <h2 class="sutta-title">${esc(unitName)}</h2>
    <div class="cite-line">${esc(d.citation)}</div>
    ${crumbsHTML(d.path, d.volume)}
    <div class="meta">${d.items.length} ข้อ · กดที่ข้อเพื่ออ่านตัวบทเต็ม</div>
    ${statusBadge(d.key)}
    <ul class="range-list">${items}</ul>`;
  readerBody.scrollTop = 0;
}

// ---------- table of contents of a volume ----------
async function openToc(volume) {
  reader.hidden = false;
  $("#reader-title").textContent = `เล่ม ${volume}`;
  readerBody.innerHTML = '<p class="muted">กำลังโหลด…</p>';
  const res = await fetch(`/api/toc/${encodeURIComponent(volume)}`).catch(() => null);
  if (!res || !res.ok) { readerBody.innerHTML = '<p class="error">โหลดสารบัญไม่สำเร็จ</p>'; return; }
  const t = await res.json();
  const divs = Object.fromEntries(t.divisions.map((d) => [d.id, d]));
  const chain = (id) => { const out = []; while (id && divs[id]) { out.unshift(divs[id]); id = divs[id].parent; } return out; };
  let shown = [];
  const rows = [];
  for (const u of t.units) {
    const c = chain(u.division_id);
    let k = 0;
    while (k < shown.length && k < c.length && shown[k].id === c[k].id) k++;
    for (const d of c.slice(k)) {
      if (u.synthetic && d.id === u.division_id && d.title === u.title) continue;  // the unit itself
      rows.push(`<li class="toc-div l${d.level}">${esc(d.title)}</li>`);
    }
    shown = c;
    const n = u.last_para - u.first_para;
    const pre = u.part > 1 ? `${t.no}.${u.part}` : `${t.no}`;
    const key = n > 0 && n < 200 ? `${pre}:${u.first_para}-${u.last_para}` : `${pre}:${u.first_para}`;
    rows.push(`<li class="toc-unit${c.length ? " in" + Math.min(c.length, 2) : ""}"><button type="button" data-open="${key}">${esc(u.title)}</button>` +
      `<span>ข้อ ${u.first_para}${n > 0 ? "–" + u.last_para : ""}</span></li>`);
  }
  readerBody.innerHTML = `
    <div class="crumbs">${esc(t.pitaka || "")}</div>
    <h2>เล่ม ${t.no} · ${esc(t.title)}</h2>
    <div class="meta">${t.units.length} หน่วย (สูตร/วรรค)</div>
    <ul class="toc">${rows.join("")}</ul>`;
  readerBody.scrollTop = 0;
}

// ---------- answered count (welcome) and today's quota (under the ask button) ----------
async function loadStats() {
  try {
    const { answered, remaining, limit } = await (await fetch("/api/stats")).json();
    const count = $("[data-stats]");
    if (count && typeof answered === "number") {
      count.innerHTML = `ตอบไปแล้ว <b>${answered.toLocaleString("th-TH")}</b> คำถาม`;
      count.hidden = false;
    }
    const quota = $("#quota");
    if (typeof remaining === "number") {
      quota.innerHTML = remaining > 0 ? `เหลือ <b>${remaining}/${limit}</b>` : `ครบ <b>${limit}/${limit}</b> แล้ววันนี้`;
      quota.classList.toggle("out", remaining === 0);
      quota.hidden = false;
    }
  } catch { /* both are optional */ }
}

// ---------- welcome ----------
function initWelcome() {
  const ex = $("#examples");
  if (ex) ex.innerHTML = EXAMPLES.map((q) => `<button type="button" class="example" data-ask="${esc(q)}">${esc(q)}</button>`).join("");
  loadStats();
}

// ---------- events ----------
document.addEventListener("click", (e) => {
  const open = e.target.closest("[data-open]");
  if (open) { openReader(open.dataset.open); return; }
  const toc = e.target.closest("[data-toc]");
  if (toc) { openToc(toc.dataset.toc); return; }
  const ex = e.target.closest("[data-ask]");
  if (ex) { ask(ex.dataset.ask); }
});
$("#reader-close").addEventListener("click", () => { reader.hidden = true; });
document.addEventListener("keydown", (e) => { if (e.key === "Escape") reader.hidden = true; });

$("#ask").addEventListener("submit", (e) => {
  e.preventDefault();
  const q = input.value;
  input.value = "";
  input.style.height = "";
  ask(q);
});
input.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
    e.preventDefault();
    $("#ask").requestSubmit();
  }
});
input.addEventListener("input", () => {
  input.style.height = "auto";
  input.style.height = Math.min(input.scrollHeight, 180) + "px";
});
$("#new-chat").addEventListener("click", () => {
  if (state.busy) return;
  state.history = [];
  state.cards = {};
  messagesEl.innerHTML = welcomeHTML;
  reader.hidden = true;
  initWelcome();
  input.focus();
});

// ---------- left tabs: chat / short dramas / chanting / meditation timer ----------
const VIEWS = ["chat", "drama", "chant", "timer"];
function showView(name) {
  if (!VIEWS.includes(name)) name = "chat";
  for (const v of VIEWS) $(`#view-${v}`).hidden = v !== name;
  document.querySelectorAll("[data-view]").forEach((b) =>
    b.setAttribute("aria-current", b.dataset.view === name ? "page" : "false"));
  $("#new-chat").hidden = name !== "chat";
  document.body.dataset.tab = name;
  if (name === "drama") { loadDramas(); if (!$("#drama-story").hidden) observeReels(); } else pauseReels();
  try { localStorage.setItem("view", name); } catch { /* storage unavailable */ }
  const path = name === "chat" ? "/" : `/${name}`;   // each tab has its own address (server.py PAGES)
  if (location.pathname !== path) history.replaceState(null, "", path + location.hash);
}

// the drama tab opens on a shelf of stories; choosing one opens its episodes as the vertical feed
let dramas = null;
async function loadDramas() {
  if (dramas) return;
  try {
    dramas = await (await fetch("/static/dramas.json")).json();
    shelfFill(dramas.length ? dramas.map(storyHTML).join("") : '<p class="drama-note">ยังไม่มีละคร</p>');
  } catch {
    dramas = null;
    shelfFill('<p class="drama-note">โหลดละครไม่สำเร็จ ลองกดแท็บอีกครั้ง</p>');
  }
}
// the server-rendered heading and story list stay; the covers go between them
function shelfFill(html) {
  const shelf = $("#drama-list");
  shelf.querySelectorAll(".story, .drama-note").forEach((n) => n.remove());
  shelf.querySelector(".drama-title").insertAdjacentHTML("afterend", html);
}

const thaiNum = (n) => String(n).replace(/\d/g, (d) => "๐๑๒๓๔๕๖๗๘๙"[d]);
function storyHTML(s, i) {
  const n = s.episodes.length;
  const cover = s.poster
    ? `<img src="${esc(s.poster)}" alt="" loading="lazy">`
    : `<span class="story-blank" aria-hidden="true">${esc(s.title.slice(0, 1))}</span>`;
  return `<button type="button" class="story" data-story="${i}">${cover}
    <span class="story-text"><strong>${esc(s.title)}</strong>
    <span class="story-meta">${n ? `${thaiNum(n)} ตอน` : "ยังไม่มีวิดีโอ"} · ${esc(s.source)}</span></span></button>`;
}

function openStory(i) {
  const s = dramas[i];
  // a story without video yet still opens: one card with its summary and the passage link
  const eps = s.episodes.length ? s.episodes : [{ title: s.title, source: s.source, ref: s.ref, summary: s.summary }];
  const feed = $("#drama-feed");
  feed.innerHTML = eps.map(reelHTML).join("");
  $("#drama-list").hidden = true;
  $("#drama-story").hidden = false;
  feed.scrollTop = 0;
  observeReels();
  // start the first clip inside this tap: browsers allow sound only for playback a person started
  const first = feed.querySelector(".reel-video");
  if (first) playReel(first);
  $("#drama-back").focus();
}
function closeStory() {
  pauseReels();
  reelObserver?.disconnect();
  $("#drama-feed").innerHTML = "";
  $("#drama-story").hidden = true;
  $("#drama-list").hidden = false;
}

function reelHTML(d) {
  const media = d.video
    ? `<video class="reel-video" src="${esc(d.video)}"${d.poster ? ` poster="${esc(d.poster)}"` : ""} playsinline loop preload="metadata"></video>
       <button type="button" class="reel-sound" aria-label="${soundOn ? "ปิดเสียง" : "เปิดเสียง"}">${soundOn ? ICON.soundOn : ICON.soundOff}</button>`
    : `<div class="reel-placeholder"><span class="soon">ยังไม่มีวิดีโอ</span><p>${esc(d.summary)}</p></div>`;
  return `<article class="reel" aria-label="${esc(d.title)}"><div class="reel-frame">${media}
    <div class="reel-info">
      <h3>${esc(d.title)}</h3>${d.video ? `<p>${esc(d.summary)}</p>` : ""}
      <div class="reel-actions">
        <button type="button" class="reel-btn" data-open="${esc(d.ref)}">${ICON.book}อ่านตัวบท · ${esc(d.source)}</button>
      </div>
    </div></div></article>`;
}

// sound is on by default; if the browser refuses to play with sound (no recent tap), the clip plays muted
// and the speaker shows as muted so one tap turns it on
let soundOn = true;
function syncSound() {
  document.querySelectorAll(".reel-video").forEach((v) => { v.muted = !soundOn; });
  document.querySelectorAll(".reel-sound").forEach((b) => {
    b.innerHTML = soundOn ? ICON.soundOn : ICON.soundOff;
    b.setAttribute("aria-label", soundOn ? "ปิดเสียง" : "เปิดเสียง");
  });
}
function playReel(v) {
  v.muted = !soundOn;
  v.play().catch(() => {
    if (v.muted) return;              // refused even muted: the reader taps to play
    soundOn = false;
    syncSound();
    v.play().catch(() => {});
  });
}

let reelObserver = null;
function observeReels() {
  // play the clip that is on screen, pause the rest
  reelObserver?.disconnect();
  reelObserver = new IntersectionObserver((entries) => {
    for (const e of entries) {
      const v = e.target.querySelector("video");
      if (!v) continue;
      if (e.isIntersecting) playReel(v);
      else v.pause();
    }
  }, { threshold: 0.6 });
  document.querySelectorAll(".reel").forEach((r) => reelObserver.observe(r));
}
function pauseReels() { document.querySelectorAll(".reel-video").forEach((v) => v.pause()); }

// info shows when a clip starts and whenever it is paused; 3 s into playback it gets out of the way
const infoTimers = new WeakMap();
document.addEventListener("play", (e) => {
  const v = e.target;
  if (!v.classList?.contains("reel-video")) return;
  const reel = v.closest(".reel");
  reel.classList.remove("watching");
  clearTimeout(infoTimers.get(v));
  infoTimers.set(v, setTimeout(() => { if (!v.paused) reel.classList.add("watching"); }, 3000));
}, true);
document.addEventListener("pause", (e) => {
  const v = e.target;
  if (!v.classList?.contains("reel-video")) return;
  clearTimeout(infoTimers.get(v));
  v.closest(".reel").classList.remove("watching");
}, true);

document.addEventListener("click", (e) => {
  const tab = e.target.closest("[data-view]");
  if (tab) { e.preventDefault(); showView(tab.dataset.view); return; }   // links for crawlers, a tab switch for people
  const story = e.target.closest("[data-story]");
  if (story) { openStory(+story.dataset.story); return; }
  if (e.target.closest("#drama-back")) { closeStory(); return; }
  const sound = e.target.closest(".reel-sound");
  if (sound) {
    soundOn = !soundOn;
    syncSound();
    const v = sound.parentElement.querySelector("video");
    if (v.paused) playReel(v);
    return;
  }
  const video = e.target.closest(".reel-video");
  if (video) { if (video.paused) playReel(video); else video.pause(); }
});

// the chanting tab: a Pali line may wrap only between its words (the browser's Thai dictionary does not know Pali,
// so it would break inside one)
for (const line of document.querySelectorAll(".pali")) for (const node of [...line.childNodes]) {
  if (node.nodeType !== Node.TEXT_NODE) continue;
  const frag = document.createDocumentFragment();
  for (const part of node.textContent.split(/(\s+)/)) {
    if (!part) continue;
    if (/^\s+$/.test(part)) { frag.append(part); continue; }
    const w = document.createElement("span"); w.className = "w"; w.textContent = part; frag.append(w);
  }
  node.replaceWith(frag);
}
// the chanting tab: the Thai meaning under each verse can be hidden (remembered on this device)
const chantMean = $("#chant-mean");
function showMeaning(on) {
  $("#view-chant").classList.toggle("no-mean", !on);
  chantMean.setAttribute("aria-pressed", String(on));
}
try { showMeaning(localStorage.getItem("chantMeaning") !== "0"); } catch { /* storage unavailable */ }
chantMean.addEventListener("click", () => {
  const on = chantMean.getAttribute("aria-pressed") !== "true";
  showMeaning(on);
  try { localStorage.setItem("chantMeaning", on ? "1" : "0"); } catch { /* ignore */ }
});

// ---------- text size (for older readers) ----------
const SIZES = [17, 19, 21, 24];
// only a size the reader chose is remembered ("fontStep" was also written on every visit, so it is ignored)
function applySize(i, remember = false) {
  i = Math.max(0, Math.min(SIZES.length - 1, i));
  document.documentElement.style.setProperty("--fs", SIZES[i] + "px");
  if (remember) try { localStorage.setItem("textSize", String(i)); } catch { /* storage unavailable */ }
  return i;
}
let sizeStep = 0;
try { const v = localStorage.getItem("textSize"); if (v !== null) sizeStep = Number(v); } catch { /* ignore */ }
sizeStep = applySize(sizeStep);
$("#font-down").addEventListener("click", () => { sizeStep = applySize(sizeStep - 1, true); });
$("#font-up").addEventListener("click", () => { sizeStep = applySize(sizeStep + 1, true); });

initWelcome();
resumePending();
// an address like /timer opens that tab; the bare site reopens the tab used last
let startView = location.pathname.slice(1) || "chat";
if (location.pathname === "/") try { startView = localStorage.getItem("view") || "chat"; } catch { /* ignore */ }
showView(startView);
// a link like /?read=13:521-525 (from an episode page) opens that passage in the reader
const readKey = new URLSearchParams(location.search).get("read");
if (readKey && /^\d{1,2}:\d{1,5}(-\d{1,5})?$/.test(readKey)) openReader(readKey);
// a link like /?q=... (an episode page's "ask next" list) types the question into the box; the reader presses send
const askQ = new URLSearchParams(location.search).get("q");
if (askQ) { showView("chat"); input.value = askQ.slice(0, 500); input.dispatchEvent(new Event("input")); input.focus(); }
