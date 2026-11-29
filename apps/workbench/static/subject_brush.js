'use strict';
/* ==================== 涂黑集风格：试卷学科画刷分类器（仅模型迭代模式） ==================== */

const SUBJECT_PALETTE = {
  '物理': { c: '#2b6cb0', soft: '#ebf3fc', bd: '#b6d0ee', ring: 'rgba(43,108,176,.24)' },
  '数学': { c: '#1e7a76', soft: '#eaf5f4', bd: '#aed9d5', ring: 'rgba(30,122,118,.24)' },
  '化学': { c: '#6d4c9f', soft: '#f3eefb', bd: '#d2c2ec', ring: 'rgba(109,76,159,.24)' },
  '生物': { c: '#2f7d4d', soft: '#ecf7f0', bd: '#b5dec3', ring: 'rgba(47,125,77,.24)' },
  '地理': { c: '#a66321', soft: '#fdf3e7', bd: '#ebd0ad', ring: 'rgba(166,99,33,.24)' },
  '英语': { c: '#36558f', soft: '#edf1f9', bd: '#becbe6', ring: 'rgba(54,85,143,.24)' },
  '语文': { c: '#9e4244', soft: '#fbeded', bd: '#e8bcbc', ring: 'rgba(158,66,68,.24)' },
  '政治': { c: '#8c4f6e', soft: '#faeff5', bd: '#e2bfd2', ring: 'rgba(140,79,110,.24)' },
  '历史': { c: '#7c5e3c', soft: '#f6f1ea', bd: '#d9c8b4', ring: 'rgba(124,94,60,.24)' },
  '其他': { c: '#526073', soft: '#f1f4f8', bd: '#cbd5e1', ring: 'rgba(82,96,115,.22)' },
};

let AVAILABLE_SUBJECTS = ['物理', '数学', '化学', '生物', '地理', '英语', '语文', '政治', '历史', '其他'];
let SUBJECT_TRAY_OPEN = false;
let BRUSH_ACTIVE_SUBJECT = '物理';
let BRUSH_ARMED = false;

function getSubjectTheme(subj) {
  return SUBJECT_PALETTE[subj] || SUBJECT_PALETTE['其他'];
}

function todayYmdStamp() {
  const d = new Date();
  const p = n => String(n).padStart(2, '0');
  return `${d.getFullYear()}${p(d.getMonth() + 1)}${p(d.getDate())}`;
}

function computePremappedName(item, index) {
  const s = String((item && item.subject) || SELECTED_SUBJECT || '物理').trim() || '物理';
  return `${todayYmdStamp()}_${s}_${String(index + 1).padStart(4, '0')}.jpg`;
}

function getStagedSubjectSummary() {
  const items = typeof STAGED_PAPER_ITEMS !== 'undefined' ? STAGED_PAPER_ITEMS : [];
  const counts = {};
  for (const it of items) {
    const s = it.subject || SELECTED_SUBJECT || '物理';
    counts[s] = (counts[s] || 0) + 1;
  }
  return counts;
}

function updateSubjectEntryUI() {
  const lbl = $('subjectEntryLabel');
  const cntEl = $('subjectEntryCounts');
  const hint = $('subjectExpandHint');
  const items = typeof STAGED_PAPER_ITEMS !== 'undefined' ? STAGED_PAPER_ITEMS : [];
  const counts = getStagedSubjectSummary();
  const keys = Object.keys(counts);

  if (lbl) {
    if (!items.length) {
      lbl.textContent = `学科归类：默认全部${SELECTED_SUBJECT || '物理'}`;
    } else if (keys.length === 1) {
      lbl.textContent = `学科归类：全部 ${keys[0]}（${items.length} 张）`;
    } else {
      lbl.textContent = `学科归类：已分 ${keys.length} 科`;
    }
  }
  if (cntEl) {
    if (items.length && keys.length > 1) {
      cntEl.textContent = keys.map(k => `${k} ${counts[k]}`).join(' · ');
      cntEl.classList.remove('hidden');
    } else {
      cntEl.classList.add('hidden');
    }
  }
  if (hint) {
    hint.textContent = items.length
      ? '点击任意学科弹出滑动分科画刷器（Space 开关画刷，滑过即打标）'
      : '先设默认学科；拖入试卷后再点击任意学科可打开画刷逐张分科';
  }
}

function renderSubjects(list) {
  const subjects = (list && list.length) ? list : AVAILABLE_SUBJECTS;
  AVAILABLE_SUBJECTS = subjects.slice();
  if (!SELECTED_SUBJECT || !subjects.includes(SELECTED_SUBJECT)) {
    SELECTED_SUBJECT = subjects.includes('物理') ? '物理' : subjects[0];
  }
  const host = $('subjectPills');
  if (host) {
    host.innerHTML = subjects.map(s => {
      const th = getSubjectTheme(s);
      const isAct = s === SELECTED_SUBJECT;
      return `<button type="button" class="subj-chip ${isAct ? 'active' : ''}" data-subj="${esc(s)}" style="--sc:${th.c};--sc-soft:${th.soft};--sc-bd:${th.bd}">
        <i class="subj-dot"></i><span>${esc(s)}</span>
      </button>`;
    }).join('');
    host.querySelectorAll('.subj-chip').forEach(btn => {
      btn.onclick = () => {
        const subj = btn.dataset.subj || '物理';
        SELECTED_SUBJECT = subj;
        localStorage.setItem('wbLastSubject', SELECTED_SUBJECT);
        renderSubjects(subjects);
        const items = typeof STAGED_PAPER_ITEMS !== 'undefined' ? STAGED_PAPER_ITEMS : [];
        if (items.length > 0) {
          openSubjectBrushDialog(subj);
        } else {
          updateSubjectEntryUI();
          showBanner('gui', `默认学科已设为「${subj}」；拖入试卷后再点击学科即可打开滑动分科画刷器`, 3600);
        }
      };
    });
  }
  updateSubjectEntryUI();
}

function setBrushArmed(armed) {
  BRUSH_ARMED = Boolean(armed);
  const pill = $('btnBrushToggle');
  const txt = $('brushStateText');
  const grid = $('brushPaperGrid');
  const th = getSubjectTheme(BRUSH_ACTIVE_SUBJECT);
  if (pill) {
    pill.classList.toggle('is-armed', BRUSH_ARMED);
    pill.style.setProperty('--brush-color', th.c);
    pill.style.setProperty('--brush-ring', th.ring);
  }
  if (txt) {
    txt.textContent = BRUSH_ARMED
      ? `画刷工作中 · 滑过即标「${BRUSH_ACTIVE_SUBJECT}」（按 Space 暂停）`
      : `画刷待命 · 按 Space 开启「${BRUSH_ACTIVE_SUBJECT}」滑动标记`;
  }
  if (grid) grid.classList.toggle('is-armed', BRUSH_ARMED);
}

function renderBrushCounts() {
  const bar = $('brushCountsBar');
  if (!bar) return;
  const counts = getStagedSubjectSummary();
  const entries = Object.entries(counts).sort((a, b) => b[1] - a[1]);
  bar.innerHTML = entries.map(([subj, n]) => {
    const th = getSubjectTheme(subj);
    return `<span class="brush-cnt-tag" style="--sc:${th.c};--sc-soft:${th.soft};--sc-bd:${th.bd}">${esc(subj)} ${n}</span>`;
  }).join('');
}

function renderBrushPalette() {
  const bar = $('brushPaletteBar');
  if (!bar) return;
  bar.innerHTML = AVAILABLE_SUBJECTS.map((s, idx) => {
    const th = getSubjectTheme(s);
    const hk = idx < 9 ? String(idx + 1) : (idx === 9 ? '0' : '');
    const active = s === BRUSH_ACTIVE_SUBJECT;
    return `<button type="button" class="subj-chip ${active ? 'active' : ''}" data-brush-subj="${esc(s)}" style="--sc:${th.c};--sc-soft:${th.soft};--sc-bd:${th.bd}">
      ${hk ? `<span class="brush-hotkey">${hk}</span>` : '<i class="subj-dot"></i>'}
      <span>${esc(s)}</span>
    </button>`;
  }).join('');
  bar.querySelectorAll('.subj-chip').forEach(btn => {
    btn.onclick = () => {
      BRUSH_ACTIVE_SUBJECT = btn.dataset.brushSubj || '物理';
      renderBrushPalette();
      setBrushArmed(BRUSH_ARMED);
    };
  });
}

function applySubjectToCard(idx, subj, cardEl) {
  const items = typeof STAGED_PAPER_ITEMS !== 'undefined' ? STAGED_PAPER_ITEMS : [];
  const item = items[idx];
  if (!item || item.subject === subj) return;
  item.subject = subj;
  const th = getSubjectTheme(subj);
  if (cardEl) {
    cardEl.style.setProperty('--sc', th.c);
    cardEl.style.setProperty('--sc-soft', th.soft);
    cardEl.style.setProperty('--sc-bd', th.bd);
    const badge = cardEl.querySelector('.brush-card-badge');
    if (badge) badge.textContent = subj;
    const mapped = cardEl.querySelector('.brush-card-mapped');
    if (mapped) mapped.textContent = computePremappedName(item, idx);
    cardEl.classList.remove('just-painted');
    void cardEl.offsetWidth;
    cardEl.classList.add('just-painted');
  }
  renderBrushCounts();
  updateSubjectEntryUI();
  if (typeof renderPaperCapsules === 'function') renderPaperCapsules({ animateNew: false });
}

function renderBrushGrid() {
  const grid = $('brushPaperGrid');
  if (!grid) return;
  const items = typeof STAGED_PAPER_ITEMS !== 'undefined' ? STAGED_PAPER_ITEMS : [];
  grid.innerHTML = items.map((item, idx) => {
    const subj = item.subject || SELECTED_SUBJECT || '物理';
    const th = getSubjectTheme(subj);
    const thumbUrl = `/api/ingest/thumb?path=${encodeURIComponent(item.path)}&w=260`;
    const mapped = computePremappedName(item, idx);
    return `<div class="brush-card" data-bidx="${idx}" style="--sc:${th.c};--sc-soft:${th.soft};--sc-bd:${th.bd}" title="${esc(item.name)} → ${esc(mapped)}">
      <div class="brush-card-thumb-wrap">
        <img class="brush-card-thumb" src="${thumbUrl}" loading="lazy" alt="${esc(item.name)}">
        <span class="brush-card-idx">#${idx + 1}</span>
        <span class="brush-card-badge">${esc(subj)}</span>
      </div>
      <div class="brush-card-foot">
        <div class="brush-card-mapped">${esc(mapped)}</div>
        <div class="brush-card-orig">${esc(item.name)}</div>
      </div>
    </div>`;
  }).join('');

  grid.querySelectorAll('.brush-card').forEach(card => {
    const idx = Number(card.dataset.bidx);
    card.addEventListener('pointerenter', () => {
      if (BRUSH_ARMED) applySubjectToCard(idx, BRUSH_ACTIVE_SUBJECT, card);
    });
    card.addEventListener('click', () => {
      if (BRUSH_ARMED) {
        applySubjectToCard(idx, BRUSH_ACTIVE_SUBJECT, card);
      } else {
        const item = STAGED_PAPER_ITEMS[idx];
        if (item && typeof openLocalFileWithOS === 'function') openLocalFileWithOS(item.path);
      }
    });
  });
}

function openSubjectBrushDialog(initialSubj) {
  const dlg = $('subjectBrushDialog');
  if (!dlg) return;
  BRUSH_ACTIVE_SUBJECT = initialSubj || SELECTED_SUBJECT || '物理';
  renderBrushPalette();
  renderBrushCounts();
  renderBrushGrid();
  setBrushArmed(false); // 默认待命防误涂，按 Space / W 或点顶部开关即可开启滑动标记
  if (!dlg.open) dlg.showModal();
  if ($('btnBrushDone')) $('btnBrushDone').blur();
}

function closeSubjectBrushDialog() {
  const dlg = $('subjectBrushDialog');
  setBrushArmed(false);
  if (dlg && dlg.open) dlg.close();
  updateSubjectEntryUI();
  if (typeof renderPaperCapsules === 'function') renderPaperCapsules({ animateNew: false });
}

if ($('btnSubjectEntry')) {
  $('btnSubjectEntry').onclick = () => {
    SUBJECT_TRAY_OPEN = !SUBJECT_TRAY_OPEN;
    $('btnSubjectEntry').setAttribute('aria-expanded', SUBJECT_TRAY_OPEN ? 'true' : 'false');
    $('subjectExpandTray')?.classList.toggle('hidden', !SUBJECT_TRAY_OPEN);
  };
}
if ($('btnBrushToggle')) $('btnBrushToggle').onclick = () => setBrushArmed(!BRUSH_ARMED);
if ($('btnBrushDone')) $('btnBrushDone').onclick = closeSubjectBrushDialog;
if ($('btnBrushApplyAll')) {
  $('btnBrushApplyAll').onclick = () => {
    const items = typeof STAGED_PAPER_ITEMS !== 'undefined' ? STAGED_PAPER_ITEMS : [];
    const cards = $('brushPaperGrid')?.querySelectorAll('.brush-card') || [];
    items.forEach((_, idx) => applySubjectToCard(idx, BRUSH_ACTIVE_SUBJECT, cards[idx]));
    showBanner('gui', `已将全部 ${items.length} 张试卷标记为「${BRUSH_ACTIVE_SUBJECT}」`, 2600);
  };
}
if ($('subjectBrushDialog')) {
  $('subjectBrushDialog').addEventListener('close', () => {
    setBrushArmed(false);
    updateSubjectEntryUI();
    if (typeof renderPaperCapsules === 'function') renderPaperCapsules({ animateNew: false });
  });
}

document.addEventListener('keydown', e => {
  const dlg = $('subjectBrushDialog');
  if (!dlg || !dlg.open) return;
  if (e.code === 'Space' || e.key === 'w' || e.key === 'W') {
    e.preventDefault();
    setBrushArmed(!BRUSH_ARMED);
    return;
  }
  if (/^[0-9]$/.test(e.key)) {
    const idx = e.key === '0' ? 9 : Number(e.key) - 1;
    if (idx >= 0 && idx < AVAILABLE_SUBJECTS.length) {
      e.preventDefault();
      BRUSH_ACTIVE_SUBJECT = AVAILABLE_SUBJECTS[idx];
      renderBrushPalette();
      setBrushArmed(BRUSH_ARMED);
    }
  }
});
