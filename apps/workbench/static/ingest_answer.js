'use strict';
/* 标准答案拖入/流式解析/单份锁与全局智能粘贴（从 ingest_drop.js 拆分） */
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

