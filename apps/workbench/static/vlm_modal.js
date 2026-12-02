'use strict';
/* 流水线控制按钮、批次切换、交互式聚光灯引导与 VLM 配置弹窗（从 ingest_drop.js 拆分） */
/* ==================== 识别流水线控制 / 批次切换 / 新手引导 / VLM 配置弹窗 ==================== */
async function triggerRecognize() {
  $('btnStartRecognize').disabled = true;
  try {
    const activePid = (typeof VLM_CONFIG === 'object' && VLM_CONFIG?.active) ? VLM_CONFIG.active : '';
    await api('/api/pipeline/run', {
      method: 'POST',
      body: JSON.stringify(activePid ? { vlm_profile: activePid } : {}),
    });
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
    const activePid = (typeof VLM_CONFIG === 'object' && VLM_CONFIG?.active) ? VLM_CONFIG.active : '';
    await api('/api/pipeline/retry-failed', {
      method: 'POST',
      body: JSON.stringify(activePid ? { vlm_profile: activePid } : {}),
    });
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

// ==================== 多 VLM 档案同步切换器 + 运行中防热切锁 + 多档案管理弹窗 ====================
let VLM_PRESETS_MAP = {};
let VLM_CONFIG = null;
let VLM_LOCK = { locked: false, reason: '', active_jobs: [], running_profile: null };
let VLM_EDIT_PROFILE_ID = '';
let VLM_IS_CREATING_NEW = false;
let _vlmSelectInflight = false;

function _effectiveVlmLock(lockObj) {
  const base = (lockObj && typeof lockObj === 'object') ? lockObj : (VLM_LOCK || {});
  if (base.locked) return base;
  if (OVERVIEW?.pipeline_job?.running) {
    return { locked: true, reason: '自动识别流水线运行中', active_jobs: [], running_profile: OVERVIEW.pipeline_job.vlm_profile || null };
  }
  if (OVERVIEW?.routing_job?.running) {
    return { locked: true, reason: 'API 标框蒸馏运行中', active_jobs: [], running_profile: OVERVIEW.routing_job.vlm_profile || null };
  }
  return { locked: false, reason: '', active_jobs: [], running_profile: null };
}

function _formatProfileOption(p) {
  const lbl = String(p.label || p.id || '').trim();
  const shortModel = String(p.model || '').trim();
  const keyTag = p.has_key ? '' : ' [缺Key]';
  if (shortModel && !lbl.includes(shortModel)) {
    return `${lbl} · ${shortModel}${keyTag}`;
  }
  return `${lbl}${keyTag}`;
}

function _formatCompactProfileOption(p) {
  const rawLbl = String(p.label || p.id || '').trim();
  const compact = rawLbl.replace(/[（(][^）)]*[）)]/g, '').trim() || rawLbl;
  const keyTag = p.has_key ? '' : ' [缺Key]';
  return `${compact}${keyTag}`;
}

function syncVlmSwitchers(vlmCfg, vlmLock) {
  if (vlmCfg && typeof vlmCfg === 'object') VLM_CONFIG = vlmCfg;
  if (vlmLock && typeof vlmLock === 'object') VLM_LOCK = vlmLock;
  const cfg = VLM_CONFIG;
  const lock = _effectiveVlmLock(VLM_LOCK);
  const locked = Boolean(lock.locked);
  const lockTip = locked
    ? `运行中锁定（${lock.reason || '任务运行中'}）：禁止中途切换模型，请等任务结束后切换`
    : '任务开始前可一键切换当前视觉大模型（运行中自动锁定）';

  const targets = [
    { wrap: $('vlmQuickWrap'), sel: $('vlmQuickSelect'), ico: $('vlmQuickLockIco'), compact: true },
    { wrap: $('ingestVlmWrap'), sel: $('ingestVlmSelect'), ico: $('ingestVlmLockIco'), compact: false },
    { wrap: $('overviewVlmWrap'), sel: $('overviewVlmSelect'), ico: $('overviewVlmLockIco'), compact: false },
  ];

  const profiles = Array.isArray(cfg?.profiles) ? cfg.profiles : [];
  const activeId = String(cfg?.active || cfg?.profile_id || '');
  const activeProfile = profiles.find(p => p.id === activeId) || null;
  const activeFullDesc = activeProfile ? _formatProfileOption(activeProfile) : '';

  for (const t of targets) {
    if (t.wrap) {
      t.wrap.classList.toggle('is-locked', locked);
      t.wrap.title = activeFullDesc ? `${activeFullDesc} · ${lockTip}` : lockTip;
    }
    if (t.ico) t.ico.classList.toggle('hidden', !locked);
    if (!t.sel) continue;
    if (profiles.length) {
      const fmt = t.compact ? _formatCompactProfileOption : _formatProfileOption;
      const html = profiles.map(p =>
        `<option value="${esc(p.id)}" ${p.id === activeId ? 'selected' : ''}>${esc(fmt(p))}</option>`
      ).join('');
      if (t.sel.dataset._sig !== html) {
        t.sel.innerHTML = html;
        t.sel.dataset._sig = html;
      }
      t.sel.value = activeId;
    } else if (cfg) {
      const rawFallback = String(cfg.profile_label || cfg.provider_label || cfg.provider || '大模型');
      const fallbackText = t.compact
        ? (rawFallback.replace(/[（(][^）)]*[）)]/g, '').trim() || rawFallback)
        : `${rawFallback} · ${cfg.model || ''}`;
      t.sel.innerHTML = `<option value="${esc(activeId || 'doubao')}">${esc(fallbackText)}</option>`;
    }
    t.sel.disabled = locked || _vlmSelectInflight || profiles.length <= 1;
    t.sel.title = locked
      ? lockTip
      : (profiles.length <= 1
        ? `${activeFullDesc ? activeFullDesc + ' · ' : ''}当前仅 1 个档案；点「API」可新增多个模型随时切换`
        : `${activeFullDesc ? activeFullDesc + ' · ' : ''}${lockTip}`);
  }

  // 若配置弹窗正打开，实时同步弹窗内锁提示与按钮状态
  if ($('vlmDialog')?.open) {
    updateVlmDialogLockUI();
  }
}

async function handleQuickVlmSelect(selEl) {
  if (!selEl) return;
  const nextId = String(selEl.value || '').trim();
  const prevId = String(VLM_CONFIG?.active || '');
  if (!nextId || nextId === prevId) return;

  const lock = _effectiveVlmLock(VLM_LOCK);
  if (lock.locked) {
    selEl.value = prevId;
    showBanner('gui', `运行中禁止切换模型：${lock.reason || '已有任务运行中'}`, 4200);
    return;
  }

  _vlmSelectInflight = true;
  syncVlmSwitchers(VLM_CONFIG, VLM_LOCK);
  try {
    const res = await api('/api/vlm/select', {
      method: 'POST',
      body: JSON.stringify({ profile_id: nextId, source: 'gui' }),
    });
    if (res.config) {
      VLM_CONFIG = res.config;
      if (OVERVIEW) OVERVIEW.vlm = res.config;
    }
    if (res.vlm_lock) {
      VLM_LOCK = res.vlm_lock;
      if (OVERVIEW) OVERVIEW.vlm_lock = res.vlm_lock;
    }
    showBanner('gui', res.message || `已切换视觉模型为 ${nextId}`, 3500);
    if (CHECK) renderCheck(await api('/api/check'));
  } catch (err) {
    selEl.value = prevId;
    showBanner('gui', '切换模型失败：' + err.message, 4600);
    alert(err.message);
  } finally {
    _vlmSelectInflight = false;
    syncVlmSwitchers(VLM_CONFIG, VLM_LOCK);
  }
}

['vlmQuickSelect', 'ingestVlmSelect', 'overviewVlmSelect'].forEach(id => {
  const el = $(id);
  if (el) el.onchange = () => handleQuickVlmSelect(el);
});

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

function updateVlmDialogLockUI() {
  const lock = _effectiveVlmLock(VLM_LOCK);
  const locked = Boolean(lock.locked);
  const banner = $('vlmLockBanner');
  if (banner) {
    banner.classList.toggle('hidden', !locked);
    if ($('vlmLockBannerText')) {
      const rp = lock.running_profile;
      const runTag = rp?.label ? `（当前锁定：${rp.label} / ${rp.model || ''}）` : '';
      $('vlmLockBannerText').textContent = locked
        ? `任务运行中（${lock.reason || '识别中'}）${runTag}，严禁切换或修改运行中的模型；仅允许新增或编辑其他备用档案。`
        : '';
    }
  }
  const activeId = String(VLM_CONFIG?.active || '');
  const editingActive = !VLM_IS_CREATING_NEW && VLM_EDIT_PROFILE_ID === activeId;
  const profilesCount = (VLM_CONFIG?.profiles || []).length;

  const btnActivate = $('btnSaveVlm');
  const btnSaveOnly = $('btnSaveVlmOnly');
  const btnDel = $('btnDeleteVlmProfile');
  if (btnActivate) {
    btnActivate.disabled = locked;
    btnActivate.title = locked ? '任务运行中禁止切换或修改运行中的模型' : '保存当前表单并切换为生效模型';
  }
  if (btnSaveOnly) {
    btnSaveOnly.disabled = locked && editingActive;
    btnSaveOnly.title = (locked && editingActive)
      ? '该档案正在执行任务中，请等待任务结束后再修改'
      : '仅保存该档案到 config.json，不切换当前生效模型';
  }
  if (btnDel) {
    btnDel.classList.toggle('hidden', VLM_IS_CREATING_NEW);
    btnDel.disabled = profilesCount <= 1 || (locked && editingActive);
    btnDel.title = profilesCount <= 1
      ? '至少需保留 1 个模型档案'
      : ((locked && editingActive) ? '运行中的模型档案不可删除' : '删除此模型档案');
  }
}

function renderVlmProfileList() {
  const listEl = $('vlmProfileList');
  const badge = $('vlmProfileCountBadge');
  const profiles = Array.isArray(VLM_CONFIG?.profiles) ? VLM_CONFIG.profiles : [];
  if (badge) badge.textContent = `${profiles.length} 个档案`;
  if (!listEl) return;

  listEl.innerHTML = profiles.map(p => {
    const isSel = !VLM_IS_CREATING_NEW && p.id === VLM_EDIT_PROFILE_ID;
    const keyCls = p.has_key ? 'vlm-prof-key' : 'vlm-prof-key missing';
    const keyTxt = p.has_key ? `Key: ${p.api_key_masked}` : '未填 API Key';
    return `<button type="button" class="vlm-profile-card ${isSel ? 'selected' : ''} ${p.is_active ? 'is-active' : ''}" data-vlm-pid="${esc(p.id)}">
      <div class="vlm-prof-top">
        <span class="vlm-prof-name">${esc(p.label || p.id)}</span>
        ${p.is_active ? '<span class="vlm-prof-badge">当前</span>' : ''}
      </div>
      <div class="vlm-prof-model">${esc(p.model || p.provider)}</div>
      <div class="${keyCls}">${esc(keyTxt)}</div>
    </button>`;
  }).join('');

  listEl.querySelectorAll('[data-vlm-pid]').forEach(btn => {
    btn.onclick = () => selectProfileIntoEditor(btn.dataset.vlmPid);
  });
}

function selectProfileIntoEditor(pid) {
  const profiles = Array.isArray(VLM_CONFIG?.profiles) ? VLM_CONFIG.profiles : [];
  const prof = profiles.find(p => p.id === pid) || profiles[0];
  VLM_IS_CREATING_NEW = !prof;
  VLM_EDIT_PROFILE_ID = prof ? prof.id : '';
  $('vlmStatus').textContent = '';
  $('vlmApiKey').value = '';
  $('vlmApiKey').type = 'password';
  $('vlmCustomPriceBox').classList.add('hidden');

  if (prof) {
    $('vlmProfileLabel').value = prof.label || '';
    $('vlmProfileId').value = prof.id || '';
    $('vlmProfileId').readOnly = true;
    $('vlmProvider').value = prof.provider || 'doubao';
    $('vlmBaseUrl').value = prof.base_url || '';
    $('vlmModel').value = prof.model || '';
    $('vlmNote').textContent = (VLM_PRESETS_MAP[prof.provider] && VLM_PRESETS_MAP[prof.provider].note) || '';
    $('vlmKeyHint').textContent = prof.has_key ? `（已存 ${prof.api_key_masked}）` : '（未配置）';
  } else {
    startNewVlmProfileDraft();
    return;
  }
  renderVlmProfileList();
  updateVlmDialogLockUI();
  loadVlmPricePreview();
}

function startNewVlmProfileDraft() {
  VLM_IS_CREATING_NEW = true;
  VLM_EDIT_PROFILE_ID = '';
  $('vlmStatus').textContent = '';
  $('vlmApiKey').value = '';
  $('vlmApiKey').type = 'password';
  $('vlmCustomPriceBox').classList.add('hidden');

  // 优先挑一个尚未建档的常用预设，否则默认自定义中转站
  const usedProvs = new Set((VLM_CONFIG?.profiles || []).map(p => p.provider));
  const candOrder = ['mimo', 'qwen', 'zhipu', 'deepseek', 'doubao', 'custom'];
  const pickProv = candOrder.find(id => !usedProvs.has(id) && VLM_PRESETS_MAP[id]) || 'custom';
  const preset = VLM_PRESETS_MAP[pickProv] || {};

  $('vlmProvider').value = pickProv;
  $('vlmProfileLabel').value = pickProv === 'custom' ? '自定义中转站' : (preset.label || '');
  $('vlmProfileId').value = '';
  $('vlmProfileId').readOnly = false;
  $('vlmBaseUrl').value = preset.base_url || '';
  $('vlmModel').value = preset.model || '';
  $('vlmNote').textContent = preset.note || '';
  $('vlmKeyHint').textContent = '（新档案，请填入密钥）';

  renderVlmProfileList();
  updateVlmDialogLockUI();
  loadVlmPricePreview();
  $('vlmProfileLabel')?.focus();
}

async function openVlmDialog() {
  $('vlmStatus').textContent = '';
  $('vlmApiKey').value = '';
  $('vlmCustomPriceBox').classList.add('hidden');
  try {
    const cfg = await api('/api/vlm/config');
    VLM_CONFIG = cfg;
    if (cfg.vlm_lock) VLM_LOCK = cfg.vlm_lock;
    VLM_PRESETS_MAP = {};
    const sel = $('vlmProvider');
    sel.innerHTML = (cfg.presets || []).map(p => {
      VLM_PRESETS_MAP[p.id] = p;
      return `<option value="${esc(p.id)}">${esc(p.label)}</option>`;
    }).join('');
    syncVlmSwitchers(cfg, cfg.vlm_lock);
    selectProfileIntoEditor(cfg.active || (cfg.profiles?.[0]?.id || ''));
    $('vlmDialog').showModal();
  } catch (err) { alert('读取 API 配置失败：' + err.message); }
}

$('btnOpenVlm').onclick = openVlmDialog;
$('btnCloseVlm').onclick = () => $('vlmDialog').close();
if ($('btnAddVlmProfile')) $('btnAddVlmProfile').onclick = startNewVlmProfileDraft;
if ($('btnToggleVlmKeyVis')) {
  $('btnToggleVlmKeyVis').onclick = () => {
    const inp = $('vlmApiKey');
    if (!inp) return;
    inp.type = inp.type === 'password' ? 'text' : 'password';
  };
}
$('vlmProvider').onchange = () => {
  const p = VLM_PRESETS_MAP[$('vlmProvider').value] || {};
  $('vlmNote').textContent = p.note || '';
  if (p.id !== 'custom') {
    $('vlmBaseUrl').value = p.base_url || '';
    $('vlmModel').value = p.model || '';
    if (VLM_IS_CREATING_NEW) $('vlmProfileLabel').value = p.label || '';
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
        profile_id: VLM_IS_CREATING_NEW ? '' : VLM_EDIT_PROFILE_ID,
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

async function submitVlmProfile(activate) {
  $('btnSaveVlm').disabled = true;
  if ($('btnSaveVlmOnly')) $('btnSaveVlmOnly').disabled = true;
  $('vlmStatus').textContent = '';
  try {
    const res = await api('/api/vlm/config', {
      method: 'POST',
      body: JSON.stringify({
        profile_id: VLM_IS_CREATING_NEW ? $('vlmProfileId').value.trim() : VLM_EDIT_PROFILE_ID,
        label: $('vlmProfileLabel').value.trim(),
        provider: $('vlmProvider').value,
        base_url: $('vlmBaseUrl').value.trim(),
        model: $('vlmModel').value.trim(),
        api_key: $('vlmApiKey').value.trim(),
        activate: Boolean(activate),
      }),
    });
    if (res.config) {
      VLM_CONFIG = res.config;
      if (OVERVIEW) OVERVIEW.vlm = res.config;
    }
    if (res.vlm_lock) {
      VLM_LOCK = res.vlm_lock;
      if (OVERVIEW) OVERVIEW.vlm_lock = res.vlm_lock;
    }
    VLM_IS_CREATING_NEW = false;
    VLM_EDIT_PROFILE_ID = res.profile_id || VLM_CONFIG?.active || '';
    syncVlmSwitchers(VLM_CONFIG, VLM_LOCK);
    selectProfileIntoEditor(VLM_EDIT_PROFILE_ID);
    $('vlmStatus').style.color = 'var(--primary)';
    $('vlmStatus').textContent = res.message || '已保存';
    if (CHECK) renderCheck(await api('/api/check'));
  } catch (err) {
    $('vlmStatus').style.color = 'var(--err)';
    $('vlmStatus').textContent = '保存失败：' + err.message;
  } finally {
    updateVlmDialogLockUI();
  }
}

$('btnSaveVlm').onclick = () => submitVlmProfile(true);
if ($('btnSaveVlmOnly')) $('btnSaveVlmOnly').onclick = () => submitVlmProfile(false);
if ($('btnDeleteVlmProfile')) {
  $('btnDeleteVlmProfile').onclick = async () => {
    if (VLM_IS_CREATING_NEW || !VLM_EDIT_PROFILE_ID) return;
    const prof = (VLM_CONFIG?.profiles || []).find(p => p.id === VLM_EDIT_PROFILE_ID);
    const label = prof?.label || VLM_EDIT_PROFILE_ID;
    if (!confirm(`确认删除模型档案「${label}」？（不会影响其他已保存的档案）`)) return;
    $('btnDeleteVlmProfile').disabled = true;
    try {
      const res = await api('/api/vlm/profile/delete', {
        method: 'POST',
        body: JSON.stringify({ profile_id: VLM_EDIT_PROFILE_ID }),
      });
      if (res.config) {
        VLM_CONFIG = res.config;
        if (OVERVIEW) OVERVIEW.vlm = res.config;
      }
      if (res.vlm_lock) VLM_LOCK = res.vlm_lock;
      syncVlmSwitchers(VLM_CONFIG, VLM_LOCK);
      selectProfileIntoEditor(VLM_CONFIG?.active || '');
      $('vlmStatus').style.color = 'var(--primary)';
      $('vlmStatus').textContent = res.message || '已删除档案';
      if (CHECK) renderCheck(await api('/api/check'));
    } catch (err) {
      $('vlmStatus').style.color = 'var(--err)';
      $('vlmStatus').textContent = '删除失败：' + err.message;
    } finally {
      updateVlmDialogLockUI();
    }
  };
}
