'use strict';
/* 试卷拖入/扫描/独立胶囊与唯一主 CTA（从 ingest_drop.js 拆分） */
/* ==================== 双贴入区（拖放文件夹 + 独立胶囊 + 流式答案 tok/s + 庆祝动效） ==================== */
let STAGED_PAPER_ITEMS = []; // [{ id, path, name, rel_path, size_bytes, subject, origin_folder, is_staged_copy }]
let PAPER_STAGE_SESSION_ID = '';
let PAPER_PRIMARY_SOURCE = '';
let PAPER_NEXT_ID = 1;

let STAGED_ANSWER = null; // null | { kind: 'streaming' | 'ready', source_path, source_name, schema, summary, tok_per_sec, tokens, elapsed_s, thumbUrl }
let ANSWER_STREAM_ABORT = null;

function fmtFileSize(bytes) {
  const n = Number(bytes || 0);
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1024 / 1024).toFixed(2)} MB`;
}

function isImageFilename(name) {
  return /\.(jpg|jpeg|png|bmp|webp)$/i.test(String(name || ''));
}

async function openLocalFileWithOS(filePath) {
  const p = String(filePath || '').trim();
  if (!p) return;
  try {
    if (window.pywebview?.api?.open_path) {
      const res = await window.pywebview.api.open_path(p);
      if (res && res.ok === false) throw new Error(res.error || '打开失败');
      return;
    }
    await api('/api/system/open-path', { method: 'POST', body: JSON.stringify({ path: p }) });
  } catch (err) {
    showBanner('gui', '系统默认打开失败：' + err.message, 4200);
  }
}

function spawnCelebrateBurst(hostEl) {
  if (!hostEl) return;
  hostEl.innerHTML = '';
  const isIter = typeof WORK_MODE === 'string' && WORK_MODE === 'iteration';
  const c1 = isIter ? '#2b6cb0' : '#b8531b';
  const c2 = isIter ? '#1e7a76' : '#d97706';
  const c3 = isIter ? '#2f7d4d' : '#4a7852';
  const c4 = isIter ? '#6d4c9f' : '#e07a24';
  const pieces = [
    { ico: 'sparkles', x1: -14, y1: -18, x2: -54, y2: -62, r1: '-18deg', r2: '-48deg', color: c1 },
    { ico: 'sparkles', x1: 10,  y1: -22, x2: 34,  y2: -64, r1: '15deg',  r2: '52deg',  color: c2 },
    { ico: 'check',    x1: -28, y1: -8,  x2: -82, y2: -36, r1: '-25deg', r2: '-62deg', color: c3 },
    { ico: 'check',    x1: -2,  y1: -26, x2: -10, y2: -70, r1: '0deg',   r2: '14deg',  color: c3 },
    { ico: 'sparkles', x1: 18,  y1: -10, x2: 52,  y2: -32, r1: '20deg',  r2: '58deg',  color: c4 },
    { ico: 'zap',      x1: -20, y1: 6,   x2: -64, y2: 16,  r1: '-10deg', r2: '-38deg', color: c2 },
    { ico: 'sparkles', x1: 24,  y1: 4,   x2: 64,  y2: 8,   r1: '12deg',  r2: '44deg',  color: c1 },
  ];
  pieces.forEach((p, idx) => {
    const sp = document.createElement('span');
    sp.className = 'celebrate-bit';
    sp.innerHTML = uiIcon(p.ico, 'ui-ico');
    sp.style.right = '22px';
    sp.style.top = '18px';
    sp.style.color = p.color;
    sp.style.setProperty('--tx1', p.x1 + 'px');
    sp.style.setProperty('--ty1', p.y1 + 'px');
    sp.style.setProperty('--tx2', p.x2 + 'px');
    sp.style.setProperty('--ty2', p.y2 + 'px');
    sp.style.setProperty('--rot1', p.r1);
    sp.style.setProperty('--rot2', p.r2);
    sp.style.animationDelay = (idx * 22) + 'ms';
    hostEl.appendChild(sp);
  });
  clearTimeout(hostEl._ct);
  hostEl._ct = setTimeout(() => { hostEl.innerHTML = ''; }, 1040);
}

function triggerDropConfirmFX(cardEl, celebrateEl, tagEl, tagText) {
  if (!cardEl) return;
  if (tagEl && tagText) tagEl.textContent = tagText;
  cardEl.classList.remove('confirm-pop', 'is-confirmed');
  void cardEl.offsetWidth;
  cardEl.classList.add('is-confirmed', 'confirm-pop');
  spawnCelebrateBurst(celebrateEl);
  clearTimeout(cardEl._pt);
  cardEl._pt = setTimeout(() => cardEl.classList.remove('confirm-pop'), 620);
}

/* ==================== 2 秒临时居中地址闪现条（悬停暂停 + 一键复制） ==================== */
function flashPathToast(pillId, textId, copyBtnId, displayPath, copyValue) {
  const pill = $(pillId);
  const txt = $(textId);
  const btn = $(copyBtnId);
  if (!pill || !txt || !displayPath) return;
  const rawCopy = copyValue || displayPath;
  txt.textContent = displayPath;
  txt.title = rawCopy;
  pill.classList.remove('hidden', 'is-fading');
  if (btn) {
    btn.textContent = '复制';
    btn.onclick = async e => {
      e.stopPropagation();
      try {
        await navigator.clipboard.writeText(rawCopy);
        btn.textContent = '已复制';
        setTimeout(() => { btn.textContent = '复制'; }, 1200);
      } catch (_) {
        prompt('请复制路径：', rawCopy);
      }
    };
  }
  const scheduleHide = (ms = 2000) => {
    clearTimeout(pill._hideT);
    clearTimeout(pill._rmT);
    pill._hideT = setTimeout(() => {
      pill.classList.add('is-fading');
      pill._rmT = setTimeout(() => {
        pill.classList.add('hidden');
        pill.classList.remove('is-fading');
      }, 320);
    }, ms);
  };
  pill.onmouseenter = () => {
    clearTimeout(pill._hideT);
    clearTimeout(pill._rmT);
    pill.classList.remove('is-fading');
  };
  pill.onmouseleave = () => scheduleHide(1100);
  scheduleHide(2000);
}

function updateIngestReadyHint() {
  const hint = $('ingestReadyHint');
  const cta = $('btnIngestAndRun');
  const pOk = STAGED_PAPER_ITEMS.length > 0;
  const aReady = STAGED_ANSWER?.kind === 'ready';
  const aStreaming = STAGED_ANSWER?.kind === 'streaming';
  const isIter = WORK_MODE === 'iteration';
  if (cta) {
    const wasReady = cta.dataset.ready === '1';
    cta.dataset.ready = pOk ? '1' : '0';
    if (pOk && !wasReady) {
      cta.classList.remove('ready-pop');
      void cta.offsetWidth;
      cta.classList.add('ready-pop');
    }
  }
  if (!hint) return;
  if (pOk && aStreaming) hint.textContent = `已放入 ${STAGED_PAPER_ITEMS.length} 张试卷 · 右侧答案正在流式整理中...`;
  else if (pOk && aReady) hint.textContent = isIter
    ? `${STAGED_PAPER_ITEMS.length} 张试卷（已预映射）与标准答案都已就位，点击上方「导入」即可开始`
    : `${STAGED_PAPER_ITEMS.length} 张试卷与标准答案都已就位，点击上方「开始改试卷」即可一键开改`;
  else if (pOk) hint.textContent = isIter
    ? `${STAGED_PAPER_ITEMS.length} 张试卷已就位（可展开下方学科画刷分科，或直接点击「导入」）`
    : `${STAGED_PAPER_ITEMS.length} 张试卷已就位（答案可留空，也可现在拖入）`;
  else hint.textContent = isIter
    ? '拖入试卷文件夹或照片后即可一键导入并预识别'
    : '拖入试卷文件夹或照片后即可一键开改';
}

function showPaperError(msg) {
  const el = $('paperErrorTip');
  if (!el) return;
  el.textContent = msg || '';
  el.classList.toggle('hidden', !msg);
}

function showAnswerError(msg) {
  const el = $('answerErrorTip');
  if (!el) return;
  el.textContent = msg || '';
  el.classList.toggle('hidden', !msg);
}

/* ==================== 左侧试卷卡片：画布 / 居中路径 / 文件夹扫描动效 / 独立胶囊 ==================== */
function togglePaperPathOverlay(show) {
  const ov = $('paperPathOverlay');
  if (!ov) return;
  ov.classList.toggle('hidden', !show);
  if (show) {
    const inp = $('inputSourceDir');
    if (inp) setTimeout(() => { inp.focus(); inp.select(); }, 30);
  }
}

function setPaperScanOverlay(visible, text = '', pct = 20) {
  const ov = $('paperScanOverlay');
  if (!ov) return;
  ov.classList.toggle('hidden', !visible);
  if (text && $('paperScanText')) $('paperScanText').textContent = text;
  if ($('paperScanBar')) $('paperScanBar').style.width = `${Math.max(8, Math.min(100, pct))}%`;
}

function renderPaperCapsules(opts = {}) {
  const animateNew = opts.animateNew !== false;
  const items = STAGED_PAPER_ITEMS;
  const hasAny = items.length > 0;
  const isIter = WORK_MODE === 'iteration';

  $('paperDropHero')?.classList.toggle('hidden', hasAny);
  $('paperCapsuleWrap')?.classList.toggle('hidden', !hasAny);
  if ($('paperModeFootNote')) {
    $('paperModeFootNote').textContent = isIter
      ? '迭代模式：导入后按预映射归档并保留训练中间态'
      : '改卷模式：零拷贝读原图 · 内存暂存';
  }

  if (!hasAny) {
    $('dropZonePaper')?.classList.remove('is-confirmed', 'confirm-pop');
    if (typeof updateSubjectEntryUI === 'function') updateSubjectEntryUI();
    updateIngestReadyHint();
    return;
  }

  if ($('paperCapsuleCount')) $('paperCapsuleCount').textContent = `共 ${items.length} 张`;
  if ($('paperCapsuleModeTag')) {
    $('paperCapsuleModeTag').textContent = isIter
      ? '迭代预映射名（导入前不动原图）'
      : '改卷原始文件名（不复制原图）';
  }
  if ($('paperConfirmTag')) $('paperConfirmTag').textContent = `已就绪 ${items.length} 张`;
  $('dropZonePaper')?.classList.add('is-confirmed');

  const listEl = $('paperCapsuleList');
  if (listEl) {
    listEl.innerHTML = items.map((item, idx) => {
      const subj = item.subject || SELECTED_SUBJECT || '物理';
      const th = typeof getSubjectTheme === 'function' ? getSubjectTheme(subj) : { c: '#2b6cb0' };
      const label = isIter && typeof computePremappedName === 'function'
        ? computePremappedName(item, idx)
        : item.name;
      const tip = isIter
        ? `原文件：${item.name}\n预映射：${label}\n学科：${subj}\n点击用系统默认软件打开原图`
        : `${item.path}\n点击用系统默认软件打开`;
      const animStyle = animateNew ? `--ci:${idx};` : 'animation:none;';
      const dotHtml = isIter ? `<i class="paper-capsule-dot" style="--cap-dot:${th.c}"></i>` : '';
      return `<div class="paper-capsule" data-pid="${esc(item.id)}" style="${animStyle}" title="${esc(tip)}">
        ${dotHtml}
        <span class="paper-capsule-name">${esc(label)}</span>
        <button type="button" class="paper-capsule-x" data-rm="${esc(item.id)}" title="移除此张">×</button>
      </div>`;
    }).join('');

    listEl.querySelectorAll('.paper-capsule').forEach(el => {
      const pid = el.dataset.pid;
      el.onclick = e => {
        if (e.target && e.target.closest('.paper-capsule-x')) return;
        const found = STAGED_PAPER_ITEMS.find(x => x.id === pid);
        if (found) openLocalFileWithOS(found.path);
      };
    });
    listEl.querySelectorAll('.paper-capsule-x').forEach(btn => {
      btn.onclick = e => {
        e.stopPropagation();
        const pid = btn.dataset.rm;
        STAGED_PAPER_ITEMS = STAGED_PAPER_ITEMS.filter(x => x.id !== pid);
        renderPaperCapsules({ animateNew: false });
      };
    });
  }
  if (typeof updateSubjectEntryUI === 'function') updateSubjectEntryUI();
  updateIngestReadyHint();
}

function clearStagedPaper(clearInput = true) {
  STAGED_PAPER_ITEMS = [];
  PAPER_PRIMARY_SOURCE = '';
  if (clearInput && $('inputSourceDir')) $('inputSourceDir').value = '';
  togglePaperPathOverlay(false);
  showPaperError('');
  renderPaperCapsules({ animateNew: false });
}

function appendStagedPaperEntries(entries, originFolder = '', isStagedCopy = false) {
  const existingPaths = new Set(STAGED_PAPER_ITEMS.map(x => x.path));
  const defSubj = SELECTED_SUBJECT || '物理';
  let added = 0;
  for (const ent of entries) {
    if (!ent || !ent.path || existingPaths.has(ent.path)) continue;
    existingPaths.add(ent.path);
    STAGED_PAPER_ITEMS.push({
      id: `p_${PAPER_NEXT_ID++}`,
      path: ent.path,
      name: ent.name || ent.path.split(/[\\/]/).pop() || '试卷.jpg',
      rel_path: ent.rel_path || ent.name || '',
      size_bytes: Number(ent.size_bytes || 0),
      subject: defSubj,
      origin_folder: originFolder || '',
      is_staged_copy: Boolean(isStagedCopy),
    });
    added++;
  }
  if (originFolder && !PAPER_PRIMARY_SOURCE) PAPER_PRIMARY_SOURCE = originFolder;
  return added;
}

async function addPaperByLocalPath(rawPath, opts = {}) {
  const cleaned = String(rawPath || '').trim();
  if (!cleaned) return 0;
  showPaperError('');
  const showLongScan = opts.forceLongScan === true;
  const t0 = performance.now();
  if (showLongScan) setPaperScanOverlay(true, '正在读取文件夹与试卷列表...', 24);
  try {
    const info = await api('/api/ingest/inspect-path', { method: 'POST', body: JSON.stringify({ path: cleaned }) });
    if (!info.ok) throw new Error(info.error || '无法读取路径');
    const files = Array.isArray(info.files) && info.files.length
      ? info.files
      : [{ path: info.path, name: info.name, rel_path: info.name, size_bytes: info.size_bytes || 0 }];

    // 若是文件夹（或多张图片），给用户一段从容舒展的扫描整理动效
    const isFolder = info.kind === 'folder' || files.length > 2;
    if (isFolder) {
      setPaperScanOverlay(true, `发现文件夹「${info.name}」· 共 ${files.length} 张试卷`, 68);
      const elapsed = performance.now() - t0;
      const targetMs = Math.min(1150, Math.max(680, 420 + files.length * 6));
      if (elapsed < targetMs) await new Promise(r => setTimeout(r, targetMs - elapsed));
      setPaperScanOverlay(true, `正在生成 ${files.length} 个独立试卷胶囊...`, 100);
      await new Promise(r => setTimeout(r, 150));
    }
    setPaperScanOverlay(false);
    togglePaperPathOverlay(false);

    const originFolder = info.kind === 'folder' ? info.path : '';
    const added = appendStagedPaperEntries(files, originFolder, false);
    renderPaperCapsules({ animateNew: true });

    // 居中显示 2 秒路径条，方便用户核对或一键复制
    flashPathToast('paperPathToast', 'paperPathToastText', 'btnCopyPaperPathToast', info.path, info.path);
    triggerDropConfirmFX(
      $('dropZonePaper'),
      $('paperCelebrate'),
      $('paperConfirmTag'),
      `已就绪 ${STAGED_PAPER_ITEMS.length} 张`
    );
    return added;
  } catch (err) {
    setPaperScanOverlay(false);
    showPaperError(err.message);
    return 0;
  }
}

/* 浏览器 HTML5 递归读文件夹（兼容非 WebView2 的普通 Edge/Chrome 拖拽整个文件夹） */
function readDirectoryEntryRecursive(entry, prefix = '') {
  return new Promise(resolve => {
    if (!entry) { resolve([]); return; }
    if (entry.isFile) {
      entry.file(
        f => {
          if (f && (f.type.startsWith('image/') || isImageFilename(f.name))) {
            resolve([{ file: f, rel_path: prefix ? `${prefix}/${f.name}` : f.name }]);
          } else {
            resolve([]);
          }
        },
        () => resolve([])
      );
      return;
    }
    if (entry.isDirectory) {
      const reader = entry.createReader();
      const allEntries = [];
      const readBatch = () => {
        reader.readEntries(async batch => {
          if (!batch || !batch.length) {
            const out = [];
            const nextPrefix = prefix ? `${prefix}/${entry.name}` : entry.name;
            for (const sub of allEntries) {
              const items = await readDirectoryEntryRecursive(sub, nextPrefix);
              out.push(...items);
            }
            resolve(out);
            return;
          }
          allEntries.push(...batch);
          readBatch();
        }, () => resolve([]));
      };
      readBatch();
      return;
    }
    resolve([]);
  });
}

async function stageBrowserFileList(itemsWithRel, displayFolderLabel = '') {
  const valid = (itemsWithRel || []).filter(x => x && x.file && (x.file.type.startsWith('image/') || isImageFilename(x.file.name)));
  if (!valid.length) {
    showPaperError('未发现可识别的试卷图片（支持 jpg / png / bmp / webp）');
    return;
  }
  showPaperError('');
  togglePaperPathOverlay(false);
  const isFolderLike = Boolean(displayFolderLabel) || valid.length > 2;
  const t0 = performance.now();
  if (isFolderLike) {
    setPaperScanOverlay(true, `正在整理 ${displayFolderLabel || '拖入试卷'}（0 / ${valid.length} 张）...`, 12);
  }
  if (!PAPER_STAGE_SESSION_ID) {
    PAPER_STAGE_SESSION_ID = `web_${Date.now()}`;
  }
  const stagedResults = [];
  const CONC = 4;
  let done = 0;
  let nextIdx = 0;

  async function worker() {
    while (nextIdx < valid.length) {
      const i = nextIdx++;
      const { file, rel_path } = valid[i];
      const fname = file.name && file.name !== 'image.png' ? file.name : `剪贴板试卷_${i + 1}.png`;
      const rel = rel_path || fname;
      const qs = `?session_id=${encodeURIComponent(PAPER_STAGE_SESSION_ID)}&filename=${encodeURIComponent(fname)}&rel_path=${encodeURIComponent(rel)}`;
      const r = await fetch('/api/ingest/stage-files' + qs, {
        method: 'POST',
        headers: { 'Content-Type': file.type || 'application/octet-stream' },
        body: file,
      });
      const data = await r.json().catch(() => ({}));
      if (r.ok && data.ok && data.files?.[0]) {
        PAPER_STAGE_SESSION_ID = data.session_id || PAPER_STAGE_SESSION_ID;
        stagedResults[i] = data.files[0];
      }
      done++;
      if (isFolderLike) {
        const pct = Math.round(12 + (done / valid.length) * 82);
        setPaperScanOverlay(true, `正在整理 ${displayFolderLabel || '拖入试卷'}（${done} / ${valid.length} 张）...`, pct);
      }
    }
  }
  try {
    await Promise.all(Array.from({ length: Math.min(CONC, valid.length) }, () => worker()));
    if (isFolderLike) {
      const elapsed = performance.now() - t0;
      const minMs = Math.min(1100, Math.max(650, 420 + valid.length * 5));
      if (elapsed < minMs) await new Promise(r => setTimeout(r, minMs - elapsed));
      setPaperScanOverlay(true, `已整理完成，展开 ${valid.length} 个独立胶囊...`, 100);
      await new Promise(r => setTimeout(r, 120));
    }
    setPaperScanOverlay(false);
    const cleanEntries = stagedResults.filter(Boolean);
    if (!cleanEntries.length) throw new Error('暂存试卷图片失败，请重试');
    appendStagedPaperEntries(cleanEntries, displayFolderLabel, true);
    renderPaperCapsules({ animateNew: true });

    const toastLabel = displayFolderLabel
      ? `${displayFolderLabel}/（共 ${cleanEntries.length} 张）`
      : (cleanEntries.length === 1 ? cleanEntries[0].path : `已拖入 ${cleanEntries.length} 张试卷`);
    flashPathToast('paperPathToast', 'paperPathToastText', 'btnCopyPaperPathToast', toastLabel, cleanEntries[0]?.path || toastLabel);
    triggerDropConfirmFX(
      $('dropZonePaper'),
      $('paperCelebrate'),
      $('paperConfirmTag'),
      `已就绪 ${STAGED_PAPER_ITEMS.length} 张`
    );
  } catch (err) {
    setPaperScanOverlay(false);
    showPaperError(err.message);
  }
}

async function handlePickFolderClick() {
  const btn = $('btnPickFolder');
  if (btn) btn.disabled = true;
  try {
    // 1. 优先桌面壳 WebView2 原生目录选择框（始终置顶、秒弹、拿真路径）
    if (window.pywebview?.api?.pick_folder) {
      const res = await window.pywebview.api.pick_folder('');
      if (res?.path) {
        await addPaperByLocalPath(res.path, { forceLongScan: true });
      }
      return;
    }
    // 2. 否则调用本机后端现代 tkinter IFileOpenDialog（强制置顶）
    const res = await api('/api/pick-folder', { method: 'POST', body: '{}' });
    if (res.path) {
      await addPaperByLocalPath(res.path, { forceLongScan: true });
    } else if (res.timeout) {
      showBanner('gui', res.message || '系统目录框超时，已切回浏览器目录选择', 4000);
      $('paperFolderInput')?.click();
    }
  } catch (err) {
    // 3. 任何异常自动无缝降级到浏览器原生目录选择器（永不灰死不可用）
    showBanner('gui', '已改用浏览器内置目录选择器（' + err.message + '）', 3500);
    $('paperFolderInput')?.click();
  } finally {
    if (btn) btn.disabled = false;
  }
}


/* ==================== 桌面壳 WebView2 原生真路径拖拽回调 ==================== */
window.__onDesktopDrop = async (zone, paths) => {
  const list = Array.isArray(paths) ? paths.filter(Boolean) : [];
  if (!list.length) return;
  $('dropZonePaper')?.classList.remove('dragover');
  $('dropZoneAnswer')?.classList.remove('dragover');
  if (zone === 'paper') {
    for (const p of list) {
      await addPaperByLocalPath(p, { forceLongScan: list.length === 1 });
    }
    return;
  }
  if (zone === 'answer') {
    if (isAnswerLocked()) { triggerAnswerLockWarning(); return; }
    const p = list[0];
    flashPathToast('answerPathToast', 'answerPathToastText', 'btnCopyAnswerPathToast', p, p);
    await startAnswerStream({ source_path: p, filename: p.split(/[\\/]/).pop() || 'answer' });
  }
};

/* ==================== 事件绑定：左侧试卷区 ==================== */
if ($('btnPickFolder')) $('btnPickFolder').onclick = handlePickFolderClick;
if ($('btnAddMoreFolder')) $('btnAddMoreFolder').onclick = handlePickFolderClick;
if ($('btnPickPaperFiles')) $('btnPickPaperFiles').onclick = () => $('paperFilesInput')?.click();
if ($('btnAddMoreFiles')) $('btnAddMoreFiles').onclick = () => $('paperFilesInput')?.click();
if ($('btnTogglePaperPath')) $('btnTogglePaperPath').onclick = () => togglePaperPathOverlay(true);
if ($('btnAddMorePath')) $('btnAddMorePath').onclick = () => togglePaperPathOverlay(true);
if ($('btnClosePaperPath')) $('btnClosePaperPath').onclick = () => togglePaperPathOverlay(false);
if ($('btnConfirmPaperPath')) {
  $('btnConfirmPaperPath').onclick = () => {
    const raw = ($('inputSourceDir')?.value || '').trim();
    if (raw) addPaperByLocalPath(raw, { forceLongScan: true });
  };
}
if ($('inputSourceDir')) {
  $('inputSourceDir').addEventListener('keydown', e => {
    if (e.key === 'Enter') {
      e.preventDefault();
      const raw = ($('inputSourceDir')?.value || '').trim();
      if (raw) addPaperByLocalPath(raw, { forceLongScan: true });
    } else if (e.key === 'Escape') {
      togglePaperPathOverlay(false);
    }
  });
}
if ($('paperFilesInput')) {
  $('paperFilesInput').onchange = async e => {
    const files = Array.from(e.target.files || []);
    e.target.value = '';
    if (files.length) await stageBrowserFileList(files.map(f => ({ file: f, rel_path: f.name })), '');
  };
}
if ($('paperFolderInput')) {
  $('paperFolderInput').onchange = async e => {
    const files = Array.from(e.target.files || []);
    e.target.value = '';
    if (!files.length) return;
    const firstRel = files[0].webkitRelativePath || '';
    const folderLabel = firstRel.includes('/') ? firstRel.split('/')[0] : '已选文件夹';
    await stageBrowserFileList(files.map(f => ({ file: f, rel_path: f.webkitRelativePath || f.name })), folderLabel);
  };
}
if ($('btnClearPaper')) $('btnClearPaper').onclick = () => clearStagedPaper(true);

const _dzPaper = $('dropZonePaper');
if (_dzPaper) {
  _dzPaper.addEventListener('dragover', e => { e.preventDefault(); _dzPaper.classList.add('dragover'); });
  _dzPaper.addEventListener('dragleave', e => { if (!_dzPaper.contains(e.relatedTarget)) _dzPaper.classList.remove('dragover'); });
  _dzPaper.addEventListener('drop', async e => {
    e.preventDefault();
    _dzPaper.classList.remove('dragover');
    if (window.__IS_DESKTOP_SHELL__) return; // 由 WebView2 __onDesktopDrop 直拿真路径处理
    const dt = e.dataTransfer;
    if (!dt) return;
    const items = Array.from(dt.items || []);
    const entries = items.map(it => (typeof it.webkitGetAsEntry === 'function' ? it.webkitGetAsEntry() : null)).filter(Boolean);
    const hasDir = entries.some(en => en.isDirectory);
    if (entries.length && hasDir) {
      const folderNames = entries.filter(en => en.isDirectory).map(en => en.name);
      setPaperScanOverlay(true, `正在扫描文件夹「${folderNames[0] || '试卷'}」...`, 10);
      const collected = [];
      for (const en of entries) {
        const sub = await readDirectoryEntryRecursive(en, '');
        collected.push(...sub);
      }
      await stageBrowserFileList(collected, folderNames[0] || '拖入文件夹');
      return;
    }
    const files = Array.from(dt.files || []);
    if (files.length) {
      await stageBrowserFileList(files.map(f => ({ file: f, rel_path: f.name })), '');
    }
  });
}


/* ==================== 唯一主 CTA：改卷模式（零拷贝引用）vs 迭代模式（按预映射归档） ==================== */
async function doIngest(autoStart = true) {
  if (!STAGED_PAPER_ITEMS.length) {
    showPaperError('请先拖入试卷照片文件夹或单张试卷图');
    $('dropZonePaper')?.focus();
    return;
  }
  if (STAGED_ANSWER?.kind === 'streaming') {
    showBanner('gui', '右侧标准答案仍在流式整理中，请稍候几秒完成（或先取消答案）', 4000);
    return;
  }
  const isIter = WORK_MODE === 'iteration';
  const batch_name = isIter ? ($('inputBatchName')?.value.trim() || '') : '';
  const selected_files = STAGED_PAPER_ITEMS.map(x => x.path);
  const file_subjects = {};
  if (isIter) {
    for (const it of STAGED_PAPER_ITEMS) {
      file_subjects[it.path] = it.subject || SELECTED_SUBJECT || '物理';
    }
  }
  const staged_schema = STAGED_ANSWER?.kind === 'ready' ? STAGED_ANSWER.schema : null;
  const subject = isIter ? (SELECTED_SUBJECT || '物理') : '通用';

  $('btnIngestAndRun').disabled = true;
  $('ingestMsg').textContent = isIter
    ? `正在按预映射归档 ${selected_files.length} 张试卷...`
    : `正在建立轻量改卷索引（${selected_files.length} 张，不复制原图）...`;
  try {
    const res = await api('/api/ingest', {
      method: 'POST',
      body: JSON.stringify({
        source_dir: PAPER_PRIMARY_SOURCE || '',
        selected_files,
        file_subjects: isIter ? file_subjects : null,
        subject,
        batch_name,
        work_mode: WORK_MODE,
        copy_images: isIter,
        staged_schema,
      }),
    });
    $('ingestMsg').textContent = res.message;
    clearStagedPaper(true);
    clearStagedAnswer(true);
    await refreshOverview();
    if (autoStart) {
      await triggerRecognize();
    } else {
      setView('overview', { animate: true, originPt: clickOriginFromEvent(null, $('btnIngestAndRun')) });
    }
  } catch (err) {
    $('ingestMsg').textContent = '失败：' + err.message;
    alert(err.message);
  } finally {
    $('btnIngestAndRun').disabled = false;
  }
}
$('btnIngestAndRun').onclick = () => doIngest(true);

