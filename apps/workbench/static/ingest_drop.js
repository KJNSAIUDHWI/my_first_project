'use strict';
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

/* ==================== 右侧答案卡片：自动流式输出 JSON（实时 tok/s）+ 庆祝动效 + 单份锁 ==================== */
function isAnswerLocked() {
  return Boolean(STAGED_ANSWER && (STAGED_ANSWER.kind === 'streaming' || STAGED_ANSWER.kind === 'ready'));
}

function triggerAnswerLockWarning() {
  const card = $('dropZoneAnswer');
  if (card) {
    card.classList.remove('lock-shake');
    void card.offsetWidth;
    card.classList.add('lock-shake');
    setTimeout(() => card.classList.remove('lock-shake'), 420);
  }
  showAnswerError('当前已有一份答案，为防误覆盖，请先点击「移除答案」后再放入新答案');
}

function toggleAnswerPathOverlay(show) {
  if (show && isAnswerLocked()) {
    triggerAnswerLockWarning();
    return;
  }
  const ov = $('answerPathOverlay');
  if (!ov) return;
  ov.classList.toggle('hidden', !show);
  if (show && $('inputAnswerPaste')) setTimeout(() => $('inputAnswerPaste').focus(), 30);
}

function clearStagedAnswer(clearTextarea = true) {
  if (ANSWER_STREAM_ABORT) {
    try { ANSWER_STREAM_ABORT.abort(); } catch (_) {}
    ANSWER_STREAM_ABORT = null;
  }
  STAGED_ANSWER = null;
  if (clearTextarea && $('inputAnswerPaste')) $('inputAnswerPaste').value = '';
  toggleAnswerPathOverlay(false);
  $('answerDropHero')?.classList.remove('hidden');
  $('answerStreamBox')?.classList.add('hidden');
  $('answerSummaryBox')?.classList.add('hidden');
  $('answerThumbImg')?.classList.add('hidden');
  $('dropZoneAnswer')?.classList.remove('is-confirmed', 'confirm-pop');
  showAnswerError('');
  updateIngestReadyHint();
}

function renderStagedAnswerReady() {
  if (!STAGED_ANSWER || STAGED_ANSWER.kind !== 'ready') return;
  const s = STAGED_ANSWER.summary || {};
  $('answerDropHero')?.classList.add('hidden');
  $('answerStreamBox')?.classList.add('hidden');
  $('answerSummaryBox')?.classList.remove('hidden');
  const thumb = $('answerThumbImg');
  if (thumb && STAGED_ANSWER.thumbUrl) {
    thumb.src = STAGED_ANSWER.thumbUrl;
    thumb.classList.remove('hidden');
  } else if (thumb) {
    thumb.classList.add('hidden');
  }
  $('answerSummaryTitle').textContent = `标准答案已整理：${STAGED_ANSWER.source_name || '标准答案'}`;
  $('answerSummaryMeta').textContent = `选择 ${s.choice_count || 0} 题 · 填空 ${s.fill_question_count || 0} 大题 ${s.fill_blank_count || 0} 空 · 满分 ${s.total_possible_score || 0}`;
  const spd = $('ansDoneSpeedTag');
  if (spd) {
    if (STAGED_ANSWER.tok_per_sec > 0) {
      spd.textContent = `${STAGED_ANSWER.tok_per_sec} tok/s · ${STAGED_ANSWER.tokens} tok`;
      spd.classList.remove('hidden');
    } else {
      spd.textContent = 'JSON 直导';
      spd.classList.remove('hidden');
    }
  }
  if ($('btnOpenAnswerSource')) {
    $('btnOpenAnswerSource').classList.toggle('hidden', !STAGED_ANSWER.source_path);
  }
  updateIngestReadyHint();
}

async function startAnswerStream(inputSpec) {
  if (isAnswerLocked()) {
    triggerAnswerLockWarning();
    return;
  }
  showAnswerError('');
  toggleAnswerPathOverlay(false);

  const ctrl = new AbortController();
  ANSWER_STREAM_ABORT = ctrl;
  STAGED_ANSWER = {
    kind: 'streaming',
    source_name: inputSpec.filename || (inputSpec.source_path ? inputSpec.source_path.split(/[\\/]/).pop() : '粘贴答案'),
    source_path: inputSpec.source_path || '',
    thumbUrl: inputSpec.thumbUrl || '',
  };

  $('answerDropHero')?.classList.add('hidden');
  $('answerSummaryBox')?.classList.add('hidden');
  $('answerStreamBox')?.classList.remove('hidden');
  $('dropZoneAnswer')?.classList.remove('is-confirmed');
  if ($('ansStreamStatus')) $('ansStreamStatus').textContent = '正在准备答案文件并连接视觉大模型...';
  if ($('ansTokSpeed')) $('ansTokSpeed').textContent = '0.0';
  if ($('ansTokCount')) $('ansTokCount').textContent = '0';
  if ($('ansTokElapsed')) $('ansTokElapsed').textContent = '0.0';
  if ($('ansStreamTail')) $('ansStreamTail').textContent = '等待首字流式输出...';
  updateIngestReadyHint();

  const tStart = performance.now();
  const timer = setInterval(() => {
    if (STAGED_ANSWER?.kind !== 'streaming') return;
    if ($('ansTokElapsed')) $('ansTokElapsed').textContent = ((performance.now() - tStart) / 1000).toFixed(1);
  }, 150);

  try {
    let fetchOpts;
    let url = '/api/schema/stage-and-stream';
    if (inputSpec.file) {
      const qs = `?filename=${encodeURIComponent(inputSpec.filename || inputSpec.file.name || 'answer.pdf')}&subject=${encodeURIComponent(SELECTED_SUBJECT || '物理')}`;
      url += qs;
      fetchOpts = {
        method: 'POST',
        headers: { 'Content-Type': 'application/octet-stream' },
        body: inputSpec.file,
        signal: ctrl.signal,
      };
    } else {
      fetchOpts = {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          source_path: inputSpec.source_path || '',
          text_content: inputSpec.text_content || '',
          filename: inputSpec.filename || '',
          subject: SELECTED_SUBJECT || '物理',
        }),
        signal: ctrl.signal,
      };
    }

    const resp = await fetch(url, fetchOpts);
    if (!resp.ok) {
      const errObj = await resp.json().catch(() => ({}));
      throw new Error(errObj.error || `HTTP ${resp.status}`);
    }
    if (!resp.body) throw new Error('浏览器不支持流式读取响应');

    const reader = resp.body.getReader();
    const decoder = new TextDecoder('utf-8');
    let buf = '';
    let gotDone = false;

    const handleSseBlock = block => {
      let evName = 'message';
      const dataLines = [];
      for (const line of block.split(/\r?\n/)) {
        if (line.startsWith('event:')) evName = line.slice(6).trim();
        else if (line.startsWith('data:')) dataLines.push(line.slice(5).trim());
      }
      if (!dataLines.length) return;
      let payload;
      try { payload = JSON.parse(dataLines.join('\n')); } catch (_) { return; }

      if (evName === 'status') {
        if ($('ansStreamStatus') && payload.message) $('ansStreamStatus').textContent = payload.message;
        if (payload.source_path && STAGED_ANSWER) STAGED_ANSWER.source_path = payload.source_path;
      } else if (evName === 'delta') {
        if ($('ansStreamStatus')) $('ansStreamStatus').textContent = 'AI 正在流式输出标准答案 JSON...';
        if ($('ansTokSpeed')) $('ansTokSpeed').textContent = Number(payload.tok_per_sec || 0).toFixed(1);
        if ($('ansTokCount')) $('ansTokCount').textContent = String(payload.tokens || 0);
        if ($('ansTokElapsed')) $('ansTokElapsed').textContent = Number(payload.elapsed_s || 0).toFixed(1);
        if ($('ansStreamTail') && payload.tail) $('ansStreamTail').textContent = payload.tail.replace(/\s+/g, ' ');
      } else if (evName === 'done') {
        gotDone = true;
        STAGED_ANSWER = {
          kind: 'ready',
          source_path: payload.source_path || STAGED_ANSWER?.source_path || '',
          source_name: payload.source_name || STAGED_ANSWER?.source_name || '标准答案',
          schema: payload.schema,
          summary: payload.summary,
          tok_per_sec: Number(payload.tok_per_sec || 0),
          tokens: Number(payload.tokens || 0),
          elapsed_s: Number(payload.elapsed_s || 0),
          thumbUrl: STAGED_ANSWER?.thumbUrl || '',
        };
        renderStagedAnswerReady();
        triggerDropConfirmFX($('dropZoneAnswer'), $('answerCelebrate'), $('answerConfirmTag'), '答案就绪');
      } else if (evName === 'error') {
        throw new Error(payload.error || '答案流式解析失败');
      }
    };

    while (true) {
      const { value, done } = await reader.read();
      if (value) buf += decoder.decode(value, { stream: true });
      let idx;
      while ((idx = buf.indexOf('\n\n')) !== -1) {
        const chunk = buf.slice(0, idx);
        buf = buf.slice(idx + 2);
        if (chunk.trim()) handleSseBlock(chunk);
      }
      if (done) break;
    }
    if (buf.trim()) handleSseBlock(buf);
    if (!gotDone && !ctrl.signal.aborted) {
      throw new Error('答案流式连接提前结束，未收到完整 JSON');
    }
  } catch (err) {
    if (ctrl.signal.aborted) return;
    clearStagedAnswer(false);
    showAnswerError('答案解析失败：' + err.message);
  } finally {
    clearInterval(timer);
    if (ANSWER_STREAM_ABORT === ctrl) ANSWER_STREAM_ABORT = null;
  }
}

function looksLikeLocalPath(s) {
  const t = String(s || '').trim().replace(/^["']|["']$/g, '');
  if (!t || t.includes('\n') || t.length > 320) return false;
  return /^[a-zA-Z]:[\\/]/.test(t) || /^\\\\/.test(t);
}

async function handleAnswerFileInput(file) {
  if (!file) return;
  if (isAnswerLocked()) { triggerAnswerLockWarning(); return; }
  const isImg = file.type.startsWith('image/') || isImageFilename(file.name);
  let thumbUrl = '';
  if (isImg) {
    thumbUrl = await new Promise(resolve => {
      const fr = new FileReader();
      fr.onload = () => resolve(String(fr.result || ''));
      fr.onerror = () => resolve('');
      fr.readAsDataURL(file);
    });
  }
  const fname = file.name && file.name !== 'image.png' ? file.name : '剪贴板答案截图.png';
  flashPathToast('answerPathToast', 'answerPathToastText', 'btnCopyAnswerPathToast', fname, fname);
  await startAnswerStream({ file, filename: fname, thumbUrl });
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

/* ==================== 事件绑定：右侧答案区 ==================== */
if ($('btnPickAnswerFile')) {
  $('btnPickAnswerFile').onclick = () => {
    if (isAnswerLocked()) { triggerAnswerLockWarning(); return; }
    $('answerStageFileInput')?.click();
  };
}
if ($('answerStageFileInput')) {
  $('answerStageFileInput').onchange = async e => {
    const f = e.target.files?.[0];
    e.target.value = '';
    if (f) await handleAnswerFileInput(f);
  };
}
if ($('btnToggleAnswerPath')) $('btnToggleAnswerPath').onclick = () => toggleAnswerPathOverlay(true);
if ($('btnCloseAnswerPath')) $('btnCloseAnswerPath').onclick = () => toggleAnswerPathOverlay(false);
if ($('btnConfirmAnswerPaste')) {
  $('btnConfirmAnswerPaste').onclick = async () => {
    const raw = ($('inputAnswerPaste')?.value || '').trim();
    if (!raw) { showAnswerError('请先输入答案文本或本地答案文件路径'); return; }
    if (looksLikeLocalPath(raw)) {
      const clean = raw.replace(/^["']|["']$/g, '');
      flashPathToast('answerPathToast', 'answerPathToastText', 'btnCopyAnswerPathToast', clean, clean);
      await startAnswerStream({ source_path: clean, filename: clean.split(/[\\/]/).pop() || 'answer' });
    } else {
      await startAnswerStream({ text_content: raw, filename: 'pasted_answer.txt' });
    }
  };
}
if ($('btnCancelAnswerStream')) $('btnCancelAnswerStream').onclick = () => clearStagedAnswer(false);
if ($('btnClearAnswerStage')) $('btnClearAnswerStage').onclick = () => clearStagedAnswer(true);
if ($('btnOpenAnswerSource')) {
  $('btnOpenAnswerSource').onclick = () => {
    if (STAGED_ANSWER?.source_path) openLocalFileWithOS(STAGED_ANSWER.source_path);
  };
}
function openStagedSchemaDialog() {
  if (!STAGED_ANSWER?.schema) return;
  $('stagedSchemaJsonInput').value = JSON.stringify(STAGED_ANSWER.schema, null, 2);
  $('stagedSchemaErr').textContent = '';
  $('stagedSchemaDialog')?.showModal();
}
if ($('btnPreviewStagedSchema')) $('btnPreviewStagedSchema').onclick = openStagedSchemaDialog;
if ($('answerCapsuleCard')) $('answerCapsuleCard').onclick = openStagedSchemaDialog;
if ($('btnCloseStagedSchema')) $('btnCloseStagedSchema').onclick = () => $('stagedSchemaDialog')?.close();
if ($('btnCancelStagedSchema')) $('btnCancelStagedSchema').onclick = () => $('stagedSchemaDialog')?.close();
if ($('btnSaveStagedSchema')) {
  $('btnSaveStagedSchema').onclick = () => {
    try {
      const parsed = JSON.parse($('stagedSchemaJsonInput').value);
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) throw new Error('根节点必须是 JSON 对象');
      STAGED_ANSWER.schema = parsed;
      const cc = Object.keys(parsed.choices || {}).length;
      const fq = Object.keys(parsed.fills || {}).length;
      STAGED_ANSWER.summary = { ...(STAGED_ANSWER.summary || {}), choice_count: cc, fill_question_count: fq };
      renderStagedAnswerReady();
      $('stagedSchemaDialog')?.close();
      showBanner('gui', '已更新暂存的标准答案 JSON', 3000);
    } catch (err) {
      $('stagedSchemaErr').textContent = 'JSON 格式错误：' + err.message;
    }
  };
}

const _dzAns = $('dropZoneAnswer');
if (_dzAns) {
  _dzAns.addEventListener('dragover', e => { e.preventDefault(); _dzAns.classList.add('dragover'); });
  _dzAns.addEventListener('dragleave', e => { if (!_dzAns.contains(e.relatedTarget)) _dzAns.classList.remove('dragover'); });
  _dzAns.addEventListener('drop', async e => {
    e.preventDefault();
    _dzAns.classList.remove('dragover');
    if (window.__IS_DESKTOP_SHELL__) return;
    if (isAnswerLocked()) { triggerAnswerLockWarning(); return; }
    const f = e.dataTransfer?.files?.[0];
    if (f) await handleAnswerFileInput(f);
  });
}

// 全局智能 Ctrl+V（在贴入页面直接贴截图或本地路径）
document.addEventListener('paste', async e => {
  if (CURRENT_VIEW !== 'ingest') return;
  const active = document.activeElement;
  if (active && (active.id === 'inputAnswerPaste' || active.id === 'aiNoteInput' || active.id === 'inputBatchName' || active.id === 'stagedSchemaJsonInput')) return;
  const items = Array.from(e.clipboardData?.items || []);
  const imgItems = items.filter(it => it.type && it.type.startsWith('image/'));
  const inAnswerZone = active && $('dropZoneAnswer')?.contains(active);
  if (imgItems.length) {
    e.preventDefault();
    const files = imgItems.map(it => it.getAsFile()).filter(Boolean);
    if (inAnswerZone && files[0]) {
      await handleAnswerFileInput(files[0]);
    } else if (files.length) {
      await stageBrowserFileList(files.map((f, i) => ({ file: f, rel_path: f.name && f.name !== 'image.png' ? f.name : `剪贴板试卷_${i + 1}.png` })), '');
    }
    return;
  }
  if (active && active.id === 'inputSourceDir') return;
  const txt = (e.clipboardData?.getData('text') || '').trim();
  if (txt && looksLikeLocalPath(txt)) {
    e.preventDefault();
    if (inAnswerZone) {
      if (isAnswerLocked()) { triggerAnswerLockWarning(); return; }
      const clean = txt.replace(/^["']|["']$/g, '');
      flashPathToast('answerPathToast', 'answerPathToastText', 'btnCopyAnswerPathToast', clean, clean);
      await startAnswerStream({ source_path: clean, filename: clean.split(/[\\/]/).pop() || 'answer' });
    } else {
      await addPaperByLocalPath(txt, { forceLongScan: true });
    }
  }
});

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

/* ==================== 识别流水线控制 / 批次切换 / 新手引导 / VLM 配置弹窗 ==================== */
async function triggerRecognize() {
  $('btnStartRecognize').disabled = true;
  try {
    await api('/api/pipeline/run', { method: 'POST', body: '{}' });
    ARCH_COLLAPSED = false;
    setView('overview');
    await refreshOverview();
  } catch (err) {
    setView('overview');
    await refreshOverview();
    alert('无法启动识别：\n' + err.message);
  }
}
$('btnStartRecognize').onclick = triggerRecognize;
$('btnStopRecognize').onclick = async () => {
  if (!confirm('确认停止当前自动识别？（已完成页会保留，下次可断点续跑）')) return;
  $('btnStopRecognize').disabled = true;
  try {
    const res = await api('/api/pipeline/stop', { method: 'POST', body: '{}' });
    showBanner('gui', res.message || '已停止识别');
    await refreshOverview();
  } catch (err) { alert(err.message); }
  finally { $('btnStopRecognize').disabled = false; }
};
$('btnRetryFailed').onclick = async () => {
  const pf = Number(((OVERVIEW?.recognition_summary?.stats) || {}).page_failures || 0);
  const tip = pf > 0
    ? `将仅补跑失败的 ${pf} 页（已成功的页面与已转录题块自动复用，不重复扣费），是否继续？`
    : '仅补跑失败或未转录的题块？（已成功项不重复扣费）';
  if (!confirm(tip)) return;
  $('btnRetryFailed').disabled = true;
  try {
    await api('/api/pipeline/retry-failed', { method: 'POST', body: '{}' });
    ARCH_COLLAPSED = false;
    await refreshOverview();
  } catch (err) { alert('补跑失败：' + err.message); }
  finally { $('btnRetryFailed').disabled = false; }
};

$('batchSelect').onchange = async () => {
  if (!$('batchSelect').value) return;
  try {
    await api('/api/batch/select', { method: 'POST', body: JSON.stringify({ batch_id: $('batchSelect').value }) });
    await refreshOverview();
  } catch (err) { alert(err.message); }
};

$('btnCopyLan').onclick = async () => {
  const txt = $('lanUrlText').textContent;
  try { await navigator.clipboard.writeText(txt); showBanner('gui', '已复制：' + txt); }
  catch (_) { prompt('请复制局域网网址：', txt); }
};

// 统一交互式聚光灯引导（纯手动触发，点顶栏「引导」按钮才启动，绝不自动弹出）
function buildWorkbenchTourSteps() {
  if (!OVERVIEW?.is_host) {
    return [
      {
        selector: '#btnUser',
        title: '自动称呼与手动改名',
        desc: `网络访问已自动分配默认称呼（当前为 <b>${esc(getUserName())}</b>），用于区分多人审阅记录；点这里可随时改成自己的名字。`,
      },
      {
        selector: '#task_review',
        fallbackSelector: '#batchCard',
        title: '进入人工审阅',
        desc: '点击审阅任务即可自动领取下一张未被他人占用的试卷，审完按 <kbd>D</kbd> 自动保存并切下一张。',
        onEnter: () => setView('overview'),
      },
      {
        selector: '#btnOpenGuide',
        title: '随时重看操作引导',
        desc: '引导永远不会自动弹出打扰你；任何时候想回顾操作流程，点这里即可重新打开。',
      },
    ];
  }

  return [
    {
      selector: '#workModePill',
      title: '切换「改试卷」与「模型迭代」',
      desc: '<b>改试卷（暖色）</b>：零拷贝读原图、不改训练集，适合日常快速批改导分。<br><b>模型迭代（冷色）</b>：自动归档到训练集并开放环境体检、学科归类与模型训练页。',
      tryLabel: '切换模式看看',
      onTry: () => {
        const next = WORK_MODE === 'iteration' ? 'grading' : 'iteration';
        const btn = document.querySelector(`#workModePill [data-work-mode="${next}"]`);
        if (btn) btn.click();
      },
    },
    {
      selector: '#dropZonePaper',
      title: '拖入试卷文件夹或单张照片',
      desc: '直接把整包试卷文件夹拖进来（也可点选或贴路径）：每张照片会生成独立胶囊，<b>点击胶囊可用系统默认软件看原图</b>；改卷模式保持原名，迭代模式自动预映射归档名。',
      onEnter: () => setView('ingest'),
      delay: 140,
    },
    {
      selector: '#btnSubjectEntry',
      fallbackSelector: '#iterIngestMeta',
      when: () => WORK_MODE === 'iteration',
      title: '学科归类与滑动分科器（迭代专属）',
      desc: '默认全部归为物理，零负担；点开这里选择任意学科，会弹出类似涂黑集的<b>滑动分科器</b>，按 <kbd>Space</kbd> 开关画刷、滑过试卷即可批量打上学科标签。',
      onEnter: () => setView('ingest'),
      tryLabel: '展开学科看看',
      onTry: () => { $('btnSubjectEntry')?.click(); },
      delay: 140,
    },
    {
      selector: '#dropZoneAnswer',
      title: '标准答案流式整理 & 防误覆盖锁',
      desc: '拖入答案图片/PDF 或直接贴文本，系统会实时流式生成标准答案 JSON 并显示 <b>tok/s</b>。录入后会自动上锁防误覆盖，更换新卷前点「移除答案」即可。',
      onEnter: () => setView('ingest'),
      delay: 100,
    },
    {
      selector: '#batchCard',
      fallbackSelector: '#tabOverview',
      title: '实时流水线总览与一键跑批',
      desc: '导入后自动进入总览页：可视化展示纠偏 → 版面 → 本地选择题 → 大题转录实时进度，点启动即可全自动跑批。',
      onEnter: () => setView('overview'),
      delay: 140,
    },
    {
      selector: '#task_review',
      fallbackSelector: '#overviewTasks',
      title: '进入人工复审与成绩导出',
      desc: '识别完成后点这里进入审阅页（支持局域网多人同步审阅），核对完一键导出成绩单 CSV。',
      onEnter: () => setView('overview'),
      delay: 100,
    },
    {
      selector: '#btnLanShare',
      fallbackSelector: '#btnUser',
      title: '协作、AI 帮手、API 与称呼',
      desc: '顶栏可一键复制局域网协作链接（来访设备自动编为 <b>客机1/2/3</b>，本机默认 <b>主机</b>），也可随时呼出 AI 帮手或调整大模型 API。',
    },
  ];
}

function startWorkbenchTour() {
  if (!window.AppTour) return;
  const originView = CURRENT_VIEW;
  const accent = WORK_MODE === 'iteration' ? '#2563EB' : '#D97706';
  window.AppTour.start(buildWorkbenchTourSteps(), {
    theme: 'light',
    accent,
    onFinish: () => {
      if (originView && originView !== CURRENT_VIEW) setView(originView);
    },
  });
}

$('btnOpenGuide').onclick = () => startWorkbenchTour();

// 大模型 API 配置弹窗
let VLM_PRESETS_MAP = {};
async function loadVlmPricePreview() {
  const model = $('vlmModel').value.trim();
  const provider = $('vlmProvider').value;
  const el = $('vlmPriceText');
  if (!model) { el.textContent = '填入模型名称后自动匹配官网单价'; return; }
  try {
    const res = await api(`/api/pricing?model=${encodeURIComponent(model)}&provider=${encodeURIComponent(provider)}`);
    const p = res.price;
    if (p) {
      const src = p.source === 'official_crawl' ? '官网永久缓存' : (p.source === 'manual' ? '自定义' : '内置参考');
      const cacheBit = (p.cache_hit_per_m !== null && p.cache_hit_per_m !== undefined) ? ` · 缓存 ¥${p.cache_hit_per_m}` : '';
      el.textContent = `单价：输入 ¥${p.input_per_m} / 输出 ¥${p.output_per_m}${cacheBit}（每百万 · ${src}）`;
      $('vlmPriceIn').value = p.input_per_m;
      $('vlmPriceOut').value = p.output_per_m;
    } else {
      el.textContent = `未收录 ${model}，可点「更新官网价格」或「手动填价」`;
      $('vlmPriceIn').value = '';
      $('vlmPriceOut').value = '';
    }
  } catch (_) {
    el.textContent = '定价读取失败';
  }
}
async function openVlmDialog() {
  $('vlmStatus').textContent = '';
  $('vlmApiKey').value = '';
  $('vlmCustomPriceBox').classList.add('hidden');
  try {
    const cfg = await api('/api/vlm/config');
    VLM_PRESETS_MAP = {};
    const sel = $('vlmProvider');
    sel.innerHTML = (cfg.presets || []).map(p => {
      VLM_PRESETS_MAP[p.id] = p;
      return `<option value="${esc(p.id)}">${esc(p.label)}</option>`;
    }).join('');
    sel.value = cfg.provider || 'doubao';
    $('vlmBaseUrl').value = cfg.base_url || '';
    $('vlmModel').value = cfg.model || '';
    $('vlmNote').textContent = (VLM_PRESETS_MAP[sel.value] && VLM_PRESETS_MAP[sel.value].note) || '';
    $('vlmKeyHint').textContent = cfg.has_key ? `（已存 ${cfg.api_key_masked}）` : '（未配置）';
    $('vlmDialog').showModal();
    loadVlmPricePreview();
  } catch (err) { alert('读取 API 配置失败：' + err.message); }
}
$('btnOpenVlm').onclick = openVlmDialog;
$('btnCloseVlm').onclick = () => $('vlmDialog').close();
$('vlmProvider').onchange = () => {
  const p = VLM_PRESETS_MAP[$('vlmProvider').value] || {};
  $('vlmNote').textContent = p.note || '';
  if (p.id !== 'custom') {
    $('vlmBaseUrl').value = p.base_url || '';
    $('vlmModel').value = p.model || '';
  } else if (!$('vlmBaseUrl').value || Object.values(VLM_PRESETS_MAP).some(x => x.id !== 'custom' && x.base_url === $('vlmBaseUrl').value)) {
    $('vlmBaseUrl').value = '';
  }
  loadVlmPricePreview();
};
$('vlmModel').addEventListener('change', loadVlmPricePreview);
$('btnToggleCustomPrice').onclick = () => $('vlmCustomPriceBox').classList.toggle('hidden');
$('btnRefreshPrice').onclick = async () => {
  const btn = $('btnRefreshPrice');
  btn.disabled = true;
  $('vlmPriceText').textContent = '正在从各官网抓取最新定价...';
  try {
    const res = await api('/api/pricing/refresh', {
      method: 'POST',
      body: JSON.stringify({ model: $('vlmModel').value.trim(), provider: $('vlmProvider').value }),
    });
    $('vlmStatus').style.color = 'var(--primary)';
    $('vlmStatus').textContent = '已完成：' + (res.message || '官网定价已永久更新');
    await loadVlmPricePreview();
    await refreshOverview();
  } catch (err) {
    $('vlmStatus').style.color = 'var(--err)';
    $('vlmStatus').textContent = '抓取失败：' + err.message;
  } finally { btn.disabled = false; }
};
$('btnSaveCustomPrice').onclick = async () => {
  const model = $('vlmModel').value.trim();
  const pin = Number($('vlmPriceIn').value);
  const pout = Number($('vlmPriceOut').value);
  if (!model || isNaN(pin) || isNaN(pout) || pin < 0 || pout < 0) {
    $('vlmStatus').style.color = 'var(--err)';
    $('vlmStatus').textContent = '请填写有效的模型名称与非负单价';
    return;
  }
  try {
    const res = await api('/api/pricing/override', {
      method: 'POST',
      body: JSON.stringify({ model, input_per_m: pin, output_per_m: pout }),
    });
    $('vlmStatus').style.color = 'var(--primary)';
    $('vlmStatus').textContent = '已保存：' + (res.message || '已永久保存单价');
    $('vlmCustomPriceBox').classList.add('hidden');
    await loadVlmPricePreview();
    await refreshOverview();
  } catch (err) {
    $('vlmStatus').style.color = 'var(--err)';
    $('vlmStatus').textContent = '保存失败：' + err.message;
  }
};
$('btnTestVlm').onclick = async () => {
  $('btnTestVlm').disabled = true;
  $('vlmStatus').style.color = 'var(--muted)';
  $('vlmStatus').textContent = '正在测试视觉连通性...';
  try {
    const res = await api('/api/vlm/test', {
      method: 'POST',
      body: JSON.stringify({
        provider: $('vlmProvider').value,
        base_url: $('vlmBaseUrl').value.trim(),
        model: $('vlmModel').value.trim(),
        api_key: $('vlmApiKey').value.trim(),
      }),
    });
    $('vlmStatus').style.color = 'var(--primary)';
    $('vlmStatus').textContent = `连通成功${res.vision_verified ? '（支持看图）' : ''} · ${res.latency_ms}ms · ${res.returned_model || ''}${res.warning ? ' · ' + res.warning : ''}`;
  } catch (err) {
    $('vlmStatus').style.color = 'var(--err)';
    $('vlmStatus').textContent = '连通失败：' + err.message;
  } finally { $('btnTestVlm').disabled = false; }
};
$('btnSaveVlm').onclick = async () => {
  $('btnSaveVlm').disabled = true;
  $('vlmStatus').textContent = '';
  try {
    const res = await api('/api/vlm/config', {
      method: 'POST',
      body: JSON.stringify({
        provider: $('vlmProvider').value,
        base_url: $('vlmBaseUrl').value.trim(),
        model: $('vlmModel').value.trim(),
        api_key: $('vlmApiKey').value.trim(),
      }),
    });
    $('vlmStatus').style.color = 'var(--primary)';
    $('vlmStatus').textContent = res.message || '已保存';
    if (res.config) $('vlmKeyHint').textContent = res.config.has_key ? `（已存 ${res.config.api_key_masked}）` : '（未配置）';
    $('vlmApiKey').value = '';
    if (CHECK) renderCheck(await api('/api/check'));
  } catch (err) {
    $('vlmStatus').style.color = 'var(--err)';
    $('vlmStatus').textContent = '保存失败：' + err.message;
  } finally { $('btnSaveVlm').disabled = false; }
};
