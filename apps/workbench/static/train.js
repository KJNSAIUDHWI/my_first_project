'use strict';
/* ==================== 模型训练台（Task 20261202-9：顶部单行存储摘要 + 唯一 5 卡切换栏 + 三段式单模块操作台） ==================== */
const TRAIN_TASK_ORDER = ['m1', 'm2', 'm3', 'm4', 'choice'];
const TRAIN_TASK_UI = {
  m1: { short: 'M1 版面', role: '姓名 / 选择 / 非选分区', unit: '张' },
  m2: { short: 'M2 选择框', role: '题号与选项行定位', unit: '张' },
  m3: { short: 'M3 大题框', role: '填空 / 实验完整大题', unit: '张' },
  m4: { short: 'M4 细框', role: '小题号与填空行定位', unit: '张' },
  choice: { short: '涂卡 CNN', role: '多选涂黑识别（可选）', unit: '条' },
};

let TRAIN_DATA = null;
let TRAIN_STORAGE = null;
let TRAIN_DB_CACHE = null;
let TRAIN_STORAGE_ERR = '';
let TRAIN_PREVIEW = null;

let SELECTED_TRAIN_TASK = (() => {
  const saved = (sessionStorage.getItem('wbTrainSelectedTask') || '').trim();
  return TRAIN_TASK_ORDER.includes(saved) ? saved : 'm1';
})();
const SELECTED_TRAIN_MODES = {
  m1: 'finetune',
  m2: 'finetune',
  m3: 'finetune',
  m4: 'finetune',
  choice: 'finetune',
};
let TRAIN_ADV_DIRTY = new Set();
let TRAIN_INFLIGHT = false;
let TRAIN_LAST_FETCH_AT = 0;
let STORAGE_INFLIGHT = false;
let STORAGE_LAST_FETCH_AT = 0;
let PREVIEW_REQ_SEQ = 0;
let PREVIEW_DEBOUNCE_T = 0;

function fmtTrainBytes(bytes) {
  const n = Number(bytes);
  if (!Number.isFinite(n) || n <= 0) return '0 B';
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let idx = 0;
  let val = n;
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024;
    idx += 1;
  }
  return `${val >= 100 || idx === 0 ? val.toFixed(0) : val.toFixed(idx >= 3 ? 2 : 1)} ${units[idx]}`;
}

function fmtTrainInt(n) {
  const v = Number(n);
  if (!Number.isFinite(v)) return '0';
  return Math.round(v).toLocaleString('zh-CN');
}

function fmtTrainPct(val, digits = 1) {
  const v = Number(val);
  if (!Number.isFinite(v)) return '-';
  return `${(v * 100).toFixed(digits)}%`;
}

function renderDeltaPillHtml(delta) {
  if (delta === undefined || delta === null || !Number.isFinite(Number(delta))) return '';
  const d = Number(delta);
  const pct = (d * 100).toFixed(1);
  if (d >= 0.002) return `<span class="delta-pill is-up">+${pct}%</span>`;
  if (d <= -0.002) return `<span class="delta-pill is-down">${pct}%</span>`;
  return `<span class="delta-pill is-flat">${d >= 0 ? '+' : ''}${pct}%</span>`;
}

function getSelectedTrainModule() {
  return (TRAIN_DATA?.modules || []).find(m => m.task === SELECTED_TRAIN_TASK) || null;
}

function getSelectedTrainMode(task = SELECTED_TRAIN_TASK) {
  if (task === 'choice') return 'finetune';
  return SELECTED_TRAIN_MODES[task] === 'coco_retrain' ? 'coco_retrain' : 'finetune';
}

function setTrainInlineMsg(text, isErr = false) {
  const el = $('trainSyncMsg');
  if (!el) return;
  if (!text) {
    el.classList.add('hidden');
    el.textContent = '';
    el.classList.remove('is-err');
    return;
  }
  el.classList.remove('hidden');
  el.classList.toggle('is-err', Boolean(isErr));
  el.textContent = text;
}

/* ==================== 顶部单行存储摘要 + 存储与目录管理弹窗 ==================== */
function renderTrainStorageSummary(dbOverride = null) {
  if (dbOverride && typeof dbOverride === 'object') {
    TRAIN_DB_CACHE = { ...(TRAIN_DB_CACHE || {}), ...dbOverride };
  }
  const st = TRAIN_STORAGE;
  const db = TRAIN_DB_CACHE || OVERVIEW?.training_db || null;
  const pathStr = (st && st.training_db_dir) || (db && db.training_db_dir) || '';
  const isCustom = st ? Boolean(st.is_custom_dir) : (db ? !db.is_default : false);
  const enabled = st ? Boolean(st.training_db_enabled) : (db ? Boolean(db.enabled) : true);

  if ($('trainDbPathText')) {
    $('trainDbPathText').textContent = pathStr || '默认项目内 data/';
    $('trainDbPathText').title = pathStr ? `${pathStr}（${isCustom ? '自定义目录' : '默认项目内 data/'}）` : '默认项目内 data/';
  }
  if ($('trainDbPathKind')) {
    $('trainDbPathKind').textContent = isCustom ? '自定义' : '默认';
    $('trainDbPathKind').className = `badge ${isCustom ? 'ok' : 'muted'} train-storage-kind`;
  }
  if ($('chkTrainDbEnabled')) {
    $('chkTrainDbEnabled').checked = enabled;
  }

  let totalReviewed = null;
  if (st && Number.isFinite(Number(st.total_reviewed))) {
    totalReviewed = Number(st.total_reviewed);
  } else if (TRAIN_DATA?.modules?.length) {
    totalReviewed = TRAIN_DATA.modules.reduce((acc, m) => acc + Number(m.dataset?.reviewed || 0), 0);
  } else if (db?.counts) {
    totalReviewed = Object.values(db.counts).reduce((acc, v) => acc + Number(v || 0), 0);
  }
  if ($('trainStorageTotalReviewed')) {
    $('trainStorageTotalReviewed').textContent = totalReviewed === null ? '已审 --' : `已审 ${fmtTrainInt(totalReviewed)}`;
  }

  if ($('trainStorageTotalSize')) {
    if (st && Number.isFinite(Number(st.total_bytes))) {
      $('trainStorageTotalSize').textContent = fmtTrainBytes(st.total_bytes);
      const bd = st.breakdown || {};
      if ($('trainStorageSizePill')) {
        $('trainStorageSizePill').title =
          `总占用 ${fmtTrainBytes(st.total_bytes)}（data: ${fmtTrainBytes(bd.data?.bytes)} · train: ${fmtTrainBytes(bd.train?.bytes)} · models: ${fmtTrainBytes(bd.models?.bytes)}）`;
      }
    } else if (TRAIN_STORAGE_ERR) {
      $('trainStorageTotalSize').textContent = '统计暂不可用';
    } else {
      $('trainStorageTotalSize').textContent = '统计中...';
    }
  }

  const reclaimBytes = Number(st?.cleanable?.total_reclaimable_bytes || 0);
  if ($('trainStorageReclaimTag')) {
    if (reclaimBytes > 0) {
      $('trainStorageReclaimTag').classList.remove('hidden');
      $('trainStorageReclaimTag').textContent = `可清理 ${fmtTrainBytes(reclaimBytes)}`;
      $('trainStorageReclaimTag').style.cursor = 'pointer';
    } else {
      $('trainStorageReclaimTag').classList.add('hidden');
    }
  }
}

function updateStorageReclaimPreview() {
  const cl = TRAIN_STORAGE?.cleanable || null;
  let bytes = 0;
  let count = 0;
  if (cl) {
    if ($('chkCleanFailedRuns')?.checked) {
      bytes += Number(cl.failed_runs?.bytes || 0);
      count += Number(cl.failed_runs?.count || 0);
    }
    if ($('chkCleanStaleLastPt')?.checked) {
      bytes += Number(cl.stale_last_pt?.bytes || 0);
      count += Number(cl.stale_last_pt?.count || 0);
    }
    if ($('chkCleanDupCandidates')?.checked) {
      bytes += Number(cl.duplicate_candidates?.bytes || 0);
      count += Number(cl.duplicate_candidates?.count || 0);
    }
  }
  if ($('storageReclaimPreview')) {
    $('storageReclaimPreview').textContent = `${fmtTrainBytes(bytes)}（${count} 项）`;
  }
  if ($('btnRunStorageClean')) {
    $('btnRunStorageClean').disabled = !cl || count <= 0;
  }
}

function renderStorageModal(syncInput = false) {
  const st = TRAIN_STORAGE;
  const db = TRAIN_DB_CACHE || OVERVIEW?.training_db || null;
  const pathStr = (st && st.training_db_dir) || (db && db.training_db_dir) || '';
  const isCustom = st ? Boolean(st.is_custom_dir) : (db ? !db.is_default : false);

  if (syncInput && $('storageDirInput')) {
    $('storageDirInput').value = pathStr;
  }
  if ($('storageDirModeTag')) {
    $('storageDirModeTag').textContent = isCustom ? '当前使用自定义目录' : '当前使用默认项目内 data/';
  }

  const fbNotice = $('storageFallbackNotice');
  if (fbNotice) {
    if (TRAIN_STORAGE_ERR && !st) {
      fbNotice.classList.remove('hidden');
      fbNotice.textContent = `存储统计接口暂不可用（${TRAIN_STORAGE_ERR}），仍可保存/切换目录，或稍后点击「重新统计」。`;
    } else {
      fbNotice.classList.add('hidden');
      fbNotice.textContent = '';
    }
  }

  if ($('storageModalTotalBadge')) {
    if (st && Number.isFinite(Number(st.total_bytes))) {
      $('storageModalTotalBadge').textContent = `总占用 ${fmtTrainBytes(st.total_bytes)}`;
      $('storageModalTotalBadge').className = 'badge ok';
    } else {
      $('storageModalTotalBadge').textContent = TRAIN_STORAGE_ERR ? '未连接存储统计' : '统计中...';
      $('storageModalTotalBadge').className = 'badge muted';
    }
  }

  const bd = st?.breakdown || {};
  const dataBd = bd.data || {};
  const trainBd = bd.train || {};
  const modelsBd = bd.models || {};

  if ($('storageDataSize')) $('storageDataSize').textContent = st ? fmtTrainBytes(dataBd.bytes) : '--';
  if ($('storageDataMeta')) {
    $('storageDataMeta').textContent = st
      ? `${fmtTrainInt(dataBd.file_count || 0)} 个文件 · 共已审 ${fmtTrainInt(st.total_reviewed || 0)}`
      : (db?.counts ? `已审概览：M1 ${db.counts.m1 || 0} / M2 ${db.counts.m2 || 0} / M3 ${db.counts.m3 || 0} / M4 ${db.counts.m4 || 0}` : '等待统计...');
  }
  if ($('storageDataTasks')) {
    const tasksMap = dataBd.tasks || {};
    const pills = TRAIN_TASK_ORDER.map(tk => {
      const info = tasksMap[tk];
      if (!info) return '';
      const label = tk === 'choice' ? '涂卡' : tk.toUpperCase();
      return `<span class="storage-task-pill" title="${esc(TRAIN_TASK_UI[tk].short)}：已审 ${info.reviewed || 0} / 总计 ${info.total || 0}">${esc(label)} ${fmtTrainBytes(info.bytes)} (${info.reviewed || 0})</span>`;
    }).filter(Boolean);
    $('storageDataTasks').innerHTML = pills.join('');
  }

  if ($('storageTrainSize')) $('storageTrainSize').textContent = st ? fmtTrainBytes(trainBd.bytes) : '--';
  if ($('storageTrainMeta')) {
    $('storageTrainMeta').textContent = st
      ? `${trainBd.run_count || 0} 次记录 · 失败 ${trainBd.failed_run_count || 0} · 冗余 last.pt ${trainBd.stale_last_pt_count || 0}`
      : '等待统计...';
  }

  if ($('storageModelsSize')) $('storageModelsSize').textContent = st ? fmtTrainBytes(modelsBd.bytes) : '--';
  if ($('storageModelsMeta')) {
    $('storageModelsMeta').textContent = st
      ? `候补权重 ${modelsBd.candidate_count || 0} 个 · 受保护权重 ${modelsBd.protected_count || 0} 个`
      : '等待统计...';
  }

  if ($('storageProtectedSummary')) {
    const pCount = Array.isArray(st?.protected_weights) ? st.protected_weights.length : Number(modelsBd.protected_count || 0);
    const txt = pCount > 0
      ? `已锁定保护 ${pCount} 个线上权重与回退备份点，清理操作强制跳过绝不误删。`
      : '强制保护当前线上权重与上一版回退点，清理操作绝不误删。';
    $('storageProtectedSummary').innerHTML = `${uiIcon('shieldCheck', 'ui-ico-xs')}<span>${esc(txt)}</span>`;
  }

  const cl = st?.cleanable || {};
  if ($('cleanFailedMeta')) {
    const f = cl.failed_runs || {};
    $('cleanFailedMeta').textContent = `${f.count || 0} 项 · ${fmtTrainBytes(f.bytes || 0)}`;
  }
  if ($('cleanLastPtMeta')) {
    const lp = cl.stale_last_pt || {};
    $('cleanLastPtMeta').textContent = `${lp.count || 0} 项 · ${fmtTrainBytes(lp.bytes || 0)}`;
  }
  if ($('cleanDupMeta')) {
    const dp = cl.duplicate_candidates || {};
    $('cleanDupMeta').textContent = `${dp.count || 0} 项 · ${fmtTrainBytes(dp.bytes || 0)}`;
  }

  updateStorageReclaimPreview();
}

async function refreshTrainStorage(force = false) {
  if (!OVERVIEW?.is_host) return null;
  if (STORAGE_INFLIGHT) return TRAIN_STORAGE;
  if (!force && TRAIN_STORAGE && (Date.now() - STORAGE_LAST_FETCH_AT) < 15000) {
    renderTrainStorageSummary();
    return TRAIN_STORAGE;
  }
  STORAGE_INFLIGHT = true;
  try {
    const res = await api('/api/train/storage');
    if (res && res.ok) {
      TRAIN_STORAGE = res;
      TRAIN_STORAGE_ERR = '';
      STORAGE_LAST_FETCH_AT = Date.now();
    } else {
      TRAIN_STORAGE_ERR = (res && res.error) || '返回格式异常';
    }
  } catch (err) {
    TRAIN_STORAGE_ERR = err.message || '请求失败';
  } finally {
    STORAGE_INFLIGHT = false;
    renderTrainStorageSummary();
    if ($('storageManageModal')?.open) renderStorageModal(false);
    if (TRAIN_DATA) renderStep3Runs(getSelectedTrainModule());
  }
  return TRAIN_STORAGE;
}

function setStorageDirStatus(msg, isErr = false) {
  const el = $('storageDirStatus');
  if (!el) return;
  if (!msg) {
    el.classList.add('hidden');
    el.textContent = '';
    el.classList.remove('is-err');
    return;
  }
  el.classList.remove('hidden');
  el.classList.toggle('is-err', Boolean(isErr));
  el.textContent = msg;
}

async function openStorageModal() {
  const dlg = $('storageManageModal');
  if (!dlg) return;
  setStorageDirStatus('');
  if ($('storageCleanMsg')) $('storageCleanMsg').textContent = '';
  renderStorageModal(true);
  if (!dlg.open) dlg.showModal();
  await refreshTrainStorage(true);
  renderStorageModal(true);
}

/* ==================== 唯一顶部 5 卡模型切换栏 ==================== */
function renderModuleSwitcher(data) {
  const host = $('trainModuleSwitcher');
  if (!host) return;
  const modsByTask = {};
  (data.modules || []).forEach(m => { modsByTask[m.task] = m; });
  const job = data.train_job || {};
  const runningTask = job.running ? job.task : '';

  host.innerHTML = TRAIN_TASK_ORDER.map(task => {
    const m = modsByTask[task];
    const ui = TRAIN_TASK_UI[task] || { short: task.toUpperCase(), role: '', unit: '张' };
    const ds = m?.dataset || {};
    const reviewed = Number(ds.reviewed || 0);
    const total = Number(ds.total_images || 0);
    const apiPend = Number(ds.api_pending || 0);
    const pending = task === 'choice'
      ? Math.max(0, total - reviewed)
      : Number(ds.pending ?? Math.max(0, total - reviewed - Number(ds.special || 0)));
    const isActive = task === SELECTED_TRAIN_TASK;
    const isRunning = runningTask === task;

    let badgeHtml = '';
    if (isRunning) {
      badgeHtml = `<span class="badge warn">训练中</span>`;
    } else if (apiPend > 0) {
      badgeHtml = `<span class="badge warn" title="API 伪标注待审 ${apiPend} 张">+API待审 ${apiPend}</span>`;
    } else if (pending > 0 && task !== 'choice') {
      badgeHtml = `<span class="badge warn" title="待核查/待标注 ${pending} 张">+待审 ${pending}</span>`;
    } else if (task === 'choice') {
      badgeHtml = `<span class="badge ${ds.ready ? 'ok' : 'muted'}">${ds.ready ? '可选 · 就绪' : '可选'}</span>`;
    } else if (ds.ready) {
      badgeHtml = `<span class="badge ok">就绪</span>`;
    } else {
      badgeHtml = `<span class="badge warn">待补样本</span>`;
    }

    const verLabel = m
      ? (m.current_exists ? m.current_weight : '未部署 · 自动首训')
      : '--';

    return `
      <button type="button" class="train-mod-tab ${isActive ? 'active' : ''} ${isRunning ? 'is-running' : ''}" data-task="${esc(task)}" role="tab" aria-selected="${isActive ? 'true' : 'false'}">
        <div class="train-mod-tab-top">
          <span class="train-mod-name">${esc(ui.short)}</span>
          ${badgeHtml}
        </div>
        <div class="train-mod-role">${esc(ui.role)}</div>
        <div class="train-mod-tab-foot">
          <span class="train-mod-count">已审 ${fmtTrainInt(reviewed)}</span>
          <span class="train-mod-ver" title="${esc(m?.current_weight || verLabel)}">${esc(verLabel)}</span>
        </div>
      </button>
    `;
  }).join('');

  host.querySelectorAll('.train-mod-tab').forEach(btn => {
    btn.onclick = () => selectTrainTask(btn.dataset.task);
  });
}

/* ==================== 第 ① 步：数据就绪 ==================== */
function renderStep1Data(mod, data) {
  if (!mod) return;
  const task = mod.task;
  const ds = mod.dataset || {};
  const ui = TRAIN_TASK_UI[task] || { short: task.toUpperCase(), role: '', unit: '张' };
  const isChoice = task === 'choice';

  if ($('trainStep1ModBadge')) $('trainStep1ModBadge').textContent = mod.name || ui.short;
  if ($('trainStep1ModDesc')) $('trainStep1ModDesc').textContent = mod.desc || ui.role;
  if ($('trainDataReadyBadge')) {
    $('trainDataReadyBadge').className = `badge ${ds.ready ? 'ok' : 'warn'}`;
    $('trainDataReadyBadge').textContent = ds.ready ? '可入训' : '样本不足';
  }

  const reviewed = Number(ds.reviewed || 0);
  const total = Number(ds.total_images || 0);
  const oldRev = Number(ds.old_reviewed || 0);
  const newRev = Number(ds.new_reviewed || 0);
  const apiPend = Number(ds.api_pending || 0);
  const yoloPend = Number(ds.yolo_pending || 0);
  const unboxed = Number(ds.unboxed || 0);
  const pending = isChoice ? Math.max(0, total - reviewed) : Number(ds.pending ?? (apiPend + yoloPend + unboxed));

  if ($('trainStatReviewed')) $('trainStatReviewed').textContent = fmtTrainInt(reviewed);
  if ($('trainStatTotalSub')) $('trainStatTotalSub').textContent = `总计 ${fmtTrainInt(total)} ${ui.unit}`;

  if ($('trainStatOldNew')) {
    $('trainStatOldNew').textContent = isChoice ? `${fmtTrainInt(reviewed)} / ${fmtTrainInt(total)}` : `${fmtTrainInt(oldRev)} / ${fmtTrainInt(newRev)}`;
  }
  if ($('trainStatSplitSub')) {
    $('trainStatSplitSub').textContent = isChoice
      ? '涂卡 CNN 独立训练库'
      : (oldRev > 0 ? '历史基线 / 新增回流' : '首次累积样本库');
  }

  if ($('trainStatPending')) $('trainStatPending').textContent = fmtTrainInt(pending);
  if ($('trainStatPendingBox')) $('trainStatPendingBox').classList.toggle('is-warn', pending > 0 && !isChoice);
  if ($('trainStatPendingSub')) {
    if (isChoice) {
      $('trainStatPendingSub').textContent = pending > 0 ? `未核对 ${fmtTrainInt(pending)} 条` : '已全部核对';
    } else {
      const parts = [];
      if (apiPend > 0) parts.push(`API伪 ${apiPend}`);
      if (yoloPend > 0) parts.push(`YOLO待审 ${yoloPend}`);
      if (unboxed > 0) parts.push(`未标 ${unboxed}`);
      $('trainStatPendingSub').textContent = parts.length ? parts.join(' · ') : '当前无待审图';
    }
  }

  if ($('trainStatWeight')) {
    $('trainStatWeight').textContent = mod.current_exists ? mod.current_weight : '未部署';
    $('trainStatWeight').title = mod.current_weight || '';
  }
  if ($('trainStatWeightSub')) {
    if (mod.current_exists) {
      $('trainStatWeightSub').textContent = mod.has_rollback ? '线上运行中 · 支持回退' : '线上运行中';
    } else if (mod.pretrained_exists) {
      $('trainStatWeightSub').textContent = `自动用 ${mod.pretrained_weight} 底座首训`;
    } else {
      $('trainStatWeightSub').textContent = '请先在运行环境解压权重';
    }
  }

  // 智能上下文下一步提示 & 操作按钮显隐与主次高亮
  const activeBatch = data?.active_batch || OVERVIEW?.active_batch || null;
  const hasRec = Boolean(activeBatch && activeBatch.has_recognition);
  const m3Mod = (data?.modules || []).find(x => x.task === 'm3');
  const m3Rev = Number(m3Mod?.dataset?.reviewed || 0);

  const btnSync = $('btnSyncBatchTrain');
  const btnPrepM4 = $('btnPrepareM4');
  const btnAnnot = $('btnGoAnnotateSelected');
  const btnChoice = $('btnOpenChoiceFromTrain');

  if (btnSync) btnSync.classList.toggle('hidden', isChoice);
  if (btnPrepM4) btnPrepM4.classList.toggle('hidden', task !== 'm4');
  if (btnAnnot) btnAnnot.classList.toggle('hidden', isChoice);
  if (btnChoice) btnChoice.classList.toggle('hidden', !isChoice);

  [btnSync, btnPrepM4, btnAnnot, btnChoice].forEach(b => {
    if (!b) return;
    b.classList.remove('primary');
  });

  let hintText = '';
  if (isChoice) {
    hintText = ds.ready
      ? `涂卡 CNN 已有 ${fmtTrainInt(reviewed)} 条已核对样本，可直接微调；一般涂卡模型较稳定，按需训练即可。`
      : `涂卡 CNN 需至少 50 条已核对样本（当前 ${fmtTrainInt(reviewed)} 条），请先去 8905 核对涂卡。`;
    if (btnChoice && !ds.ready) btnChoice.classList.add('primary');
  } else if (apiPend > 0) {
    hintText = `${ui.short} 有 ${apiPend} 张 API 伪标注待人工确认，建议先去 8900 核查转正后再训练。`;
    if (btnAnnot) btnAnnot.classList.add('primary');
  } else if (task === 'm4' && reviewed < 30 && m3Rev > 0) {
    hintText = `检测到 M3 已有 ${fmtTrainInt(m3Rev)} 张已审大题框，可一键从 M3 切出 M4 单题裁图再补标。`;
    if (btnPrepM4) btnPrepM4.classList.add('primary');
  } else if (hasRec) {
    hintText = `当前批次「${activeBatch.batch_id}」已完成识别，若在 8904 有新确认页面可一键同步回流至训练库。`;
    if (btnSync) btnSync.classList.add('primary');
  } else if (pending > 0) {
    hintText = `${ui.short} 还有 ${pending} 张未审图片，可前往 8900 核查补齐后扩大训练集。`;
    if (btnAnnot) btnAnnot.classList.add('primary');
  } else if (ds.ready) {
    hintText = `${ui.short} 已审 ${fmtTrainInt(reviewed)} 张，数据就绪，可直接进入第 ② 步启动训练。`;
  } else {
    hintText = `${ui.short} 已审样本较少（${reviewed} 张），请先同步已审批次或前往 8900 标框核查。`;
    if (btnAnnot) btnAnnot.classList.add('primary');
  }

  if ($('trainDataHintText')) $('trainDataHintText').textContent = hintText;
  if ($('btnGoAnnotateLabel')) {
    $('btnGoAnnotateLabel').textContent = apiPend > 0
      ? `去 8900 核查 API 伪 (${apiPend})`
      : (pending > 0 ? `去 8900 核查 (${pending})` : '去 8900 查框');
  }

  // 离线预标注折叠抽屉（仅作用于当前所选 YOLO 模块，无重复模块选择下拉框）
  const preDrawer = $('drawerLegacyPrelabel');
  if (preDrawer) {
    preDrawer.classList.toggle('hidden', isChoice);
    if (!isChoice) {
      const isVlm = mod.default_prelabel === 'vlm_api';
      if ($('prelabelDrawerTitle')) {
        $('prelabelDrawerTitle').textContent = `离线批量预标注（当前模块：${ui.short} · 存量未审图）`;
      }
      if ($('prelabelEngineTag')) {
        $('prelabelEngineTag').textContent = isVlm ? 'VLM API 伪标注' : '本地 YOLO 预标注（免费）';
      }
      if ($('prelabelMaxCostWrap')) {
        $('prelabelMaxCostWrap').classList.toggle('hidden', !isVlm);
      }
      if ($('prelabelM3Opts')) {
        $('prelabelM3Opts').classList.toggle('hidden', task !== 'm3');
      }
      if ($('prelabelModeDesc')) {
        $('prelabelModeDesc').textContent = isVlm
          ? `${ui.short} 将调用 VLM API 对存量未审图生成虚线琥珀伪标注，绝不覆盖已审图，仅经 8900 人工审核后入训。`
          : `${ui.short} 将免费使用本地 YOLO 权重对存量未审图生成预标注框，绝不覆盖已审图。`;
      }
    }
  }

  const pjob = data?.prelabel_job || {};
  const pRunning = Boolean(pjob.running);
  const tRunning = Boolean(data?.train_job?.running);
  if ($('btnStartPrelabel')) {
    $('btnStartPrelabel').disabled = pRunning || tRunning;
    $('btnStartPrelabel').innerHTML = pRunning
      ? `${uiIcon('loader', 'ui-ico-xs')}<span>预标注中 (${esc((pjob.task || '').toUpperCase())})...</span>`
      : `${uiIcon('sparkles', 'ui-ico-xs')}<span>启动 ${esc(ui.short)} 预标注</span>`;
  }
  if ($('btnStopPrelabel')) $('btnStopPrelabel').classList.toggle('hidden', !pRunning);
  if ($('prelabelProgressWrap')) {
    const showP = pRunning || Boolean(pjob.message);
    $('prelabelProgressWrap').classList.toggle('hidden', !showP);
    if (showP) {
      const ptot = Number(pjob.total || 0);
      const pdone = Number(pjob.done || 0);
      const ppct = ptot > 0 ? Math.min(100, Math.round((pdone / ptot) * 100)) : (pRunning ? 8 : 0);
      if ($('prelabelProgBar')) $('prelabelProgBar').style.width = `${ppct}%`;
      if ($('prelabelProgressLabel')) {
        $('prelabelProgressLabel').textContent = `${(pjob.task || '').toUpperCase()} (${pjob.engine === 'vlm_api' ? 'VLM API 伪标注' : '本地 YOLO'}) · ${pdone}/${ptot} 张`;
      }
      if ($('prelabelCostLabel')) {
        const cap = Number(pjob.max_cost_cny || 0) > 0 ? ` / 预算 ¥${Number(pjob.max_cost_cny).toFixed(2)}` : '';
        $('prelabelCostLabel').textContent = `出框 ${pjob.total_boxes || 0} 个 · 花费 ¥${Number(pjob.cost_cny || 0).toFixed(4)}${cap}`;
      }
      if ($('prelabelMsgLine')) $('prelabelMsgLine').textContent = pjob.message || '';
    }
  }
}

/* ==================== 第 ② 步：启动训练与双模策略 ==================== */
const REGIME_LABELS = {
  small_data_finetune: '小样本防遗忘微调',
  replay_finetune: '历史回放防遗忘微调',
  history_finetune: '全历史库温和微调',
  cold_start_coco: '自动冷启动 COCO 首训',
  coco_retrain: 'COCO 底座全量重训',
  cnn_finetune: '涂卡 CNN 微调',
};

function getPresetForMode(mod, mode) {
  const rec = mod?.strategy_recommendation || {};
  const modeInfo = rec.modes?.[mode] || rec.modes?.finetune || {};
  const presets = modeInfo.presets || {};
  const sampling = modeInfo.sampling || {};
  const hw = TRAIN_DATA?.hardware || {};
  const isCuda = $('trainDeviceSelect')?.value !== 'cpu' && Boolean(hw.cuda);
  return {
    epochs: presets.epochs ?? mod?.default_epochs ?? 25,
    lr: presets.lr0 ?? mod?.default_lr ?? 0.0001,
    freeze: presets.freeze ?? 0,
    batch: isCuda ? (mod?.default_batch_gpu || 4) : (mod?.default_batch_cpu || 2),
    imgsz: mod?.default_imgsz || 1024,
    replay_ratio: sampling.replay_ratio ?? 2,
    new_sample_repeat: sampling.new_sample_repeat ?? 1,
    scale: presets.scale ?? 0,
    translate: presets.translate ?? 0,
    degrees: presets.degrees ?? 0,
  };
}

function syncAdvInputsFromStrategy(mod, mode, forceReset = false) {
  if (!mod) return;
  const p = getPresetForMode(mod, mode);
  const setVal = (key, id, val) => {
    const el = $(id);
    if (!el) return;
    if (forceReset || !TRAIN_ADV_DIRTY.has(key)) {
      el.value = String(val);
    }
  };
  setVal('epochs', 'trainEpochs', p.epochs);
  setVal('lr', 'trainLr', p.lr);
  setVal('freeze', 'trainFreeze', p.freeze);
  setVal('batch', 'trainBatch', p.batch);
  setVal('imgsz', 'trainImgsz', p.imgsz);
  setVal('replay_ratio', 'trainReplayRatio', p.replay_ratio);
  setVal('new_sample_repeat', 'trainNewSampleRepeat', p.new_sample_repeat);
  setVal('scale', 'trainScale', p.scale);
  setVal('translate', 'trainTranslate', p.translate);
  setVal('degrees', 'trainDegrees', p.degrees);
  if (forceReset && $('trainPurpose')) {
    $('trainPurpose').value = mode === 'coco_retrain' ? 'COCO全量重训' : '工作台微调';
  }
  updateTrainParamPreview();
}

function updateTrainParamPreview() {
  const mod = getSelectedTrainModule();
  const isYolo = !mod || mod.kind === 'yolo';
  const ep = $('trainEpochs')?.value || '-';
  const bs = $('trainBatch')?.value || '-';
  const lr = $('trainLr')?.value || '-';
  const fr = $('trainFreeze')?.value || '0';
  const customTag = TRAIN_ADV_DIRTY.size > 0 ? '已自定义 · ' : '策略默认 · ';
  if ($('trainParamPreview')) {
    $('trainParamPreview').textContent = isYolo
      ? `${customTag}${ep} 轮 · LR ${lr} · Freeze ${fr} · Batch ${bs}`
      : `${customTag}${ep} 轮 · LR ${lr} · Batch ${bs}`;
  }
}

function buildStrategyPayload() {
  const task = SELECTED_TRAIN_TASK;
  const mod = getSelectedTrainModule();
  const isYolo = !mod || mod.kind === 'yolo';
  const trainMode = getSelectedTrainMode(task);
  const payload = {
    task,
    train_mode: trainMode,
    device: $('trainDeviceSelect')?.value || undefined,
    purpose: ($('trainPurpose')?.value || '').trim() || (trainMode === 'coco_retrain' ? 'COCO全量重训' : '工作台微调'),
  };
  const numIfDirty = (key, id, asInt = false) => {
    if (!TRAIN_ADV_DIRTY.has(key)) return;
    const raw = ($(id)?.value || '').trim();
    if (!raw) return;
    const v = asInt ? parseInt(raw, 10) : Number(raw);
    if (Number.isFinite(v)) payload[key] = v;
  };
  numIfDirty('epochs', 'trainEpochs', true);
  numIfDirty('lr', 'trainLr', false);
  numIfDirty('batch', 'trainBatch', true);
  if (isYolo) {
    numIfDirty('freeze', 'trainFreeze', true);
    numIfDirty('imgsz', 'trainImgsz', true);
    numIfDirty('replay_ratio', 'trainReplayRatio', false);
    numIfDirty('new_sample_repeat', 'trainNewSampleRepeat', true);
    numIfDirty('scale', 'trainScale', false);
    numIfDirty('translate', 'trainTranslate', false);
    numIfDirty('degrees', 'trainDegrees', false);
  }
  return payload;
}

function renderPreviewSummaryLine(mod, previewData = null) {
  const el = $('trainPreviewText');
  if (!el || !mod) return;
  const mode = getSelectedTrainMode(mod.task);
  const isYolo = mod.kind === 'yolo';
  const ds = previewData?.dataset || mod.dataset || {};
  const strat = previewData?.strategy || null;
  const hp = strat?.hyperparams || getPresetForMode(mod, mode);
  const samp = strat?.sampling || mod.strategy_recommendation?.modes?.[mode]?.sampling || {};
  const devRaw = previewData?.effective_device || $('trainDeviceSelect')?.value || 'cpu';
  const devText = devRaw === 'cpu' ? 'CPU' : `GPU:${devRaw}`;
  const effBatch = previewData?.effective_batch || $('trainBatch')?.value || mod.default_batch_gpu || 4;
  const effEpochs = hp.epochs ?? $('trainEpochs')?.value ?? mod.default_epochs;
  const effLr = hp.lr0 ?? hp.lr ?? $('trainLr')?.value ?? mod.default_lr;

  const parts = [];
  if (!isYolo) {
    parts.push(`样本：已核对 ${fmtTrainInt(ds.reviewed || 0)} 条`);
  } else if (samp.replay_enabled && (samp.old_train_available || 0) > 0) {
    const rep = samp.new_sample_repeat || 1;
    parts.push(`样本配比：历史回放（${samp.replay_ratio || 2}:1）+ 新增×${rep}（库内老 ${fmtTrainInt(ds.old_reviewed || 0)} / 新 ${fmtTrainInt(ds.new_reviewed || 0)}）`);
  } else {
    parts.push(`样本：已审 ${fmtTrainInt(ds.reviewed || 0)} 张`);
  }

  parts.push(`${effEpochs} 轮`);
  parts.push(`LR ${effLr}`);
  if (isYolo) {
    const fr = hp.freeze ?? $('trainFreeze')?.value ?? 0;
    parts.push(`Freeze ${fr}`);
    parts.push(`imgsz ${previewData?.effective_imgsz || $('trainImgsz')?.value || 1024}`);
  }
  parts.push(`Batch ${effBatch}`);
  parts.push(devText);

  if (strat?.cold_start_fallback) {
    parts.unshift('自动冷启动回退 COCO');
  }
  el.textContent = parts.join(' · ');

  const regimeKey = strat?.regime || (mode === 'coco_retrain' ? 'coco_retrain' : mod.strategy_recommendation?.recommended_regime || 'small_data_finetune');
  if ($('trainStep2RegimeBadge')) {
    $('trainStep2RegimeBadge').textContent = REGIME_LABELS[regimeKey] || (mode === 'coco_retrain' ? 'COCO 全量重训' : '防遗忘微调');
    $('trainStep2RegimeBadge').className = `badge ${strat?.cold_start_fallback ? 'warn' : (mode === 'coco_retrain' ? 'muted' : 'ok')}`;
  }
}

function scheduleStrategyPreview(immediate = false) {
  clearTimeout(PREVIEW_DEBOUNCE_T);
  const run = async () => {
    const mod = getSelectedTrainModule();
    if (!mod || !OVERVIEW?.is_host) return;
    const seq = ++PREVIEW_REQ_SEQ;
    const payload = buildStrategyPayload();
    try {
      const res = await api('/api/train/strategy-preview', {
        method: 'POST',
        body: JSON.stringify(payload),
      });
      if (seq !== PREVIEW_REQ_SEQ) return;
      if (res && res.ok) {
        TRAIN_PREVIEW = res;
        renderPreviewSummaryLine(mod, res);
      }
    } catch (_) {
      if (seq === PREVIEW_REQ_SEQ) renderPreviewSummaryLine(mod, null);
    }
  };
  if (immediate) run();
  else PREVIEW_DEBOUNCE_T = setTimeout(run, 180);
}

function renderStep2Start(mod, data) {
  if (!mod) return;
  const task = mod.task;
  const isYolo = mod.kind === 'yolo';
  const mode = getSelectedTrainMode(task);
  const rec = mod.strategy_recommendation || {};
  const ftInfo = rec.modes?.finetune || {};
  const cocoInfo = rec.modes?.coco_retrain || {};

  // 显示或隐藏 YOLO 专属超参
  document.querySelectorAll('#viewTrain .yolo-only-param').forEach(el => {
    el.classList.toggle('hidden', !isYolo);
  });

  if ($('trainStrategyRecLine')) {
    const headline = rec.headline || '默认防遗忘微调';
    const reason = rec.reason || '';
    $('trainStrategyRecLine').textContent = reason ? `${headline} — ${reason}` : headline;
  }

  // Card A: finetune
  const cardFt = $('strategyCardFinetune');
  if (cardFt) {
    cardFt.classList.toggle('active', mode === 'finetune');
    cardFt.setAttribute('aria-checked', mode === 'finetune' ? 'true' : 'false');
    cardFt.classList.toggle('is-disabled', ftInfo.available === false);
    cardFt.setAttribute('aria-disabled', ftInfo.available === false ? 'true' : 'false');
  }
  if ($('strategyBadgeFinetune')) {
    const isCold = Boolean(ftInfo.will_fallback_to_coco || (isYolo && !mod.current_exists));
    $('strategyBadgeFinetune').textContent = ftInfo.badge || (isCold ? '自动冷启动首训' : '默认推荐');
    $('strategyBadgeFinetune').className = `badge ${isCold ? 'warn' : 'ok'}`;
  }
  if ($('strategySummaryFinetune')) {
    $('strategySummaryFinetune').textContent = ftInfo.summary || '从 current.pt 起步微调，保护老版式不退化。';
  }
  if ($('strategyColdStartNote')) {
    const isCold = isYolo && Boolean(ftInfo.will_fallback_to_coco || !mod.current_exists);
    $('strategyColdStartNote').classList.toggle('hidden', !isCold);
    if (isCold) {
      $('strategyColdStartNote').textContent = `尚无 ${task.toUpperCase()} 线上权重，启动微调时将自动冷启动回退至 ${mod.pretrained_weight || 'COCO 底座'} 安全首训。`;
    }
  }

  // Card B: coco_retrain
  const cardCoco = $('strategyCardCoco');
  const cocoDisabled = !isYolo || cocoInfo.available === false;
  if (cardCoco) {
    cardCoco.classList.toggle('active', !cocoDisabled && mode === 'coco_retrain');
    cardCoco.setAttribute('aria-checked', (!cocoDisabled && mode === 'coco_retrain') ? 'true' : 'false');
    cardCoco.classList.toggle('is-disabled', cocoDisabled);
    cardCoco.setAttribute('aria-disabled', cocoDisabled ? 'true' : 'false');
  }
  if ($('strategyBadgeCoco')) {
    if (!isYolo) {
      $('strategyBadgeCoco').textContent = '仅支持微调';
      $('strategyBadgeCoco').className = 'badge muted';
    } else if (cocoInfo.available === false) {
      $('strategyBadgeCoco').textContent = '缺少预训练底座';
      $('strategyBadgeCoco').className = 'badge warn';
    } else {
      const hasWarn = Boolean(cocoInfo.warning);
      $('strategyBadgeCoco').textContent = cocoInfo.badge || (hasWarn ? '数据偏少慎选' : '可选');
      $('strategyBadgeCoco').className = `badge ${!mod.current_exists ? 'ok' : (hasWarn ? 'warn' : 'muted')}`;
    }
  }
  if ($('strategySummaryCoco')) {
    $('strategySummaryCoco').textContent = !isYolo
      ? '涂卡 CNN 为专用多选分类网络，不支持 YOLO COCO 检测底座重训，仅支持基于当前 CNN 权重微调。'
      : (cocoInfo.summary || '从 COCO 预训练底座全量重训，解锁温和试卷安全几何增强（硬锁 flipud=0）。');
  }
  if ($('strategyCocoWarn')) {
    const warnMsg = !isYolo
      ? ''
      : (cocoInfo.available === false
        ? `未找到预训练底座 ${mod.pretrained_weight || ''}，请先在「运行环境」解压模型权重。`
        : (cocoInfo.warning || ''));
    $('strategyCocoWarn').classList.toggle('hidden', !warnMsg);
    $('strategyCocoWarn').textContent = warnMsg;
  }

  // 同步按钮与实时训练状态
  const job = data?.train_job || {};
  const running = Boolean(job.running);
  const runningOther = running && job.task && job.task !== task;
  if ($('trainOtherJobBanner')) {
    $('trainOtherJobBanner').classList.toggle('hidden', !runningOther);
    if (runningOther) {
      const rUi = TRAIN_TASK_UI[job.task] || { short: (job.task || '').toUpperCase() };
      $('trainOtherJobText').textContent = `后台正在训练 ${rUi.short}（${job.run || ''} · ${job.completed_epochs || 0}/${job.epochs || 0} 轮）`;
    }
  }

  const startBtn = $('btnStartTrain');
  if (startBtn) {
    startBtn.disabled = running;
    if (running) {
      startBtn.innerHTML = `${uiIcon('loader', 'ui-ico-xs')}<span>训练中 (${esc((job.task || '').toUpperCase())})...</span>`;
    } else {
      const ctaText = mode === 'coco_retrain' ? '开始 COCO 重训' : '开始训练';
      startBtn.innerHTML = `${uiIcon('play', 'ui-ico-xs')}<span>${ctaText}</span>`;
    }
  }
  if ($('btnStopTrain')) $('btnStopTrain').classList.toggle('hidden', !running);
  if ($('tabTrainDesc')) $('tabTrainDesc').textContent = running ? `训练 ${(job.task || '').toUpperCase()} 中` : '微调与换权重';

  const hasProg = running || Boolean(job.logs && job.logs.length);
  if ($('trainProgressWrap')) {
    $('trainProgressWrap').classList.toggle('hidden', !hasProg);
    if (hasProg) {
      const ep = Number(job.completed_epochs || 0);
      const totalEp = Math.max(1, Number(job.epochs || 1));
      const pct = Math.min(100, Math.round((ep / totalEp) * 100));
      if ($('trainProgBar')) $('trainProgBar').style.width = `${running ? Math.max(3, pct) : pct}%`;
      if ($('trainProgLabel')) $('trainProgLabel').textContent = `${job.run || ''} · ${ep}/${totalEp} 轮`;
      const mt = job.metrics || {};
      const parts = [];
      if (mt.mAP50 !== undefined) parts.push(`mAP50 ${fmtTrainPct(mt.mAP50)}`);
      if (mt.exact !== undefined) parts.push(`精确 ${fmtTrainPct(mt.exact, 2)}`);
      if (mt.box_loss !== undefined) parts.push(`loss ${mt.box_loss}`);
      if ($('trainProgMetrics')) $('trainProgMetrics').textContent = parts.join(' · ');
    }
  }
  if ($('trainLogBox')) {
    $('trainLogBox').classList.toggle('hidden', !hasProg);
    if (hasProg) {
      $('trainLogBox').textContent = (job.logs || []).slice(-60).join('\n');
      $('trainLogBox').scrollTop = $('trainLogBox').scrollHeight;
    }
  }

  renderPreviewSummaryLine(mod, TRAIN_PREVIEW && TRAIN_PREVIEW.task === task ? TRAIN_PREVIEW : null);
}

/* ==================== 第 ③ 步：版本对比与上线 ==================== */
function getProtectedRunSet() {
  const out = new Set();
  const list = TRAIN_STORAGE?.protected_weights || [];
  list.forEach(item => {
    if (typeof item === 'string') {
      out.add(item);
    } else if (item && typeof item === 'object') {
      if (item.run) out.add(String(item.run));
      if (item.run_id) out.add(String(item.run_id));
      if (item.path) out.add(String(item.path));
    }
  });
  return out;
}

function isRunProtectedFromDelete(runObj, protectedSet) {
  if (runObj.is_deployed) return { locked: true, reason: '当前线上使用中，受保护不可删除' };
  if (runObj.status === 'running') return { locked: true, reason: '正在训练中，请先停止后再操作' };
  if (protectedSet.has(runObj.run) || (runObj.candidate_path && protectedSet.has(runObj.candidate_path))) {
    return { locked: true, reason: '受保护权重或回退点关联记录，禁止删除' };
  }
  return { locked: false, reason: '' };
}

function renderDualValCell(r) {
  const dv = r.dual_val;
  if (!dv || typeof dv !== 'object') {
    return '<span class="muted">无双验证记录</span>';
  }
  const oldV = dv.old_val || dv.baseline_val || null;
  const newV = dv.new_val || null;
  const deltas = dv.deltas || {};
  const rows = [];

  if (oldV && (oldV.mAP50 !== undefined || oldV.exact !== undefined)) {
    const valStr = oldV.mAP50 !== undefined ? `mAP50 ${fmtTrainPct(oldV.mAP50)}` : `精确 ${fmtTrainPct(oldV.exact, 2)}`;
    const dKey = oldV.mAP50 !== undefined ? 'mAP50' : 'exact';
    const dHtml = renderDeltaPillHtml(deltas.old_val?.[dKey]);
    rows.push(`<div class="train-dual-row"><span class="train-dual-tag">老卷</span><strong>${esc(valStr)}</strong>${dHtml}</div>`);
  }
  if (newV && (newV.mAP50 !== undefined || newV.exact !== undefined)) {
    const valStr = newV.mAP50 !== undefined ? `mAP50 ${fmtTrainPct(newV.mAP50)}` : `精确 ${fmtTrainPct(newV.exact, 2)}`;
    const dKey = newV.mAP50 !== undefined ? 'mAP50' : 'exact';
    const dHtml = renderDeltaPillHtml(deltas.new_val?.[dKey]);
    rows.push(`<div class="train-dual-row"><span class="train-dual-tag">新卷</span><strong>${esc(valStr)}</strong>${dHtml}</div>`);
  }
  if (dv.forgetting_alert) {
    rows.push(`<span class="forgetting-alert-chip" title="相对线上权重在老卷基线上出现回退">${uiIcon('alert', 'ui-ico-xs')}<span>老卷回退预警</span></span>`);
  }
  if (!rows.length) {
    return `<span class="muted">${esc(dv.verdict || '暂无双验证指标')}</span>`;
  }
  return `<div class="train-dual-cell">${rows.join('')}</div>`;
}

function renderOverallMetricCell(r) {
  const mt = r.metrics || {};
  const dvOv = r.dual_val?.overall || null;
  const ovDelta = r.dual_val?.deltas?.overall || {};
  const epText = mt.completed_epochs ? `${mt.completed_epochs} 轮` : '';

  if (r.task === 'choice') {
    const exact = dvOv?.exact ?? mt.exact;
    const charAcc = dvOv?.char_acc ?? mt.char_acc;
    if (exact === undefined && !epText) return '<span class="muted">-</span>';
    const dHtml = renderDeltaPillHtml(ovDelta.exact);
    return `
      <div class="train-dual-cell">
        <div class="train-dual-row"><strong>${exact !== undefined ? `精确 ${fmtTrainPct(exact, 2)}` : '-'}</strong>${dHtml}</div>
        <div class="train-run-sub">${[charAcc !== undefined ? `单字符 ${fmtTrainPct(charAcc, 2)}` : '', epText].filter(Boolean).join(' · ') || '-'}</div>
      </div>
    `;
  }

  const map50 = dvOv?.mAP50 ?? mt.mAP50;
  const map95 = dvOv?.mAP50_95 ?? mt.mAP50_95;
  if (map50 === undefined && !epText) return '<span class="muted">-</span>';
  const dHtml = renderDeltaPillHtml(ovDelta.mAP50);
  return `
    <div class="train-dual-cell">
      <div class="train-dual-row"><strong>${map50 !== undefined ? `mAP50 ${fmtTrainPct(map50)}` : '-'}</strong>${dHtml}</div>
      <div class="train-run-sub">${[map95 !== undefined ? `mAP50-95 ${fmtTrainPct(map95)}` : '', epText].filter(Boolean).join(' · ') || '-'}</div>
    </div>
  `;
}

function renderStep3Runs(mod) {
  const tbody = $('trainRunsBody');
  if (!tbody || !TRAIN_DATA) return;
  const task = SELECTED_TRAIN_TASK;
  const ui = TRAIN_TASK_UI[task] || { short: task.toUpperCase() };
  const runs = (TRAIN_DATA.runs || []).filter(r => r.task === task);
  const protectedSet = getProtectedRunSet();

  if ($('trainStep3CountBadge')) {
    $('trainStep3CountBadge').textContent = `${runs.length} 条记录`;
  }
  if ($('trainOnlineSummary')) {
    const curW = mod ? mod.current_weight : '-';
    $('trainOnlineSummary').textContent = mod?.current_exists
      ? `${ui.short} 当前线上权重：${curW}${mod.has_rollback ? '（已保留上一版回退点）' : '（启用新权重时自动备份旧版）'}`
      : `${ui.short} 尚未部署线上权重；训练完成并通过检查后可在此一键启用`;
  }
  if ($('btnRollbackSelected')) {
    $('btnRollbackSelected').classList.toggle('hidden', !mod?.has_rollback);
  }

  if (!runs.length) {
    tbody.innerHTML = `<tr><td colspan="5" class="muted train-empty-cell">${esc(ui.short)} 暂无历史训练记录 — 完成第 ② 步训练后，将在此对比老卷基线与新卷表现</td></tr>`;
    return;
  }

  tbody.innerHTML = runs.map(r => {
    const cnt = r.counts || {};
    const coh = r.cohort_counts || {};
    const cntMain = (cnt.train || cnt.val) ? `${cnt.train || 0} / ${cnt.val || 0}` : '-';
    const cohSub = (coh.old_train || coh.new_train)
      ? `旧 ${coh.old_train || 0} · 新 ${coh.new_train || 0}`
      : '';

    const modeBadge = r.train_mode === 'coco_retrain'
      ? '<span class="badge muted">COCO重训</span>'
      : '<span class="badge ok">微调</span>';
    const coldBadge = r.cold_start_fallback
      ? '<span class="badge warn" title="训练时因缺少线上权重自动回退至 COCO 底座">冷启动</span>'
      : '';
    const stBadge = r.is_deployed ? '<span class="badge ok">线上使用中</span>'
      : r.status === 'running' ? '<span class="badge warn">训练中</span>'
      : r.status === 'success' ? '<span class="badge muted">候选就绪</span>'
      : r.status === 'failed' ? `<span class="badge err" title="${esc(r.error || '')}">失败</span>`
      : '<span class="badge muted">未完成</span>';

    const subMeta = [r.purpose, r.started ? String(r.started).slice(0, 16) : '', r.seconds ? `${Math.round(r.seconds)}s` : ''].filter(Boolean).join(' · ');

    const lockInfo = isRunProtectedFromDelete(r, protectedSet);
    const primaryAct = r.is_deployed
      ? (mod?.has_rollback
        ? `<button class="btn xs" type="button" data-rollback-task="${esc(r.task)}" title="将 ${esc(ui.short)} 回退到上一版线上权重">${uiIcon('undo', 'ui-ico-xs')}<span>回退上一版</span></button>`
        : '<span class="muted" style="font-size:11.5px;padding:0 4px">当前线上</span>')
      : (r.can_deploy
        ? `<button class="btn primary xs" type="button" data-deploy-task="${esc(r.task)}" data-deploy-run="${esc(r.run)}">${uiIcon('check', 'ui-ico-xs')}<span>一键启用</span></button>`
        : '');

    const delBtn = `<button class="btn xs ghost" type="button" data-delete-run="${esc(r.run)}" ${lockInfo.locked ? `disabled title="${esc(lockInfo.reason)}"` : 'title="永久删除该废弃训练记录释放磁盘空间"'}>${uiIcon('trash', 'ui-ico-xs')}<span>删除</span></button>`;

    return `
      <tr class="${r.is_deployed ? 'is-deployed-row' : ''}">
        <td>
          <div class="train-run-main">
            <div class="train-run-head">
              <code class="train-run-code">${esc(r.run)}</code>
              ${modeBadge}${coldBadge}${stBadge}
            </div>
            ${subMeta ? `<div class="train-run-sub">${esc(subMeta)}</div>` : ''}
          </div>
        </td>
        <td>
          <div class="train-dual-cell">
            <span>${esc(cntMain)}</span>
            ${cohSub ? `<span class="train-run-sub">${esc(cohSub)}</span>` : ''}
          </div>
        </td>
        <td>${renderOverallMetricCell(r)}</td>
        <td>${renderDualValCell(r)}</td>
        <td class="train-col-actions">
          <div class="train-row-actions">
            ${primaryAct}
            <button class="btn xs ghost" type="button" data-monitor-run="${esc(r.run)}" title="在 8901 中查看训练曲线">${uiIcon('externalLink', 'ui-ico-xs')}<span>监控</span></button>
            ${delBtn}
          </div>
        </td>
      </tr>
    `;
  }).join('');

  tbody.querySelectorAll('[data-deploy-run]').forEach(btn => {
    btn.onclick = async () => {
      const tk = btn.dataset.deployTask;
      const run = btn.dataset.deployRun;
      if (!confirm(`确认将 ${tk.toUpperCase()} 线上权重切换为 ${run}？（自动备份当前旧权重以便随时回退）`)) return;
      btn.disabled = true;
      try {
        const res = await api('/api/train/deploy', { method: 'POST', body: JSON.stringify({ task: tk, run }) });
        showBanner('gui', res.message || '权重已切换上线');
        await refreshTrainOverview(true);
        refreshTrainStorage(true);
      } catch (err) { alert(err.message); }
      finally { btn.disabled = false; }
    };
  });

  tbody.querySelectorAll('[data-rollback-task]').forEach(btn => {
    btn.onclick = () => triggerRollbackTask(btn.dataset.rollbackTask, btn);
  });

  tbody.querySelectorAll('[data-monitor-run]').forEach(btn => {
    btn.onclick = () => openMonitor(btn.dataset.monitorRun);
  });

  tbody.querySelectorAll('[data-delete-run]').forEach(btn => {
    btn.onclick = async () => {
      const runId = btn.dataset.deleteRun;
      if (!runId) return;
      if (!confirm(`确认永久删除训练记录「${runId}」以释放磁盘空间？（受保护线上权重与回退点不受影响）`)) return;
      btn.disabled = true;
      try {
        const res = await api('/api/train/storage/clean', {
          method: 'POST',
          body: JSON.stringify({ run_ids: [runId] }),
        });
        if (res.storage) {
          TRAIN_STORAGE = res.storage;
          STORAGE_LAST_FETCH_AT = Date.now();
          renderTrainStorageSummary();
        }
        const freed = fmtTrainBytes(res.freed_bytes || 0);
        if (!res.deleted_count && Array.isArray(res.skipped) && res.skipped.length) {
          const reason = res.skipped[0]?.reason || '受保护不可删除';
          showBanner('gui', `已跳过 ${runId}：${reason}`);
          btn.disabled = false;
        } else {
          showBanner('gui', `已删除 ${runId}，释放 ${freed}`);
        }
        await refreshTrainOverview(true);
        if (!res.storage) refreshTrainStorage(true);
      } catch (err) {
        alert(err.message);
        btn.disabled = false;
      }
    };
  });
}

async function triggerRollbackTask(task, triggerBtn = null) {
  if (!task) return;
  if (!confirm(`确认将 ${task.toUpperCase()} 回退到上一版线上权重？`)) return;
  if (triggerBtn) triggerBtn.disabled = true;
  try {
    const res = await api('/api/train/rollback', { method: 'POST', body: JSON.stringify({ task }) });
    showBanner('gui', res.message || '已回退到上一版权重');
    await refreshTrainOverview(true);
    refreshTrainStorage(true);
  } catch (err) { alert(err.message); }
  finally { if (triggerBtn) triggerBtn.disabled = false; }
}

/* ==================== 模块 / 策略切换与总渲染 ==================== */
function selectTrainTask(task) {
  if (!TRAIN_TASK_ORDER.includes(task)) return;
  SELECTED_TRAIN_TASK = task;
  sessionStorage.setItem('wbTrainSelectedTask', task);
  TRAIN_ADV_DIRTY = new Set();
  TRAIN_PREVIEW = null;
  if (!TRAIN_DATA) {
    document.querySelectorAll('#trainModuleSwitcher .train-mod-tab').forEach(btn => {
      const act = btn.dataset.task === task;
      btn.classList.toggle('active', act);
      btn.setAttribute('aria-selected', act ? 'true' : 'false');
    });
    return;
  }
  const mod = getSelectedTrainModule();
  renderModuleSwitcher(TRAIN_DATA);
  renderStep1Data(mod, TRAIN_DATA);
  syncAdvInputsFromStrategy(mod, getSelectedTrainMode(task), true);
  renderStep2Start(mod, TRAIN_DATA);
  renderStep3Runs(mod);
  scheduleStrategyPreview(true);
}

function selectTrainMode(mode) {
  const task = SELECTED_TRAIN_TASK;
  if (task === 'choice' && mode === 'coco_retrain') return;
  const mod = getSelectedTrainModule();
  if (mode === 'coco_retrain' && mod?.strategy_recommendation?.modes?.coco_retrain?.available === false) return;
  SELECTED_TRAIN_MODES[task] = mode === 'coco_retrain' ? 'coco_retrain' : 'finetune';
  TRAIN_ADV_DIRTY = new Set();
  TRAIN_PREVIEW = null;
  if (mod) {
    syncAdvInputsFromStrategy(mod, SELECTED_TRAIN_MODES[task], true);
    renderStep2Start(mod, TRAIN_DATA);
    scheduleStrategyPreview(true);
  }
}

function renderTrainOverview(data) {
  const firstLoad = !TRAIN_DATA;
  TRAIN_DATA = data;
  const hw = data.hardware || {};
  if ($('trainHwInfo')) {
    $('trainHwInfo').textContent = hw.cuda ? 'CUDA 混合精度就绪' : 'CPU 模式（建议调小轮数）';
    $('trainHwInfo').className = `badge ${hw.cuda ? 'ok' : 'warn'}`;
  }
  if (firstLoad && $('trainDeviceSelect')) {
    $('trainDeviceSelect').innerHTML = hw.cuda
      ? `<option value="0" selected>GPU: ${esc(hw.gpu_name)}</option><option value="cpu">CPU</option>`
      : `<option value="cpu" selected>CPU</option>`;
  }

  const mod = getSelectedTrainModule() || (data.modules || [])[0] || null;
  if (mod && mod.task !== SELECTED_TRAIN_TASK) {
    SELECTED_TRAIN_TASK = mod.task;
  }

  renderTrainStorageSummary();
  renderModuleSwitcher(data);
  renderStep1Data(mod, data);
  if (firstLoad && mod) {
    syncAdvInputsFromStrategy(mod, getSelectedTrainMode(mod.task), true);
  }
  renderStep2Start(mod, data);
  renderStep3Runs(mod);
  if (firstLoad && mod) {
    scheduleStrategyPreview(true);
  }
}

async function refreshTrainOverview(force = true) {
  if (!OVERVIEW?.is_host) return;
  if (TRAIN_INFLIGHT) return;
  if (!force && TRAIN_DATA && (Date.now() - TRAIN_LAST_FETCH_AT) < 4000 && !TRAIN_DATA.train_job?.running && !TRAIN_DATA.prelabel_job?.running) {
    return;
  }
  TRAIN_INFLIGHT = true;
  try {
    const data = await api('/api/train/overview');
    TRAIN_LAST_FETCH_AT = Date.now();
    renderTrainOverview(data);
    refreshTrainStorage(false);
  } catch (err) {
    if ($('trainHwInfo')) $('trainHwInfo').textContent = '读取失败：' + err.message;
  } finally {
    TRAIN_INFLIGHT = false;
  }
}

async function openMonitor(runName = '', opts = {}) {
  const desktop = isDesktopShell();
  const openInBrowser = Boolean(opts && opts.external);
  const pendingWin = desktop ? null : window.open('about:blank', '_blank');
  try {
    const res = await api('/api/train/monitor', { method: 'POST', body: JSON.stringify({ run: runName }) });
    const wbPort = window.location.port || String(OVERVIEW?.port || 8888);
    const qs = wbPort ? `?wb_port=${encodeURIComponent(wbPort)}` : '';
    const url = `http://${window.location.hostname || '127.0.0.1'}:${res.port}/${qs}`;
    if (desktop) {
      if (openInBrowser) {
        await openExternalUrl(url);
        showBanner('gui', `已在系统浏览器中打开训练监控（端口 ${res.port}）`, 3500);
      } else {
        await navigateInShell(url);
      }
    } else if (pendingWin && !pendingWin.closed) {
      pendingWin.location.href = url;
    } else {
      window.open(url, '_blank');
    }
  } catch (err) {
    if (pendingWin && !pendingWin.closed) pendingWin.close();
    alert(err.message);
  }
}

/* ==================== 事件绑定 ==================== */
if ($('btnOpenStorageManage')) $('btnOpenStorageManage').onclick = openStorageModal;
if ($('trainStorageReclaimTag')) $('trainStorageReclaimTag').onclick = openStorageModal;
if ($('btnCloseStorageModal')) $('btnCloseStorageModal').onclick = () => $('storageManageModal')?.close();
if ($('storageManageModal')) {
  $('storageManageModal').addEventListener('click', e => {
    if (e.target === $('storageManageModal')) $('storageManageModal').close();
  });
}
if ($('btnRefreshStorage')) $('btnRefreshStorage').onclick = () => refreshTrainStorage(true);

if ($('chkTrainDbEnabled')) {
  $('chkTrainDbEnabled').onchange = async () => {
    try {
      const res = await api('/api/training-db', {
        method: 'POST',
        body: JSON.stringify({ training_db_enabled: $('chkTrainDbEnabled').checked }),
      });
      if (OVERVIEW) OVERVIEW.training_db = res;
      if (TRAIN_STORAGE) TRAIN_STORAGE.training_db_enabled = Boolean(res.enabled);
      renderTrainStorageSummary(res);
      showBanner('gui', res.enabled ? '已开启 8904 自动回流样本到训练库' : '已暂停 8904 自动回流');
    } catch (err) { alert(err.message); }
  };
}

if ($('btnOpenTrainDbDir')) {
  $('btnOpenTrainDbDir').onclick = async () => {
    try { await api('/api/training-db/open', { method: 'POST', body: '{}' }); }
    catch (err) { alert(err.message); }
  };
}

async function saveTrainingDbDir(dirVal) {
  setStorageDirStatus('正在保存并切换训练库目录...');
  try {
    const res = await api('/api/training-db', {
      method: 'POST',
      body: JSON.stringify({ training_db_dir: dirVal }),
    });
    if (OVERVIEW) OVERVIEW.training_db = res;
    TRAIN_DB_CACHE = res;
    renderTrainStorageSummary(res);
    setStorageDirStatus(`已生效：${res.training_db_dir}${res.is_default ? '（默认项目内 data/）' : '（自定义路径）'}`);
    showBanner('gui', '训练库目录已更新：' + res.training_db_dir);
    await Promise.all([refreshTrainOverview(true), refreshTrainStorage(true)]);
    renderStorageModal(true);
  } catch (err) {
    setStorageDirStatus('保存失败：' + err.message, true);
    alert(err.message);
  }
}

if ($('btnPickTrainDbDir')) {
  $('btnPickTrainDbDir').onclick = async () => {
    try {
      let chosen = '';
      if (window.pywebview?.api?.pick_folder) {
        const picked = await window.pywebview.api.pick_folder('');
        if (picked && picked.path) chosen = picked.path;
      } else {
        const picked = await api('/api/pick-folder', { method: 'POST', body: '{}' });
        if (picked && picked.path) chosen = picked.path;
      }
      if (chosen) {
        if ($('storageDirInput')) $('storageDirInput').value = chosen;
        await saveTrainingDbDir(chosen);
      }
    } catch (err) { alert(err.message); }
  };
}

if ($('btnSaveStorageDir')) {
  $('btnSaveStorageDir').onclick = () => saveTrainingDbDir(($('storageDirInput')?.value || '').trim());
}
if ($('btnResetStorageDir')) {
  $('btnResetStorageDir').onclick = () => {
    if ($('storageDirInput')) $('storageDirInput').value = '';
    saveTrainingDbDir('');
  };
}

['chkCleanFailedRuns', 'chkCleanStaleLastPt', 'chkCleanDupCandidates'].forEach(id => {
  if ($(id)) $(id).addEventListener('change', updateStorageReclaimPreview);
});

if ($('btnRunStorageClean')) {
  $('btnRunStorageClean').onclick = async () => {
    const payload = {
      clean_failed_runs: Boolean($('chkCleanFailedRuns')?.checked),
      clean_stale_last_pt: Boolean($('chkCleanStaleLastPt')?.checked),
      clean_duplicate_candidates: Boolean($('chkCleanDupCandidates')?.checked),
    };
    const previewTxt = $('storageReclaimPreview')?.textContent || '所选冗余文件';
    if (!confirm(`确认执行一键安全清理？\n预计释放：${previewTxt}\n（受保护的当前线上权重与回退点绝对不会被删除）`)) return;
    $('btnRunStorageClean').disabled = true;
    if ($('storageCleanMsg')) $('storageCleanMsg').textContent = '清理中...';
    try {
      const res = await api('/api/train/storage/clean', {
        method: 'POST',
        body: JSON.stringify(payload),
      });
      if (res.storage) {
        TRAIN_STORAGE = res.storage;
        STORAGE_LAST_FETCH_AT = Date.now();
      }
      const msg = `已清理 ${res.deleted_count || 0} 项，释放 ${fmtTrainBytes(res.freed_bytes || 0)}`;
      if ($('storageCleanMsg')) $('storageCleanMsg').textContent = msg;
      showBanner('gui', msg);
      renderTrainStorageSummary();
      renderStorageModal(false);
      await refreshTrainOverview(true);
      if (!res.storage) await refreshTrainStorage(true);
    } catch (err) {
      if ($('storageCleanMsg')) $('storageCleanMsg').textContent = '清理失败：' + err.message;
      alert(err.message);
    } finally {
      updateStorageReclaimPreview();
    }
  };
}

// 静态切换栏按钮首次绑定（首屏未 fetch 前即可响应切换）
document.querySelectorAll('#trainModuleSwitcher .train-mod-tab').forEach(btn => {
  btn.onclick = () => selectTrainTask(btn.dataset.task);
});

if ($('btnSwitchToRunningTask')) {
  $('btnSwitchToRunningTask').onclick = () => {
    const rt = TRAIN_DATA?.train_job?.task;
    if (rt && TRAIN_TASK_ORDER.includes(rt)) selectTrainTask(rt);
  };
}
if ($('btnOpenMonitorOther')) {
  $('btnOpenMonitorOther').onclick = () => openMonitor(TRAIN_DATA?.train_job?.run || '');
}

// Step 1 操作按钮
if ($('btnSyncBatchTrain')) {
  $('btnSyncBatchTrain').onclick = async () => {
    $('btnSyncBatchTrain').disabled = true;
    setTrainInlineMsg('正在将当前批次已确认审阅标框同步至训练库...');
    try {
      const res = await api('/api/train/sync-batch', { method: 'POST', body: '{}' });
      setTrainInlineMsg(res.message || '同步完成');
      showBanner('gui', res.message || '同步完成');
      await refreshTrainOverview(true);
      refreshTrainStorage(true);
    } catch (err) {
      setTrainInlineMsg('同步失败：' + err.message, true);
      alert(err.message);
    } finally {
      $('btnSyncBatchTrain').disabled = false;
    }
  };
}

if ($('btnPrepareM4')) {
  $('btnPrepareM4').onclick = async () => {
    $('btnPrepareM4').disabled = true;
    setTrainInlineMsg('正在从已审 M3 大题框切出 M4 单题图...');
    try {
      const res = await api('/api/train/prepare-m4', { method: 'POST', body: '{}' });
      setTrainInlineMsg(res.message || 'M4 切图完成');
      showBanner('gui', res.message || 'M4 切图完成');
      await refreshTrainOverview(true);
      refreshTrainStorage(true);
    } catch (err) {
      setTrainInlineMsg('切图失败：' + err.message, true);
      alert(err.message);
    } finally {
      $('btnPrepareM4').disabled = false;
    }
  };
}

function openSelectedAnnotator() {
  const task = SELECTED_TRAIN_TASK;
  if (task === 'choice') {
    openTask('choice', window.location.hostname || '127.0.0.1');
    return;
  }
  const mod = getSelectedTrainModule();
  const apiPend = Number(mod?.dataset?.api_pending || 0);
  openTask('annotate', window.location.hostname || '127.0.0.1', apiPend > 0 ? { m: task, filter: 'api_pending' } : { m: task });
}

if ($('btnGoAnnotateSelected')) $('btnGoAnnotateSelected').onclick = openSelectedAnnotator;
if ($('btnGoAnnotateFromPrelabel')) $('btnGoAnnotateFromPrelabel').onclick = openSelectedAnnotator;

if ($('btnStartPrelabel')) {
  $('btnStartPrelabel').onclick = async () => {
    const task = SELECTED_TRAIN_TASK;
    if (task === 'choice') return;
    const limit = Math.max(0, Number($('prelabelLimit')?.value) || 0);
    const maxCost = Math.max(0, Number($('prelabelMaxCost')?.value) || 0);
    const overwrite = Boolean($('prelabelOverwrite')?.checked);
    const payload = { task, engine: 'auto', limit, max_cost_cny: maxCost, overwrite };
    if (task === 'm3') {
      payload.m3_mode = $('prelabelM3Mode')?.value || 'block_only';
      payload.use_grid = Boolean($('prelabelUseGrid')?.checked);
    }
    const modeNote = (task === 'm3' || task === 'm4')
      ? `将调用 VLM API 为 ${task.toUpperCase()} 未审图生成伪标注（最多 ${limit || '全部'} 张，预算上限 ¥${maxCost || '不限'}）。已审图片受严格保护不会被覆盖，确认启动？`
      : `将免费使用本地 YOLO 权重为 ${task.toUpperCase()} 未审图预标注（不覆盖已审），确认启动？`;
    if (!confirm(modeNote)) return;
    $('btnStartPrelabel').disabled = true;
    try {
      await api('/api/train/prelabel/start', { method: 'POST', body: JSON.stringify(payload) });
      showBanner('gui', `已启动 ${task.toUpperCase()} 预标注`);
      await refreshTrainOverview(true);
    } catch (err) {
      alert(err.message);
      $('btnStartPrelabel').disabled = false;
    }
  };
}

if ($('btnStopPrelabel')) {
  $('btnStopPrelabel').onclick = async () => {
    $('btnStopPrelabel').disabled = true;
    try {
      const res = await api('/api/train/prelabel/stop', { method: 'POST', body: '{}' });
      showBanner('gui', res.message || '正在停止预标注');
      await refreshTrainOverview(true);
    } catch (err) { alert(err.message); }
    finally { $('btnStopPrelabel').disabled = false; }
  };
}

// Step 2 策略与超参事件
if ($('strategyCardFinetune')) $('strategyCardFinetune').onclick = () => selectTrainMode('finetune');
if ($('strategyCardCoco')) $('strategyCardCoco').onclick = () => selectTrainMode('coco_retrain');

if ($('trainDeviceSelect')) {
  $('trainDeviceSelect').onchange = () => {
    const mod = getSelectedTrainModule();
    if (mod) {
      TRAIN_ADV_DIRTY.delete('batch');
      syncAdvInputsFromStrategy(mod, getSelectedTrainMode(mod.task), false);
      scheduleStrategyPreview(true);
    }
  };
}

const ADV_INPUT_MAP = [
  ['epochs', 'trainEpochs'],
  ['lr', 'trainLr'],
  ['freeze', 'trainFreeze'],
  ['batch', 'trainBatch'],
  ['imgsz', 'trainImgsz'],
  ['replay_ratio', 'trainReplayRatio'],
  ['new_sample_repeat', 'trainNewSampleRepeat'],
  ['scale', 'trainScale'],
  ['translate', 'trainTranslate'],
  ['degrees', 'trainDegrees'],
];
ADV_INPUT_MAP.forEach(([key, id]) => {
  const el = $(id);
  if (!el) return;
  const evName = el.tagName === 'SELECT' ? 'change' : 'input';
  el.addEventListener(evName, () => {
    TRAIN_ADV_DIRTY.add(key);
    updateTrainParamPreview();
    scheduleStrategyPreview(false);
  });
});

if ($('btnResetAdvParams')) {
  $('btnResetAdvParams').onclick = () => {
    TRAIN_ADV_DIRTY = new Set();
    const mod = getSelectedTrainModule();
    if (mod) {
      syncAdvInputsFromStrategy(mod, getSelectedTrainMode(mod.task), true);
      scheduleStrategyPreview(true);
    }
  };
}

if ($('btnRefreshTrain')) {
  $('btnRefreshTrain').onclick = () => {
    refreshTrainOverview(true);
    refreshTrainStorage(true);
  };
}
if ($('btnOpenMonitor')) $('btnOpenMonitor').onclick = () => openMonitor(TRAIN_DATA?.train_job?.run || '');

if ($('btnStartTrain')) {
  $('btnStartTrain').onclick = async () => {
    const payload = buildStrategyPayload();
    const ui = TRAIN_TASK_UI[payload.task] || { short: payload.task.toUpperCase() };
    const modeLabel = payload.train_mode === 'coco_retrain' ? 'COCO 底座全量重训' : '防遗忘微调';
    const previewLine = $('trainPreviewText')?.textContent || '';
    if (!confirm(`确认启动 ${ui.short} · ${modeLabel}？\n${previewLine}`)) return;
    $('btnStartTrain').disabled = true;
    try {
      const res = await api('/api/train/start', { method: 'POST', body: JSON.stringify(payload) });
      const fbNote = res.cold_start_fallback ? '（已自动冷启动回退至 COCO 底座）' : '';
      showBanner('gui', `已启动训练：${res.run}${fbNote}`);
      await refreshTrainOverview(true);
    } catch (err) {
      alert(err.message);
      $('btnStartTrain').disabled = false;
    }
  };
}

if ($('btnStopTrain')) {
  $('btnStopTrain').onclick = async () => {
    if (!confirm('确认停止当前训练任务？')) return;
    $('btnStopTrain').disabled = true;
    try {
      const res = await api('/api/train/stop', { method: 'POST', body: '{}' });
      showBanner('gui', res.message || '已停止训练');
      await refreshTrainOverview(true);
    } catch (err) { alert(err.message); }
    finally { $('btnStopTrain').disabled = false; }
  };
}

// Step 3 顶部回退按钮
if ($('btnRollbackSelected')) {
  $('btnRollbackSelected').onclick = () => triggerRollbackTask(SELECTED_TRAIN_TASK, $('btnRollbackSelected'));
}

// 容器尺寸监听，保证两套架构图 SVG 连线永不漂移（转场期间静默跳过，避免 3D 变换中间态强制重排与错位）
if (typeof ResizeObserver !== 'undefined') {
  const ro = new ResizeObserver(() => {
    if (typeof isTransitionActive === 'function' && isTransitionActive()) return;
    if (CURRENT_VIEW === 'check') drawEnvArchConnectors();
    if (CURRENT_VIEW === 'overview') PipeFlow.relayout(true);
  });
  if ($('envArchStage')) ro.observe($('envArchStage'));
  if ($('pipeArchStage')) ro.observe($('pipeArchStage'));
}
