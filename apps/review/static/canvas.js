let _hostMetrics = { left: 0, top: 0, width: 0, height: 0 };
function syncHostMetrics() {
  const r = host.getBoundingClientRect();
  _hostMetrics = { left: r.left, top: r.top, width: r.width, height: r.height };
  return _hostMetrics;
}
function getHostMetrics() {
  if (_hostMetrics.width <= 0 || _hostMetrics.height <= 0) return syncHostMetrics();
  return _hostMetrics;
}

function ensureCanvasBuffer(c, context, wCss, hCss, dpr) {
  if (!c || !context) return;
  const needW = Math.max(1, Math.round(wCss * dpr));
  const needH = Math.max(1, Math.round(hCss * dpr));
  if (c.width !== needW || c.height !== needH) {
    c.width = needW;
    c.height = needH;
  }
  context.setTransform(dpr, 0, 0, dpr, 0, 0);
}

function resizeCanvas() {
  const rect = syncHostMetrics();
  const dpr = window.devicePixelRatio || 1;
  ensureCanvasBuffer(canvas, ctx, rect.width, rect.height, dpr);
  ensureCanvasBuffer(fxCanvas, fxCtx, rect.width, rect.height, dpr);
  draw();
}

function getSafeInsets() {
  const sbL = $("sidebarLeft");
  const sbR = $("sidebarRight");
  const left = (sbL && !sbL.classList.contains("collapsed")) ? (sbL.offsetWidth || 204) : 0;
  let right = 0;
  if (sbR && !sbR.classList.contains("collapsed")) {
    right = sbR.offsetWidth || (sbR.classList.contains("overview-open") ? Math.min(468, Math.round(window.innerWidth * 0.42)) : 316);
  }
  return { left, right };
}

function syncWorkspaceSafeInsets() {
  const ins = getSafeInsets();
  const ws = document.querySelector(".workspace");
  if (ws) {
    ws.style.setProperty("--safe-left", ins.left + "px");
    ws.style.setProperty("--safe-right", ins.right + "px");
  }
  return ins;
}

function computeFitTransform() {
  if (!state.img) return null;
  const rect = syncHostMetrics();
  const ins = syncWorkspaceSafeInsets();
  const pad = 16;
  const availW = Math.max(220, rect.width - ins.left - ins.right - pad * 2);
  const availH = Math.max(180, rect.height - pad * 2);
  const sw = availW / state.img.width;
  const sh = availH / state.img.height;
  const scale = Math.max(0.05, Math.min(sw, sh));
  const paperW = state.img.width * scale;
  const tx = ins.left + pad + Math.max(0, (availW - paperW) / 2);
  const ty = (rect.height - state.img.height * scale) / 2;
  return { scale, tx, ty };
}

let _camAnimRaf = 0;
function cancelCameraAnim() {
  if (_camAnimRaf) {
    cancelAnimationFrame(_camAnimRaf);
    _camAnimRaf = 0;
  }
}

// 监听窗口级容器尺寸变化（侧栏已改为纯 GPU translateX 停靠，开关侧栏不再触发画布位图重建）
if (typeof ResizeObserver !== "undefined") {
  let _lastHostW = 0, _lastHostH = 0;
  const _canvasHostRo = new ResizeObserver(() => {
    const r = syncHostMetrics();
    const rw = Math.round(r.width), rh = Math.round(r.height);
    if (rw <= 0 || rh <= 0) return;
    if (rw !== _lastHostW || rh !== _lastHostH) {
      _lastHostW = rw;
      _lastHostH = rh;
      syncWorkspaceSafeInsets();
      resizeCanvas();
    }
  });
  _canvasHostRo.observe(host);
}

function fitCanvas() {
  cancelCameraAnim();
  const tf = computeFitTransform();
  if (!tf) return;
  state.scale = tf.scale;
  state.tx = tf.tx;
  state.ty = tf.ty;
  $("zoomLabel").textContent = Math.round(state.scale * 100) + "%";
}

/** 切模式/展开收起侧栏时，与侧栏 220ms GPU 滑移同步平滑过渡画布视角（零 Canvas 位图销毁重建、零 210ms 二次跳闪） */
function animateCanvasToFit(durationMs = 220) {
  cancelCameraAnim();
  syncWorkspaceSafeInsets();
  if (!state.img) {
    draw();
    return;
  }
  const reduceMotion = (typeof REV_IS_MIRROR !== "undefined" && REV_IS_MIRROR)
    || (window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
  const target = computeFitTransform();
  if (!target) {
    draw();
    return;
  }
  const s0 = state.scale, tx0 = state.tx, ty0 = state.ty;
  const ds = target.scale - s0, dtx = target.tx - tx0, dty = target.ty - ty0;
  if (reduceMotion || durationMs <= 0 || (Math.abs(ds) < 0.0004 && Math.abs(dtx) < 0.5 && Math.abs(dty) < 0.5)) {
    state.scale = target.scale;
    state.tx = target.tx;
    state.ty = target.ty;
    $("zoomLabel").textContent = Math.round(state.scale * 100) + "%";
    draw();
    return;
  }

  // 先刷新一次目标模式的静态叠层（看答案→调框清空卡片；调框→看答案一次性建好卡片），滑移过程仅做 GPU transform 跟随
  if (typeof renderOverlays === "function") renderOverlays();
  const startTs = performance.now();
  const step = (now) => {
    const rawT = Math.min(1, (now - startTs) / durationMs);
    const ease = 1 - Math.pow(1 - rawT, 3);
    state.scale = s0 + ds * ease;
    state.tx = tx0 + dtx * ease;
    state.ty = ty0 + dty * ease;
    $("zoomLabel").textContent = Math.round(state.scale * 100) + "%";
    drawCanvasOnly();
    if (typeof syncOverlayPanTransform === "function") syncOverlayPanTransform();
    if (rawT < 1) {
      _camAnimRaf = requestAnimationFrame(step);
    } else {
      _camAnimRaf = 0;
      state.scale = target.scale;
      state.tx = target.tx;
      state.ty = target.ty;
      $("zoomLabel").textContent = Math.round(state.scale * 100) + "%";
      draw();
    }
  };
  _camAnimRaf = requestAnimationFrame(step);
}

function screenToImg(sx, sy) { return [(sx - state.tx) / state.scale, (sy - state.ty) / state.scale]; }

function visibleBoxIndices() {
  const out = [];
  state.workingBoxes.forEach((b, idx) => {
    const meta = BOX_META[b.cls];
    if (!meta) return;
    if (state.mode === "edit") {
      if (state.showLayers[meta.stage]) out.push(idx);
    } else {
      if (b.cls === 0 || b.cls === 5) {
        if (b.cls === 5) {
          const bound = findBoundItemForBox(b);
          if (bound && !shouldShowFillInView(bound)) return;
        }
        out.push(idx);
      }
    }
  });
  return out;
}

/** 检测点 (ix, iy) 命中 box 的哪个边/角，返回 'nw'|'ne'|'sw'|'se'|'n'|'s'|'w'|'e'|null */
function hitResizeEdge(box, ix, iy) {
  const [x1, y1, x2, y2] = box;
  const tol = 8 / Math.max(0.15, state.scale);
  const nearL = Math.abs(ix - x1) <= tol;
  const nearR = Math.abs(ix - x2) <= tol;
  const nearT = Math.abs(iy - y1) <= tol;
  const nearB = Math.abs(iy - y2) <= tol;
  const inX = ix >= x1 - tol && ix <= x2 + tol;
  const inY = iy >= y1 - tol && iy <= y2 + tol;
  if (!inX || !inY) return null;
  if (nearL && nearT) return "nw";
  if (nearR && nearT) return "ne";
  if (nearL && nearB) return "sw";
  if (nearR && nearB) return "se";
  if (nearT && ix > x1 && ix < x2) return "n";
  if (nearB && ix > x1 && ix < x2) return "s";
  if (nearL && iy > y1 && iy < y2) return "w";
  if (nearR && iy > y1 && iy < y2) return "e";
  return null;
}

function edgeToCursor(dir) {
  return { nw: "nwse-resize", se: "nwse-resize", ne: "nesw-resize", sw: "nesw-resize", n: "ns-resize", s: "ns-resize", w: "ew-resize", e: "ew-resize" }[dir] || "default";
}

/** 仅命中当前已选中的框（先四边/四角缩放，再框内移动）；未选中的框不拦截左键长按画新框 */
function hitTestSelectedBox(ix, iy) {
  const idx = state.selectedBoxIdx;
  if (idx < 0 || idx >= state.workingBoxes.length) return null;
  const indices = visibleBoxIndices();
  if (!indices.includes(idx)) return null;
  const b = state.workingBoxes[idx];
  if (!b || !b.box || b.box.length !== 4) return null;
  const dir = hitResizeEdge(b.box, ix, iy);
  if (dir) return { kind: "resize", idx, dir };
  const [x1, y1, x2, y2] = b.box;
  if (ix >= x1 && ix <= x2 && iy >= y1 && iy <= y2) {
    return { kind: "move", idx };
  }
  return null;
}

/** 命中任意可见框（用于左键单击选中 & 右键单击删框），严格按面积从小到大排序（小框优先，避免大框抢点） */
function hitTestAnyBox(ix, iy) {
  const indices = visibleBoxIndices();
  const areaOf = (b) => Math.max(0, (b.box[2] - b.box[0]) * (b.box[3] - b.box[1]));
  const inside = indices
    .map(idx => ({ idx, b: state.workingBoxes[idx] }))
    .filter(({ b }) => b && b.box && b.box.length === 4 && ix >= b.box[0] && ix <= b.box[2] && iy >= b.box[1] && iy <= b.box[3])
    .sort((a, b) => areaOf(a.b) - areaOf(b.b));
  if (inside.length) {
    return { idx: inside[0].idx, allInside: inside.map(x => x.idx) };
  }
  const onEdge = indices
    .map(idx => ({ idx, b: state.workingBoxes[idx] }))
    .filter(({ b }) => b && b.box && b.box.length === 4 && Boolean(hitResizeEdge(b.box, ix, iy)))
    .sort((a, b) => areaOf(a.b) - areaOf(b.b));
  if (onEdge.length) {
    return { idx: onEdge[0].idx, allInside: onEdge.map(x => x.idx) };
  }
  return null;
}

/* 底层纯静态原卷画布：仅绘制原卷图片（翻页/缩放/平移时重绘；悬停/动效/切题零底图重绘！） */
function drawBaseCanvas() {
  const rect = getHostMetrics();
  const dpr = window.devicePixelRatio || 1;
  ensureCanvasBuffer(canvas, ctx, rect.width, rect.height, dpr);
  ctx.clearRect(0, 0, rect.width, rect.height);
  if (!state.img) return;

  ctx.save();
  ctx.translate(state.tx, state.ty);
  ctx.scale(state.scale, state.scale);
  ctx.drawImage(state.img, 0, 0);
  ctx.restore();
}

function traceRoundedRect(c, x, y, w, h, r) {
  const rr = Math.max(0, Math.min(r, w * 0.5, h * 0.5));
  if (rr <= 0.05) {
    c.rect(x, y, w, h);
    return;
  }
  c.moveTo(x + rr, y);
  c.arcTo(x + w, y, x + w, y + h, rr);
  c.arcTo(x + w, y + h, x, y + h, rr);
  c.arcTo(x, y + h, x, y, rr);
  c.arcTo(x, y, x + w, y, rr);
  c.closePath();
}

/* 聚焦框单框原位形变（直角->圆角）+ 蒙版渐入/淡出 + 跨框滑移衔接动效（静止自动休眠 0% 占用） */
const _fxAnim = {
  alpha: 0,
  targetAlpha: 0,
  entering: false,
  box: null,
  targetBox: null,
  focusId: null,      // 当前正在承载焦点框的题 ID（绘制底框时直接跳过，绝不套双框）
  rgb: [196, 125, 23],
  targetRgb: [196, 125, 23],
  fillA: 0.13,
  targetFillA: 0.13,
  isPinned: false,
  raf: 0,
  lastTs: 0,
};

function resolveFocusTargetSpec() {
  const p = currentPage();
  if (state.mode !== "view" || !p || state.subboxTarget || !state.img) return null;
  const lockedId = getLockedFillItemId();
  const focusId = lockedId || state.hoverItemId || state.selectedItemId;
  if (!focusId) return null;
  const focusItem = getPageItems(p).find(it =>
    it.id === focusId
    && (it.kind !== "fill" || shouldShowFillInView(it))
    && it.box && it.box.length === 4
  );
  if (!focusItem) return null;

  const pgGrade = getPageGrading(p);
  const gradingOn = isGradingColorsActive(pgGrade);
  const isPinned = focusItem.id === lockedId;
  const isIter = state.workMode === "iteration";
  // 无答案/关判分：静息低饱和（暖茶金/雾岩蓝）-> 悬停/聚焦提饱和（清亮琥珀金/科技蓝）
  let rgb = isIter ? [37, 99, 235] : [196, 125, 23];
  let fillA = isPinned ? 0.18 : 0.13;
  if (focusItem.kind === "choice") {
    const cg = (gradingOn && pgGrade && pgGrade.items) ? pgGrade.items[focusItem.id] : null;
    if (cg && cg.status === "correct") { rgb = [22, 163, 74]; fillA = 0.19; }
    else if (cg && cg.status === "partial") { rgb = [194, 134, 8]; fillA = 0.20; }
    else if (cg && cg.status === "wrong") { rgb = [220, 38, 38]; fillA = 0.18; }
    else if (gradingOn) { rgb = [100, 116, 139]; fillA = 0.14; }
    else { rgb = isIter ? [37, 99, 235] : [196, 125, 23]; fillA = 0.16; }
  } else if (focusItem.kind === "fill") {
    if (gradingOn) {
      const fSum = summarizeFillGrade(focusItem, pgGrade);
      if (fSum.state === "correct") { rgb = [22, 163, 74]; fillA = isPinned ? 0.16 : 0.12; }
      else if (fSum.state === "wrong") { rgb = [220, 38, 38]; fillA = isPinned ? 0.16 : 0.12; }
      else if (fSum.state === "mixed") { rgb = [194, 134, 8]; fillA = isPinned ? 0.17 : 0.13; }
      else if (fSum.state === "pending") { rgb = [2, 132, 199]; fillA = isPinned ? 0.15 : 0.11; }
      else { rgb = [100, 116, 139]; fillA = isPinned ? 0.14 : 0.10; }
    }
  } else if (focusItem.kind === "identity") {
    rgb = [51, 65, 85];
    fillA = 0.13;
  }
  return { id: focusItem.id, box: focusItem.box, rgb, fillA, isPinned };
}

function stepFxAnim(ts) {
  _fxAnim.raf = 0;
  const dt = _fxAnim.lastTs ? Math.min(0.05, Math.max(0.004, (ts - _fxAnim.lastTs) / 1000)) : 0.016;
  _fxAnim.lastTs = ts;

  const kBox = 1 - Math.exp(-dt * 23);
  // 进入蒙版柔和缓入（约 220ms），退出蒙版利落丝滑回退为原直角框（约 190ms）
  const kAlpha = 1 - Math.exp(-dt * (_fxAnim.targetAlpha > _fxAnim.alpha ? 14 : 18));
  const kColor = 1 - Math.exp(-dt * 18);

  _fxAnim.alpha += (_fxAnim.targetAlpha - _fxAnim.alpha) * kAlpha;
  _fxAnim.fillA += (_fxAnim.targetFillA - _fxAnim.fillA) * kColor;
  for (let i = 0; i < 3; i++) {
    _fxAnim.rgb[i] += (_fxAnim.targetRgb[i] - _fxAnim.rgb[i]) * kColor;
  }

  let boxDone = true;
  if (_fxAnim.box && _fxAnim.targetBox) {
    for (let i = 0; i < 4; i++) {
      const diff = _fxAnim.targetBox[i] - _fxAnim.box[i];
      _fxAnim.box[i] += diff * kBox;
      if (Math.abs(diff) > 0.35) boxDone = false;
    }
    if (boxDone) {
      for (let i = 0; i < 4; i++) _fxAnim.box[i] = _fxAnim.targetBox[i];
    }
  }

  const alphaDone = Math.abs(_fxAnim.targetAlpha - _fxAnim.alpha) < 0.006;
  const colorDone = Math.abs(_fxAnim.targetRgb[0] - _fxAnim.rgb[0]) < 0.8
    && Math.abs(_fxAnim.targetRgb[1] - _fxAnim.rgb[1]) < 0.8
    && Math.abs(_fxAnim.targetRgb[2] - _fxAnim.rgb[2]) < 0.8;

  if (alphaDone) {
    _fxAnim.alpha = _fxAnim.targetAlpha;
    if (_fxAnim.alpha >= 0.99) _fxAnim.entering = false;
  }
  if (_fxAnim.alpha <= 0.005 && _fxAnim.targetAlpha === 0) {
    _fxAnim.alpha = 0;
    _fxAnim.box = null;
    _fxAnim.focusId = null;
  }

  renderFxCanvasNow();

  if (!alphaDone || !boxDone || !colorDone) {
    _fxAnim.raf = requestAnimationFrame(stepFxAnim);
  } else {
    _fxAnim.lastTs = 0;
  }
}

function renderFxCanvasNow() {
  if (!fxCanvas || !fxCtx) return;
  const rect = getHostMetrics();
  const dpr = window.devicePixelRatio || 1;
  ensureCanvasBuffer(fxCanvas, fxCtx, rect.width, rect.height, dpr);
  fxCtx.clearRect(0, 0, rect.width, rect.height);
  if (!state.img) return;

  const p = currentPage();
  const inv = 1 / Math.max(0.15, state.scale);
  const pgGrade = (state.mode === "view" && p) ? getPageGrading(p) : null;
  const gradingOn = isGradingColorsActive(pgGrade);
  const isIter = state.workMode === "iteration";
  const viewBaseColor = isIter ? "rgba(91, 130, 181, 0.85)" : "rgba(166, 127, 72, 0.85)";
  const identityColor = "rgba(82, 96, 113, 0.82)";

  const hasFocusAnim = state.mode === "view" && !state.subboxTarget && _fxAnim.alpha > 0.005 && Boolean(_fxAnim.box);
  const skipFocusId = hasFocusAnim ? _fxAnim.focusId : null;
  const skipTargetBox = hasFocusAnim ? (_fxAnim.targetBox || _fxAnim.box) : null;

  fxCtx.save();
  fxCtx.translate(state.tx, state.ty);
  fxCtx.scale(state.scale, state.scale);

  // 1) 绘制常规题框（看答案模式：静息低饱和双模式色，开启判分时绿/红区分；调框模式按图层层次叠画）
  const stageRank = { m1: 0, m2: 1, m3: 2, m4: 3 };
  const drawOrder = visibleBoxIndices();
  if (state.mode === "edit") {
    drawOrder.sort((ia, ib) => {
      const pa = ia === state.selectedBoxIdx ? 3 : (ia === state.hoverBoxIdx ? 2 : 0);
      const pb = ib === state.selectedBoxIdx ? 3 : (ib === state.hoverBoxIdx ? 2 : 0);
      if (pa !== pb) return pa - pb;
      const ma = BOX_META[state.workingBoxes[ia].cls] || {};
      const mb = BOX_META[state.workingBoxes[ib].cls] || {};
      const za = ma.isZone ? 0 : 1;
      const zb = mb.isZone ? 0 : 1;
      if (za !== zb) return za - zb;
      return (stageRank[ma.stage] ?? 1) - (stageRank[mb.stage] ?? 1);
    });
  }
  drawOrder.forEach(idx => {
    const b = state.workingBoxes[idx];
    const meta = BOX_META[b.cls] || { color: viewBaseColor, name: String(b.cls) };
    const [x1, y1, x2, y2] = b.box;
    const bw = x2 - x1;
    const bh = y2 - y1;

    if (state.mode === "view") {
      if (skipFocusId && (b.item_id === skipFocusId || (skipTargetBox && boxIoU(b.box, skipTargetBox) > 0.88))) {
        return;
      }
      const confVal = typeof b.confidence === "number" ? b.confidence : (typeof b.conf === "number" ? b.conf : null);
      const lowBox = Boolean(state.showConf && !b.trusted && confVal !== null && confVal < 0.70);
      if (b.cls === 0) {
        fxCtx.save();
        fxCtx.lineWidth = (lowBox ? 2.0 : 1.55) * inv;
        fxCtx.strokeStyle = lowBox ? "#7c3aed" : identityColor;
        if (lowBox) fxCtx.setLineDash([5 * inv, 3.5 * inv]);
        fxCtx.strokeRect(x1, y1, bw, bh);
        fxCtx.restore();
        return;
      }
      let strokeCol = viewBaseColor;
      let fillCol = null;
      let lw = 1.55;
      let dashed = false;
      const bound = findBoundItemForBox(b);
      if (gradingOn && bound && bound.kind === "fill") {
        const fSum = summarizeFillGrade(bound, pgGrade);
        if (fSum.state === "correct") {
          strokeCol = "rgba(22, 163, 74, 0.82)";
          fillCol = "rgba(22, 163, 74, 0.055)";
          lw = 1.75;
        } else if (fSum.state === "wrong") {
          strokeCol = "rgba(220, 38, 38, 0.84)";
          fillCol = "rgba(220, 38, 38, 0.06)";
          lw = 1.75;
        } else if (fSum.state === "mixed") {
          strokeCol = "rgba(194, 134, 8, 0.88)";
          fillCol = "rgba(234, 179, 8, 0.085)";
          lw = 1.80;
        } else if (fSum.state === "pending") {
          strokeCol = "rgba(2, 132, 199, 0.80)";
          fillCol = "rgba(56, 189, 248, 0.06)";
          lw = 1.65;
        } else {
          // 判分视图下未配标准答案的单题：降级为中性浅灰虚线，绝不与半对黄撞色
          strokeCol = "rgba(100, 116, 139, 0.72)";
          fillCol = "rgba(148, 163, 184, 0.035)";
          lw = 1.5;
          dashed = true;
        }
      }
      if (lowBox) {
        strokeCol = "#7c3aed";
        lw = 2.05;
        dashed = true;
      }
      if (fillCol) {
        fxCtx.fillStyle = fillCol;
        fxCtx.fillRect(x1, y1, bw, bh);
      }
      fxCtx.save();
      fxCtx.lineWidth = lw * inv;
      fxCtx.strokeStyle = strokeCol;
      if (dashed) fxCtx.setLineDash([5 * inv, 3.5 * inv]);
      fxCtx.strokeRect(x1, y1, bw, bh);
      fxCtx.restore();
      return;
    }

    const isSel = idx === state.selectedBoxIdx;
    const isHov = idx === state.hoverBoxIdx && !isSel;
    const isZone = Boolean(meta.isZone);
    const isApiPseudo = Boolean(b.source === "vlm_api" && !b.verified);
    fxCtx.save();
    if (isApiPseudo) {
      // 未核验 API 伪标注：保留本类别层级色（蓝/黄/绿）+ 交错白段双虚线，既一眼区分 M3/M4 层级，又不与已确认实框混淆
      fxCtx.fillStyle = meta.color + (isSel ? "24" : (isHov ? "1a" : "10"));
      fxCtx.fillRect(x1, y1, bw, bh);
      fxCtx.lineWidth = (isSel ? 2.8 : (isHov ? 2.4 : 2.0)) * inv;
      fxCtx.strokeStyle = meta.color;
      fxCtx.setLineDash([7 * inv, 4 * inv]);
      fxCtx.strokeRect(x1, y1, bw, bh);
      fxCtx.lineWidth = 1.15 * inv;
      fxCtx.strokeStyle = "rgba(255, 255, 255, 0.92)";
      fxCtx.lineDashOffset = 5.5 * inv;
      fxCtx.strokeRect(x1, y1, bw, bh);
    } else {
      fxCtx.fillStyle = meta.color + (isSel ? "20" : (isHov ? "18" : (isZone ? "08" : "0d")));
      fxCtx.fillRect(x1, y1, bw, bh);
      fxCtx.lineWidth = (isSel ? 2.6 : (isHov ? 2.2 : (isZone ? 2.0 : 1.65))) * inv;
      fxCtx.strokeStyle = meta.color;
      if (isZone && !isSel) {
        fxCtx.setLineDash([8 * inv, 4 * inv]);
      }
      fxCtx.strokeRect(x1, y1, bw, bh);
    }
    fxCtx.restore();
    if (isSel) {
      const hs = 4.8 * inv;
      const mx = (x1 + x2) / 2, my = (y1 + y2) / 2;
      const pts = [[x1,y1],[mx,y1],[x2,y1],[x2,my],[x2,y2],[mx,y2],[x1,y2],[x1,my]];
      fxCtx.fillStyle = "#fff";
      fxCtx.strokeStyle = meta.color;
      fxCtx.lineWidth = 1.75 * inv;
      pts.forEach(([px, py]) => {
        fxCtx.beginPath();
        traceRoundedRect(fxCtx, px - hs, py - hs, hs * 2, hs * 2, 2.2 * inv);
        fxCtx.fill();
        fxCtx.stroke();
      });
    }
    const isRecogBusy = Boolean(b._uid && state.recognizingUids[b._uid]);
    if (isRecogBusy) {
      fxCtx.save();
      fxCtx.fillStyle = "rgba(37, 99, 235, 0.14)";
      fxCtx.fillRect(x1, y1, bw, bh);
      fxCtx.strokeStyle = "#2563eb";
      fxCtx.lineWidth = 2.6 * inv;
      fxCtx.setLineDash([7 * inv, 4 * inv]);
      fxCtx.strokeRect(x1, y1, bw, bh);
      fxCtx.restore();
    }
    const confVal = typeof b.confidence === "number" ? b.confidence : (typeof b.conf === "number" ? b.conf : null);
    // 密集小框（M3题号 cls=6 与 M4 小题号/填空行 cls=7/9）平时仅靠琥珀双虚线区分，悬停/选中再亮完整文字标签，绝不遮挡手写字
    const isDensePseudo = isApiPseudo && (b.cls === 6 || b.cls === 7 || b.cls === 9);
    const hasSpecialTag = isSel || isHov || isRecogBusy || (isApiPseudo && !isDensePseudo)
      || Boolean(isVlmRecogCls(b.cls) && b._needsRecog)
      || Boolean(state.showConf && !b.trusted && confVal !== null && confVal < 0.7);
    // 平时仅给版面总区(M1)、未核API单题大框与悬停/选中/待识别/置信度模式画文字标签，避免密排单题与M4细框被重复标签遮挡手写
    const showTag = hasSpecialTag || isZone || b.cls === 0 || state.showConf;
    if (!showTag) return;

    const fontPx = Math.max(9.5, (isSel || isHov ? 11.2 : 10.4) * inv);
    fxCtx.font = `600 ${fontPx}px sans-serif`;
    const confSuffix = state.showConf ? (confVal !== null ? ` ${Math.round(confVal * 100)}%` : " 人工") : "";
    const recogSuffix = isRecogBusy ? " · 识别中" : (isVlmRecogCls(b.cls) && b._needsRecog ? " · 待识别" : "");
    const namePrefix = isApiPseudo ? ((isSel || isHov) ? `API伪·${meta.name}` : "API伪") : meta.name;
    const tag = namePrefix + confSuffix + recogSuffix;
    const tw = fxCtx.measureText(tag).width + (isApiPseudo ? 13 : 9) * inv;
    const th = (isSel || isHov ? 16.5 : 15) * inv;
    // 大区容器标签靠右上角外部放；单题未核 API伪 平时放在框内右上角空白处，绝不遮挡上一题末行或左侧手写字
    const placeInsideRight = isApiPseudo && !isZone && !isSel && !isHov && bw > tw + 12 * inv && bh > th + 6 * inv;
    const tx = isZone
      ? Math.max(0, x2 - tw)
      : (placeInsideRight ? Math.max(x1 + 2 * inv, x2 - tw - 2 * inv) : x1);
    const ty = placeInsideRight
      ? (y1 + 2 * inv)
      : Math.max(0, y1 - th - (isZone ? 1 * inv : 0));
    const useCustomBg = isRecogBusy
      || (isVlmRecogCls(b.cls) && b._needsRecog)
      || (state.showConf && !b.trusted && confVal !== null && confVal < 0.7);
    const pillBg = isRecogBusy
      ? "#2563eb"
      : ((isVlmRecogCls(b.cls) && b._needsRecog)
          ? "#d97706"
          : ((state.showConf && !b.trusted && confVal !== null && confVal < 0.7) ? "#7c3aed" : meta.color));
    const pillFg = useCustomBg ? "#fff" : (meta.tagText || "#fff");
    fxCtx.save();
    fxCtx.globalAlpha = (isSel || isHov || isRecogBusy) ? 1.0 : 0.92;
    fxCtx.fillStyle = pillBg;
    fxCtx.beginPath();
    traceRoundedRect(fxCtx, tx, ty, tw, th, 3.2 * inv);
    fxCtx.fill();
    if (isApiPseudo && !isRecogBusy) {
      fxCtx.fillStyle = "#f59e0b";
      fxCtx.beginPath();
      traceRoundedRect(fxCtx, tx, ty, 3.8 * inv, th, 2.0 * inv);
      fxCtx.fill();
    }
    fxCtx.fillStyle = pillFg;
    fxCtx.fillText(tag, tx + (isApiPseudo ? 7.5 : 4.5) * inv, ty + (isSel || isHov ? 12.2 : 11.1) * inv);
    fxCtx.restore();
  });

  // 2) 看答案模式：绘制选择题大区边界与各选择题框（当前焦点选择题同样跳过原直角框，由单框形变层接管）
  if (state.mode === "view" && p) {
    if (gradingOn && pgGrade && pgGrade.has_schema && Array.isArray(pgGrade.choice_zones)) {
      fxCtx.save();
      pgGrade.choice_zones.forEach(cz => {
        if (!cz.box || cz.box.length !== 4) return;
        const [zx1, zy1, zx2, zy2] = cz.box;
        fxCtx.lineWidth = 1.8 * inv;
        fxCtx.strokeStyle = isIter ? "rgba(59, 110, 165, 0.55)" : "rgba(156, 114, 59, 0.58)";
        fxCtx.setLineDash([6 * inv, 4 * inv]);
        fxCtx.strokeRect(zx1, zy1, zx2 - zx1, zy2 - zy1);
      });
      fxCtx.restore();
    }
    getPageItems(p).forEach(it => {
      if (it.kind !== "choice" || !it.box || it.box.length !== 4) return;
      if (skipFocusId && it.id === skipFocusId) return;
      const [x1, y1, x2, y2] = it.box;
      const cg = (gradingOn && pgGrade && pgGrade.items) ? pgGrade.items[it.id] : null;
      const low = state.showConf && isLowConfChoice(it);
      fxCtx.save();
      let dashed = false;
      fxCtx.lineWidth = (cg ? 1.85 : 1.55) * inv;
      if (cg && cg.status === "correct") {
        fxCtx.fillStyle = "rgba(22, 163, 74, 0.11)";
        fxCtx.fillRect(x1, y1, x2 - x1, y2 - y1);
        fxCtx.strokeStyle = "#16a34a";
      } else if (cg && cg.status === "partial") {
        fxCtx.fillStyle = "rgba(234, 179, 8, 0.15)";
        fxCtx.fillRect(x1, y1, x2 - x1, y2 - y1);
        fxCtx.strokeStyle = "#c28608";
      } else if (cg && cg.status === "wrong") {
        fxCtx.fillStyle = "rgba(220, 38, 38, 0.13)";
        fxCtx.fillRect(x1, y1, x2 - x1, y2 - y1);
        fxCtx.strokeStyle = "#dc2626";
      } else if (gradingOn) {
        fxCtx.fillStyle = "rgba(148, 163, 184, 0.05)";
        fxCtx.fillRect(x1, y1, x2 - x1, y2 - y1);
        fxCtx.strokeStyle = "rgba(100, 116, 139, 0.72)";
        dashed = true;
      } else {
        fxCtx.strokeStyle = viewBaseColor;
      }
      if (low) {
        fxCtx.strokeStyle = "#7c3aed";
        fxCtx.lineWidth = 2.05 * inv;
        dashed = true;
      }
      if (dashed) fxCtx.setLineDash([5 * inv, 3.5 * inv]);
      fxCtx.strokeRect(x1, y1, x2 - x1, y2 - y1);
      fxCtx.restore();
    });
  }

  // 3) 蒙版渐入动效 + 单一焦点框原位由直角平滑变圆角并跨框滑移衔接（绝不叠双框！）
  if (hasFocusAnim) {
    const a = _fxAnim.alpha;
    const ease = 1 - Math.pow(1 - a, 3); // cubic ease-out：入场柔和沉稳
    const pad = 2.0 * inv * ease;        // 进入蒙版时微微外扩 2px 呼吸感，退出无缝贴回原框
    const fx1 = _fxAnim.box[0] - pad;
    const fy1 = _fxAnim.box[1] - pad;
    const fx2 = _fxAnim.box[2] + pad;
    const fy2 = _fxAnim.box[3] + pad;
    const fw = Math.max(2, fx2 - fx1);
    const fh = Math.max(2, fy2 - fy1);
    // 原有框本身从直角 (r=0) 平滑变形为圆角 (r=9px)，而非在直角框外再套一个圆角框
    const maxRad = Math.min(9 * inv, fw * 0.28, fh * 0.28);
    const rad = maxRad * ease;

    // 外部柔白纸雾蒙版随 ease 平滑渐入（改卷用暖纸雾，迭代用冷蓝雾）
    const veilRgb = isIter ? "234, 241, 252" : "249, 245, 237";
    fxCtx.fillStyle = `rgba(${veilRgb}, ${(0.60 * ease).toFixed(3)})`;
    fxCtx.beginPath();
    fxCtx.rect(0, 0, state.img.width, state.img.height);
    traceRoundedRect(fxCtx, fx1, fy1, fw, fh, rad);
    fxCtx.fill("evenodd");

    const r = Math.round(_fxAnim.rgb[0]);
    const g = Math.round(_fxAnim.rgb[1]);
    const b = Math.round(_fxAnim.rgb[2]);
    const isPinned = _fxAnim.isPinned;

    // 唯一焦点框：柔和半透明着色蒙版 + 紧贴单框外沿的淡光晕 + 单一清晰圆角边框
    fxCtx.beginPath();
    traceRoundedRect(fxCtx, fx1, fy1, fw, fh, rad);
    fxCtx.fillStyle = `rgba(${r}, ${g}, ${b}, ${(_fxAnim.fillA * ease).toFixed(3)})`;
    fxCtx.fill();

    fxCtx.lineWidth = (1.55 + (isPinned ? 4.8 : 3.8) * ease) * inv;
    fxCtx.strokeStyle = `rgba(${r}, ${g}, ${b}, ${(0.20 * ease).toFixed(3)})`;
    fxCtx.stroke();

    fxCtx.lineWidth = (1.55 + (isPinned ? 1.25 : 0.85) * ease) * inv;
    fxCtx.strokeStyle = `rgba(${r}, ${g}, ${b}, ${(0.88 + 0.12 * ease).toFixed(3)})`;
    fxCtx.stroke();

    // 进入蒙版瞬间的轻柔聚焦波纹（单次扩散渐隐，提升入场手感）
    if (_fxAnim.entering && a < 0.98) {
      const rp = 11 * inv * ease;
      const ra = 0.34 * (1 - ease);
      if (ra > 0.01) {
        fxCtx.beginPath();
        traceRoundedRect(fxCtx, fx1 - rp, fy1 - rp, fw + rp * 2, fh + rp * 2, rad + rp * 0.45);
        fxCtx.lineWidth = 1.8 * inv;
        fxCtx.strokeStyle = `rgba(${r}, ${g}, ${b}, ${ra.toFixed(3)})`;
        fxCtx.stroke();
      }
    }
  }

  // 4) 局部真子集小框聚焦重识别：清透雾白压暗父大框外区域 + 亮起父大框引导边 + 绘制真子集小框
  if (state.subboxTarget && state.subboxTarget.parentBox) {
    const [px1, py1, px2, py2] = state.subboxTarget.parentBox;
    fxCtx.save();
    fxCtx.fillStyle = "rgba(234, 241, 252, 0.68)";
    fxCtx.beginPath();
    fxCtx.rect(-5000, -5000, state.img.width + 10000, state.img.height + 10000);
    fxCtx.rect(px1, py1, px2 - px1, py2 - py1);
    fxCtx.fill("evenodd");
    fxCtx.lineWidth = 3.0 * inv;
    fxCtx.strokeStyle = isIter ? "#2563eb" : "#16a34a";
    fxCtx.setLineDash([8 * inv, 5 * inv]);
    fxCtx.strokeRect(px1, py1, px2 - px1, py2 - py1);
    fxCtx.setLineDash([]);
    fxCtx.restore();
  }
  if (state.drag && state.drag.type === "subbox_draw") {
    const d = state.drag;
    const x1 = Math.min(d.ix0, d.ix1), y1 = Math.min(d.iy0, d.iy1);
    const rw = Math.abs(d.ix1 - d.ix0), rh = Math.abs(d.iy1 - d.iy0);
    fxCtx.save();
    fxCtx.fillStyle = "rgba(22, 163, 74, 0.16)";
    fxCtx.fillRect(x1, y1, rw, rh);
    fxCtx.strokeStyle = "#15803d";
    fxCtx.lineWidth = 2.6 * inv;
    fxCtx.strokeRect(x1, y1, rw, rh);
    fxCtx.restore();
  }

  if (state.drag && state.drag.type === "draw") {
    const d = state.drag;
    const meta = BOX_META[state.activeCls] || { color: "#2563eb", name: String(state.activeCls) };
    const x1 = Math.min(d.ix0, d.ix1), y1 = Math.min(d.iy0, d.iy1);
    const rw = Math.abs(d.ix1 - d.ix0), rh = Math.abs(d.iy1 - d.iy0);
    fxCtx.fillStyle = meta.color + "18";
    fxCtx.fillRect(x1, y1, rw, rh);
    fxCtx.strokeStyle = meta.color;
    fxCtx.lineWidth = 2.2 * inv;
    fxCtx.setLineDash([6 * inv, 4 * inv]);
    fxCtx.strokeRect(x1, y1, rw, rh);
    fxCtx.setLineDash([]);
    if (rw >= 6 * inv && rh >= 6 * inv) {
      fxCtx.font = `600 ${Math.max(10, 11.5 * inv)}px sans-serif`;
      const tag = `+ ${meta.name}`;
      const tw = fxCtx.measureText(tag).width + 8 * inv;
      const th = 16 * inv;
      fxCtx.fillStyle = meta.color;
      fxCtx.fillRect(x1, Math.max(0, y1 - th), tw, th);
      fxCtx.fillStyle = "#fff";
      fxCtx.fillText(tag, x1 + 4 * inv, Math.max(12 * inv, y1 - 3.5 * inv));
    }
  }

  fxCtx.restore();
}

/* 顶层轻量特效画布入口：自动驱动蒙版渐入 + 单框直角变圆角 + 跨框形变衔接（零底图重绘） */
function drawFxCanvas(immediate = false) {
  const spec = resolveFocusTargetSpec();
  if (spec) {
    const prevTarget = _fxAnim.targetBox;
    const boxChanged = !prevTarget
      || Math.abs(prevTarget[0] - spec.box[0]) > 0.5
      || Math.abs(prevTarget[1] - spec.box[1]) > 0.5
      || Math.abs(prevTarget[2] - spec.box[2]) > 0.5
      || Math.abs(prevTarget[3] - spec.box[3]) > 0.5;
    _fxAnim.focusId = spec.id;
    _fxAnim.targetBox = [...spec.box];
    _fxAnim.targetAlpha = 1;
    _fxAnim.targetRgb = [...spec.rgb];
    _fxAnim.targetFillA = spec.fillA;
    _fxAnim.isPinned = spec.isPinned;
    // 从无聚焦进入首框时，精确从该框原直角尺寸起跳，再平滑圆角化 + 渐入蒙版（零跳闪）
    if (immediate || !_fxAnim.box || _fxAnim.alpha <= 0.02) {
      _fxAnim.box = [...spec.box];
      _fxAnim.rgb = [...spec.rgb];
      _fxAnim.fillA = spec.fillA;
      _fxAnim.entering = !immediate;
      if (immediate) _fxAnim.alpha = 1;
    }
    if (immediate) {
      if (_fxAnim.raf) { cancelAnimationFrame(_fxAnim.raf); _fxAnim.raf = 0; }
      _fxAnim.entering = false;
      _fxAnim.lastTs = 0;
      renderFxCanvasNow();
      return;
    }
    if (boxChanged || _fxAnim.alpha < 0.995) {
      if (!_fxAnim.raf) {
        _fxAnim.lastTs = 0;
        _fxAnim.raf = requestAnimationFrame(stepFxAnim);
      }
    }
    renderFxCanvasNow();
  } else {
    // 退出蒙版保留柔和回退动效：蒙版淡出 + 焦点框由圆角平滑还原为原直角框（切模式/子框模式除外）
    _fxAnim.targetBox = null;
    _fxAnim.targetAlpha = 0;
    _fxAnim.entering = false;
    if (immediate || _fxAnim.alpha <= 0.015 || state.mode !== "view" || state.subboxTarget) {
      if (_fxAnim.raf) { cancelAnimationFrame(_fxAnim.raf); _fxAnim.raf = 0; }
      _fxAnim.alpha = 0;
      _fxAnim.box = null;
      _fxAnim.focusId = null;
      _fxAnim.lastTs = 0;
      renderFxCanvasNow();
      return;
    }
    if (!_fxAnim.raf) {
      _fxAnim.lastTs = 0;
      _fxAnim.raf = requestAnimationFrame(stepFxAnim);
    }
    renderFxCanvasNow();
  }
}

function resetFxAnim() {
  if (_fxAnim.raf) { cancelAnimationFrame(_fxAnim.raf); _fxAnim.raf = 0; }
  _fxAnim.alpha = 0;
  _fxAnim.targetAlpha = 0;
  _fxAnim.entering = false;
  _fxAnim.box = null;
  _fxAnim.targetBox = null;
  _fxAnim.focusId = null;
  _fxAnim.lastTs = 0;
}

function drawCanvasOnly() {
  drawBaseCanvas();
  drawFxCanvas();
}

let _drawRaf = 0;
let _panRaf = 0;
let _fxRaf = 0;
function scheduleDraw() {
  if (_drawRaf) return;
  _drawRaf = requestAnimationFrame(() => {
    _drawRaf = 0;
    draw();
  });
}
function schedulePanFrame() {
  if (_panRaf) return;
  _panRaf = requestAnimationFrame(() => {
    _panRaf = 0;
    drawCanvasOnly();
    if (typeof syncOverlayPanTransform === "function") syncOverlayPanTransform();
  });
}
function scheduleFxOnly() {
  if (_fxRaf) return;
  _fxRaf = requestAnimationFrame(() => {
    _fxRaf = 0;
    drawFxCanvas();
  });
}

function draw() {
  if (_drawRaf) { cancelAnimationFrame(_drawRaf); _drawRaf = 0; }
  if (_panRaf) { cancelAnimationFrame(_panRaf); _panRaf = 0; }
  drawCanvasOnly();
  renderOverlays();
}

function pushUndo() {
  state.undoStack.push({
    boxes: JSON.parse(JSON.stringify(state.workingBoxes)),
    items: JSON.parse(JSON.stringify(state.workingItems)),
    itemEdits: JSON.parse(JSON.stringify(state.itemEdits)),
  });
  if (state.undoStack.length > 50) state.undoStack.shift();
}

function undoBoxEdit() {
  if (!state.undoStack.length || state.recognizingBusy) return;
  const snap = state.undoStack.pop();
  if (Array.isArray(snap)) {
    state.workingBoxes = snap;
  } else {
    state.workingBoxes = snap.boxes || [];
    state.workingItems = snap.items || [];
    state.itemEdits = snap.itemEdits || {};
    bindBoxesAndItems(state.workingBoxes, state.workingItems);
  }
  state.selectedBoxIdx = -1;
  state.boxesModified = true;
  state.itemsModified = true;
  updateDirtyBadge();
  renderLeftList();
  updateTopbar();
  renderRightPanel();
  draw();
  toast("已撤销上一步改动（框与答案同步恢复）", 1500);
}

function deleteBoxAt(idx) {
  if (idx < 0 || idx >= state.workingBoxes.length || state.recognizingBusy) return;
  pushUndo();
  const [removed] = state.workingBoxes.splice(idx, 1);
  let removedItemCount = 0;

  if (removed) {
    const idsToDrop = new Set();
    if (removed.item_id) idsToDrop.add(removed.item_id);
    // 若删除的是 M2 选择-选项框 (cls=3)，且所属 choice 内已无其他选项框，一并清理对应选择题卡片
    if (removed.cls === 3 && removed.box && removed.box.length === 4) {
      const rcx = (removed.box[0] + removed.box[2]) * 0.5;
      const rcy = (removed.box[1] + removed.box[3]) * 0.5;
      state.workingItems.forEach(it => {
        if (it.kind !== "choice" || !it.box || it.box.length !== 4) return;
        const [x1, y1, x2, y2] = it.box;
        if (rcx >= x1 && rcx <= x2 && rcy >= y1 && rcy <= y2) {
          const hasOtherOpt = state.workingBoxes.some(ob => {
            if (ob.cls !== 3 || !ob.box || ob.box.length !== 4) return false;
            const ocx = (ob.box[0] + ob.box[2]) * 0.5;
            const ocy = (ob.box[1] + ob.box[3]) * 0.5;
            return ocx >= x1 && ocx <= x2 && ocy >= y1 && ocy <= y2;
          });
          if (!hasOtherOpt) idsToDrop.add(it.id);
        }
      });
    }
    if (idsToDrop.size > 0) {
      const before = state.workingItems.length;
      state.workingItems = state.workingItems.filter(it => !idsToDrop.has(it.id));
      removedItemCount = before - state.workingItems.length;
      idsToDrop.forEach(id => {
        delete state.itemEdits[id];
        if (state.hoverItemId === id) state.hoverItemId = null;
        if (state.selectedItemId === id) state.selectedItemId = null;
        if (state.editingPopItemId === id) state.editingPopItemId = null;
        if (state.focusedLowConf && state.focusedLowConf.item && state.focusedLowConf.item.id === id) {
          state.focusedLowConf = null;
        }
      });
    }
  }

  state.selectedBoxIdx = -1;
  state.boxesModified = true;
  state.itemsModified = true;
  state.workload.deleted += 1;
  updateDirtyBadge();
  updateWorkloadBar();
  renderLeftList();
  updateTopbar();
  renderRightPanel();
  draw();
  toast(
    removedItemCount > 0
      ? "已删除框并同步移除对应答案卡（Ctrl+Z 可还原）"
      : "已删除框（Ctrl+Z 可撤销）",
    1700
  );
}

async function recognizeBoxIndices(indices) {
  if (state.recognizingBusy) return;
  const p = currentPage();
  if (!p) return;
  const uniqueIdx = [...new Set((indices || []).filter(i => i >= 0 && i < state.workingBoxes.length))];
  if (!uniqueIdx.length) {
    toast("请先选中一个「单题框」或「姓名学号」框", 2200);
    return;
  }
  const targets = [];
  const uidList = [];
  uniqueIdx.forEach(idx => {
    const b = state.workingBoxes[idx];
    if (!b || !isVlmRecogCls(b.cls)) return;
    if (!b._uid) b._uid = nextBoxUid();
    targets.push({
      cls: b.cls,
      box: b.box,
      item_id: b.item_id || "",
      client_uid: b._uid,
    });
    uidList.push(b._uid);
  });
  if (!targets.length) {
    toast("仅「单题框」与「姓名学号」支持直接调用视觉大模型 API 识别", 2600);
    return;
  }

  state.recognizingBusy = true;
  uidList.forEach(uid => { state.recognizingUids[uid] = true; });
  renderRightPanel();
  draw();
  toast(`正在调用视觉大模型 API 识别 ${targets.length} 个框…`, 4500);

  try {
    const res = await api("/api/recognize-box", {
      page_id: p.id,
      targets,
    });
    if (res.results_mtime) state.resultsMtime = res.results_mtime;

    let okCnt = 0;
    let firstQno = "";
    (res.recognized || []).forEach(row => {
      const it = row.item;
      if (!it || !it.id) return;
      okCnt += 1;
      if (!firstQno) {
        firstQno = it.kind === "identity"
          ? "姓名学号"
          : `第 ${(it.transcription && it.transcription.question_number) || it.number || "?"} 题`;
      }
      const b = state.workingBoxes.find(x => x._uid === row.client_uid);
      if (b) {
        b.item_id = it.id;
        b._needsRecog = false;
        b._isNew = false;
        b.manual = true;
      }
      const pos = state.workingItems.findIndex(x => x.id === it.id);
      if (pos >= 0) state.workingItems[pos] = it;
      else state.workingItems.push(it);
      // 同步清理旧的手工文字订正，使新识别文字立即呈现
      delete state.itemEdits[it.id];
    });

    if (okCnt > 0) {
      state.boxesModified = true;
      state.itemsModified = true;
    }

    const failCnt = (res.failed || []).length;
    const costObj = res.cost;
    let costTag = "";
    if (costObj && costObj.found && typeof costObj.cost === "number") {
      const sym = costObj.currency === "USD" ? "$" : "¥";
      costTag = ` · 约 ${sym}${costObj.cost < 0.01 ? costObj.cost.toFixed(4) : costObj.cost.toFixed(3)}`;
    } else if (res.usage && (res.usage.prompt_tokens || res.usage.completion_tokens)) {
      costTag = ` · ${(res.usage.prompt_tokens || 0) + (res.usage.completion_tokens || 0)} tok`;
    }
    const secTag = res.elapsed_seconds ? `耗时 ${res.elapsed_seconds}s` : "";
    if (okCnt === 1 && !failCnt) {
      toast(`已识别 ${firstQno}（${secTag}${costTag}），切回「看答案」即可查看`, 3200);
    } else if (okCnt > 0) {
      toast(`已识别 ${okCnt} 个框${failCnt ? `，${failCnt} 个失败` : ""}（${secTag}${costTag}）`, 3400);
    } else {
      toast(`识别失败：${res.error || "大模型未返回有效结果"}`, 4000);
    }
  } catch (err) {
    toast("API 识别失败：" + err.message, 4200);
  } finally {
    uidList.forEach(uid => { delete state.recognizingUids[uid]; });
    state.recognizingBusy = false;
    updateDirtyBadge();
    renderLeftList();
    updateTopbar();
    renderRightPanel();
    draw();
  }
}

async function prelabelChildAt(boxIdx, target = "auto") {
  if (state.recognizingBusy) return;
  const p = currentPage();
  const b = (boxIdx >= 0 && boxIdx < state.workingBoxes.length) ? state.workingBoxes[boxIdx] : null;
  if (!p || !b) {
    toast("请先选中一个「非选答题区 (M1)」或「单题框 (M3)」", 2200);
    return;
  }
  const effTarget = target === "auto" ? (b.cls === 4 ? "m3" : (b.cls === 5 ? "m4" : "")) : target;
  if (!effTarget) {
    toast("仅「非选答题区」支持 M3 API 标框，「单题框」支持 M4 API 标框", 2500);
    return;
  }
  if (!b._uid) b._uid = nextBoxUid();
  pushUndo();
  state.recognizingBusy = true;
  state.recognizingUids[b._uid] = true;
  renderRightPanel();
  draw();
  toast(`正在对该区域调用 ${effTarget.toUpperCase()} API 自动标框…`, 5000);

  try {
    const res = await api("/api/review/prelabel-child", {
      page_id: p.id,
      parent_cls: b.cls,
      parent_box: b.box,
      target: effTarget,
      replace_existing: true,
      m3_mode: "block_and_num",
      reviewer: REVIEWER || "审阅员",
    });
    if (res.results_mtime) state.resultsMtime = res.results_mtime;
    if (Array.isArray(res.boxes)) {
      state.workingBoxes = JSON.parse(JSON.stringify(res.boxes));
      if (Array.isArray(res.items)) {
        state.workingItems = JSON.parse(JSON.stringify(res.items));
        state.itemsModified = true;
      }
      bindBoxesAndItems(state.workingBoxes, state.workingItems);
      state.boxesModified = true;
      state.selectedBoxIdx = -1;
    }
    state.showLayers[effTarget] = true;
    const nAdd = (res.added_boxes || []).length;
    const costStr = typeof res.cost_cny === "number" && res.cost_cny > 0 ? ` · ¥${res.cost_cny.toFixed(4)}` : "";
    toast(`${effTarget.toUpperCase()} API 标框完成：新增 ${nAdd} 个琥珀虚线伪框（${res.elapsed_seconds || 0}s${costStr}），按 Ctrl+Z 可撤销，按 D 确认转正`, 4200);
  } catch (err) {
    // 调用失败时弹出刚压入的撤销点，不污染撤销栈
    if (state.undoStack.length) state.undoStack.pop();
    toast("下级 API 标框失败：" + err.message, 4200);
  } finally {
    delete state.recognizingUids[b._uid];
    state.recognizingBusy = false;
    updateDirtyBadge();
    renderLeftList();
    updateTopbar();
    renderRightPanel();
    draw();
  }
}

