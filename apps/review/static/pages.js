async function hotReloadResults(showToast = false) {
  try {
    const data = await api("/api/state");
    if (!data || !data.result) return;
    const prevId = currentPage() ? currentPage().id : null;
    state.result = data.result;
    if (data.results_mtime) state.resultsMtime = data.results_mtime;
    if (data.feedback) state.feedback = data.feedback;
    if (data.locks) state.locks = data.locks;
    if (data.work_mode) state.workMode = data.work_mode;
    if (data.grading) state.grading = data.grading;
    if (data.row_layouts && typeof data.row_layouts === "object") {
      state.rowLayouts = data.row_layouts;
    } else if (data.result && data.result.row_layouts && typeof data.result.row_layouts === "object") {
      state.rowLayouts = data.result.row_layouts;
    }
    state.pages = (data.result && data.result.pages) || [];
    if (prevId) {
      const idx = state.pages.findIndex(p => p.id === prevId);
      if (idx >= 0) state.pageIdx = idx;
    }
    const cur = currentPage();
    if (cur && !state.boxesModified && !state.itemsModified) {
      state.workingBoxes = JSON.parse(JSON.stringify(getPageBoxes(cur)));
      state.workingItems = JSON.parse(JSON.stringify(getRawPageItems(cur)));
      bindBoxesAndItems(state.workingBoxes, state.workingItems);
    }
    updateLiveRunBanner();
    updateTopbar();
    renderLeftList();
    renderRightPanel();
    draw();
    if (showToast) toast("已同步最新识别结果", 1400);
  } catch {}
}

/* ==================== 页面加载与切换 ==================== */
async function loadAll() {
  const data = await api("/api/state");
  if (!REVIEWER && data && data.default_user_name) {
    REVIEWER = String(data.default_user_name).trim();
  }
  state.result = data.result;
  state.resultsMtime = data.results_mtime || 0;
  state.feedback = data.feedback || { revision: 0, items: {} };
  state.locks = data.locks || {};
  state.workMode = data.work_mode === "iteration" ? "iteration" : "grading";
  state.showUnmatchedFills = state.workMode === "iteration";
  state.grading = data.grading || null;
  state.rowLayouts = (data.row_layouts && typeof data.row_layouts === "object")
    ? data.row_layouts
    : ((data.result && data.result.row_layouts && typeof data.result.row_layouts === "object") ? data.result.row_layouts : {});
  state.pages = (data.result && data.result.pages) || [];
  if ($("chkConf")) $("chkConf").checked = state.showConf;
  if ($("sfChkConf")) $("sfChkConf").checked = state.showConf;
  if ($("chkGradingColors")) $("chkGradingColors").checked = state.showGradingColors;
  if ($("sfChkGradingColors")) $("sfChkGradingColors").checked = state.showGradingColors;
  document.body.classList.toggle("show-conf", state.showConf);
  updateLiveRunBanner();

  const visIdxs = getVisiblePageIndices();
  const pool = visIdxs.length ? visIdxs : state.pages.map((_, i) => i);
  const nonEmptyPool = pool.filter(i => !isPageEmpty(state.pages[i]));
  const pickPool = nonEmptyPool.length ? nonEmptyPool : pool;
  // 优先找第一张「有答题区、未审且未被他人锁定」的可见试卷，避免一进来落到背面空页或与他人撞车
  let startIdx = pickPool.find(i => {
    const p = state.pages[i];
    const lk = state.locks[p.id];
    const lockedOther = lk && lk.client_id !== CLIENT_ID;
    return !isPageDone(p) && !lockedOther;
  });
  if (startIdx === undefined) startIdx = pickPool.find(i => !isPageDone(state.pages[i]));
  if (startIdx === undefined) startIdx = pickPool.length ? pickPool[0] : 0;
  syncRightSidebarVisibility(false);
  await openPage(startIdx, true, true);
}

function isPageEmpty(p) {
  if (!p) return true;
  return getPageItems(p).length === 0;
}

function isPageManuallyEdited(p) {
  if (!p) return false;
  const fbItems = state.feedback.items || {};
  const pRec = fbItems[p.id];
  if (pRec && Array.isArray(pRec.boxes) && pRec.boxes.length > 0 && pRec.boxes_modified) return true;
  const items = getPageItems(p);
  for (let i = 0; i < items.length; i++) {
    const it = items[i];
    if (p === currentPage() && state.itemEdits[it.id]) return true;
    const rec = fbItems[it.id];
    if (rec && (rec.label === "已订正" || rec.correction || rec.answer !== undefined || (rec.answers_override && Object.keys(rec.answers_override).length > 0))) {
      return true;
    }
  }
  return false;
}

function getVisiblePageIndices() {
  const mode = state.pageFilter || "all";
  const out = [];
  state.pages.forEach((p, idx) => {
    const empty = isPageEmpty(p);
    const done = isPageDone(p);
    if (mode === "non_empty" && empty) return;
    if (mode === "empty" && !empty) return;
    if (mode === "todo" && done) return;
    out.push(idx);
  });
  return out;
}

function findAdjacentVisiblePageIdx(dir) {
  const vis = getVisiblePageIndices();
  if (!vis.length) return -1;
  const pos = vis.indexOf(state.pageIdx);
  if (pos >= 0) {
    const nxt = pos + (dir > 0 ? 1 : -1);
    return (nxt >= 0 && nxt < vis.length) ? vis[nxt] : -1;
  }
  // 当前页不在筛选集内时，找指定方向上最近的可见页
  if (dir > 0) {
    const found = vis.find(i => i > state.pageIdx);
    return found !== undefined ? found : -1;
  }
  for (let k = vis.length - 1; k >= 0; k--) {
    if (vis[k] < state.pageIdx) return vis[k];
  }
  return -1;
}

async function openAdjacentVisiblePage(dir) {
  const targetIdx = findAdjacentVisiblePageIdx(dir);
  if (targetIdx < 0) {
    toast(dir > 0 ? "已是当前列表最后一张" : "已是当前列表第一张", 1400);
    return;
  }
  await openPage(targetIdx);
}

function setPageFilter(mode, showTip = false) {
  const valid = ["all", "non_empty", "empty", "todo"];
  state.pageFilter = valid.includes(mode) ? mode : "all";
  try { localStorage.setItem("reviewPageFilter", state.pageFilter); } catch {}
  updateTopbar();
  renderLeftList();
  const vis = getVisiblePageIndices();
  if (vis.length > 0 && !vis.includes(state.pageIdx)) {
    const dirty = state.boxesModified || state.itemsModified || Object.keys(state.itemEdits).length > 0;
    if (!dirty) openPage(vis[0], true, false);
  }
  if (showTip) {
    const labelMap = {
      all: "显示全部页面",
      non_empty: "已隐藏无答题区页（背面）",
      empty: "仅显示无答题区页",
      todo: "仅显示未审页面",
    };
    toast(labelMap[state.pageFilter] || "已更新筛选", 1500);
  }
}

function setShowGradingColors(on, showTip = false) {
  state.showGradingColors = Boolean(on);
  try { localStorage.setItem("reviewShowGradingColors", state.showGradingColors ? "1" : "0"); } catch {}
  if ($("chkGradingColors")) $("chkGradingColors").checked = state.showGradingColors;
  if ($("sfChkGradingColors")) $("sfChkGradingColors").checked = state.showGradingColors;
  updateTopbar();
  renderLeftList();
  renderRightPanel();
  draw();
  if (showTip) {
    toast(state.showGradingColors ? "已开启判分对错颜色（绿对 / 红错 / 橙多选半对）" : "已关闭判分颜色（恢复纯核对模式柔和色）", 1800);
  }
}

async function markAllEmptyPagesDone() {
  const targets = state.pages.filter(p => isPageEmpty(p) && !isPageDone(p));
  if (!targets.length) {
    toast("没有待审的无答题区页", 1500);
    return;
  }
  const btn = $("btnMarkEmptyDone");
  if (btn) btn.disabled = true;
  let okCnt = 0;
  try {
    for (const pg of targets) {
      const res = await api("/api/submit-page", {
        page_id: pg.id,
        reviewer: REVIEWER || "成员",
        client_id: CLIENT_ID,
        page_status: "已确认",
        boxes: getPageBoxes(pg),
        boxes_modified: false,
        items: getRawPageItems(pg),
        items_modified: false,
        sync_log: false,
        item_edits: {},
      });
      if (res.feedback) state.feedback = res.feedback;
      if (res.locks) state.locks = res.locks;
      okCnt += 1;
    }
    updateTopbar();
    renderLeftList();
    toast(`已将 ${okCnt} 张无答题区页批量标为已审`, 2100);
  } catch (err) {
    toast("批量标已审失败：" + err.message, 3000);
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function openPage(idx, skipDirtyWarn = false, skipLockWarn = false) {
  if (!state.pages.length) return;
  idx = Math.max(0, Math.min(state.pages.length - 1, idx));
  const targetPage = state.pages[idx];
  if (!skipLockWarn && targetPage) {
    const lk = state.locks[targetPage.id];
    if (lk && lk.client_id !== CLIENT_ID) {
      if (!confirm(`【${lk.user || "其他成员"}】当前正在审阅「${targetPage.name}」。\n继续进入会接管该页编辑权，确定要打开吗？`)) {
        return;
      }
    }
  }
  if (!skipDirtyWarn && (state.boxesModified || state.itemsModified || Object.keys(state.itemEdits).length > 0)) {
    if (!confirm(`当前页有未保存改动，切换将丢弃。确认切换吗？\n（提示：按 ${primaryKeyLabel("nextSubmit")} 可直接保存并下一张）`)) {
      return;
    }
  }
  const isMirror = (typeof REV_IS_MIRROR !== "undefined" && REV_IS_MIRROR) || new URLSearchParams(window.location.search).get("mirror") === "1";
  const prev = currentPage();
  if (!isMirror && prev && prev.id && prev.id !== targetPage.id) {
    api("/api/release", { client_id: CLIENT_ID, page_id: prev.id }).catch(() => {});
  }

  state.pageIdx = idx;
  const p = currentPage();
  state.workingBoxes = JSON.parse(JSON.stringify(getPageBoxes(p)));
  state.workingItems = JSON.parse(JSON.stringify(getRawPageItems(p)));
  bindBoxesAndItems(state.workingBoxes, state.workingItems);
  state.boxesModified = false;
  state.itemsModified = false;
  state.recognizingUids = {};
  state.recognizingBusy = false;
  state.undoStack = [];
  state.itemEdits = {};
  state.selectedItemId = null;
  state.pinnedItemId = null;
  state.hoverItemId = null;
  state.hoverSource = null;
  state.hoverInPopover = false;
  if (typeof resetFxAnim === "function") resetFxAnim();
  state.selectedBoxIdx = -1;
  state.hoverBoxIdx = -1;
  state.editingPopItemId = null;
  state.inlineBlankEdit = null;
  state.inlineChipEdit = null;
  state.multiSelect = null;
  state.subboxTarget = null;
  state.lowConfCursor = -1;
  state.focusedLowConf = null;
  state.lowConfDiag = null;
  updateSubboxHudUI();

  if (!isMirror) {
    api("/api/acquire", { page_id: p.id, client_id: CLIENT_ID, user: REVIEWER || "成员", force: true })
      .then(r => { if (r.locks) state.locks = r.locks; renderLeftList(); })
      .catch(() => {});
  }

  updateTopbar();
  renderLeftList();
  renderRightPanel();
  updateDirtyBadge();
  await loadPageImage(p);
}

function loadPageImage(p) {
  return new Promise((resolve) => {
    const src = "/asset/" + p.image;
    if (state.img && state.imgKey === src && state.img.complete) {
      fitCanvas(); draw(); resolve(); return;
    }
    const im = new Image();
    im.onload = () => { state.img = im; state.imgKey = src; fitCanvas(); draw(); resolve(); };
    im.onerror = () => { toast("原卷图片加载失败"); resolve(); };
    im.src = src;
  });
}

function updateTopbar() {
  const p = currentPage();
  const visIdxs = getVisiblePageIndices();
  const visDone = visIdxs.filter(i => isPageDone(state.pages[i])).length;
  const totalCnt = state.pages.length;
  const emptyCnt = state.pages.filter(isPageEmpty).length;
  const nonEmptyCnt = totalCnt - emptyCnt;
  const todoCnt = state.pages.filter(pg => !isPageDone(pg)).length;
  const emptyTodoCnt = state.pages.filter(pg => isPageEmpty(pg) && !isPageDone(pg)).length;

  $("topPageTitle").textContent = p ? `${state.pageIdx + 1}/${totalCnt} · ${p.name}` : "无试卷";
  const sumEl = $("leftSummary");
  if (sumEl) {
    sumEl.textContent = `${visDone}/${visIdxs.length}`;
    sumEl.title = state.pageFilter !== "all"
      ? `当前筛选范围已审 ${visDone}/${visIdxs.length}（整批共 ${totalCnt} 页，含 ${emptyCnt} 页无答题区）`
      : `整批已审 ${visDone}/${totalCnt} 页（含 ${emptyCnt} 页无答题区）`;
  }
  const hasPrevVis = findAdjacentVisiblePageIdx(-1) >= 0;
  const hasNextVis = findAdjacentVisiblePageIdx(1) >= 0;
  const prevOnlyKey = primaryKeyLabel("prevPageOnly");
  const prevSubKey = primaryKeyLabel("prevSubmit");
  const nextOnlyKey = primaryKeyLabel("nextPageOnly");
  const nextKey = primaryKeyLabel("nextSubmit");

  $("btnPrev").disabled = !hasPrevVis;
  $("btnPrev").innerHTML = `${uiIcon("arrowLeft")}<span>上一张 (${escHtml(prevOnlyKey)})</span>`;
  $("btnPrev").title = `仅切到上一张不保存（${prevOnlyKey}）；按 ${prevSubKey} 保存并切上一张`;

  const isIter = state.workMode === "iteration";
  const submitBtn = $("btnSubmitNext");
  submitBtn.innerHTML = isIter
    ? `${uiIcon("layers")}<span>确认并回流训练 (${escHtml(nextKey)})</span>`
    : (hasNextVis
        ? `${uiIcon("check")}<span>确认并下一张 (${escHtml(nextKey)})</span>`
        : `${uiIcon("check")}<span>确认并保存 (${escHtml(nextKey)})</span>`);
  if (typeof bindRevHoverTip === "function") {
    bindRevHoverTip(submitBtn, () => (state.workMode === "iteration"
      ? {
          title: "确认并回流训练库",
          badge: `${nextKey}/${prevSubKey} 保存切页`,
          color: "#2563eb",
          dot: true,
          placement: "below",
          body: `修改的框会写入 data/m1、data/m2、data/m3 训练库并跳至下一张。按 ${prevSubKey} 保存并切上一张，按 ${prevOnlyKey}/${nextOnlyKey} 仅切页不保存。`,
        }
      : {
          title: "确认并保存本页",
          badge: `${nextKey}/${prevSubKey} 保存切页`,
          color: "#9c723b",
          dot: true,
          placement: "below",
          body: `保存本页判分、改字与临时调框并跳至下一张（不会写训练库）。按 ${prevSubKey} 保存并切上一张，按 ${prevOnlyKey}/${nextOnlyKey} 仅浏览不保存。`,
        }));
  }
  $("btnModeEdit").innerHTML = `${uiIcon("crop")}<span>调框 (${escHtml(primaryKeyLabel("toggleMode"))})</span>`;
  $("btnFit").textContent = `适配 (${primaryKeyLabel("fitCanvas")})`;

  $("btnModeView").className = "mode-btn" + (state.mode === "view" ? " active" : "");
  $("btnModeEdit").className = "mode-btn" + (state.mode === "edit" ? " edit-active" : "");
  const msPill = $("modeSwitchPill");
  if (msPill) msPill.dataset.mode = state.mode;
  const pgGrade = getPageGrading(p);
  $("btnModeView").innerHTML = `${uiIcon("eye")}<span>${(pgGrade && !isIter) ? "看分数" : "看答案"}</span>`;

  const iterBadge = $("iterModeBadge");
  if (iterBadge) {
    iterBadge.classList.toggle("show", isIter);
    if (typeof bindRevHoverTip === "function") {
      bindRevHoverTip(iterBadge, () => (state.workMode === "iteration"
        ? {
            title: "当前为模型迭代模式",
            badge: "同步 8888",
            color: "#2563eb",
            dot: true,
            placement: "below",
            body: "调框改动不再是临时调整，按确认后会持久写入并自动创建 data/m1、data/m2、data/m3 训练目录与标注日志；若只需常规改卷，可在 8888 工作台或右上角「更多」切回改卷模式。",
          }
        : null));
    }
  }
  const swLbl = $("btnSwitchWorkModeLabel");
  if (swLbl) {
    swLbl.textContent = isIter ? "切回改卷模式（关闭回流）" : "切换到模型迭代模式";
  }
  document.body.dataset.work = isIter ? "iteration" : "grading";
  const hasSchema = Boolean(state.grading && state.grading.has_schema);
  const sp = $("topScorePill");
  if (sp) {
    if (pgGrade && pgGrade.has_schema) {
      const sm = pgGrade.summary || {};
      const pend = sm.pending_count ? ` · 待核${sm.pending_count}` : "";
      sp.textContent = `得分 ${fmtScoreNum(sm.total_earned)}/${fmtScoreNum(sm.total_possible)}${pend}`;
      sp.classList.add("show");
    } else {
      sp.classList.remove("show");
    }
  }
  const csvBtn = $("btnExportCsv");
  if (csvBtn) csvBtn.style.display = hasSchema ? "" : "none";

  // 同步判分颜色开关（无答案时置灰说明）
  const rowMoreGc = $("rowChkGradingColors");
  if (rowMoreGc) rowMoreGc.style.display = hasSchema ? "" : "none";
  if ($("chkGradingColors")) $("chkGradingColors").checked = state.showGradingColors;
  const sfRowGc = $("sfRowGradingColors");
  if (sfRowGc) sfRowGc.classList.toggle("disabled", !hasSchema);
  if ($("sfChkGradingColors")) $("sfChkGradingColors").checked = state.showGradingColors;
  if ($("sfChkConf")) $("sfChkConf").checked = state.showConf;

  // 同步漏斗筛选器状态与计数
  if ($("sfCntAll")) $("sfCntAll").textContent = String(totalCnt);
  if ($("sfCntNonEmpty")) $("sfCntNonEmpty").textContent = String(nonEmptyCnt);
  if ($("sfCntEmpty")) $("sfCntEmpty").textContent = String(emptyCnt);
  if ($("sfCntTodo")) $("sfCntTodo").textContent = String(todoCnt);
  const scopeNames = { all: "全部", non_empty: "已隐藏背面", empty: "仅空页", todo: "仅未审" };
  if ($("sfScopeHint")) $("sfScopeHint").textContent = scopeNames[state.pageFilter] || "全部";
  const radioList = $("sfRadioList");
  if (radioList) {
    radioList.querySelectorAll(".sf-opt").forEach(btn => {
      btn.classList.toggle("active", btn.dataset.filter === state.pageFilter);
    });
  }
  const filterBtn = $("btnLeftFilter");
  if (filterBtn) {
    const anyActive = state.pageFilter !== "all" || state.showConf || (hasSchema && !state.showGradingColors);
    filterBtn.classList.toggle("active", anyActive);
  }
  const chip = $("sideFilterChip");
  const chipTxt = $("sideFilterChipText");
  if (chip && chipTxt) {
    const showChip = state.pageFilter !== "all";
    chip.classList.toggle("show", showChip);
    if (showChip) {
      chipTxt.textContent = `${scopeNames[state.pageFilter]}（${visIdxs.length}/${totalCnt}页）`;
    }
  }
  const markBtn = $("btnMarkEmptyDone");
  const markSep = $("sfEmptyActionSep");
  if (markBtn && markSep) {
    const showMark = emptyTodoCnt > 0;
    markBtn.style.display = showMark ? "" : "none";
    markSep.style.display = showMark ? "" : "none";
    if (showMark) markBtn.textContent = `将全部无答题区页标为已审 (${emptyTodoCnt}页)`;
  }

  // 未匹配大题号 M3 填空框：改卷看分默认隐藏并给轻提示；迭代模式默认显示并支持一键清理
  const umBtn = $("btnUnmatchedFills");
  if (umBtn && p) {
    const pageUmCnt = getPageItems(p).filter(isUnmatchedFillItem).length;
    const batchUmCnt = state.pages.reduce((s, pg) => s + (pg.items || []).filter(isUnmatchedFillItem).length, 0);
    if (pageUmCnt > 0 || (state.workMode === "iteration" && batchUmCnt > 0)) {
      umBtn.classList.add("show");
      if (state.workMode === "grading") {
        umBtn.classList.add("subtle");
        umBtn.innerHTML = state.showUnmatchedFills
          ? `${uiIcon("eye", "ui-ico-sm")}<span>显示中(${pageUmCnt}无题号) · 隐藏</span>`
          : `${uiIcon("eyeOff", "ui-ico-sm")}<span>已隐藏 ${pageUmCnt} 无题号框</span>`;
        umBtn.title = "改卷模式下默认隐藏未匹配到大题题号的填空框；点击可临时切换显隐";
      } else {
        umBtn.classList.remove("subtle");
        umBtn.innerHTML = `${uiIcon("eraser", "ui-ico-sm")}<span>清理无题号框 (页${pageUmCnt}/批${batchUmCnt})</span>`;
        umBtn.title = "迭代模式：一键去除未匹配到大题题号的 M3 填空框（支持当前页或整批，清理前自动备份）";
      }
    } else {
      umBtn.classList.remove("show");
    }
  }

  const fillBtn = $("btnFillDisplayMode");
  if (fillBtn) {
    const overviewOpen = state.fillDisplayMode === "margin";
    fillBtn.innerHTML = `${uiIcon("panelRight")}<span>侧栏总览</span>`;
    fillBtn.classList.toggle("btn-ai-soft", overviewOpen);
    fillBtn.setAttribute("aria-pressed", overviewOpen ? "true" : "false");
    fillBtn.style.display = state.mode === "view" ? "" : "none";
  }
  $("canvasHint").textContent = state.mode === "edit"
    ? `左键长按拖画新框 · 单击选中后缩放/移动 · 右键删框 · ${primaryKeyLabel("recognizeBox")} 识别选中框 · Ctrl+Z 撤销`
    : (state.showConf
        ? `滑过预览 · 点框固定 · 右键低置框看环节并信任 · ${prevSubKey}/${nextKey} 保存切页 · ${prevOnlyKey}/${nextOnlyKey} 仅切页`
        : `滑过预览 · 点框固定 · 单击改字 · 双击重识 · ${prevSubKey}/${nextKey} 保存切页 · ${prevOnlyKey}/${nextOnlyKey} 仅切页`);
  updateWorkloadBar();
  updateLowConfButton();
  updateLiveRunBanner();
}

function setShowConf(on, showTipToast = false) {
  state.showConf = Boolean(on);
  const isMirror = (typeof REV_IS_MIRROR !== "undefined" && REV_IS_MIRROR) || new URLSearchParams(window.location.search).get("mirror") === "1";
  if (!isMirror) {
    try { localStorage.setItem("reviewShowConf", state.showConf ? "1" : "0"); } catch {}
  }
  if ($("chkConf")) $("chkConf").checked = state.showConf;
  if ($("sfChkConf")) $("sfChkConf").checked = state.showConf;
  document.body.classList.toggle("show-conf", state.showConf);
  if (!state.showConf) {
    state.focusedLowConf = null;
    state.lowConfDiag = null;
    state.lowConfCursor = -1;
  }
  updateTopbar();
  renderLeftList();
  renderRightPanel();
  draw();
  if (typeof scheduleReportReviewUiState === "function") scheduleReportReviewUiState();
  if (showTipToast) {
    toast(state.showConf ? "已开启置信度与低置提醒（仅提示未审页）" : "已隐藏置信度与低置提醒", 1700);
  }
}

/* ==================== 多低置信度项一键循环定位（精确到具体框） ==================== */
function getLowConfTargetsForPage(p, useWorkingBoxes = false) {
  if (!p) return [];
  const targets = [];
  const itemList = useWorkingBoxes ? state.workingItems : getRawPageItems(p);
  itemList.forEach(it => {
    if (isItemTrusted(it)) return;
    if ((it.kind === "choice" && isLowConfChoice(it)) || it.error || (it.issues && it.issues.length > 0)) {
      let desc;
      if (it.kind === "choice") {
        desc = describeLowConfChoice(it);
      } else if (it.kind === "unmatched") {
        desc = `M2选择题标框模型(YOLO) · ${(it.issues || []).join("；") || "未配对框"}`;
      } else {
        desc = `第${it.number || "?"}题 · 手写转写大模型(VLM)：${it.error || (it.issues || []).join("；") || "待核对"}`;
      }
      if (it.box && it.box.length === 4) {
        targets.push({ kind: "item", item: it, box: it.box, label: desc });
      }
    }
  });
  const STAGE_MODEL_NAME = {
    m1: "M1版面标框模型(YOLO)",
    m2: "M2选择题标框模型(YOLO)",
    m3: "M3大题标框模型(YOLO)",
  };
  const boxList = useWorkingBoxes ? state.workingBoxes : (p.boxes || []);
  boxList.forEach((b, idx) => {
    if (b.trusted) return;
    const c = typeof b.confidence === "number" ? b.confidence : (typeof b.conf === "number" ? b.conf : null);
    if (c !== null && c < 0.70 && b.box && b.box.length === 4) {
      const meta = BOX_META[b.cls] || { name: String(b.cls), stage: "m1" };
      const modelName = STAGE_MODEL_NAME[meta.stage] || "YOLO标框模型";
      targets.push({ kind: "box", idx, box: b.box, stage: meta.stage, label: `${modelName} · ${meta.name} ${Math.round(c * 100)}%` });
    }
  });
  // 按原卷从上到下、从左到右排序，符合审阅顺序
  targets.sort((a, b) => (a.box[1] - b.box[1]) || (a.box[0] - b.box[0]));
  return targets;
}

function countPageLowConf(p) {
  return getLowConfTargetsForPage(p, p === currentPage()).length;
}

function getLowConfTargets() {
  return getLowConfTargetsForPage(currentPage(), true);
}

function findNextLowConfPageIdx() {
  if (!state.pages.length) return -1;
  for (let step = 1; step < state.pages.length; step++) {
    const idx = (state.pageIdx + step) % state.pages.length;
    const pg = state.pages[idx];
    if (!isPageDone(pg) && countPageLowConf(pg) > 0) return idx;
  }
  return -1;
}

function updateLowConfButton() {
  const btn = $("btnLowConf");
  if (!btn) return;
  if (!state.showConf) {
    btn.style.display = "none";
    return;
  }
  const curPage = currentPage();
  const curDone = isPageDone(curPage);
  const targets = curDone ? [] : getLowConfTargets();
  const keyTag = primaryKeyLabel("nextLowConf");
  if (targets.length > 0) {
    const cur = state.lowConfCursor >= 0 ? ((state.lowConfCursor % targets.length) + 1) : 0;
    btn.style.display = "";
    btn.innerHTML = `${uiIcon("alert", "ui-ico-sm")}<span>${cur > 0 ? `低置 ${cur}/${targets.length}` : `低置 (${targets.length})`} (${escHtml(keyTag)})</span>`;
  } else if (findNextLowConfPageIdx() >= 0) {
    btn.style.display = "";
    btn.innerHTML = `${uiIcon("alert", "ui-ico-sm")}<span>下页低置 (${escHtml(keyTag)})</span>`;
  } else {
    btn.style.display = "none";
  }
}

function panToBoxOnCanvas(box) {
  if (!state.img || !box || box.length !== 4) return;
  const rect = host.getBoundingClientRect();
  const [x1, y1, x2, y2] = box;
  const bw = Math.max(40, x2 - x1);
  const bh = Math.max(24, y2 - y1);
  const cx = (x1 + x2) / 2;
  const cy = (y1 + y2) / 2;
  // 若当前整页缩得很小看不清手写，温和拉近到舒适可读倍率；否则保留当前缩放直接居中对齐
  if (bw * state.scale < Math.min(220, rect.width * 0.36) || bh * state.scale < 36) {
    const targetScale = Math.min((rect.width * 0.72) / bw, (rect.height * 0.38) / bh);
    state.scale = Math.max(state.scale, Math.max(0.5, Math.min(1.45, targetScale)));
  }
  state.tx = rect.width * 0.5 - cx * state.scale;
  state.ty = rect.height * 0.45 - cy * state.scale;
  $("zoomLabel").textContent = Math.round(state.scale * 100) + "%";
}

function focusBoxOnCanvas(box) {
  if (!state.img || !box || box.length !== 4) return;
  const rect = host.getBoundingClientRect();
  const [x1, y1, x2, y2] = box;
  const bw = Math.max(40, x2 - x1);
  const bh = Math.max(24, y2 - y1);
  const cx = (x1 + x2) / 2;
  const cy = (y1 + y2) / 2;
  // 按目标框尺寸智能计算特写比例：小框（如选择题）放大到清晰可辨，大框保持完整可见
  const idealScale = Math.min((rect.width * 0.42) / bw, (rect.height * 0.36) / bh);
  state.scale = Math.max(0.55, Math.min(2.2, idealScale));
  state.tx = rect.width * 0.5 - cx * state.scale;
  state.ty = rect.height * 0.48 - cy * state.scale;
  $("zoomLabel").textContent = Math.round(state.scale * 100) + "%";
}

function focusTargetAt(targets, cursorIdx) {
  const t = targets[cursorIdx];
  if (!t) return;
  state.lowConfCursor = cursorIdx;
  state.focusedLowConf = {
    ...t,
    index: cursorIdx + 1,
    total: targets.length,
  };
  if (t.kind === "box") {
    state.showLayers[t.stage] = true;
    state.showConf = true;
    $("chkConf").checked = true;
    document.body.classList.add("show-conf");
    state.selectedBoxIdx = t.idx;
    state.selectedItemId = null;
    state.editingPopItemId = null;
    if (state.mode === "edit") renderRightPanel();
  } else {
    state.selectedItemId = t.item.id;
    state.selectedBoxIdx = -1;
    state.editingPopItemId = null;
  }
  focusBoxOnCanvas(t.box);
  updateLowConfButton();
  draw();
  if (t.kind === "item" && t.item && typeof centerOverviewCard === "function") {
    centerOverviewCard(t.item.id, 0);
  }
  toast(`已定位低置信度框 ${cursorIdx + 1}/${targets.length}：${t.label}`, 2400);
}

function jumpNextLowConf() {
  if (!state.showConf) setShowConf(true, false);
  const targets = isPageDone(currentPage()) ? [] : getLowConfTargets();
  if (!targets.length) {
    const nextIdx = findNextLowConfPageIdx();
    if (nextIdx >= 0) {
      openPage(nextIdx).then(() => {
        const nextTargets = getLowConfTargets();
        if (nextTargets.length) focusTargetAt(nextTargets, 0);
      });
    } else {
      toast("本批未审试卷没有待排查的低置信度项", 1800);
    }
    return;
  }
  // 本页已经定位到最后一个低置框时，如果还有其他页含低置框，直接串联跳到下一页的第 1 个低置框
  if (state.lowConfCursor >= targets.length - 1) {
    const nextIdx = findNextLowConfPageIdx();
    if (nextIdx >= 0) {
      openPage(nextIdx).then(() => {
        const nextTargets = getLowConfTargets();
        if (nextTargets.length) focusTargetAt(nextTargets, 0);
      });
      return;
    }
  }
  const nextCur = (state.lowConfCursor + 1) % targets.length;
  focusTargetAt(targets, nextCur);
}

function escHtml(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function renderLeftList() {
  const list = $("pageList");
  list.innerHTML = "";
  const visIdxs = getVisiblePageIndices();
  if (!visIdxs.length) {
    const emptyEl = document.createElement("div");
    emptyEl.className = "ov-empty";
    emptyEl.style.margin = "8px 4px";
    emptyEl.innerHTML = `<div>当前筛选下暂无试卷</div><button type="button" id="btnEmptyShowAll" style="margin-top:8px;">显示全部页面</button>`;
    emptyEl.querySelector("#btnEmptyShowAll").onclick = () => setPageFilter("all", false);
    list.appendChild(emptyEl);
    return;
  }
  visIdxs.forEach(idx => {
    const p = state.pages[idx];
    const done = isPageDone(p);
    const empty = isPageEmpty(p);
    const edited = isPageManuallyEdited(p);
    const doneRec = (state.feedback.items || {})[p.id] || null;
    const lowCnt = countPageLowConf(p);
    const itemsCnt = getPageItems(p).length;
    const lk = state.locks[p.id];
    const lockedOther = lk && lk.client_id !== CLIENT_ID;
    const lockedMine = lk && lk.client_id === CLIENT_ID;
    const pgGrade = getPageGrading(p);

    const row = document.createElement("div");
    row.className = "page-row" + (idx === state.pageIdx ? " active" : "") + (empty ? " empty-page" : "");
    row.dataset.pageIdx = String(idx);
    row.onclick = () => openPage(idx);

    const shortName = p.name.length > 15 ? p.name.slice(-13) : p.name;
    // 严格互斥的右侧单状态标签：他人锁定 > 审阅中 > 已审 > 空页 > 待审
    let badgeHtml;
    if (lockedOther) {
      badgeHtml = `<span class="badge badge-lock" title="${escHtml(lk.user)} 正在审阅此页">${uiIcon("lock", "ui-ico-xs")}<span>${escHtml(lk.user)}</span></span>`;
    } else if (lockedMine && idx === state.pageIdx && !done) {
      badgeHtml = `<span class="badge badge-active">${uiIcon("pen", "ui-ico-xs")}<span>审阅中</span></span>`;
    } else if (done) {
      badgeHtml = `<span class="badge badge-done">${uiIcon("check", "ui-ico-xs")}<span>已审</span></span>`;
    } else if (empty) {
      badgeHtml = `<span class="badge badge-empty" title="未检测到答题区（如试卷背面或空白页）">空页</span>`;
    } else {
      badgeHtml = `<span class="badge badge-todo">待审</span>`;
    }

    const subParts = [itemsCnt > 0 ? `${itemsCnt}题` : "无答题区"];
    if (done && doneRec && doneRec.reviewer) subParts.push(`${doneRec.reviewer}审`);

    row.innerHTML = `
      <div class="page-row-main">
        <div class="page-row-name">${String(idx + 1).padStart(2, "0")} · ${escHtml(shortName)}</div>
        <div class="page-row-sub"><span>${escHtml(subParts.join(" · "))}</span></div>
      </div>
      ${badgeHtml}
    `;
    const subEl = row.querySelector(".page-row-sub");
    if (!empty && pgGrade && pgGrade.has_schema && pgGrade.summary && pgGrade.summary.total_possible > 0) {
      const scEl = document.createElement("span");
      scEl.className = "page-score-tag";
      scEl.textContent = `${fmtScoreNum(pgGrade.summary.total_earned)}/${fmtScoreNum(pgGrade.summary.total_possible)}`;
      scEl.title = `当前页得分 ${scEl.textContent} 分`;
      subEl.appendChild(scEl);
    }
    if (edited) {
      const edEl = document.createElement("span");
      edEl.className = "page-edited-tag";
      edEl.textContent = "已改";
      edEl.title = "本页包含人工订正记录";
      subEl.appendChild(edEl);
    }
    if (state.distilledPageIds && state.distilledPageIds.has(p.id)) {
      const dEl = document.createElement("span");
      dEl.className = "page-distill-dot";
      dEl.innerHTML = "<i></i>已蒸馏";
      dEl.title = "本页已由 API 蒸馏实时更新";
      subEl.appendChild(dEl);
    }
    if (state.showConf && !done && lowCnt > 0) {
      const pill = document.createElement("span");
      pill.className = "lowconf-pill-btn";
      pill.innerHTML = `${uiIcon("alert", "ui-ico-xs")}<span>${lowCnt}低置</span>`;
      pill.title = "点击直接定位并放大到该页第 1 个低置信度框";
      pill.onclick = (e) => {
        e.stopPropagation();
        if (idx === state.pageIdx) {
          jumpNextLowConf();
        } else {
          openPage(idx).then(() => {
            const nextTargets = getLowConfTargets();
            if (nextTargets.length) focusTargetAt(nextTargets, 0);
          });
        }
      };
      subEl.appendChild(pill);
    }
    list.appendChild(row);
  });
}

