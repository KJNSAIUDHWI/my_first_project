/* ==================== 游戏风键位设置弹窗逻辑（主/副双键位） ==================== */
function renderKeybindDialog() {
  const list = $("kbList");
  list.innerHTML = "";
  KEYBIND_LABELS.forEach(([act, label]) => {
    const row = document.createElement("div");
    row.className = "kb-row";
    row.innerHTML = `<span style="font-size:12.5px;">${label}</span>`;
    const slots = document.createElement("div");
    slots.className = "kb-slots";
    const pair = state.keybinds[act] || ["", ""];
    [0, 1].forEach(slotIdx => {
      const val = pair[slotIdx] || "";
      const isListen = state.listeningAction === act && state.listeningSlot === slotIdx;
      const btn = document.createElement("button");
      btn.className = "kb-btn" + (isListen ? " listening" : "") + (!val && !isListen ? " empty" : "");
      btn.textContent = isListen ? "请按键..." : (val ? fmtKey(val) : (slotIdx === 0 ? "主未设" : "副键位"));
      btn.title = "左键点击重设 · 右键点击清空";
      btn.onclick = () => {
        if (isListen) state.listeningAction = null;
        else { state.listeningAction = act; state.listeningSlot = slotIdx; }
        renderKeybindDialog();
      };
      btn.oncontextmenu = (e) => {
        e.preventDefault();
        state.keybinds[act][slotIdx] = "";
        saveKeybinds(state.keybinds);
        renderKeybindDialog();
        updateTopbar();
        renderRightPanel();
      };
      slots.appendChild(btn);
    });
    row.appendChild(slots);
    list.appendChild(row);
  });
}

$("btnCloseKb").onclick = $("btnDoneKb").onclick = () => {
  state.listeningAction = null;
  $("kbDialog").close();
};
$("btnResetKb").onclick = () => {
  state.keybinds = cloneDefaultKeybinds();
  saveKeybinds(state.keybinds);
  state.listeningAction = null;
  renderKeybindDialog();
  updateTopbar();
  renderRightPanel();
  toast("已恢复默认键位");
};

/* ==================== 统一交互式聚光灯新手引导（纯手动触发） ==================== */
const TOUR_STEPS = [
  {
    selector: "#sidebarLeft",
    title: "试卷列表与审阅进度",
    desc: "左侧展示整批试卷的审阅进度。多人协同审阅时会自动标出谁正在看哪一张；左下角小按钮可按需开关置信度显示（默认隐藏以保持卷面清爽）。",
    onEnter: () => { $("sidebarLeft").classList.remove("collapsed"); setTimeout(resizeCanvas, 210); },
    delay: 240,
  },
  {
    selector: "#canvasHost",
    title: "核对原卷与快捷改字",
    desc: "滑过任意题框自动聚焦当前框与答案气泡，<b>点击题框可固定气泡</b>再从容改字；单击选择题胶囊直接改选项，双击单空重识，按住 <kbd>Alt</kbd> 透视原图。",
    onEnter: () => { if (state.mode !== "view") setMode("view"); },
  },
  {
    selector: "#btnModeEdit",
    title: "原地调框与补框 (E)",
    desc: "题框画偏或漏框时，点这里（或按 <kbd>E</kbd>）进入调框：<b>左键长按拖动</b>画新框，<b>左键单击</b>选中框后可拖边缩放/移动，<b>右键单击</b>删框，画完按 <kbd>R</kbd> 调 API 重识（<kbd>Ctrl+Z</kbd> 撤销）。",
    tryLabel: "切到调框看看",
    onTry: () => { setMode(state.mode === "edit" ? "view" : "edit"); },
  },
  {
    selector: "#btnFillDisplayMode",
    fallbackSelector: "#topPageTitle",
    title: "右侧答案总览栏（按需展开）",
    desc: "默认聚焦原卷卷面；点这里可随时展开或收起右侧全页答案清单，方便集中核对选择题和所有填空大题。",
    onEnter: () => { if (state.mode !== "view") setMode("view"); },
    tryLabel: "切换右侧总览看看",
    onTry: () => { $("btnFillDisplayMode").click(); },
  },
  {
    selector: "#btnMoreMenu",
    fallbackSelector: "#topPageTitle",
    title: "更多选项与自定义快捷键",
    desc: "点「更多」可按需开启置信度提醒、隐藏叠加层、自定义所有主/副快捷键，或随时重播本引导。",
    tryLabel: "打开键位设置",
    onTry: () => { $("btnKeybinds").click(); },
  },
  {
    selector: "#btnSubmitNext",
    title: "保存并切下一张 (D)",
    desc: "本页核对无误后，点这里（或按 <kbd>D</kbd>）保存改动，系统会自动切到下一张尚未被他人占用的未审试卷。",
  },
];

function startTour() {
  if (!window.AppTour) return;
  const accent = state.workMode === "iteration" ? "#2563EB" : "#0F766E";
  window.AppTour.start(TOUR_STEPS, { theme: "light", accent });
}
function endTour() {
  if (window.AppTour) window.AppTour.stop();
}

/* ==================== 控件与全局键盘绑定 ==================== */
$("btnMoreMenu").onclick = (e) => {
  e.stopPropagation();
  $("moreMenu").classList.toggle("open");
};
document.addEventListener("click", (e) => {
  const m = $("moreMenu");
  if (m && m.classList.contains("open") && !e.target.closest(".more-wrap")) {
    m.classList.remove("open");
  }
});
$("btnLowConf").onclick = () => jumpNextLowConf();
$("btnGuide").onclick = () => { $("moreMenu").classList.remove("open"); startTour(); };
$("btnToggleLeft").onclick = () => { $("sidebarLeft").classList.toggle("collapsed"); setTimeout(resizeCanvas, 200); };
$("btnToggleRight").onclick = () => { $("moreMenu").classList.remove("open"); $("sidebarRight").classList.toggle("collapsed"); setTimeout(resizeCanvas, 200); };
$("btnKeybinds").onclick = () => {
  $("moreMenu").classList.remove("open");
  state.listeningAction = null;
  renderKeybindDialog();
  $("kbDialog").showModal();
};
$("btnModeView").onclick = () => setMode("view");
$("btnModeEdit").onclick = () => setMode("edit");
$("btnPrev").onclick = () => openPage(state.pageIdx - 1);
$("btnSubmitNext").onclick = () => submitCurrentPage(true);
$("btnFit").onclick = () => { fitCanvas(); draw(); };
$("btnZoomIn").onclick = () => { state.scale = Math.min(8, state.scale * 1.2); $("zoomLabel").textContent = Math.round(state.scale * 100) + "%"; draw(); };
$("btnZoomOut").onclick = () => { state.scale = Math.max(0.08, state.scale / 1.2); $("zoomLabel").textContent = Math.round(state.scale * 100) + "%"; draw(); };
$("chkConf").onchange = (ev) => setShowConf(ev.target.checked, true);
if ($("btnToggleConfLeft")) $("btnToggleConfLeft").onclick = () => setShowConf(!state.showConf, true);
$("chkOverlay").onchange = (ev) => { state.showOverlay = ev.target.checked; fitCanvas(); draw(); };
$("btnFillDisplayMode").onclick = () => {
  state.fillDisplayMode = state.fillDisplayMode === "hover" ? "margin" : "hover";
  localStorage.setItem("reviewFillDisplayMode", state.fillDisplayMode);
  state.pinnedItemId = null;
  state.hoverItemId = null;
  state.hoverSource = null;
  state.hoverInPopover = false;
  if (state.fillDisplayMode === "margin") {
    const leftBar = $("sidebarLeft");
    if (leftBar && !leftBar.classList.contains("collapsed") && window.innerWidth < 1280) {
      leftBar.classList.add("collapsed");
    }
  }
  updateTopbar();
  renderRightPanel();
  syncRightSidebarVisibility(true);
  draw();
  if (state.fillDisplayMode === "margin" && state.selectedItemId && typeof centerOverviewCard === "function") {
    setTimeout(() => centerOverviewCard(state.selectedItemId, 0), 60);
  }
  toast(state.fillDisplayMode === "margin"
    ? "已展开右侧答案总览栏（卷面悬停与点框固定同样可用）"
    : "已收起右侧答案总览栏", 2000);
};
$("btnRefreshNow").onclick = () => hotReloadResults(true);

window.addEventListener("keydown", (ev) => {
  // 正在监听游戏改键位
  if (state.listeningAction) {
    ev.preventDefault();
    ev.stopPropagation();
    if (ev.key === "Escape") {
      state.listeningAction = null;
      renderKeybindDialog();
      return;
    }
    if (["Control", "Shift", "Alt", "Meta"].includes(ev.key)) return;
    const nk = ev.key.toLowerCase();
    // 清除其他槽位上的重复冲突绑定
    for (const [act, pair] of Object.entries(state.keybinds)) {
      if (pair[0] === nk) pair[0] = "";
      if (pair[1] === nk) pair[1] = "";
    }
    state.keybinds[state.listeningAction][state.listeningSlot] = nk;
    saveKeybinds(state.keybinds);
    state.listeningAction = null;
    renderKeybindDialog();
    updateTopbar();
    renderRightPanel();
    return;
  }

  const tag = (ev.target && ev.target.tagName || "").toLowerCase();
  if (tag === "input" || tag === "textarea" || tag === "select") return;

  // 按住 Alt 临时透视隐藏答案浮层
  if (ev.key === "Alt") {
    ev.preventDefault();
    overlayLayer.classList.add("peek-hide");
    return;
  }
  if (ev.code === "Space") { spaceDown = true; return; }
  if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "z" && state.mode === "edit") {
    ev.preventDefault();
    undoBoxEdit();
    return;
  }
  if (ev.ctrlKey || ev.metaKey || ev.altKey) return;

  if (ev.key === "Escape") {
    if (state.subboxTarget) { cancelSubboxReOcr(); return; }
    if (state.multiSelect) { state.multiSelect = null; updateMultiBlankBarUI(); refreshOverviewPanel(); draw(); return; }
    if (state.inlineBlankEdit || state.inlineChipEdit) {
      state.inlineBlankEdit = null;
      state.inlineChipEdit = null;
      refreshOverviewPanel();
      draw();
      return;
    }
    if (tourIdx >= 0) { endTour(); return; }
    if (state.mode === "edit" && state.selectedBoxIdx >= 0) {
      state.selectedBoxIdx = -1;
      renderRightPanel();
      draw();
      return;
    }
    if (state.editingPopItemId || state.pinnedItemId || state.selectedItemId || state.hoverItemId || state.focusedLowConf) {
      clearHoverTimer();
      state.editingPopItemId = null;
      state.pinnedItemId = null;
      state.selectedItemId = null;
      state.hoverItemId = null;
      state.hoverSource = null;
      state.hoverInPopover = false;
      state.focusedLowConf = null;
      refreshOverviewPanel();
      draw();
      return;
    }
  }
  const k = ev.key.toLowerCase();
  if (state.mode === "view" && state.multiSelect && state.multiSelect.slots.length >= 2 && matchActionKey("recognizeBox", k)) {
    ev.preventDefault();
    const p = currentPage();
    const it = p && getPageItems(p).find(x => x.id === state.multiSelect.itemId);
    if (it) enterSubboxReOcr(it, state.multiSelect.slots);
    return;
  }
  if (matchActionKey("nextSubmit", k)) { ev.preventDefault(); submitCurrentPage(true); }
  else if (matchActionKey("prevPage", k)) { ev.preventDefault(); openPage(state.pageIdx - 1); }
  else if (matchActionKey("toggleMode", k)) { ev.preventDefault(); setMode(state.mode === "edit" ? "view" : "edit"); }
  else if (matchActionKey("fitCanvas", k)) { ev.preventDefault(); state.focusedLowConf = null; fitCanvas(); draw(); }
  else if (matchActionKey("toggleAns", k)) {
    ev.preventDefault();
    state.showOverlay = !state.showOverlay;
    $("chkOverlay").checked = state.showOverlay;
    draw();
  } else if (matchActionKey("nextLowConf", k)) {
    ev.preventDefault();
    jumpNextLowConf();
  } else if (state.mode === "edit" && matchActionKey("deleteBox", k)) {
    ev.preventDefault();
    deleteBoxAt(state.selectedBoxIdx);
  } else if (state.mode === "edit" && matchActionKey("recognizeBox", k)) {
    ev.preventDefault();
    recognizeBoxIndices([state.selectedBoxIdx]);
  } else if (state.mode === "edit") {
    for (const cid of CLS_ORDER) {
      if (matchActionKey("cls_" + cid, k)) {
        ev.preventDefault();
        state.activeCls = cid;
        state.showLayers[BOX_META[cid].stage] = true;
        if (state.selectedBoxIdx >= 0 && state.workingBoxes[state.selectedBoxIdx] && state.workingBoxes[state.selectedBoxIdx].cls !== cid) {
          state.selectedBoxIdx = -1;
        }
        renderRightPanel();
        draw();
        break;
      }
    }
  }
});
window.addEventListener("keyup", (ev) => {
  if (ev.code === "Space") spaceDown = false;
  if (ev.key === "Alt") overlayLayer.classList.remove("peek-hide");
});
window.addEventListener("blur", () => {
  spaceDown = false;
  overlayLayer.classList.remove("peek-hide");
});
window.addEventListener("resize", resizeCanvas);

// 每 3 秒静默拉取多人实时状态 + 后台增量识别结果热合并
async function pollLive() {
  if (document.hidden || state.saving) return;
  try {
    const data = await api("/api/live");
    if (!data || !data.ok) return;
    const prevRev = (state.feedback && state.feedback.revision) || 0;
    const nextRev = (data.feedback && data.feedback.revision) || 0;
    const locksChanged = JSON.stringify(data.locks || {}) !== JSON.stringify(state.locks || {});
    const mtimeChanged = Boolean(data.results_mtime && data.results_mtime !== state.resultsMtime);
    if (data.locks) state.locks = data.locks;
    if (data.feedback && nextRev !== prevRev) state.feedback = data.feedback;
    if (data.work_mode && data.work_mode !== state.workMode) {
      state.workMode = data.work_mode;
      state.showUnmatchedFills = state.workMode === "iteration";
      updateTopbar();
      renderRightPanel();
      draw();
    }
    if (data.grading) state.grading = data.grading;
    if (mtimeChanged) {
      await hotReloadResults(false);
    } else if (locksChanged || nextRev !== prevRev) {
      renderLeftList();
      updateWorkloadBar();
      if (nextRev !== prevRev) refreshOverviewPanel();
      $("leftSummary").textContent = `${state.pages.filter(isPageDone).length}/${state.pages.length}`;
    }
  } catch {}
}

setInterval(pollLive, 3000);

setInterval(() => {
  const p = currentPage();
  if (p) api("/api/heartbeat", { page_id: p.id, client_id: CLIENT_ID, user: REVIEWER || "成员" }).catch(() => {});
}, 20000);

window.addEventListener("beforeunload", (ev) => {
  const p = currentPage();
  if (p && navigator.sendBeacon) {
    navigator.sendBeacon("/api/release", JSON.stringify({ client_id: CLIENT_ID, page_id: p.id, token: TOKEN }));
  }
  if (state.boxesModified || state.itemsModified || Object.keys(state.itemEdits).length > 0) {
    ev.preventDefault();
    ev.returnValue = "";
  }
});

