/* ==================== Step 3：方案 C 顶部横向状态树 + 1:1 配对体检 + 4 色画布 + 单图探测 ==================== */
let ROUTING_PLAN = null;
let ROUTING_PAGE = null;
let ROUTING_JOB = null;
let ROUTING_DISTILL_DEFAULTS = null;
let ROUTING_REFS_CACHE = null;

let ROUTING_EXPANDED = false;
let ROUTING_IMG = null;
let ROUTING_IMG_URL = '';
let ROUTING_HOVER_SLOT = '';
let ROUTING_PULSE_SLOT = '';
let ROUTING_AI_PULSE_STAGE = '';
let ROUTING_PULSE_TIMER = null;
let ROUTING_FIT_MODE = 'fit_page'; // 'fit_page' | 'fit_width'
let ROUTING_COMPARE_MODE = 'compare'; // 'compare' | 'api_only' | 'yolo_only'
let ROUTING_SCANNING = false;
let ROUTING_PROBING = false;
let ROUTING_RESIZE_TIMER = null;
let ROUTING_LAST_BATCH = '';
let ROUTING_REF_MODAL_STAGE = 'm3';

// 横向状态树聚焦锁定态（编辑草稿与生长动画）
let RT_FOCUS = {
  active: false,
  mode: '',          // '' | 'm1' | 'm1_branch' | 'm2' | 'm3' | 'm4'
  selectedStage: '', // '' | 'm1' | 'm2' | 'm3' | 'm4'
  draftTree: null,
  growingStages: [],
  initialEngine: '',
};

const RT_STAGE_META = {
  m1: {
    name: 'M1 版面',
    classes: [
      { id: 0, label: '姓名学号' },
      { id: 1, label: '选择区' },
      { id: 4, label: '非选区' },
    ],
  },
  m2: {
    name: 'M2 选择区',
    classes: [
      { id: 2, label: '题号' },
      { id: 3, label: '选项 / 涂黑' },
    ],
  },
  m3: {
    name: 'M3 非选区',
    classes: [
      { id: 5, label: '大题框' },
      { id: 6, label: '大题号' },
    ],
  },
  m4: {
    name: 'M4 细框',
    classes: [
      { id: 7, label: '小题号' },
      { id: 9, label: '填空行' },
    ],
  },
};

const RT_CLS_SHORT = {
  0: '姓名', 1: '选择区', 4: '非选区',
  2: '题号', 3: '选项',
  5: '大题框', 6: '大题号',
  7: '小题号', 9: '填空行',
};

function _rtEsc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function _rtClone(obj) {
  return JSON.parse(JSON.stringify(obj));
}

function _rtNotify(msg, isErr = false) {
  const txt = String(msg || '').trim();
  if (!txt) return;
  if (typeof showBanner === 'function') {
    showBanner(isErr ? 'error' : 'gui', txt, isErr ? 5200 : 3800);
  }
  if (isErr && $('rtExecMsg')) {
    $('rtExecMsg').textContent = txt;
  }
}

function _rtCurrentCluster() {
  if (!ROUTING_PLAN) return null;
  const cid = ROUTING_PLAN.active_view?.cluster_id || '';
  return (ROUTING_PLAN.clusters || []).find(c => c.cluster_id === cid) || (ROUTING_PLAN.clusters || [])[0] || null;
}

function _rtClusterHasApi(cl) {
  if (!cl) return false;
  const tree = cl.distill_config?.tree || {};
  if (['m1', 'm2', 'm3', 'm4'].some(st => tree[st]?.engine === 'vlm_api')) return true;
  return (cl.slots || []).some(s => s.m3_engine === 'vlm_api' || s.m4_engine === 'vlm_api');
}

function _rtActiveTreeForCluster(cl) {
  if (RT_FOCUS.active && RT_FOCUS.draftTree) return RT_FOCUS.draftTree;
  return cl?.distill_config?.tree || {
    m1: { engine: 'yolo', classes: [] },
    m2: { engine: 'yolo', classes: [], scope: 'defective_only', slot_ids: [] },
    m3: { engine: 'yolo', classes: [], scope: 'defective_only', slot_ids: [] },
    m4: { engine: 'skip', classes: [] },
  };
}

function _rtResolveStageTargetSlots(cl, stage, treeObj) {
  if (!cl) return [];
  const node = (treeObj || _rtActiveTreeForCluster(cl))[stage];
  if (!node || node.engine !== 'vlm_api') return [];
  const slots = stage === 'm2' ? (cl.choice_slots || []) : (cl.slots || []);
  const allIds = slots.map(s => s.slot_id);
  if (!allIds.length) return [];
  const valid = new Set(allIds);
  const scope = node.scope || 'defective_only';
  const explicit = (node.slot_ids || []).filter(id => valid.has(id));
  const defective = (cl.health?.[stage]?.defective_slots || []).filter(id => valid.has(id));
  if (scope === 'all_zones') return allIds;
  if (scope === 'selected') return explicit.length ? explicit : (defective.length ? defective : allIds);
  if (defective.length) return defective;
  return explicit.length ? explicit : allIds;
}

function _rtActiveProbeForCurrentPage(cl) {
  if (!cl || !cl.probe || cl.probe.status !== 'passed' || !ROUTING_PAGE) return null;
  if (cl.probe.page_id !== ROUTING_PAGE.page_id) return null;
  return cl.probe;
}

function _rtIsIterMode() {
  if (typeof WORK_MODE !== 'undefined' && WORK_MODE) return WORK_MODE === 'iteration';
  return document.body.dataset.workMode === 'iteration';
}

function _rtHasRealResults(overviewData) {
  const ab = overviewData?.active_batch;
  if (!ab) return false;
  const st = overviewData?.recognition_summary?.stats || ab.stats || {};
  return Boolean(ab.has_recognition || overviewData?.recognition_summary || ab.recognize_done || (st.pages || 0) > 0);
}

function _rtGetBatchFilterState(overviewData, plan) {
  if (plan && plan.switches && typeof plan.switches.filter_unmatched_m3 === 'boolean') {
    return plan.switches.filter_unmatched_m3;
  }
  if (overviewData?.infer_settings && typeof overviewData.infer_settings.filter_unmatched_m3 === 'boolean') {
    return overviewData.infer_settings.filter_unmatched_m3;
  }
  const ab = overviewData?.active_batch;
  if (ab && ab.settings && typeof ab.settings.filter_unmatched_m3 === 'boolean') {
    return ab.settings.filter_unmatched_m3;
  }
  if (overviewData?.config && typeof overviewData.config.filter_unmatched_m3 === 'boolean') {
    return overviewData.config.filter_unmatched_m3;
  }
  return false;
}

/* ==================== 1. 同级统一处理选项条同步（与 7 节点 DAG 解耦） ==================== */
function syncFlowSwitchesUI(overviewData, plan) {
  const isHost = Boolean(overviewData?.is_host ?? true);
  const hasBatch = _rtHasRealResults(overviewData);
  const ab = overviewData?.active_batch;
  const isIter = _rtIsIterMode();
  const st = overviewData?.recognition_summary?.stats || ab?.stats || {};
  const detectOnly = Boolean(st.detect_only);
  const pipeRunning = Boolean(overviewData?.pipeline_job?.running);
  const rtRunning = Boolean((plan ? ROUTING_JOB?.running : false) || overviewData?.routing_job?.running);
  const p = plan || ROUTING_PLAN || overviewData?.routing_plan || null;

  const bar = $('step3OptionsBar');
  if (bar) {
    const showBar = Boolean(isHost && ab && (hasBatch || pipeRunning));
    bar.classList.toggle('hidden', !showBar);
  }

  const filterOn = _rtGetBatchFilterState(overviewData, p);
  const filtCount = Number(
    p?.filter_stats?.filtered_boxes ?? st.m3_unmatched_filtered ?? 0
  );
  const swFilt = $('swFilterUnmatchedM3');
  const pillFilt = $('swFilterUnmatchedPill');
  const chipFilt = $('optFilterUnmatchedM3');
  if (swFilt) {
    swFilt.checked = filterOn;
    swFilt.disabled = !hasBatch || pipeRunning || rtRunning;
  }
  if (chipFilt) {
    chipFilt.classList.toggle('is-filter-on', filterOn);
    chipFilt.classList.toggle('is-disabled', !hasBatch || pipeRunning || rtRunning);
  }
  if (pillFilt) {
    pillFilt.textContent = !hasBatch ? '待识别' : (filterOn ? (filtCount > 0 ? `已滤 ${filtCount} 框` : '已开启') : '保留全部');
    pillFilt.className = 'opt-status-pill' + (filterOn && hasBatch ? ' filter-on' : '');
  }
  if ($('chkFilterUnmatchedM3') && document.activeElement !== $('chkFilterUnmatchedM3') && $('chkFilterUnmatchedM3').checked !== filterOn) {
    $('chkFilterUnmatchedM3').checked = filterOn;
  }

  const swApi = $('swApiPrelabel');
  const pillApi = $('swApiPrelabelPill');
  const chipApi = $('optApiPrelabel');
  const selSlots = Number(p?.estimate?.selected_slots || 0);
  const apiOn = Boolean(p?.switches?.api_prelabel_enabled || ROUTING_EXPANDED || selSlots > 0);
  if (swApi) {
    swApi.checked = apiOn;
    swApi.disabled = !hasBatch || !isIter;
  }
  if (chipApi) {
    chipApi.classList.toggle('is-api-on', apiOn && hasBatch);
    chipApi.classList.toggle('is-disabled', !hasBatch || !isIter);
  }
  if (pillApi) {
    if (!hasBatch) {
      pillApi.textContent = '待识别';
      pillApi.className = 'opt-status-pill';
    } else if (selSlots > 0) {
      pillApi.textContent = `已选 ${selSlots} 项`;
      pillApi.className = 'opt-status-pill on';
    } else if (apiOn) {
      pillApi.textContent = '工作区已开';
      pillApi.className = 'opt-status-pill on';
    } else {
      pillApi.textContent = '纯 YOLO';
      pillApi.className = 'opt-status-pill';
    }
  }

  const swOcr = $('swHandwritingOcr');
  const pillOcr = $('swHandwritingOcrPill');
  const chipOcr = $('optHandwritingOcr');
  const btnOcr = $('btnRunTranscribeSwitch');
  const transcribed = Number(st.items_with_transcription || 0);
  const ocrOn = Boolean(p?.switches?.ocr_handwriting_enabled || (!detectOnly && transcribed > 0));
  if (swOcr) {
    swOcr.checked = ocrOn;
    swOcr.disabled = !hasBatch || !isIter || pipeRunning;
  }
  if (chipOcr) {
    chipOcr.classList.toggle('is-ocr-on', ocrOn && hasBatch);
    chipOcr.classList.toggle('is-disabled', !hasBatch || !isIter || pipeRunning);
  }
  if (pillOcr) {
    if (!hasBatch) {
      pillOcr.textContent = '待识别';
      pillOcr.className = 'opt-status-pill';
    } else if (transcribed > 0) {
      pillOcr.textContent = `已转 ${transcribed}`;
      pillOcr.className = 'opt-status-pill ocr-on';
    } else if (ocrOn) {
      pillOcr.textContent = '待执行';
      pillOcr.className = 'opt-status-pill ocr-on';
    } else {
      pillOcr.textContent = '关闭 · ¥0';
      pillOcr.className = 'opt-status-pill';
    }
  }
  if (btnOcr) {
    btnOcr.classList.toggle('hidden', !isIter || !hasBatch || !ocrOn);
    btnOcr.disabled = pipeRunning || rtRunning;
    btnOcr.innerHTML = (typeof uiIcon === 'function' ? uiIcon('play', 'ui-ico-xs') : '')
      + `<span>${transcribed > 0 ? '补跑新增题块识字' : '开始手写识字 API'}</span>`;
  }
}

function _setRoutingExpanded(expanded, { syncSwitch = false } = {}) {
  ROUTING_EXPANDED = Boolean(expanded);
  const ws = $('routingWorkspace');
  const body = $('routingHubBody');
  const execBar = $('routingExecBar');
  const autoPlanBtn = $('btnRoutingAutoPlan');
  const presetBtn = $('btnRtPresetMenu');
  const toggleBtn = $('btnToggleRoutingPanel');
  if (ws) ws.classList.toggle('expanded', ROUTING_EXPANDED);
  if (body) body.classList.toggle('hidden', !ROUTING_EXPANDED);
  if (execBar) execBar.classList.toggle('hidden', !ROUTING_EXPANDED);
  if (autoPlanBtn) autoPlanBtn.classList.toggle('hidden', !ROUTING_EXPANDED);
  if (presetBtn) presetBtn.classList.toggle('hidden', !ROUTING_EXPANDED);
  if (!ROUTING_EXPANDED) {
    _rtExitFocusLock();
    if ($('rtPresetPopover')) $('rtPresetPopover').classList.add('hidden');
  }
  if (toggleBtn) {
    toggleBtn.setAttribute('aria-expanded', ROUTING_EXPANDED ? 'true' : 'false');
    toggleBtn.classList.toggle('primary', !ROUTING_EXPANDED);
    toggleBtn.classList.toggle('ghost', ROUTING_EXPANDED);
    toggleBtn.innerHTML = ROUTING_EXPANDED
      ? `${typeof uiIcon === 'function' ? uiIcon('chevronDown', 'ui-ico-xs rw-collapse-chev') : ''}<span>收起工作区</span>`
      : `${typeof uiIcon === 'function' ? uiIcon('sparkles', 'ui-ico-xs') : ''}<span>进入蒸馏工作区</span>`;
  }
  if (ROUTING_EXPANDED) {
    const bid = OVERVIEW?.active_batch?.batch_id || '';
    if (!ROUTING_PLAN || ROUTING_PLAN.batch_id !== bid) {
      loadRoutingPlan(bid, true);
    } else {
      renderRoutingHub();
      requestAnimationFrame(() => {
        drawTreeConnectors();
        drawRoutingCanvas();
      });
    }
    if (!ROUTING_REFS_CACHE) _loadRoutingRefs();
  }
  if (syncSwitch && ROUTING_PLAN && ROUTING_PLAN.switches && ROUTING_PLAN.switches.api_prelabel_enabled !== ROUTING_EXPANDED) {
    api('/api/routing/switches', {
      method: 'POST',
      body: JSON.stringify({ api_prelabel_enabled: ROUTING_EXPANDED, source: 'gui' }),
    }).then(r => {
      if (r && r.ok && r.plan) {
        ROUTING_PLAN = r.plan;
        syncFlowSwitchesUI(OVERVIEW, ROUTING_PLAN);
      }
    }).catch(() => {});
  }
}

function _updateRoutingSummaryText(plan, batchId) {
  const txt = $('routingSummaryText');
  const badge = $('routingModeBadge');
  if (!plan) {
    if (txt) txt.textContent = '本地检测已完成，展开工作区查看版面 1:1 配对体检与 API 状态树';
    if (badge) { badge.textContent = '本地 YOLO'; badge.className = 'badge ok'; }
    if (batchId) loadRoutingPlan(batchId, false);
    return;
  }
  const nCl = (plan.clusters || []).length;
  const nDefCl = (plan.clusters || []).filter(c => c.health?.status === 'defect').length;
  const est = plan.estimate || {};
  const totalCalls = Number(est.total_api_calls || est.m3_api_calls || 0);
  if (badge) {
    if (totalCalls > 0) {
      badge.textContent = `API 已配 · ¥${Number(est.est_cost_cny || 0).toFixed(4)}`;
      badge.className = 'badge warn';
    } else if (nDefCl > 0) {
      badge.textContent = `${nDefCl} 个版面有配对缺陷`;
      badge.className = 'badge err';
    } else {
      badge.textContent = '配对完整 · 本地 YOLO';
      badge.className = 'badge ok';
    }
  }
  if (txt) {
    const outN = (plan.outliers || []).reduce((a, o) => a + (o.count || 0), 0);
    txt.textContent = `共 ${nCl} 个版面（有效 ${plan.valid_pages || 0}/${plan.total_pages || 0} 页${outN ? ` · 隔离 ${outN} 页` : ''}）`
      + (totalCalls > 0 ? ` · 预计 ${totalCalls} 次 API` : (nDefCl > 0 ? ' · 点击进入状态树按需补标' : ' · 全页配对完整，0 API 费用'));
  }
}

function renderRoutingSummary(overviewData) {
  const wrap = $('routingWorkspace');
  const isHost = Boolean(overviewData?.is_host ?? true);
  const ab = overviewData?.active_batch;
  const isIter = _rtIsIterMode();
  const hasBatch = _rtHasRealResults(overviewData);

  if (!isHost || !ab || !hasBatch || !isIter) {
    if (wrap) wrap.classList.add('hidden');
    if (ROUTING_EXPANDED && !isIter) _setRoutingExpanded(false);
    syncFlowSwitchesUI(overviewData, null);
    return;
  }

  if (wrap) wrap.classList.remove('hidden');
  if (ROUTING_LAST_BATCH && ROUTING_LAST_BATCH !== ab.batch_id) {
    ROUTING_PLAN = overviewData.routing_plan || null;
    ROUTING_PAGE = null;
    ROUTING_IMG = null;
    ROUTING_IMG_URL = '';
    _rtExitFocusLock();
  } else if (overviewData.routing_plan && !ROUTING_PLAN) {
    ROUTING_PLAN = overviewData.routing_plan;
  }
  ROUTING_LAST_BATCH = ab.batch_id;

  const plan = (ROUTING_PLAN && ROUTING_PLAN.batch_id === ab.batch_id) ? ROUTING_PLAN : null;
  if (overviewData?.routing_job) ROUTING_JOB = overviewData.routing_job;
  syncFlowSwitchesUI(overviewData, plan);

  if (plan?.switches?.api_prelabel_enabled && !ROUTING_EXPANDED && !wrap.dataset.userCollapsed) {
    _setRoutingExpanded(true);
  }
  _updateRoutingSummaryText(plan, ab.batch_id);
  if (!plan) {
    loadRoutingPlan(ab.batch_id, false);
  } else if (ROUTING_EXPANDED) {
    renderRoutingHub();
  }
}

async function loadRoutingPlan(batchId = '', force = false) {
  try {
    const qs = batchId ? `?batch_id=${encodeURIComponent(batchId)}` : '';
    const r = await api(`/api/routing/plan${qs}`);
    if (r && r.ok && r.plan) {
      ROUTING_PLAN = r.plan;
      ROUTING_PAGE = r.page || null;
      ROUTING_JOB = r.routing_job || ROUTING_JOB;
      if (r.distill_defaults) {
        ROUTING_DISTILL_DEFAULTS = r.distill_defaults;
        if ($('rtMaxCostInput') && !force && !$('rtMaxCostInput').dataset.userEdited) {
          $('rtMaxCostInput').value = String(r.distill_defaults.max_cost_cny ?? 5);
        }
      }
      syncFlowSwitchesUI(OVERVIEW, ROUTING_PLAN);
      if (ROUTING_PLAN?.switches?.api_prelabel_enabled && !ROUTING_EXPANDED && !$('routingWorkspace')?.dataset.userCollapsed) {
        _setRoutingExpanded(true);
      }
      _updateRoutingSummaryText(ROUTING_PLAN, '');
      renderRoutingHub();
    }
  } catch (e) {
    if ($('routingSummaryText')) $('routingSummaryText').textContent = '版面分组尚未就绪：' + e.message;
  }
}

async function _loadRoutingRefs() {
  try {
    const r = await api('/api/routing/refs');
    if (r && r.ok) {
      ROUTING_REFS_CACHE = r.refs || {};
      if (r.distill_defaults) ROUTING_DISTILL_DEFAULTS = r.distill_defaults;
      _renderInputModeBar();
      if (!$('rtRefModal')?.classList.contains('hidden')) _renderRefModalGrid();
    }
  } catch (_) {}
}

/* ==================== 2. 聚焦锁定态管理 ==================== */
function _rtEnterFocusLock(mode, stage, { grow = [], presetZone = '' } = {}) {
  const cl = _rtCurrentCluster();
  if (!cl) return;
  const baseTree = _rtClone(cl.distill_config?.tree || _rtActiveTreeForCluster(cl));
  RT_FOCUS = {
    active: true,
    mode,
    selectedStage: stage || '',
    draftTree: baseTree,
    growingStages: Array.isArray(grow) ? grow : [],
    initialEngine: stage ? (baseTree[stage]?.engine || 'yolo') : '',
  };

  if (stage && RT_FOCUS.draftTree[stage]) {
    const wasOff = RT_FOCUS.draftTree[stage].engine !== 'vlm_api';
    RT_FOCUS.draftTree[stage].engine = 'vlm_api';
    if (wasOff) {
      // 首次启用强制用户显式勾选细粒度子项（满足强制点击子项规则）
      RT_FOCUS.draftTree[stage].classes = [];
    }
    if ((stage === 'm2' || stage === 'm3') && presetZone) {
      RT_FOCUS.draftTree[stage].scope = 'selected';
      const curIds = new Set(RT_FOCUS.draftTree[stage].slot_ids || []);
      curIds.add(presetZone);
      RT_FOCUS.draftTree[stage].slot_ids = Array.from(curIds);
    }
  }

  $('routingWorkspace')?.classList.add('is-focus-locked');
  renderTreeWorkbench();
  drawRoutingCanvas();
}

function _rtExitFocusLock() {
  RT_FOCUS = {
    active: false,
    mode: '',
    selectedStage: '',
    draftTree: null,
    growingStages: [],
    initialEngine: '',
  };
  $('routingWorkspace')?.classList.remove('is-focus-locked');
  $('rtFocusDrawer')?.classList.add('hidden');
  $('rtFocusCanvasHint')?.classList.add('hidden');
}

function _rtSelectStageInFocus(stage) {
  if (!RT_FOCUS.active || !RT_FOCUS.draftTree) return;
  RT_FOCUS.selectedStage = stage;
  if (stage === 'm4' && !RT_FOCUS.growingStages.includes('m4')) {
    RT_FOCUS.growingStages = ['m4'];
  } else {
    RT_FOCUS.growingStages = [];
  }
  const node = RT_FOCUS.draftTree[stage];
  if (node && node.engine !== 'vlm_api') {
    node.engine = 'vlm_api';
    node.classes = []; // 强制勾选子项
  }
  renderTreeWorkbench();
  drawRoutingCanvas();
}

async function _rtCommitFocusDraft() {
  const cl = _rtCurrentCluster();
  if (!cl || !RT_FOCUS.active || !RT_FOCUS.draftTree) return;
  const st = RT_FOCUS.selectedStage;
  if (!st) {
    _rtNotify('请先在上方状态树选择 M2 或 M3 分支', true);
    return;
  }
  const node = RT_FOCUS.draftTree[st];
  if (node.engine === 'vlm_api' && (!node.classes || node.classes.length === 0)) {
    _rtNotify(`请至少勾选 1 个 ${RT_STAGE_META[st].name} 子项`, true);
    return;
  }
  const payload = {
    cluster_id: cl.cluster_id,
    action: 'update',
    tree: RT_FOCUS.draftTree,
  };
  _rtExitFocusLock();
  await sendRoutingTree(payload);
}

async function _rtRevertFocusedStageToYolo() {
  const cl = _rtCurrentCluster();
  if (!cl || !RT_FOCUS.active || !RT_FOCUS.draftTree) return;
  const st = RT_FOCUS.selectedStage;
  if (!st) {
    _rtExitFocusLock();
    renderTreeWorkbench();
    drawRoutingCanvas();
    return;
  }
  RT_FOCUS.draftTree[st].engine = st === 'm4' ? 'skip' : 'yolo';
  RT_FOCUS.draftTree[st].classes = [];
  if (st === 'm3') {
    RT_FOCUS.draftTree.m4 = { engine: 'skip', classes: [] };
  }
  const payload = {
    cluster_id: cl.cluster_id,
    action: 'update',
    tree: RT_FOCUS.draftTree,
  };
  _rtExitFocusLock();
  await sendRoutingTree(payload);
}

/* ==================== 3. 顶部横向状态树渲染 + SVG 贝塞尔连线 ==================== */
function _rtNodeHealthBadge(cl, stage) {
  const h = cl?.health || {};
  if (stage === 'm1') {
    const c1 = cl?.m1_signature?.choice || 0;
    const c4 = cl?.m1_signature?.fill || 0;
    return { text: `选择×${c1} · 非选×${c4}`, isDefect: h.m1?.status === 'defect' };
  }
  if (stage === 'm2') {
    const m2 = h.m2 || {};
    const unm = (m2.rep_unmatched_num || 0) + (m2.rep_unmatched_opt || 0);
    if (m2.status === 'defect') {
      return { text: unm > 0 ? `未配对 ${unm}` : '0 检出', isDefect: true };
    }
    return { text: `配对 ${m2.rep_paired || 0}/${m2.rep_paired || 0}`, isDefect: false };
  }
  if (stage === 'm3') {
    const m3 = h.m3 || {};
    const unm = (m3.rep_unmatched_num || 0) + (m3.rep_unmatched_big || 0);
    if (m3.status === 'defect') {
      return { text: unm > 0 ? `配对 ${m3.rep_paired || 0}/${Math.max(m3.rep_num || 0, m3.rep_big || 0)} · 缺 ${unm}` : '0 检出', isDefect: true };
    }
    return { text: `配对 ${m3.rep_paired || 0}/${m3.rep_paired || 0}`, isDefect: false };
  }
  if (stage === 'm4') {
    const cnt = h.m4?.box_count || 0;
    return { text: cnt > 0 ? `已有 ${cnt} 细框` : '默认按需补充', isDefect: false };
  }
  return { text: '', isDefect: false };
}

function renderTreeWorkbench() {
  const cl = _rtCurrentCluster();
  const nodesWrap = $('rtTreeNodes');
  const titleEl = $('rtTreeClusterTitle');
  const healthPill = $('rtTreeHealthSummary');
  const guideEl = $('rtTreeGuideHint');
  if (!nodesWrap) return;

  if (!cl) {
    if (titleEl) titleEl.textContent = '当前为隔离异常/空白页（仅预览）';
    if (healthPill) { healthPill.textContent = '不参与批量蒸馏'; healthPill.className = 'rt-tree-health-pill'; }
    nodesWrap.innerHTML = '<div class="muted" style="padding:10px 4px;font-size:12px">请选择左侧常规试卷版面以配置 API 蒸馏状态树。</div>';
    if ($('rtTreeSvg')) $('rtTreeSvg').innerHTML = '';
    $('rtFocusDrawer')?.classList.add('hidden');
    _renderInputModeBar();
    return;
  }

  const tree = _rtActiveTreeForCluster(cl);
  const probe = _rtActiveProbeForCurrentPage(cl);
  const health = cl.health || {};

  if (titleEl) titleEl.textContent = `${cl.label}（${cl.count || 0} 页）· API 蒸馏决策树`;
  if (healthPill) {
    healthPill.textContent = health.summary_badge || '配对完整';
    healthPill.className = 'rt-tree-health-pill' + (health.status === 'defect' ? ' is-defect' : (health.status === 'ok' ? ' is-ok' : ''));
  }
  if (guideEl) {
    guideEl.textContent = RT_FOCUS.active
      ? '聚焦锁定中：请完成子项勾选并点击「确认应用」，或按 Esc 取消'
      : '点击 M1 替换一级框，点击 + 展开 M2 / M3，点击 M3 后 + 展开 M4 细框';
  }

  const showM2M3 = RT_FOCUS.mode === 'm1_branch'
    || RT_FOCUS.selectedStage === 'm2'
    || RT_FOCUS.selectedStage === 'm3'
    || RT_FOCUS.selectedStage === 'm4'
    || tree.m2?.engine === 'vlm_api'
    || tree.m3?.engine === 'vlm_api'
    || tree.m4?.engine === 'vlm_api';

  const showM4 = RT_FOCUS.selectedStage === 'm4'
    || RT_FOCUS.growingStages.includes('m4')
    || tree.m4?.engine === 'vlm_api';

  const m2HasZones = (cl.choice_slots || []).length > 0;
  const m3HasZones = (cl.slots || []).length > 0;

  function _nodeCardHtml(stage, growClass = '') {
    const meta = RT_STAGE_META[stage];
    const node = tree[stage] || { engine: stage === 'm4' ? 'skip' : 'yolo', classes: [] };
    const isApi = node.engine === 'vlm_api';
    const isProbed = Boolean(probe && !probe.stale && (probe.counts?.[stage] > 0 || (isApi && probe.status === 'passed')));
    const isFocused = RT_FOCUS.active && (
      RT_FOCUS.selectedStage === stage
      || (RT_FOCUS.mode === 'm1_branch' && !RT_FOCUS.selectedStage && (stage === 'm2' || stage === 'm3'))
    );
    const isDimmed = RT_FOCUS.active && !isFocused && !(stage === 'm1' && RT_FOCUS.mode === 'm1_branch');
    const hb = _rtNodeHealthBadge(cl, stage);
    const clsNames = (node.classes || []).map(c => RT_CLS_SHORT[c] || c);

    const cardCls = [
      'rt-node-card',
      growClass,
      isFocused ? 'is-focused' : '',
      isDimmed ? 'is-dimmed' : '',
      isProbed && isApi ? 'is-done' : (isApi ? 'is-api' : (hb.isDefect ? 'is-defect' : '')),
      ROUTING_AI_PULSE_STAGE === stage ? 'is-ai-pulse' : '',
    ].filter(Boolean).join(' ');

    const engText = isApi ? (isProbed ? 'API 已探测' : 'API') : (stage === 'm4' ? '未启用' : 'YOLO');
    const engCls = isApi ? (isProbed ? 'done' : 'api') : (stage === 'm4' ? 'skip' : 'yolo');

    const subHtml = isApi && clsNames.length
      ? clsNames.map(n => `<span class="rt-node-cls-chip">${_rtEsc(n)}</span>`).join('')
      : `<span class="${hb.isDefect ? 'rt-node-def-chip' : ''}">${_rtEsc(hb.text)}</span>`;

    return `<button type="button" class="${cardCls}" data-rt-node="${stage}">
      <div class="rt-node-top">
        <span class="rt-node-name">${_rtEsc(meta.name)}</span>
        <span class="rt-eng-badge ${engCls}">${engText}</span>
      </div>
      <div class="rt-node-sub">${subHtml}</div>
    </button>`;
  }

  const plus1Active = RT_FOCUS.mode === 'm1_branch' || showM2M3;
  const plus1Dim = RT_FOCUS.active && RT_FOCUS.selectedStage === 'm1';
  const plus2Active = showM4;
  const plus2Dim = RT_FOCUS.active && RT_FOCUS.selectedStage && RT_FOCUS.selectedStage !== 'm3' && RT_FOCUS.selectedStage !== 'm4';

  const growM2 = RT_FOCUS.growingStages.includes('m2') ? 'is-grow-in' : '';
  const growM3 = RT_FOCUS.growingStages.includes('m3') ? 'is-grow-in-delay' : '';
  const growM4 = RT_FOCUS.growingStages.includes('m4') ? 'is-grow-in' : '';

  let html = `
    <div class="rt-tree-col" data-col="m1">
      <div class="rt-tree-branch-row">
        ${_nodeCardHtml('m1')}
        <button type="button" class="rt-plus-btn ${plus1Active ? 'is-active' : ''} ${plus1Dim ? 'is-dimmed' : ''}" id="btnRtPlusM1" title="展开配置 M2 选择区或 M3 非选区 API 蒸馏">
          ${typeof uiIcon === 'function' ? uiIcon('plus', 'ui-ico-xs') : '+'}
        </button>
      </div>
    </div>
  `;

  if (showM2M3) {
    html += `<div class="rt-tree-col" data-col="m2m3">`;
    if (m2HasZones || tree.m2?.engine === 'vlm_api') {
      html += `<div class="rt-tree-branch-row">${_nodeCardHtml('m2', growM2)}</div>`;
    }
    if (m3HasZones || tree.m3?.engine === 'vlm_api') {
      html += `
        <div class="rt-tree-branch-row">
          ${_nodeCardHtml('m3', growM3)}
          <button type="button" class="rt-plus-btn ${plus2Active ? 'is-active' : ''} ${plus2Dim ? 'is-dimmed' : ''}" id="btnRtPlusM3" title="展开配置 M4 细框（小题号 / 填空行）API 蒸馏">
            ${typeof uiIcon === 'function' ? uiIcon('plus', 'ui-ico-xs') : '+'}
          </button>
        </div>
      `;
    }
    html += `</div>`;
  } else {
    // 折叠静息态：右侧显示精简体检快捷入口，点击同样触发生长动画 + 聚焦
    const defTips = [];
    if (health.m2?.status === 'defect') defTips.push(`<button type="button" class="rt-h-pill is-defect" data-rt-quick-stage="m2">M2 选择区待补配对</button>`);
    if (health.m3?.status === 'defect') defTips.push(`<button type="button" class="rt-h-pill is-defect" data-rt-quick-stage="m3">M3 非选区缺 ${Math.max(1, (health.m3.rep_unmatched_num || 0) + (health.m3.rep_unmatched_big || 0))} 配对</button>`);
    html += `
      <div class="rt-tree-col" style="gap:5px">
        <div class="muted" style="font-size:11.5px">点击左侧 <strong>+</strong> 展开下游 M2 / M3 / M4 API 分支</div>
        ${defTips.length ? `<div class="row" style="gap:6px;flex-wrap:wrap">${defTips.join('')}</div>` : '<span class="rt-h-pill is-ok">当前版面全部本地 YOLO 配对完整</span>'}
      </div>
    `;
  }

  if (showM2M3 && showM4) {
    html += `
      <div class="rt-tree-col" data-col="m4">
        <div class="rt-tree-branch-row">${_nodeCardHtml('m4', growM4)}</div>
      </div>
    `;
  }

  nodesWrap.innerHTML = html;

  // 绑定树节点点击事件
  nodesWrap.querySelectorAll('[data-rt-node]').forEach(btn => {
    btn.onclick = () => {
      const st = btn.dataset.rtNode;
      if (RT_FOCUS.active) {
        if (st === 'm1' && RT_FOCUS.mode !== 'm1') {
          _rtEnterFocusLock('m1', 'm1');
        } else {
          _rtSelectStageInFocus(st);
        }
      } else {
        _rtEnterFocusLock(st, st);
      }
    };
  });
  nodesWrap.querySelectorAll('[data-rt-quick-stage]').forEach(btn => {
    btn.onclick = () => {
      const st = btn.dataset.rtQuickStage;
      _rtEnterFocusLock(st, st, { grow: ['m2', 'm3'] });
    };
  });
  const plus1 = $('btnRtPlusM1');
  if (plus1) {
    plus1.onclick = () => {
      if (RT_FOCUS.active && RT_FOCUS.mode === 'm1_branch') return;
      _rtEnterFocusLock('m1_branch', '', { grow: ['m2', 'm3'] });
    };
  }
  const plus2 = $('btnRtPlusM3');
  if (plus2) {
    plus2.onclick = () => {
      if (RT_FOCUS.active && RT_FOCUS.draftTree) {
        _rtSelectStageInFocus('m4');
      } else {
        _rtEnterFocusLock('m4', 'm4', { grow: ['m4'] });
      }
    };
  }

  _renderFocusDrawer(cl);
  _renderInputModeBar();
  requestAnimationFrame(drawTreeConnectors);
}

function drawTreeConnectors() {
  const svg = $('rtTreeSvg');
  const stage = $('rtTreeStage');
  if (!svg || !stage) return;
  const stageRect = stage.getBoundingClientRect();
  if (stageRect.width <= 0 || stageRect.height <= 0) return;

  const edges = [];
  const plus1 = $('btnRtPlusM1');
  const plus2 = $('btnRtPlusM3');
  const nM1 = stage.querySelector('[data-rt-node="m1"]');
  const nM2 = stage.querySelector('[data-rt-node="m2"]');
  const nM3 = stage.querySelector('[data-rt-node="m3"]');
  const nM4 = stage.querySelector('[data-rt-node="m4"]');
  const cl = _rtCurrentCluster();
  const tree = _rtActiveTreeForCluster(cl);

  function _ptRight(el) {
    const r = el.getBoundingClientRect();
    return { x: r.right - stageRect.left + stage.scrollLeft, y: r.top + r.height / 2 - stageRect.top };
  }
  function _ptLeft(el) {
    const r = el.getBoundingClientRect();
    return { x: r.left - stageRect.left + stage.scrollLeft, y: r.top + r.height / 2 - stageRect.top };
  }
  function _addCurve(aEl, bEl, stKey) {
    if (!aEl || !bEl) return;
    const p1 = _ptRight(aEl);
    const p2 = _ptLeft(bEl);
    const mx = (p1.x + p2.x) * 0.5;
    const d = `M ${p1.x.toFixed(1)},${p1.y.toFixed(1)} C ${mx.toFixed(1)},${p1.y.toFixed(1)} ${mx.toFixed(1)},${p2.y.toFixed(1)} ${p2.x.toFixed(1)},${p2.y.toFixed(1)}`;
    const isGrowing = RT_FOCUS.active && RT_FOCUS.growingStages.includes(stKey);
    const isApi = tree[stKey]?.engine === 'vlm_api' || (RT_FOCUS.active && RT_FOCUS.selectedStage === stKey);
    const isDimmed = RT_FOCUS.active && RT_FOCUS.selectedStage && RT_FOCUS.selectedStage !== stKey && !(stKey === 'm3' && RT_FOCUS.selectedStage === 'm4');
    const cls = ['rt-edge-path', isGrowing ? 'is-growing' : '', isApi ? 'is-api' : '', isDimmed ? 'is-dimmed' : ''].filter(Boolean).join(' ');
    edges.push(`<path class="${cls}" d="${d}"></path>`);
  }

  if (nM1 && plus1) _addCurve(nM1, plus1, 'm1');
  if (plus1 && nM2) _addCurve(plus1, nM2, 'm2');
  if (plus1 && nM3) _addCurve(plus1, nM3, 'm3');
  if (nM3 && plus2) _addCurve(nM3, plus2, 'm3');
  if (plus2 && nM4) _addCurve(plus2, nM4, 'm4');

  svg.setAttribute('width', String(Math.max(stage.scrollWidth, stageRect.width)));
  svg.setAttribute('height', String(Math.max(stage.scrollHeight, stageRect.height)));
  svg.innerHTML = edges.join('');
}

function _renderFocusDrawer(cl) {
  const drawer = $('rtFocusDrawer');
  const stepMsg = $('rtFocusStepMsg');
  const body = $('rtFocusBody');
  const applyBtn = $('btnRtFocusApply');
  const toYoloBtn = $('btnRtFocusToYolo');
  const canvasHint = $('rtFocusCanvasHint');
  if (!drawer || !body) return;

  if (!RT_FOCUS.active || !RT_FOCUS.draftTree) {
    drawer.classList.add('hidden');
    if (canvasHint) canvasHint.classList.add('hidden');
    return;
  }

  drawer.classList.remove('hidden');
  const st = RT_FOCUS.selectedStage;

  // 步骤 1：刚点 M1 后的 +，尚未选 M2 或 M3
  if (!st) {
    if (stepMsg) {
      stepMsg.innerHTML = `${typeof uiIcon === 'function' ? uiIcon('sparkles', 'ui-ico-xs') : ''}<span>步骤 1/2：请在上方状态树点击选择「M2 选择区」或「M3 非选区」</span>`;
    }
    body.innerHTML = '<div class="muted" style="font-size:12px">锁定在当前界面：必须先选择目标分支（M2 或 M3），再勾选细粒度子项才可确认应用；按 Esc 可随时取消。</div>';
    if (applyBtn) applyBtn.disabled = true;
    if (toYoloBtn) toYoloBtn.classList.add('hidden');
    if (canvasHint) {
      canvasHint.textContent = '聚焦中：请选择 M2 选择区或 M3 非选区';
      canvasHint.classList.remove('hidden');
    }
    return;
  }

  const meta = RT_STAGE_META[st];
  const node = RT_FOCUS.draftTree[st];
  const checkedSet = new Set((node.classes || []).map(Number));
  const canApply = checkedSet.size > 0;

  if (stepMsg) {
    const icon = typeof uiIcon === 'function' ? uiIcon(canApply ? 'checkCircle' : 'alert', 'ui-ico-xs') : '';
    stepMsg.innerHTML = canApply
      ? `${icon}<span>已选 ${meta.name} 子项：${Array.from(checkedSet).map(c => RT_CLS_SHORT[c] || c).join(' + ')}（可确认应用）</span>`
      : `${icon}<span>必填：请为「${meta.name}」勾选至少 1 个 API 替换子项</span>`;
  }
  if (applyBtn) applyBtn.disabled = !canApply;
  if (toYoloBtn) {
    toYoloBtn.classList.remove('hidden');
    toYoloBtn.textContent = st === 'm4' ? '关闭 M4 细框' : '切回本地 YOLO';
  }

  // 智能推荐子项提示（基于 1:1 配对缺陷）
  const recCls = new Set();
  const h = cl.health || {};
  if (st === 'm3' && (h.m3?.rep_unmatched_num || 0) > 0 && (h.m3?.rep_unmatched_big || 0) === 0) {
    recCls.add(5);
  } else if (st === 'm2' && (h.m2?.rep_unmatched_num || 0) > 0 && (h.m2?.rep_unmatched_opt || 0) === 0) {
    recCls.add(3);
  }

  let bodyHtml = `
    <div class="rt-focus-row">
      <span class="rt-focus-lbl">细粒度子项</span>
      ${meta.classes.map(item => {
        const on = checkedSet.has(item.id);
        const rec = recCls.has(item.id) ? '<span class="rt-cls-rec">推荐</span>' : '';
        return `<button type="button" class="rt-cls-pill ${on ? 'is-checked' : ''}" data-rt-cls-toggle="${item.id}">
          ${typeof uiIcon === 'function' ? uiIcon(on ? 'checkCircle' : 'plus', 'ui-ico-xs') : ''}
          <span>${item.id} · ${_rtEsc(item.label)}</span>${rec}
        </button>`;
      }).join('')}
      ${st === 'm3' && checkedSet.size === 1 && checkedSet.has(5) ? '<span class="muted" style="font-size:11px">保留本地高精度大题号，仅由 API 补全大题框</span>' : ''}
    </div>
  `;

  // M2 / M3 增加作用域选择行（仅异常区 / 画布点选 / 全部区域）
  if (st === 'm2' || st === 'm3') {
    const scope = node.scope || 'defective_only';
    const slots = st === 'm2' ? (cl.choice_slots || []) : (cl.slots || []);
    const defSlots = new Set(h[st]?.defective_slots || []);
    const effTargets = new Set(_rtResolveStageTargetSlots(cl, st, RT_FOCUS.draftTree));
    bodyHtml += `
      <div class="rt-focus-row">
        <span class="rt-focus-lbl">作用区域</span>
        <button type="button" class="rt-scope-pill ${scope === 'defective_only' ? 'active' : ''}" data-rt-scope="defective_only">仅异常区（推荐省钱）</button>
        <button type="button" class="rt-scope-pill ${scope === 'selected' ? 'active' : ''}" data-rt-scope="selected">画布 / 指定区域</button>
        <button type="button" class="rt-scope-pill ${scope === 'all_zones' ? 'active' : ''}" data-rt-scope="all_zones">全部${st === 'm2' ? '选择区' : '非选区'}</button>
      </div>
    `;
    if (slots.length) {
      bodyHtml += `
        <div class="rt-focus-row">
          <span class="rt-focus-lbl">目标区块</span>
          <div class="rt-zone-chip-row">
            ${slots.map(s => {
              const picked = effTargets.has(s.slot_id);
              const isDef = defSlots.has(s.slot_id);
              return `<button type="button" class="rt-zone-toggle ${picked ? 'is-picked' : ''} ${isDef ? 'is-defect-dot' : ''}" data-rt-zone-pick="${_rtEsc(s.slot_id)}">
                ${_rtEsc(s.display_name || s.label || s.slot_id)}${isDef ? ' (配对异常)' : ''}
              </button>`;
            }).join('')}
          </div>
        </div>
      `;
    }
  }

  // M3 焦点内直接提供顺手展开 M4 的快捷按钮
  if (st === 'm3' && RT_FOCUS.draftTree.m4?.engine !== 'vlm_api') {
    bodyHtml += `
      <div class="rt-focus-row">
        <span class="rt-focus-lbl">可选下级</span>
        <button type="button" class="btn xs soft" id="btnRtQuickAddM4">
          ${typeof uiIcon === 'function' ? uiIcon('plus', 'ui-ico-xs') : '+'}
          <span>继续展开 M4 细框（小题号 / 填空行）</span>
        </button>
      </div>
    `;
  }

  body.innerHTML = bodyHtml;

  body.querySelectorAll('[data-rt-cls-toggle]').forEach(btn => {
    btn.onclick = () => {
      const cid = Number(btn.dataset.rtClsToggle);
      const cur = new Set((RT_FOCUS.draftTree[st].classes || []).map(Number));
      if (cur.has(cid)) cur.delete(cid); else cur.add(cid);
      RT_FOCUS.draftTree[st].classes = Array.from(cur).sort((a, b) => a - b);
      renderTreeWorkbench();
      drawRoutingCanvas();
    };
  });
  body.querySelectorAll('[data-rt-scope]').forEach(btn => {
    btn.onclick = () => {
      RT_FOCUS.draftTree[st].scope = btn.dataset.rtScope;
      if (btn.dataset.rtScope === 'selected' && !(RT_FOCUS.draftTree[st].slot_ids || []).length) {
        RT_FOCUS.draftTree[st].slot_ids = _rtResolveStageTargetSlots(cl, st, RT_FOCUS.draftTree);
      }
      renderTreeWorkbench();
      drawRoutingCanvas();
    };
  });
  body.querySelectorAll('[data-rt-zone-pick]').forEach(btn => {
    btn.onclick = () => {
      const sid = btn.dataset.rtZonePick;
      RT_FOCUS.draftTree[st].scope = 'selected';
      const cur = new Set(_rtResolveStageTargetSlots(cl, st, RT_FOCUS.draftTree));
      if (cur.has(sid) && cur.size > 1) cur.delete(sid); else cur.add(sid);
      RT_FOCUS.draftTree[st].slot_ids = Array.from(cur);
      renderTreeWorkbench();
      drawRoutingCanvas();
    };
  });
  const addM4Btn = $('btnRtQuickAddM4');
  if (addM4Btn) {
    addM4Btn.onclick = () => _rtSelectStageInFocus('m4');
  }

  if (canvasHint) {
    canvasHint.textContent = st === 'm2' || st === 'm3'
      ? `聚焦 ${meta.name}：点击画布对应区域可快速纳入/移除`
      : `聚焦 ${meta.name}：请完成子项勾选后确认应用`;
    canvasHint.classList.remove('hidden');
  }
}

/* ==================== 4. API 输入模式条 & 单图探测按钮 ==================== */
function _renderInputModeBar() {
  const cl = _rtCurrentCluster();
  const dc = cl?.distill_config || {
    input_mode: ROUTING_DISTILL_DEFAULTS?.default_input_mode || 'with_ref',
    use_grid: true,
    use_yolo_qno_anchor: true,
    ref_images: { m1: ['auto'], m2: ['auto'], m3: ['auto'], m4: ['auto'] },
  };
  const mode = dc.input_mode || 'with_ref';

  document.querySelectorAll('.rt-mode-btn').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.inputMode === mode);
    btn.disabled = !cl;
  });

  const refChip = $('rtRefChip');
  if (refChip) refChip.classList.toggle('is-hidden-mode', mode !== 'with_ref');

  // 参考图预览缩略图：优先展示当前启用 API 的核心层级参考图
  const activeStage = ['m3', 'm2', 'm1', 'm4'].find(st => dc.tree?.[st]?.engine === 'vlm_api') || 'm3';
  const refIds = dc.ref_images?.[activeStage] || ['auto'];
  const firstRefId = refIds[0] || 'auto';
  const cands = ROUTING_REFS_CACHE?.[activeStage] || [];
  const hit = firstRefId === 'auto' ? cands[0] : (cands.find(x => x.id === firstRefId) || cands[0]);
  const miniImg = $('rtRefMiniImg');
  const miniTxt = $('rtRefMiniText');
  if (miniImg && miniTxt) {
    if (hit && hit.thumb_url) {
      miniImg.src = hit.thumb_url;
      miniImg.classList.remove('hidden');
      miniTxt.textContent = firstRefId === 'auto' ? `自动参考图 (${activeStage.toUpperCase()})` : hit.label;
    } else {
      miniImg.classList.add('hidden');
      miniTxt.textContent = firstRefId === 'auto' ? '参考图：自动金标准' : firstRefId;
    }
  }

  if ($('chkRtUseGrid')) $('chkRtUseGrid').checked = Boolean(dc.use_grid !== false);
  if ($('chkRtQnoAnchor')) $('chkRtQnoAnchor').checked = Boolean(dc.use_yolo_qno_anchor !== false);
  if ($('wrapRtQnoAnchor')) {
    const m3 = dc.tree?.m3;
    const onlyBig = m3?.engine === 'vlm_api' && (m3.classes || []).length === 1 && Number(m3.classes[0]) === 5;
    $('wrapRtQnoAnchor').style.color = onlyBig ? '#6d28d9' : '';
  }

  // 单图探测状态与按钮
  const probeBtn = $('btnRtProbe');
  const probeTxt = $('btnRtProbeText');
  const probeBadge = $('rtProbeBadge');
  const hasApi = _rtClusterHasApi(cl);
  const probeEst = cl ? ROUTING_PLAN?.estimate?.probe_by_cluster?.[cl.cluster_id] : null;
  const probeRec = cl?.probe;
  const running = Boolean(ROUTING_JOB?.running || ROUTING_PROBING);

  if (probeBtn) {
    probeBtn.disabled = !cl || !hasApi || running || RT_FOCUS.active;
  }
  if (probeTxt) {
    if (ROUTING_PROBING) {
      probeTxt.textContent = '正在探测当前页...';
    } else if (probeEst && probeEst.est_cost_cny > 0) {
      probeTxt.textContent = `1. 单图探测当前页 (约 ¥${Number(probeEst.est_cost_cny).toFixed(4)})`;
    } else {
      probeTxt.textContent = '1. 单图探测当前页';
    }
  }
  if (probeBadge) {
    if (probeRec && probeRec.status === 'passed') {
      const bm3 = probeRec.before_health?.m3;
      const am3 = probeRec.after_health?.m3;
      const diffTxt = (bm3 && am3) ? `M3 配对 ${bm3.paired}->${am3.paired}` : '探测通过';
      probeBadge.textContent = probeRec.stale
        ? '配置已变，建议重测'
        : `已探测 (${diffTxt} · 放量自动复用)`;
      probeBadge.className = 'rt-probe-badge' + (probeRec.stale ? ' is-stale' : '');
      probeBadge.classList.remove('hidden');
    } else {
      probeBadge.classList.add('hidden');
    }
  }
}

/* ==================== 5. 主工作区渲染（左栏版面/分区 + 右栏树/画布 + 底部执行栏） ==================== */
function renderRoutingHub() {
  if (!ROUTING_PLAN) return;
  const plan = ROUTING_PLAN;
  const clusters = plan.clusters || [];
  const outliers = plan.outliers || [];
  const av = plan.active_view || {};
  const activeCid = av.cluster_id || (clusters[0]?.cluster_id || outliers[0]?.outlier_id || '');
  const activeLevel = av.level || 'm3';

  if ($('rtClusterCountTag')) {
    const outN = outliers.reduce((a, o) => a + (o.count || 0), 0);
    $('rtClusterCountTag').textContent = `${clusters.length} 个版面` + (outN ? ` · 隔离 ${outN} 页` : '');
  }

  // 1) 左侧版面列表（全面去「簇/Z1」术语）
  const clEl = $('rtClusterList');
  if (clEl) {
    const items = [];
    for (const c of clusters) {
      const isAct = c.cluster_id === activeCid;
      const h = c.health || {};
      const hasApi = _rtClusterHasApi(c);
      const probed = Boolean(c.probe?.status === 'passed' && !c.probe?.stale);
      const badgeCls = probed ? 'is-done' : (hasApi ? 'is-api' : (h.status === 'defect' ? 'is-defect' : (h.status === 'warn' ? 'is-warn' : 'is-ok')));
      const badgeTxt = probed ? '已探测' : (h.summary_badge || '配对完整');
      const cfgSum = c.distill_summary || '全本地 YOLO';
      items.push(`
        <div class="rt-cluster-item ${isAct ? 'active' : ''}" data-rt-cluster="${_rtEsc(c.cluster_id)}">
          <div class="rt-cluster-top">
            <span>${_rtEsc(c.label)}</span>
            <span class="badge">${c.count} 页</span>
          </div>
          <div class="rt-cluster-sub">
            <span>${_rtEsc(c.summary || '')}</span>
            <span class="rt-h-pill ${badgeCls}">${_rtEsc(badgeTxt)}</span>
          </div>
          <div class="rt-cluster-cfg ${hasApi ? '' : 'is-yolo'}">${_rtEsc(cfgSum)}</div>
        </div>
      `);
    }
    for (const o of outliers) {
      const isAct = o.outlier_id === activeCid;
      items.push(`
        <div class="rt-cluster-item outlier ${isAct ? 'active' : ''}" data-rt-cluster="${_rtEsc(o.outlier_id)}">
          <div class="rt-cluster-top">
            <span>${_rtEsc(o.label)}</span>
            <span class="badge">${o.count} 页</span>
          </div>
          <div class="rt-cluster-sub">
            <span>自动隔离 · 不参与批标</span>
            <span>仅预览</span>
          </div>
        </div>
      `);
    }
    clEl.innerHTML = items.join('') || '<div class="muted" style="padding:8px">暂无版面分组结果</div>';
    clEl.querySelectorAll('[data-rt-cluster]').forEach(el => {
      el.onclick = () => {
        _rtExitFocusLock();
        sendRoutingView({ cluster_id: el.dataset.rtCluster, page_id: '', level: activeLevel });
      };
    });
  }

  // 2) 左侧当前版面分区 1:1 配对体检列表（同时展示选择区 + 非选区）
  const activeCl = clusters.find(c => c.cluster_id === activeCid) || null;
  const slotEl = $('rtSlotList');
  if (slotEl) {
    if (!activeCl) {
      slotEl.innerHTML = '<div class="muted" style="padding:10px;font-size:12px">当前为隔离异常/空白页，仅支持右侧预览。</div>';
    } else {
      const tree = _rtActiveTreeForCluster(activeCl);
      const m2Targets = new Set(_rtResolveStageTargetSlots(activeCl, 'm2', tree));
      const m3Targets = new Set(_rtResolveStageTargetSlots(activeCl, 'm3', tree));
      const probe = _rtActiveProbeForCurrentPage(activeCl);
      const cards = [];

      for (const cs of (activeCl.choice_slots || [])) {
        const sh = cs.health || {};
        const isApi = m2Targets.has(cs.slot_id);
        const isDone = Boolean(probe && !probe.stale && isApi);
        const isDef = sh.status === 'defect';
        const stateCls = isDone ? 'is-done' : (isApi ? 'is-api' : (isDef ? 'is-defect' : ''));
        const pillTxt = isDone ? 'API 已探测' : (isApi ? 'M2 API' : (isDef ? '配对异常' : 'YOLO 正常'));
        const pillCls = isDone ? 'is-done' : (isApi ? 'is-api' : (isDef ? 'is-defect' : 'is-ok'));
        cards.push(`
          <div class="rt-slot-card ${stateCls}" data-rt-zone-card="m2:${_rtEsc(cs.slot_id)}">
            <div class="rt-slot-head">
              <span>${_rtEsc(cs.display_name || cs.label || cs.slot_id)}</span>
              <span class="rt-h-pill ${pillCls}">${pillTxt}</span>
            </div>
            <div class="rt-slot-metric">${_rtEsc(sh.reason || `题号 ${sh.num_cnt || 0} / 选项 ${sh.opt_cnt || 0}`)}</div>
          </div>
        `);
      }

      for (const s of (activeCl.slots || [])) {
        const sh = s.health || {};
        const isApi = m3Targets.has(s.slot_id) || s.m3_engine === 'vlm_api';
        const isDone = Boolean(probe && !probe.stale && isApi);
        const isDef = sh.status === 'defect';
        const isPulse = ROUTING_PULSE_SLOT === `${activeCl.cluster_id}:${s.slot_id}`;
        const stateCls = [isDone ? 'is-done' : (isApi ? 'is-api' : (isDef ? 'is-defect' : '')), isPulse ? 'is-pulse' : ''].filter(Boolean).join(' ');
        const pillTxt = isDone ? 'API 已探测' : (isApi ? 'M3 API' : (isDef ? '配对异常' : 'YOLO 正常'));
        const pillCls = isDone ? 'is-done' : (isApi ? 'is-api' : (isDef ? 'is-defect' : 'is-ok'));
        cards.push(`
          <div class="rt-slot-card ${stateCls}" data-rt-zone-card="m3:${_rtEsc(s.slot_id)}">
            <div class="rt-slot-head">
              <span>${_rtEsc(s.display_name || s.label || s.slot_id)}</span>
              <span class="rt-h-pill ${pillCls}">${pillTxt}</span>
            </div>
            <div class="rt-slot-metric">${_rtEsc(sh.reason || `大题号 ${sh.num_cnt || 0} / 大题框 ${sh.big_cnt || 0}`)}</div>
            ${s.ai_reason ? `<div class="rt-ai-reason">AI：${_rtEsc(s.ai_reason)}</div>` : ''}
          </div>
        `);
      }

      slotEl.innerHTML = cards.join('') || '<div class="muted" style="padding:8px;font-size:12px">本版面无选择/非选区</div>';
      slotEl.querySelectorAll('[data-rt-zone-card]').forEach(card => {
        const [st, sid] = String(card.dataset.rtZoneCard || '').split(':');
        card.onmouseenter = () => { ROUTING_HOVER_SLOT = sid; drawRoutingCanvas(); };
        card.onmouseleave = () => { if (ROUTING_HOVER_SLOT === sid) { ROUTING_HOVER_SLOT = ''; drawRoutingCanvas(); } };
        card.onclick = () => {
          _rtEnterFocusLock(st, st, { grow: [], presetZone: sid });
        };
      });
    }
  }

  // 3) 顶部常驻横向状态树
  renderTreeWorkbench();

  // 4) 模板列表刷新
  _renderPresetList();

  // 5) 层级 tab & 对照模式开关 & 页码指示
  document.querySelectorAll('.rt-level-tab').forEach(b => {
    b.classList.toggle('active', b.dataset.rtLevel === activeLevel);
  });
  const activeProbe = _rtActiveProbeForCurrentPage(activeCl);
  const pageHasVlm = (ROUTING_PAGE?.boxes || []).some(b => b.source === 'vlm_api');
  const cmpTabs = $('rtCompareTabs');
  if (cmpTabs) {
    cmpTabs.classList.toggle('hidden', !activeProbe && !pageHasVlm);
    cmpTabs.querySelectorAll('.rt-cmp-btn').forEach(btn => {
      btn.classList.toggle('active', btn.dataset.cmpMode === ROUTING_COMPARE_MODE);
    });
  }

  const grpPages = (activeCl || outliers.find(o => o.outlier_id === activeCid))?.page_ids || [];
  const curPid = ROUTING_PAGE?.page_id || av.page_id || '';
  const pIdx = Math.max(0, grpPages.indexOf(curPid));
  if ($('rtPageLabel')) {
    const isRep = activeCl && activeCl.representative_page_id === curPid;
    $('rtPageLabel').textContent = grpPages.length
      ? `${curPid} (${pIdx + 1}/${grpPages.length}${isRep ? ' · 代表页' : ''})`
      : '无页面';
  }
  if ($('btnRtPrevPage')) $('btnRtPrevPage').disabled = pIdx <= 0;
  if ($('btnRtNextPage')) $('btnRtNextPage').disabled = pIdx < 0 || pIdx >= grpPages.length - 1;

  // 6) 底部全宽预算与放量执行栏
  const est = plan.estimate || {};
  const scopeVal = $('rtExecScopeSelect')?.value || 'cluster';
  const shownEst = (scopeVal === 'cluster' && activeCl && est.by_cluster?.[activeCl.cluster_id])
    ? est.by_cluster[activeCl.cluster_id]
    : est;

  const callParts = [];
  if (shownEst.m1_api_calls) callParts.push(`M1 ${shownEst.m1_api_calls}`);
  if (shownEst.m2_api_calls) callParts.push(`M2 ${shownEst.m2_api_calls}`);
  if (shownEst.m3_api_calls) callParts.push(`M3 ${shownEst.m3_api_calls}`);
  if (shownEst.m4_api_calls_est) callParts.push(`M4 约${shownEst.m4_api_calls_est}`);
  if ($('rtEstCalls')) $('rtEstCalls').textContent = callParts.length ? `${callParts.join(' + ')} 次` : '0 次';
  if ($('rtEstCost')) $('rtEstCost').textContent = `¥${Number(shownEst.est_cost_cny || 0).toFixed(4)}`;

  const running = Boolean(ROUTING_JOB?.running);
  const totalShownCalls = Number(shownEst.total_api_calls || shownEst.m3_api_calls || 0);
  if ($('btnRoutingExecute')) {
    $('btnRoutingExecute').disabled = running || totalShownCalls <= 0 || RT_FOCUS.active;
  }
  if ($('btnRoutingExecuteText')) {
    if (running && ROUTING_JOB?.kind === 'execute') {
      $('btnRoutingExecuteText').textContent = `执行中 ${ROUTING_JOB.done || 0}/${ROUTING_JOB.total || 0}...`;
    } else if (scopeVal === 'cluster' && activeCl) {
      $('btnRoutingExecuteText').textContent = `2. 应用到 ${activeCl.label} (${activeCl.count} 页)`;
    } else {
      $('btnRoutingExecuteText').textContent = '2. 应用到全部已配置版面';
    }
  }
  if ($('btnRoutingAutoPlan')) {
    const apBtn = $('btnRoutingAutoPlan');
    apBtn.disabled = running || clusters.length === 0;
    const apSpan = apBtn.querySelector('span');
    if (apSpan) apSpan.textContent = (running && ROUTING_JOB?.kind === 'auto_plan') ? 'AI 体检分配中...' : '一键 AI 体检分配';
  }
  if ($('btnRoutingStop')) $('btnRoutingStop').classList.toggle('hidden', !running);
  if ($('routingWorkspace')) $('routingWorkspace').classList.toggle('ai-live', running && ROUTING_JOB?.kind === 'auto_plan');
  if ($('rtScanBeam')) $('rtScanBeam').classList.toggle('hidden', !ROUTING_SCANNING);

  if ($('rtExecMsg')) {
    if (running && ROUTING_JOB?.message) {
      $('rtExecMsg').textContent = ROUTING_JOB.message;
    } else if (activeCl?.probe?.status === 'passed' && !activeCl.probe.stale) {
      $('rtExecMsg').textContent = `代表页已单图探测通过，应用整批时 ${activeCl.probe.page_id} 将自动零扣费复用。`;
    } else if (plan.last_execution) {
      const le = plan.last_execution;
      $('rtExecMsg').textContent = `上次已处理 ${le.succeeded} 页，实花 ¥${Number(le.cost_cny || 0).toFixed(4)}${le.reused_probe_pages ? `（复用探测 ${le.reused_probe_pages} 页）` : ''}`;
    } else {
      $('rtExecMsg').textContent = '在上方状态树点选要走 API 的层级，建议先点「1. 单图探测当前页」再放量。';
    }
  }

  // 7) 悬浮 AI 播报
  const toastEl = $('rtAiToast');
  if (toastEl) {
    const showAi = av.actor === 'ai' && av.message;
    toastEl.textContent = showAi ? av.message : '';
    toastEl.classList.toggle('hidden', !showAi);
  }

  // 8) 加载代表页/当前页原图并重绘 4 色画布
  if (ROUTING_PAGE && ROUTING_PAGE.image_url) {
    if (ROUTING_IMG_URL !== ROUTING_PAGE.image_url) {
      ROUTING_IMG_URL = ROUTING_PAGE.image_url;
      const im = new Image();
      im.onload = () => {
        ROUTING_IMG = im;
        requestAnimationFrame(() => drawRoutingCanvas());
      };
      im.src = ROUTING_PAGE.image_url + `&t=${Date.now()}`;
    } else if (ROUTING_IMG) {
      requestAnimationFrame(() => {
        if ($('rtCanvasWrap') && $('rtCanvasWrap').clientWidth > 0) drawRoutingCanvas();
      });
    }
  }
}

/* ==================== 6. 模板列表与参考图弹窗 ==================== */
function _renderPresetList() {
  const listEl = $('rtPresetList');
  if (!listEl) return;
  const presets = ROUTING_DISTILL_DEFAULTS?.presets || {};
  const keys = Object.keys(presets);
  if (!keys.length) {
    listEl.innerHTML = '<span class="muted">暂无已存模板</span>';
    return;
  }
  listEl.innerHTML = keys.map(k => `
    <div class="rt-preset-row">
      <button type="button" class="rt-preset-apply" data-apply-preset="${_rtEsc(k)}" title="点击套用到当前版面">${_rtEsc(presets[k]?.label || k)}</button>
      <button type="button" class="rt-preset-del" data-del-preset="${_rtEsc(k)}" title="删除模板">${typeof uiIcon === 'function' ? uiIcon('trash', 'ui-ico-xs') : 'x'}</button>
    </div>
  `).join('');
  listEl.querySelectorAll('[data-apply-preset]').forEach(btn => {
    btn.onclick = () => {
      $('rtPresetPopover')?.classList.add('hidden');
      sendRoutingTree({ action: 'apply_preset', preset_name: btn.dataset.applyPreset });
    };
  });
  listEl.querySelectorAll('[data-del-preset]').forEach(btn => {
    btn.onclick = () => sendRoutingTree({ action: 'delete_preset', preset_name: btn.dataset.delPreset });
  });
}

function _renderRefModalGrid() {
  const grid = $('rtRefGrid');
  if (!grid) return;
  const cl = _rtCurrentCluster();
  const st = ROUTING_REF_MODAL_STAGE || 'm3';
  document.querySelectorAll('.rt-ref-tab').forEach(b => b.classList.toggle('active', b.dataset.refStage === st));

  const curRefs = new Set(cl?.distill_config?.ref_images?.[st] || ['auto']);
  const cands = ROUTING_REFS_CACHE?.[st] || [];
  if (!cands.length) {
    grid.innerHTML = '<div class="muted" style="grid-column:1/-1;padding:24px;text-align:center">本地训练库暂无该层级已审金标准样本。可点击上方「提取当前页为参考图」或「上传自定义图片」。</div>';
    return;
  }
  grid.innerHTML = cands.map(item => {
    const sel = curRefs.has(item.id);
    return `
      <div class="rt-ref-card ${sel ? 'is-selected' : ''}" data-pick-ref="${_rtEsc(item.id)}">
        <img src="${_rtEsc(item.thumb_url)}" alt="${_rtEsc(item.label)}" loading="lazy">
        <div class="rt-ref-card-meta">
          <div class="rt-ref-card-title">${_rtEsc(item.label)}</div>
          <div class="muted">${item.source === 'custom' ? '自定义参考图' : '金标准样本'} · ${item.box_count} 框</div>
        </div>
      </div>
    `;
  }).join('');

  grid.querySelectorAll('[data-pick-ref]').forEach(card => {
    card.onclick = async () => {
      const rid = card.dataset.pickRef;
      const cl2 = _rtCurrentCluster();
      if (!cl2) return;
      const nextRefs = _rtClone(cl2.distill_config?.ref_images || {});
      nextRefs[st] = [rid];
      await sendRoutingTree({ cluster_id: cl2.cluster_id, action: 'update', input_mode: 'with_ref', ref_images: nextRefs });
      _renderRefModalGrid();
    };
  });
}

/* ==================== 7. 大视野 4 色交互画布绘制与命中测试 ==================== */
function _rtComputeCanvasSlotZones(cl, pw, ph, boxes) {
  const zones = [];
  if (!cl) return zones;

  function _mapGroup(m1Cls, slots, stage) {
    const m1Boxes = boxes.filter(b => Number(b.cls) === m1Cls && Array.isArray(b.box) && b.box.length === 4);
    for (const s of (slots || [])) {
      const nb = s.norm_box || [0, 0, 0, 0];
      const sx1 = nb[0] * pw, sy1 = nb[1] * ph, sx2 = nb[2] * pw, sy2 = nb[3] * ph;
      let best = null, bestScore = -1;
      for (const fb of m1Boxes) {
        const [bx1, by1, bx2, by2] = fb.box;
        const ix = Math.max(0, Math.min(sx2, bx2) - Math.max(sx1, bx1));
        const iy = Math.max(0, Math.min(sy2, by2) - Math.max(sy1, by1));
        const inter = ix * iy;
        const union = Math.max(1, (sx2 - sx1) * (sy2 - sy1) + (bx2 - bx1) * (by2 - by1) - inter);
        const iou = inter / union;
        if (iou > bestScore) { bestScore = iou; best = fb; }
      }
      const box = (best && bestScore > 0.2) ? best.box : [sx1, sy1, sx2, sy2];
      zones.push({
        stage,
        cluster_id: cl.cluster_id,
        slot_id: s.slot_id,
        display_name: s.display_name || s.label || s.slot_id,
        box,
        slot: s,
      });
    }
  }
  _mapGroup(1, cl.choice_slots || [], 'm2');
  _mapGroup(4, cl.slots || [], 'm3');
  return zones;
}

function drawRoutingCanvas() {
  const cvs = $('rtCanvas');
  const wrap = $('rtCanvasWrap');
  if (!cvs || !ROUTING_IMG || !ROUTING_PAGE) return;
  const ctx = cvs.getContext('2d');
  const pw = ROUTING_PAGE.width || ROUTING_IMG.naturalWidth || 1000;
  const ph = ROUTING_PAGE.height || ROUTING_IMG.naturalHeight || 1400;

  const availW = Math.max(320, (wrap?.clientWidth || 760) - 24);
  const availH = Math.max(340, (wrap?.clientHeight || 540) - 24);
  const scaleW = availW / pw;
  const scaleH = availH / ph;
  const scale = ROUTING_FIT_MODE === 'fit_page'
    ? Math.min(scaleW, scaleH, 1.0)
    : Math.min(scaleW, 1.0);
  const dw = Math.max(240, Math.round(pw * scale));
  const dh = Math.max(240, Math.round(ph * scale));
  const dpr = Math.min(window.devicePixelRatio || 1, 2);

  cvs.style.width = dw + 'px';
  cvs.style.height = dh + 'px';
  cvs.width = Math.round(dw * dpr);
  cvs.height = Math.round(dh * dpr);
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, dw, dh);
  ctx.drawImage(ROUTING_IMG, 0, 0, dw, dh);

  const av = ROUTING_PLAN?.active_view || {};
  const level = av.level || 'm3';
  const cl = _rtCurrentCluster();
  const tree = _rtActiveTreeForCluster(cl);
  const probe = _rtActiveProbeForCurrentPage(cl);
  const origBoxes = ROUTING_PAGE.boxes || [];
  const zones = _rtComputeCanvasSlotZones(cl, pw, ph, origBoxes);

  const m2Targets = new Set(_rtResolveStageTargetSlots(cl, 'm2', tree));
  const m3Targets = new Set(_rtResolveStageTargetSlots(cl, 'm3', tree));
  const m4Active = tree.m4?.engine === 'vlm_api';

  const pageHealth = ROUTING_PAGE.health || {};
  const wantClasses = level === 'm1' ? new Set([0, 1, 4])
    : (level === 'm2' ? new Set([1, 2, 3])
      : (level === 'm3' ? new Set([4, 5, 6])
        : (level === 'm4' ? new Set([5, 7, 9]) : new Set([0, 1, 2, 3, 4, 5, 6, 7, 9]))));

  function _drawBox(b, { color, fill = '', lw = 1.6, dash = [], tag = '', tagPos = 'top_left' }) {
    if (!Array.isArray(b.box) || b.box.length !== 4) return;
    const x1 = b.box[0] * scale, y1 = b.box[1] * scale;
    const bw = (b.box[2] - b.box[0]) * scale, bh = (b.box[3] - b.box[1]) * scale;
    ctx.save();
    if (fill) {
      ctx.fillStyle = fill;
      ctx.fillRect(x1, y1, bw, bh);
    }
    ctx.strokeStyle = color;
    ctx.lineWidth = lw;
    if (dash.length) ctx.setLineDash(dash);
    ctx.strokeRect(x1, y1, bw, bh);
    if (tag) {
      ctx.setLineDash([]);
      ctx.font = '700 10px "Microsoft YaHei", sans-serif';
      const tw = ctx.measureText(tag).width + 8;
      const th = 14;
      let tx = x1;
      let ty = Math.max(0, y1 - th - 1);
      if (tagPos === 'inside_tr') {
        tx = Math.max(x1 + 2, x1 + bw - tw - 2);
        ty = y1 + 2;
      }
      ctx.fillStyle = color;
      ctx.fillRect(tx, ty, tw, th);
      ctx.fillStyle = '#ffffff';
      ctx.fillText(tag, tx + 4, ty + 10.5);
    }
    ctx.restore();
  }

  // 1) 根据对比模式绘制检测框（健康本地 YOLO 用低饱和冷灰蓝安静退后，API 结果用翠绿实线）
  const showYolo = !probe || ROUTING_COMPARE_MODE !== 'api_only';
  const showProbeApi = Boolean(probe && ROUTING_COMPARE_MODE !== 'yolo_only');
  const fadeYolo = Boolean(showProbeApi && ROUTING_COMPARE_MODE === 'compare');

  if (showYolo) {
    for (const b of origBoxes) {
      const cid = Number(b.cls);
      if (!wantClasses.has(cid) || cid === 1 || cid === 4) continue;
      const isVlm = b.source === 'vlm_api';
      if (isVlm && ROUTING_COMPARE_MODE === 'yolo_only') continue;
      if (isVlm) {
        _drawBox(b, { color: '#10b981', fill: 'rgba(16,185,129,0.08)', lw: 2.2, tag: cid === 5 ? 'API' : '', tagPos: 'inside_tr' });
      } else {
        const col = fadeYolo ? 'rgba(100,116,139,0.48)' : (cid === 6 || cid === 2 ? '#475569' : '#64748b');
        _drawBox(b, {
          color: col,
          fill: fadeYolo ? '' : 'rgba(100,116,139,0.04)',
          lw: cid === 5 || cid === 3 ? 1.6 : 1.3,
          dash: fadeYolo ? [4, 3] : [],
        });
      }
    }
  }

  // 2) 绘制 1:1 配对体检发现的孤儿框（珊瑚红 #ef4444 高亮标出未配对题号/大题框/选项）
  const orphanList = (showProbeApi && ROUTING_COMPARE_MODE === 'api_only')
    ? (probe.after_health?.orphan_boxes || [])
    : (pageHealth.orphan_boxes || []);
  for (const ob of orphanList) {
    const cid = Number(ob.cls);
    if (!wantClasses.has(cid)) continue;
    _drawBox(ob, {
      color: '#ef4444',
      fill: 'rgba(239,68,68,0.14)',
      lw: 2.4,
      dash: [5, 3],
      tag: ob.reason || '未配对',
    });
  }

  // 3) 若有单图探测结果，在对照 / 仅看 API 模式下叠加翠绿实线 API 新框（角标置于框内右上角避免遮挡区块头）
  if (showProbeApi) {
    for (const ab of (probe.api_boxes || [])) {
      const cid = Number(ab.cls);
      if (!wantClasses.has(cid)) continue;
      _drawBox(ab, {
        color: '#10b981',
        fill: 'rgba(16,185,129,0.10)',
        lw: 2.5,
        tag: cid === 5 || cid === 4 || cid === 1 ? 'API 新框' : '',
        tagPos: 'inside_tr',
      });
    }
  }

  // 4) 绘制选择区 / 非选区外轮廓（4 色状态体系：灰蓝正常 / 珊瑚红缺陷 / 电光紫已配 API / 翠绿已探测）
  const hitZones = [];
  for (const z of zones) {
    if (level === 'm2' && z.stage !== 'm2') continue;
    if ((level === 'm3' || level === 'm4') && z.stage !== 'm3') continue;
    const x1 = z.box[0] * scale, y1 = z.box[1] * scale;
    const x2 = z.box[2] * scale, y2 = z.box[3] * scale;
    const isApi = z.stage === 'm2' ? m2Targets.has(z.slot_id) : (m3Targets.has(z.slot_id) || z.slot?.m3_engine === 'vlm_api');
    const isProbed = Boolean(probe && !probe.stale && isApi);
    const zh = z.stage === 'm2'
      ? (pageHealth.choice_slot_health?.[z.slot_id] || z.slot?.health || {})
      : (pageHealth.fill_slot_health?.[z.slot_id] || z.slot?.health || {});
    const isDef = zh.status === 'defect';
    const isHover = ROUTING_HOVER_SLOT === z.slot_id;
    const isAiHl = av.highlight_slot === z.slot_id;

    let stroke = '#64748b';
    let fill = 'rgba(100,116,139,0.03)';
    let dash = [];
    let lw = isHover ? 2.4 : 1.6;
    let pill = `${z.display_name} · 配对完整`;

    if (isProbed) {
      stroke = '#10b981';
      fill = 'rgba(16,185,129,0.08)';
      lw = isHover ? 3.2 : 2.6;
      pill = `${z.display_name} · API 已探测`;
    } else if (isApi) {
      stroke = '#7c3aed';
      fill = isHover ? 'rgba(124,58,237,0.14)' : 'rgba(124,58,237,0.08)';
      dash = [8, 5];
      lw = isHover || isAiHl ? 3.4 : 2.8;
      const clsTxt = (tree[z.stage]?.classes || []).map(c => RT_CLS_SHORT[c] || c).join('+');
      pill = `${z.display_name} · API${clsTxt ? ` [${clsTxt}]` : ''}${z.stage === 'm3' && m4Active ? ' +M4' : ''}`;
    } else if (isDef) {
      stroke = '#ef4444';
      fill = isHover ? 'rgba(239,68,68,0.10)' : 'rgba(239,68,68,0.05)';
      dash = [7, 5];
      lw = isHover ? 3.0 : 2.4;
      pill = `${z.display_name} · ${zh.reason || '配对异常'}`;
    }

    ctx.save();
    ctx.fillStyle = fill;
    ctx.fillRect(x1, y1, x2 - x1, y2 - y1);
    if (isApi || isAiHl) {
      ctx.shadowColor = 'rgba(124,58,237,0.38)';
      ctx.shadowBlur = 12;
    }
    ctx.strokeStyle = stroke;
    ctx.lineWidth = lw;
    if (dash.length) ctx.setLineDash(dash);
    ctx.strokeRect(x1, y1, x2 - x1, y2 - y1);
    ctx.restore();

    // 顶部角标
    ctx.save();
    ctx.font = '700 11.5px "Microsoft YaHei", sans-serif';
    const tw = ctx.measureText(pill).width + 14;
    const th = 20;
    const py = Math.max(2, y1 - th - 2);
    ctx.fillStyle = stroke;
    ctx.beginPath();
    ctx.roundRect(x1, py, tw, th, 5);
    ctx.fill();
    ctx.fillStyle = '#ffffff';
    ctx.fillText(pill, x1 + 7, py + 14);
    ctx.restore();

    hitZones.push({ ...z, x1, y1, x2, y2 });
  }

  // 5) 聚焦锁定态画布聚光灯：压暗无关区域，突出当前聚焦分支所关联的区域
  if (RT_FOCUS.active && (RT_FOCUS.selectedStage === 'm2' || RT_FOCUS.selectedStage === 'm3' || RT_FOCUS.selectedStage === 'm4')) {
    const focusSt = RT_FOCUS.selectedStage === 'm4' ? 'm3' : RT_FOCUS.selectedStage;
    const targetIds = new Set(_rtResolveStageTargetSlots(cl, focusSt, tree));
    const brightRects = hitZones.filter(z => z.stage === focusSt && (!targetIds.size || targetIds.has(z.slot_id)));
    if (brightRects.length) {
      ctx.save();
      ctx.fillStyle = 'rgba(15, 23, 42, 0.34)';
      ctx.beginPath();
      ctx.rect(0, 0, dw, dh);
      for (const r of brightRects) {
        ctx.rect(r.x1 - 4, r.y1 - 4, (r.x2 - r.x1) + 8, (r.y2 - r.y1) + 8);
      }
      ctx.fill('evenodd');
      for (const r of brightRects) {
        ctx.strokeStyle = '#7c3aed';
        ctx.lineWidth = 3;
        ctx.shadowColor = 'rgba(124,58,237,0.55)';
        ctx.shadowBlur = 16;
        ctx.strokeRect(r.x1 - 3, r.y1 - 3, (r.x2 - r.x1) + 6, (r.y2 - r.y1) + 6);
      }
      ctx.restore();
    }
  }

  cvs._rtHitZones = hitZones;
}

/* ==================== 8. 后端接口调用与 SSE 实时演播 ==================== */
async function sendRoutingView(patch) {
  try {
    const r = await api('/api/routing/view', {
      method: 'POST',
      body: JSON.stringify({ ...patch, source: 'gui' }),
    });
    if (r && r.ok) {
      ROUTING_PLAN = r.plan;
      ROUTING_PAGE = r.page || ROUTING_PAGE;
      renderRoutingHub();
    }
  } catch (e) { _rtNotify('切换预览失败：' + e.message, true); }
}

async function sendRoutingSelect(clusterId, slotId, patch) {
  try {
    const r = await api('/api/routing/select', {
      method: 'POST',
      body: JSON.stringify({ cluster_id: clusterId, slot_id: slotId, ...patch, source: 'gui' }),
    });
    if (r && r.ok) {
      ROUTING_PLAN = r.plan;
      ROUTING_PULSE_SLOT = `${clusterId}:${slotId}`;
      clearTimeout(ROUTING_PULSE_TIMER);
      ROUTING_PULSE_TIMER = setTimeout(() => { ROUTING_PULSE_SLOT = ''; }, 1600);
      syncFlowSwitchesUI(OVERVIEW, ROUTING_PLAN);
      renderRoutingSummary(OVERVIEW);
      renderRoutingHub();
    }
  } catch (e) { _rtNotify('更新选区失败：' + e.message, true); }
}

async function sendRoutingTree(payload) {
  try {
    const cl = _rtCurrentCluster();
    const r = await api('/api/routing/tree', {
      method: 'POST',
      body: JSON.stringify({
        cluster_id: payload.cluster_id || cl?.cluster_id || '',
        ...payload,
        source: 'gui',
      }),
    });
    if (r && r.ok) {
      ROUTING_PLAN = r.plan || ROUTING_PLAN;
      if (r.page) ROUTING_PAGE = r.page;
      if (r.distill_defaults) ROUTING_DISTILL_DEFAULTS = r.distill_defaults;
      syncFlowSwitchesUI(OVERVIEW, ROUTING_PLAN);
      renderRoutingSummary(OVERVIEW);
      renderRoutingHub();
      if (r.message) _rtNotify(r.message);
    } else if (r && r.error) {
      _rtNotify(r.error, true);
    }
  } catch (e) { _rtNotify('保存状态树配置失败：' + e.message, true); }
}

async function runRoutingProbe() {
  const cl = _rtCurrentCluster();
  if (!cl || ROUTING_PROBING) return;
  ROUTING_PROBING = true;
  ROUTING_SCANNING = true;
  renderRoutingHub();
  try {
    const r = await api('/api/routing/probe', {
      method: 'POST',
      body: JSON.stringify({
        cluster_id: cl.cluster_id,
        page_id: ROUTING_PAGE?.page_id || cl.representative_page_id || '',
        source: 'gui',
      }),
    });
    if (r && r.ok) {
      ROUTING_PLAN = r.plan || ROUTING_PLAN;
      if (r.page) ROUTING_PAGE = r.page;
      ROUTING_COMPARE_MODE = 'compare';
      if (r.message) _rtNotify(r.message);
    } else {
      _rtNotify(r?.error || '单图探测失败', true);
    }
  } catch (e) {
    _rtNotify('单图探测失败：' + e.message, true);
  } finally {
    ROUTING_PROBING = false;
    ROUTING_SCANNING = false;
    renderRoutingHub();
  }
}

function handleRoutingSseEvent(ev) {
  if (!ev || ev.step !== 'routing_plan') return;
  if (ev.plan) ROUTING_PLAN = ev.plan;
  if (ev.routing_job) ROUTING_JOB = ev.routing_job;
  if (ev.distill_defaults) ROUTING_DISTILL_DEFAULTS = ev.distill_defaults;

  if (ev.action === 'scan_start') {
    ROUTING_SCANNING = true;
    if (!ROUTING_EXPANDED) _setRoutingExpanded(true);
  } else if (ev.action === 'defects_found') {
    ROUTING_SCANNING = true;
  } else if (ev.action === 'tree_step') {
    ROUTING_AI_PULSE_STAGE = ev.stage || 'm3';
    if (ev.cluster_id && ev.slot_id) ROUTING_PULSE_SLOT = `${ev.cluster_id}:${ev.slot_id}`;
    clearTimeout(ROUTING_PULSE_TIMER);
    ROUTING_PULSE_TIMER = setTimeout(() => {
      ROUTING_PULSE_SLOT = '';
      ROUTING_AI_PULSE_STAGE = '';
      renderTreeWorkbench();
    }, 1500);
  } else if (ev.action === 'auto_plan_done' || ev.action === 'execute_done') {
    ROUTING_SCANNING = false;
    ROUTING_AI_PULSE_STAGE = '';
  }

  if (ev.source === 'ai' && !ROUTING_EXPANDED) {
    _setRoutingExpanded(true);
  }
  if (ev.action === 'select' && Array.isArray(ev.changed_slots) && ev.changed_slots.length) {
    ROUTING_PULSE_SLOT = ev.changed_slots[ev.changed_slots.length - 1];
    clearTimeout(ROUTING_PULSE_TIMER);
    ROUTING_PULSE_TIMER = setTimeout(() => { ROUTING_PULSE_SLOT = ''; drawRoutingCanvas(); }, 1800);
  }
  if (ev.message && (ev.action === 'auto_plan_done' || ev.action === 'execute_done' || ev.action === 'probe_done')) {
    _rtNotify(ev.message);
  }

  syncFlowSwitchesUI(OVERVIEW, ROUTING_PLAN);
  renderRoutingSummary(OVERVIEW);

  const av = ROUTING_PLAN?.active_view || {};
  const needPageReload = (av.page_id && ROUTING_PAGE && av.page_id !== ROUTING_PAGE.page_id)
    || ev.action === 'execute_done'
    || ev.action === 'cluster'
    || ev.action === 'switches'
    || ev.action === 'probe_done';
  if (needPageReload) {
    loadRoutingPlan(ev.batch_id || OVERVIEW?.active_batch?.batch_id || '', true);
  } else if (ROUTING_EXPANDED) {
    renderRoutingHub();
  }
}

/* ==================== 9. 事件绑定 ==================== */
function _bindRoutingEvents() {
  // 1) 同级处理选项条三开关
  if ($('swFilterUnmatchedM3')) {
    $('swFilterUnmatchedM3').onchange = async (e) => {
      const want = Boolean(e.target.checked);
      e.target.disabled = true;
      try {
        const r = await api('/api/routing/switches', {
          method: 'POST',
          body: JSON.stringify({ filter_unmatched_m3: want, source: 'gui' }),
        });
        if (r && r.ok) {
          if (r.plan) ROUTING_PLAN = r.plan;
          if (r.page) ROUTING_PAGE = r.page;
          if ($('chkFilterUnmatchedM3')) $('chkFilterUnmatchedM3').checked = want;
          if (OVERVIEW?.config) OVERVIEW.config.filter_unmatched_m3 = want;
          if (OVERVIEW?.active_batch?.settings) OVERVIEW.active_batch.settings.filter_unmatched_m3 = want;
          syncFlowSwitchesUI(OVERVIEW, ROUTING_PLAN);
          renderRoutingSummary(OVERVIEW);
          renderRoutingHub();
          if (r.message) _rtNotify(r.message);
        } else {
          _rtNotify(r?.error || '切换过滤开关失败', true);
          e.target.checked = !want;
        }
      } catch (err) {
        _rtNotify('切换过滤开关失败：' + err.message, true);
        e.target.checked = !want;
      } finally {
        e.target.disabled = false;
      }
    };
  }

  if ($('swApiPrelabel')) {
    $('swApiPrelabel').onchange = async (e) => {
      const on = Boolean(e.target.checked);
      const wrap = $('routingWorkspace');
      if (wrap) {
        if (!on) wrap.dataset.userCollapsed = '1';
        else delete wrap.dataset.userCollapsed;
      }
      try {
        const r = await api('/api/routing/switches', {
          method: 'POST',
          body: JSON.stringify({ api_prelabel_enabled: on, source: 'gui' }),
        });
        if (r && r.ok && r.plan) {
          ROUTING_PLAN = r.plan;
          _setRoutingExpanded(on);
          renderRoutingSummary(OVERVIEW);
          if (on) {
            await loadRoutingPlan(OVERVIEW?.active_batch?.batch_id || '', true);
            wrap?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
          }
        }
      } catch (err) { _rtNotify('切换失败：' + err.message, true); }
    };
  }

  if ($('swHandwritingOcr')) {
    $('swHandwritingOcr').onchange = async (e) => {
      const on = Boolean(e.target.checked);
      try {
        const r = await api('/api/routing/switches', {
          method: 'POST',
          body: JSON.stringify({ ocr_handwriting_enabled: on, source: 'gui' }),
        });
        if (r && r.ok && r.plan) {
          ROUTING_PLAN = r.plan;
          syncFlowSwitchesUI(OVERVIEW, ROUTING_PLAN);
        }
      } catch (err) { _rtNotify('切换失败：' + err.message, true); }
    };
  }

  if ($('btnRunTranscribeSwitch')) {
    $('btnRunTranscribeSwitch').onclick = async () => {
      try {
        const onlyMissing = Number(OVERVIEW?.recognition_summary?.stats?.items_with_transcription || OVERVIEW?.active_batch?.stats?.items_with_transcription || 0) > 0;
        const r = await api('/api/routing/transcribe', {
          method: 'POST',
          body: JSON.stringify({ only_missing: onlyMissing, source: 'gui' }),
        });
        if (r && r.ok) {
          _rtNotify('已按当前 M3 题块启动手写识字 API');
          loadOverview(true);
        } else {
          _rtNotify(r?.error || '启动识字失败', true);
        }
      } catch (err) { _rtNotify('启动识字失败：' + err.message, true); }
    };
  }

  // 2) 顶栏操作
  if ($('btnToggleRoutingPanel')) {
    $('btnToggleRoutingPanel').onclick = () => {
      const next = !ROUTING_EXPANDED;
      const wrap = $('routingWorkspace');
      if (wrap) {
        if (!next) wrap.dataset.userCollapsed = '1';
        else delete wrap.dataset.userCollapsed;
      }
      _setRoutingExpanded(next, { syncSwitch: true });
    };
  }

  if ($('btnRoutingRecluster')) {
    $('btnRoutingRecluster').onclick = async () => {
      _rtExitFocusLock();
      try {
        const r = await api('/api/routing/cluster', { method: 'POST', body: JSON.stringify({ preserve_existing: true, source: 'gui' }) });
        if (r && r.ok) {
          ROUTING_PLAN = r.plan;
          ROUTING_PAGE = r.page || null;
          if (r.distill_defaults) ROUTING_DISTILL_DEFAULTS = r.distill_defaults;
          ROUTING_IMG_URL = '';
          renderRoutingSummary(OVERVIEW);
          renderRoutingHub();
          _rtNotify(r.message || '版面分组与配对体检已刷新');
        }
      } catch (e) { _rtNotify('重新识别版面失败：' + e.message, true); }
    };
  }

  if ($('btnRoutingAutoPlan')) {
    $('btnRoutingAutoPlan').onclick = async () => {
      _rtExitFocusLock();
      ROUTING_SCANNING = true;
      renderRoutingHub();
      try {
        const r = await api('/api/routing/auto-plan', { method: 'POST', body: JSON.stringify({ source: 'gui' }) });
        if (r && r.ok) {
          ROUTING_JOB = r.routing_job || ROUTING_JOB;
          _rtNotify('AI 正在实时体检各版面并动画点亮状态树...');
          renderRoutingHub();
        } else {
          ROUTING_SCANNING = false;
          _rtNotify(r?.error || '启动一键 AI 体检失败', true);
          renderRoutingHub();
        }
      } catch (e) {
        ROUTING_SCANNING = false;
        _rtNotify('启动一键 AI 体检失败：' + e.message, true);
        renderRoutingHub();
      }
    };
  }

  // 3) 配置与模板弹出菜单
  if ($('btnRtPresetMenu')) {
    $('btnRtPresetMenu').onclick = (e) => {
      e.stopPropagation();
      const pop = $('rtPresetPopover');
      if (!pop) return;
      const open = pop.classList.contains('hidden');
      pop.classList.toggle('hidden', !open);
      $('btnRtPresetMenu').setAttribute('aria-expanded', open ? 'true' : 'false');
    };
  }
  document.addEventListener('click', (e) => {
    const pop = $('rtPresetPopover');
    if (pop && !pop.classList.contains('hidden') && !e.target.closest('.rt-preset-wrap')) {
      pop.classList.add('hidden');
      $('btnRtPresetMenu')?.setAttribute('aria-expanded', 'false');
    }
  });
  if ($('btnRtCopyAll')) $('btnRtCopyAll').onclick = () => { $('rtPresetPopover')?.classList.add('hidden'); sendRoutingTree({ action: 'copy_to_all' }); };
  if ($('btnRtSaveDefault')) $('btnRtSaveDefault').onclick = () => {
    $('rtPresetPopover')?.classList.add('hidden');
    const maxCost = parseFloat($('rtMaxCostInput')?.value || '5') || 5.0;
    sendRoutingTree({ action: 'save_default', max_cost_cny: maxCost });
  };
  if ($('btnRtResetYolo')) $('btnRtResetYolo').onclick = () => { $('rtPresetPopover')?.classList.add('hidden'); sendRoutingTree({ action: 'reset_yolo' }); };
  if ($('btnRtSavePreset')) $('btnRtSavePreset').onclick = () => {
    const name = ($('rtPresetNameInput')?.value || '').trim();
    if (!name) { _rtNotify('请输入模板名称', true); return; }
    $('rtPresetNameInput').value = '';
    sendRoutingTree({ action: 'save_preset', preset_name: name });
  };

  // 4) 聚焦锁定抽屉按钮 + Esc 退出
  if ($('btnRtFocusApply')) $('btnRtFocusApply').onclick = () => _rtCommitFocusDraft();
  if ($('btnRtFocusCancel')) $('btnRtFocusCancel').onclick = () => { _rtExitFocusLock(); renderTreeWorkbench(); drawRoutingCanvas(); };
  if ($('btnRtFocusToYolo')) $('btnRtFocusToYolo').onclick = () => _rtRevertFocusedStageToYolo();

  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    if (!$('rtRefModal')?.classList.contains('hidden')) {
      $('rtRefModal').classList.add('hidden');
      return;
    }
    if (!$('rtPresetPopover')?.classList.contains('hidden')) {
      $('rtPresetPopover').classList.add('hidden');
      return;
    }
    if (RT_FOCUS.active) {
      _rtExitFocusLock();
      renderTreeWorkbench();
      drawRoutingCanvas();
    }
  });

  // 5) 输入模式（纯提示词 / 带参考图）+ 网格/锚点 + 单图探测
  document.querySelectorAll('.rt-mode-btn').forEach(btn => {
    btn.onclick = () => {
      const mode = btn.dataset.inputMode;
      sendRoutingTree({ action: 'update', input_mode: mode });
    };
  });
  if ($('chkRtUseGrid')) {
    $('chkRtUseGrid').onchange = (e) => sendRoutingTree({ action: 'update', use_grid: Boolean(e.target.checked) });
  }
  if ($('chkRtQnoAnchor')) {
    $('chkRtQnoAnchor').onchange = (e) => sendRoutingTree({ action: 'update', use_yolo_qno_anchor: Boolean(e.target.checked) });
  }
  if ($('btnRtProbe')) $('btnRtProbe').onclick = () => runRoutingProbe();

  // 6) 参考图选择与上传弹窗
  if ($('btnRtOpenRefPicker')) {
    $('btnRtOpenRefPicker').onclick = async () => {
      const cl = _rtCurrentCluster();
      const tree = cl?.distill_config?.tree || {};
      ROUTING_REF_MODAL_STAGE = ['m3', 'm2', 'm1', 'm4'].find(st => tree[st]?.engine === 'vlm_api') || 'm3';
      $('rtRefModal')?.classList.remove('hidden');
      await _loadRoutingRefs();
      _renderRefModalGrid();
    };
  }
  if ($('btnRtCloseRefModal')) $('btnRtCloseRefModal').onclick = () => $('rtRefModal')?.classList.add('hidden');
  if ($('rtRefModalBackdrop')) $('rtRefModalBackdrop').onclick = () => $('rtRefModal')?.classList.add('hidden');
  if ($('btnRtRefDone')) $('btnRtRefDone').onclick = () => $('rtRefModal')?.classList.add('hidden');
  document.querySelectorAll('.rt-ref-tab').forEach(tab => {
    tab.onclick = () => {
      ROUTING_REF_MODAL_STAGE = tab.dataset.refStage || 'm3';
      _renderRefModalGrid();
    };
  });
  if ($('btnRtRefUseAuto')) {
    $('btnRtRefUseAuto').onclick = async () => {
      const cl = _rtCurrentCluster();
      if (!cl) return;
      const nextRefs = _rtClone(cl.distill_config?.ref_images || {});
      nextRefs[ROUTING_REF_MODAL_STAGE] = ['auto'];
      await sendRoutingTree({ cluster_id: cl.cluster_id, action: 'update', input_mode: 'with_ref', ref_images: nextRefs });
      _renderRefModalGrid();
    };
  }
  if ($('btnRtRefFromPage')) {
    $('btnRtRefFromPage').onclick = async () => {
      const cl = _rtCurrentCluster();
      try {
        const r = await api('/api/routing/refs', {
          method: 'POST',
          body: JSON.stringify({
            stage: ROUTING_REF_MODAL_STAGE,
            page_id: ROUTING_PAGE?.page_id || cl?.representative_page_id || '',
            source: 'gui',
          }),
        });
        if (r && r.ok) {
          if (r.refs) {
            ROUTING_REFS_CACHE = ROUTING_REFS_CACHE || {};
            ROUTING_REFS_CACHE[ROUTING_REF_MODAL_STAGE] = r.refs;
          }
          if (cl && r.id) {
            const nextRefs = _rtClone(cl.distill_config?.ref_images || {});
            nextRefs[ROUTING_REF_MODAL_STAGE] = [r.id];
            await sendRoutingTree({ cluster_id: cl.cluster_id, action: 'update', input_mode: 'with_ref', ref_images: nextRefs });
          }
          _renderRefModalGrid();
          _rtNotify('已将当前页样本加入参考图库');
        }
      } catch (e) { _rtNotify('提取参考图失败：' + e.message, true); }
    };
  }
  if ($('inpRtRefUpload')) {
    $('inpRtRefUpload').onchange = (e) => {
      const file = e.target.files?.[0];
      if (!file) return;
      const reader = new FileReader();
      reader.onload = async () => {
        try {
          const r = await api('/api/routing/refs', {
            method: 'POST',
            body: JSON.stringify({
              stage: ROUTING_REF_MODAL_STAGE,
              label: file.name.replace(/\.[^.]+$/, '').slice(0, 40),
              image_base64: String(reader.result || ''),
              source: 'gui',
            }),
          });
          if (r && r.ok) {
            if (r.refs) {
              ROUTING_REFS_CACHE = ROUTING_REFS_CACHE || {};
              ROUTING_REFS_CACHE[ROUTING_REF_MODAL_STAGE] = r.refs;
            }
            const cl = _rtCurrentCluster();
            if (cl && r.id) {
              const nextRefs = _rtClone(cl.distill_config?.ref_images || {});
              nextRefs[ROUTING_REF_MODAL_STAGE] = [r.id];
              await sendRoutingTree({ cluster_id: cl.cluster_id, action: 'update', input_mode: 'with_ref', ref_images: nextRefs });
            }
            _renderRefModalGrid();
            _rtNotify('自定义参考图上传成功');
          }
        } catch (err) { _rtNotify('上传参考图失败：' + err.message, true); }
      };
      reader.readAsDataURL(file);
      e.target.value = '';
    };
  }

  // 7) 批量执行 & 停止 & 范围切换
  if ($('rtMaxCostInput')) {
    $('rtMaxCostInput').oninput = () => { $('rtMaxCostInput').dataset.userEdited = '1'; };
  }
  if ($('rtExecScopeSelect')) {
    $('rtExecScopeSelect').onchange = () => renderRoutingHub();
  }
  if ($('btnRoutingExecute')) {
    $('btnRoutingExecute').onclick = async () => {
      const cl = _rtCurrentCluster();
      const maxCost = parseFloat($('rtMaxCostInput')?.value || '0') || 0;
      const scope = $('rtExecScopeSelect')?.value || 'cluster';
      try {
        const r = await api('/api/routing/execute', {
          method: 'POST',
          body: JSON.stringify({
            cluster_id: cl?.cluster_id || '',
            scope,
            max_cost_cny: maxCost,
            source: 'gui',
          }),
        });
        if (r && r.ok) {
          ROUTING_JOB = r.routing_job || ROUTING_JOB;
          _rtNotify('已开始批量应用增量 API 蒸馏（已探测页自动零扣费复用）');
          renderRoutingHub();
        } else {
          _rtNotify(r?.error || '启动失败', true);
        }
      } catch (e) { _rtNotify('启动失败：' + e.message, true); }
    };
  }
  if ($('btnRoutingStop')) {
    $('btnRoutingStop').onclick = async () => {
      try {
        const r = await api('/api/routing/stop', { method: 'POST', body: '{}' });
        _rtNotify(r.message || '已发送停止信号');
      } catch (e) { _rtNotify('停止失败：' + e.message, true); }
    };
  }

  // 8) 画布工具栏：缩放、层级、对比模式、翻页
  if ($('btnRtFitMode')) {
    $('btnRtFitMode').onclick = () => {
      ROUTING_FIT_MODE = ROUTING_FIT_MODE === 'fit_page' ? 'fit_width' : 'fit_page';
      if ($('rtFitModeText')) $('rtFitModeText').textContent = ROUTING_FIT_MODE === 'fit_page' ? '宽屏细节' : '整页全景';
      drawRoutingCanvas();
    };
  }
  document.querySelectorAll('.rt-level-tab').forEach(btn => {
    btn.onclick = () => sendRoutingView({ level: btn.dataset.rtLevel });
  });
  document.querySelectorAll('.rt-cmp-btn').forEach(btn => {
    btn.onclick = () => {
      ROUTING_COMPARE_MODE = btn.dataset.cmpMode || 'compare';
      document.querySelectorAll('.rt-cmp-btn').forEach(b => b.classList.toggle('active', b.dataset.cmpMode === ROUTING_COMPARE_MODE));
      drawRoutingCanvas();
    };
  });
  if ($('btnRtPrevPage')) {
    $('btnRtPrevPage').onclick = () => {
      const av = ROUTING_PLAN?.active_view || {};
      const grp = [...(ROUTING_PLAN?.clusters || []), ...(ROUTING_PLAN?.outliers || [])]
        .find(x => (x.cluster_id || x.outlier_id) === av.cluster_id)?.page_ids || [];
      const idx = grp.indexOf(ROUTING_PAGE?.page_id || av.page_id);
      if (idx > 0) sendRoutingView({ page_id: grp[idx - 1] });
    };
  }
  if ($('btnRtNextPage')) {
    $('btnRtNextPage').onclick = () => {
      const av = ROUTING_PLAN?.active_view || {};
      const grp = [...(ROUTING_PLAN?.clusters || []), ...(ROUTING_PLAN?.outliers || [])]
        .find(x => (x.cluster_id || x.outlier_id) === av.cluster_id)?.page_ids || [];
      const idx = grp.indexOf(ROUTING_PAGE?.page_id || av.page_id);
      if (idx >= 0 && idx + 1 < grp.length) sendRoutingView({ page_id: grp[idx + 1] });
    };
  }

  // 9) 画布直点 ↔ 上方状态树双向联动
  const cvs = $('rtCanvas');
  if (cvs) {
    function _canvasPt(e) {
      const rect = cvs.getBoundingClientRect();
      return { x: e.clientX - rect.left, y: e.clientY - rect.top };
    }
    cvs.onclick = (e) => {
      const pt = _canvasPt(e);
      const hit = (cvs._rtHitZones || []).find(z => pt.x >= z.x1 && pt.x <= z.x2 && pt.y >= z.y1 && pt.y <= z.y2);
      if (!hit) return;
      const cl = _rtCurrentCluster();
      if (!cl) return;
      if (RT_FOCUS.active && RT_FOCUS.draftTree && (RT_FOCUS.selectedStage === hit.stage)) {
        // 聚焦态内点击画布区块：直接纳入/移除该区域
        const node = RT_FOCUS.draftTree[hit.stage];
        node.scope = 'selected';
        const cur = new Set(_rtResolveStageTargetSlots(cl, hit.stage, RT_FOCUS.draftTree));
        if (cur.has(hit.slot_id) && cur.size > 1) cur.delete(hit.slot_id); else cur.add(hit.slot_id);
        node.slot_ids = Array.from(cur);
        renderTreeWorkbench();
        drawRoutingCanvas();
      } else {
        // 静息态点击画布区块：自动定位并聚焦上方状态树对应分支！
        _rtEnterFocusLock(hit.stage, hit.stage, { grow: ['m2', 'm3'], presetZone: hit.slot_id });
      }
    };
    cvs.onmousemove = (e) => {
      const pt = _canvasPt(e);
      const hit = (cvs._rtHitZones || []).find(z => pt.x >= z.x1 && pt.x <= z.x2 && pt.y >= z.y1 && pt.y <= z.y2);
      const next = hit ? hit.slot_id : '';
      cvs.classList.toggle('is-over-slot', Boolean(hit));
      if (next !== ROUTING_HOVER_SLOT) {
        ROUTING_HOVER_SLOT = next;
        drawRoutingCanvas();
      }
    };
    cvs.onmouseleave = () => {
      cvs.classList.remove('is-over-slot');
      if (ROUTING_HOVER_SLOT) {
        ROUTING_HOVER_SLOT = '';
        drawRoutingCanvas();
      }
    };
  }

  window.addEventListener('resize', () => {
    if (!ROUTING_EXPANDED) return;
    clearTimeout(ROUTING_RESIZE_TIMER);
    ROUTING_RESIZE_TIMER = setTimeout(() => {
      drawTreeConnectors();
      if (ROUTING_IMG) drawRoutingCanvas();
    }, 90);
  });

  if (typeof MutationObserver !== 'undefined') {
    const modeObs = new MutationObserver(() => {
      syncFlowSwitchesUI(OVERVIEW, ROUTING_PLAN);
      renderRoutingSummary(OVERVIEW);
      if (ROUTING_EXPANDED) {
        requestAnimationFrame(() => {
          if (document.body.dataset.workMode === 'iteration') {
            drawTreeConnectors();
            if (ROUTING_IMG) drawRoutingCanvas();
          }
        });
      }
    });
    modeObs.observe(document.body, { attributes: true, attributeFilter: ['data-work-mode'] });
  }
}

_bindRoutingEvents();
