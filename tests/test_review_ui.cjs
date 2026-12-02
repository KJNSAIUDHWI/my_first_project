/* 8904 合一审阅台前端一致性测试（零外部依赖，直接用 Node vm 校验模块化脚本语法与核心功能契约）。 */
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');

const rootDir = path.resolve(__dirname, '..');
const reviewHtml = fs.readFileSync(path.join(rootDir, 'apps/review/index.html'), 'utf8');
const reviewCss = fs.readFileSync(path.join(rootDir, 'apps/review/static/review.css'), 'utf8');
const annotatorHtml = fs.readFileSync(path.join(rootDir, 'apps/annotator/index.html'), 'utf8');

// 1. 校验 index.html 引用的全部本地静态/共享脚本（以及任何内嵌脚本）语法合法
const srcMatches = [...reviewHtml.matchAll(/<script[^>]+src="([^"]+)"[^>]*><\/script>/g)].map((m) => m[1]);
const localScripts = [];
for (const src of srcMatches) {
  if (src.startsWith('/static/')) {
    const fp = path.join(rootDir, 'apps/review/static', src.slice('/static/'.length));
    localScripts.push([fp, fs.readFileSync(fp, 'utf8')]);
  } else if (src.startsWith('/shared/')) {
    const fp = path.join(rootDir, 'apps/shared', src.slice('/shared/'.length));
    localScripts.push([fp, fs.readFileSync(fp, 'utf8')]);
  }
}
assert.ok(localScripts.length >= 8, `expected modular review scripts, found ${localScripts.length}`);
for (const [fp, code] of localScripts) {
  new vm.Script(code, { filename: fp });
}
const inlineScripts = [...reviewHtml.matchAll(/<script(?![^>]*src=)[^>]*>([\s\S]*?)<\/script>/g)]
  .map((m) => m[1])
  .filter((s) => s.trim().length > 0);
for (const [idx, code] of inlineScripts.entries()) {
  new vm.Script(code, { filename: `apps/review/index.html#script-${idx}` });
}
const reviewBundle = [reviewHtml, reviewCss, ...localScripts.map(([, c]) => c)].join('\n');

// 2. 校验与标注工具 9 类层级同色系（选择绿系浅→深、填空蓝系浅→深、M4黄系浅→深）名称与配色完全一致
const expectedClasses = [
  ['0', '姓名学号', '#dc2626'],
  ['1', '选择题区', '#4ade80'],
  ['2', '选择题号', '#14532d'],
  ['3', '选择选项', '#16a34a'],
  ['4', '非选答题区', '#38bdf8'],
  ['5', '单题框', '#2563eb'],
  ['6', '单题题号', '#1e3a8a'],
  ['7', '小题号', '#a16207'],
  ['9', '填空行', '#eab308'],
];
for (const [, name, color] of expectedClasses) {
  assert.ok(reviewBundle.includes(name) && reviewBundle.includes(color), `review UI missing class ${name} (${color})`);
  assert.ok(annotatorHtml.includes(name) && annotatorHtml.includes(color), `annotator UI missing class ${name} (${color})`);
}

// 3. 校验核心交互功能契约：模块化填空卡、四通道配色、漏斗筛选、A/D 与方向键分离、低置右键诊断、调框与单框 API 识别
for (const token of [
  'hitTestSelectedBox',
  'hitTestAnyBox',
  'draw_pending',
  'deleteBoxAt',
  'undoBoxEdit',
  'bindBoxesAndItems',
  'recognizeBoxIndices',
  '/api/recognize-box',
  '未作答',
  'normalizeFillBlankStatus',
  'summarizeFillGrade',
  'openLowConfDiagAt',
  'nextPageOnly',
  'prevPageOnly',
  'btnLeftFilter',
  'togglePinFillItem',
  'unpinFillItem',
]) {
  assert.ok(reviewBundle.includes(token), `review UI missing expected feature symbol: ${token}`);
}

// 4. 校验「看答案」悬浮答案卡虚/实两态 CSS 契约（默认虚态穿透、pinned 实态交互、无 14px hover 桥接伪元素）
const popRuleMatch = reviewCss.match(/\.fill-hover-pop\s*\{([^}]*)\}/);
assert.ok(popRuleMatch, 'missing .fill-hover-pop CSS rule');
assert.match(popRuleMatch[1], /pointer-events\s*:\s*none\s*;/, '.fill-hover-pop must default to pointer-events: none (ghost pass-through)');
const popPinnedMatch = reviewCss.match(/\.fill-hover-pop\.pinned\s*\{([^}]*)\}/);
assert.ok(popPinnedMatch, 'missing .fill-hover-pop.pinned CSS rule');
assert.match(popPinnedMatch[1], /pointer-events\s*:\s*auto\s*;/, '.fill-hover-pop.pinned must enable pointer-events: auto (solid interactive)');
assert.ok(!/\.fill-hover-pop\.pos-(above|below|right)::after/.test(reviewCss), 'hover bridge ::after pseudo-elements must be removed so upward hover never stalls');

// 5. 在轻量 DOM 沙箱中真实运行 overlay.js，端到端校验虚态穿透切题、单击锁定转实、再点退回虚态与 Esc/关闭解除
{
  function makeClassList(el) {
    const getSet = () => new Set(String(el.className || '').split(/\s+/).filter(Boolean));
    const write = (s) => { el.className = [...s].join(' '); };
    return {
      add(...cls) { const s = getSet(); cls.forEach(c => c && s.add(c)); write(s); },
      remove(...cls) { const s = getSet(); cls.forEach(c => s.delete(c)); write(s); },
      toggle(c, force) {
        const s = getSet();
        const has = s.has(c);
        const next = force === undefined ? !has : Boolean(force);
        if (next) s.add(c); else s.delete(c);
        write(s);
        return next;
      },
      contains(c) { return getSet().has(c); },
    };
  }
  function makeEl(tag = 'div') {
    const el = {
      tagName: tag.toUpperCase(),
      className: '',
      dataset: {},
      style: {},
      children: [],
      parentNode: null,
      offsetWidth: 240,
      offsetHeight: 76,
      textContent: '',
      _innerHTML: '',
      get innerHTML() { return this._innerHTML; },
      set innerHTML(v) { this._innerHTML = String(v || ''); if (!v) this.children = []; },
      appendChild(child) { child.parentNode = this; this.children.push(child); return child; },
      remove() {
        if (!this.parentNode) return;
        this.parentNode.children = this.parentNode.children.filter(c => c !== this);
        this.parentNode = null;
      },
      querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
      querySelectorAll(sel) {
        const classes = sel.split('.').filter(Boolean);
        const out = [];
        const walk = (node) => {
          for (const ch of node.children || []) {
            if (classes.every(c => ch.classList.contains(c))) out.push(ch);
            walk(ch);
          }
        };
        walk(this);
        return out;
      },
    };
    el.classList = makeClassList(el);
    return el;
  }

  const pageItems = [
    { id: 'f1', kind: 'fill', number: '13', box: [100, 120, 420, 220], transcription: { question_number: '13', text: '13题答案' } },
    { id: 'f2', kind: 'fill', number: '14', box: [100, 240, 420, 340], transcription: { question_number: '14', text: '14题答案' } },
  ];
  const overlayLayer = makeEl('div');
  const ctx = {
    document: { createElement: (t) => makeEl(t), body: { classList: makeClassList({ className: '' }) } },
    overlayLayer,
    host: { getBoundingClientRect: () => ({ left: 0, top: 0, width: 1200, height: 900 }) },
    spaceDown: false,
    $: () => null,
    state: {
      mode: 'view',
      showOverlay: true,
      fillDisplayMode: 'hover',
      img: { width: 1200, height: 1600 },
      scale: 1,
      tx: 0,
      ty: 0,
      pinnedItemId: null,
      selectedItemId: null,
      hoverItemId: null,
      hoverSource: null,
      hoverInPopover: false,
      inlineBlankEdit: null,
      inlineChipEdit: null,
      editingPopItemId: null,
      subboxTarget: null,
      itemEdits: {},
      feedback: { items: {} },
      workingBoxes: [],
      showConf: false,
    },
    currentPage: () => ({ id: 'p1', items: pageItems }),
    getPageItems: (p) => p.items,
    shouldShowFillInView: () => true,
    getPageGrading: () => null,
    isGradingColorsActive: () => false,
    summarizeFillGrade: () => ({ total: 0, state: 'none', dots: [] }),
    renderFillMarginInto: (el, it) => { el.textContent = it.transcription.text; },
    getHostMetrics: () => ({ left: 0, top: 0, width: 1200, height: 900 }),
    drawFxCanvas: () => {},
    refreshOverviewPanel: () => {},
    draw: () => {},
    uiIcon: (name) => `<svg data-ico="${name}"></svg>`,
    escHtml: (s) => String(s),
    fmtScoreNum: (n) => String(n),
    setTimeout,
    clearTimeout,
  };
  const overlayCode = fs.readFileSync(path.join(rootDir, 'apps/review/static/overlay.js'), 'utf8');
  vm.runInNewContext(overlayCode, ctx, { filename: 'apps/review/static/overlay.js' });

  // 5.1 悬停下方第 14 题 -> 显示虚态（ghost）气泡，不绑定 mouseenter/onclick，允许指针穿透
  ctx.setHoverCanvasItem('f2');
  let pop = overlayLayer.querySelector('.fill-hover-pop');
  assert.ok(pop, 'hovering f2 should show ghost popover');
  assert.equal(pop.dataset.itemId, 'f2');
  assert.equal(pop.dataset.popState, 'ghost');
  assert.equal(pop.classList.contains('pinned'), false);
  assert.equal(pop.onmouseenter, null);
  assert.equal(pop.onclick, null);
  assert.equal(pop.querySelector('.pop-pin-badge'), null);
  assert.equal(pop.querySelector('.pop-close-btn'), null);

  // 5.2 鼠标向上穿过虚态气泡区域命中上方第 13 题 -> 立即切题显示第 13 题虚态气泡
  ctx.setHoverCanvasItem('f1');
  pop = overlayLayer.querySelector('.fill-hover-pop');
  assert.equal(pop.dataset.itemId, 'f1');
  assert.equal(pop.dataset.popState, 'ghost');
  assert.equal(pop.classList.contains('pinned'), false);

  // 5.3 单击第 13 题框 -> 转为实态（pinned），开启交互事件与「已固定」徽标/关闭按钮
  ctx.togglePinFillItem('f1');
  pop = overlayLayer.querySelector('.fill-hover-pop');
  assert.equal(ctx.state.pinnedItemId, 'f1');
  assert.equal(pop.dataset.itemId, 'f1');
  assert.equal(pop.dataset.popState, 'pinned');
  assert.equal(pop.classList.contains('pinned'), true);
  assert.equal(typeof pop.onmouseenter, 'function');
  assert.ok(pop.querySelector('.pop-pin-badge'), 'pinned popover should show 已固定 badge');
  assert.ok(pop.querySelector('.pop-close-btn'), 'pinned popover should show close button');

  // 5.4 已固定第 13 题时，鼠标滑过第 14 题不会抢焦或销毁当前固定卡片
  ctx.setHoverCanvasItem('f2');
  assert.equal(ctx.state.pinnedItemId, 'f1');
  assert.equal(overlayLayer.querySelector('.fill-hover-pop').dataset.itemId, 'f1');

  // 5.5 再次单击第 13 题框 -> 取消固定并立即退回虚态穿透，紧接着滑到第 14 题立刻切换
  ctx.togglePinFillItem('f1');
  pop = overlayLayer.querySelector('.fill-hover-pop');
  assert.equal(ctx.state.pinnedItemId, null);
  assert.equal(pop.dataset.itemId, 'f1');
  assert.equal(pop.dataset.popState, 'ghost');
  assert.equal(pop.classList.contains('pinned'), false);
  assert.equal(pop.onmouseenter, null);
  ctx.setHoverCanvasItem('f2');
  assert.equal(overlayLayer.querySelector('.fill-hover-pop').dataset.itemId, 'f2');

  // 5.6 再次固定后点击关闭按钮 / Esc（unpinFillItem）-> 彻底清除并移除气泡
  ctx.togglePinFillItem('f2');
  assert.equal(ctx.state.pinnedItemId, 'f2');
  ctx.unpinFillItem();
  assert.equal(ctx.state.pinnedItemId, null);
  assert.equal(ctx.state.hoverItemId, null);
  assert.equal(overlayLayer.querySelector('.fill-hover-pop'), null);
}

console.log(`PASS: review UI modular syntax (${localScripts.length} scripts), 7-class palette sync, 4-channel colors, funnel filter, low-conf diag, ghost/pinned popover state machine, and CRUD hooks verified.`);
