/* ==================== Step 3：极简画布优先 + 8904 级缩放平移 + 右侧窄配置栏 + 流式接力 ==================== */
let ROUTING_PLAN = null;
let ROUTING_PAGE = null;
let ROUTING_JOB = null;
let ROUTING_DISTILL_DEFAULTS = null;
let ROUTING_REFS_CACHE = null;

let ROUTING_EXPANDED = false;
let ROUTING_IMG = null;
let ROUTING_IMG_URL = '';
let ROUTING_HOVER_SLOT = '';
let ROUTING_COMPARE_MODE = 'compare'; // 'compare' | 'api_only' | 'yolo_only'
let ROUTING_SCANNING = false;
let ROUTING_PROBING = false;
let ROUTING_LAST_BATCH = '';
let ROUTING_REF_MODAL_STAGE = 'm3';
let ROUTING_DEFECT_CURSOR = -1;
let ROUTING_CTA_ATTENTION = false;
let ROUTING_CTA_ATTN_TIMER = null;
let ROUTING_LIVE_PILL_TIMER = null;
let ROUTING_SPACE_DOWN = false;

// 右侧可折叠窄配置栏状态（默认关闭，不遮挡试卷）
let RT_DRAWER = {
  open: false,
  stage: 'm3', // 'm1' | 'm2' | 'm3' | 'm4'
  slotId: '',
};

// 8904 同款画布缩放和平移相机状态
let RT_CAM = {
  scale: 1,
  tx: 0,
  ty: 0,
  fitScale: 1,
  userMoved: false,
};

let RT_DRAG = null; // { startX, startY, tx0, ty0, moved, button }
let RT_HIT_ZONES = [];
let RT_CANVAS_RO = null;
let RT_DRAW_RAF = 0;
let RT_PAGE_FETCH_PENDING = false;

const RT_STAGE_META = {
  m1: {
    name: 'M1 版面',
    short: 'M1',
    classes: [
      { id: 0, label: '姓名学号' },
      { id: 1, label: '选择区' },
      { id: 4, label: '非选区' },
    ],
  },
  m2: {
    name: 'M2 选择',
    short: 'M2',
    classes: [
      { id: 2, label: '题号' },
      { id: 3, label: '选项 / 涂黑' },
    ],
  },
  m3: {
    name: 'M3 大题',
    short: 'M3',
    classes: [
      { id: 5, label: '大题框' },
      { id: 6, label: '大题号' },
    ],
  },
  m4: {
    name: 'M4 细框',
    short: 'M4',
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
    showBanner(isErr ? 'error' : 'gui', txt, isErr ? 5000 : 3600);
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

function _rtCurrentGroup() {
  if (!ROUTING_PLAN) return null;
  const cid = ROUTING_PLAN.active_view?.cluster_id || '';
  const cl = (ROUTING_PLAN.clusters || []).find(c => c.cluster_id === cid);
  if (cl) return { kind: 'cluster', item: cl };
  const out = (ROUTING_PLAN.outliers || []).find(o => o.outlier_id === cid);
  if (out) return { kind: 'outlier', item: out };
  if ((ROUTING_PLAN.clusters || []).length) return { kind: 'cluster', item: ROUTING_PLAN.clusters[0] };
  if ((ROUTING_PLAN.outliers || []).length) return { kind: 'outlier', item: ROUTING_PLAN.outliers[0] };
  return null;
}

function _rtClusterHasApi(cl) {
  if (!cl) return false;
  const tree = cl.distill_config?.tree || {};
  if (['m1', 'm2', 'm3', 'm4'].some(st => tree[st]?.engine === 'vlm_api')) return true;
  return (cl.slots || []).some(s => s.m3_engine === 'vlm_api' || s.m4_engine === 'vlm_api');
}

function _rtActiveTreeForCluster(cl) {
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

/* ==================== 1. 同级统一处理选项条同步 ==================== */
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
    // 迭代模式有活跃批次即显示处理选项条（识别前处于待识别引导态，不再突然消失）
    const showBar = Boolean(isHost && ab && (hasBatch || pipeRunning || isIter));
    bar.classList.toggle('hidden', !showBar);
  }

  const filterOn = _rtGetBatchFilterState(overviewData, p);
  const filtCount = Number(p?.filter_stats?.filtered_boxes ?? st.m3_unmatched_filtered ?? 0);
  const swFilt = $('swFilterUnmatchedM3');
  const pillFilt = $('swFilterUnmatchedPill');
  const chipFilt = $('optFilterUnmatchedM3');
  if (swFilt) {
    swFilt.checked = filterOn;
    swFilt.disabled = !hasBatch || pipeRunning || rtRunning;
  }
  if (chipFilt) {
    chipFilt.classList.toggle('is-filter-on', filterOn && hasBatch);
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
    swApi.checked = apiOn && hasBatch;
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
    swOcr.checked = ocrOn && hasBatch;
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

/* ==================== 2. 展开收起与摘要栏同步 ==================== */
function _setRoutingExpanded(expanded, { syncSwitch = false } = {}) {
  ROUTING_EXPANDED = Boolean(expanded);
  const ws = $('routingWorkspace');
  const body = $('routingHubBody');
  const execBar = $('routingExecBar');
  const presetBtn = $('btnRtPresetMenu');
  const toggleBtn = $('btnToggleRoutingPanel');
  if (ws) ws.classList.toggle('expanded', ROUTING_EXPANDED);
  if (body) body.classList.toggle('hidden', !ROUTING_EXPANDED);
  if (execBar) execBar.classList.toggle('hidden', !ROUTING_EXPANDED);
  if (presetBtn) presetBtn.classList.toggle('hidden', !ROUTING_EXPANDED);
  if (!ROUTING_EXPANDED) {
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
        if (!RT_CAM.userMoved) fitRoutingCanvas(false);
        scheduleDrawRoutingCanvas();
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
    if (txt) txt.textContent = '本地检测已完成，展开查看各模型真实试卷标注与整批统计';
    if (badge) { badge.textContent = '本地 YOLO'; badge.className = 'badge ok'; }
    if (batchId) loadRoutingPlan(batchId, false);
    return;
  }
  const clusters = plan.clusters || [];
  const nCl = clusters.length;
  const nDefCl = clusters.filter(c => c.health?.status === 'defect').length;
  const nWarnCl = clusters.filter(c => c.health?.status === 'warn').length;
  const est = plan.estimate || {};
  const totalCalls = Number(est.total_api_calls || est.m3_api_calls || 0);
  if (badge) {
    if (totalCalls > 0) {
      badge.textContent = `待蒸馏 · ¥${Number(est.est_cost_cny || 0).toFixed(4)}`;
      badge.className = 'badge warn';
    } else if (nDefCl > 0) {
      badge.textContent = `${clusters[0]?.health?.summary_badge || `${nDefCl} 个版面有缺框`}`;
      badge.className = 'badge err';
    } else if (nWarnCl > 0) {
      badge.textContent = clusters[0]?.health?.summary_badge || '配对完整 · 少量杂框';
      badge.className = 'badge warn';
    } else {
      badge.textContent = '配对完整 · 本地 YOLO';
      badge.className = 'badge ok';
    }
  }
  if (txt) {
    const outN = (plan.outliers || []).reduce((a, o) => a + (o.count || 0), 0);
    txt.textContent = `共 ${nCl} 个版面（有效 ${plan.valid_pages || 0}/${plan.total_pages || 0} 页${outN ? ` · 隔离 ${outN} 页` : ''}）`
      + (totalCalls > 0 ? ` · 预计 ${totalCalls} 次 API` : (nDefCl > 0 ? ' · 点击画布区域或用 AI 自动配置' : ' · 本地 YOLO 完整'));
  }
}

function renderRoutingSummary(overviewData) {
  const wrap = $('routingWorkspace');
  const preGuide = $('routingPreRecGuide');
  const toggleBtn = $('btnToggleRoutingPanel');
  const reclusterBtn = $('btnRoutingRecluster');
  const isHost = Boolean(overviewData?.is_host ?? true);
  const ab = overviewData?.active_batch;
  const isIter = _rtIsIterMode();
  const hasBatch = _rtHasRealResults(overviewData);
  const pipeRunning = Boolean(overviewData?.pipeline_job?.running);

  // 改卷模式或非主机或无批次：100% 隐藏
  if (!isHost || !ab || !isIter) {
    if (wrap) wrap.classList.add('hidden');
    if (ROUTING_EXPANDED && !isIter) _setRoutingExpanded(false);
    syncFlowSwitchesUI(overviewData, null);
    return;
  }

  if (wrap) wrap.classList.remove('hidden');

  // 迭代模式尚未跑本地 YOLO：保留入口与温和禁用引导，绝不让蒸馏区突然消失
  if (!hasBatch) {
    if (ROUTING_EXPANDED) _setRoutingExpanded(false);
    if (preGuide) preGuide.classList.remove('hidden');
    if ($('routingPreRecText')) {
      $('routingPreRecText').textContent = pipeRunning
        ? '正在运行免费本地 YOLO 检测，完成后将自动解锁各模型整批统计与按需 API 蒸馏...'
        : '请先点击上方「开始识别」运行免费本地 YOLO，完成后即可在此查看各模型效果并按需开始蒸馏。';
    }
    if ($('routingModeBadge')) {
      $('routingModeBadge').textContent = pipeRunning ? '本地识别中' : '等待本地识别';
      $('routingModeBadge').className = 'badge';
    }
    if ($('routingSummaryText')) {
      $('routingSummaryText').textContent = pipeRunning ? '本地 YOLO 运行中...' : '完成本地 YOLO 后解锁';
    }
    if (toggleBtn) toggleBtn.disabled = true;
    if (reclusterBtn) reclusterBtn.disabled = true;
    syncFlowSwitchesUI(overviewData, null);
    return;
  }

  if (preGuide) preGuide.classList.add('hidden');
  if (toggleBtn) toggleBtn.disabled = false;
  if (reclusterBtn) reclusterBtn.disabled = false;

  if (ROUTING_LAST_BATCH && ROUTING_LAST_BATCH !== ab.batch_id) {
    ROUTING_PLAN = overviewData.routing_plan || null;
    ROUTING_PAGE = null;
    ROUTING_IMG = null;
    ROUTING_IMG_URL = '';
    RT_CAM.userMoved = false;
    RT_DRAWER.open = false;
    ROUTING_DEFECT_CURSOR = -1;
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
      const prevPid = ROUTING_PAGE?.page_id || '';
      ROUTING_PLAN = r.plan;
      ROUTING_PAGE = r.page || null;
      if (ROUTING_PAGE?.page_id && ROUTING_PAGE.page_id !== prevPid) {
        RT_CAM.userMoved = false;
      }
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
      if (ROUTING_EXPANDED) renderRoutingHub();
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
      _renderAdvancedOptions();
      if (!$('rtRefModal')?.classList.contains('hidden')) _renderRefModalGrid();
    }
  } catch (_) {}
}

/* ==================== 3. 顶部唯一紧凑控制条（版面胶囊 + 统一模型视图与整批统计） ==================== */
function _getJumpablePageIds(cl, level) {
  if (!cl || !cl.health) return [];
  const h = cl.health;
  if (level === 'm1') return h.m1?.defect_page_ids || [];
  if (level === 'm2') {
    const d = h.m2?.defect_page_ids || [];
    return d.length ? d : (h.m2?.warn_page_ids || []);
  }
  if (level === 'm3' || level === 'm4') return h.m3?.defect_page_ids || [];
  // all 视图优先 M3 缺框页，再 M2 缺陷页，再 M1 缺陷页
  if ((h.m3?.defect_page_ids || []).length) return h.m3.defect_page_ids;
  if ((h.m2?.defect_page_ids || []).length) return h.m2.defect_page_ids;
  if ((h.m1?.defect_page_ids || []).length) return h.m1.defect_page_ids;
  return h.m2?.warn_page_ids || [];
}

function renderUnifiedTopBar() {
  const plan = ROUTING_PLAN;
  if (!plan) return;
  const clusters = plan.clusters || [];
  const outliers = plan.outliers || [];
  const av = plan.active_view || {};
  const activeCid = av.cluster_id || (clusters[0]?.cluster_id || outliers[0]?.outlier_id || '');
  const activeLevel = av.level || 'm3';
  const activeCl = clusters.find(c => c.cluster_id === activeCid) || null;

  // 1) 左侧版面胶囊（单版面仅显示 1 个紧凑胶囊；多版面/空白页出现时自动并行列出）
  const pillWrap = $('rtLayoutPills');
  if (pillWrap) {
    const pills = [];
    for (const c of clusters) {
      const isAct = c.cluster_id === activeCid;
      pills.push(`
        <button type="button" class="rt-layout-pill ${isAct ? 'active' : ''}" data-rt-cluster="${_rtEsc(c.cluster_id)}" title="${_rtEsc(c.summary || '')}">
          <span>${_rtEsc(c.label)}</span>
          <span class="rt-layout-cnt">${c.count}页</span>
        </button>
      `);
    }
    for (const o of outliers) {
      const isAct = o.outlier_id === activeCid;
      const shortLbl = o.outlier_id === 'outlier:empty' ? '空白' : (o.outlier_id === 'outlier:error' ? '异常' : '特殊版面');
      pills.push(`
        <button type="button" class="rt-layout-pill is-outlier ${isAct ? 'active' : ''}" data-rt-cluster="${_rtEsc(o.outlier_id)}" title="${_rtEsc(o.label)}（自动隔离，仅预览）">
          <span>${_rtEsc(shortLbl)}</span>
          <span class="rt-layout-cnt">${o.count}页</span>
        </button>
      `);
    }
    pillWrap.innerHTML = pills.join('');
    pillWrap.querySelectorAll('[data-rt-cluster]').forEach(btn => {
      btn.onclick = () => {
        ROUTING_DEFECT_CURSOR = -1;
        sendRoutingView({ cluster_id: btn.dataset.rtCluster, page_id: '', level: activeLevel });
      };
    });
  }

  // 2) 中央统一模型视图与免费批次统计栏（全部 | M1 | M2 | M3 | M4）
  const modelBar = $('rtModelBar');
  if (modelBar) {
    const h = activeCl?.health || {};
    const tree = _rtActiveTreeForCluster(activeCl);
    const items = [
      { key: 'all', name: '全部', stat: '', dot: '', hasApi: false, statTone: '' },
    ];
    for (const st of ['m1', 'm2', 'm3', 'm4']) {
      const meta = RT_STAGE_META[st];
      const sh = h[st] || {};
      const node = tree[st] || {};
      const hasApi = node.engine === 'vlm_api';
      const status = sh.status || 'ok';
      let dot = 'is-ok';
      let statTone = '';
      if (hasApi) {
        dot = 'is-api';
      } else if (status === 'defect') {
        dot = 'is-defect';
        statTone = 'is-defect-stat';
      } else if (status === 'warn') {
        dot = 'is-warn';
        statTone = 'is-warn-stat';
      } else if (st === 'm4' && status === 'empty') {
        dot = '';
      }
      const clsShort = (node.classes || []).map(c => RT_CLS_SHORT[c] || c).join('+');
      items.push({
        key: st,
        name: meta.name,
        stat: sh.short_stat || '',
        dot,
        hasApi,
        clsShort,
        statTone,
      });
    }

    modelBar.innerHTML = items.map(it => {
      const act = activeLevel === it.key ? 'active' : '';
      const apiCls = it.hasApi ? 'has-api' : '';
      const tip = it.key === 'all'
        ? '叠加显示全部 YOLO 模型框'
        : `查看 ${it.name} 在真实试卷上的标注效果（再次点击或点画布区域可展开参数配置）`;
      return `
        <button type="button" class="rt-model-chip ${act} ${apiCls} ${it.statTone}" data-rt-level="${it.key}" title="${_rtEsc(tip)}">
          ${it.dot ? `<i class="rt-model-dot ${it.dot}"></i>` : ''}
          <span class="rt-model-name">${_rtEsc(it.name)}</span>
          ${it.hasApi
            ? `<span class="rt-model-api-tag">待蒸馏${it.clsShort ? `·${_rtEsc(it.clsShort)}` : ''}</span>`
            : (it.stat ? `<span class="rt-model-stat">${_rtEsc(it.stat)}</span>` : '')}
        </button>
      `;
    }).join('');

    modelBar.querySelectorAll('[data-rt-level]').forEach(btn => {
      btn.onclick = () => {
        const lvl = btn.dataset.rtLevel;
        const wasSame = (ROUTING_PLAN?.active_view?.level || 'm3') === lvl;
        ROUTING_DEFECT_CURSOR = -1;
        if (lvl !== 'all' && activeCl) {
          if (RT_DRAWER.open || wasSame || lvl === 'm1' || lvl === 'm4') {
            _openConfigDrawer(lvl, '');
          }
        }
        sendRoutingView({ level: lvl });
      };
    });
  }

  // 3) 右侧「跳至异常页」与「配置栏」按钮
  const jumpBtn = $('btnRtJumpDefect');
  const jumpTxt = $('btnRtJumpDefectText');
  const jumpIds = _getJumpablePageIds(activeCl, activeLevel);
  if (jumpBtn && jumpTxt) {
    const showJump = Boolean(activeCl && jumpIds.length > 0);
    jumpBtn.classList.toggle('hidden', !showJump);
    if (showJump) {
      const h = activeCl.health || {};
      const isWarnOnly = (activeLevel === 'm2' && (h.m2?.defect_pages || 0) === 0 && (h.m2?.warn_pages || 0) > 0);
      const cnt = activeLevel === 'm3' ? (h.m3?.defect_pages || jumpIds.length)
        : (activeLevel === 'm2' ? ((h.m2?.defect_pages || 0) || (h.m2?.warn_pages || jumpIds.length)) : jumpIds.length);
      jumpTxt.textContent = isWarnOnly ? `看杂框页 (${cnt})` : `跳至异常页 (${cnt})`;
    }
  }

  const drawerToggle = $('btnRtToggleDrawer');
  if (drawerToggle) {
    drawerToggle.disabled = !activeCl;
    drawerToggle.setAttribute('aria-expanded', RT_DRAWER.open ? 'true' : 'false');
    drawerToggle.classList.toggle('soft', RT_DRAWER.open);
  }
}

/* ==================== 4. 右侧可折叠窄配置栏（Layer 1 核心 + Layer 2 折叠高级） ==================== */
function _openConfigDrawer(stage, slotId = '') {
  const cl = _rtCurrentCluster();
  if (!cl) return;
  RT_DRAWER.open = true;
  if (stage && ['m1', 'm2', 'm3', 'm4'].includes(stage)) {
    RT_DRAWER.stage = stage;
  }
  RT_DRAWER.slotId = slotId || '';
  renderConfigDrawer();
  renderUnifiedTopBar();
  scheduleDrawRoutingCanvas();
}

function _closeConfigDrawer() {
  if (!RT_DRAWER.open) return;
  RT_DRAWER.open = false;
  RT_DRAWER.slotId = '';
  renderConfigDrawer();
  renderUnifiedTopBar();
  scheduleDrawRoutingCanvas();
}

function _buildPatchedTree(cl, mutator) {
  const nextTree = _rtClone(_rtActiveTreeForCluster(cl));
  mutator(nextTree);
  return nextTree;
}

function renderConfigDrawer() {
  const drawer = $('rtConfigDrawer');
  const coreEl = $('rtDrawerCore');
  const titleEl = $('rtDrawerTitle');
  const subEl = $('rtDrawerSub');
  const statusPill = $('rtDrawerStatusPill');
  if (!drawer || !coreEl) return;

  const cl = _rtCurrentCluster();
  if (!RT_DRAWER.open || !cl) {
    drawer.classList.add('hidden');
    return;
  }
  drawer.classList.remove('hidden');

  const st = ['m1', 'm2', 'm3', 'm4'].includes(RT_DRAWER.stage) ? RT_DRAWER.stage : 'm3';
  const meta = RT_STAGE_META[st];
  const tree = _rtActiveTreeForCluster(cl);
  const node = tree[st] || { engine: st === 'm4' ? 'skip' : 'yolo', classes: [] };
  const isApi = node.engine === 'vlm_api';
  const h = cl.health || {};
  const sh = h[st] || {};
  const slots = st === 'm2' ? (cl.choice_slots || []) : (st === 'm3' ? (cl.slots || []) : []);
  const focusSlot = RT_DRAWER.slotId ? slots.find(s => s.slot_id === RT_DRAWER.slotId) : null;
  const effTargets = new Set(_rtResolveStageTargetSlots(cl, st, tree));
  const checkedCls = new Set((node.classes || []).map(Number));

  // 标题与状态胶囊
  if (titleEl) {
    titleEl.textContent = focusSlot ? `${focusSlot.display_name || focusSlot.slot_id} · ${meta.name}` : `${meta.name}配置`;
  }
  if (statusPill) {
    if (isApi) {
      statusPill.textContent = '待蒸馏';
      statusPill.className = 'rt-h-pill is-api';
    } else if (sh.status === 'defect') {
      statusPill.textContent = '有缺框';
      statusPill.className = 'rt-h-pill is-defect';
    } else if (sh.status === 'warn') {
      statusPill.textContent = '轻微杂框';
      statusPill.className = 'rt-h-pill is-warn';
    } else {
      statusPill.textContent = st === 'm4' ? '未启用' : '本地 YOLO';
      statusPill.className = 'rt-h-pill is-ok';
    }
  }
  if (subEl) {
    if (focusSlot && focusSlot.health?.reason) {
      subEl.textContent = focusSlot.health.reason;
    } else if (sh.short_stat) {
      subEl.textContent = `整批统计：${sh.short_stat}`;
    } else {
      subEl.textContent = `${cl.label} · 共 ${cl.count || 0} 页`;
    }
  }

  // 智能推荐类别（例如 M3 大题号整批一致、仅大题框漏切 → 推荐仅选 5 大题框）
  const recCls = new Set();
  if (st === 'm3') {
    const slotH = focusSlot?.health || {};
    const qnoStable = (slotH.num_consistent_pages && slotH.matched_pages && slotH.num_consistent_pages === slotH.matched_pages && slotH.mode_num > 0)
      || ((h.m3?.qno_consistent_pages || 0) === (h.m3?.total_pages || 0) && (h.m3?.qno_mode || 0) > 0);
    if (qnoStable || ((h.m3?.rep_unmatched_num || 0) > 0 && (h.m3?.rep_unmatched_big || 0) === 0)) {
      recCls.add(5);
    }
  } else if (st === 'm2' && (h.m2?.rep_unmatched_num || 0) > 0 && (h.m2?.rep_unmatched_opt || 0) === 0) {
    recCls.add(3);
  }

  let html = '';

  // 1) 引擎开关（保留本地 YOLO / 启用 API 蒸馏）
  html += `
    <div class="rt-drawer-sec">
      <div class="rt-drawer-sec-lbl"><span>处理方式</span></div>
      <div class="rt-eng-switch">
        <button type="button" class="rt-eng-btn ${!isApi ? 'active' : ''}" data-rt-eng="local">${st === 'm4' ? '暂不启用' : '本地 YOLO'}</button>
        <button type="button" class="rt-eng-btn ${isApi ? 'active is-api' : ''}" data-rt-eng="vlm_api">API 蒸馏</button>
      </div>
    </div>
  `;

  // 2) 细粒度子项勾选（多选药丸；直接点子项即可自动开启 API 蒸馏，零二次确认负担）
  html += `
    <div class="rt-drawer-sec">
      <div class="rt-drawer-sec-lbl">
        <span>蒸馏目标类别</span>
        ${isApi ? '<span class="muted">支持多选</span>' : '<span class="muted">勾选即启用</span>'}
      </div>
      <div class="rt-cls-grid">
        ${meta.classes.map(item => {
          const on = isApi && checkedCls.has(item.id);
          const rec = recCls.has(item.id) ? '<span class="rt-cls-rec">推荐</span>' : '';
          return `<button type="button" class="rt-cls-pill ${on ? 'is-checked' : ''}" data-rt-cls="${item.id}">
            ${typeof uiIcon === 'function' ? uiIcon(on ? 'checkCircle' : 'plus', 'ui-ico-xs') : ''}
            <span>${_rtEsc(item.label)}</span>${rec}
          </button>`;
        }).join('')}
      </div>
      ${st === 'm3' && isApi && checkedCls.size === 1 && checkedCls.has(5)
        ? '<div class="rt-drawer-note">保留本地精准大题号，仅由 API 补全大题框（更省费且题号零漂移）。</div>' : ''}
    </div>
  `;

  // 3) 作用范围（仅 M2 / M3 显示）
  if ((st === 'm2' || st === 'm3') && slots.length) {
    const scope = node.scope || 'defective_only';
    const defSet = new Set(h[st]?.defective_slots || []);
    const warnSet = new Set(h[st]?.warn_slots || []);
    const zoneNoun = st === 'm2' ? '选择区' : '非选区';
    html += `
      <div class="rt-drawer-sec">
        <div class="rt-drawer-sec-lbl"><span>作用范围</span></div>
        <div class="rt-scope-row">
          ${focusSlot ? `<button type="button" class="rt-scope-pill ${isApi && scope === 'selected' && effTargets.size === 1 && effTargets.has(focusSlot.slot_id) ? 'active' : ''}" data-rt-scope="only_current">仅${_rtEsc(focusSlot.display_name || focusSlot.slot_id)}</button>` : ''}
          <button type="button" class="rt-scope-pill ${isApi && scope === 'defective_only' ? 'active' : ''}" data-rt-scope="defective_only">仅缺框区</button>
          <button type="button" class="rt-scope-pill ${isApi && scope === 'all_zones' ? 'active' : ''}" data-rt-scope="all_zones">所有${zoneNoun}</button>
        </div>
        <div class="rt-zone-chip-row">
          ${slots.map(s => {
            const picked = isApi && effTargets.has(s.slot_id);
            const isDef = defSet.has(s.slot_id);
            const isWarn = !isDef && warnSet.has(s.slot_id);
            const dotCls = isDef ? 'is-defect-dot' : (isWarn ? 'is-warn-dot' : '');
            return `<button type="button" class="rt-zone-toggle ${picked ? 'is-picked' : ''} ${dotCls}" data-rt-zone="${_rtEsc(s.slot_id)}" title="${_rtEsc(s.health?.reason || '')}">
              <span>${_rtEsc(s.display_name || s.label || s.slot_id)}</span>
            </button>`;
          }).join('')}
        </div>
      </div>
    `;
  }

  // 4) AI 自动配置理由展示（若存在）
  if (focusSlot && focusSlot.ai_reason) {
    html += `<div class="rt-drawer-note is-ai">AI 建议：${_rtEsc(focusSlot.ai_reason)}</div>`;
  }

  // 5) 安全 M3 -> M4 护栏提示（绝不静默把未经人工审阅的 M3 粗框拿去切 M4 污染训练库）
  const m3ApiOn = tree.m3?.engine === 'vlm_api';
  if (st === 'm4' && m3ApiOn) {
    html += `
      <div class="rt-drawer-note is-guard">
        安全建议：当前版面已启用 M3 蒸馏。建议先完成 M3 并在 8904 核对好大题框后，再单独做 M4 蒸馏，避免粗框裁切污染 M4 训练素材。
      </div>
    `;
  }

  // 6) 多模型并行摘要（让用户清楚看到当前配了哪些模型，例如 M2 + M3 并行）
  const enabledList = ['m1', 'm2', 'm3', 'm4']
    .filter(k => tree[k]?.engine === 'vlm_api')
    .map(k => {
      const cn = (tree[k].classes || []).map(c => RT_CLS_SHORT[c] || c).join('+');
      return `${RT_STAGE_META[k].short}${cn ? `[${cn}]` : ''}`;
    });
  if (enabledList.length > 1) {
    html += `<div class="rt-drawer-note">当前已并行配置：<strong>${_rtEsc(enabledList.join(' + '))}</strong>（点底部「开始蒸馏」一次并行跑完）。</div>`;
  }

  coreEl.innerHTML = html;

  // 绑定核心参数事件（即时保存，无聚焦锁定阻滞）
  coreEl.querySelectorAll('[data-rt-eng]').forEach(btn => {
    btn.onclick = () => {
      const wantApi = btn.dataset.rtEng === 'vlm_api';
      const nextTree = _buildPatchedTree(cl, t => {
        if (!wantApi) {
          t[st].engine = st === 'm4' ? 'skip' : 'yolo';
          t[st].classes = [];
          if (st === 'm2' || st === 'm3') t[st].slot_ids = [];
        } else {
          t[st].engine = 'vlm_api';
          if (!(t[st].classes || []).length) {
            t[st].classes = recCls.size ? Array.from(recCls) : meta.classes.map(x => x.id);
          }
          if ((st === 'm2' || st === 'm3') && focusSlot) {
            t[st].scope = 'selected';
            t[st].slot_ids = [focusSlot.slot_id];
          }
        }
      });
      sendRoutingTree({ cluster_id: cl.cluster_id, action: 'update', tree: nextTree, silent: true });
    };
  });

  coreEl.querySelectorAll('[data-rt-cls]').forEach(btn => {
    btn.onclick = () => {
      const cid = Number(btn.dataset.rtCls);
      const nextTree = _buildPatchedTree(cl, t => {
        const wasApi = t[st].engine === 'vlm_api';
        const cur = new Set(wasApi ? (t[st].classes || []).map(Number) : []);
        if (cur.has(cid)) cur.delete(cid); else cur.add(cid);
        if (cur.size === 0) {
          t[st].engine = st === 'm4' ? 'skip' : 'yolo';
          t[st].classes = [];
          if (st === 'm2' || st === 'm3') t[st].slot_ids = [];
        } else {
          t[st].engine = 'vlm_api';
          t[st].classes = Array.from(cur).sort((a, b) => a - b);
          if (!wasApi && (st === 'm2' || st === 'm3') && focusSlot) {
            t[st].scope = 'selected';
            t[st].slot_ids = [focusSlot.slot_id];
          }
        }
      });
      sendRoutingTree({ cluster_id: cl.cluster_id, action: 'update', tree: nextTree, silent: true });
    };
  });

  coreEl.querySelectorAll('[data-rt-scope]').forEach(btn => {
    btn.onclick = () => {
      const sc = btn.dataset.rtScope;
      const nextTree = _buildPatchedTree(cl, t => {
        if (t[st].engine !== 'vlm_api') {
          t[st].engine = 'vlm_api';
          t[st].classes = recCls.size ? Array.from(recCls) : meta.classes.map(x => x.id);
        }
        if (sc === 'only_current' && focusSlot) {
          t[st].scope = 'selected';
          t[st].slot_ids = [focusSlot.slot_id];
        } else if (sc === 'all_zones') {
          t[st].scope = 'all_zones';
          t[st].slot_ids = slots.map(s => s.slot_id);
        } else {
          t[st].scope = 'defective_only';
          t[st].slot_ids = [];
        }
      });
      sendRoutingTree({ cluster_id: cl.cluster_id, action: 'update', tree: nextTree, silent: true });
    };
  });

  coreEl.querySelectorAll('[data-rt-zone]').forEach(btn => {
    btn.onclick = () => {
      const sid = btn.dataset.rtZone;
      RT_DRAWER.slotId = sid;
      const nextTree = _buildPatchedTree(cl, t => {
        const wasApi = t[st].engine === 'vlm_api';
        const cur = new Set(wasApi ? _rtResolveStageTargetSlots(cl, st, t) : []);
        if (cur.has(sid)) cur.delete(sid); else cur.add(sid);
        if (cur.size === 0) {
          t[st].engine = 'yolo';
          t[st].classes = [];
          t[st].slot_ids = [];
        } else {
          t[st].engine = 'vlm_api';
          if (!(t[st].classes || []).length) {
            t[st].classes = recCls.size ? Array.from(recCls) : meta.classes.map(x => x.id);
          }
          t[st].scope = cur.size === slots.length ? 'all_zones' : 'selected';
          t[st].slot_ids = Array.from(cur);
        }
      });
      sendRoutingTree({ cluster_id: cl.cluster_id, action: 'update', tree: nextTree, silent: true });
    };
  });

  _renderAdvancedOptions();
}

function _renderAdvancedOptions() {
  const cl = _rtCurrentCluster();
  const dc = cl?.distill_config || {
    input_mode: ROUTING_DISTILL_DEFAULTS?.default_input_mode || 'with_ref',
    use_grid: true,
    use_yolo_qno_anchor: true,
    ref_images: { m1: ['auto'], m2: ['auto'], m3: ['auto'], m4: ['auto'] },
  };
  const mode = dc.input_mode || 'with_ref';
  const useGrid = dc.use_grid !== false;
  const useAnchor = dc.use_yolo_qno_anchor !== false;

  if ($('rtAdvSummaryHint')) {
    const parts = [mode === 'with_ref' ? '带参考图' : '纯提示词'];
    if (useGrid) parts.push('网格');
    if (useAnchor) parts.push('题号锚点');
    $('rtAdvSummaryHint').textContent = parts.join(' · ');
  }

  document.querySelectorAll('.rt-mode-btn').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.inputMode === mode);
    btn.disabled = !cl;
  });

  const refChip = $('rtRefChip');
  if (refChip) refChip.classList.toggle('is-hidden-mode', mode !== 'with_ref');

  const activeStage = RT_DRAWER.stage || ['m3', 'm2', 'm1', 'm4'].find(st => dc.tree?.[st]?.engine === 'vlm_api') || 'm3';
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
      miniTxt.textContent = firstRefId === 'auto' ? `自动金标准 (${activeStage.toUpperCase()})` : hit.label;
    } else {
      miniImg.classList.add('hidden');
      miniTxt.textContent = firstRefId === 'auto' ? '自动金标准' : firstRefId;
    }
  }

  if ($('chkRtUseGrid')) $('chkRtUseGrid').checked = useGrid;
  if ($('chkRtQnoAnchor')) $('chkRtQnoAnchor').checked = useAnchor;

  // 行内试跑当前页按钮
  const probeBtn = $('btnRtProbe');
  const probeTxt = $('btnRtProbeText');
  const probeBadge = $('rtProbeBadge');
  const hasApi = _rtClusterHasApi(cl);
  const probeEst = cl ? ROUTING_PLAN?.estimate?.probe_by_cluster?.[cl.cluster_id] : null;
  const probeRec = cl?.probe;
  const running = Boolean(ROUTING_JOB?.running || ROUTING_PROBING);

  if (probeBtn) probeBtn.disabled = !cl || !hasApi || running;
  if (probeTxt) {
    if (ROUTING_PROBING) {
      probeTxt.textContent = '正在试跑当前页...';
    } else if (probeEst && probeEst.est_cost_cny > 0) {
      probeTxt.textContent = `试跑当前页 (约 ¥${Number(probeEst.est_cost_cny).toFixed(4)})`;
    } else {
      probeTxt.textContent = '试跑当前页';
    }
  }
  if (probeBadge) {
    if (probeRec && probeRec.status === 'passed') {
      const bm3 = probeRec.before_health?.m3;
      const am3 = probeRec.after_health?.m3;
      const diffTxt = (bm3 && am3) ? `M3 配对 ${bm3.paired}->${am3.paired}` : '试跑完成';
      probeBadge.textContent = probeRec.stale
        ? '配置已变，建议重新试跑'
        : `已试跑（${diffTxt} · 正式蒸馏自动复用）`;
      probeBadge.className = 'rt-probe-badge' + (probeRec.stale ? ' is-stale' : '');
      probeBadge.classList.remove('hidden');
    } else {
      probeBadge.classList.add('hidden');
    }
  }
}

/* ==================== 5. 主工作区与底部按钮接力渲染 ==================== */
function _triggerCtaAttention() {
  ROUTING_CTA_ATTENTION = true;
  const btn = $('btnRoutingExecute');
  if (btn) {
    btn.classList.remove('is-cta-attention');
    void btn.offsetWidth;
    btn.classList.add('is-cta-attention');
  }
  clearTimeout(ROUTING_CTA_ATTN_TIMER);
  ROUTING_CTA_ATTN_TIMER = setTimeout(() => {
    ROUTING_CTA_ATTENTION = false;
    $('btnRoutingExecute')?.classList.remove('is-cta-attention');
  }, 1400);
}

function renderRoutingHub() {
  if (!ROUTING_PLAN) return;
  const plan = ROUTING_PLAN;
  const clusters = plan.clusters || [];
  const av = plan.active_view || {};
  const activeCl = _rtCurrentCluster();
  const activeGrp = _rtCurrentGroup();

  renderUnifiedTopBar();
  renderConfigDrawer();
  _renderPresetList();

  // 画布浮条：翻页 & 对照模式
  const activeProbe = _rtActiveProbeForCurrentPage(activeCl);
  const pageHasVlm = (ROUTING_PAGE?.boxes || []).some(b => b.source === 'vlm_api');
  const cmpTabs = $('rtCompareTabs');
  if (cmpTabs) {
    cmpTabs.classList.toggle('hidden', !activeProbe && !pageHasVlm);
    cmpTabs.querySelectorAll('.rt-cmp-btn').forEach(btn => {
      btn.classList.toggle('active', btn.dataset.cmpMode === ROUTING_COMPARE_MODE);
    });
  }

  const grpPages = activeGrp?.item?.page_ids || [];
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

  // 底部执行与按钮接力栏
  const est = plan.estimate || {};
  const scopeSel = $('rtExecScopeSelect');
  if (scopeSel) {
    scopeSel.classList.toggle('hidden', clusters.length <= 1);
  }
  const scopeVal = (clusters.length > 1 && scopeSel?.value) ? scopeSel.value : 'cluster';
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
  const aiRunning = running && ROUTING_JOB?.kind === 'auto_plan';
  const execRunning = running && ROUTING_JOB?.kind === 'execute';
  const totalShownCalls = Number(shownEst.total_api_calls || shownEst.m3_api_calls || 0);
  const hasConfig = totalShownCalls > 0;

  // 按钮接力状态机：「AI 自动配置」⇄「开始蒸馏」
  const apBtn = $('btnRoutingAutoPlan');
  const apTxt = $('btnRoutingAutoPlanText');
  if (apBtn && apTxt) {
    apBtn.disabled = running || clusters.length === 0;
    apBtn.classList.toggle('is-streaming', aiRunning);
    apBtn.classList.toggle('is-secondary-muted', !aiRunning && hasConfig);
    apBtn.classList.toggle('primary', !aiRunning && !hasConfig);
    if (aiRunning) {
      const tps = Number(ROUTING_JOB?.tok_per_sec || 0);
      apTxt.textContent = tps > 0 ? `AI 分析中 · ${tps.toFixed(1)} tok/s` : 'AI 分析中...';
    } else if (hasConfig) {
      apTxt.textContent = '重新 AI 配置';
    } else {
      apTxt.textContent = 'AI 自动配置';
    }
  }

  const execBtn = $('btnRoutingExecute');
  const execTxt = $('btnRoutingExecuteText');
  if (execBtn && execTxt) {
    // 仅在任务运行中真正 disabled；空配置时保持灰态但可点击，点击给温和提示（绝不误扣钱）
    execBtn.disabled = running;
    execBtn.classList.toggle('is-idle-muted', !hasConfig && !execRunning);
    execBtn.classList.toggle('is-ready-bright', hasConfig || execRunning);
    if (ROUTING_CTA_ATTENTION && hasConfig && !running) {
      execBtn.classList.add('is-cta-attention');
    }
    if (execRunning) {
      execTxt.textContent = `蒸馏中 ${ROUTING_JOB.done || 0}/${ROUTING_JOB.total || 0}`;
    } else if (scopeVal === 'cluster' && activeCl && clusters.length > 1) {
      execTxt.textContent = `开始蒸馏 (${activeCl.label})`;
    } else {
      execTxt.textContent = '开始蒸馏';
    }
  }

  if ($('btnRoutingStop')) $('btnRoutingStop').classList.toggle('hidden', !running);
  if ($('routingWorkspace')) $('routingWorkspace').classList.toggle('ai-live', aiRunning);
  if ($('rtScanBeam')) $('rtScanBeam').classList.toggle('hidden', !ROUTING_SCANNING && !aiRunning);

  // 流式进度条与状态文字
  const progWrap = $('rtStreamProgWrap');
  if (progWrap) {
    progWrap.classList.toggle('hidden', !execRunning);
    if (execRunning) {
      const tot = Math.max(1, Number(ROUTING_JOB?.total || 1));
      const dn = Math.min(tot, Number(ROUTING_JOB?.done || 0));
      const pct = Math.round((dn / tot) * 100);
      if ($('rtStreamBar')) $('rtStreamBar').style.width = pct + '%';
      if ($('rtStreamPct')) $('rtStreamPct').textContent = `${dn}/${tot} (${pct}%)`;
    }
  }

  if ($('rtExecMsg')) {
    if (running && ROUTING_JOB?.message) {
      $('rtExecMsg').textContent = ROUTING_JOB.message + (execRunning ? ' · 8904 审阅页实时同步中' : '');
    } else if (activeCl?.probe?.status === 'passed' && !activeCl.probe.stale) {
      $('rtExecMsg').textContent = `已试跑 ${activeCl.probe.page_id}，点击「开始蒸馏」时该页自动零扣费复用`;
    } else if (hasConfig && activeCl?.distill_summary) {
      $('rtExecMsg').textContent = `已配置：${activeCl.distill_summary}（点击画布区域可微调，或直接开始蒸馏）`;
    } else if (plan.last_execution) {
      const le = plan.last_execution;
      $('rtExecMsg').textContent = `上次已蒸馏 ${le.succeeded} 页，实花 ¥${Number(le.cost_cny || 0).toFixed(4)}`;
    } else {
      $('rtExecMsg').textContent = '点击画布区域手动配置，或点右侧「AI 自动配置」一键生成配置';
    }
  }

  // 悬浮 AI 播报
  const toastEl = $('rtAiToast');
  if (toastEl) {
    const showAi = aiRunning && ROUTING_JOB?.message;
    toastEl.textContent = showAi ? ROUTING_JOB.message : '';
    toastEl.classList.toggle('hidden', !showAi);
  }

  // 加载当前页图片并重绘画布
  if (ROUTING_PAGE && ROUTING_PAGE.image_url) {
    if (ROUTING_IMG_URL !== ROUTING_PAGE.image_url) {
      ROUTING_IMG_URL = ROUTING_PAGE.image_url;
      const im = new Image();
      im.onload = () => {
        ROUTING_IMG = im;
        if (!RT_CAM.userMoved) fitRoutingCanvas(false);
        scheduleDrawRoutingCanvas();
      };
      im.src = ROUTING_PAGE.image_url + `&t=${Date.now()}`;
    } else if (ROUTING_IMG) {
      scheduleDrawRoutingCanvas();
    }
  }
}

/* ==================== 6. 模板与参考图库弹窗 ==================== */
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
    grid.innerHTML = '<div class="muted" style="grid-column:1/-1;padding:24px;text-align:center">本地训练库暂无该层级金标准样本。可点击上方「提取当前页为参考图」或「上传自定义图片」。</div>';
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

/* ==================== 7. 8904 级缩放平移画布与清晰无遮挡绘制 ==================== */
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

function _rtUpdateZoomLabel() {
  const lbl = $('rtZoomLabel');
  if (!lbl) return;
  const pct = Math.round((RT_CAM.scale / Math.max(0.01, RT_CAM.fitScale)) * 100);
  lbl.textContent = pct + '%';
}

function fitRoutingCanvas(redraw = true) {
  const wrap = $('rtCanvasWrap');
  if (!wrap || !ROUTING_IMG || !ROUTING_PAGE) return;
  const cw = wrap.clientWidth || 720;
  const ch = wrap.clientHeight || 520;
  if (cw <= 20 || ch <= 20) return;
  const pw = ROUTING_PAGE.width || ROUTING_IMG.naturalWidth || 1000;
  const ph = ROUTING_PAGE.height || ROUTING_IMG.naturalHeight || 1400;
  const padX = 24;
  const padTop = 18;
  const padBottom = 58; // 为底部悬浮控制条留足空间
  const availW = Math.max(180, cw - padX * 2);
  const availH = Math.max(180, ch - padTop - padBottom);
  const scale = Math.min(availW / pw, availH / ph);
  RT_CAM.fitScale = scale;
  RT_CAM.scale = scale;
  RT_CAM.tx = (cw - pw * scale) * 0.5;
  RT_CAM.ty = padTop + (availH - ph * scale) * 0.5;
  RT_CAM.userMoved = false;
  _rtUpdateZoomLabel();
  if (redraw) scheduleDrawRoutingCanvas();
}

function zoomRoutingAt(factor, sx = null, sy = null) {
  const wrap = $('rtCanvasWrap');
  if (!wrap || !ROUTING_IMG) return;
  const cw = wrap.clientWidth || 720;
  const ch = wrap.clientHeight || 520;
  const anchorX = sx === null ? cw * 0.5 : sx;
  const anchorY = sy === null ? ch * 0.48 : sy;
  const minS = Math.max(0.10, RT_CAM.fitScale * 0.45);
  const maxS = Math.max(4.0, RT_CAM.fitScale * 8.0);
  const nextScale = Math.max(minS, Math.min(maxS, RT_CAM.scale * factor));
  const ix = (anchorX - RT_CAM.tx) / RT_CAM.scale;
  const iy = (anchorY - RT_CAM.ty) / RT_CAM.scale;
  RT_CAM.scale = nextScale;
  RT_CAM.tx = anchorX - ix * nextScale;
  RT_CAM.ty = anchorY - iy * nextScale;
  RT_CAM.userMoved = true;
  _rtUpdateZoomLabel();
  scheduleDrawRoutingCanvas();
}

function scheduleDrawRoutingCanvas() {
  if (RT_DRAW_RAF) return;
  RT_DRAW_RAF = requestAnimationFrame(() => {
    RT_DRAW_RAF = 0;
    drawRoutingCanvas();
  });
}

function drawRoutingCanvas() {
  const cvs = $('rtCanvas');
  const wrap = $('rtCanvasWrap');
  if (!cvs || !wrap || !ROUTING_IMG || !ROUTING_PAGE) return;
  const cw = wrap.clientWidth || 0;
  const ch = wrap.clientHeight || 0;
  if (cw <= 10 || ch <= 10) return;

  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  const needW = Math.max(1, Math.round(cw * dpr));
  const needH = Math.max(1, Math.round(ch * dpr));
  if (cvs.width !== needW || cvs.height !== needH) {
    cvs.width = needW;
    cvs.height = needH;
  }

  const ctx = cvs.getContext('2d');
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, cw, ch);

  const pw = ROUTING_PAGE.width || ROUTING_IMG.naturalWidth || 1000;
  const ph = ROUTING_PAGE.height || ROUTING_IMG.naturalHeight || 1400;
  if (!RT_CAM.fitScale || !RT_CAM.userMoved) {
    fitRoutingCanvas(false);
  }
  const sc = Math.max(0.05, RT_CAM.scale);
  const inv = 1 / sc;

  ctx.save();
  ctx.translate(RT_CAM.tx, RT_CAM.ty);
  ctx.scale(sc, sc);

  // 纸张投影与底图
  ctx.save();
  ctx.shadowColor = 'rgba(15, 23, 42, 0.14)';
  ctx.shadowBlur = 18 * inv;
  ctx.shadowOffsetY = 4 * inv;
  ctx.fillStyle = '#ffffff';
  ctx.fillRect(0, 0, pw, ph);
  ctx.restore();
  ctx.drawImage(ROUTING_IMG, 0, 0, pw, ph);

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

  function _drawBox(b, { color, fill = '', lwPx = 1.5, dashPx = [], tag = '', tagPos = 'inside_tr' }) {
    if (!Array.isArray(b.box) || b.box.length !== 4) return;
    const [x1, y1, x2, y2] = b.box;
    const bw = x2 - x1;
    const bh = y2 - y1;
    ctx.save();
    if (fill) {
      ctx.fillStyle = fill;
      ctx.fillRect(x1, y1, bw, bh);
    }
    ctx.strokeStyle = color;
    ctx.lineWidth = lwPx * inv;
    if (dashPx.length) ctx.setLineDash(dashPx.map(v => v * inv));
    ctx.strokeRect(x1, y1, bw, bh);
    if (tag) {
      ctx.setLineDash([]);
      const fs = 10 * inv;
      ctx.font = `700 ${fs.toFixed(2)}px "Microsoft YaHei", sans-serif`;
      const tw = ctx.measureText(tag).width + 8 * inv;
      const th = 14 * inv;
      let tx = x1;
      let ty = Math.max(0, y1 - th - 1 * inv);
      if (tagPos === 'inside_tr') {
        tx = Math.max(x1 + 2 * inv, x2 - tw - 2 * inv);
        ty = y1 + 2 * inv;
      }
      ctx.fillStyle = color;
      ctx.fillRect(tx, ty, tw, th);
      ctx.fillStyle = '#ffffff';
      ctx.fillText(tag, tx + 4 * inv, ty + 10.5 * inv);
    }
    ctx.restore();
  }

  // 1) 子框（细轮廓、不遮字）
  const showYolo = !probe || ROUTING_COMPARE_MODE !== 'api_only';
  const showProbeApi = Boolean(probe && ROUTING_COMPARE_MODE !== 'yolo_only');
  const fadeYolo = Boolean(showProbeApi && ROUTING_COMPARE_MODE === 'compare');

  if (showYolo) {
    for (const b of origBoxes) {
      const cid = Number(b.cls);
      if (!wantClasses.has(cid)) continue;
      if ((cid === 1 || cid === 4) && level !== 'm1') continue;
      const isVlm = b.source === 'vlm_api';
      if (isVlm && ROUTING_COMPARE_MODE === 'yolo_only') continue;
      if (isVlm) {
        _drawBox(b, { color: '#10b981', fill: 'rgba(16,185,129,0.08)', lwPx: 2.0, tag: cid === 5 ? 'API' : '' });
      } else {
        const col = fadeYolo
          ? 'rgba(100,116,139,0.45)'
          : (cid === 0 ? '#dc2626' : (cid === 6 || cid === 2 ? '#334155' : (cid === 7 || cid === 9 ? '#d97706' : '#64748b')));
        _drawBox(b, {
          color: col,
          fill: fadeYolo ? '' : 'rgba(100,116,139,0.03)',
          lwPx: cid === 5 || cid === 3 ? 1.5 : 1.25,
          dashPx: fadeYolo ? [4, 3] : [],
        });
      }
    }
  }

  // 2) 未配对孤儿框：区分严重缺框(红)与轻微多余杂框(琥珀)
  const orphanList = (showProbeApi && ROUTING_COMPARE_MODE === 'api_only')
    ? (probe.after_health?.orphan_boxes || [])
    : (pageHealth.orphan_boxes || []);
  for (const ob of orphanList) {
    const cid = Number(ob.cls);
    if (!wantClasses.has(cid)) continue;
    const isWarn = ob.severity === 'warn';
    _drawBox(ob, {
      color: isWarn ? '#d97706' : '#ef4444',
      fill: isWarn ? 'rgba(245,158,11,0.12)' : 'rgba(239,68,68,0.14)',
      lwPx: isWarn ? 1.9 : 2.3,
      dashPx: [5, 3],
      tag: ob.reason || (isWarn ? '杂框' : '未配对'),
      tagPos: 'top_left',
    });
  }

  // 3) 试跑当前页的新框（翠绿实线）
  if (showProbeApi) {
    for (const ab of (probe.api_boxes || [])) {
      const cid = Number(ab.cls);
      if (!wantClasses.has(cid)) continue;
      _drawBox(ab, {
        color: '#10b981',
        fill: 'rgba(16,185,129,0.10)',
        lwPx: 2.3,
        tag: cid === 5 || cid === 4 || cid === 1 ? '试跑框' : '',
        tagPos: 'inside_tr',
      });
    }
  }

  // 4) 区域交互轮廓（点击即打开右侧窄配置栏）
  const hitZones = [];
  for (const z of zones) {
    if (level === 'm2' && z.stage !== 'm2') continue;
    if ((level === 'm3' || level === 'm4') && z.stage !== 'm3') continue;
    const [x1, y1, x2, y2] = z.box;
    const isApi = z.stage === 'm2' ? m2Targets.has(z.slot_id) : (m3Targets.has(z.slot_id) || z.slot?.m3_engine === 'vlm_api');
    const isProbed = Boolean(probe && !probe.stale && isApi);
    const zh = z.stage === 'm2'
      ? (pageHealth.choice_slot_health?.[z.slot_id] || z.slot?.health || {})
      : (pageHealth.fill_slot_health?.[z.slot_id] || z.slot?.health || {});
    const isDef = zh.status === 'defect';
    const isWarn = zh.status === 'warn';
    const isHover = ROUTING_HOVER_SLOT === z.slot_id;
    const isDrawerFocus = RT_DRAWER.open && RT_DRAWER.slotId === z.slot_id;

    let stroke = '#64748b';
    let fill = isHover ? 'rgba(100,116,139,0.06)' : 'rgba(100,116,139,0.02)';
    let dashPx = [];
    let lwPx = (isHover || isDrawerFocus) ? 2.6 : 1.6;
    let pill = z.display_name;

    if (isProbed) {
      stroke = '#10b981';
      fill = 'rgba(16,185,129,0.07)';
      lwPx = (isHover || isDrawerFocus) ? 3.0 : 2.3;
      pill = `${z.display_name} · 已试跑`;
    } else if (isApi) {
      stroke = '#7c3aed';
      fill = (isHover || isDrawerFocus) ? 'rgba(124,58,237,0.12)' : 'rgba(124,58,237,0.06)';
      dashPx = [8, 5];
      lwPx = (isHover || isDrawerFocus) ? 3.2 : 2.5;
      const clsTxt = (tree[z.stage]?.classes || []).map(c => RT_CLS_SHORT[c] || c).join('+');
      pill = `${z.display_name} · 待蒸馏${clsTxt ? ` [${clsTxt}]` : ''}${z.stage === 'm3' && m4Active ? ' +M4' : ''}`;
    } else if (isDef) {
      stroke = '#ef4444';
      fill = (isHover || isDrawerFocus) ? 'rgba(239,68,68,0.09)' : 'rgba(239,68,68,0.04)';
      dashPx = [7, 4];
      lwPx = (isHover || isDrawerFocus) ? 2.8 : 2.1;
      const curShort = zh.unmatched_num > 0 ? `缺 ${zh.unmatched_num} 框` : (zh.reason || '异常');
      pill = `${z.display_name} · ${curShort}`;
    } else if (isWarn) {
      stroke = '#d97706';
      fill = (isHover || isDrawerFocus) ? 'rgba(245,158,11,0.08)' : 'rgba(245,158,11,0.03)';
      dashPx = [6, 4];
      lwPx = (isHover || isDrawerFocus) ? 2.4 : 1.8;
      pill = `${z.display_name} · 全配对(${zh.unmatched_opt || 1}杂框)`;
    }

    ctx.save();
    ctx.fillStyle = fill;
    ctx.fillRect(x1, y1, x2 - x1, y2 - y1);
    if (isDrawerFocus) {
      ctx.shadowColor = 'rgba(124,58,237,0.34)';
      ctx.shadowBlur = 12 * inv;
    }
    ctx.strokeStyle = stroke;
    ctx.lineWidth = lwPx * inv;
    if (dashPx.length) ctx.setLineDash(dashPx.map(v => v * inv));
    ctx.strokeRect(x1, y1, x2 - x1, y2 - y1);
    ctx.restore();

    // 精巧角标（不遮题目）
    ctx.save();
    const fs = 11 * inv;
    ctx.font = `700 ${fs.toFixed(2)}px "Microsoft YaHei", sans-serif`;
    const tw = ctx.measureText(pill).width + 12 * inv;
    const th = 18 * inv;
    const py = Math.max(2 * inv, y1 - th - 2 * inv);
    ctx.fillStyle = stroke;
    ctx.beginPath();
    if (typeof ctx.roundRect === 'function') {
      ctx.roundRect(x1, py, tw, th, 4 * inv);
    } else {
      ctx.rect(x1, py, tw, th);
    }
    ctx.fill();
    ctx.fillStyle = '#ffffff';
    ctx.fillText(pill, x1 + 6 * inv, py + 12.8 * inv);
    ctx.restore();

    hitZones.push({ ...z, x1, y1, x2, y2 });
  }

  ctx.restore();
  RT_HIT_ZONES = hitZones;
}

/* ==================== 8. 后端接口与流式 SSE 实时投影 ==================== */
async function sendRoutingView(patch) {
  try {
    const r = await api('/api/routing/view', {
      method: 'POST',
      body: JSON.stringify({ ...patch, source: 'gui' }),
    });
    if (r && r.ok) {
      const prevPid = ROUTING_PAGE?.page_id || '';
      ROUTING_PLAN = r.plan;
      ROUTING_PAGE = r.page || ROUTING_PAGE;
      if (ROUTING_PAGE?.page_id && ROUTING_PAGE.page_id !== prevPid) {
        RT_CAM.userMoved = false;
      }
      renderRoutingHub();
    }
  } catch (e) { _rtNotify('切换预览失败：' + e.message, true); }
}

async function sendRoutingTree(payload) {
  try {
    const cl = _rtCurrentCluster();
    const silent = Boolean(payload.silent);
    const bodyObj = { ...payload };
    delete bodyObj.silent;
    const r = await api('/api/routing/tree', {
      method: 'POST',
      body: JSON.stringify({
        cluster_id: bodyObj.cluster_id || cl?.cluster_id || '',
        ...bodyObj,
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
      if (!silent && r.message) _rtNotify(r.message);
    } else if (r && r.error) {
      _rtNotify(r.error, true);
    }
  } catch (e) { _rtNotify('保存配置失败：' + e.message, true); }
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
      _rtNotify(r?.error || '试跑当前页失败', true);
    }
  } catch (e) {
    _rtNotify('试跑当前页失败：' + e.message, true);
  } finally {
    ROUTING_PROBING = false;
    ROUTING_SCANNING = false;
    renderRoutingHub();
  }
}

function _flashCanvasLivePill(text) {
  const pill = $('rtLiveUpdatePill');
  if (!pill) return;
  pill.textContent = text;
  pill.classList.remove('hidden');
  clearTimeout(ROUTING_LIVE_PILL_TIMER);
  ROUTING_LIVE_PILL_TIMER = setTimeout(() => pill.classList.add('hidden'), 2600);
}

async function _refreshCurrentPageBoxesSilently(batchId) {
  if (RT_PAGE_FETCH_PENDING) return;
  RT_PAGE_FETCH_PENDING = true;
  try {
    const qs = batchId ? `?batch_id=${encodeURIComponent(batchId)}` : '';
    const r = await api(`/api/routing/plan${qs}`);
    if (r && r.ok) {
      if (r.plan) ROUTING_PLAN = r.plan;
      if (r.page) ROUTING_PAGE = r.page;
      if (ROUTING_EXPANDED) {
        renderRoutingHub();
        _flashCanvasLivePill(`当前页 ${ROUTING_PAGE?.page_id || ''} 已实时更新`);
      }
    }
  } catch (_) {
  } finally {
    RT_PAGE_FETCH_PENDING = false;
  }
}

function handleRoutingSseEvent(ev) {
  if (!ev || ev.step !== 'routing_plan') return;
  if (ev.plan) ROUTING_PLAN = ev.plan;
  if (ev.routing_job) ROUTING_JOB = ev.routing_job;
  if (ev.distill_defaults) ROUTING_DISTILL_DEFAULTS = ev.distill_defaults;

  if (ev.action === 'scan_start' || ev.action === 'auto_plan_stream') {
    ROUTING_SCANNING = true;
    if (!ROUTING_EXPANDED) _setRoutingExpanded(true);
  } else if (ev.action === 'auto_plan_done') {
    ROUTING_SCANNING = false;
    const recCnt = Number(ev.api_recommended ?? ev.routing_job?.api_recommended ?? 0);
    if (recCnt > 0) {
      _triggerCtaAttention();
    }
    if (ev.message) _rtNotify(ev.message);
  } else if (ev.action === 'execute_progress') {
    // 逐页流式更新：若完成的页恰好是画布正在看的页，立即无感刷新新框！
    if (ev.page_ok && ev.page_id && ROUTING_PAGE && ev.page_id === ROUTING_PAGE.page_id) {
      _refreshCurrentPageBoxesSilently(ev.batch_id || OVERVIEW?.active_batch?.batch_id || '');
    }
  } else if (ev.action === 'execute_done') {
    ROUTING_SCANNING = false;
    if (ev.message) _rtNotify(ev.message);
  } else if (ev.action === 'probe_done') {
    if (ev.message) _rtNotify(ev.message);
  }

  if (ev.source === 'ai' && !ROUTING_EXPANDED) {
    _setRoutingExpanded(true);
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

/* ==================== 9. 交互事件绑定 ==================== */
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
          if (ROUTING_EXPANDED) renderRoutingHub();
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
      try {
        const r = await api('/api/routing/cluster', { method: 'POST', body: JSON.stringify({ preserve_existing: true, source: 'gui' }) });
        if (r && r.ok) {
          ROUTING_PLAN = r.plan;
          ROUTING_PAGE = r.page || null;
          if (r.distill_defaults) ROUTING_DISTILL_DEFAULTS = r.distill_defaults;
          ROUTING_IMG_URL = '';
          RT_CAM.userMoved = false;
          renderRoutingSummary(OVERVIEW);
          if (ROUTING_EXPANDED) renderRoutingHub();
          _rtNotify(r.message || '版面统计已刷新');
        }
      } catch (e) { _rtNotify('刷新版面失败：' + e.message, true); }
    };
  }

  if ($('btnRtJumpDefect')) {
    $('btnRtJumpDefect').onclick = () => {
      const cl = _rtCurrentCluster();
      const lvl = ROUTING_PLAN?.active_view?.level || 'm3';
      const ids = _getJumpablePageIds(cl, lvl);
      if (!ids.length) return;
      ROUTING_DEFECT_CURSOR = (ROUTING_DEFECT_CURSOR + 1) % ids.length;
      const targetPid = ids[ROUTING_DEFECT_CURSOR];
      if (targetPid === ROUTING_PAGE?.page_id && ids.length > 1) {
        ROUTING_DEFECT_CURSOR = (ROUTING_DEFECT_CURSOR + 1) % ids.length;
      }
      sendRoutingView({ page_id: ids[ROUTING_DEFECT_CURSOR] });
    };
  }

  if ($('btnRtToggleDrawer')) {
    $('btnRtToggleDrawer').onclick = () => {
      if (RT_DRAWER.open) {
        _closeConfigDrawer();
      } else {
        const lvl = ROUTING_PLAN?.active_view?.level || 'm3';
        _openConfigDrawer(lvl === 'all' ? 'm3' : lvl, '');
      }
    };
  }
  if ($('btnRtCloseDrawer')) {
    $('btnRtCloseDrawer').onclick = () => _closeConfigDrawer();
  }

  // 3) 模板弹出菜单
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

  // 4) 底部按钮接力：AI 自动配置 & 开始蒸馏 & 停止
  if ($('btnRoutingAutoPlan')) {
    $('btnRoutingAutoPlan').onclick = async () => {
      ROUTING_SCANNING = true;
      ROUTING_JOB = { ...(ROUTING_JOB || {}), running: true, kind: 'auto_plan', tok_per_sec: 0, message: 'AI 正在连接模型分析代表页 M3 效果...' };
      renderRoutingHub();
      try {
        const r = await api('/api/routing/auto-plan', { method: 'POST', body: JSON.stringify({ source: 'gui' }) });
        if (r && r.ok) {
          ROUTING_JOB = r.routing_job || ROUTING_JOB;
          renderRoutingHub();
        } else {
          ROUTING_SCANNING = false;
          ROUTING_JOB = { ...(ROUTING_JOB || {}), running: false };
          _rtNotify(r?.error || '启动 AI 自动配置失败', true);
          renderRoutingHub();
        }
      } catch (e) {
        ROUTING_SCANNING = false;
        ROUTING_JOB = { ...(ROUTING_JOB || {}), running: false };
        _rtNotify('启动 AI 自动配置失败：' + e.message, true);
        renderRoutingHub();
      }
    };
  }

  if ($('rtMaxCostInput')) {
    $('rtMaxCostInput').oninput = () => { $('rtMaxCostInput').dataset.userEdited = '1'; };
  }
  if ($('rtExecScopeSelect')) {
    $('rtExecScopeSelect').onchange = () => renderRoutingHub();
  }

  if ($('btnRoutingExecute')) {
    $('btnRoutingExecute').onclick = async () => {
      const cl = _rtCurrentCluster();
      const clusters = ROUTING_PLAN?.clusters || [];
      const scope = (clusters.length > 1 && $('rtExecScopeSelect')?.value) ? $('rtExecScopeSelect').value : 'cluster';
      const est = ROUTING_PLAN?.estimate || {};
      const shownEst = (scope === 'cluster' && cl && est.by_cluster?.[cl.cluster_id]) ? est.by_cluster[cl.cluster_id] : est;
      const totalCalls = Number(shownEst.total_api_calls || shownEst.m3_api_calls || 0);
      if (totalCalls <= 0) {
        _rtNotify('当前未选择要蒸馏的区域：请直接点击画布上的题目区域，或先点「AI 自动配置」');
        return;
      }
      const maxCost = parseFloat($('rtMaxCostInput')?.value || '0') || 0;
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
          _rtNotify('已开始流式 API 蒸馏（逐页落盘并同步刷新 8904 审阅页）');
          renderRoutingHub();
        } else {
          _rtNotify(r?.error || '启动蒸馏失败', true);
        }
      } catch (e) { _rtNotify('启动蒸馏失败：' + e.message, true); }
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

  // 5) 高级选项与试跑当前页
  document.querySelectorAll('.rt-mode-btn').forEach(btn => {
    btn.onclick = () => sendRoutingTree({ action: 'update', input_mode: btn.dataset.inputMode, silent: true });
  });
  if ($('chkRtUseGrid')) {
    $('chkRtUseGrid').onchange = (e) => sendRoutingTree({ action: 'update', use_grid: Boolean(e.target.checked), silent: true });
  }
  if ($('chkRtQnoAnchor')) {
    $('chkRtQnoAnchor').onchange = (e) => sendRoutingTree({ action: 'update', use_yolo_qno_anchor: Boolean(e.target.checked), silent: true });
  }
  if ($('btnRtProbe')) $('btnRtProbe').onclick = () => runRoutingProbe();

  // 6) 参考图弹窗
  if ($('btnRtOpenRefPicker')) {
    $('btnRtOpenRefPicker').onclick = async () => {
      const cl = _rtCurrentCluster();
      const tree = cl?.distill_config?.tree || {};
      ROUTING_REF_MODAL_STAGE = RT_DRAWER.stage || ['m3', 'm2', 'm1', 'm4'].find(st => tree[st]?.engine === 'vlm_api') || 'm3';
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

  // 7) 画布浮条缩放、适配、翻页与对照模式
  if ($('btnRtZoomIn')) $('btnRtZoomIn').onclick = () => zoomRoutingAt(1.22);
  if ($('btnRtZoomOut')) $('btnRtZoomOut').onclick = () => zoomRoutingAt(1 / 1.22);
  if ($('btnRtFitMode')) $('btnRtFitMode').onclick = () => fitRoutingCanvas(true);

  document.querySelectorAll('.rt-cmp-btn').forEach(btn => {
    btn.onclick = () => {
      ROUTING_COMPARE_MODE = btn.dataset.cmpMode || 'compare';
      document.querySelectorAll('.rt-cmp-btn').forEach(b => b.classList.toggle('active', b.dataset.cmpMode === ROUTING_COMPARE_MODE));
      scheduleDrawRoutingCanvas();
    };
  });
  if ($('btnRtPrevPage')) {
    $('btnRtPrevPage').onclick = () => {
      const grp = _rtCurrentGroup()?.item?.page_ids || [];
      const idx = grp.indexOf(ROUTING_PAGE?.page_id || ROUTING_PLAN?.active_view?.page_id);
      if (idx > 0) sendRoutingView({ page_id: grp[idx - 1] });
    };
  }
  if ($('btnRtNextPage')) {
    $('btnRtNextPage').onclick = () => {
      const grp = _rtCurrentGroup()?.item?.page_ids || [];
      const idx = grp.indexOf(ROUTING_PAGE?.page_id || ROUTING_PLAN?.active_view?.page_id);
      if (idx >= 0 && idx + 1 < grp.length) sendRoutingView({ page_id: grp[idx + 1] });
    };
  }

  // 8) 8904 同款画布滚轮缩放（含 Ctrl+滚轮拦截）+ 拖拽平移 + 点击区域展开右侧窄配置栏
  const wrap = $('rtCanvasWrap');
  const cvs = $('rtCanvas');
  if (wrap && cvs) {
    function _wrapToImgPt(e) {
      const rect = wrap.getBoundingClientRect();
      const sx = e.clientX - rect.left;
      const sy = e.clientY - rect.top;
      return {
        sx,
        sy,
        ix: (sx - RT_CAM.tx) / Math.max(0.05, RT_CAM.scale),
        iy: (sy - RT_CAM.ty) / Math.max(0.05, RT_CAM.scale),
      };
    }

    // 在画布容器上监听非被动滚轮，彻底拦截浏览器 Ctrl+滚轮 误缩放页面！
    wrap.addEventListener('wheel', (ev) => {
      if (!ROUTING_IMG) return;
      if (ev.target && ev.target.closest && ev.target.closest('.rt-canvas-float-bar')) return;
      ev.preventDefault();
      const rect = wrap.getBoundingClientRect();
      const sx = ev.clientX - rect.left;
      const sy = ev.clientY - rect.top;
      const factor = ev.deltaY < 0 ? 1.15 : 1 / 1.15;
      zoomRoutingAt(factor, sx, sy);
    }, { passive: false });

    cvs.addEventListener('mousedown', (ev) => {
      if (!ROUTING_IMG) return;
      if (ev.button !== 0 && ev.button !== 1) return;
      if (ev.button === 1 || ROUTING_SPACE_DOWN) ev.preventDefault();
      RT_DRAG = {
        startX: ev.clientX,
        startY: ev.clientY,
        tx0: RT_CAM.tx,
        ty0: RT_CAM.ty,
        moved: false,
        button: ev.button,
      };
    });

    window.addEventListener('mousemove', (ev) => {
      if (!RT_DRAG) return;
      const dx = ev.clientX - RT_DRAG.startX;
      const dy = ev.clientY - RT_DRAG.startY;
      if (!RT_DRAG.moved && (Math.hypot(dx, dy) >= 4 || RT_DRAG.button === 1 || ROUTING_SPACE_DOWN)) {
        RT_DRAG.moved = true;
        wrap.classList.add('is-panning');
      }
      if (RT_DRAG.moved) {
        RT_CAM.tx = RT_DRAG.tx0 + dx;
        RT_CAM.ty = RT_DRAG.ty0 + dy;
        RT_CAM.userMoved = true;
        scheduleDrawRoutingCanvas();
      }
    });

    window.addEventListener('mouseup', (ev) => {
      if (!RT_DRAG) return;
      const d = RT_DRAG;
      RT_DRAG = null;
      wrap.classList.remove('is-panning');
      if (d.moved || d.button !== 0) return;

      // 短按单击（< 4px）：命中测试试卷区域 -> 展开右侧窄配置栏
      const pt = _wrapToImgPt(ev);
      const hit = RT_HIT_ZONES.find(z => pt.ix >= z.x1 && pt.ix <= z.x2 && pt.iy >= z.y1 && pt.iy <= z.y2);
      const cl = _rtCurrentCluster();
      if (hit && cl) {
        _openConfigDrawer(hit.stage, hit.slot_id);
        // 若当前停留在其他不相干模型视图，平滑切到对应模型视图方便看细框
        const curLvl = ROUTING_PLAN?.active_view?.level || 'm3';
        if (curLvl !== 'all' && curLvl !== hit.stage) {
          sendRoutingView({ level: hit.stage });
        }
      }
    });

    cvs.addEventListener('dblclick', () => {
      if (ROUTING_IMG) fitRoutingCanvas(true);
    });

    cvs.addEventListener('mousemove', (ev) => {
      if (RT_DRAG || !ROUTING_IMG) return;
      const pt = _wrapToImgPt(ev);
      const hit = RT_HIT_ZONES.find(z => pt.ix >= z.x1 && pt.ix <= z.x2 && pt.iy >= z.y1 && pt.iy <= z.y2);
      const next = hit ? hit.slot_id : '';
      wrap.classList.toggle('is-over-slot', Boolean(hit));
      if (next !== ROUTING_HOVER_SLOT) {
        ROUTING_HOVER_SLOT = next;
        scheduleDrawRoutingCanvas();
      }
    });

    cvs.addEventListener('mouseleave', () => {
      wrap.classList.remove('is-over-slot');
      if (ROUTING_HOVER_SLOT) {
        ROUTING_HOVER_SLOT = '';
        scheduleDrawRoutingCanvas();
      }
    });

    // ResizeObserver + visualViewport：侧栏滑出或浏览器缩放时无错位自适应重绘
    if (typeof ResizeObserver !== 'undefined') {
      RT_CANVAS_RO = new ResizeObserver(() => {
        if (!ROUTING_EXPANDED || !ROUTING_IMG) return;
        if (!RT_CAM.userMoved) fitRoutingCanvas(false);
        scheduleDrawRoutingCanvas();
      });
      RT_CANVAS_RO.observe(wrap);
    }
  }

  // 9) 快捷键：Esc 收起弹窗/侧栏，0 / F 复位画布，Space 辅助平移
  document.addEventListener('keydown', (e) => {
    const tag = (e.target && e.target.tagName || '').toLowerCase();
    const editing = tag === 'input' || tag === 'textarea' || tag === 'select' || e.target?.isContentEditable;
    if (e.key === 'Escape') {
      if (!$('rtRefModal')?.classList.contains('hidden')) {
        $('rtRefModal').classList.add('hidden');
        return;
      }
      if (!$('rtPresetPopover')?.classList.contains('hidden')) {
        $('rtPresetPopover').classList.add('hidden');
        return;
      }
      if (RT_DRAWER.open) {
        _closeConfigDrawer();
      }
      return;
    }
    if (editing || !ROUTING_EXPANDED) return;
    if (e.code === 'Space') {
      ROUTING_SPACE_DOWN = true;
    } else if (e.key === '0' || e.key === 'f' || e.key === 'F') {
      if (ROUTING_IMG) fitRoutingCanvas(true);
    }
  });
  document.addEventListener('keyup', (e) => {
    if (e.code === 'Space') ROUTING_SPACE_DOWN = false;
  });

  if (window.visualViewport) {
    window.visualViewport.addEventListener('resize', () => {
      if (!ROUTING_EXPANDED || !ROUTING_IMG) return;
      if (!RT_CAM.userMoved) fitRoutingCanvas(false);
      scheduleDrawRoutingCanvas();
    });
  }

  if (typeof MutationObserver !== 'undefined') {
    const modeObs = new MutationObserver(() => {
      syncFlowSwitchesUI(OVERVIEW, ROUTING_PLAN);
      renderRoutingSummary(OVERVIEW);
      if (ROUTING_EXPANDED && document.body.dataset.workMode === 'iteration' && ROUTING_IMG) {
        requestAnimationFrame(() => scheduleDrawRoutingCanvas());
      }
    });
    modeObs.observe(document.body, { attributes: true, attributeFilter: ['data-work-mode'] });
  }
}

_bindRoutingEvents();
