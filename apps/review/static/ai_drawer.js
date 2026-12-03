/* ==================== 8904 UI 状态镜像 + SSE 实时联动 + 焦点投送 + 全局 AI 帮手抽屉 ==================== */
const REV_URL_PARAMS = new URLSearchParams(window.location.search);
const REV_IS_MIRROR = REV_URL_PARAMS.get("mirror") === "1";
const REV_MIRROR_CLIENT = REV_URL_PARAMS.get("mirror_client") || "";
window.__MIRROR_APPLIED__ = !REV_IS_MIRROR;
window.__RECENT_ERRORS__ = [];
window.addEventListener("error", e => {
  window.__RECENT_ERRORS__.push(`JS错误: ${e.message || "unknown"}`);
  if (window.__RECENT_ERRORS__.length > 10) window.__RECENT_ERRORS__.shift();
});
window.addEventListener("unhandledrejection", e => {
  window.__RECENT_ERRORS__.push(`Promise异常: ${e.reason?.message || e.reason || "unknown"}`);
  if (window.__RECENT_ERRORS__.length > 10) window.__RECENT_ERRORS__.shift();
});

function collectReviewUiState() {
  const p = currentPage();
  return {
    client_id: CLIENT_ID,
    page_id: p ? p.id : "",
    page_name: p ? p.name : "",
    mode: state.mode,
    selected_item_id: state.selectedItemId || state.editingPopItemId || "",
    selected_box_idx: state.selectedBoxIdx,
    zoom: Number((state.scale || 1).toFixed(3)),
    fill_display_mode: state.fillDisplayMode,
    show_overlay: Boolean(state.showOverlay),
    show_conf: Boolean(state.showConf),
    reviewer: REVIEWER || "",
    recent_errors: window.__RECENT_ERRORS__.slice(-6),
  };
}
let _revUiTimer = null;
function scheduleReportReviewUiState() {
  if (REV_IS_MIRROR) return;
  clearTimeout(_revUiTimer);
  _revUiTimer = setTimeout(() => {
    api("/api/ui-state", collectReviewUiState()).catch(() => {});
  }, 240);
}
// 包装 openPage / setMode 使其自动上报焦点
const _origOpenPage = openPage;
openPage = async function(...args) {
  const r = await _origOpenPage.apply(this, args);
  scheduleReportReviewUiState();
  return r;
};
const _origSetMode = setMode;
setMode = function(...args) {
  const r = _origSetMode.apply(this, args);
  scheduleReportReviewUiState();
  return r;
};

async function applyReviewMirrorStateIfNeeded() {
  if (!REV_IS_MIRROR) return;
  try {
    const qs = REV_MIRROR_CLIENT ? `?client_id=${encodeURIComponent(REV_MIRROR_CLIENT)}` : "";
    const res = await api("/api/ui-state" + qs);
    const st = (res && res.active) || {};
    const qPage = REV_URL_PARAMS.get("page") || "";
    const qWorkMode = REV_URL_PARAMS.get("work_mode") || "";
    const qOverview = REV_URL_PARAMS.get("overview") || "";
    const qReviewMode = REV_URL_PARAMS.get("review_mode") || "";
    const qLayers = REV_URL_PARAMS.get("layers") || "";
    const qTipCls = REV_URL_PARAMS.get("tip_cls") || "";
    const qTipEl = REV_URL_PARAMS.get("tip_el") || "";
    const qShowConf = REV_URL_PARAMS.get("show_conf") || "";
    const qItem = REV_URL_PARAMS.get("item") || "";
    if (qWorkMode) {
      state.workMode = qWorkMode === "iteration" ? "iteration" : "grading";
      state.showUnmatchedFills = state.workMode === "iteration";
    }
    if (qOverview === "1" || qOverview === "0") {
      state.fillDisplayMode = qOverview === "1" ? "margin" : "hover";
    } else if (st.fill_display_mode) {
      state.fillDisplayMode = st.fill_display_mode;
    }
    if (qLayers) {
      const setL = new Set(qLayers.toLowerCase().split(",").map(s => s.trim()).filter(Boolean));
      state.showLayers = { m1: setL.has("m1"), m2: setL.has("m2"), m3: setL.has("m3"), m4: setL.has("m4") };
    }
    if (typeof st.show_overlay === "boolean") state.showOverlay = st.show_overlay;
    if (qShowConf === "1" || qShowConf === "0") {
      state.showConf = qShowConf === "1";
    } else if (typeof st.show_conf === "boolean") {
      state.showConf = st.show_conf;
    }
    if ($("chkConf")) $("chkConf").checked = state.showConf;
    document.body.classList.toggle("show-conf", state.showConf);
    const targetPid = qPage || st.page_id || "";
    if (targetPid) {
      const idx = state.pages.findIndex(p => p.id === targetPid);
      if (idx >= 0 && idx !== state.pageIdx) await _origOpenPage(idx, true, true);
    }
    const targetMode = (qReviewMode === "edit" || qReviewMode === "view") ? qReviewMode : (st.mode || "");
    if (targetMode && targetMode !== state.mode) {
      _origSetMode(targetMode);
      await new Promise(r => setTimeout(r, 240));
    } else if (qOverview === "1" || qOverview === "0" || qLayers || qWorkMode || qShowConf) {
      updateTopbar();
      renderLeftList();
      renderRightPanel();
      if (typeof syncRightSidebarVisibility === "function") syncRightSidebarVisibility(true);
    }
    const targetItem = qItem || st.selected_item_id || "";
    if (targetItem) state.selectedItemId = targetItem;
    const qBoxIdx = REV_URL_PARAMS.get("box_idx");
    const targetBoxIdx = (qBoxIdx !== null && qBoxIdx !== "")
      ? Number(qBoxIdx)
      : (typeof st.selected_box_idx === "number" ? st.selected_box_idx : -1);
    if (Number.isInteger(targetBoxIdx) && targetBoxIdx >= 0 && targetBoxIdx < state.workingBoxes.length) {
      state.selectedBoxIdx = targetBoxIdx;
      renderRightPanel();
    }
    draw();
    if (qTipCls && state.mode === "edit" && typeof showRevHoverTip === "function") {
      const cid = Number(qTipCls);
      const btn = document.querySelector(`.cls-btn[data-cls-id="${cid}"]`);
      const m = BOX_META[cid];
      if (btn && m) {
        const lm = LAYER_META[m.stage] || { label: "" };
        showRevHoverTip(btn, {
          title: m.name,
          badge: m.aiCapable ? `${lm.label} · 按 ${primaryKeyLabel("recognizeBox")} 识别` : lm.label,
          color: m.color,
          dot: true,
          body: m.desc,
        });
      }
    } else if (qTipEl && typeof showRevHoverTip === "function") {
      const el = $(qTipEl);
      if (el && el._revTipSpec) {
        const opts = typeof el._revTipSpec === "function" ? el._revTipSpec() : el._revTipSpec;
        if (opts) showRevHoverTip(el, opts);
      }
    }
  } catch {}
  window.__MIRROR_APPLIED__ = true;
}

let _revFocusTimer = null;
function castReviewFocus(rect, label = "AI 聚焦") {
  const ring = $("revFocusRing"), tag = $("revFocusTag");
  if (!ring || !rect || rect.width < 2 || rect.height < 2) return;
  ring.style.left = Math.max(2, rect.left - 5) + "px";
  ring.style.top = Math.max(2, rect.top - 5) + "px";
  ring.style.width = (rect.width + 10) + "px";
  ring.style.height = (rect.height + 10) + "px";
  if (tag) tag.innerHTML = `${uiIcon("sparkles", "ui-ico-xs")}<span>${escHtml(label)}</span>`;
  ring.classList.remove("hidden");
  clearTimeout(_revFocusTimer);
  _revFocusTimer = setTimeout(() => ring.classList.add("hidden"), 4500);
}
function focusReviewTarget(cmd) {
  if (!cmd) return;
  const doFocusNow = () => {
    if (cmd.target) {
      const el = document.querySelector(cmd.target);
      if (el) {
        el.scrollIntoView({ behavior: "smooth", block: "center", inline: "center" });
        setTimeout(() => {
          castReviewFocus(el.getBoundingClientRect(), cmd.label || "AI 聚焦元素");
          if (cmd.action === "click") setTimeout(() => el.click(), 320);
        }, 160);
        return;
      }
    }
    if (cmd.item_id) {
      const it = (state.workingItems || []).find(x => x.id === cmd.item_id);
      if (it && Array.isArray(it.box) && it.box.length === 4) {
        state.selectedItemId = it.id;
        draw();
        const hr = host.getBoundingClientRect();
        const [x1, y1, x2, y2] = it.box;
        const left = hr.left + x1 * state.scale + state.tx;
        const top = hr.top + y1 * state.scale + state.ty;
        const width = Math.max(20, (x2 - x1) * state.scale);
        const height = Math.max(20, (y2 - y1) * state.scale);
        castReviewFocus({ left, top, width, height }, cmd.label || `AI 聚焦 ${it.number ? "第" + it.number + "题" : it.id}`);
      }
    }
  };
  const cur = currentPage();
  if (cmd.page_id && (!cur || cur.id !== cmd.page_id)) {
    const idx = state.pages.findIndex(p => p.id === cmd.page_id);
    if (idx >= 0 && (cmd.force_nav || cmd.action === "navigate" || cmd.action === "focus")) {
      openPage(idx, true, true).then(() => setTimeout(doFocusNow, 180));
      return;
    }
  }
  doFocusNow();
}

function connectReviewSSE() {
  if (!window.EventSource) return;
  const es = new EventSource("/api/events");
  es.onmessage = async (e) => {
    try {
      const ev = JSON.parse(e.data);
      if (ev.type === "data_updated") {
        const cur = currentPage();
        if (ev.page_id && cur && cur.id === ev.page_id) {
          await hotReloadResults(false);
          toast(ev.message || "当前页已由 AI 实时更新", 2600);
        } else {
          await pollLive();
          if (ev.source === "ai" && ev.message) {
            toast(ev.message + "（未打断当前页）", 3200);
          }
        }
      } else if (ev.type === "work_mode" && ev.work_mode) {
        state.workMode = ev.work_mode;
        state.showUnmatchedFills = state.workMode === "iteration";
        updateTopbar();
        renderRightPanel();
        draw();
        if (ev.message) toast(ev.message, 2200);
      } else if (ev.type === "ui_command") {
        focusReviewTarget(ev);
        if (ev.label) toast(ev.label, 2800);
      }
    } catch {}
  };
  es.onerror = () => { try { es.close(); } catch {} setTimeout(connectReviewSSE, 3500); };
}

/* 8904 全局 AI 帮手抽屉（通过 /api/hub/* 同源代理共享 8888 多会话管理器） */
let REV_AI_SESSIONS = {};
let REV_ACTIVE_CHAT = "";
let REV_AGENTS_CACHE = null;

function escHtml(s) {
  return String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
async function hubApi(path, body = null) {
  const opts = body === null
    ? { method: "GET", headers: { "X-Review-Token": TOKEN } }
    : { method: "POST", headers: { "Content-Type": "application/json", "X-Review-Token": TOKEN }, body: JSON.stringify(body) };
  const r = await fetch("/api/hub" + path, { cache: "no-store", ...opts });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.error || `请求失败 (${r.status})`);
  return data;
}
function renderRevAgentsUI(info) {
  REV_AGENTS_CACHE = info;
  const sel = $("revAiProvider");
  if (sel && info && Array.isArray(info.list)) {
    const cur = sel.value || info.preferred || "auto";
    sel.innerHTML = `<option value="auto">自动优选 (${escHtml(info.recommended || "无")})</option>` +
      info.list.map(a => `<option value="${escHtml(a.id)}">${a.available ? "[可用] " : "[未检测到] "}${escHtml(a.label)}</option>`).join("");
    sel.value = cur;
  }
  const targetId = (sel && sel.value !== "auto") ? sel.value : (info?.recommended || "");
  const ag = info?.agents?.[targetId];
  if ($("revAiHint")) {
    $("revAiHint").textContent = ag && ag.available
      ? `引擎：${ag.label} · 改动实时推给本页（发送瞬间冻结当前页，发完可继续翻页）`
      : "未检测到本机 CLI Agent，可点「配置」填路径或执行可选扩展扫描。";
  }
}
function renderRevAiTabs() {
  const bar = $("revAiTabs");
  if (!bar) return;
  const list = Object.values(REV_AI_SESSIONS);
  bar.innerHTML = list.map((s, i) => {
    const act = s.chat_id === REV_ACTIVE_CHAT ? " active" : "";
    const dot = s.running ? '<i class="dot-run"></i>' : "";
    return `<button class="rev-ai-tab${act}" type="button" data-chat-id="${escHtml(s.chat_id)}">${dot}${escHtml(s.title || ("对话 " + (i + 1)))}</button>`;
  }).join("") + `<button id="btnRevNewChat" type="button" style="padding:3px 8px;font-size:11.5px">${uiIcon("plus", "ui-ico-xs")}<span>新并发对话</span></button>`;
  bar.querySelectorAll("[data-chat-id]").forEach(b => {
    b.onclick = () => {
      REV_ACTIVE_CHAT = b.dataset.chatId;
      renderRevAiTabs();
      renderRevAiSession(REV_AI_SESSIONS[REV_ACTIVE_CHAT]);
    };
  });
  const btnN = $("btnRevNewChat");
  if (btnN) btnN.onclick = async () => {
    try {
      const r = await hubApi("/ai/sessions/new", { surface: "review", provider: $("revAiProvider").value, mode: $("revAiMode").value });
      if (r.session) {
        REV_AI_SESSIONS[r.session.chat_id] = r.session;
        REV_ACTIVE_CHAT = r.session.chat_id;
        renderRevAiTabs();
        renderRevAiSession(r.session);
      }
    } catch (e) { toast(e.message, 3000); }
  };
}
function renderRevAiSession(s) {
  if (!s) return;
  const running = Boolean(s.running);
  const st = s.status || "idle";
  const b = $("revAiBadge");
  if (b) {
    b.className = "badge " + (running || st === "done" ? "badge-done" : (st === "error" ? "badge-lock" : "badge-todo"));
    b.textContent = running ? (s.queued ? `执行中(排队${s.queued})` : "执行中...") : (st === "done" ? "已完成" : (st === "error" ? "异常" : "就绪"));
  }
  if ($("btnRevAiStop")) $("btnRevAiStop").style.display = running ? "" : "none";
  const meta = [];
  if (s.provider_label || s.provider) meta.push(`引擎：${s.provider_label || s.provider}`);
  if (s.mode) meta.push(`权限：${s.mode}`);
  const u = s.usage || {};
  if (u.inputTokens || u.outputTokens) meta.push(`Token：${u.inputTokens || 0}/${u.outputTokens || 0}`);
  if ($("revAiMeta")) $("revAiMeta").textContent = meta.join(" · ");
  const body = $("revAiBody");
  if (!body) return;
  const msgs = Array.isArray(s.messages) ? s.messages : [];
  if (!msgs.length && !running) {
    body.innerHTML = `<div class="rev-ai-msg assistant">已就绪：可让 AI 直接读图改字、删框重识、查报错或导入密钥配置。</div>`;
    return;
  }
  const html = msgs.map(m => {
    const att = (m.attach && m.attach.length) ? ` · 附件 ${escHtml(m.attach.join(", "))}` : "";
    return `<div class="rev-ai-msg ${m.role === "user" ? "user" : "assistant"}"><div class="rev-ai-msg-meta">${m.role === "user" ? "你" : "AI 帮手"} · ${escHtml(m.ts || "")}${att}</div>${escHtml(m.text || "")}</div>`;
  });
  if (running) {
    html.push(`<div class="rev-ai-msg assistant"><div class="rev-ai-msg-meta">AI 帮手 · 执行中</div>${escHtml(s.response || "正在分析当前冻结页面并执行同构操作，你可以继续自由审阅...")}</div>`);
  }
  body.innerHTML = html.join("");
  body.scrollTop = body.scrollHeight;
}
let _revDistillSilentTimer = null;
let _revDistillCelebrated = new Set();

function spawnReviewDistillCelebrateFX() {
  const hostEl = $("revCelebrateLayer");
  if (!hostEl) return;
  if (window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  hostEl.innerHTML = "";
  const isIter = state.workMode === "iteration";
  const c1 = isIter ? "#2b6cb0" : "#b8531b";
  const c2 = isIter ? "#1e7a76" : "#d97706";
  const c3 = isIter ? "#10b981" : "#4a7852";
  const c4 = isIter ? "#7c3aed" : "#e07a24";
  const pieces = [
    { ico: "sparkles", x1: -18, y1: -16, x2: -68, y2: -58, r1: "-18deg", r2: "-48deg", color: c1 },
    { ico: "sparkles", x1: 16,  y1: -20, x2: 52,  y2: -62, r1: "15deg",  r2: "52deg",  color: c2 },
    { ico: "check",    x1: -34, y1: -6,  x2: -94, y2: -28, r1: "-25deg", r2: "-62deg", color: c3 },
    { ico: "check",    x1: -2,  y1: -24, x2: -12, y2: -68, r1: "0deg",   r2: "14deg",  color: c3 },
    { ico: "sparkles", x1: 26,  y1: -8,  x2: 74,  y2: -26, r1: "20deg",  r2: "58deg",  color: c4 },
    { ico: "zap",      x1: -24, y1: 10,  x2: -72, y2: 24,  r1: "-10deg", r2: "-38deg", color: c2 },
    { ico: "sparkles", x1: 28,  y1: 8,   x2: 76,  y2: 20,  r1: "12deg",  r2: "44deg",  color: c1 },
  ];
  pieces.forEach((p, idx) => {
    const sp = document.createElement("span");
    sp.className = "rev-celebrate-bit";
    sp.innerHTML = uiIcon(p.ico, "ui-ico");
    sp.style.left = "50%";
    sp.style.top = "64px";
    sp.style.color = p.color;
    sp.style.setProperty("--tx1", p.x1 + "px");
    sp.style.setProperty("--ty1", p.y1 + "px");
    sp.style.setProperty("--tx2", p.x2 + "px");
    sp.style.setProperty("--ty2", p.y2 + "px");
    sp.style.setProperty("--rot1", p.r1);
    sp.style.setProperty("--rot2", p.r2);
    sp.style.animationDelay = (idx * 22) + "ms";
    hostEl.appendChild(sp);
  });
  clearTimeout(hostEl._ct);
  hostEl._ct = setTimeout(() => { hostEl.innerHTML = ""; }, 1040);
}

function _scheduleSilentDistillRefresh() {
  if (_revDistillSilentTimer) return;
  _revDistillSilentTimer = setTimeout(async () => {
    _revDistillSilentTimer = null;
    try {
      await hotReloadResults(false);
    } catch {}
  }, 1100);
}

function connectReviewHubSSE() {
  if (!window.EventSource) return;
  const es = new EventSource("/api/hub/events");
  es.onmessage = async (e) => {
    try {
      const ev = JSON.parse(e.data);
      if (ev.step === "ai" && ev.ai_snapshot && ev.ai_snapshot.chat_id) {
        REV_AI_SESSIONS[ev.ai_snapshot.chat_id] = ev.ai_snapshot;
        if (!REV_ACTIVE_CHAT) REV_ACTIVE_CHAT = ev.ai_snapshot.chat_id;
        renderRevAiTabs();
        if (ev.ai_snapshot.chat_id === REV_ACTIVE_CHAT) renderRevAiSession(ev.ai_snapshot);
        return;
      }
      if (ev.step === "routing_plan") {
        if (ev.action === "execute_progress") {
          state.distillLiveJob = ev.routing_job || state.distillLiveJob;
          if (ev.page_ok && ev.page_id) {
            state.distilledPageIds.add(ev.page_id);
          }
          if (ev.routing_job && Array.isArray(ev.routing_job.completed_pages)) {
            for (const pid of ev.routing_job.completed_pages) state.distilledPageIds.add(pid);
          }
          updateLiveRunBanner();
          const cur = currentPage();
          if (ev.page_ok && ev.page_id && cur && cur.id === ev.page_id) {
            if (!state.boxesModified && !state.itemsModified) {
              await hotReloadResults(false);
              if (!_revDistillCelebrated.has(ev.page_id)) {
                _revDistillCelebrated.add(ev.page_id);
                spawnReviewDistillCelebrateFX();
              }
              const cnts = ev.page_counts || {};
              const added = (cnts.m1 || 0) + (cnts.m2 || 0) + (cnts.m3 || 0) + (cnts.m4 || 0);
              toast(`当前页已实时热加载蒸馏结果${added > 0 ? `（+${added} 框）` : ""}`, 2800);
            } else {
              renderLeftList();
              toast("后台已完成本页蒸馏，当前有未保存修改暂不覆盖", 3200);
            }
          } else {
            // 非当前页：静默标绿点并轻节流同步页面列表缓存，绝不打断当前审阅
            renderLeftList();
            if (ev.page_ok) _scheduleSilentDistillRefresh();
          }
        } else if (ev.action === "execute_done") {
          state.distillLiveJob = null;
          const cur = currentPage();
          const alreadyCelebrated = Boolean(cur && _revDistillCelebrated.has(cur.id));
          _revDistillCelebrated.clear();
          if (ev.routing_job && Array.isArray(ev.routing_job.completed_pages)) {
            for (const pid of ev.routing_job.completed_pages) state.distilledPageIds.add(pid);
          }
          updateLiveRunBanner();
          if (!state.boxesModified && !state.itemsModified) {
            await hotReloadResults(false);
            if (cur && !alreadyCelebrated && state.distilledPageIds.has(cur.id)) {
              spawnReviewDistillCelebrateFX();
            }
          } else {
            renderLeftList();
          }
          toast(ev.message || "后台 API 蒸馏已全部完成", 3200);
        }
      }
    } catch {}
  };
  es.onerror = () => { try { es.close(); } catch {} setTimeout(connectReviewHubSSE, 5000); };
}

const _revDrawerDrag = window.initDraggableDrawer
  ? window.initDraggableDrawer({
      drawer: $("reviewAiDrawer"),
      handle: $("revAiDrawerHead"),
      resizeHandle: $("revAiResizeHandle"),
      storageKey: "revAiDrawerRect",
      defaultWidth: 430,
      minWidth: 320,
      minHeight: 340,
    })
  : null;

if ($("btnReviewAi")) {
  $("btnReviewAi").onclick = () => {
    const d = $("reviewAiDrawer");
    d.classList.toggle("hidden");
    if (!d.classList.contains("hidden")) {
      if (_revDrawerDrag) _revDrawerDrag.sync();
      hubApi("/agents").then(renderRevAgentsUI).catch(e => { $("revAiHint").textContent = e.message; });
      hubApi("/ai/sessions").then(r => {
        for (const s of (r.sessions || [])) REV_AI_SESSIONS[s.chat_id] = s;
        if (!REV_ACTIVE_CHAT && r.sessions?.length) REV_ACTIVE_CHAT = r.sessions[0].chat_id;
        renderRevAiTabs();
        if (REV_ACTIVE_CHAT && REV_AI_SESSIONS[REV_ACTIVE_CHAT]) renderRevAiSession(REV_AI_SESSIONS[REV_ACTIVE_CHAT]);
      }).catch(() => {});
      setTimeout(() => $("revAiInput")?.focus(), 80);
    }
  };
}
if ($("btnRevAiClose")) $("btnRevAiClose").onclick = () => $("reviewAiDrawer").classList.add("hidden");
if ($("btnRevAiCfg")) $("btnRevAiCfg").onclick = () => $("revAiCfg").classList.toggle("hidden");
if ($("revAiProvider")) $("revAiProvider").onchange = () => renderRevAgentsUI(REV_AGENTS_CACHE);
if ($("btnRevSavePath")) {
  $("btnRevSavePath").onclick = async () => {
    const prov = $("revAiProvider").value;
    const val = $("revAiPathInput").value.trim();
    if (prov === "auto") { $("revAiScanMsg").textContent = "先选具体 Agent 再填路径"; return; }
    try {
      const r = await hubApi("/config", prov === "custom" ? { agent_custom_cmd: val } : { agent_paths: { [prov]: val } });
      if (r.agents) renderRevAgentsUI(r.agents);
      $("revAiScanMsg").textContent = "已保存并重探";
    } catch (e) { $("revAiScanMsg").textContent = e.message; }
  };
}
if ($("btnRevTestAgent")) {
  $("btnRevTestAgent").onclick = async () => {
    const p = $("revAiProvider").value === "auto" ? (REV_AGENTS_CACHE?.recommended || "zcode") : $("revAiProvider").value;
    $("revAiScanMsg").textContent = `测试 ${p}...`;
    try {
      const r = await hubApi("/agents/test", { provider: p });
      $("revAiScanMsg").textContent = `${p} 正常 (${r.version || "OK"})`;
    } catch (e) { $("revAiScanMsg").textContent = `测试失败：${e.message}`; }
  };
}
if ($("btnRevDeepScan")) {
  $("btnRevDeepScan").onclick = async () => {
    $("revAiScanMsg").textContent = "扩展扫描中...";
    try {
      const r = await hubApi("/agents?deep=1");
      renderRevAgentsUI(r);
      $("revAiScanMsg").textContent = `完成 (${r.elapsed_ms}ms，发现 ${r.available.length} 个)`;
    } catch (e) { $("revAiScanMsg").textContent = e.message; }
  };
}
if ($("btnRevImportCfg")) {
  $("btnRevImportCfg").onclick = () => $("revCfgFile").click();
  $("revCfgFile").onchange = async () => {
    const f = $("revCfgFile").files?.[0];
    if (!f) return;
    try {
      const txt = await f.text();
      let payload;
      if (txt.trim().startsWith("{")) payload = JSON.parse(txt);
      else {
        const env = {};
        for (const ln of txt.split(/\r?\n/)) {
          const s = ln.trim();
          if (!s || s.startsWith("#") || !s.includes("=")) continue;
          const idx = s.indexOf("=");
          env[s.slice(0, idx).trim()] = s.slice(idx + 1).trim().replace(/^['"]|['"]$/g, "");
        }
        payload = { env };
      }
      const r = await hubApi("/config/import", payload);
      $("revAiScanMsg").textContent = r.message || "已导入";
      toast(r.message || "配置/密钥导入完成", 3200);
    } catch (e) { $("revAiScanMsg").textContent = "导入失败：" + e.message; }
    finally { $("revCfgFile").value = ""; }
  };
}
if ($("revAiInput")) {
  $("revAiInput").addEventListener("keydown", e => {
    if (e.key === "Enter" && !$("btnRevAiSend").disabled) $("btnRevAiSend").click();
  });
}
if ($("btnRevAiSend")) {
  $("btnRevAiSend").onclick = async () => {
    const note = $("revAiInput").value.trim();
    $("btnRevAiSend").disabled = true;
    try {
      const r = await hubApi("/ai/run", {
        chat_id: REV_ACTIVE_CHAT,
        surface: "review",
        provider: $("revAiProvider").value,
        mode: $("revAiMode").value,
        note,
        attach_screenshot: Boolean($("chkRevAiShot").checked),
        ui_state: collectReviewUiState(),
        review_port: Number(window.location.port || 8904),
      });
      $("revAiInput").value = "";
      if (r.headless && r.session) {
        REV_ACTIVE_CHAT = r.session.chat_id;
        REV_AI_SESSIONS[r.session.chat_id] = r.session;
        renderRevAiTabs();
        renderRevAiSession(r.session);
        toast(r.message || "AI 帮手已启动", 2600);
      } else if (r.prompt) {
        $("revAiBody").innerHTML = `<div class="rev-ai-msg assistant">${escHtml((r.message || "") + "\n\n" + r.prompt)}</div>`;
        toast(r.message || "已复制诊断提示词", 3000);
      }
    } catch (e) { toast("启动失败：" + e.message, 3500); }
    finally { $("btnRevAiSend").disabled = false; }
  };
}
if ($("btnRevAiStop")) {
  $("btnRevAiStop").onclick = async () => {
    try {
      const r = await hubApi("/ai/stop", { chat_id: REV_ACTIVE_CHAT });
      toast(r.message || "已停止", 2000);
    } catch (e) { toast(e.message, 2500); }
  };
}

// 绑定「更多」菜单中的模式切换、未配题号清理、成绩导出与局部重识别浮条
if ($("btnSwitchWorkMode")) {
  $("btnSwitchWorkMode").onclick = () => {
    const menu = $("moreMenu");
    if (menu) menu.classList.remove("open");
    switchWorkMode(state.workMode === "iteration" ? "grading" : "iteration");
  };
}
if ($("btnExportCsv")) {
  $("btnExportCsv").onclick = () => window.open("/api/grading.csv", "_blank");
}
if ($("btnCancelSubbox")) $("btnCancelSubbox").onclick = cancelSubboxReOcr;
if ($("btnClearMultiSel")) {
  $("btnClearMultiSel").onclick = () => { state.multiSelect = null; updateMultiBlankBarUI(); refreshOverviewPanel(); draw(); };
}
if ($("btnStartMultiSubbox")) {
  $("btnStartMultiSubbox").onclick = () => {
    const p = currentPage();
    if (!p || !state.multiSelect || state.multiSelect.slots.length < 2) return;
    const it = getPageItems(p).find(x => x.id === state.multiSelect.itemId);
    if (it) enterSubboxReOcr(it, state.multiSelect.slots);
  };
}
if ($("btnUnmatchedFills")) {
  $("btnUnmatchedFills").onclick = async () => {
    const p = currentPage();
    if (!p) return;
    if (state.workMode === "grading") {
      state.showUnmatchedFills = !state.showUnmatchedFills;
      updateTopbar();
      refreshOverviewPanel();
      draw();
      return;
    }
    const pageUm = getPageItems(p).filter(isUnmatchedFillItem).length;
    const batchUm = state.pages.reduce((s, pg) => s + (pg.items || []).filter(isUnmatchedFillItem).length, 0);
    const scopeBatch = batchUm > pageUm && confirm(`全批次共有 ${batchUm} 个未匹配大题号的 M3 填空框（当前页 ${pageUm} 个）。\n点「确定」一键清理【整批】未配题号框；点「取消」仅清理【当前页】？`);
    const scope = scopeBatch ? "batch" : "page";
    if (!scopeBatch && pageUm === 0) { toast("当前页没有未匹配大题号的填空框", 1800); return; }
    if (!scopeBatch && !confirm(`确认清理当前页的 ${pageUm} 个未匹配大题号填空框？（清理前会自动备份 results.before_purge.json）`)) return;
    try {
      const res = await api("/api/review/purge-unmatched-fills", { scope, page_id: p.id, reviewer: REVIEWER || "审阅员" });
      await hotReloadResults(false);
      toast(`已清理 ${res.removed_count || 0} 个未配题号填空框`, 2800);
    } catch (err) {
      toast("清理失败：" + err.message, 3200);
    }
  };
}

resizeCanvas();
loadAll().then(async () => {
  await applyReviewMirrorStateIfNeeded();
  if (!REV_IS_MIRROR) {
    connectReviewSSE();
    connectReviewHubSSE();
    scheduleReportReviewUiState();
  }
}).catch(err => toast("加载失败：" + err.message, 5000));
