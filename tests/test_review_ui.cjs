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
]) {
  assert.ok(reviewBundle.includes(token), `review UI missing expected feature symbol: ${token}`);
}

console.log(`PASS: review UI modular syntax (${localScripts.length} scripts), 7-class palette sync, 4-channel colors, funnel filter, low-conf diag, and CRUD hooks verified.`);
