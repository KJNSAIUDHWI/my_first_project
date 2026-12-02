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

let _activeBgSlot = 0;
let _currentBgTheme = '';
let _activeBgAnim = null;
let _activeWaveRingAnim = null;
let _bgWaveFallbackTimer = 0;
let _bgFadeTimer = 0;
let _activeStepAnimOut = null;
let _activeStepAnimIn = null;
let _stepFallbackTimer = 0;
let _activeStepSeq = 0;
let _activeModeFlipAnim = null;
let _modeFlipBusy = false;
let _modeFlipSeq = 0;
let _svgLayoutRaf = 0;

function isTransitionActive() {
  return Boolean(_modeFlipBusy || _activeModeFlipAnim || _activeStepAnimOut || _activeStepAnimIn);
}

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

function cancelModeWaveRing() {
  if (_activeWaveRingAnim) {
    try { _activeWaveRingAnim.cancel(); } catch (_) {}
    _activeWaveRingAnim = null;
  }
  const wave = $('modeWaveOverlay');
  if (wave) {
    clearTimeout(wave._wt);
    wave.classList.remove('play', 'is-animating');
    wave.style.opacity = '';
    wave.style.transform = '';
  }
}

function playModeWaveRing(tone, originPt, maxR, durationMs = 660, easing = 'cubic-bezier(0.20, 0.56, 0.34, 1)') {
  const wave = $('modeWaveOverlay');
  if (!wave) return;
  cancelModeWaveRing();
  const wx = Number.isFinite(originPt?.x) ? originPt.x : window.innerWidth * 0.5;
  const wy = Number.isFinite(originPt?.y) ? originPt.y : 56;
  const radius = Math.max(240, Number(maxR) || Math.hypot(window.innerWidth, window.innerHeight));
  const crestRadius = 171; // .mode-wave 360px 径向渐变波峰位于 95% 半径（171px），与 clip-path 边界精确像素同频
  const startScale = 12 / crestRadius;
  const endScale = Math.max(1.2, radius / crestRadius);
  const scaleAt = p => (startScale + (endScale - startScale) * p).toFixed(3);
  wave.style.setProperty('--wx', Math.round(wx) + 'px');
  wave.style.setProperty('--wy', Math.round(wy) + 'px');
  wave.className = 'mode-wave is-animating ' + (tone === 'cool' ? 'cool' : 'warm');
  if (typeof wave.animate === 'function') {
    const anim = wave.animate(
      [
        { transform: `translate(-50%, -50%) scale(${scaleAt(0)})`, opacity: 0.96, offset: 0 },
        { transform: `translate(-50%, -50%) scale(${scaleAt(0.55)})`, opacity: 0.84, offset: 0.55 },
        { transform: `translate(-50%, -50%) scale(${scaleAt(0.86)})`, opacity: 0.42, offset: 0.86 },
        { transform: `translate(-50%, -50%) scale(${scaleAt(1)})`, opacity: 0, offset: 1 },
      ],
      {
        duration: durationMs,
        easing,
        fill: 'none',
      }
    );
    _activeWaveRingAnim = anim;
    const done = () => {
      if (_activeWaveRingAnim === anim) _activeWaveRingAnim = null;
      wave.classList.remove('is-animating');
    };
    anim.onfinish = done;
    anim.oncancel = done;
    return;
  }
  void wave.offsetWidth;
  wave.classList.add('play');
  wave._wt = setTimeout(() => wave.classList.remove('play', 'is-animating'), durationMs + 60);
}

function playFallbackWave(tone, originPt) {
  const wx = Number.isFinite(originPt?.x) ? originPt.x : window.innerWidth * 0.5;
  const wy = Number.isFinite(originPt?.y) ? originPt.y : 56;
  const maxR = Math.hypot(Math.max(wx, window.innerWidth - wx), Math.max(wy, window.innerHeight - wy));
  playModeWaveRing(tone, { x: wx, y: wy }, maxR, 660, 'cubic-bezier(0.20, 0.56, 0.34, 1)');
}

const VIEW_ORDER = { check: 0, ingest: 1, overview: 2, train: 3 };
const VIEW_EL_MAP = { check: 'viewCheck', ingest: 'viewIngest', overview: 'viewOverview', train: 'viewTrain' };

function _resetBgWaveClasses(layerA, layerB) {
  clearTimeout(_bgWaveFallbackTimer);
  _bgWaveFallbackTimer = 0;
  if (_activeBgAnim) {
    try { _activeBgAnim.cancel(); } catch (_) {}
    _activeBgAnim = null;
  }
  cancelModeWaveRing();
  [layerA, layerB].forEach(el => {
    if (!el) return;
    el.classList.remove('bg-wave-in');
    el.style.clipPath = '';
    el.style.zIndex = '';
  });
}

function syncBackgroundTheme(mode, view, opts = null) {
  const stage = $('bgStage');
  const layerA = $('bgLayerA');
  const layerB = $('bgLayerB');
  if (!stage || !layerA || !layerB) return;
  const m = mode === 'iteration' ? 'iteration' : 'grading';
  const v = VIEW_EL_MAP[view] ? view : 'overview';
  const theme = `${m}:${v}`;
  const forceWave = Boolean(opts && opts.waveOrigin);
  if (theme === _currentBgTheme && (!forceWave || _activeBgAnim)) return;
  const instant = Boolean(opts && opts.instant) || IS_MIRROR_MODE
    || (window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
  _currentBgTheme = theme;
  clearTimeout(_bgFadeTimer);
  _resetBgWaveClasses(layerA, layerB);
  stage.classList.remove('mode-fade');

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

  // 方案 A（wave_flip）：底层 #bgStage 圆形水波揭底 + 同频半透波峰光环 #modeWaveOverlay 同步荡开，与前景 3D 翻牌互补不截断
  if (forceWave && typeof nextEl.animate === 'function') {
    const pt = opts.waveOrigin;
    const wx = Number.isFinite(pt?.x) ? pt.x : window.innerWidth * 0.5;
    const wy = Number.isFinite(pt?.y) ? pt.y : 56;
    const maxR = Math.hypot(Math.max(wx, window.innerWidth - wx), Math.max(wy, window.innerHeight - wy));
    const dur = Number(opts.durationMs) || 660;
    const easing = 'cubic-bezier(0.20, 0.56, 0.34, 1)';
    stage.classList.remove('instant');
    curEl.classList.add('is-visible');
    curEl.style.zIndex = '1';
    nextEl.dataset.theme = theme;
    nextEl.classList.remove('is-visible');
    nextEl.classList.add('bg-wave-in');
    nextEl.style.zIndex = '2';
    const anim = nextEl.animate(
      {
        clipPath: [
          `circle(12px at ${wx.toFixed(0)}px ${wy.toFixed(0)}px)`,
          `circle(${maxR.toFixed(0)}px at ${wx.toFixed(0)}px ${wy.toFixed(0)}px)`,
        ],
      },
      {
        duration: dur,
        easing,
        fill: 'forwards',
      }
    );
    _activeBgAnim = anim;
    _activeBgSlot = _activeBgSlot === 0 ? 1 : 0;
    playModeWaveRing(opts.waveTone || (m === 'iteration' ? 'cool' : 'warm'), { x: wx, y: wy }, maxR, dur, easing);
    const finalize = () => {
      if (_activeBgAnim !== anim) return;
      clearTimeout(_bgWaveFallbackTimer);
      _bgWaveFallbackTimer = 0;
      _activeBgAnim = null;
      stage.classList.add('instant');
      nextEl.classList.add('is-visible');
      nextEl.classList.remove('bg-wave-in');
      nextEl.style.clipPath = '';
      nextEl.style.zIndex = '';
      curEl.classList.remove('is-visible');
      curEl.style.zIndex = '';
      try { anim.cancel(); } catch (_) {}
      requestAnimationFrame(() => stage.classList.remove('instant'));
    };
    anim.onfinish = finalize;
    anim.oncancel = () => { if (_activeBgAnim === anim) _activeBgAnim = null; };
    _bgWaveFallbackTimer = setTimeout(finalize, dur + 140);
    return;
  }

  // 方案 B（fade_flip）或步骤切换：双缓冲纯 GPU opacity 丝滑色温渐变
  stage.classList.remove('instant');
  if (opts && opts.modeFade) {
    stage.classList.add('mode-fade');
    _bgFadeTimer = setTimeout(() => stage.classList.remove('mode-fade'), 520);
  }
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

function _cancelPaneAnimations(el) {
  if (!el || typeof el.getAnimations !== 'function') return;
  try {
    el.getAnimations().forEach(a => {
      if (a && a.playState !== 'idle') a.cancel();
    });
  } catch (_) {}
}

function cancelActiveViewTransition() {
  _activeStepSeq += 1;
  clearTimeout(_stepFallbackTimer);
  _stepFallbackTimer = 0;
  if (_activeStepAnimOut) {
    try { _activeStepAnimOut.cancel(); } catch (_) {}
    _activeStepAnimOut = null;
  }
  if (_activeStepAnimIn) {
    try { _activeStepAnimIn.cancel(); } catch (_) {}
    _activeStepAnimIn = null;
  }
  Object.entries(VIEW_EL_MAP).forEach(([v, id]) => {
    const el = $(id);
    if (!el) return;
    _cancelPaneAnimations(el);
    el.classList.remove('is-leaving', 'is-entering', 'is-animating');
    el.style.transformOrigin = '';
    el.classList.toggle('hidden', v !== CURRENT_VIEW);
  });
  const stage = $('viewStage');
  if (stage) stage.style.minHeight = '';
}

function cancelActiveModeFlip() {
  _modeFlipSeq += 1;
  _modeFlipBusy = false;
  if (_activeModeFlipAnim) {
    try { _activeModeFlipAnim.cancel(); } catch (_) {}
    _activeModeFlipAnim = null;
  }
  Object.values(VIEW_EL_MAP).forEach(id => {
    const el = $(id);
    if (!el) return;
    _cancelPaneAnimations(el);
    el.classList.remove('is-animating');
    el.style.transformOrigin = '';
  });
  const stage = $('viewStage');
  if (stage) stage.style.minHeight = '';
}

/**
 * 前景主内容卡片 3D 双面翻牌引擎（供「水波翻牌」与「渐变翻牌」共用）：
 * - 静止零 3D/will-change 开销，仅在翻转期间内嵌 perspective(1800px) 到 GPU transform
 * - 前半程 0° → ±84° 收至纸面侧缘（绝不出现反向镜像文字）
 * - 中点静默切换主题色/视图 DOM
 * - 后半程 ∓84° → 0° 舒展落位，连续快速点击自动递增序号安全中断
 */
function playModeCardFlip({ dir = 1, mutateDOM, onHalfway = null, onFinish = null }) {
  cancelActiveViewTransition();
  cancelActiveModeFlip();
  const reduceMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const oldEl = $(VIEW_EL_MAP[CURRENT_VIEW]);
  if (reduceMotion || IS_MIRROR_MODE || !oldEl || typeof oldEl.animate !== 'function') {
    if (typeof mutateDOM === 'function') mutateDOM();
    if (typeof onHalfway === 'function') onHalfway();
    if (typeof onFinish === 'function') onFinish();
    return Promise.resolve();
  }

  const seq = ++_modeFlipSeq;
  _modeFlipBusy = true;
  const stage = $('viewStage');
  const oldH = oldEl.offsetHeight || 0;
  if (stage && oldH > 0) stage.style.minHeight = oldH + 'px';
  const sign = dir >= 0 ? 1 : -1;
  const flipOriginY = Math.min(240, Math.max(140, Math.round((oldH || 520) * 0.38)));

  return new Promise(resolve => {
    oldEl.classList.add('is-animating');
    oldEl.style.transformOrigin = `50% ${flipOriginY}px`;
    const half1 = oldEl.animate(
      [
        { opacity: 1, transform: 'perspective(1800px) rotateY(0deg) scale(1)' },
        { opacity: 0.68, transform: `perspective(1800px) rotateY(${sign * 84}deg) scale(0.962)` },
      ],
      {
        duration: 200,
        easing: 'cubic-bezier(0.42, 0, 0.82, 0.52)',
        fill: 'forwards',
      }
    );
    _activeModeFlipAnim = half1;

    const cleanupAndResolve = () => {
      if (_modeFlipSeq === seq) {
        _activeModeFlipAnim = null;
        _modeFlipBusy = false;
        if (stage) stage.style.minHeight = '';
        Object.values(VIEW_EL_MAP).forEach(id => {
          const el = $(id);
          if (!el) return;
          el.classList.remove('is-animating');
          el.style.transformOrigin = '';
        });
      }
      resolve();
    };

    half1.oncancel = cleanupAndResolve;
    half1.onfinish = () => {
      if (_modeFlipSeq !== seq) {
        try { half1.cancel(); } catch (_) {}
        resolve();
        return;
      }
      try { half1.cancel(); } catch (_) {}
      oldEl.classList.remove('is-animating');
      oldEl.style.transformOrigin = '';
      if (typeof mutateDOM === 'function') mutateDOM();
      if (typeof onHalfway === 'function') onHalfway();

      const newEl = $(VIEW_EL_MAP[CURRENT_VIEW]);
      if (!newEl || typeof newEl.animate !== 'function') {
        if (typeof onFinish === 'function') onFinish();
        cleanupAndResolve();
        return;
      }
      newEl.classList.add('is-animating');
      newEl.style.transformOrigin = `50% ${flipOriginY}px`;
      const half2 = newEl.animate(
        [
          { opacity: 0.68, transform: `perspective(1800px) rotateY(${-sign * 84}deg) scale(0.962)` },
          { opacity: 1, transform: 'perspective(1800px) rotateY(0deg) scale(1)' },
        ],
        {
          duration: 270,
          easing: 'cubic-bezier(0.18, 0.88, 0.28, 1)',
          fill: 'none',
        }
      );
      _activeModeFlipAnim = half2;
      half2.oncancel = cleanupAndResolve;
      half2.onfinish = () => {
        if (_modeFlipSeq === seq) {
          newEl.classList.remove('is-animating');
          newEl.style.transformOrigin = '';
          _activeModeFlipAnim = null;
          _modeFlipBusy = false;
          if (stage) stage.style.minHeight = '';
          if (typeof onFinish === 'function') onFinish();
        }
        resolve();
      };
    };
  });
}

function _syncStepperTabsUI(view) {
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
}

function applyViewDOM(view, opts = null) {
  const prevView = CURRENT_VIEW;
  CURRENT_VIEW = view;
  document.body.dataset.view = view;
  Object.entries(VIEW_EL_MAP).forEach(([v, id]) => {
    const el = $(id);
    if (!el) return;
    el.classList.remove('is-leaving', 'is-entering', 'is-animating');
    el.style.transformOrigin = '';
    el.classList.toggle('hidden', v !== view);
  });
  _syncStepperTabsUI(view);
  if (!(opts && opts.skipBg)) {
    const instantBg = Boolean(opts && opts.instantBg) || prevView === view;
    syncBackgroundTheme(typeof WORK_MODE === 'string' ? WORK_MODE : 'grading', view, { instant: instantBg });
  }
  if (opts && opts.syncSvg) {
    if (view === 'check' && typeof drawEnvArchConnectors === 'function') drawEnvArchConnectors(false);
    if (view === 'overview' && !ARCH_COLLAPSED && typeof PipeFlow !== 'undefined') PipeFlow.relayout();
  } else {
    scheduleViewSvgLayout(view);
  }
}

/**
 * 模式内步骤切换：利落的横向共享轴错峰滑切（Shared-Axis X）：
 * - 摒弃 1400px 宽屏边缘轴 3D 透视旋转（此前 left/right 轴 + rotateY 会把对侧边角拉大 14% 并冲入步骤条）；
 * - 退场卡 0→110ms 加速滑出淡去，入场卡 45→260ms 顺滑减速落位，全程纯 GPU translate3d + opacity，
 *   无双页叠影糊屏、无阴影硬裁切、无文字发虚与垂直抖动；快速连点自动递增序号安全中断并带兜底计时器。
 */
function playPageTurnTransition(prevView, nextView, dir, onAfter = null) {
  const prevEl = $(VIEW_EL_MAP[prevView]);
  const nextEl = $(VIEW_EL_MAP[nextView]);
  if (!prevEl || !nextEl || prevEl === nextEl || typeof nextEl.animate !== 'function') {
    applyViewDOM(nextView, { instantBg: false, syncSvg: false });
    if (typeof onAfter === 'function') onAfter();
    return;
  }

  const seq = ++_activeStepSeq;
  const stage = $('viewStage');
  const prevH = prevEl.offsetHeight || 0;

  CURRENT_VIEW = nextView;
  document.body.dataset.view = nextView;
  _syncStepperTabsUI(nextView);
  syncBackgroundTheme(typeof WORK_MODE === 'string' ? WORK_MODE : 'grading', nextView, { instant: false });

  Object.entries(VIEW_EL_MAP).forEach(([v, id]) => {
    const el = $(id);
    if (!el) return;
    if (v === prevView) {
      el.classList.remove('hidden', 'is-entering');
      el.classList.add('is-leaving', 'is-animating');
    } else if (v === nextView) {
      el.classList.remove('hidden', 'is-leaving');
      el.classList.add('is-entering', 'is-animating');
    } else {
      el.classList.remove('is-leaving', 'is-entering', 'is-animating');
      el.classList.add('hidden');
    }
  });

  // 仅锁旧卡高度防页面底部闪缩，新卡以 position:relative 自然撑开，免去二次强制同步重排
  if (stage && prevH > 0) stage.style.minHeight = prevH + 'px';

  const sign = dir >= 0 ? 1 : -1;
  prevEl.style.transformOrigin = '50% 0%';
  nextEl.style.transformOrigin = '50% 0%';

  const outDur = 110;
  const inDelay = 45;
  const inDur = 215;
  const totalDur = inDelay + inDur;

  const animOut = prevEl.animate(
    [
      { opacity: 1, transform: 'translate3d(0, 0, 0)' },
      { opacity: 0, transform: `translate3d(${-sign * 34}px, 0, 0)` },
    ],
    {
      duration: outDur,
      easing: 'cubic-bezier(0.4, 0, 1, 1)',
      fill: 'forwards',
    }
  );
  const animIn = nextEl.animate(
    [
      { opacity: 0, transform: `translate3d(${sign * 42}px, 0, 0)` },
      { opacity: 1, transform: 'translate3d(0, 0, 0)' },
    ],
    {
      delay: inDelay,
      duration: inDur,
      easing: 'cubic-bezier(0.16, 1, 0.3, 1)',
      fill: 'backwards',
    }
  );

  _activeStepAnimOut = animOut;
  _activeStepAnimIn = animIn;

  const finish = () => {
    if (_activeStepSeq !== seq) return;
    clearTimeout(_stepFallbackTimer);
    _stepFallbackTimer = 0;
    _activeStepAnimOut = null;
    _activeStepAnimIn = null;
    try { animOut.cancel(); } catch (_) {}
    prevEl.classList.remove('is-leaving', 'is-animating');
    prevEl.classList.add('hidden');
    prevEl.style.transformOrigin = '';
    nextEl.classList.remove('is-entering', 'is-animating');
    nextEl.style.transformOrigin = '';
    if (stage) stage.style.minHeight = '';
    scheduleViewSvgLayout(nextView);
    if (typeof onAfter === 'function') onAfter();
  };
  animOut.onfinish = () => { if (_activeStepAnimOut === animOut) _activeStepAnimOut = null; };
  animOut.oncancel = () => { if (_activeStepAnimOut === animOut) _activeStepAnimOut = null; };
  animIn.onfinish = finish;
  animIn.oncancel = () => { if (_activeStepAnimIn === animIn) _activeStepAnimIn = null; };
  _stepFallbackTimer = setTimeout(finish, totalDur + 120);
}

function setView(view, opts = null) {
  if (!OVERVIEW?.is_host && view !== 'overview') view = 'overview';
  cancelActiveModeFlip();
  cancelActiveViewTransition();
  const prevView = CURRENT_VIEW;
  const changed = view !== prevView;
  const reduceMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const animate = Boolean(opts && opts.animate && changed && !reduceMotion && !IS_MIRROR_MODE);
  const onAfter = typeof opts?.onAfter === 'function' ? opts.onAfter : null;
  if (animate) {
    const dir = (VIEW_ORDER[view] ?? 1) >= (VIEW_ORDER[prevView] ?? 1) ? 1 : -1;
    playPageTurnTransition(prevView, view, dir, onAfter);
  } else {
    applyViewDOM(view, {
      instantBg: !changed || reduceMotion || IS_MIRROR_MODE,
      syncSvg: false,
    });
    if (onAfter) onAfter();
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

