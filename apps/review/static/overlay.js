/* ==================== 卷面答案层（徽章/悬浮气泡/编辑条/低置右键诊断） ==================== */
function getIdentityCompactText(it) {
  const edited = getFillDisplayText(it);
  if (state.itemEdits[it.id] || ((state.feedback.items || {})[it.id] || {}).correction) return edited;
  if (it.transcription) {
    const nm = it.transcription.name || "";
    const sid = it.transcription.sid || "";
    if (nm || sid) return [nm, sid].filter(Boolean).join(" · ");
  }
  return edited || "姓名学号";
}

function renderLowConfFocusOverlay() {
  const f = state.focusedLowConf;
  if (!state.showConf || !f || !state.img || !f.box || f.box.length !== 4) return;
  const [x1, y1, x2, y2] = f.box;
  const sx1 = x1 * state.scale + state.tx;
  const sy1 = y1 * state.scale + state.ty;
  const sx2 = x2 * state.scale + state.tx;
  const sy2 = y2 * state.scale + state.ty;

  const boxEl = document.createElement("div");
  boxEl.className = "lowconf-focus-box";
  boxEl.style.left = Math.round(sx1 - 3) + "px";
  boxEl.style.top = Math.round(sy1 - 3) + "px";
  boxEl.style.width = Math.max(16, Math.round(sx2 - sx1 + 6)) + "px";
  boxEl.style.height = Math.max(16, Math.round(sy2 - sy1 + 6)) + "px";

  const tag = document.createElement("div");
  tag.className = "lowconf-focus-tag";
  const actionHint = f.kind === "box"
    ? (state.mode === "edit" ? "已选中可调" : "点文字调框")
    : "点文字改答案";
  const txt = document.createElement("span");
  txt.style.cssText = "display:inline-flex;align-items:center;gap:4px;";
  txt.innerHTML = `${uiIcon("alert", "ui-ico-xs")}<span>低置 ${f.index}/${f.total} · ${escHtml(f.label)} · ${escHtml(actionHint)}</span>`;
  tag.appendChild(txt);

  const trustBtn = document.createElement("button");
  trustBtn.className = "lowconf-trust-btn";
  trustBtn.innerHTML = `${uiIcon("check", "ui-ico-xs")}<span>信任无误</span>`;
  trustBtn.title = "确认此处识别无误，立即清除低置信度紫色警告";
  trustBtn.onmousedown = (e) => { e.stopPropagation(); };
  trustBtn.onclick = (e) => {
    e.stopPropagation();
    trustLowConfTarget(f);
  };
  tag.appendChild(trustBtn);
  // 如果靠近画布顶部，把标签移到框下方，避免被顶栏裁切
  if (sy1 < 36) {
    tag.style.bottom = "auto";
    tag.style.top = "calc(100% + 5px)";
  }
  tag.onmousedown = (e) => { if (e.button === 0 && !spaceDown) e.stopPropagation(); };
  tag.onclick = (e) => {
    e.stopPropagation();
    if (f.kind === "box") {
      if (state.mode !== "edit") {
        setMode("edit");
      }
      state.showLayers[f.stage] = true;
      state.showConf = true;
      $("chkConf").checked = true;
      document.body.classList.add("show-conf");
      state.selectedBoxIdx = f.idx;
      renderRightPanel();
      draw();
    } else if (f.item) {
      if (state.mode !== "view") setMode("view");
      openInlineEditor(f.item);
    }
  };
  boxEl.appendChild(tag);
  overlayLayer.appendChild(boxEl);
}

let hoverHideTimer = null;
const HOVER_HOLD_MS = 90;
function clearHoverTimer() {
  if (hoverHideTimer) {
    clearTimeout(hoverHideTimer);
    hoverHideTimer = null;
  }
}
function getLockedFillItemId() {
  if (state.inlineBlankEdit && state.inlineBlankEdit.itemId && state.inlineBlankEdit.source !== "overview") {
    return state.inlineBlankEdit.itemId;
  }
  if (state.pinnedItemId) return state.pinnedItemId;
  return null;
}
function getActiveFocusItemId() {
  return getLockedFillItemId() || state.hoverItemId || state.selectedItemId || null;
}
function getFloatingPopoverItemId() {
  if (state.mode !== "view" || !state.showOverlay || state.editingPopItemId || state.subboxTarget) return null;
  if (state.inlineBlankEdit && state.inlineBlankEdit.source === "overview") return null;
  const lockedId = getLockedFillItemId();
  if (lockedId) return lockedId;
  if (state.hoverItemId && state.hoverSource !== "overview") return state.hoverItemId;
  return null;
}
let _ovCenterTimer = null;
function centerOverviewCard(itemId, delayMs = 0) {
  clearTimeout(_ovCenterTimer);
  if (state.mode !== "view" || state.fillDisplayMode !== "margin" || !itemId) return;
  const run = () => {
    const body = $("rightBody");
    if (!body) return;
    let targetCard = null;
    const cards = body.querySelectorAll(".ov-card");
    for (let i = 0; i < cards.length; i++) {
      if (cards[i].dataset.itemId === itemId) { targetCard = cards[i]; break; }
    }
    if (!targetCard) return;
    const targetTop = Math.max(0, targetCard.offsetTop - Math.round((body.clientHeight - targetCard.offsetHeight) / 2));
    if (Math.abs(body.scrollTop - targetTop) < 6) return;
    body.scrollTo({ top: targetTop, behavior: "smooth" });
  };
  if (delayMs > 0) _ovCenterTimer = setTimeout(run, delayMs);
  else run();
}

function syncFocusHighlightClasses(scrollOverview = false) {
  const lockedId = getLockedFillItemId() || "";
  const focusId = getActiveFocusItemId() || "";
  const hoverId = state.hoverItemId || "";
  const selId = lockedId || state.selectedItemId || "";

  overlayLayer.classList.toggle("has-focus", Boolean(state.mode === "view" && focusId));
  overlayLayer.querySelectorAll(".fill-mini-tag").forEach(el => {
    const id = el.dataset.itemId || "";
    el.classList.toggle("active", Boolean(id && id === focusId));
    el.classList.toggle("pinned", Boolean(id && id === lockedId));
  });
  overlayLayer.querySelectorAll(".overlay-choice, .overlay-identity").forEach(el => {
    const id = el.dataset.itemId || "";
    el.classList.toggle("active", Boolean(id && id === focusId));
  });

  const body = $("rightBody");
  if (!body) return;
  const ovList = body.querySelector(".ov-list");
  let matchedCard = false;
  body.querySelectorAll(".ov-card").forEach(card => {
    const id = card.dataset.itemId || "";
    const isHov = Boolean(hoverId && id === hoverId);
    const isAct = Boolean(selId && id === selId);
    card.classList.toggle("hovered", isHov);
    card.classList.toggle("active", isAct);
    if (isHov || isAct) matchedCard = true;
  });
  if (ovList) ovList.classList.toggle("has-focus", matchedCard);
  if (scrollOverview && selId) {
    centerOverviewCard(selId, 0);
  }
}
function pinFillItem(itemId) {
  clearHoverTimer();
  const hadOtherInlineEdit = Boolean(state.inlineBlankEdit && state.inlineBlankEdit.itemId !== itemId);
  if (hadOtherInlineEdit) state.inlineBlankEdit = null;
  state.inlineChipEdit = null;
  state.pinnedItemId = itemId;
  state.selectedItemId = itemId;
  state.hoverItemId = itemId;
  state.hoverSource = "canvas";
  state.hoverInPopover = false;
  if (hadOtherInlineEdit) refreshOverviewPanel();
  syncHoverPopoverOnly();
  if (state.fillDisplayMode === "margin") {
    centerOverviewCard(itemId, 0);
  }
}
function unpinFillItem(opts = {}) {
  const keepHover = Boolean(opts && opts.keepHover);
  const prevId = state.pinnedItemId || (state.inlineBlankEdit && state.inlineBlankEdit.itemId) || state.hoverItemId || null;
  const hadInlineEdit = Boolean(state.inlineBlankEdit);
  clearHoverTimer();
  clearTimeout(_ovCenterTimer);
  state.pinnedItemId = null;
  state.selectedItemId = null;
  state.hoverInPopover = false;
  state.inlineBlankEdit = null;
  if (keepHover && prevId) {
    state.hoverItemId = prevId;
    state.hoverSource = "canvas";
  } else {
    state.hoverItemId = null;
    state.hoverSource = null;
  }
  if (hadInlineEdit) refreshOverviewPanel();
  syncHoverPopoverOnly();
}
function togglePinFillItem(itemId) {
  if (!itemId) return;
  if (getLockedFillItemId() === itemId) {
    unpinFillItem({ keepHover: true });
    return;
  }
  pinFillItem(itemId);
}
function findCanvasHoverItemAt(ix, iy) {
  const p = currentPage();
  if (!p) return null;
  let hitItem = null;
  let bestArea = Infinity;
  const items = getPageItems(p);
  for (let i = 0; i < items.length; i++) {
    const it = items[i];
    if (it.kind === "fill" && !shouldShowFillInView(it)) continue;
    const b = it.box;
    if (!b || b.length !== 4) continue;
    if (ix >= b[0] && ix <= b[2] && iy >= b[1] && iy <= b[3]) {
      const area = Math.max(0, (b[2] - b[0]) * (b[3] - b[1]));
      if (area < bestArea) { bestArea = area; hitItem = it; }
    }
  }
  return hitItem;
}
function clearHoverCanvasImmediate() {
  clearHoverTimer();
  clearTimeout(_ovCenterTimer);
  if (getLockedFillItemId()) return;
  if (state.hoverItemId && state.hoverSource !== "overview") {
    state.hoverItemId = null;
    state.hoverSource = null;
    state.hoverInPopover = false;
    syncHoverPopoverOnly();
  }
}
function scheduleHoverClear() {
  if (getLockedFillItemId()) return;
  // 已有 90ms 保持倒计时在跑时不重复重置，防止空白区持续滑动鼠标把退出无限拖延
  if (hoverHideTimer) return;
  hoverHideTimer = setTimeout(() => {
    hoverHideTimer = null;
    if (!getLockedFillItemId() && !state.hoverInPopover && state.hoverItemId && state.hoverSource !== "overview") {
      clearTimeout(_ovCenterTimer);
      state.hoverItemId = null;
      state.hoverSource = null;
      syncHoverPopoverOnly();
    }
  }, HOVER_HOLD_MS);
}
function scheduleOverviewHoverClear(itemId) {
  if (getLockedFillItemId()) return;
  if (hoverHideTimer) return;
  hoverHideTimer = setTimeout(() => {
    hoverHideTimer = null;
    if (!getLockedFillItemId() && state.hoverSource === "overview" && state.hoverItemId === itemId) {
      state.hoverItemId = null;
      state.hoverSource = null;
      syncHoverPopoverOnly();
    }
  }, HOVER_HOLD_MS);
}
function handleOverlayBadgeLeave(it, ev) {
  if (getLockedFillItemId()) return;
  if (ev) {
    const rel = ev.relatedTarget;
    if (rel && rel.closest && rel.closest(".fill-hover-pop.pinned, .overlay-chip, .fill-mini-tag")) return;
    const rect = getHostMetrics();
    const sx = ev.clientX - rect.left;
    const sy = ev.clientY - rect.top;
    if (sx >= 0 && sy >= 0 && sx <= rect.width && sy <= rect.height) {
      const [ix, iy] = screenToImg(sx, sy);
      const nextHit = findCanvasHoverItemAt(ix, iy);
      if (nextHit) {
        setHoverCanvasItem(nextHit.id);
        return;
      }
    }
  }
  scheduleHoverClear();
}
function setHoverCanvasItem(itemId) {
  // 已点击固定或正在气泡内编辑时，鼠标滑过其他题框绝不抢焦、绝不销毁气泡
  if (getLockedFillItemId()) return;
  clearHoverTimer();
  if (state.hoverItemId !== itemId || state.hoverSource !== "canvas") {
    state.hoverItemId = itemId;
    state.hoverSource = "canvas";
    syncHoverPopoverOnly();
    // 开启右侧总览栏时，自动将当前卷面聚焦题平滑居中到右侧列表视野中央
    if (state.fillDisplayMode === "margin") {
      centerOverviewCard(itemId, 80);
    }
  }
}
function setHoverFillItem(itemId) {
  setHoverCanvasItem(itemId);
}
function syncHoverPopoverOnly() {
  // 仅驱动顶层轻量特效画布形变衔接动效（0ms 底图重绘）
  if (typeof drawFxCanvas === "function") drawFxCanvas();
  else drawCanvasOnly();
  syncFocusHighlightClasses(false);
  const p = currentPage();
  const popId = getFloatingPopoverItemId();
  const existingPop = overlayLayer.querySelector(".fill-hover-pop");
  if (!p || !state.img || !popId) {
    if (existingPop) existingPop.remove();
    return;
  }
  const it = getPageItems(p).find(x => x.id === popId && x.kind === "fill");
  if (!it || !it.box || it.box.length !== 4) {
    if (existingPop) existingPop.remove();
    return;
  }
  const [x1, y1, x2, y2] = it.box;
  const rect = getHostMetrics();
  renderFillHoverPopover({
    it,
    sx1: x1 * state.scale + state.tx,
    sy1: y1 * state.scale + state.ty,
    sx2: x2 * state.scale + state.tx,
    sy2: y2 * state.scale + state.ty,
  }, rect, existingPop, true);
}

function renderFillHoverPopover(row, rect, reuseEl = null, animate = false) {
  const { it, sx1, sy1, sx2, sy2 } = row;
  const edited = Boolean(state.itemEdits[it.id] || ((state.feedback.items || {})[it.id] || {}).correction);
  const qno = (it.transcription && it.transcription.question_number) || it.number || "?";
  const isPinned = Boolean(getLockedFillItemId() === it.id);
  const pgG = getPageGrading();
  const gradingOn = isGradingColorsActive(pgG);
  const fSum = gradingOn ? summarizeFillGrade(it, pgG) : null;
  const popGradeCls = gradingOn
    ? (fSum && fSum.total > 0 ? ` grade-${fSum.state}` : " grade-unkeyed")
    : "";

  const isReuse = Boolean(reuseEl);
  const pop = reuseEl || document.createElement("div");
  pop.innerHTML = "";
  pop.dataset.itemId = it.id;
  pop.dataset.popState = isPinned ? "pinned" : "ghost";
  pop.className = "fill-hover-pop"
    + popGradeCls
    + (edited ? " edited" : "")
    + (isPinned ? " pinned" : "")
    + (!animate ? " no-anim" : "")
    + (animate && !isReuse ? " pop-enter" : "");
  const head = document.createElement("div");
  head.className = "fill-hover-pop-head";
  const headLeft = document.createElement("div");
  headLeft.style.cssText = "display:inline-flex;align-items:center;gap:6px;flex-wrap:wrap;";
  const badge = document.createElement("span");
  badge.className = "margin-qno";
  badge.textContent = `第 ${qno} 题`;
  headLeft.appendChild(badge);
  if (isPinned) {
    const pinBadge = document.createElement("span");
    pinBadge.className = "pop-pin-badge";
    pinBadge.innerHTML = `${uiIcon("pin", "ui-ico-xs")}<span>已固定</span>`;
    headLeft.appendChild(pinBadge);
  }
  const headRight = document.createElement("div");
  headRight.style.cssText = "display:inline-flex;align-items:center;gap:6px;";
  const hint = document.createElement("span");
  hint.className = "fill-hover-pop-hint";
  const itG = (gradingOn && pgG && pgG.items) ? pgG.items[it.id] : null;
  if (isPinned) {
    if (itG) {
      hint.textContent = `${fmtScoreNum(itG.earned)}/${fmtScoreNum(itG.possible)}分 · 单击改字`;
    } else if (gradingOn) {
      hint.textContent = "未配参考答案 · 单击改字";
    } else {
      hint.textContent = edited ? "已订正 · 单击改字" : "单击改字 · 双击重识";
    }
  } else if (itG) {
    hint.textContent = `${fmtScoreNum(itG.earned)}/${fmtScoreNum(itG.possible)}分 · 单击题框固定`;
  } else if (gradingOn) {
    hint.textContent = "未配参考答案 · 单击题框固定";
  } else {
    hint.textContent = "单击题框固定改字";
  }
  headRight.appendChild(hint);
  if (isPinned) {
    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "pop-close-btn";
    closeBtn.innerHTML = uiIcon("x", "ui-ico-xs");
    closeBtn.title = "取消固定 (Esc)";
    closeBtn.onmousedown = (e) => e.stopPropagation();
    closeBtn.onclick = (e) => { e.stopPropagation(); unpinFillItem(); };
    headRight.appendChild(closeBtn);
  }
  head.appendChild(headLeft);
  head.appendChild(headRight);
  pop.appendChild(head);

  const ansEl = document.createElement("div");
  ansEl.className = "margin-ans";
  renderFillMarginInto(ansEl, it, "pop");
  pop.appendChild(ansEl);

  if (isPinned) {
    pop.onmouseenter = () => {
      clearHoverTimer();
      state.hoverInPopover = true;
    };
    pop.onmouseleave = () => {
      state.hoverInPopover = false;
    };
    pop.onmousedown = (e) => { if (e.button === 0 && !spaceDown) e.stopPropagation(); };
    pop.onclick = (e) => { e.stopPropagation(); };
  } else {
    pop.onmouseenter = null;
    pop.onmouseleave = null;
    pop.onmousedown = null;
    pop.onclick = null;
  }

  // 新建时先就位再淡入；复用切题时保持旧坐标，测完新宽高后平滑滑向新题位
  if (!isReuse) {
    pop.style.left = "0px";
    pop.style.top = "-9999px";
    overlayLayer.appendChild(pop);
  }
  const pw = pop.offsetWidth || 280;
  const ph = pop.offsetHeight || 72;
  const _ins = (typeof getSafeInsets === "function") ? getSafeInsets() : { left: 0, right: 0 };
  const minX = _ins.left + 10;
  const maxX = Math.max(minX, rect.width - _ins.right - pw - 10);

  let left = Math.round(sx1);
  if (left > maxX) left = Math.round(maxX);
  left = Math.max(minX, left);

  let top;
  let posClass = "pos-above";
  if (sy1 - ph - 8 >= 8) {
    top = Math.round(sy1 - ph - 8);
    posClass = "pos-above";
  } else if (sy2 + 8 + ph <= rect.height - 46) {
    top = Math.round(sy2 + 8);
    posClass = "pos-below";
  } else if (sx2 + 10 + pw <= rect.width - _ins.right - 10) {
    left = Math.round(sx2 + 10);
    top = Math.max(8, Math.min(rect.height - ph - 48, Math.round(sy1)));
    posClass = "pos-right";
  } else {
    top = Math.max(8, Math.min(rect.height - ph - 52, Math.round(sy2 + 6)));
    posClass = "pos-below";
  }
  pop.classList.add(posClass);
  if (!isReuse && animate) {
    pop.classList.add("no-anim");
    pop.style.left = left + "px";
    pop.style.top = top + "px";
    void pop.offsetWidth;
    pop.classList.remove("no-anim");
    pop.classList.remove("pop-enter");
  } else {
    pop.style.left = left + "px";
    pop.style.top = top + "px";
  }
}

function renderEditBoxActionBar() {
  if (state.mode !== "edit" || !state.img || state.drag) return;
  const idx = state.selectedBoxIdx;
  if (idx < 0 || idx >= state.workingBoxes.length) return;
  const b = state.workingBoxes[idx];
  if (!b || !b.box || b.box.length !== 4) return;
  const rect = host.getBoundingClientRect();
  const [x1, y1, x2, y2] = b.box;
  const sx1 = x1 * state.scale + state.tx;
  const sy1 = y1 * state.scale + state.ty;
  const sx2 = x2 * state.scale + state.tx;
  const sy2 = y2 * state.scale + state.ty;
  if (sx2 < 0 || sy2 < 0 || sx1 > rect.width || sy1 > rect.height) return;

  const canVlm = isVlmRecogCls(b.cls);
  const bound = findBoundItemForBox(b);
  const busy = Boolean(b._uid && state.recognizingUids[b._uid]) || state.recognizingBusy;
  const hasAns = Boolean(bound && bound.transcription);

  const bar = document.createElement("div");
  bar.className = "edit-box-bar";
  bar.onmousedown = (e) => e.stopPropagation();
  bar.onclick = (e) => e.stopPropagation();

  if (canVlm) {
    const recBtn = document.createElement("button");
    recBtn.className = (b._needsRecog || !hasAns) ? "btn-ai" : "btn-ai-soft";
    recBtn.disabled = busy;
    const keyTag = primaryKeyLabel("recognizeBox");
    recBtn.innerHTML = busy
      ? `${uiIcon("loader", "ui-ico-xs ui-ico-spin")}<span>识别中…</span>`
      : (hasAns
          ? `${uiIcon("refresh", "ui-ico-xs")}<span>重认此框 (${escHtml(keyTag)})</span>`
          : `${uiIcon("sparkles", "ui-ico-xs")}<span>API识别 (${escHtml(keyTag)})</span>`);
    recBtn.title = "直接裁切当前框并调用配置的视觉大模型 API 进行识别";
    recBtn.onclick = () => recognizeBoxIndices([idx]);
    bar.appendChild(recBtn);
  }
  const delBtn = document.createElement("button");
  delBtn.className = "btn-danger";
  delBtn.disabled = busy;
  delBtn.innerHTML = `${uiIcon("trash", "ui-ico-xs")}<span>${bound ? "删框并消卡" : "删框"}</span>`;
  delBtn.title = "删除该框并同步移除其对应答案卡片（Ctrl+Z 可撤销）";
  delBtn.onclick = () => deleteBoxAt(idx);
  bar.appendChild(delBtn);

  bar.style.left = "0px";
  bar.style.top = "-9999px";
  overlayLayer.appendChild(bar);
  const bw = bar.offsetWidth || 160;
  const bh = bar.offsetHeight || 30;
  const _ins = (typeof getSafeInsets === "function") ? getSafeInsets() : { left: 0, right: 0 };
  const minX = _ins.left + 8;
  const maxX = Math.max(minX, rect.width - _ins.right - bw - 8);
  let left = Math.round(Math.max(minX, Math.min(maxX, sx2 - bw)));
  if (sx2 - sx1 < bw) left = Math.round(Math.max(minX, Math.min(maxX, sx1)));
  let top = Math.round(sy1 - bh - 22);
  if (top < 8) top = Math.round(Math.min(rect.height - bh - 52, sy2 + 8));
  bar.style.left = left + "px";
  bar.style.top = Math.max(8, top) + "px";
}

let _overlayAnchorTx = 0;
let _overlayAnchorTy = 0;
let _overlayAnchorScale = 1;
function syncOverlayPanTransform() {
  const sr = state.scale / (_overlayAnchorScale || 1);
  if (Math.abs(sr - 1) < 1e-5) {
    const dx = state.tx - _overlayAnchorTx;
    const dy = state.ty - _overlayAnchorTy;
    overlayLayer.style.transformOrigin = "";
    overlayLayer.style.transform = (dx === 0 && dy === 0) ? "" : `translate3d(${dx}px, ${dy}px, 0)`;
  } else {
    const dx = state.tx - _overlayAnchorTx * sr;
    const dy = state.ty - _overlayAnchorTy * sr;
    overlayLayer.style.transformOrigin = "0 0";
    overlayLayer.style.transform = `translate3d(${dx}px, ${dy}px, 0) scale(${sr})`;
  }
}

function renderOverlays() {
  _overlayAnchorTx = state.tx;
  _overlayAnchorTy = state.ty;
  _overlayAnchorScale = state.scale || 1;
  overlayLayer.style.transformOrigin = "";
  overlayLayer.style.transform = "";
  overlayLayer.innerHTML = "";
  const p = currentPage();
  if (!p || !state.img) return;
  if (state.mode !== "view" || !state.showOverlay) {
    renderEditBoxActionBar();
    renderLowConfFocusOverlay();
    return;
  }
  // 局部真子集小框聚焦重识别时，清空其他干扰浮层（避免大框汇总条或卡片遮挡框选视野）
  if (state.subboxTarget) {
    return;
  }

  const rect = getHostMetrics();
  const fillRows = [];
  const pgGrade = getPageGrading(p);
  const gradingOn = isGradingColorsActive(pgGrade);
  const focusId = getActiveFocusItemId();
  overlayLayer.classList.toggle("has-focus", Boolean(focusId));
  const frag = document.createDocumentFragment();
  const cullPad = 480;

  // 阅卷模式下，在每个 M1 选择题大框外沿渲染汇总统计标签（单选对错/多选对漏错/区得分）
  if (gradingOn && pgGrade && pgGrade.has_schema && Array.isArray(pgGrade.choice_zones)) {
    pgGrade.choice_zones.forEach(cz => {
      if (!cz.box || cz.box.length !== 4) return;
      const zx1 = cz.box[0] * state.scale + state.tx;
      const zy1 = cz.box[1] * state.scale + state.ty;
      const zx2 = cz.box[2] * state.scale + state.tx;
      const zy2 = cz.box[3] * state.scale + state.ty;
      if (zx2 < -cullPad || zx1 > rect.width + cullPad || zy2 < -cullPad || zy1 > rect.height + cullPad) return;
      const zb = document.createElement("div");
      zb.className = "choice-zone-badge";
      zb.innerHTML = `<span>${escHtml(cz.label || "")}</span><span class="cz-score">${escHtml(cz.total_label || "")}</span>`;
      zb.style.left = Math.max(8, Math.round(zx1)) + "px";
      zb.style.top = Math.max(8, Math.round(zy1 - 26)) + "px";
      frag.appendChild(zb);
    });
  }

  getPageItems(p).forEach(it => {
    if (it.kind === "fill" && !shouldShowFillInView(it)) return;
    const [x1, y1, x2, y2] = it.box || [0, 0, 0, 0];
    const sx1 = x1 * state.scale + state.tx;
    const sy1 = y1 * state.scale + state.ty;
    const sx2 = x2 * state.scale + state.tx;
    const sy2 = y2 * state.scale + state.ty;
    if (sx2 < -cullPad || sy2 < -cullPad || sx1 > rect.width + cullPad || sy1 > rect.height + cullPad) return;

    const bw = sx2 - sx1;
    const bh = sy2 - sy1;

    if (it.kind === "choice") {
      if (bh < 6 || bw < 16) return;
      const cg = (gradingOn && pgGrade && pgGrade.items) ? pgGrade.items[it.id] : null;
      const isEditingChip = Boolean(state.inlineChipEdit && state.inlineChipEdit.itemId === it.id);
      if (isEditingChip) {
        const inp = document.createElement("input");
        inp.type = "text";
        inp.className = "chip-inline-input";
        inp.value = getChoiceDisplayAnswer(it) === "—" ? "" : getChoiceDisplayAnswer(it);
        inp.placeholder = "A/BD";
        inp.style.left = Math.round(sx1) + "px";
        inp.style.top = Math.max(4, Math.round(sy1 - 2)) + "px";
        inp.style.width = "76px";
        inp.style.textTransform = "uppercase";
        inp.onmousedown = (e) => e.stopPropagation();
        inp.onclick = (e) => e.stopPropagation();
        let done = false;
        const finish = async (save) => {
          if (done) return;
          done = true;
          state.inlineChipEdit = null;
          if (state.selectedItemId === it.id) state.selectedItemId = null;
          if (!save && state.hoverItemId === it.id) { state.hoverItemId = null; state.hoverSource = null; }
          if (save) {
            const nv = inp.value.trim().toUpperCase();
            if (nv && nv !== getChoiceDisplayAnswer(it)) {
              try {
                const res = await api("/api/review/set-choice", { page_id: p.id, item_id: it.id, answer: nv, reviewer: REVIEWER || "审阅员" });
                if (res.feedback) state.feedback = res.feedback;
                await hotReloadResults(false);
                toast(`第 ${it.number || "?"} 题已改为 ${nv}`, 1500);
                return;
              } catch (err) { toast(err.message, 2500); }
            }
          }
          draw();
        };
        inp.onkeydown = (e) => {
          e.stopPropagation();
          if (e.key === "Enter") { e.preventDefault(); finish(true); }
          if (e.key === "Escape") { e.preventDefault(); finish(false); }
        };
        inp.onblur = () => finish(true);
        overlayLayer.appendChild(inp);
        setTimeout(() => { try { inp.focus(); inp.select(); } catch {} }, 0);
        return;
      }

      const chip = document.createElement("div");
      const low = state.showConf && isLowConfChoice(it);
      const edited = Boolean(
        (state.itemEdits[it.id] && state.itemEdits[it.id].answer !== undefined) ||
        (((state.feedback.items || {})[it.id] || {}).answer !== undefined)
      );
      let gCls = "";
      if (cg && cg.status) gCls = " grade-" + cg.status;
      else if (gradingOn) gCls = " grade-unkeyed";
      chip.dataset.itemId = it.id;
      chip.className = "overlay-chip overlay-choice"
        + gCls
        + (low ? " low-conf" : "")
        + (edited ? " edited" : "")
        + (focusId && focusId === it.id ? " active" : "");
      const ans = getChoiceDisplayAnswer(it);
      const conf = state.showConf ? (" " + choiceConfText(it)) : "";
      const scTag = cg ? (cg.status === "correct" ? ` +${fmtScoreNum(cg.earned)}` : (cg.status === "partial" ? ` +${fmtScoreNum(cg.earned)}` : ` 0`)) : "";
      chip.textContent = `${it.number || "?"}:${ans}${scTag}${conf}`;
      const h = Math.max(15, Math.min(24, Math.floor(bh * 1.05)));
      const fs = Math.max(11.5, Math.min(15, Math.round(h * 0.72)));
      chip.style.height = h + "px";
      chip.style.fontSize = fs + "px";
      chip.style.left = Math.round(sx1) + "px";
      chip.style.top = Math.round(sy1 + (bh - h) / 2) + "px";
      const ruleTip = (state.showConf && isChoiceRuleInferred(it)) ? " · 题号由几何连续性规则推算补全（非OCR）" : "";
      const stdTip = cg
        ? ` · 标准答案 ${cg.standard}（得分 ${fmtScoreNum(cg.earned)}/${fmtScoreNum(cg.possible)}）`
        : (gradingOn ? " · 未配标准答案" : "");
      const diagTip = low ? " · 右键查看低置信度环节" : "";
      chip.title = `第 ${it.number || "?"} 题：${ans}${stdTip}${ruleTip}${diagTip}（单击原地改选项）`;
      chip.onmouseenter = () => setHoverCanvasItem(it.id);
      chip.onmouseleave = (ev) => handleOverlayBadgeLeave(it, ev);
      chip.onmousedown = (e) => { if (e.button === 0 && !spaceDown) e.stopPropagation(); };
      chip.onclick = (e) => {
        e.stopPropagation();
        state.pinnedItemId = null;
        state.hoverInPopover = false;
        state.inlineBlankEdit = null;
        state.inlineChipEdit = { itemId: it.id, kind: "choice" };
        draw();
      };
      frag.appendChild(chip);
    } else if (it.kind === "identity" || (it.kind === "fill" && bh > bw * 1.4 && bw < 95)) {
      const isEditingChip = Boolean(state.inlineChipEdit && state.inlineChipEdit.itemId === it.id);
      if (isEditingChip) {
        const inp = document.createElement("input");
        inp.type = "text";
        inp.className = "chip-inline-input";
        inp.value = getIdentityCompactText(it);
        inp.style.left = Math.round(Math.max(4, sx1)) + "px";
        inp.style.top = Math.round(Math.max(4, sy1 - 24)) + "px";
        inp.style.width = "190px";
        inp.onmousedown = (e) => e.stopPropagation();
        inp.onclick = (e) => e.stopPropagation();
        let done = false;
        const finish = async (save) => {
          if (done) return;
          done = true;
          state.inlineChipEdit = null;
          if (state.selectedItemId === it.id) state.selectedItemId = null;
          if (!save && state.hoverItemId === it.id) { state.hoverItemId = null; state.hoverSource = null; }
          if (save && inp.value.trim()) {
            try {
              const res = await api("/api/review/set-text", { page_id: p.id, item_id: it.id, text: inp.value.trim(), reviewer: REVIEWER || "审阅员" });
              if (res.feedback) state.feedback = res.feedback;
              toast("姓名学号已更新", 1400);
            } catch (err) { toast(err.message, 2500); }
          }
          draw();
        };
        inp.onkeydown = (e) => {
          e.stopPropagation();
          if (e.key === "Enter") { e.preventDefault(); finish(true); }
          if (e.key === "Escape") { e.preventDefault(); finish(false); }
        };
        inp.onblur = () => finish(true);
        overlayLayer.appendChild(inp);
        setTimeout(() => { try { inp.focus(); inp.select(); } catch {} }, 0);
        return;
      }
      const chip = document.createElement("div");
      const edited = Boolean(state.itemEdits[it.id] || ((state.feedback.items || {})[it.id] || {}).correction);
      chip.dataset.itemId = it.id;
      chip.className = "overlay-chip overlay-identity"
        + (edited ? " edited" : "")
        + (focusId && focusId === it.id ? " active" : "");
      chip.textContent = getIdentityCompactText(it);
      chip.style.left = Math.round(Math.max(4, sx1)) + "px";
      chip.style.top = Math.round(Math.max(4, sy1 - 26)) + "px";
      chip.title = "单击原地修改姓名/学号";
      chip.onmouseenter = () => setHoverCanvasItem(it.id);
      chip.onmouseleave = (ev) => handleOverlayBadgeLeave(it, ev);
      chip.onmousedown = (e) => { if (e.button === 0 && !spaceDown) e.stopPropagation(); };
      chip.onclick = (e) => {
        e.stopPropagation();
        state.pinnedItemId = null;
        state.hoverInPopover = false;
        state.inlineBlankEdit = null;
        state.inlineChipEdit = { itemId: it.id, kind: "identity" };
        draw();
      };
      frag.appendChild(chip);
    } else if (it.kind === "fill") {
      fillRows.push({ it, sx1, sy1, sx2, sy2, midY: (sy1 + sy2) / 2 });
    }
  });

  if (fillRows.length) {
    // 无论右侧总览栏是否开启，卷面右上角题号徽章均支持悬停弹出气泡 + 点击固定编辑
    // 两阶段批量布局（先全部挂载、再一次性测宽高、再一次性写位置），彻底杜绝 N 次强制同步回流
    const lockedId = getLockedFillItemId();
    const popId = getFloatingPopoverItemId();
    let popRow = null;
    const tagEntries = [];
    fillRows.forEach(row => {
      const { it } = row;
      const edited = Boolean(state.itemEdits[it.id] || ((state.feedback.items || {})[it.id] || {}).correction);
      const isPending = !edited && !it.transcription && (it.status === "等待视觉转录" || it.status === "等待豆包");
      const isFailed = !edited && !it.transcription && (it.status === "调用失败" || it.status === "结构异常" || Boolean(it.error));
      const hasBlank = !edited && hasUnansweredBlank(it);
      const isActive = Boolean(focusId && it.id === focusId);
      const isPinned = Boolean(lockedId && it.id === lockedId);
      if (popId && it.id === popId) popRow = row;

      const qno = (it.transcription && it.transcription.question_number) || it.number || "?";
      const fSum = gradingOn ? summarizeFillGrade(it, pgGrade) : { total: 0, state: "none", dots: [] };
      const tag = document.createElement("div");
      tag.dataset.itemId = it.id;
      const gradeCls = fSum.total > 0 ? ` grade-${fSum.state}` : (gradingOn ? " grade-unkeyed" : "");
      const hasLowFillBox = Boolean(state.showConf && state.workingBoxes.some(wb => {
        if (!wb || wb.trusted) return false;
        const cv = typeof wb.confidence === "number" ? wb.confidence : (typeof wb.conf === "number" ? wb.conf : null);
        if (cv === null || cv >= 0.70) return false;
        return wb.item_id === it.id || (wb.box && it.box && boxIoU(wb.box, it.box) > 0.75);
      }));
      tag.className = "fill-mini-tag"
        + gradeCls
        + (hasLowFillBox ? " low-conf" : "")
        + (edited ? " edited" : (isFailed ? " failed" : (isPending ? " pending" : "")))
        + (isActive ? " active" : "")
        + (isPinned ? " pinned" : "");
      const icoHtml = isPinned
        ? uiIcon("pin", "ui-ico-xs")
        : (edited ? uiIcon("check", "ui-ico-xs")
        : (isFailed ? uiIcon("alert", "ui-ico-xs")
        : (isPending ? uiIcon("loader", "ui-ico-xs ui-ico-spin") : "")));
      tag.innerHTML = `${icoHtml}<span>${escHtml(qno)}</span>`;
      if (fSum.total > 0) {
        if (fSum.dots.length <= 8) {
          const dotsWrap = document.createElement("span");
          dotsWrap.className = "mini-grade-dots";
          fSum.dots.forEach(st => {
            const d = document.createElement("span");
            d.className = "mini-gdot " + st;
            dotsWrap.appendChild(d);
          });
          tag.appendChild(dotsWrap);
        } else {
          const ratio = document.createElement("span");
          ratio.className = "mini-grade-ratio";
          ratio.textContent = `${fSum.correct}/${fSum.total}`;
          tag.appendChild(ratio);
        }
      } else if (hasBlank) {
        const dot = document.createElement("span");
        dot.className = "mini-dot";
        dot.title = "含学生未作答空位";
        tag.appendChild(dot);
      }
      const gradeTip = fSum.total > 0 ? ` · 对${fSum.correct}/共${fSum.total}空` : (gradingOn ? " · 未配标准答案" : "");
      tag.title = `第 ${qno} 题${gradeTip}（悬停穿透预览，单击固定/取消固定）`;
      tag.onmousedown = (e) => { if (e.button === 0 && !spaceDown) e.stopPropagation(); };
      tag.onmouseenter = () => setHoverCanvasItem(it.id);
      tag.onmouseleave = (ev) => handleOverlayBadgeLeave(it, ev);
      tag.onclick = (e) => { e.stopPropagation(); togglePinFillItem(it.id); };
      frag.appendChild(tag);
      tagEntries.push({ tag, row });
    });

    overlayLayer.appendChild(frag);
    // 一次性读取全部标签尺寸（仅 1 次 layout）
    const dims = tagEntries.map(e => [e.tag.offsetWidth || 28, e.tag.offsetHeight || 18]);
    // 一次性写入全部位置
    for (let i = 0; i < tagEntries.length; i++) {
      const { tag, row } = tagEntries[i];
      const [tw, th] = dims[i];
      const insideLeft = Math.max(Math.round(row.sx1 + 2), Math.round(row.sx2 - tw - 3));
      const insideTop = (row.sy2 - row.sy1 >= th + 4)
        ? Math.round(row.sy1 + 2)
        : Math.round(row.sy1 + (row.sy2 - row.sy1 - th) / 2);
      tag.style.left = insideLeft + "px";
      tag.style.top = insideTop + "px";
    }
    if (popRow) {
      renderFillHoverPopover(popRow, rect);
    }
  } else {
    overlayLayer.appendChild(frag);
  }

  // 仅保留原地胶囊直改，不再弹出蠢蠢的大文本框
  renderLowConfFocusOverlay();
  renderLowConfDiagPopover();
}

function collectLowConfDiagnosticsAt(ix, iy) {
  const p = currentPage();
  if (!p || !state.showConf) return [];
  const hits = [];
  const pad = 6 / Math.max(0.15, state.scale);
  const pointInBox = (b) => b && b.length === 4
    && ix >= b[0] - pad && ix <= b[2] + pad
    && iy >= b[1] - pad && iy <= b[3] + pad;

  // 1) 命中低置信度识别题项（选择题号 OCR / 规则补号 / CNN 涂卡 / VLM 手写转录）
  getPageItems(p).forEach(it => {
    if (isItemTrusted(it) || !pointInBox(it.box)) return;
    if (it.kind === "choice" && isLowConfChoice(it)) {
      const { nc, oc } = getChoiceConfs(it);
      const r = it.recognition || {};
      const stages = [];
      if (r.no_source === "sequence") {
        const rawStr = (r.no_raw && r.no_raw > 0) ? r.no_raw : "?";
        stages.push({
          stage: "选择题号 · 规则补全 (非OCR)",
          conf: "推算",
          reason: `PP-OCRv6 原读「${rawStr}」，由几何连续性规则自动推算补为第 ${it.number || "?"} 题。`,
        });
      } else if (nc !== null && nc < 0.70) {
        const pct = (nc * 100).toFixed(1).replace(/\.0$/, "") + "%";
        stages.push({
          stage: "选择题号 · PP-OCRv6 识别",
          conf: pct,
          reason: `题号置信度 ${pct} 低于 70% 阈值（当前读为第 ${it.number || "?"} 题）。`,
        });
      }
      if (oc !== null && oc < 0.70) {
        const pct = (oc * 100).toFixed(1).replace(/\.0$/, "") + "%";
        stages.push({
          stage: "选择涂卡 · CNN 选项识别",
          conf: pct,
          reason: `涂卡选项置信度 ${pct} 低于 70%（当前判读为「${getChoiceDisplayAnswer(it)}」，请核对是否存在擦痕或轻涂）。`,
        });
      }
      if (!stages.length && it.issues && it.issues.length) {
        stages.push({
          stage: "选择题识别环节",
          conf: "异常",
          reason: it.issues.join("；"),
        });
      }
      stages.forEach(s => {
        hits.push({
          kind: "item",
          item: it,
          box: it.box,
          title: `第 ${it.number || "?"} 题`,
          stage: s.stage,
          conf: s.conf,
          reason: s.reason,
        });
      });
    } else if (it.kind === "unmatched" && it.issues && it.issues.length) {
      hits.push({
        kind: "item",
        item: it,
        box: it.box,
        title: "未配对选择框",
        stage: "M2 选择题标框与配对",
        conf: "未配对",
        reason: it.issues.join("；"),
      });
    } else if (it.error || (it.issues && it.issues.length > 0)) {
      const qno = (it.transcription && it.transcription.question_number) || it.number || "?";
      hits.push({
        kind: "item",
        item: it,
        box: it.box,
        title: it.kind === "identity" ? "姓名学号" : `第 ${qno} 题`,
        stage: "手写转写大模型 (VLM)",
        conf: "待核",
        reason: it.error || (it.issues || []).join("；") || "手写转写结果存在疑问，请人工核对。",
      });
    }
  });

  // 2) 命中低置信度 YOLO 检出框（M1 / M2 / M3）
  const STAGE_LABEL = {
    m1: "M1 版面分区 (YOLO)",
    m2: "M2 选择细框 (YOLO)",
    m3: "M3 大题定位 (YOLO)",
  };
  state.workingBoxes.forEach((b, idx) => {
    if (!b || b.trusted || !pointInBox(b.box)) return;
    const c = typeof b.confidence === "number" ? b.confidence : (typeof b.conf === "number" ? b.conf : null);
    if (c !== null && c < 0.70) {
      const meta = BOX_META[b.cls] || { name: String(b.cls), stage: "m1" };
      hits.push({
        kind: "box",
        idx,
        stageKey: meta.stage,
        box: b.box,
        title: meta.name,
        stage: STAGE_LABEL[meta.stage] || "YOLO 标框模型",
        conf: Math.round(c * 100) + "%",
        reason: `检测框「${meta.name}」置信度为 ${Math.round(c * 100)}%（低于 70%），可确认无误后一键信任，或切调框模式微调。`,
      });
    }
  });
  return hits;
}

function openLowConfDiagAt(sx, sy, ix, iy) {
  const hits = collectLowConfDiagnosticsAt(ix, iy);
  if (!hits.length) {
    if (state.lowConfDiag) {
      state.lowConfDiag = null;
      draw();
    }
    return false;
  }
  state.lowConfDiag = { sx, sy, targets: hits };
  draw();
  return true;
}

function renderLowConfDiagPopover() {
  const diag = state.lowConfDiag;
  if (!state.showConf || !diag || !Array.isArray(diag.targets) || !diag.targets.length) return;
  const rect = getHostMetrics();
  const pop = document.createElement("div");
  pop.className = "lowconf-diag-pop";
  pop.id = "lowConfDiagPop";
  pop.onmousedown = (e) => e.stopPropagation();
  pop.onclick = (e) => e.stopPropagation();
  pop.oncontextmenu = (e) => { e.preventDefault(); e.stopPropagation(); };

  const head = document.createElement("div");
  head.className = "lowconf-diag-head";
  head.innerHTML = `
    <span class="lowconf-diag-title">${uiIcon("alert", "ui-ico-sm")}<span>低置信度环节诊断（${diag.targets.length} 项）</span></span>
    <button type="button" class="pop-close-btn" id="btnCloseLowConfDiag" title="关闭 (Esc)">${uiIcon("x", "ui-ico-xs")}</button>
  `;
  head.querySelector("#btnCloseLowConfDiag").onclick = () => {
    state.lowConfDiag = null;
    draw();
  };
  pop.appendChild(head);

  const list = document.createElement("div");
  list.className = "lowconf-diag-list";
  diag.targets.forEach((t) => {
    const card = document.createElement("div");
    card.className = "lowconf-diag-card";
    card.innerHTML = `
      <div class="lowconf-diag-stage">
        <span>${escHtml(t.stage)} · ${escHtml(t.title)}</span>
        <span class="lowconf-diag-conf">${escHtml(t.conf)}</span>
      </div>
      <div class="lowconf-diag-reason">${escHtml(t.reason)}</div>
    `;
    const acts = document.createElement("div");
    acts.className = "lowconf-diag-acts";

    const goBtn = document.createElement("button");
    goBtn.type = "button";
    goBtn.textContent = t.kind === "box" ? "去调框" : "去改答案";
    goBtn.onclick = () => {
      state.lowConfDiag = null;
      if (t.kind === "box") {
        if (state.mode !== "edit") setMode("edit");
        if (t.stageKey) state.showLayers[t.stageKey] = true;
        state.selectedBoxIdx = t.idx;
        renderRightPanel();
        draw();
      } else if (t.item) {
        if (state.mode !== "view") setMode("view");
        openInlineEditor(t.item);
      }
    };
    acts.appendChild(goBtn);

    const trustBtn = document.createElement("button");
    trustBtn.type = "button";
    trustBtn.className = "lowconf-diag-trust-btn";
    trustBtn.innerHTML = `${uiIcon("check", "ui-ico-xs")}<span>信任无误</span>`;
    trustBtn.onclick = () => trustLowConfTarget(t);
    acts.appendChild(trustBtn);

    card.appendChild(acts);
    list.appendChild(card);
  });
  pop.appendChild(list);

  const foot = document.createElement("div");
  foot.className = "lowconf-diag-foot";
  foot.innerHTML = `<span>信任后即清除此处警告（按 ${escHtml(primaryKeyLabel("nextSubmit"))} 保存）</span>`;
  if (diag.targets.length > 1) {
    const allBtn = document.createElement("button");
    allBtn.type = "button";
    allBtn.className = "lowconf-diag-trust-btn";
    allBtn.style.cssText = "padding:3px 9px;font-size:11.5px;";
    allBtn.innerHTML = `${uiIcon("shieldCheck", "ui-ico-xs")}<span>全部信任</span>`;
    allBtn.onclick = () => trustLowConfTargets(diag.targets);
    foot.appendChild(allBtn);
  }
  pop.appendChild(foot);

  pop.style.left = "0px";
  pop.style.top = "-9999px";
  overlayLayer.appendChild(pop);
  const pw = pop.offsetWidth || 320;
  const ph = pop.offsetHeight || 150;
  const _ins = (typeof getSafeInsets === "function") ? getSafeInsets() : { left: 0, right: 0 };
  let left = Math.round(diag.sx + 10);
  if (left + pw > rect.width - _ins.right - 10) left = Math.max(_ins.left + 10, Math.round(diag.sx - pw - 10));
  left = Math.max(_ins.left + 10, left);
  let top = Math.round(diag.sy + 10);
  if (top + ph > rect.height - 14) top = Math.max(10, Math.round(diag.sy - ph - 10));
  pop.style.left = left + "px";
  pop.style.top = top + "px";
}

function openInlineEditor(it) {
  if (!it) return;
  state.selectedItemId = it.id;
  state.hoverItemId = it.id;
  state.hoverSource = "canvas";
  state.editingPopItemId = null;
  if (it.kind === "choice" || it.kind === "identity") {
    state.pinnedItemId = null;
    state.hoverInPopover = false;
    state.inlineBlankEdit = null;
    state.inlineChipEdit = { itemId: it.id, kind: it.kind };
  } else if (it.kind === "fill") {
    state.pinnedItemId = it.id;
    state.inlineChipEdit = null;
    const slots = getOrderedFillSlotsJS(it);
    if (slots.length) {
      state.inlineBlankEdit = { itemId: it.id, sub: slots[0].sub, blank: slots[0].blank, source: "pop" };
    }
    refreshOverviewPanel();
    centerOverviewCard(it.id, 0);
  }
  draw();
}

