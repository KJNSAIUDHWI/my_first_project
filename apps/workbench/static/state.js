'use strict';
const $ = id => document.getElementById(id);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
if (typeof hydrateIcons === 'function') hydrateIcons();

const CLIENT_ID = (() => {
  let id = sessionStorage.getItem('wbClientId');
  if (!id) { id = 'u_' + Math.random().toString(36).slice(2, 10); sessionStorage.setItem('wbClientId', id); }
  return id;
})();

let OVERVIEW = null;
let CHECK = null;
let CURRENT_VIEW = 'overview';
let SELECTED_SUBJECT = localStorage.getItem('wbLastSubject') || '物理';
let INITIALIZED = false;
let ARCH_COLLAPSED = true;
let ARCH_USER_EXPANDED = null;
let OVERVIEW_INFLIGHT = false;
let OVERVIEW_TIMER = null;
let OVERVIEW_TIMER_MS = 0;

let DEFAULT_USER_NAME = '主机';
function getDefaultUserName() {
  return DEFAULT_USER_NAME || (OVERVIEW && OVERVIEW.is_host === false ? '客机1' : '主机');
}
function getUserName() {
  const saved = (localStorage.getItem('reviewUserName') || '').trim();
  return saved || getDefaultUserName();
}
function setUserName(name) {
  const clean = String(name || '').trim();
  if (clean) localStorage.setItem('reviewUserName', clean);
  else localStorage.removeItem('reviewUserName');
  const lbl = $('btnUserLabel');
  if (lbl) lbl.textContent = getUserName();
  pingPresence('总览');
}

function showBanner(source, text, durationMs = 4200) {
  $('liveSource').textContent = source === 'ai' ? 'AI 联动' : (source === 'cli' ? 'CLI 联动' : '实时');
  $('liveText').textContent = text;
  $('liveBanner').classList.add('show');
  clearTimeout(showBanner._t);
  if (durationMs > 0) showBanner._t = setTimeout(() => $('liveBanner').classList.remove('show'), durationMs);
}

function highlightElement(id, durationMs = 2600) {
  const el = $(id);
  if (!el) return;
  el.classList.add('spotlight');
  clearTimeout(el._st);
  el._st = setTimeout(() => el.classList.remove('spotlight'), durationMs);
}

let ACTIVE_VT = null;
function isTransitionActive() { return Boolean(ACTIVE_VT); }

function clickOriginFromEvent(ev, fallbackEl = null) {
  if (ev && Number.isFinite(ev.clientX) && Number.isFinite(ev.clientY) && (ev.clientX !== 0 || ev.clientY !== 0)) {
    return { x: ev.clientX, y: ev.clientY };
  }
  const el = fallbackEl || ev?.currentTarget || null;
  if (el && typeof el.getBoundingClientRect === 'function') {
    const r = el.getBoundingClientRect();
    if (r.width > 0 || r.height > 0) return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
  }
  return { x: window.innerWidth * 0.5, y: 56 };
}

function playFallbackWave(tone, originPt) {
  const wave = $('modeWaveOverlay');
  if (!wave) return;
  const wx = Number.isFinite(originPt?.x) ? originPt.x : window.innerWidth * 0.5;
  const wy = Number.isFinite(originPt?.y) ? originPt.y : 56;
  wave.style.setProperty('--wx', Math.round(wx) + 'px');
  wave.style.setProperty('--wy', Math.round(wy) + 'px');
  wave.className = 'mode-wave ' + (tone === 'cool' ? 'cool' : 'warm');
  void wave.offsetWidth;
  wave.classList.add('play');
  clearTimeout(wave._wt);
  wave._wt = setTimeout(() => wave.classList.remove('play'), 560);
}

/**
 * 高帧率圆形水波揭屏引擎（供模式切换与步骤切换共用）：
 * - 不使用 html * 全树 transition 锁死，零全树样式重算卡顿
 * - 舒展缓动曲线让水波弧线肉眼清晰扫过整屏，同时通过 onReady 协同触发胶囊滑块与双翼步骤条
 * - 连续快速点击自动安全中断上一次动画（skipTransition），绝不排队掉帧
 * - 返回完成 Promise，便于提示横幅在动画落定后再轻柔弹出
 */
function runCircularTransition({
  originPt = null,
  durationMs = 620,
  easing = 'cubic-bezier(0.22, 0.82, 0.36, 1)',
  waveTone = 'warm',
  mutateDOM,
  onReady = null,
  onFinish = null,
  fallbackAfter = null,
}) {
  const reduceMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  if (reduceMotion || IS_MIRROR_MODE || typeof mutateDOM !== 'function') {
    if (typeof mutateDOM === 'function') mutateDOM();
    if (typeof onFinish === 'function') onFinish();
    return Promise.resolve();
  }
  const wx = Number.isFinite(originPt?.x) ? originPt.x : window.innerWidth * 0.5;
  const wy = Number.isFinite(originPt?.y) ? originPt.y : 56;

  if (typeof document.startViewTransition === 'function') {
    if (ACTIVE_VT) {
      try { ACTIVE_VT.skipTransition(); } catch (_) {}
      ACTIVE_VT = null;
    }
    const maxR = Math.hypot(Math.max(wx, window.innerWidth - wx), Math.max(wy, window.innerHeight - wy));
    let vt;
    try {
      vt = document.startViewTransition(() => {
        mutateDOM();
      });
    } catch (_) {
      mutateDOM();
      if (typeof onFinish === 'function') onFinish();
      return Promise.resolve();
    }
    ACTIVE_VT = vt;
    vt.ready.then(() => {
      if (ACTIVE_VT !== vt) return;
      document.documentElement.animate(
        { clipPath: [`circle(24px at ${wx.toFixed(0)}px ${wy.toFixed(0)}px)`, `circle(${maxR.toFixed(0)}px at ${wx.toFixed(0)}px ${wy.toFixed(0)}px)`] },
        { duration: durationMs, easing, pseudoElement: '::view-transition-new(root)' }
      );
      if (typeof onReady === 'function') onReady();
    }).catch(() => {});
    return vt.finished.catch(() => {}).finally(() => {
      if (ACTIVE_VT === vt) {
        ACTIVE_VT = null;
        if (typeof onFinish === 'function') onFinish();
      }
    });
  }

  mutateDOM();
  if (typeof fallbackAfter === 'function') fallbackAfter();
  playFallbackWave(waveTone, { x: wx, y: wy });
  if (typeof onFinish === 'function') onFinish();
  return Promise.resolve();
}

const VIEW_ORDER = { check: 0, ingest: 1, overview: 2, train: 3 };
const VIEW_EL_MAP = { check: 'viewCheck', ingest: 'viewIngest', overview: 'viewOverview', train: 'viewTrain' };
let _activeBgSlot = 0;
let _currentBgTheme = '';
let _activeViewAnim = null;
let _svgLayoutRaf = 0;

function syncBackgroundTheme(mode, view, opts = null) {
  const stage = $('bgStage');
  const layerA = $('bgLayerA');
  const layerB = $('bgLayerB');
  if (!stage || !layerA || !layerB) return;
  const m = mode === 'iteration' ? 'iteration' : 'grading';
  const v = VIEW_EL_MAP[view] ? view : 'overview';
  const theme = `${m}:${v}`;
  if (theme === _currentBgTheme) return;
  const instant = Boolean(opts && opts.instant) || IS_MIRROR_MODE
    || (window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
  _currentBgTheme = theme;
  const curEl = _activeBgSlot === 0 ? layerA : layerB;
  const nextEl = _activeBgSlot === 0 ? layerB : layerA;
  if (instant) {
    stage.classList.add('instant');
    curEl.dataset.theme = theme;
    curEl.classList.add('is-visible');
    nextEl.classList.remove('is-visible');
    requestAnimationFrame(() => stage.classList.remove('instant'));
    return;
  }
  stage.classList.remove('instant');
  nextEl.dataset.theme = theme;
  nextEl.classList.add('is-visible');
  curEl.classList.remove('is-visible');
  _activeBgSlot = _activeBgSlot === 0 ? 1 : 0;
}

function scheduleViewSvgLayout(view) {
  if (_svgLayoutRaf) cancelAnimationFrame(_svgLayoutRaf);
  _svgLayoutRaf = requestAnimationFrame(() => {
    _svgLayoutRaf = 0;
    if (view === 'check' && typeof drawEnvArchConnectors === 'function') drawEnvArchConnectors(false);
    if (view === 'overview' && !ARCH_COLLAPSED && typeof PipeFlow !== 'undefined') PipeFlow.relayout();
  });
}

function applyViewDOM(view, opts = null) {
  const prevView = CURRENT_VIEW;
  CURRENT_VIEW = view;
  document.body.dataset.view = view;
  $('viewCheck').classList.toggle('hidden', view !== 'check');
  $('viewIngest').classList.toggle('hidden', view !== 'ingest');
  $('viewOverview').classList.toggle('hidden', view !== 'overview');
  $('viewTrain').classList.toggle('hidden', view !== 'train');
  if ($('btnBackFromCheck')) {
    $('btnBackFromCheck').classList.toggle('hidden', !(view === 'check' && WORK_MODE === 'grading'));
  }
  const curIdx = VIEW_ORDER[view] ?? 1;
  document.querySelectorAll('.step-tab').forEach(btn => {
    const v = btn.dataset.view;
    const isActive = v === view;
    const idx = VIEW_ORDER[v] ?? 0;
    const isWingHidden = btn.classList.contains('step-wing') && WORK_MODE === 'grading';
    btn.classList.toggle('active', isActive);
    btn.classList.toggle('is-passed', !isActive && !isWingHidden && idx < curIdx);
  });
  const instantBg = Boolean(opts && opts.instantBg) || prevView === view;
  syncBackgroundTheme(typeof WORK_MODE === 'string' ? WORK_MODE : 'grading', view, { instant: instantBg });
  if (opts && opts.syncSvg) {
    if (view === 'check' && typeof drawEnvArchConnectors === 'function') drawEnvArchConnectors(false);
    if (view === 'overview' && !ARCH_COLLAPSED && typeof PipeFlow !== 'undefined') PipeFlow.relayout();
  } else {
    scheduleViewSvgLayout(view);
  }
}

function playAppleStepSlide(view, dir) {
  const reduceMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  if (reduceMotion || IS_MIRROR_MODE) return;
  const el = $(VIEW_EL_MAP[view]);
  if (!el || typeof el.animate !== 'function') return;
  if (_activeViewAnim) {
    try { _activeViewAnim.cancel(); } catch (_) {}
    _activeViewAnim = null;
  }
  const dx = dir >= 0 ? 26 : -26;
  const anim = el.animate(
    [
      { opacity: 0.16, transform: `translate3d(${dx}px, 0, 0)` },
      { opacity: 1, transform: 'translate3d(0, 0, 0)' },
    ],
    {
      duration: 240,
      easing: 'cubic-bezier(0.22, 1, 0.36, 1)',
      fill: 'none',
    }
  );
  _activeViewAnim = anim;
  anim.onfinish = () => { if (_activeViewAnim === anim) _activeViewAnim = null; };
  anim.oncancel = () => { if (_activeViewAnim === anim) _activeViewAnim = null; };
}

function setView(view, opts = null) {
  if (!OVERVIEW?.is_host && view !== 'overview') view = 'overview';
  const prevView = CURRENT_VIEW;
  const changed = view !== prevView;
  const animate = Boolean(opts && opts.animate && changed);
  applyViewDOM(view, {
    instantBg: !animate,
    syncSvg: false,
  });
  if (animate) {
    const dir = (VIEW_ORDER[view] ?? 1) >= (VIEW_ORDER[prevView] ?? 1) ? 1 : -1;
    playAppleStepSlide(view, dir);
  }
  scheduleReportUiState();
}

/* ==================== 前台 UI 状态同步（离屏一致渲染）与 AI 焦点投送 ==================== */
const URL_PARAMS = new URLSearchParams(window.location.search);
const IS_MIRROR_MODE = URL_PARAMS.get('mirror') === '1';
const MIRROR_CLIENT_ID = URL_PARAMS.get('mirror_client') || '';
window.__RECENT_ERRORS__ = [];
window.__MIRROR_APPLIED__ = !IS_MIRROR_MODE;
window.addEventListener('error', e => {
  window.__RECENT_ERRORS__.push(`JS错误: ${e.message || 'unknown'}`);
  if (window.__RECENT_ERRORS__.length > 10) window.__RECENT_ERRORS__.shift();
});
window.addEventListener('unhandledrejection', e => {
  window.__RECENT_ERRORS__.push(`Promise异常: ${e.reason?.message || e.reason || 'unknown'}`);
  if (window.__RECENT_ERRORS__.length > 10) window.__RECENT_ERRORS__.shift();
});

let _uiStateTimer = null;
function collectWbUiState() {
  let openDlg = '';
  if ($('aiDrawer') && !$('aiDrawer').classList.contains('hidden')) openDlg = 'ai';
  else if ($('vlmDialog')?.open) openDlg = 'vlm';
  else if ($('lanDialog')?.open) openDlg = 'lan';
  else if ($('schemaRuleDialog')?.open) openDlg = 'schema';
  else if ($('memPreflightDialog')?.open) openDlg = 'mem';
  else if ($('updateDialog')?.open) openDlg = 'update';
  return {
    client_id: CLIENT_ID,
    view: CURRENT_VIEW,
    work_mode: typeof WORK_MODE === 'string' ? WORK_MODE : 'grading',
    dialog: openDlg,
    batch_id: OVERVIEW?.active_batch?.batch_id || '',
    scroll_y: Math.round(window.scrollY || 0),
    arch_collapsed: ARCH_COLLAPSED,
    recent_errors: window.__RECENT_ERRORS__.slice(-6),
  };
}
function scheduleReportUiState() {
  if (IS_MIRROR_MODE || !OVERVIEW?.is_host) return;
  clearTimeout(_uiStateTimer);
  _uiStateTimer = setTimeout(() => {
    api('/api/ui-state', { method: 'POST', body: JSON.stringify(collectWbUiState()) }).catch(() => {});
  }, 220);
}
async function applyMirrorUiStateIfNeeded() {
  if (!IS_MIRROR_MODE) return;
  try {
    const qs = MIRROR_CLIENT_ID ? `?client_id=${encodeURIComponent(MIRROR_CLIENT_ID)}` : '';
    const res = await api('/api/ui-state' + qs);
    const st = res?.active || {};
    const qMode = URL_PARAMS.get('work_mode') || '';
    const qView = URL_PARAMS.get('view') || '';
    const qDlg = URL_PARAMS.get('dialog') || '';
    const qExpandArch = URL_PARAMS.get('expand_arch') === '1';
    const qHoverDep = URL_PARAMS.get('hover_dep') || '';
    const qHoverNode = URL_PARAMS.get('hover_node') || '';

    const targetMode = (qMode === 'grading' || qMode === 'iteration')
      ? qMode
      : ((st.work_mode === 'grading' || st.work_mode === 'iteration') ? st.work_mode : '');
    if (targetMode && typeof applyWorkModeUI === 'function') {
      applyWorkModeUI(targetMode, false);
    }

    const targetView = ['check', 'ingest', 'overview', 'train'].includes(qView)
      ? qView
      : (['check', 'ingest', 'overview', 'train'].includes(st.view) ? st.view : '');
    if (targetView) {
      setView(targetView);
      if (targetView === 'check') {
        if (!CHECK) renderCheck(await api('/api/check'));
        if (qHoverDep && typeof highlightEnvByDep === 'function') highlightEnvByDep(qHoverDep);
        else if (qHoverNode && typeof highlightEnvByNode === 'function') highlightEnvByNode(qHoverNode);
      }
      if (targetView === 'train') await refreshTrainOverview();
    }

    if (qExpandArch) {
      ARCH_COLLAPSED = false;
      ARCH_USER_EXPANDED = true;
      applyArchCollapseUI();
    } else if (typeof st.arch_collapsed === 'boolean') {
      ARCH_COLLAPSED = st.arch_collapsed;
      applyArchCollapseUI();
    }

    const targetDlg = qDlg || st.dialog || '';
    if (targetDlg === 'ai' && typeof openAiHelperDialog === 'function') {
      openAiHelperDialog(true);
    } else if (targetDlg === 'vlm' && typeof openVlmDialog === 'function') {
      await openVlmDialog();
    } else if (targetDlg === 'lan') {
      $('lanDialog')?.showModal();
    } else if (targetDlg === 'schema') {
      $('schemaRuleDialog')?.showModal();
    } else if (targetDlg === 'mem') {
      $('memPreflightDialog')?.showModal();
    } else if (targetDlg === 'update' && typeof openUpdateDialog === 'function') {
      await openUpdateDialog();
    }

    if (!qView && st.scroll_y) window.scrollTo(0, Number(st.scroll_y) || 0);
  } catch (_) {}
  window.__MIRROR_APPLIED__ = true;
}

let _focusRingTimer = null;
function castFocusOnElement(selector, label = '') {
  if (!selector) return false;
  const el = document.querySelector(selector);
  if (!el) return false;
  el.scrollIntoView({ behavior: 'smooth', block: 'center', inline: 'center' });
  setTimeout(() => {
    const r = el.getBoundingClientRect();
    const ring = $('aiFocusRing'), tag = $('aiFocusTag');
    if (!ring || r.width < 2 || r.height < 2) return;
    ring.style.left = Math.max(2, r.left - 5) + 'px';
    ring.style.top = Math.max(2, r.top - 5) + 'px';
    ring.style.width = (r.width + 10) + 'px';
    ring.style.height = (r.height + 10) + 'px';
    if (tag) tag.innerHTML = `${uiIcon('sparkles', 'ui-ico-xs')}<span>${esc(label || 'AI 聚焦')}</span>`;
    ring.classList.remove('hidden');
    clearTimeout(_focusRingTimer);
    _focusRingTimer = setTimeout(() => ring.classList.add('hidden'), 4200);
  }, 180);
  return true;
}
function handleUiCommand(ev) {
  if (!ev || IS_MIRROR_MODE) return;
  if (ev.view && ['check', 'ingest', 'overview', 'train'].includes(ev.view)) {
    setView(ev.view);
    if (ev.view === 'check' && !CHECK) api('/api/check').then(renderCheck).catch(() => {});
    if (ev.view === 'train') refreshTrainOverview();
  }
  if (ev.action === 'focus' && ev.target) {
    castFocusOnElement(ev.target, ev.label || 'AI 聚焦');
  } else if (ev.action === 'click' && ev.target) {
    castFocusOnElement(ev.target, ev.label || 'AI 操作');
    const el = document.querySelector(ev.target);
    if (el) setTimeout(() => el.click(), 320);
  }
  if (ev.message) showBanner('ai', ev.message, 4200);
}

async function api(url, opts = {}) {
  const r = await fetch(url, {
    headers: { 'Content-Type': 'application/json' },
    cache: 'no-store',
    ...opts,
  });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.error || `请求失败 (${r.status})`);
  return data;
}

function isDesktopShell() {
  return Boolean(window.__IS_DESKTOP_SHELL__ || window.pywebview?.api);
}

async function navigateInShell(url) {
  const absUrl = new URL(url, window.location.origin).href;
  if (window.pywebview?.api?.navigate) {
    try {
      const res = await window.pywebview.api.navigate(absUrl);
      if (res && res.ok) return true;
    } catch (_) {}
  }
  window.location.href = absUrl;
  return true;
}

async function openExternalUrl(url) {
  const absUrl = new URL(url, window.location.origin).href;
  if (window.pywebview?.api?.open_url) {
    try {
      const res = await window.pywebview.api.open_url(absUrl);
      if (res && res.ok) return true;
    } catch (_) {}
  }
  if (isDesktopShell()) {
    try {
      const res = await api('/api/system/open-url', {
        method: 'POST',
        body: JSON.stringify({ url: absUrl }),
      });
      if (res && res.ok) return true;
    } catch (_) {}
    window.open(absUrl, '_blank');
    return true;
  }
  const w = window.open(absUrl, '_blank');
  if (!w) window.location.href = absUrl;
  return true;
}

