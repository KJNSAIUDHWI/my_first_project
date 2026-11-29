/* 统一交互式聚光灯引导引擎（5 个 Web 应用共用，纯手动触发，绝不自动弹出） */
(function (global) {
  'use strict';

  const STYLE_ID = 'app-tour-shared-style';
  const ROOT_ID = 'app-tour-shared-root';

  function injectStyles() {
    if (document.getElementById(STYLE_ID)) return;
    const style = document.createElement('style');
    style.id = STYLE_ID;
    style.textContent = `
      .app-tour-root{position:fixed;inset:0;z-index:99980;pointer-events:none;font-family:"PingFang SC","Microsoft YaHei UI","Microsoft YaHei",system-ui,-apple-system,sans-serif}
      .app-tour-root.hidden{display:none}
      .app-tour-spot{
        position:fixed;pointer-events:none;border-radius:12px;
        border:2px solid var(--tour-accent,#2563EB);
        box-shadow:0 0 0 9999px rgba(15,23,42,.52), 0 0 0 4px rgba(37,99,235,.22);
        transition:left .22s cubic-bezier(.22,1,.36,1),top .22s cubic-bezier(.22,1,.36,1),width .22s cubic-bezier(.22,1,.36,1),height .22s cubic-bezier(.22,1,.36,1);
        z-index:99981;
      }
      .app-tour-root[data-theme="dark"] .app-tour-spot{
        border-color:var(--tour-accent,#38BDF8);
        box-shadow:0 0 0 9999px rgba(2,6,14,.68), 0 0 0 4px rgba(56,189,248,.24);
      }
      .app-tour-pop{
        position:fixed;z-index:99982;pointer-events:auto;
        width:min(360px, calc(100vw - 24px));
        background:#FFFFFF;color:#1E293B;
        border:1px solid rgba(15,23,42,.12);
        border-radius:14px;padding:15px 16px 13px;
        box-shadow:0 18px 44px rgba(15,23,42,.24), 0 2px 8px rgba(15,23,42,.08);
        transition:left .2s cubic-bezier(.22,1,.36,1),top .2s cubic-bezier(.22,1,.36,1),opacity .16s ease;
      }
      .app-tour-root[data-theme="dark"] .app-tour-pop{
        background:#13202E;color:#E8EDF5;
        border-color:#2D4258;
        box-shadow:0 18px 46px rgba(0,0,0,.58);
      }
      .app-tour-head{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:8px}
      .app-tour-badge{
        display:inline-flex;align-items:center;gap:6px;
        font-size:11.5px;font-weight:700;letter-spacing:.2px;
        padding:2px 9px;border-radius:999px;
        background:rgba(37,99,235,.10);color:var(--tour-accent,#1D4ED8);
      }
      .app-tour-root[data-theme="dark"] .app-tour-badge{
        background:rgba(56,189,248,.16);color:#7DD3FC;
      }
      .app-tour-dots{display:flex;gap:4px;align-items:center;margin-right:auto;margin-left:4px}
      .app-tour-dot{width:5px;height:5px;border-radius:999px;background:rgba(100,116,139,.28);transition:width .18s ease,background .18s ease}
      .app-tour-dot.active{width:14px;background:var(--tour-accent,#2563EB)}
      .app-tour-root[data-theme="dark"] .app-tour-dot{background:rgba(148,163,184,.32)}
      .app-tour-root[data-theme="dark"] .app-tour-dot.active{background:#38BDF8}
      .app-tour-title{font-size:15px;font-weight:700;line-height:1.35;margin:0 0 6px;color:inherit}
      .app-tour-desc{font-size:12.8px;line-height:1.68;color:#475569;margin:0 0 11px;word-break:break-word}
      .app-tour-desc b{color:#0F172A;font-weight:700}
      .app-tour-desc kbd{
        display:inline-block;padding:0 5px;border-radius:4px;font-size:11.5px;font-family:Consolas,monospace;
        background:#F1F5F9;border:1px solid #CBD5E1;color:#0F172A;line-height:1.55;margin:0 1px;
      }
      .app-tour-root[data-theme="dark"] .app-tour-desc{color:#B3C3D6}
      .app-tour-root[data-theme="dark"] .app-tour-desc b{color:#F1F6FC}
      .app-tour-root[data-theme="dark"] .app-tour-desc kbd{background:#1D2E40;border-color:#3A5068;color:#E8EDF5}
      .app-tour-try-row{display:none;gap:8px;margin-bottom:11px;flex-wrap:wrap}
      .app-tour-try-btn{
        display:inline-flex;align-items:center;gap:5px;cursor:pointer;
        font:600 12px/1 inherit;padding:6px 11px;border-radius:8px;
        border:1px solid rgba(37,99,235,.32);background:rgba(37,99,235,.07);color:#1D4ED8;
        transition:background .15s ease,border-color .15s ease;
      }
      .app-tour-try-btn:hover{background:rgba(37,99,235,.15);border-color:rgba(37,99,235,.55)}
      .app-tour-root[data-theme="dark"] .app-tour-try-btn{
        border-color:rgba(56,189,248,.4);background:rgba(56,189,248,.12);color:#7DD3FC;
      }
      .app-tour-foot{display:flex;align-items:center;justify-content:space-between;gap:8px;padding-top:8px;border-top:1px solid rgba(15,23,42,.08)}
      .app-tour-root[data-theme="dark"] .app-tour-foot{border-top-color:rgba(148,163,184,.16)}
      .app-tour-hint{font-size:11px;color:#94A3B8}
      .app-tour-actions{display:flex;gap:6px;align-items:center}
      .app-tour-root button.app-tour-btn{
        cursor:pointer;font:600 12px/1 inherit;padding:6px 11px;border-radius:8px;
        border:1px solid rgba(15,23,42,.16);background:#FFFFFF;color:#334155;
        transition:background .15s ease,border-color .15s ease,opacity .15s ease,filter .15s ease;
      }
      .app-tour-root button.app-tour-btn:hover:not(:disabled){background:#F8FAFC;border-color:rgba(15,23,42,.3);color:#0F172A}
      .app-tour-root button.app-tour-btn:disabled{opacity:.38;cursor:default}
      .app-tour-root button.app-tour-btn.primary{
        background:var(--tour-accent,#2563EB);border-color:var(--tour-accent,#2563EB);color:#FFFFFF;
      }
      .app-tour-root button.app-tour-btn.primary:hover:not(:disabled){
        background:var(--tour-accent,#2563EB);border-color:var(--tour-accent,#2563EB);color:#FFFFFF;
        filter:brightness(1.08);
      }
      .app-tour-root button.app-tour-btn.ghost{border-color:transparent;background:transparent;color:#64748B;padding:4px 8px}
      .app-tour-root button.app-tour-btn.ghost:hover:not(:disabled){background:rgba(100,116,139,.12);border-color:transparent;color:#1E293B}
      .app-tour-root[data-theme="dark"] button.app-tour-btn{
        background:#1A2B3D;border-color:#354C63;color:#D8E6F3;
      }
      .app-tour-root[data-theme="dark"] button.app-tour-btn:hover:not(:disabled){background:#22384F;border-color:#4A6682;color:#F8FAFC}
      .app-tour-root[data-theme="dark"] button.app-tour-btn.primary{background:#0284C7;border-color:#0284C7;color:#FFFFFF}
      .app-tour-root[data-theme="dark"] button.app-tour-btn.primary:hover:not(:disabled){background:#0369A1;border-color:#0369A1;color:#FFFFFF;filter:none}
      .app-tour-root[data-theme="dark"] button.app-tour-btn.ghost{background:transparent;border-color:transparent;color:#94A3B8}
      .app-tour-root[data-theme="dark"] button.app-tour-btn.ghost:hover:not(:disabled){background:rgba(148,163,184,.14);border-color:transparent;color:#F1F5F9}
    `;
    document.head.appendChild(style);
  }

  function ensureDom() {
    injectStyles();
    let root = document.getElementById(ROOT_ID);
    if (root) return root;
    root = document.createElement('div');
    root.id = ROOT_ID;
    root.className = 'app-tour-root hidden';
    root.setAttribute('role', 'dialog');
    root.setAttribute('aria-modal', 'false');
    root.setAttribute('aria-label', '操作引导');
    root.innerHTML = `
      <div class="app-tour-spot" id="appTourSpot"></div>
      <div class="app-tour-pop" id="appTourPop">
        <div class="app-tour-head">
          <span class="app-tour-badge" id="appTourBadge">1 / 1</span>
          <div class="app-tour-dots" id="appTourDots"></div>
          <button type="button" class="app-tour-btn ghost" id="appTourClose">关闭</button>
        </div>
        <h4 class="app-tour-title" id="appTourTitle"></h4>
        <div class="app-tour-desc" id="appTourDesc"></div>
        <div class="app-tour-try-row" id="appTourTryRow"></div>
        <div class="app-tour-foot">
          <span class="app-tour-hint">← / → 切步 · Esc 关闭</span>
          <div class="app-tour-actions">
            <button type="button" class="app-tour-btn" id="appTourPrev">上一步</button>
            <button type="button" class="app-tour-btn primary" id="appTourNext">下一步</button>
          </div>
        </div>
      </div>
    `;
    document.body.appendChild(root);

    root.querySelector('#appTourClose').addEventListener('click', () => AppTour.stop());
    root.querySelector('#appTourPrev').addEventListener('click', () => AppTour.prev());
    root.querySelector('#appTourNext').addEventListener('click', () => AppTour.next());
    return root;
  }

  let _steps = [];
  let _idx = -1;
  let _opts = {};
  let _repositionTimer = null;

  function resolveElement(target) {
    if (!target) return null;
    if (typeof target === 'function') {
      try { return target() || null; } catch (_) { return null; }
    }
    if (typeof target === 'string') {
      return document.querySelector(target);
    }
    return target instanceof Element ? target : null;
  }

  function isVisible(el) {
    if (!el || !el.isConnected) return false;
    const cs = getComputedStyle(el);
    if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity) === 0) return false;
    const r = el.getBoundingClientRect();
    return r.width > 1 && r.height > 1;
  }

  function pickTarget(step) {
    let el = resolveElement(step.selector);
    if (!isVisible(el) && step.fallbackSelector) {
      el = resolveElement(step.fallbackSelector);
    }
    return isVisible(el) ? el : null;
  }

  function positionNow() {
    if (_idx < 0 || _idx >= _steps.length) return;
    const root = document.getElementById(ROOT_ID);
    if (!root || root.classList.contains('hidden')) return;
    const spot = root.querySelector('#appTourSpot');
    const pop = root.querySelector('#appTourPop');
    const step = _steps[_idx];
    const el = pickTarget(step);
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const pw = pop.offsetWidth || 350;
    const ph = pop.offsetHeight || 195;

    if (!el) {
      spot.style.display = 'none';
      pop.style.left = Math.round(Math.max(12, (vw - pw) / 2)) + 'px';
      pop.style.top = Math.round(Math.max(18, (vh - ph) / 2)) + 'px';
      return;
    }

    const r = el.getBoundingClientRect();
    const pad = typeof step.padding === 'number' ? step.padding : 6;
    const sl = Math.max(4, r.left - pad);
    const st = Math.max(4, r.top - pad);
    const sw = Math.min(vw - sl - 4, Math.max(24, r.width + pad * 2));
    const sh = Math.min(vh - st - 4, Math.max(24, r.height + pad * 2));

    spot.style.display = 'block';
    spot.style.left = Math.round(sl) + 'px';
    spot.style.top = Math.round(st) + 'px';
    spot.style.width = Math.round(sw) + 'px';
    spot.style.height = Math.round(sh) + 'px';

    const gap = 14;
    let pl, pt;
    if (st + sh + gap + ph <= vh - 12) {
      pt = st + sh + gap;
      pl = Math.max(12, Math.min(vw - pw - 12, sl + sw / 2 - pw / 2));
    } else if (st - gap - ph >= 12) {
      pt = st - gap - ph;
      pl = Math.max(12, Math.min(vw - pw - 12, sl + sw / 2 - pw / 2));
    } else if (sl + sw + gap + pw <= vw - 12) {
      pl = sl + sw + gap;
      pt = Math.max(12, Math.min(vh - ph - 12, st + Math.min(24, sh / 3)));
    } else if (sl - gap - pw >= 12) {
      pl = sl - gap - pw;
      pt = Math.max(12, Math.min(vh - ph - 12, st + Math.min(24, sh / 3)));
    } else {
      pl = Math.max(12, Math.min(vw - pw - 12, (vw - pw) / 2));
      pt = Math.max(12, Math.min(vh - ph - 12, vh - ph - 20));
    }
    pop.style.left = Math.round(pl) + 'px';
    pop.style.top = Math.round(pt) + 'px';
  }

  function scheduleReposition(delay) {
    if (_repositionTimer) clearTimeout(_repositionTimer);
    _repositionTimer = setTimeout(() => {
      _repositionTimer = null;
      positionNow();
    }, delay || 0);
  }

  function showStep(nextIdx) {
    if (nextIdx < 0 || nextIdx >= _steps.length) {
      AppTour.stop();
      return;
    }
    const prevStep = _idx >= 0 ? _steps[_idx] : null;
    if (prevStep && typeof prevStep.onLeave === 'function') {
      try { prevStep.onLeave(); } catch (_) {}
    }

    _idx = nextIdx;
    const step = _steps[_idx];
    const root = ensureDom();
    root.classList.remove('hidden');

    let enterRet = null;
    if (typeof step.onEnter === 'function') {
      try { enterRet = step.onEnter(); } catch (_) {}
    }

    root.querySelector('#appTourBadge').textContent = `步骤 ${_idx + 1} / ${_steps.length}`;
    root.querySelector('#appTourTitle').textContent = step.title || '';
    root.querySelector('#appTourDesc').innerHTML = step.desc || '';

    const dots = root.querySelector('#appTourDots');
    dots.innerHTML = '';
    for (let i = 0; i < _steps.length; i++) {
      const d = document.createElement('span');
      d.className = 'app-tour-dot' + (i === _idx ? ' active' : '');
      dots.appendChild(d);
    }

    const tryRow = root.querySelector('#appTourTryRow');
    tryRow.innerHTML = '';
    if (step.tryLabel && typeof step.onTry === 'function') {
      tryRow.style.display = 'flex';
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'app-tour-try-btn';
      btn.textContent = step.tryLabel;
      btn.addEventListener('click', () => {
        try {
          const r = step.onTry();
          if (r && typeof r.then === 'function') r.then(() => scheduleReposition(120));
          else scheduleReposition(180);
        } catch (_) {}
      });
      tryRow.appendChild(btn);
    } else {
      tryRow.style.display = 'none';
    }

    root.querySelector('#appTourPrev').disabled = _idx === 0;
    root.querySelector('#appTourNext').textContent = _idx === _steps.length - 1 ? '完成引导' : '下一步';

    const align = () => {
      const el = pickTarget(step);
      if (el) {
        const r = el.getBoundingClientRect();
        const outOfView = r.top < 0 || r.bottom > window.innerHeight || r.left < 0 || r.right > window.innerWidth;
        if (outOfView && typeof el.scrollIntoView === 'function') {
          try { el.scrollIntoView({ behavior: 'smooth', block: 'center', inline: 'nearest' }); } catch (_) {}
          positionNow();
          scheduleReposition(260);
          return;
        }
      }
      positionNow();
      scheduleReposition(180);
    };

    if (enterRet && typeof enterRet.then === 'function') {
      enterRet.then(() => setTimeout(align, 40)).catch(() => setTimeout(align, 40));
    } else {
      setTimeout(align, step.delay || 45);
    }
  }

  function onKeyDown(ev) {
    if (_idx < 0) return;
    if (ev.key === 'Escape') {
      ev.preventDefault();
      ev.stopPropagation();
      AppTour.stop();
    } else if (ev.key === 'ArrowRight') {
      ev.preventDefault();
      ev.stopPropagation();
      AppTour.next();
    } else if (ev.key === 'ArrowLeft') {
      ev.preventDefault();
      ev.stopPropagation();
      AppTour.prev();
    }
  }

  function onViewportChange() {
    if (_idx >= 0) positionNow();
  }

  window.addEventListener('keydown', onKeyDown, true);
  window.addEventListener('resize', onViewportChange);
  window.addEventListener('scroll', onViewportChange, true);

  const AppTour = {
    start(steps, options) {
      if (!Array.isArray(steps) || !steps.length) return false;
      const filtered = steps.filter((s) => !s || typeof s.when !== 'function' || !!s.when());
      if (!filtered.length) return false;
      if (_idx >= 0) this.stop();
      _opts = options || {};
      _steps = filtered;
      const root = ensureDom();
      root.dataset.theme = _opts.theme === 'dark' ? 'dark' : 'light';
      if (_opts.accent) root.style.setProperty('--tour-accent', _opts.accent);
      else root.style.removeProperty('--tour-accent');
      showStep(0);
      return true;
    },
    next() {
      if (_idx < 0) return;
      showStep(_idx + 1);
    },
    prev() {
      if (_idx <= 0) return;
      showStep(_idx - 1);
    },
    stop() {
      if (_repositionTimer) {
        clearTimeout(_repositionTimer);
        _repositionTimer = null;
      }
      if (_idx >= 0 && _steps[_idx] && typeof _steps[_idx].onLeave === 'function') {
        try { _steps[_idx].onLeave(); } catch (_) {}
      }
      const onFinish = _opts && typeof _opts.onFinish === 'function' ? _opts.onFinish : null;
      _idx = -1;
      _steps = [];
      _opts = {};
      const root = document.getElementById(ROOT_ID);
      if (root) root.classList.add('hidden');
      if (onFinish) {
        try { onFinish(); } catch (_) {}
      }
    },
    reposition() {
      positionNow();
    },
    isActive() {
      return _idx >= 0;
    },
    stepIndex() {
      return _idx;
    },
    stepCount() {
      return _steps.length;
    },
  };

  global.AppTour = AppTour;
})(window);
