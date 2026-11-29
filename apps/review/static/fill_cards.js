/* ==================== 填空题按行/按空渲染、LaTeX 缓存与严格 0/1 判分汇总 ==================== */
const CIRCLED_NUMS = ["", "①", "②", "③", "④", "⑤", "⑥", "⑦", "⑧", "⑨", "⑩"];
function fmtBlankIdx(k) {
  const n = Number(k);
  if (Number.isInteger(n) && n >= 1 && n < CIRCLED_NUMS.length) return CIRCLED_NUMS[n];
  return `[${k}]`;
}

const _katexHtmlCache = new Map();
function appendLatexText(parent, text) {
  const parts = String(text || "").split(/(\$[^$]+\$)/g);
  for (const part of parts) {
    if (part.startsWith("$") && part.endsWith("$") && part.length > 2 && window.katex) {
      const kspan = document.createElement("span");
      const tex = part.slice(1, -1);
      let cached = _katexHtmlCache.get(tex);
      if (cached === undefined) {
        try {
          cached = window.katex.renderToString(tex, { throwOnError: false });
          if (_katexHtmlCache.size > 400) _katexHtmlCache.clear();
          _katexHtmlCache.set(tex, cached);
        } catch {
          cached = null;
        }
      }
      if (cached) kspan.innerHTML = cached;
      else kspan.textContent = part;
      parent.appendChild(kspan);
    } else {
      parent.appendChild(document.createTextNode(part));
    }
  }
}

function hasUnansweredBlank(it) {
  const ans = it && it.transcription && it.transcription.answers;
  if (!ans || typeof ans !== "object") return false;
  for (const blanks of Object.values(ans)) {
    if (blanks && typeof blanks === "object" && blanks["舍弃"] !== "舍弃") {
      for (const v of Object.values(blanks)) {
        if (!String(v == null ? "" : v).trim()) return true;
      }
    }
  }
  return false;
}

function compareSubKey(a, b) {
  if (a === b) return 0;
  if (a === "无小题号") return -1;
  if (b === "无小题号") return 1;
  const pa = String(a).split(/[^0-9]+/).filter(Boolean).map(Number);
  const pb = String(b).split(/[^0-9]+/).filter(Boolean).map(Number);
  const len = Math.max(pa.length, pb.length);
  for (let i = 0; i < len; i++) {
    if (pa[i] === undefined) return -1;
    if (pb[i] === undefined) return 1;
    if (pa[i] !== pb[i]) return pa[i] - pb[i];
  }
  return String(a).localeCompare(String(b), "zh-CN");
}

function normalizeRowLayoutJS(raw) {
  if (!Array.isArray(raw) || !raw.length || raw.length > 20) return null;
  const out = [];
  for (let i = 0; i < raw.length; i++) {
    const n = Number(raw[i]);
    if (!Number.isInteger(n) || n < 1 || n > 30) return null;
    out.push(n);
  }
  return out;
}

function getItemRowLayoutJS(it, totalUnits) {
  if (!it || totalUnits <= 0) return null;
  const rawQno = String((it.transcription && it.transcription.question_number) || it.number || "").trim();
  const qMatch = rawQno.match(/\d+/);
  const qKey = qMatch ? qMatch[0] : rawQno;
  const tpl = (qKey && state.rowLayouts) ? normalizeRowLayoutJS(state.rowLayouts[qKey]) : null;
  const own = it.transcription ? normalizeRowLayoutJS(it.transcription.rows) : null;
  const sumOf = (arr) => arr.reduce((a, b) => a + b, 0);
  if (tpl && sumOf(tpl) === totalUnits) return tpl;
  if (own && sumOf(own) === totalUnits) return own;
  if (tpl && tpl.length > 1) return tpl;
  if (own && own.length > 1) return own;
  return null;
}

/* 填空空位严格 0/1 语义归一化（半对仅存在于多选题，填空只有 correct / wrong / pending） */
function normalizeFillBlankStatus(rawStatus) {
  if (rawStatus === "correct") return "correct";
  if (rawStatus === "pending") return "pending";
  if (rawStatus === "wrong" || rawStatus === "partial") return "wrong";
  return "";
}

function isGradingColorsActive(pgGrade) {
  const pg = pgGrade !== undefined ? pgGrade : getPageGrading();
  return Boolean(pg && pg.has_schema && state.showGradingColors);
}

/* 按题汇总填空各空 0/1 判分状态，供画布边框与右上角微徽章按空展示 */
function summarizeFillGrade(it, pgGrade) {
  const pg = pgGrade !== undefined ? pgGrade : getPageGrading();
  const fg = pg && pg.items ? pg.items[it.id] : null;
  if (!fg || !fg.blanks) {
    return { total: 0, correct: 0, wrong: 0, pending: 0, state: "none", dots: [] };
  }
  const dots = [];
  let correct = 0, wrong = 0, pending = 0;
  const orderedSlots = getOrderedFillSlotsJS(it);
  const seen = new Set();
  const pushSlot = (slotKey) => {
    const bg = fg.blanks[slotKey];
    if (!bg) return;
    const st = normalizeFillBlankStatus(bg.status);
    if (!st) return;
    dots.push(st);
    if (st === "correct") correct += 1;
    else if (st === "pending") pending += 1;
    else wrong += 1;
  };
  orderedSlots.forEach(s => {
    const key = `${s.sub}:${s.blank}`;
    seen.add(key);
    pushSlot(key);
  });
  Object.keys(fg.blanks).forEach(k => {
    if (!seen.has(k)) pushSlot(k);
  });
  const total = correct + wrong + pending;
  let overall = "none";
  if (total > 0) {
    if (correct === total) overall = "correct";
    else if (wrong === total) overall = "wrong";
    else if (pending === total) overall = "pending";
    else overall = "mixed";
  }
  return { total, correct, wrong, pending, state: overall, dots };
}

function summarizeRowGrade(rowUnits, blankGrades) {
  let correct = 0, wrong = 0, pending = 0;
  rowUnits.forEach(u => {
    if (u.kind !== "blank") return;
    const bg = blankGrades[`${u.sub}:${u.k}`];
    if (!bg) return;
    const st = normalizeFillBlankStatus(bg.status);
    if (st === "correct") correct += 1;
    else if (st === "pending") pending += 1;
    else if (st === "wrong") wrong += 1;
  });
  const total = correct + wrong + pending;
  let overall = "none";
  if (total > 0) {
    if (correct === total) overall = "correct";
    else if (wrong === total) overall = "wrong";
    else if (pending === total) overall = "pending";
    else overall = "mixed";
  }
  return { total, correct, wrong, pending, state: overall };
}

let _pillClickTimer = null;
function renderFillMarginInto(el, it, containerSource = "pop") {
  el.innerHTML = "";
  const effAns = getEffectiveFillAnswersJS(it);
  const pgGrade = getPageGrading();
  const gradingOn = isGradingColorsActive(pgGrade);
  const itemGrade = pgGrade && pgGrade.items ? pgGrade.items[it.id] : null;
  const blankGrades = (gradingOn && itemGrade && itemGrade.blanks) ? itemGrade.blanks : {};
  const nowTs = Date.now();

  if (effAns && typeof effAns === "object" && Object.keys(effAns).length > 0) {
    const entries = Object.entries(effAns).sort((a, b) => compareSubKey(a[0], b[0]));
    const units = [];
    entries.forEach(([sub, blanks]) => {
      if (blanks && typeof blanks === "object") {
        if (blanks["舍弃"] === "舍弃") {
          units.push({ kind: "discarded", sub });
        } else {
          Object.entries(blanks)
            .sort((a, b) => (Number(a[0]) || 999) - (Number(b[0]) || 999) || String(a[0]).localeCompare(String(b[0])))
            .forEach(([k, v]) => units.push({ kind: "blank", sub, k, v }));
        }
      } else {
        units.push({ kind: "raw", sub, v: blanks });
      }
    });

    const rowSpec = getItemRowLayoutJS(it, units.length);
    const rowsArr = [];
    if (rowSpec && rowSpec.length > 1) {
      let cursor = 0;
      for (let ri = 0; ri < rowSpec.length && cursor < units.length; ri++) {
        const take = Math.min(rowSpec[ri], units.length - cursor);
        if (take > 0) rowsArr.push(units.slice(cursor, cursor + take));
        cursor += take;
      }
      if (cursor < units.length) {
        if (rowsArr.length) rowsArr[rowsArr.length - 1].push(...units.slice(cursor));
        else rowsArr.push(units.slice(cursor));
      }
    } else {
      // 未指定自定义行排布时，若包含多个小题号（如 (1)/(2)/(3)），按小题号自然分行，颗粒度细到每一行
      const distinctSubs = [];
      units.forEach(u => { if (!distinctSubs.includes(u.sub)) distinctSubs.push(u.sub); });
      if (distinctSubs.length > 1) {
        distinctSubs.forEach(subKey => {
          rowsArr.push(units.filter(u => u.sub === subKey));
        });
      } else {
        rowsArr.push(units);
      }
    }

    const shownSubLbls = new Set();
    const buildUnitNode = (u) => {
      if (u.kind === "discarded") {
        const pill = document.createElement("span");
        pill.className = "blank-pill discarded";
        pill.textContent = "含图舍弃";
        return pill;
      }
      if (u.kind === "raw") {
        const rawStr = String(u.v == null ? "" : u.v).trim();
        const pill = document.createElement("span");
        pill.className = "blank-pill" + (rawStr ? "" : " unanswered");
        appendLatexText(pill, rawStr || "未作答");
        return pill;
      }
      const { sub, k, v } = u;
      const rawStr = String(v == null ? "" : v).trim();
      const isBlank = rawStr.length === 0;
      const slotKey = `${sub}:${k}`;
      const bg = blankGrades[slotKey] || null;
      const bgStatus = bg ? normalizeFillBlankStatus(bg.status) : "";
      const isEditingThis = Boolean(
        state.inlineBlankEdit &&
        state.inlineBlankEdit.itemId === it.id &&
        String(state.inlineBlankEdit.sub) === String(sub) &&
        String(state.inlineBlankEdit.blank) === String(k) &&
        (!state.inlineBlankEdit.source || state.inlineBlankEdit.source === containerSource)
      );
      const isMulti = isBlankMultiSelected(it.id, sub, k);
      const isFlash = Boolean((state.flashSlots[`${it.id}|${slotKey}`] || 0) > nowTs);

      const pill = document.createElement("span");
      let cls = "blank-pill" + (isBlank ? " unanswered" : "");
      if (bgStatus) cls += " grade-" + bgStatus;
      if (isMulti) cls += " multi-sel";
      if (isFlash) cls += " flash-ok";
      pill.className = cls;
      pill.dataset.itemId = it.id;
      pill.dataset.sub = String(sub);
      pill.dataset.blank = String(k);

      const idx = document.createElement("span");
      idx.className = "blank-idx";
      idx.textContent = fmtBlankIdx(k);
      pill.appendChild(idx);

      if (isEditingThis) {
        const inp = document.createElement("input");
        inp.type = "text";
        inp.className = "blank-inline-input";
        inp.value = rawStr;
        inp.placeholder = "输入答案（回车保存 / Tab下一空）";
        inp.onmousedown = (e) => e.stopPropagation();
        inp.onclick = (e) => e.stopPropagation();
        inp.ondblclick = (e) => e.stopPropagation();
        let settled = false;
        const finish = (commit, moveDir = 0) => {
          if (settled) return;
          settled = true;
          if (commit) {
            commitInlineBlankEdit(it, sub, k, inp.value, moveDir);
          } else {
            state.inlineBlankEdit = null;
            if (containerSource === "overview" && !state.pinnedItemId && state.selectedItemId === it.id) {
              state.selectedItemId = null;
            }
            refreshOverviewPanel();
            draw();
          }
        };
        inp.onkeydown = (e) => {
          e.stopPropagation();
          if (e.key === "Enter") { e.preventDefault(); finish(true, 0); }
          else if (e.key === "Tab") { e.preventDefault(); finish(true, e.shiftKey ? -1 : 1); }
          else if (e.key === "Escape") { e.preventDefault(); finish(false, 0); }
        };
        inp.onblur = () => finish(true, 0);
        pill.appendChild(inp);
        setTimeout(() => { try { inp.focus(); inp.select(); } catch {} }, 0);
      } else {
        const val = document.createElement("span");
        if (isBlank) {
          val.textContent = "未作答";
        } else {
          appendLatexText(val, rawStr);
        }
        pill.appendChild(val);

        if (bgStatus) {
          const jb = document.createElement("button");
          jb.type = "button";
          jb.className = "blank-judge-btn " + bgStatus;
          jb.textContent = bgStatus === "correct"
            ? `对 +${fmtScoreNum(bg.earned)}`
            : (bgStatus === "pending" ? "待核" : "错");
          jb.title = (bg.standard ? `参考答案：${bg.standard} · ` : "") + "点击切换人工判分（对 / 错 / 恢复自动）";
          jb.onmousedown = (e) => e.stopPropagation();
          jb.onclick = (e) => { e.stopPropagation(); clearTimeout(_pillClickTimer); cycleBlankJudge(it, slotKey, bgStatus); };
          jb.ondblclick = (e) => e.stopPropagation();
          pill.appendChild(jb);
        }

        const stdTip = (bg && bg.standard) ? `参考答案：${bg.standard}\n` : "";
        pill.title = `${stdTip}单击：原地改字 · 双击：聚焦大框拉小框精准重识别 · Shift/Ctrl+点：连续多空联合重识别`;
        pill.onmousedown = (e) => {
          if (e.button === 0 && !spaceDown) {
            e.stopPropagation();
            if (containerSource === "pop") state.pinnedItemId = it.id;
            state.selectedItemId = it.id;
          }
        };
        pill.onclick = (e) => {
          e.stopPropagation();
          if (containerSource === "pop") state.pinnedItemId = it.id;
          state.selectedItemId = it.id;
          if (e.shiftKey || e.ctrlKey || e.metaKey) {
            clearTimeout(_pillClickTimer);
            toggleMultiBlankSelection(it, sub, k, Boolean(e.shiftKey));
            return;
          }
          clearTimeout(_pillClickTimer);
          _pillClickTimer = setTimeout(() => {
            state.selectedItemId = it.id;
            if (containerSource === "pop") state.pinnedItemId = it.id;
            else if (containerSource === "overview") state.pinnedItemId = null;
            state.inlineChipEdit = null;
            state.inlineBlankEdit = { itemId: it.id, sub: String(sub), blank: String(k), source: containerSource };
            refreshOverviewPanel();
            draw();
          }, 185);
        };
        pill.ondblclick = (e) => {
          e.stopPropagation();
          clearTimeout(_pillClickTimer);
          enterSubboxReOcr(it, [{ sub: String(sub), blank: String(k) }]);
        };
      }
      return pill;
    };

    rowsArr.forEach((rowUnits) => {
      const rowEl = document.createElement("div");
      const rowGrade = gradingOn ? summarizeRowGrade(rowUnits, blankGrades) : { total: 0, state: "none" };
      rowEl.className = "ans-row" + (rowGrade.total > 0 ? ` row-grade-${rowGrade.state}` : "");
      let curSub = null;
      let curSeg = null;
      rowUnits.forEach((u) => {
        if (!curSeg || curSub !== u.sub) {
          curSub = u.sub;
          curSeg = document.createElement("span");
          curSeg.className = "sub-seg";
          if (u.sub !== "无小题号" && !shownSubLbls.has(u.sub)) {
            shownSubLbls.add(u.sub);
            const lbl = document.createElement("span");
            lbl.className = "sub-lbl";
            lbl.textContent = `(${u.sub})`;
            curSeg.appendChild(lbl);
          }
          rowEl.appendChild(curSeg);
        }
        curSeg.appendChild(buildUnitNode(u));
      });
      if (gradingOn && rowGrade.total >= 2) {
        const rc = document.createElement("span");
        rc.className = `row-grade-chip ${rowGrade.state}`;
        rc.textContent = `${rowGrade.correct}/${rowGrade.total}`;
        rc.title = `本行 ${rowGrade.correct} 空对 · ${rowGrade.wrong} 空错` + (rowGrade.pending ? ` · ${rowGrade.pending} 待核` : "");
        rowEl.appendChild(rc);
      }
      el.appendChild(rowEl);
    });
    return;
  }
  const hasManualEdit = Boolean(
    (state.itemEdits[it.id] && state.itemEdits[it.id].correction !== undefined) ||
    (((state.feedback.items || {})[it.id] || {}).correction)
  );
  if (!hasManualEdit) {
    if (it.status === "等待视觉转录" || it.status === "等待豆包") {
      const pill = document.createElement("span");
      pill.className = "blank-pill pending";
      pill.innerHTML = `${uiIcon("loader", "ui-ico-xs ui-ico-spin")}<span>正在识别中…</span>`;
      el.appendChild(pill);
      return;
    }
    if (it.status === "调用失败" || it.status === "结构异常" || it.error) {
      const pill = document.createElement("span");
      pill.className = "blank-pill failed";
      const reason = it.error || (it.issues && it.issues[0]) || it.status || "识别失败";
      pill.innerHTML = `${uiIcon("alert", "ui-ico-xs")}<span>${escHtml(reason)}</span>`;
      pill.title = "双击直接进入聚焦局部重识别";
      pill.ondblclick = (e) => { e.stopPropagation(); enterSubboxReOcr(it, [{ sub: "无小题号", blank: "1" }]); };
      el.appendChild(pill);
      return;
    }
  }
  const lines = String(getFillDisplayText(it) || "").split("\n").map(s => s.trim()).filter(Boolean);
  if (!lines.length) {
    const pill = document.createElement("span");
    pill.className = "blank-pill unanswered";
    pill.textContent = "未作答";
    pill.onmousedown = (e) => {
      if (e.button === 0 && !spaceDown) {
        e.stopPropagation();
        if (containerSource === "pop") state.pinnedItemId = it.id;
        state.selectedItemId = it.id;
      }
    };
    pill.onclick = (e) => {
      e.stopPropagation();
      if (containerSource === "pop") state.pinnedItemId = it.id;
      else if (containerSource === "overview") state.pinnedItemId = null;
      state.selectedItemId = it.id;
      state.inlineBlankEdit = { itemId: it.id, sub: "无小题号", blank: "1", source: containerSource };
      refreshOverviewPanel();
      draw();
    };
    pill.ondblclick = (e) => { e.stopPropagation(); enterSubboxReOcr(it, [{ sub: "无小题号", blank: "1" }]); };
    el.appendChild(pill);
    return;
  }
  lines.forEach((line, li) => {
    const seg = document.createElement("span");
    seg.className = "sub-seg";
    const pill = document.createElement("span");
    pill.className = "blank-pill";
    appendLatexText(pill, line);
    pill.onmousedown = (e) => {
      if (e.button === 0 && !spaceDown) {
        e.stopPropagation();
        if (containerSource === "pop") state.pinnedItemId = it.id;
        state.selectedItemId = it.id;
      }
    };
    pill.onclick = (e) => {
      e.stopPropagation();
      if (containerSource === "pop") state.pinnedItemId = it.id;
      else if (containerSource === "overview") state.pinnedItemId = null;
      state.selectedItemId = it.id;
      state.inlineBlankEdit = { itemId: it.id, sub: "无小题号", blank: String(li + 1), source: containerSource };
      refreshOverviewPanel();
      draw();
    };
    pill.ondblclick = (e) => { e.stopPropagation(); enterSubboxReOcr(it, [{ sub: "无小题号", blank: String(li + 1) }]); };
    seg.appendChild(pill);
    el.appendChild(seg);
  });
}
