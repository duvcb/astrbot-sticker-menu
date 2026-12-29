const bridge = window.AstrBotPluginView;
const $ = (id) => document.getElementById(id);
const state = { items: [], stats: { total: 0, use: 0, draft: 0, pending: 0, failed: 0 }, limits: { use: 24, draft: 200 }, captionLimit: 12, preview: "", workerRunning: false, loading: false, busy: false };
const drafts = new Map(); // id -> edited caption not yet saved
const timers = new Map();
const saving = new Map(); // id -> in-flight save promise
const countChars = (s) => Array.from(String(s == null ? "" : s)).length;
let toastTimer = null;

function toast(msg, isErr = false) {
  const el = $("toast");
  el.textContent = msg;
  el.classList.toggle("err", !!isErr);
  el.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove("show"), isErr ? 4200 : 2400);
}

function esc(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function statusLabel(it) {
  if (it.caption_locked && it.caption) return { text: "手动", cls: "manual" };
  if (it.caption_status === "pending") return { text: "识别中…", cls: "pending" };
  if (it.caption_status === "failed") return { text: "识别失败", cls: "failed" };
  if (it.caption_status === "manual") return { text: "手动", cls: "manual" };
  return { text: "已识别", cls: "done" };
}

function renderStats() {
  const use = state.items.filter((it) => it.zone === "use");
  const draft = state.items.filter((it) => it.zone !== "use");
  const useLimit = state.limits.use || 24;
  const draftLimit = state.limits.draft || 200;
  $("countUse").textContent = `${use.length} / ${useLimit} 张`;
  $("countDraft").textContent = `${draft.length} / ${draftLimit} 张`;
  $("emptyUse").hidden = use.length > 0;
  $("emptyDraft").hidden = draft.length > 0;
  const s = state.stats;
  $("stats").innerHTML = `
    <span class="pill use">使用区<b>${s.use || 0}/${useLimit}</b></span>
    <span class="pill draft">备选区<b>${s.draft || 0}/${draftLimit}</b></span>
    <span class="pill">识别中<b>${s.pending || 0}</b></span>
    ${s.failed ? `<span class="pill fail">识别失败<b>${s.failed}</b></span>` : ""}`;
  $("preview").textContent = state.preview || "（使用区暂时没有带概要的表情包，机器人看不到菜单）";
  $("previewCount").textContent = use.filter((it) => it.caption && it.enabled).length;
  schedulePoll();
}

function applyState(data) {
  state.items = Array.isArray(data.items) ? data.items : [];
  state.stats = data.stats || state.stats;
  state.limits = data.limits || state.limits;
  state.captionLimit = data.caption_limit || 12;
  state.preview = data.menu_preview || "";
  state.workerRunning = !!(data.worker && data.worker.running);
  for (const id of [...drafts.keys()]) {
    if (!state.items.some((it) => it.id === id)) drafts.delete(id);
  }
  // Always keep the little count/state label in sync, even when a full
  // re-render is skipped because the user is still typing.
  for (const it of state.items) updateMeta(it.id);
  // Background polls must not rebuild the DOM while the user is typing.
  const typing = document.activeElement && document.activeElement.matches && document.activeElement.matches("input[data-cap]");
  if (typing) { renderStats(); return; }
  render();
}

function updateMeta(id) {
  const span = document.querySelector(`[data-meta="${id}"]`);
  if (!span) return;
  if (drafts.has(id)) {
    span.textContent = `未保存 · ${countChars(drafts.get(id))} 字`;
    return;
  }
  const it = state.items.find((x) => x.id === id);
  span.textContent = `${countChars(it ? it.caption : "")} 字`;
}

async function refresh() {
  if (!bridge) return;
  try {
    const data = await bridge.apiGet("state");
    applyState(data);
  } catch (e) {
    console.warn("refresh failed", e);
  }
}

function cardHtml(it) {
  const st = statusLabel(it);
  const cap = drafts.has(it.id) ? drafts.get(it.id) : (it.caption || "");
  const dirty = drafts.has(it.id);
  const limit = state.captionLimit;
  const zone = it.zone;
  return `
    <div class="card ${it.enabled ? "" : "off"}" data-id="${it.id}">
      <div class="thumb">
        <span class="id-badge">#${it.id}</span>
        <span class="status-badge ${st.cls}">${st.text}</span>
        <img loading="lazy" src="#" alt="表情包 #${it.id}" data-thumb="${it.id}" />
      </div>
      <div class="body">
        <div class="cap-row">
          <input type="text" maxlength="${Math.max(limit, 24)}" value="${esc(cap)}" placeholder="写一句概要，比如：开心转圈" data-cap="${it.id}" class="${dirty ? "dirty" : ""}" />
        </div>
        ${it.caption_status === "failed" && it.caption_error && !dirty ? `<div class="errline" title="${esc(it.caption_error)}">${esc(it.caption_error)}</div>` : ""}
        <div class="cap-meta">
          <span>${esc(it.caption_source === "auto" ? "视觉模型生成" : it.caption_source === "manual" ? "手动编辑" : "等待识别")}${it.source === "steal" ? " · 偷来的" : ""}</span>
          <span data-meta="${it.id}">${dirty ? "未保存" : esc(cap.length) + " 字"}</span>
        </div>
        <div class="actions">
          ${zone === "use"
            ? `<button class="btn small" data-act="draft" data-id="${it.id}">撤回备选</button>
               <button class="btn small" data-act="left" data-id="${it.id}" title="往前排">←</button>
               <button class="btn small" data-act="right" data-id="${it.id}" title="往后排">→</button>`
            : `<button class="btn small primary" data-act="use" data-id="${it.id}">给机器人用</button>`}
          <span class="spacer"></span>
          <button class="btn small" data-act="recaption" data-id="${it.id}" title="让视觉模型重新写概要（会覆盖现有概要）">重识别</button>
          <button class="btn small danger" data-act="delete" data-id="${it.id}" title="删除这张图">删</button>
        </div>
      </div>
    </div>`;
}

function render() {
  const use = state.items.filter((it) => it.zone === "use");
  const draft = state.items.filter((it) => it.zone !== "use");
  $("gridUse").innerHTML = use.map(cardHtml).join("");
  $("gridDraft").innerHTML = draft.map(cardHtml).join("");
  renderStats();
  loadThumbs();
}

const thumbCache = new Map(); // id -> data URL
function loadThumbs() {
  document.querySelectorAll("img[data-thumb]").forEach(async (img) => {
    const id = img.dataset.thumb;
    if (thumbCache.has(id)) { img.src = thumbCache.get(id); img.style.opacity = "1"; return; }
    try {
      const raw = await bridge.apiGet("thumb", { id });
      const url = raw && raw.data_url;
      if (!url) throw new Error("no data_url");
      thumbCache.set(id, url);
      // The card may have been re-rendered while the request was in flight.
      const live = document.querySelector(`img[data-thumb="${id}"]`);
      if (live) { live.src = url; live.style.opacity = "1"; }
    } catch (e) {
      img.style.opacity = ".3";
    }
  });
}

async function saveCaption(id) {
  if (!drafts.has(id)) return false;
  // Saves for one item are serialised: if an edit arrives while a request is
  // in flight, wait for it and then save the newer text too.
  if (saving.has(id)) {
    const ok = await saving.get(id);
    if (!drafts.has(id)) return ok;
  }
  const p = (async () => {
    try {
      while (drafts.has(id)) {
        const text = drafts.get(id);
        const res = await bridge.apiPost("item/caption", { id, caption: text });
        if (res && res.stats) state.stats = res.stats;
        // Only drop our draft if the user hasn't changed it again meanwhile.
        if (drafts.get(id) === text) drafts.delete(id);
        updateMeta(id);
        await refresh();
      }
      return true;
    } catch (e) {
      toast("概要保存失败：" + (e.message || e), true);
      return false;
    }
  })();
  saving.set(id, p);
  try { return await p; } finally { if (saving.get(id) === p) saving.delete(id); }
}

async function act(id, action) {
  if (action === "save_caption") { await saveCaption(id); return; }
  if (action === "recaption") {
    if (!confirm("让视觉模型重新写这张图的概要？你现在写的内容会被覆盖。")) return;
    drafts.delete(id);
    await bridge.apiPost("item/recaption", { id });
    toast("已交给视觉模型重新识别…");
    await refresh();
    return;
  }
  if (action === "delete") {
    if (!confirm("确定删除这张表情包？图片文件也会一起删掉。")) return;
    await bridge.apiPost("item/delete", { id });
    drafts.delete(id);
    toast("已删除");
    await refresh();
    return;
  }
  if (action === "use") {
    if (drafts.has(id)) { const ok = await saveCaption(id); if (!ok) return; }
    const it = state.items.find((x) => x.id === id);
    if (it && !it.caption) { toast("先给它写一句概要或等识别完成，再上架", true); return; }
    await bridge.apiPost("item/zone", { id, zone: "use" });
    toast(`#${id} 已放进使用区`);
    await refresh();
    return;
  }
  if (action === "draft") {
    await bridge.apiPost("item/zone", { id, zone: "draft" });
    toast(`#${id} 已撤回备选区`);
    await refresh();
    return;
  }
  if (action === "left" || action === "right") {
    const use = state.items.filter((x) => x.zone === "use").map((x) => x.id);
    const idx = use.indexOf(id);
    const swap = action === "left" ? idx - 1 : idx + 1;
    if (swap < 0 || swap >= use.length) return;
    [use[idx], use[swap]] = [use[swap], use[idx]];
    await bridge.apiPost("reorder", { zone: "use", ids: use });
    await refresh();
    return;
  }
}

document.addEventListener("click", async (ev) => {
  const t = ev.target.closest("[data-act]");
  if (t) {
    ev.preventDefault();
    t.disabled = true;
    try { await act(Number(t.dataset.id), t.dataset.act); }
    catch (e) { toast("操作失败：" + (e.message || e), true); }
    finally { t.disabled = false; }
  }
});

document.addEventListener("input", (ev) => {
  const inp = ev.target.closest("input[data-cap]");
  if (!inp) return;
  const id = Number(inp.dataset.cap);
  drafts.set(id, inp.value);
  inp.classList.add("dirty");
  // Live count while typing, before the debounced save fires.
  updateMeta(id);
  clearTimeout(timers.get(id));
  timers.set(id, setTimeout(() => saveCaption(id), 900));
});

document.addEventListener("keydown", async (ev) => {
  if (ev.key === "Enter" && ev.target.matches("input[data-cap]")) {
    ev.preventDefault();
    const id = Number(ev.target.dataset.cap);
    clearTimeout(timers.get(id));
    await saveCaption(id);
    ev.target.blur();
    await refresh();
  }
});

document.addEventListener("focusout", (ev) => {
  const inp = ev.target.closest("input[data-cap]");
  if (!inp) return;
  const id = Number(inp.dataset.cap);
  if (drafts.has(id)) { clearTimeout(timers.get(id)); saveCaption(id); }
});

// ---- uploads
async function uploadFiles(fileList) {
  const files = [...fileList].filter((f) => f && f.type && f.type.startsWith("image/"));
  if (!files.length) { toast("没有可上传的图片文件", true); return; }
  let done = 0, added = 0, dup = 0, failed = 0, firstErr = "";
  $("dzProgress").textContent = `上传中 0/${files.length}…`;
  for (const f of files) {
    try {
      const res = await bridge.upload("upload", f);
      if (res && res.duplicate) dup++; else added++;
    } catch (e) { failed++; firstErr = firstErr || (e && e.message) || String(e); console.warn("upload failed", e); }
    done++;
    $("dzProgress").textContent = `上传中 ${done}/${files.length}…`;
  }
  $("dzProgress").textContent = "";
  toast(`上传完成：新增 ${added} 张` + (dup ? `，已有 ${dup} 张` : "") + (failed ? `，失败 ${failed} 张${firstErr ? `（${firstErr}）` : ""}` : ""), failed > 0 && added === 0);
  await refresh();
}
$("pickBtn").addEventListener("click", () => $("fileInput").click());
$("fileInput").addEventListener("change", async () => { const fs = $("fileInput").files; await uploadFiles(fs); $("fileInput").value = ""; });
const dz = $("dropzone");
["dragenter", "dragover"].forEach((n) => dz.addEventListener(n, (e) => { e.preventDefault(); dz.classList.add("over"); }));
["dragleave", "drop"].forEach((n) => dz.addEventListener(n, (e) => { e.preventDefault(); if (n === "dragleave" && dz.contains(e.relatedTarget)) return; dz.classList.remove("over"); }));
dz.addEventListener("drop", async (e) => { e.preventDefault(); dz.classList.remove("over"); await uploadFiles(e.dataTransfer.files); });
document.addEventListener("paste", async (e) => {
  const items = [...(e.clipboardData && e.clipboardData.items || [])].filter((x) => x.kind === "file" && x.type.startsWith("image/"));
  if (!items.length) return;
  const files = items.map((x) => x.getAsFile()).filter(Boolean);
  if (files.length) { e.preventDefault(); await uploadFiles(files); }
});

// ---- lightbox
document.addEventListener("click", async (ev) => {
  const img = ev.target.closest("img[data-thumb]");
  if (!img || img.style.opacity === ".3") return;
  const id = img.dataset.thumb;
  try {
    const raw = await bridge.apiGet("image", { id });
    if (raw && raw.data_url) { $("lightboxImg").src = raw.data_url; $("lightbox").showModal(); }
  } catch (e) { toast("原图读取失败：" + (e.message || e), true); }
});
$("lightbox").addEventListener("click", () => $("lightbox").close());

let pollTimer = null;
function schedulePoll() {
  const s = state.stats;
  const active = (s.pending || 0) > 0 || state.workerRunning;
  if (active && !pollTimer) {
    pollTimer = setInterval(async () => {
      const stillActive = ((state.stats.pending || 0) > 0) || state.workerRunning;
      if (document.hidden) return;
      if (!stillActive) { clearInterval(pollTimer); pollTimer = null; return; }
      await refresh();
      if (((state.stats.pending || 0) === 0) && !state.workerRunning) { clearInterval(pollTimer); pollTimer = null; }
    }, 1800);
  } else if (!active && pollTimer) {
    clearInterval(pollTimer); pollTimer = null;
  }
}

// This file is loaded as an ES module, which executes only after the whole
// document has been parsed, including the host-injected bridge script at the
// end of <body>.  The bridge is therefore available here.
async function boot() {
  if (!bridge) {
    document.body.classList.add("nobridge");
    console.warn("AstrBotPluginView bridge not found");
    return;
  }
  try { await bridge.ready(); } catch (e) { console.warn("bridge.ready", e); }
  await refresh();
}
boot();
