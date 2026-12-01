'use strict';
/* ==================== Step 3：分层聚类路由与流程图双开关（方法 2 手动 + 方法 3 AI 实时映射） ==================== */

let ROUTING_PLAN = null;
let ROUTING_PAGE = null;
let ROUTING_JOB = null;
let ROUTING_IMG = null;
let ROUTING_IMG_URL = '';
let ROUTING_LOADING = false;
let ROUTING_PULSE_SLOT = '';
let ROUTING_PULSE_TIMER = null;
let ROUTING_HIT_SLOTS = []; // [{slot_id, cluster_id, x1, y1, x2, y2}] in canvas coords
let ROUTING_LAST_BATCH = '';

function _rtCurrentCluster(plan) {
  if (!plan) return null;
  const cid = plan.active_view?.cluster_id || '';
  return (plan.clusters || []).find(c => c.cluster_id === cid)
    || (plan.clusters || [])[0]
    || null;
}

function _rtCurrentGroupPages(plan) {
  if (!plan) return [];
  const cid = plan.active_view?.cluster_id || '';
  const cl = (plan.clusters || []).find(c => c.cluster_id === cid);
  if (cl) return cl.page_ids || [];
  const ol = (plan.outliers || []).find(o => o.outlier_id === cid);
  if (ol) return ol.page_ids || [];
  return [];
}

function syncFlowSwitchesUI(overviewData, plan) {
  const isIter = WORK_MODE === 'iteration';
  const hasRec = Boolean(overviewData?.active_batch?.has_recognition || overviewData?.recognition_summary);
  const sw1 = $('swApiPrelabel');
  const sw2 = $('swHandwritingOcr');
  const swFilt = $('swFilterUnmatchedM3');
  const pill1 = $('swApiPrelabelPill');
  const pill2 = $('swHandwritingOcrPill');
  const pillFilt = $('swFilterUnmatchedPill');
  const btnOcr = $('btnRunTranscribeSwitch');

  const p = plan || ROUTING_PLAN || overviewData?.routing_plan || null;
  const st = overviewData?.recognition_summary?.stats || {};
  const running = Boolean(overviewData?.pipeline_job?.running || ROUTING_JOB?.running);

  if (swFilt) {
    const filtOn = Boolean(
      p?.switches?.filter_unmatched_m3
      ?? overviewData?.infer_settings?.filter_unmatched_m3
      ?? false
    );
    const filtCnt = Number(p?.filter_stats?.filtered_boxes ?? st.m3_unmatched_filtered ?? 0);
    swFilt.checked = filtOn;
    swFilt.disabled = !hasRec || running;
    if (pillFilt) {
      pillFilt.className = 'node-switch-pill' + (filtOn ? ' filter-on' : '');
      pillFilt.textContent = filtOn ? (filtCnt > 0 ? `已滤 ${filtCnt} 框` : '已开启') : '保留全部';
    }
  }
  if (!sw1 || !sw2) return;

  const sw1On = Boolean(p?.switches?.api_prelabel_enabled);
  const hasOcrDone = !st.detect_only && Number(st.items_with_transcription || 0) > 0;
  const sw2On = Boolean(p?.switches?.ocr_handwriting_enabled || hasOcrDone);

  sw1.checked = sw1On;
  sw1.disabled = !hasRec;
  if (pill1) {
    const selN = Number(p?.estimate?.selected_slots || 0);
    pill1.className = 'node-switch-pill' + (sw1On ? ' on' : '');
    pill1.textContent = sw1On ? (selN > 0 ? `已选 ${selN} 区` : '已开') : '纯 YOLO';
  }

  sw2.checked = sw2On;
  sw2.disabled = !hasRec || Boolean(overviewData?.pipeline_job?.running);
  if (pill2) {
    pill2.className = 'node-switch-pill' + (sw2On ? ' ocr-on' : '');
    pill2.textContent = hasOcrDone ? `已转 ${st.items_with_transcription}` : (sw2On ? '待运行' : '关闭 · ¥0');
  }
  if (btnOcr) {
    btnOcr.classList.toggle('hidden', !isIter || !hasRec || !sw2On);
    btnOcr.disabled = Boolean(overviewData?.pipeline_job?.running);
  }
}

function renderRoutingSummary(overviewData) {
  const wrap = $('routingHubWrap');
  if (!wrap) return;
  const isIter = WORK_MODE === 'iteration';
  const ab = overviewData?.active_batch;
  const hasRec = Boolean(ab?.has_recognition || overviewData?.recognition_summary);

  if (!isIter || !ab || !hasRec) {
    wrap.classList.add('hidden');
    syncFlowSwitchesUI(overviewData, null);
    return;
  }
  wrap.classList.remove('hidden');

  if (ab.batch_id !== ROUTING_LAST_BATCH) {
    ROUTING_LAST_BATCH = ab.batch_id;
    ROUTING_PLAN = overviewData.routing_plan || null;
    ROUTING_PAGE = null;
    ROUTING_IMG = null;
    ROUTING_IMG_URL = '';
  } else if (overviewData.routing_plan && !ROUTING_PLAN) {
    ROUTING_PLAN = overviewData.routing_plan;
  }
  if (overviewData.routing_job) ROUTING_JOB = overviewData.routing_job;

  syncFlowSwitchesUI(overviewData, ROUTING_PLAN);

  const plan = ROUTING_PLAN;
  const sw1On = Boolean(plan?.switches?.api_prelabel_enabled);
  const bodyEl = $('routingHubBody');
  wrap.classList.toggle('expanded', sw1On);
  if (bodyEl) bodyEl.classList.toggle('hidden', !sw1On);

  const sumEl = $('routingSummaryText');
  if (sumEl) {
    if (!plan) {
      sumEl.textContent = '已完成本地 YOLO 框检测（¥0），正在读取版面聚类...';
      loadRoutingPlan(ab.batch_id, false);
    } else {
      const cN = (plan.clusters || []).length;
      const oN = (plan.outliers || []).reduce((acc, o) => acc + Number(o.count || 0), 0);
      const selN = Number(plan.estimate?.selected_slots || 0);
      const estYuan = Number(plan.estimate?.est_cost_cny || 0).toFixed(4);
      sumEl.innerHTML =
        `自动聚类 <b>${cN}</b> 个版面簇`
        + (oN > 0 ? ` · 隔离异常/空白 <b>${oN}</b> 页` : '')
        + (selN > 0 ? ` · 已选 <b>${selN}</b> 个区走 API（预估 <b>¥${estYuan}</b>）` : ' · 当前 <b>100% 免费本地 YOLO</b>');
    }
  }

  const toggleBtn = $('btnToggleRoutingPanel');
  if (toggleBtn) {
    toggleBtn.textContent = sw1On ? '收起选区画布 ▴' : '打开 API 标框蒸馏画布 ▾';
  }

  if (sw1On && (!ROUTING_PAGE || ROUTING_PAGE.page_id !== plan?.active_view?.page_id)) {
    loadRoutingPlan(ab.batch_id, false);
  } else if (sw1On && plan) {
    renderRoutingHub();
  }
}

async function loadRoutingPlan(batchId = '', force = false) {
  if (ROUTING_LOADING && !force) return;
  ROUTING_LOADING = true;
  try {
    const qs = batchId ? `?batch_id=${encodeURIComponent(batchId)}` : '';
    const res = await api('/api/routing/plan' + qs);
    if (res.ok && res.plan) {
      ROUTING_PLAN = res.plan;
      ROUTING_PAGE = res.page || null;
      ROUTING_JOB = res.routing_job || ROUTING_JOB;
      syncFlowSwitchesUI(OVERVIEW, ROUTING_PLAN);
      renderRoutingHub();
    }
  } catch (err) {
    const sumEl = $('routingSummaryText');
    if (sumEl) sumEl.textContent = '聚类信息待生成：' + err.message;
  } finally {
    ROUTING_LOADING = false;
  }
}

function renderRoutingHub() {
  const plan = ROUTING_PLAN;
  if (!plan) return;
  const wrap = $('routingHubWrap');
  const sw1On = Boolean(plan.switches?.api_prelabel_enabled);
  wrap?.classList.toggle('expanded', sw1On);
  $('routingHubBody')?.classList.toggle('hidden', !sw1On);
  if (!sw1On) return;

  const av = plan.active_view || {};
  const activeCid = av.cluster_id || '';
  const activeLevel = av.level || 'm3';

  // 1) 渲染左栏：版面簇列表 + 异常/空白孤立组
  const clBox = $('rtClusterList');
  if (clBox) {
    const clHtml = (plan.clusters || []).map(c => {
      const apiSlots = (c.slots || []).filter(s => s.m3_engine === 'vlm_api' || s.m4_engine === 'vlm_api').length;
      const isAct = c.cluster_id === activeCid;
      return `
        <div class="rt-cluster-item ${isAct ? 'active' : ''}" data-rt-cluster="${esc(c.cluster_id)}">
          <div class="rt-cluster-top">
            <span>${esc(c.label)}</span>
            <span class="badge ${apiSlots > 0 ? 'warn' : 'ok'}">${c.count} 页</span>
          </div>
          <div class="rt-cluster-sub">
            <span>${esc(c.summary || '')}</span>
            <span>${apiSlots > 0 ? `API ${apiSlots}/${(c.slots || []).length} 区` : '全 YOLO'}</span>
          </div>
        </div>
      `;
    }).join('');
    const outHtml = (plan.outliers || []).map(o => {
      const isAct = o.outlier_id === activeCid;
      return `
        <div class="rt-cluster-item outlier ${isAct ? 'active' : ''}" data-rt-cluster="${esc(o.outlier_id)}">
          <div class="rt-cluster-top">
            <span>${esc(o.label)}</span>
            <span class="badge">${o.count} 页</span>
          </div>
          <div class="rt-cluster-sub"><span>自动隔离 · 不参与批标</span><span>仅预览</span></div>
        </div>
      `;
    }).join('');
    clBox.innerHTML = clHtml + outHtml || '<div class="muted" style="font-size:12px">暂无版面簇</div>';
    clBox.querySelectorAll('[data-rt-cluster]').forEach(el => {
      el.onclick = () => sendRoutingView({ cluster_id: el.dataset.rtCluster, page_id: '', level: activeLevel });
    });
  }

  // 2) 渲染左栏：当前簇内槽位路由卡片
  const slotBox = $('rtSlotList');
  const curCl = _rtCurrentCluster(plan);
  if (slotBox) {
    const isOutlierView = (plan.outliers || []).some(o => o.outlier_id === activeCid);
    if (isOutlierView) {
      slotBox.innerHTML = '<div class="muted" style="font-size:12px;padding:6px">当前查看的是自动隔离的异常/空白页，不参与批量 API 标框。</div>';
    } else if (!curCl || !(curCl.slots || []).length) {
      slotBox.innerHTML = '<div class="muted" style="font-size:12px;padding:6px">该版面簇未检出非选答题区（cls=4）。</div>';
    } else {
      slotBox.innerHTML = (curCl.slots || []).map(s => {
        const isApi = s.m3_engine === 'vlm_api';
        const isM4 = s.m4_engine === 'vlm_api';
        const isPulse = ROUTING_PULSE_SLOT === `${curCl.cluster_id}:${s.slot_id}`;
        return `
          <div class="rt-slot-card ${isApi || isM4 ? 'is-api' : ''} ${isPulse ? 'is-pulse' : ''}" data-rt-slot-card="${esc(s.slot_id)}">
            <div class="rt-slot-head">
              <span>${esc(s.slot_id.toUpperCase())} · ${esc(s.label)}</span>
              <div class="rt-engine-seg">
                <button type="button" class="${!isApi ? 'active-yolo' : ''}" data-set-m3="yolo" data-cid="${esc(curCl.cluster_id)}" data-sid="${esc(s.slot_id)}">本地 YOLO</button>
                <button type="button" class="${isApi ? 'active-api' : ''}" data-set-m3="vlm_api" data-cid="${esc(curCl.cluster_id)}" data-sid="${esc(s.slot_id)}">M3 API</button>
              </div>
            </div>
            <div class="rt-m4-opt">
              <span>本地 M3 均 <b>${s.m3_yolo_count_avg ?? 0}</b> 题</span>
              <label style="display:inline-flex;align-items:center;gap:4px;cursor:pointer" title="可选附带 M4 小题号+填空行细框（仅用于 8904 视觉参考与训练库，不作为默认识字输入）">
                <input type="checkbox" data-set-m4="1" data-cid="${esc(curCl.cluster_id)}" data-sid="${esc(s.slot_id)}" ${isM4 ? 'checked' : ''}>
                <span>附 M4 细框(可选)</span>
              </label>
            </div>
            ${s.ai_reason ? `<div class="rt-ai-reason">AI 判定：${esc(s.ai_reason)}</div>` : ''}
          </div>
        `;
      }).join('');

      slotBox.querySelectorAll('[data-set-m3]').forEach(btn => {
        btn.onclick = () => sendRoutingSelect(btn.dataset.cid, btn.dataset.sid, { m3_engine: btn.dataset.setM3 });
      });
      slotBox.querySelectorAll('[data-set-m4]').forEach(chk => {
        chk.onchange = () => sendRoutingSelect(chk.dataset.cid, chk.dataset.sid, { m4_engine: chk.checked ? 'vlm_api' : 'skip' });
      });
    }
  }

  // 3) 费用预估与执行按钮
  const est = plan.estimate || {};
  const running = Boolean(ROUTING_JOB?.running);
  if ($('rtEstCalls')) {
    const m4Part = est.m4_api_calls_est > 0 ? ` + M4 约 ${est.m4_api_calls_est} 次` : '';
    $('rtEstCalls').textContent = `M3 ${est.m3_api_calls || 0} 次${m4Part}`;
  }
  if ($('rtEstCost')) $('rtEstCost').textContent = `¥${Number(est.est_cost_cny || 0).toFixed(4)}`;
  if ($('btnRoutingExecute')) {
    $('btnRoutingExecute').disabled = running || Number(est.selected_slots || 0) === 0;
    $('btnRoutingExecute').textContent = running && ROUTING_JOB?.kind === 'execute'
      ? `标框中 ${ROUTING_JOB.done}/${ROUTING_JOB.total}...`
      : '仅对选中区域执行 API 标框';
  }
  if ($('btnRoutingAutoPlan')) {
    $('btnRoutingAutoPlan').disabled = running;
    $('btnRoutingAutoPlan').textContent = running && ROUTING_JOB?.kind === 'auto_plan'
      ? `AI 巡检中 ${ROUTING_JOB.done}/${ROUTING_JOB.total}...`
      : 'AI 自动选区';
  }
  if ($('btnRoutingStop')) $('btnRoutingStop').classList.toggle('hidden', !running);
  if ($('rtExecMsg')) {
    const msg = running
      ? (ROUTING_JOB?.message || '处理中...')
      : (plan.last_execution
        ? `上次执行：${plan.last_execution.succeeded} 页 · M3 +${plan.last_execution.m3_boxes_added} · 实花 ¥${Number(plan.last_execution.cost_cny || 0).toFixed(4)}`
        : '点击右侧代表页蓝框或左侧开关即可选区；作图题不画蓝框属正常。');
    $('rtExecMsg').textContent = msg;
  }

  // 4) 右栏工具条：层级 Tab + 页码翻页
  document.querySelectorAll('[data-rt-level]').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.rtLevel === activeLevel);
  });
  const grpPages = _rtCurrentGroupPages(plan);
  const curPid = ROUTING_PAGE?.page_id || av.page_id || '';
  const pIdx = Math.max(0, grpPages.indexOf(curPid));
  if ($('rtPageLabel')) {
    const isRep = curCl && curPid === curCl.representative_page_id;
    $('rtPageLabel').textContent = grpPages.length
      ? `${curPid}（${pIdx + 1}/${grpPages.length}${isRep ? ' · 代表页' : ''}）`
      : '无页面';
  }
  if ($('btnRtPrevPage')) $('btnRtPrevPage').disabled = pIdx <= 0;
  if ($('btnRtNextPage')) $('btnRtNextPage').disabled = pIdx < 0 || pIdx >= grpPages.length - 1;

  // AI 实时气泡
  const toastEl = $('rtAiToast');
  if (toastEl) {
    const showToast = Boolean(av.actor === 'ai' && av.message);
    toastEl.classList.toggle('hidden', !showToast);
    if (showToast) toastEl.textContent = av.message;
  }

  // 5) 加载代表页图片并重绘交互画布
  if (ROUTING_PAGE?.image_url) {
    const imgUrl = ROUTING_PAGE.image_url;
    if (ROUTING_IMG && ROUTING_IMG_URL === imgUrl && ROUTING_IMG.complete) {
      drawRoutingCanvas();
    } else {
      ROUTING_IMG_URL = imgUrl;
      const im = new Image();
      im.onload = () => {
        if (ROUTING_IMG_URL === imgUrl) {
          ROUTING_IMG = im;
          drawRoutingCanvas();
        }
      };
      im.src = imgUrl + `&t=${Date.now()}`;
    }
  }
}

function drawRoutingCanvas() {
  const cvs = $('rtCanvas');
  if (!cvs || !ROUTING_IMG || !ROUTING_PAGE || !ROUTING_PLAN) return;
  const ctx = cvs.getContext('2d');
  const natW = Number(ROUTING_PAGE.width || ROUTING_IMG.naturalWidth || 1000);
  const natH = Number(ROUTING_PAGE.height || ROUTING_IMG.naturalHeight || 1400);
  const wrapW = Math.max(420, ($('rtCanvasWrap')?.clientWidth || 720) - 28);
  const drawW = Math.min(820, wrapW);
  const scale = drawW / Math.max(1, natW);
  const drawH = Math.max(200, Math.round(natH * scale));
  cvs.width = drawW;
  cvs.height = drawH;

  ctx.clearRect(0, 0, drawW, drawH);
  ctx.drawImage(ROUTING_IMG, 0, 0, drawW, drawH);

  const av = ROUTING_PLAN.active_view || {};
  const level = av.level || 'm3';
  const curCl = _rtCurrentCluster(ROUTING_PLAN);
  const boxes = ROUTING_PAGE.boxes || [];

  const showCls = new Set();
  if (level === 'm1' || level === 'all') { showCls.add(0); showCls.add(1); showCls.add(4); }
  if (level === 'm2' || level === 'all') { showCls.add(2); showCls.add(3); }
  if (level === 'm3' || level === 'all') { showCls.add(5); showCls.add(6); }
  if (level === 'm4' || level === 'all') { showCls.add(7); showCls.add(9); }

  // 1) 先绘基础检测框（与 8904/8900 统一：选择绿系浅→深、填空蓝系浅→深、M4 黄系浅→深）
  const CLS_COLOR = {
    0: '#dc2626',
    1: '#4ade80', 3: '#16a34a', 2: '#14532d',
    4: '#38bdf8', 5: '#2563eb', 6: '#1e3a8a',
    9: '#eab308', 7: '#a16207',
  };
  for (const b of boxes) {
    const cid = Number(b.cls);
    if (!showCls.has(cid) || !Array.isArray(b.box) || b.box.length !== 4) continue;
    if (cid === 4 && curCl) continue; // M1 非选区槽位下面单独高精交互绘制
    const [x1, y1, x2, y2] = b.box.map(v => v * scale);
    const col = CLS_COLOR[cid] || '#64748b';
    const isApiUnver = b.source === 'vlm_api' && !b.verified;
    ctx.save();
    ctx.lineWidth = cid === 5 ? 2 : 1.5;
    if (isApiUnver) {
      ctx.strokeStyle = col;
      ctx.setLineDash([6, 4]);
      ctx.fillStyle = col + '16';
      ctx.fillRect(x1, y1, x2 - x1, y2 - y1);
      ctx.strokeRect(x1, y1, x2 - x1, y2 - y1);
      ctx.strokeStyle = 'rgba(255, 255, 255, 0.9)';
      ctx.lineWidth = 1;
      ctx.lineDashOffset = 5;
      ctx.strokeRect(x1, y1, x2 - x1, y2 - y1);
      if (cid === 5) {
        ctx.setLineDash([]);
        ctx.fillStyle = col;
        ctx.font = 'bold 10px sans-serif';
        ctx.fillText('API伪', x1 + 3, Math.max(11, y1 + 11));
      }
    } else {
      ctx.strokeStyle = col;
      ctx.strokeRect(x1, y1, x2 - x1, y2 - y1);
    }
    ctx.restore();
  }

  // 2) 叠画可点击 M1 非选区槽位热区（始终可见轮廓，点击即可切换本地 YOLO / M3 API）
  ROUTING_HIT_SLOTS = [];
  if (curCl && (curCl.slots || []).length) {
    for (const s of curCl.slots) {
      const nb = s.norm_box;
      if (!Array.isArray(nb) || nb.length !== 4) continue;
      const x1 = nb[0] * drawW, y1 = nb[1] * drawH, x2 = nb[2] * drawW, y2 = nb[3] * drawH;
      const isApi = s.m3_engine === 'vlm_api';
      const isM4 = s.m4_engine === 'vlm_api';
      const isHi = av.highlight_slot === s.slot_id || ROUTING_PULSE_SLOT === `${curCl.cluster_id}:${s.slot_id}`;
      ROUTING_HIT_SLOTS.push({ slot_id: s.slot_id, cluster_id: curCl.cluster_id, x1, y1, x2, y2, m3_engine: s.m3_engine });

      ctx.save();
      if (isHi) {
        ctx.shadowColor = isApi ? 'rgba(245, 158, 11, 0.7)' : 'rgba(37, 99, 235, 0.6)';
        ctx.shadowBlur = 14;
      }
      ctx.lineWidth = isHi ? 3.5 : (isApi ? 2.6 : 1.8);
      ctx.strokeStyle = isApi ? '#d97706' : '#2563eb';
      if (isApi) ctx.setLineDash([8, 4]);
      ctx.fillStyle = isApi ? 'rgba(245, 158, 11, 0.10)' : 'rgba(37, 99, 235, 0.04)';
      ctx.fillRect(x1, y1, x2 - x1, y2 - y1);
      ctx.strokeRect(x1, y1, x2 - x1, y2 - y1);
      ctx.setLineDash([]);

      // 顶部状态胶囊标签
      const badgeTxt = `${s.slot_id.toUpperCase()} · ${isApi ? (isM4 ? 'M3+M4 API' : 'M3 API') : (isM4 ? 'YOLO+M4 API' : '本地 YOLO')}`;
      ctx.font = 'bold 11.5px "Microsoft YaHei", sans-serif';
      const tw = ctx.measureText(badgeTxt).width;
      const bx = x1, by = Math.max(0, y1 - 20);
      ctx.fillStyle = isApi ? '#d97706' : '#2563eb';
      ctx.fillRect(bx, by, tw + 12, 20);
      ctx.fillStyle = '#ffffff';
      ctx.fillText(badgeTxt, bx + 6, by + 14);
      ctx.restore();
    }
  }
}

async function sendRoutingView(patch) {
  try {
    const res = await api('/api/routing/view', {
      method: 'POST',
      body: JSON.stringify({ batch_id: OVERVIEW?.active_batch?.batch_id || '', ...patch, actor: 'gui' }),
    });
    if (res.ok) {
      ROUTING_PLAN = res.plan;
      if (res.page) ROUTING_PAGE = res.page;
      renderRoutingHub();
    }
  } catch (err) {
    showBanner('gui', '切换视图失败：' + err.message, 3500);
  }
}

async function sendRoutingSelect(clusterId, slotId, patch) {
  try {
    const res = await api('/api/routing/select', {
      method: 'POST',
      body: JSON.stringify({
        batch_id: OVERVIEW?.active_batch?.batch_id || '',
        cluster_id: clusterId,
        slot_id: slotId,
        ...patch,
        actor: 'gui',
      }),
    });
    if (res.ok && res.plan) {
      ROUTING_PLAN = res.plan;
      syncFlowSwitchesUI(OVERVIEW, ROUTING_PLAN);
      renderRoutingSummary(OVERVIEW);
      renderRoutingHub();
    }
  } catch (err) {
    alert('更新选区失败：' + err.message);
  }
}

function handleRoutingSseEvent(ev) {
  if (!ev) return;
  if (ev.plan) ROUTING_PLAN = ev.plan;
  if (ev.routing_job) ROUTING_JOB = ev.routing_job;
  const wrap = $('routingHubWrap');
  const isAi = ev.source === 'ai' || ev.active_view?.actor === 'ai' || ev.plan?.active_view?.actor === 'ai';
  if (wrap) wrap.classList.toggle('ai-live', isAi && (ev.action === 'view' || ev.action === 'select' || ev.status === 'running'));

  const hiSlot = ev.active_view?.highlight_slot || ev.plan?.active_view?.highlight_slot || '';
  const hiCid = ev.active_view?.cluster_id || ev.plan?.active_view?.cluster_id || '';
  if (hiCid && hiSlot) {
    ROUTING_PULSE_SLOT = `${hiCid}:${hiSlot}`;
    clearTimeout(ROUTING_PULSE_TIMER);
    ROUTING_PULSE_TIMER = setTimeout(() => {
      ROUTING_PULSE_SLOT = '';
      if (wrap) wrap.classList.remove('ai-live');
      drawRoutingCanvas();
    }, 2400);
  }

  syncFlowSwitchesUI(OVERVIEW, ROUTING_PLAN);
  renderRoutingSummary(OVERVIEW);

  // 若切到了新页、执行完标框补丁或切换了无题号过滤，刷新当前页框与图像
  const wantPid = ev.plan?.active_view?.page_id || '';
  if (ev.action === 'execute_done' || ev.filter_result || (wantPid && ROUTING_PAGE?.page_id !== wantPid)) {
    loadRoutingPlan(ev.batch_id || OVERVIEW?.active_batch?.batch_id || '', true);
    if (ev.action === 'execute_done' || ev.filter_result) refreshOverview();
  } else {
    renderRoutingHub();
  }
}

/* ==================== 交互事件绑定 ==================== */
function _bindRoutingEvents() {
  const swFilt = $('swFilterUnmatchedM3');
  if (swFilt) {
    swFilt.onchange = async () => {
      swFilt.disabled = true;
      try {
        const res = await api('/api/routing/switches', {
          method: 'POST',
          body: JSON.stringify({
            batch_id: OVERVIEW?.active_batch?.batch_id || '',
            filter_unmatched_m3: swFilt.checked,
          }),
        });
        if (res.ok && res.plan) {
          ROUTING_PLAN = res.plan;
          if (res.page) ROUTING_PAGE = res.page;
          if (OVERVIEW?.infer_settings) OVERVIEW.infer_settings.filter_unmatched_m3 = swFilt.checked;
          if ($('chkFilterUnmatchedM3')) $('chkFilterUnmatchedM3').checked = swFilt.checked;
          syncFlowSwitchesUI(OVERVIEW, ROUTING_PLAN);
          renderRoutingSummary(OVERVIEW);
          renderRoutingHub();
          if (res.message) showBanner('gui', res.message, 3600);
          refreshOverview();
        }
      } catch (err) {
        swFilt.checked = !swFilt.checked;
        alert(err.message);
      } finally {
        swFilt.disabled = false;
      }
    };
  }
  const sw1 = $('swApiPrelabel');
  if (sw1) {
    sw1.onchange = async () => {
      try {
        const res = await api('/api/routing/switches', {
          method: 'POST',
          body: JSON.stringify({ batch_id: OVERVIEW?.active_batch?.batch_id || '', api_prelabel_enabled: sw1.checked }),
        });
        if (res.ok && res.plan) {
          ROUTING_PLAN = res.plan;
          renderRoutingSummary(OVERVIEW);
          if (sw1.checked) loadRoutingPlan(OVERVIEW?.active_batch?.batch_id || '', true);
        }
      } catch (err) {
        sw1.checked = !sw1.checked;
        alert(err.message);
      }
    };
  }
  const sw2 = $('swHandwritingOcr');
  if (sw2) {
    sw2.onchange = async () => {
      try {
        const res = await api('/api/routing/switches', {
          method: 'POST',
          body: JSON.stringify({ batch_id: OVERVIEW?.active_batch?.batch_id || '', ocr_handwriting_enabled: sw2.checked }),
        });
        if (res.ok && res.plan) {
          ROUTING_PLAN = res.plan;
          syncFlowSwitchesUI(OVERVIEW, ROUTING_PLAN);
        }
      } catch (err) {
        sw2.checked = !sw2.checked;
        alert(err.message);
      }
    };
  }
  const btnOcr = $('btnRunTranscribeSwitch');
  if (btnOcr) {
    btnOcr.onclick = async e => {
      e.stopPropagation();
      if (!confirm('将仅以当前最新 M3 单题框执行手写识字 API（不依赖 M4 细框），确认开始？')) return;
      btnOcr.disabled = true;
      try {
        await api('/api/routing/transcribe', {
          method: 'POST',
          body: JSON.stringify({ batch_id: OVERVIEW?.active_batch?.batch_id || '', only_missing: true }),
        });
        ARCH_COLLAPSED = false;
        await refreshOverview();
      } catch (err) {
        alert('无法启动手写识字 API：\n' + err.message);
      } finally {
        btnOcr.disabled = false;
      }
    };
  }
  if ($('btnToggleRoutingPanel')) {
    $('btnToggleRoutingPanel').onclick = () => {
      if (sw1) { sw1.checked = !sw1.checked; sw1.dispatchEvent(new Event('change')); }
    };
  }
  if ($('btnRoutingRecluster')) {
    $('btnRoutingRecluster').onclick = async () => {
      try {
        const res = await api('/api/routing/cluster', {
          method: 'POST',
          body: JSON.stringify({ batch_id: OVERVIEW?.active_batch?.batch_id || '', preserve_existing: true }),
        });
        if (res.ok) {
          ROUTING_PLAN = res.plan;
          ROUTING_PAGE = res.page || ROUTING_PAGE;
          renderRoutingSummary(OVERVIEW);
          renderRoutingHub();
        }
      } catch (err) { alert(err.message); }
    };
  }
  if ($('btnRoutingAutoPlan')) {
    $('btnRoutingAutoPlan').onclick = async () => {
      try {
        const res = await api('/api/routing/auto-plan', {
          method: 'POST',
          body: JSON.stringify({ batch_id: OVERVIEW?.active_batch?.batch_id || '' }),
        });
        if (res.ok) {
          ROUTING_JOB = res.routing_job;
          renderRoutingHub();
          showBanner('ai', 'AI 正在逐簇巡检代表页并实时高亮选区...', 5000);
        }
      } catch (err) { alert('启动 AI 自动选区失败：\n' + err.message); }
    };
  }
  if ($('btnRoutingExecute')) {
    $('btnRoutingExecute').onclick = async () => {
      const est = ROUTING_PLAN?.estimate || {};
      const maxCost = Number($('rtMaxCostInput')?.value || 0);
      const tip = `仅对已选中的 ${est.selected_slots || 0} 个区域执行增量 API 标框（M3 约 ${est.m3_api_calls || 0} 次`
        + (est.m4_api_calls_est ? `，M4 约 ${est.m4_api_calls_est} 次` : '')
        + `，预估 ¥${Number(est.est_cost_cny || 0).toFixed(4)}），未选中区域保留本地 YOLO 不变。确认执行？`;
      if (!confirm(tip)) return;
      try {
        const res = await api('/api/routing/execute', {
          method: 'POST',
          body: JSON.stringify({
            batch_id: OVERVIEW?.active_batch?.batch_id || '',
            max_cost_cny: maxCost,
            m3_mode: 'block_and_num',
          }),
        });
        if (res.ok) {
          ROUTING_JOB = res.routing_job;
          renderRoutingHub();
        }
      } catch (err) { alert('启动增量 API 标框失败：\n' + err.message); }
    };
  }
  if ($('btnRoutingStop')) {
    $('btnRoutingStop').onclick = async () => {
      try {
        await api('/api/routing/stop', { method: 'POST', body: '{}' });
        showBanner('gui', '已请求中止增量标框任务', 3000);
      } catch (err) { alert(err.message); }
    };
  }
  document.querySelectorAll('[data-rt-level]').forEach(btn => {
    btn.onclick = () => sendRoutingView({ level: btn.dataset.rtLevel });
  });
  if ($('btnRtPrevPage')) {
    $('btnRtPrevPage').onclick = () => {
      const grp = _rtCurrentGroupPages(ROUTING_PLAN);
      const idx = grp.indexOf(ROUTING_PAGE?.page_id || '');
      if (idx > 0) sendRoutingView({ page_id: grp[idx - 1] });
    };
  }
  if ($('btnRtNextPage')) {
    $('btnRtNextPage').onclick = () => {
      const grp = _rtCurrentGroupPages(ROUTING_PLAN);
      const idx = grp.indexOf(ROUTING_PAGE?.page_id || '');
      if (idx >= 0 && idx + 1 < grp.length) sendRoutingView({ page_id: grp[idx + 1] });
    };
  }
  const cvs = $('rtCanvas');
  if (cvs) {
    cvs.addEventListener('click', e => {
      if (!ROUTING_HIT_SLOTS.length) return;
      const rect = cvs.getBoundingClientRect();
      const x = (e.clientX - rect.left) * (cvs.width / Math.max(1, rect.width));
      const y = (e.clientY - rect.top) * (cvs.height / Math.max(1, rect.height));
      const hit = ROUTING_HIT_SLOTS.find(s => x >= s.x1 && x <= s.x2 && y >= s.y1 && y <= s.y2);
      if (hit) {
        const nextEngine = hit.m3_engine === 'vlm_api' ? 'yolo' : 'vlm_api';
        sendRoutingSelect(hit.cluster_id, hit.slot_id, { m3_engine: nextEngine });
      }
    });
  }
}

_bindRoutingEvents();
