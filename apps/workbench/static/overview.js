'use strict';
/* renderSubjects 已迁移至 subject_brush.js（支持默认单一入口 + 涂黑集风格滑动分科画刷器） */

let COLLAB_PANEL_OPEN = false;
let COLLAB_USER_PREF = null; // null=自动（单人收起/局域网多人接入自动展开），true=手动展开，false=手动收起
let COLLAB_PREV_REMOTE = false;

function applyCollabPanelUI(isHost, online, lb) {
  const grid = $('overviewMainArea');
  const panel = $('collabPanel');
  const cap = $('btnCollabCapsule');
  const capTxt = $('collabCapsuleText');
  const inviteBtn = $('btnCollabInvite');
  const list = Array.isArray(online) ? online : [];
  const board = Array.isArray(lb) ? lb : [];
  const lanCollabs = list.filter(u => u && u.role === 'collaborator');
  const hasRemoteCollab = lanCollabs.length > 0 || list.length > 1 || !isHost;

  if (hasRemoteCollab && !COLLAB_PREV_REMOTE) {
    COLLAB_USER_PREF = null;
  }
  COLLAB_PREV_REMOTE = hasRemoteCollab;
  COLLAB_PANEL_OPEN = COLLAB_USER_PREF !== null ? COLLAB_USER_PREF : hasRemoteCollab;

  if (grid) {
    grid.classList.toggle('is-solo', !COLLAB_PANEL_OPEN);
    grid.classList.toggle('is-collab-open', COLLAB_PANEL_OPEN);
  }
  if (panel) panel.classList.toggle('hidden', !COLLAB_PANEL_OPEN);
  if (inviteBtn) inviteBtn.classList.toggle('hidden', !isHost);
  if (cap) {
    cap.classList.toggle('is-open', COLLAB_PANEL_OPEN);
    cap.classList.toggle('has-peers', hasRemoteCollab);
    cap.setAttribute('aria-expanded', COLLAB_PANEL_OPEN ? 'true' : 'false');
  }
  if (capTxt) {
    if (hasRemoteCollab) {
      const cnt = Math.max(list.length, lanCollabs.length + (isHost ? 1 : 0));
      capTxt.textContent = `协作中 · ${cnt} 人在线`;
    } else {
      const totalReviewed = board.reduce((acc, p) => acc + Number(p.count || 0), 0);
      capTxt.textContent = totalReviewed > 0 ? `本机单人 · 已审 ${totalReviewed} 页` : '本机单人 · 协作';
    }
  }
}

function updateEnvStatusPill(rep) {
  const pill = $('btnEnvPill');
  const txt = $('envPillText');
  if (!pill || !txt) return;
  if (!rep) {
    pill.className = 'env-status-pill ok';
    txt.textContent = '环境就绪';
    return;
  }
  if (!rep.ok) {
    pill.className = 'env-status-pill err';
    txt.textContent = `环境缺 ${rep.error_count || 1} 项`;
  } else if (rep.warning_count > 0) {
    pill.className = 'env-status-pill warn';
    txt.textContent = `环境就绪 (${rep.warning_count}提醒)`;
  } else {
    pill.className = 'env-status-pill ok';
    txt.textContent = '环境就绪';
  }
  pill.classList.toggle('hidden', !OVERVIEW?.is_host || WORK_MODE !== 'grading');
}

function renderOverview(data) {
  OVERVIEW = data;
  const isHost = !!data.is_host;
  DEFAULT_USER_NAME = String(data.default_user_name || (isHost ? '主机' : '客机1')).trim() || (isHost ? '主机' : '客机1');
  if ($('btnUserLabel')) $('btnUserLabel').textContent = getUserName();
  const serverMode = data.work_mode === 'iteration' ? 'iteration' : 'grading';
  const modeLocked = Boolean(
    (typeof WORK_MODE_PENDING === 'string' && WORK_MODE_PENDING)
    || (typeof WORK_MODE_LOCK_UNTIL === 'number' && Date.now() < WORK_MODE_LOCK_UNTIL)
    || (typeof isTransitionActive === 'function' && isTransitionActive())
  );
  const workMode = (modeLocked && typeof WORK_MODE === 'string') ? WORK_MODE : serverMode;
  if (workMode !== serverMode) data.work_mode = workMode;
  WORK_MODE = workMode;

  // 主机不重复展示「主机」双徽章；协作者展示蓝色协作者标签
  $('rolePill').className = 'role-pill ' + (isHost ? 'host hidden' : 'collab');
  $('rolePill').innerHTML = '<i class="dot"></i><span>协作者</span>';
  $('topSub').textContent = isHost
    ? (workMode === 'grading' ? '改试卷模式 · 暖色轻量批改' : '模型迭代模式 · 冷色训练调优')
    : `已连主机 ${window.location.host}`;

  if ($('workModeWrap')) $('workModeWrap').classList.toggle('hidden', !isHost);
  $('workModePill').classList.toggle('hidden', !isHost);
  if ($('btnModeFx')) $('btnModeFx').classList.toggle('hidden', !isHost);
  if (isHost && typeof setModeTransitionScheme === 'function') {
    const serverFx = data.mode_transition || data.config?.mode_transition;
    const fxLocked = typeof MODE_FX_LOCK_UNTIL === 'number' && Date.now() < MODE_FX_LOCK_UNTIL;
    if (serverFx && !fxLocked && !(typeof isTransitionActive === 'function' && isTransitionActive())) {
      setModeTransitionScheme(serverFx, { pop: false });
    }
  }
  if (!(typeof isTransitionActive === 'function' && isTransitionActive())) {
    applyWorkModeUI(workMode, false);
  }

  $('hostStepper').classList.toggle('hidden', !isHost);
  if ($('btnLanShare')) $('btnLanShare').classList.toggle('hidden', !isHost);
  if ($('btnOpenMemDialog')) $('btnOpenMemDialog').classList.toggle('hidden', !isHost);
  $('hostBatchActions').classList.toggle('hidden', !isHost);
  $('btnOpenAi').classList.toggle('hidden', !isHost);
  if ($('vlmQuickWrap')) $('vlmQuickWrap').classList.toggle('hidden', !isHost);
  $('btnOpenVlm').classList.toggle('hidden', !isHost);
  if ($('btnOpenUpdate')) $('btnOpenUpdate').classList.toggle('hidden', !isHost);
  if (isHost && typeof syncVlmSwitchers === 'function' && data.vlm) {
    syncVlmSwitchers(data.vlm, data.vlm_lock);
  }
  if ($('lanUrlText')) $('lanUrlText').textContent = data.lan_url;
  if (isHost && data.last_check) updateEnvStatusPill(data.last_check);
  else if (isHost) updateEnvStatusPill(CHECK);

  if (isHost) {
    renderSchemaStrip(data);
    renderMemCropStrip(data);
    if (data.training_db) renderTrainingDbCard(data.training_db);
  }

  if (isHost && data.config?.opencode_path) {
    $('inputOpencode').value = data.config.opencode_path;
  }

  const ab = data.active_batch;
  const rs = data.recognition_summary;
  if (ab) {
    const showSubj = ab.subject && ab.subject !== '通用' && ab.subject !== '试卷';
    $('activeBatchTitle').textContent = showSubj
      ? `${ab.batch_id}（${ab.subject} · ${ab.total_images} 张）`
      : `${ab.batch_id}（${ab.total_images} 张）`;
    const recText = rs?.status || (ab.has_recognition ? '已识别' : '待识别');
    $('activeBatchMeta').textContent = `${ab.created_at} · ${recText}`;
  } else {
    $('activeBatchTitle').textContent = '尚未导入试卷';
    $('activeBatchMeta').textContent = isHost ? '点右侧「+ 新试卷」或切到第 1 步贴入试卷' : '等待主机导入试卷';
  }

  const sel = $('batchSelect');
  sel.innerHTML = (data.batches || []).map(b =>
    `<option value="${esc(b.batch_id)}" ${ab && b.batch_id === ab.batch_id ? 'selected' : ''}>${esc(b.batch_id)} (${b.total_images}张)</option>`
  ).join('') || '<option value="">暂无批次</option>';

  const job = data.pipeline_job || {};
  const recBtn = $('btnStartRecognize');
  recBtn.disabled = !!job.running || !ab;
  recBtn.textContent = job.running ? '识别中...' : (ab?.has_recognition ? '重新识别' : '开始识别');
  // 已有识别结果时将「重新识别」降为次级按钮，把视觉主 CTA 焦点留给下方「进去审 →」
  recBtn.className = (!ab?.has_recognition && !job.running) ? 'btn primary sm' : 'btn sm';

  renderPipelineDashboard(data);
  if (typeof renderRoutingSummary === 'function') renderRoutingSummary(data);
  if (data.agents) syncAgentsUI(data.agents, data.config);
  if (Array.isArray(data.ai_sessions)) syncAiSessions(data.ai_sessions);
  scheduleReportUiState();
  if (isHost) {
    syncPerfPanel(data.hardware, data.infer_settings);
    if (data.benchmark_job) renderBenchmarkJob(data.benchmark_job);
  }

  // 自适应轮询：识别中 1.5s，平时 4.5s
  scheduleOverviewPoll(!!job.running ? 1500 : 4500);

  const hostForLinks = window.location.hostname || '127.0.0.1';
  const renderCard = (t, isPrimaryHero = false) => {
    const pct = t.total > 0 ? Math.round((t.done / t.total) * 100) : 0;
    const statusTag = t.running ? '<span class="badge ok">运行中</span>' : '';
    const extIco = typeof uiIcon === 'function' ? uiIcon('externalLink', 'ui-ico-xs') : '';
    if (isPrimaryHero) {
      return `
        <div class="task-card is-primary-hero ${t.running ? 'running' : ''}" id="task_${esc(t.id)}">
          <div class="task-hero-main">
            <div class="between">
              <h3>${esc(t.name)}</h3>
              ${statusTag}
            </div>
            <div class="task-desc">${esc(t.desc)}</div>
            <div class="prog-nums">
              <span>${t.done} / ${t.total} ${esc(t.unit)} (${pct}%)</span>
              <span class="muted">剩 ${t.remaining}${t.extra ? ` · ${esc(t.extra)}` : ''}</span>
            </div>
            <div class="prog-bar"><i style="width:${pct}%"></i></div>
          </div>
          <div class="task-hero-actions">
            ${isHost && t.running ? `<button class="btn sm ghost" data-stop-task="${esc(t.id)}" type="button">停止</button>` : ''}
            ${t.available ? `<button class="btn sm ghost" data-open-task-ext="${esc(t.id)}" type="button" title="在系统浏览器新窗口中打开（便于局域网多人协作或双屏对照）">${extIco}</button>` : ''}
            <button class="btn primary btn-review-cta" data-open-task="${esc(t.id)}" ${t.available ? '' : 'disabled'} type="button">进去审 →</button>
          </div>
        </div>
      `;
    }
    return `
      <div class="task-card ${t.running ? 'running' : ''}" id="task_${esc(t.id)}">
        <div class="between">
          <h3>${esc(t.name)}</h3>
          ${statusTag}
        </div>
        <div class="task-desc">${esc(t.desc)}</div>
        <div class="prog-nums">
          <span>${t.done} / ${t.total} ${esc(t.unit)} (${pct}%)</span>
          <span class="muted">剩 ${t.remaining}</span>
        </div>
        <div class="prog-bar"><i style="width:${pct}%"></i></div>
        <div class="between" style="margin-top:auto;padding-top:4px">
          <span class="muted" style="font-size:11.5px">${esc(t.extra)}</span>
          <div class="row">
            ${isHost && t.running ? `<button class="btn xs ghost" data-stop-task="${esc(t.id)}" type="button">停止</button>` : ''}
            ${t.available ? `<button class="btn xs ghost" data-open-task-ext="${esc(t.id)}" type="button" title="在系统浏览器新窗口中打开（便于局域网多人协作或双屏对照）">${extIco}</button>` : ''}
            <button class="btn primary sm" data-open-task="${esc(t.id)}" ${t.available ? '' : 'disabled'} type="button">进去审 →</button>
          </div>
        </div>
      </div>
    `;
  };
  const primaryTasks = (data.tasks || []).filter(t => t.tier !== 'secondary');
  const secondaryTasks = (data.tasks || []).filter(t => t.tier === 'secondary');
  $('taskGrid').innerHTML = primaryTasks.map(t => renderCard(t, primaryTasks.length === 1)).join('');
  // 改试卷模式下彻底隐藏训练专用次级工具（8900 标框 / 8905 涂卡审核）
  $('secondaryWrap').classList.toggle('hidden', !isHost || workMode !== 'iteration' || !secondaryTasks.length);
  $('secondaryTaskGrid').innerHTML = secondaryTasks.map(t => renderCard(t, false)).join('');

  document.querySelectorAll('[data-open-task]').forEach(btn => {
    btn.onclick = () => {
      if (btn.dataset.openTask === 'review') PipeFlow.triggerReviewPulse('开始审阅');
      openTask(btn.dataset.openTask, hostForLinks);
    };
  });
  document.querySelectorAll('[data-open-task-ext]').forEach(btn => {
    btn.onclick = () => {
      openTask(btn.dataset.openTaskExt, hostForLinks, { external: true });
    };
  });
  document.querySelectorAll('[data-stop-task]').forEach(btn => {
    btn.onclick = async () => {
      btn.disabled = true;
      try {
        await api('/api/service/stop', { method: 'POST', body: JSON.stringify({ task_id: btn.dataset.stopTask }) });
        await refreshOverview();
      } catch (e) { alert(e.message); }
    };
  });

  const online = data.online_users || [];
  $('onlineList').innerHTML = online.length
    ? online.map(u => `<span class="online-chip"><i class="dot"></i>${esc(u.name)}</span>`).join('')
    : '<span class="muted">仅你在线</span>';

  const lb = data.leaderboard || [];
  $('leaderboard').innerHTML = lb.length
    ? lb.map((p, idx) => `
        <div class="person-row">
          <span><strong>${idx + 1}. ${esc(p.name)}</strong></span>
          <span style="color:var(--primary);font-weight:700">${p.count} 页</span>
        </div>
      `).join('')
    : '<div class="muted">暂无审阅记录</div>';

  applyCollabPanelUI(isHost, online, lb);

  renderSubjects(data.subjects);

  if (!INITIALIZED) {
    INITIALIZED = true;
    if (!isHost) {
      setView('overview');
    } else if (data.last_check && !data.last_check.ok) {
      renderCheck(data.last_check);
      setView('check');
    } else {
      if (data.last_check) renderCheck(data.last_check);
      setView(ab ? 'overview' : 'ingest');
    }
    // 本机默认「主机」、网络访问默认「客机1/2/3」，不再首次强弹称呼弹窗；用户可随时点顶栏按钮手动修改
    if ($('btnUserLabel')) $('btnUserLabel').textContent = getUserName();
    pingPresence('总览');
  }
}

async function openTask(taskId, hostForLinks, extra = {}) {
  const openInBrowser = Boolean(extra && extra.external);
  const ensurePayload = { task_id: taskId, ...extra };
  delete ensurePayload.external;
  showBanner('gui', openInBrowser ? '正在启动并在浏览器中打开...' : '正在启动并进入页面...', 5000);
  const desktop = isDesktopShell();
  let pendingWin = null;
  if (!desktop) {
    pendingWin = window.open('about:blank', '_blank');
    if (pendingWin && pendingWin.document) {
      try {
        pendingWin.document.title = '正在打开...';
        pendingWin.document.body.innerHTML = '<div style="font-family:sans-serif;padding:40px;color:#475569;text-align:center;">正在准备审核页面...</div>';
      } catch (_) {}
    }
  }
  try {
    const res = await api('/api/service/ensure', { method: 'POST', body: JSON.stringify(ensurePayload) });
    const who = getUserName();
    const params = new URLSearchParams();
    if (who) params.set('reviewer', who);
    if (extra && extra.filter) params.set('filter', extra.filter);
    const wbPort = window.location.port || String(OVERVIEW?.port || 8888);
    if (wbPort) params.set('wb_port', wbPort);
    const qs = params.toString() ? ('?' + params.toString()) : '';
    const url = `http://${hostForLinks}:${res.port}/${qs}`;
    pingPresence(taskId);
    if (desktop) {
      if (openInBrowser) {
        await openExternalUrl(url);
        showBanner('gui', `已在系统浏览器中打开（端口 ${res.port}）`, 3500);
        await refreshOverview();
      } else {
        await navigateInShell(url);
      }
    } else if (pendingWin && !pendingWin.closed) {
      pendingWin.location.href = url;
      await refreshOverview();
    } else {
      window.location.href = url;
    }
  } catch (err) {
    if (pendingWin && !pendingWin.closed) pendingWin.close();
    alert(err.message);
  }
}

async function refreshOverview() {
  if (OVERVIEW_INFLIGHT) return;
  OVERVIEW_INFLIGHT = true;
  try {
    const data = await api('/api/overview');
    renderOverview(data);
  } catch (err) {
    $('topSub').textContent = '连接失败：' + err.message;
  } finally {
    OVERVIEW_INFLIGHT = false;
  }
}

function scheduleOverviewPoll(ms) {
  if (OVERVIEW_TIMER && OVERVIEW_TIMER_MS === ms) return;
  if (OVERVIEW_TIMER) clearInterval(OVERVIEW_TIMER);
  OVERVIEW_TIMER_MS = ms;
  OVERVIEW_TIMER = setInterval(() => { if (!document.hidden) refreshOverview(); }, ms);
}

async function pingPresence(task = '总览') {
  try {
    await fetch('/api/presence', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ client_id: CLIENT_ID, name: getUserName() || '成员', task }),
    });
  } catch (_) {}
}

let SSE_ES = null;
function connectSSE() {
  if (SSE_ES) { try { SSE_ES.close(); } catch (_) {} SSE_ES = null; }
  const es = new EventSource('/api/events');
  SSE_ES = es;
  es.onmessage = e => {
    try {
      const ev = JSON.parse(e.data);
      const isLiveProgressTick = ev.step === 'recognize' && ev.status === 'running' && !!ev.progress;
      const activeModeTarget = (typeof WORK_MODE_PENDING === 'string' && WORK_MODE_PENDING) ? WORK_MODE_PENDING : WORK_MODE;
      const isSelfModeEcho = ev.step === 'work_mode'
        && (ev.source || 'gui') === 'gui'
        && (ev.work_mode === WORK_MODE || ev.work_mode === activeModeTarget);
      if (ev.message && !isLiveProgressTick && !isSelfModeEcho) showBanner(ev.source || 'gui', ev.message, 4000);
      if (ev.vlm && OVERVIEW) OVERVIEW.vlm = ev.vlm;
      if (ev.vlm_lock && OVERVIEW) OVERVIEW.vlm_lock = ev.vlm_lock;
      if ((ev.vlm || ev.vlm_lock) && typeof syncVlmSwitchers === 'function') {
        syncVlmSwitchers(ev.vlm || OVERVIEW?.vlm, ev.vlm_lock || OVERVIEW?.vlm_lock);
      }
      if (
        ev.step === 'work_mode'
        && (ev.work_mode === 'grading' || ev.work_mode === 'iteration')
        && ev.work_mode !== WORK_MODE
        && ev.work_mode !== activeModeTarget
      ) {
        applyWorkModeUI(ev.work_mode, true);
      } else if (ev.step === 'vlm' || ev.step === 'vlm_lock') {
        if (ev.step === 'vlm') highlightElement('vlmQuickWrap');
      } else if (ev.step === 'check') highlightElement('tabCheck');
      else if (ev.step === 'ingest') highlightElement('tabIngest');
      else if (ev.step === 'recognize') {
        // 携带实时节点进度时直接秒级驱动架构图与真实数据脉冲，无需额外等 HTTP 轮询
        if (ev.progress && OVERVIEW) {
          OVERVIEW.pipeline_job = {
            ...(OVERVIEW.pipeline_job || {}),
            running: ev.status === 'running',
            status: ev.status || 'running',
            batch_id: ev.batch_id || OVERVIEW.active_batch?.batch_id || '',
            progress: ev.progress,
          };
          renderPipelineDashboard(OVERVIEW);
        } else {
          refreshOverview();
        }
      } else if (ev.step === 'routing_plan') {
        if (typeof handleRoutingSseEvent === 'function') handleRoutingSseEvent(ev);
      } else if (ev.step === 'train' || ev.step === 'prelabel') {
        highlightElement('tabTrain');
        if (CURRENT_VIEW === 'train' || TRAIN_DATA) refreshTrainOverview();
      } else if (ev.step?.startsWith('service_')) {
        highlightElement('task_' + ev.step.replace('service_', ''));
        refreshOverview();
      } else if (ev.step === 'ai' && ev.ai_snapshot) {
        if (OVERVIEW) OVERVIEW.ai_job = ev.ai_snapshot;
        upsertAiSessionSnapshot(ev.ai_snapshot);
      } else if (ev.step === 'ui_command') {
        handleUiCommand(ev);
      } else if (ev.step === 'overview') {
        refreshOverview();
      }
    } catch (_) {}
  };
}
window.addEventListener('beforeunload', () => {
  if (SSE_ES) { try { SSE_ES.close(); } catch (_) {} SSE_ES = null; }
});

/* ==================== 事件绑定 ==================== */
if ($('btnUserLabel')) $('btnUserLabel').textContent = getUserName();
$('btnUser').onclick = () => {
  $('nameInput').value = getUserName();
  if ($('nameDialogHint')) {
    $('nameDialogHint').textContent = `当前默认称呼为「${getDefaultUserName()}」，可直接输入新称呼或点「恢复默认」。`;
  }
  $('nameDialog').showModal();
};
$('btnSaveName').onclick = () => {
  const v = $('nameInput').value.trim();
  if (!v) return;
  setUserName(v === getDefaultUserName() ? '' : v);
  $('nameDialog').close();
};
if ($('btnCancelName')) $('btnCancelName').onclick = () => $('nameDialog').close();
if ($('btnResetName')) $('btnResetName').onclick = () => { setUserName(''); $('nameDialog').close(); };
$('nameInput').addEventListener('keydown', e => { if (e.key === 'Enter') $('btnSaveName').click(); });

if ($('btnEnvPill')) {
  $('btnEnvPill').onclick = async e => {
    setView('check', { animate: true, originPt: clickOriginFromEvent(e, $('btnEnvPill')) });
    if (!CHECK) {
      try { renderCheck(await api('/api/check')); } catch (err) { alert(err.message); }
    }
  };
}
if ($('btnBackFromCheck')) {
  $('btnBackFromCheck').onclick = e => setView(OVERVIEW?.active_batch ? 'overview' : 'ingest', { animate: true, originPt: clickOriginFromEvent(e, $('btnBackFromCheck')) });
}
if ($('btnLanShare')) $('btnLanShare').onclick = () => $('lanDialog')?.showModal();
if ($('btnCloseLanDlg')) $('btnCloseLanDlg').onclick = () => $('lanDialog')?.close();
if ($('btnOpenWbBrowser')) {
  $('btnOpenWbBrowser').onclick = async () => {
    const target = OVERVIEW?.lan_url || window.location.href;
    await openExternalUrl(target);
    showBanner('gui', '已在系统浏览器中打开工作台', 3000);
  };
}
if ($('btnOpenMemDialog')) {
  $('btnOpenMemDialog').onclick = () => {
    $('memPreflightDialog')?.showModal();
    if (OVERVIEW?.active_batch && !OVERVIEW.last_memory_plan) runMemoryPreflight(false);
  };
}
if ($('btnCloseMemDlg')) $('btnCloseMemDlg').onclick = () => $('memPreflightDialog')?.close();
if ($('btnCloseSchemaRuleDlg')) $('btnCloseSchemaRuleDlg').onclick = () => $('schemaRuleDialog')?.close();

let _checkInflight = false;
document.querySelectorAll('.step-tab').forEach(btn => {
  btn.onclick = e => {
    const targetView = btn.dataset.view;
    if (!targetView) return;
    setView(targetView, {
      animate: true,
      originPt: clickOriginFromEvent(e, btn),
      onAfter: () => {
        if (CURRENT_VIEW !== targetView) return;
        if (targetView === 'check' && !CHECK && !_checkInflight) {
          _checkInflight = true;
          api('/api/check')
            .then(res => { renderCheck(res); })
            .catch(err => { alert(err.message); })
            .finally(() => { _checkInflight = false; });
        } else if (targetView === 'train') {
          refreshTrainOverview(false);
        }
      },
    });
  };
});

// Step 1 同构体检 DAG 节点交互直达
const _openWeightOrDetails = () => {
  if (CHECK && CHECK.missing_weights?.length && CHECK.has_encrypted_weights) {
    $('btnUnpackWeights').click();
  } else {
    const d = $('drawerCheckDetails');
    d.open = !d.open;
    if (d.open) d.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  }
};
['envNodeOrient', 'envNodeM1', 'envNodeM2', 'envNodeM3'].forEach(id => {
  const el = $(id);
  if (el) el.onclick = _openWeightOrDetails;
});
$('envNodeVlm').onclick = () => openVlmDialog();
$('envNodeReview').onclick = e => setView(OVERVIEW?.active_batch ? 'overview' : 'ingest', { animate: true, originPt: clickOriginFromEvent(e, $('envNodeReview')) });

// Step 3 架构图「⑦ 人工复审」节点点击直达 8904 + 真实数据脉冲
$('nodeReview').onclick = () => {
  const revTask = (OVERVIEW?.tasks || []).find(t => t.id === 'review');
  if (!revTask?.available) { showBanner('gui', '请先完成自动识别落盘后再进入审阅', 3000); return; }
  PipeFlow.triggerReviewPulse('开始审阅');
  openTask('review', window.location.hostname || '127.0.0.1');
};

$('btnToggleArch').onclick = () => {
  ARCH_COLLAPSED = !ARCH_COLLAPSED;
  ARCH_USER_EXPANDED = !ARCH_COLLAPSED;
  applyArchCollapseUI();
};

document.querySelectorAll('[data-open-annotate]').forEach(btn => {
  btn.onclick = () => openTask('annotate', window.location.hostname || '127.0.0.1', { m: btn.dataset.openAnnotate });
});
$('btnOpenChoiceFromTrain').onclick = () => openTask('choice', window.location.hostname || '127.0.0.1');

$('btnRecheck').onclick = async () => {
  $('btnRecheck').disabled = true;
  showBanner('gui', '正在深度检查环境与模型...', 8000);
  try { renderCheck(await api('/api/check?deep=1')); }
  catch (e) { alert(e.message); }
  finally { $('btnRecheck').disabled = false; }
};

$('btnSavePerf').onclick = async () => {
  $('btnSavePerf').disabled = true;
  try {
    const wantFilter = Boolean($('chkFilterUnmatchedM3')?.checked);
    await api('/api/config', {
      method: 'POST',
      body: JSON.stringify({
        infer_device: $('selInferDevice').value,
        yolo_batch: Number($('selYoloBatch').value) || 0,
        cpu_workers: Number($('selCpuWorkers').value) || 0,
        api_concurrency: Number($('selApiConc').value) || 4,
        filter_unmatched_m3: wantFilter,
      }),
    });
    if (OVERVIEW?.infer_settings) OVERVIEW.infer_settings.filter_unmatched_m3 = wantFilter;
    if (OVERVIEW?.active_batch?.has_recognition) {
      try {
        const swRes = await api('/api/routing/switches', {
          method: 'POST',
          body: JSON.stringify({
            batch_id: OVERVIEW.active_batch.batch_id,
            filter_unmatched_m3: wantFilter,
          }),
        });
        if (swRes.ok && swRes.plan && typeof ROUTING_PLAN !== 'undefined') {
          ROUTING_PLAN = swRes.plan;
          if (swRes.page && typeof ROUTING_PAGE !== 'undefined') ROUTING_PAGE = swRes.page;
        }
      } catch (_) {}
    }
    if (typeof syncFlowSwitchesUI === 'function' && OVERVIEW) {
      syncFlowSwitchesUI(OVERVIEW, typeof ROUTING_PLAN !== 'undefined' ? ROUTING_PLAN : null);
    }
    showBanner('gui', '已保存加速配置', 3000);
    if (CHECK) renderCheck(await api('/api/check'));
  } catch (err) { alert('保存失败：' + err.message); }
  finally { $('btnSavePerf').disabled = false; }
};

let BENCH_TIMER = null;
async function pollBenchmarkStatus() {
  try {
    const res = await api('/api/benchmark/status');
    renderBenchmarkJob(res.benchmark_job);
    if (!res.benchmark_job?.running && BENCH_TIMER) {
      clearInterval(BENCH_TIMER);
      BENCH_TIMER = null;
    }
  } catch (_) {}
}
$('btnRunBenchmark').onclick = async () => {
  $('btnRunBenchmark').disabled = true;
  try {
    await api('/api/benchmark/start', { method: 'POST', body: JSON.stringify({ samples: 4 }) });
    await pollBenchmarkStatus();
    if (BENCH_TIMER) clearInterval(BENCH_TIMER);
    BENCH_TIMER = setInterval(pollBenchmarkStatus, 2000);
  } catch (err) {
    alert(err.message);
    $('btnRunBenchmark').disabled = false;
  }
};
$('btnApplyBench').onclick = async () => {
  if (!LAST_BENCH_REC) return;
  try {
    await api('/api/config', {
      method: 'POST',
      body: JSON.stringify({
        infer_device: LAST_BENCH_REC.infer_device || 'auto',
        yolo_batch: Number(LAST_BENCH_REC.yolo_batch) || 0,
        cpu_workers: Number(LAST_BENCH_REC.cpu_workers) || 0,
        api_concurrency: Number(LAST_BENCH_REC.api_concurrency) || 4,
        last_benchmark: LAST_BENCH_REC,
      }),
    });
    showBanner('gui', `已应用最优配置：${LAST_BENCH_REC.label}`, 4000);
    if (CHECK) renderCheck(await api('/api/check'));
  } catch (err) { alert('应用失败：' + err.message); }
};

$('btnToIngest').onclick = e => setView(OVERVIEW?.active_batch ? 'overview' : 'ingest', { animate: true, originPt: clickOriginFromEvent(e, $('btnToIngest')) });
$('btnSkipIngest').onclick = e => setView('overview', { animate: true, originPt: clickOriginFromEvent(e, $('btnSkipIngest')) });
$('btnGoIngestNew').onclick = e => setView('ingest', { animate: true, originPt: clickOriginFromEvent(e, $('btnGoIngestNew')) });
$('btnRefreshOverview').onclick = refreshOverview;
if ($('btnCollabCapsule')) {
  $('btnCollabCapsule').onclick = () => {
    COLLAB_USER_PREF = !COLLAB_PANEL_OPEN;
    applyCollabPanelUI(Boolean(OVERVIEW?.is_host), OVERVIEW?.online_users || [], OVERVIEW?.leaderboard || []);
  };
}
if ($('btnCloseCollabPanel')) {
  $('btnCloseCollabPanel').onclick = () => {
    COLLAB_USER_PREF = false;
    applyCollabPanelUI(Boolean(OVERVIEW?.is_host), OVERVIEW?.online_users || [], OVERVIEW?.leaderboard || []);
  };
}
if ($('btnCollabInvite')) {
  $('btnCollabInvite').onclick = () => $('lanDialog')?.showModal();
}

$('btnRepairPip').onclick = async () => {
  $('btnRepairPip').disabled = true;
  showBanner('gui', '正在测速选源安装缺失依赖...', 15000);
  try {
    const res = await api('/api/repair/pip', { method: 'POST', body: '{}' });
    alert(res.ok ? `安装完成（${res.mirror?.name || ''}）` : '自动安装失败，建议点「求助 AI」');
    renderCheck(await api('/api/check'));
  } catch (err) { alert(err.message); }
  finally { $('btnRepairPip').disabled = false; }
};
$('btnUnpackWeights').onclick = () => {
  $('pwdErr').textContent = '';
  $('pwdInput').value = '';
  if ($('pwdDeleteArchive')) $('pwdDeleteArchive').checked = false;
  const archRel = CHECK?.weight_archive_rel || CHECK?.weight_archive_name || '';
  const archMb = Number(CHECK?.weight_archive_size_mb || 0);
  const archEnc = CHECK?.weight_archive_encrypted !== false;
  if ($('pwdArchiveHint')) {
    if (archRel) {
      const szTxt = archMb > 0 ? `（${archMb} MB）` : '';
      $('pwdArchiveHint').textContent = archEnc
        ? `已检测到权重包：${archRel}${szTxt}。输入密码校验后将自动解压至 models/。`
        : `已检测到未加密 ZIP 权重包：${archRel}${szTxt}。密码可留空，点击开始解压即可写入 models/。`;
    } else {
      $('pwdArchiveHint').textContent = '支持直接将 .7z / .zip 权重包放到项目根目录，校验后自动解压至 models/。';
    }
  }
  $('pwdInput').placeholder = archEnc ? '输入解压密码' : '当前为未加密 ZIP 包，可直接留空点开始解压';
  $('pwdDialog').showModal();
};
$('btnCancelPwd').onclick = () => $('pwdDialog').close();
$('btnConfirmPwd').onclick = async () => {
  $('btnConfirmPwd').disabled = true;
  $('pwdErr').textContent = '';
  try {
    const res = await api('/api/repair/weights', {
      method: 'POST',
      body: JSON.stringify({
        password: $('pwdInput').value,
        delete_archive: Boolean($('pwdDeleteArchive')?.checked),
      }),
    });
    $('pwdDialog').close();
    showBanner('gui', res.message || '解压完成', 4500);
    renderCheck(await api('/api/check'));
  } catch (err) { $('pwdErr').textContent = err.message; }
  finally { $('btnConfirmPwd').disabled = false; }
};
if ($('btnCleanWeightArchive')) {
  $('btnCleanWeightArchive').onclick = async () => {
    const rel = CHECK?.weight_archive_rel || CHECK?.weight_archive_name || '根目录权重压缩包';
    const mb = Number(CHECK?.weight_archive_size_mb || 0);
    const szTxt = mb > 0 ? `（约 ${mb} MB）` : '';
    if (!confirm(`模型权重已全部就绪，确认删除 ${rel}${szTxt} 释放空间吗？\n（可选操作，点「取消」即可继续保留）`)) return;
    $('btnCleanWeightArchive').disabled = true;
    try {
      const res = await api('/api/repair/weights/delete-archive', { method: 'POST', body: '{}' });
      showBanner('gui', res.message || '已清理权重压缩包', 4500);
      renderCheck(await api('/api/check'));
    } catch (err) {
      alert('清理失败：' + err.message);
    } finally {
      $('btnCleanWeightArchive').disabled = false;
    }
  };
}
