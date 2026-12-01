'use strict';
/* 流水线控制按钮、批次切换、交互式聚光灯引导与 VLM 配置弹窗（从 ingest_drop.js 拆分） */
/* ==================== 识别流水线控制 / 批次切换 / 新手引导 / VLM 配置弹窗 ==================== */
async function triggerRecognize() {
  $('btnStartRecognize').disabled = true;
  try {
    await api('/api/pipeline/run', { method: 'POST', body: '{}' });
    ARCH_COLLAPSED = false;
    setView('overview');
    await refreshOverview();
  } catch (err) {
    setView('overview');
    await refreshOverview();
    alert('无法启动识别：\n' + err.message);
  }
}
$('btnStartRecognize').onclick = triggerRecognize;
$('btnStopRecognize').onclick = async () => {
  if (!confirm('确认停止当前自动识别？（已完成页会保留，下次可断点续跑）')) return;
  $('btnStopRecognize').disabled = true;
  try {
    const res = await api('/api/pipeline/stop', { method: 'POST', body: '{}' });
    showBanner('gui', res.message || '已停止识别');
    await refreshOverview();
  } catch (err) { alert(err.message); }
  finally { $('btnStopRecognize').disabled = false; }
};
$('btnRetryFailed').onclick = async () => {
  const pf = Number(((OVERVIEW?.recognition_summary?.stats) || {}).page_failures || 0);
  const tip = pf > 0
    ? `将仅补跑失败的 ${pf} 页（已成功的页面与已转录题块自动复用，不重复扣费），是否继续？`
    : '仅补跑失败或未转录的题块？（已成功项不重复扣费）';
  if (!confirm(tip)) return;
  $('btnRetryFailed').disabled = true;
  try {
    await api('/api/pipeline/retry-failed', { method: 'POST', body: '{}' });
    ARCH_COLLAPSED = false;
    await refreshOverview();
  } catch (err) { alert('补跑失败：' + err.message); }
  finally { $('btnRetryFailed').disabled = false; }
};

$('batchSelect').onchange = async () => {
  if (!$('batchSelect').value) return;
  try {
    await api('/api/batch/select', { method: 'POST', body: JSON.stringify({ batch_id: $('batchSelect').value }) });
    await refreshOverview();
  } catch (err) { alert(err.message); }
};

$('btnCopyLan').onclick = async () => {
  const txt = $('lanUrlText').textContent;
  try { await navigator.clipboard.writeText(txt); showBanner('gui', '已复制：' + txt); }
  catch (_) { prompt('请复制局域网网址：', txt); }
};

// 统一交互式聚光灯引导（纯手动触发，点顶栏「引导」按钮才启动，绝不自动弹出）
function buildWorkbenchTourSteps() {
  if (!OVERVIEW?.is_host) {
    return [
      {
        selector: '#btnUser',
        title: '自动称呼与手动改名',
        desc: `网络访问已自动分配默认称呼（当前为 <b>${esc(getUserName())}</b>），用于区分多人审阅记录；点这里可随时改成自己的名字。`,
      },
      {
        selector: '#task_review',
        fallbackSelector: '#batchCard',
        title: '进入人工审阅',
        desc: '点击审阅任务即可自动领取下一张未被他人占用的试卷，审完按 <kbd>D</kbd> 自动保存并切下一张。',
        onEnter: () => setView('overview'),
      },
      {
        selector: '#btnOpenGuide',
        title: '随时重看操作引导',
        desc: '引导永远不会自动弹出打扰你；任何时候想回顾操作流程，点这里即可重新打开。',
      },
    ];
  }

  return [
    {
      selector: '#workModePill',
      title: '切换「改试卷」与「模型迭代」',
      desc: '<b>改试卷（暖色）</b>：零拷贝读原图、不改训练集，适合日常快速批改导分。<br><b>模型迭代（冷色）</b>：自动归档到训练集并开放环境体检、学科归类与模型训练页。',
      tryLabel: '切换模式看看',
      onTry: () => {
        const next = WORK_MODE === 'iteration' ? 'grading' : 'iteration';
        const btn = document.querySelector(`#workModePill [data-work-mode="${next}"]`);
        if (btn) btn.click();
      },
    },
    {
      selector: '#dropZonePaper',
      title: '拖入试卷文件夹或单张照片',
      desc: '直接把整包试卷文件夹拖进来（也可点选或贴路径）：每张照片会生成独立胶囊，<b>点击胶囊可用系统默认软件看原图</b>；改卷模式保持原名，迭代模式自动预映射归档名。',
      onEnter: () => setView('ingest'),
      delay: 140,
    },
    {
      selector: '#btnSubjectEntry',
      fallbackSelector: '#iterIngestMeta',
      when: () => WORK_MODE === 'iteration',
      title: '学科归类与滑动分科器（迭代专属）',
      desc: '默认全部归为物理，零负担；点开这里选择任意学科，会弹出类似涂黑集的<b>滑动分科器</b>，按 <kbd>Space</kbd> 开关画刷、滑过试卷即可批量打上学科标签。',
      onEnter: () => setView('ingest'),
      tryLabel: '展开学科看看',
      onTry: () => { $('btnSubjectEntry')?.click(); },
      delay: 140,
    },
    {
      selector: '#dropZoneAnswer',
      title: '标准答案流式整理 & 防误覆盖锁',
      desc: '拖入答案图片/PDF 或直接贴文本，系统会实时流式生成标准答案 JSON 并显示 <b>tok/s</b>。录入后会自动上锁防误覆盖，更换新卷前点「移除答案」即可。',
      onEnter: () => setView('ingest'),
      delay: 100,
    },
    {
      selector: '#batchCard',
      fallbackSelector: '#tabOverview',
      title: '实时流水线总览与一键跑批',
      desc: '导入后自动进入总览页：可视化展示纠偏 → 版面 → 本地选择题 → 大题转录实时进度，点启动即可全自动跑批。',
      onEnter: () => setView('overview'),
      delay: 140,
    },
    {
      selector: '#task_review',
      fallbackSelector: '#overviewTasks',
      title: '进入人工复审与成绩导出',
      desc: '识别完成后点这里进入审阅页（支持局域网多人同步审阅），核对完一键导出成绩单 CSV。',
      onEnter: () => setView('overview'),
      delay: 100,
    },
    {
      selector: '#btnLanShare',
      fallbackSelector: '#btnUser',
      title: '协作、AI 帮手、API 与称呼',
      desc: '顶栏可一键复制局域网协作链接（来访设备自动编为 <b>客机1/2/3</b>，本机默认 <b>主机</b>），也可随时呼出 AI 帮手或调整大模型 API。',
    },
  ];
}

function startWorkbenchTour() {
  if (!window.AppTour) return;
  const originView = CURRENT_VIEW;
  const accent = WORK_MODE === 'iteration' ? '#2563EB' : '#D97706';
  window.AppTour.start(buildWorkbenchTourSteps(), {
    theme: 'light',
    accent,
    onFinish: () => {
      if (originView && originView !== CURRENT_VIEW) setView(originView);
    },
  });
}

$('btnOpenGuide').onclick = () => startWorkbenchTour();

// 大模型 API 配置弹窗
let VLM_PRESETS_MAP = {};
async function loadVlmPricePreview() {
  const model = $('vlmModel').value.trim();
  const provider = $('vlmProvider').value;
  const el = $('vlmPriceText');
  if (!model) { el.textContent = '填入模型名称后自动匹配官网单价'; return; }
  try {
    const res = await api(`/api/pricing?model=${encodeURIComponent(model)}&provider=${encodeURIComponent(provider)}`);
    const p = res.price;
    if (p) {
      const src = p.source === 'official_crawl' ? '官网永久缓存' : (p.source === 'manual' ? '自定义' : '内置参考');
      const cacheBit = (p.cache_hit_per_m !== null && p.cache_hit_per_m !== undefined) ? ` · 缓存 ¥${p.cache_hit_per_m}` : '';
      el.textContent = `单价：输入 ¥${p.input_per_m} / 输出 ¥${p.output_per_m}${cacheBit}（每百万 · ${src}）`;
      $('vlmPriceIn').value = p.input_per_m;
      $('vlmPriceOut').value = p.output_per_m;
    } else {
      el.textContent = `未收录 ${model}，可点「更新官网价格」或「手动填价」`;
      $('vlmPriceIn').value = '';
      $('vlmPriceOut').value = '';
    }
  } catch (_) {
    el.textContent = '定价读取失败';
  }
}
async function openVlmDialog() {
  $('vlmStatus').textContent = '';
  $('vlmApiKey').value = '';
  $('vlmCustomPriceBox').classList.add('hidden');
  try {
    const cfg = await api('/api/vlm/config');
    VLM_PRESETS_MAP = {};
    const sel = $('vlmProvider');
    sel.innerHTML = (cfg.presets || []).map(p => {
      VLM_PRESETS_MAP[p.id] = p;
      return `<option value="${esc(p.id)}">${esc(p.label)}</option>`;
    }).join('');
    sel.value = cfg.provider || 'doubao';
    $('vlmBaseUrl').value = cfg.base_url || '';
    $('vlmModel').value = cfg.model || '';
    $('vlmNote').textContent = (VLM_PRESETS_MAP[sel.value] && VLM_PRESETS_MAP[sel.value].note) || '';
    $('vlmKeyHint').textContent = cfg.has_key ? `（已存 ${cfg.api_key_masked}）` : '（未配置）';
    $('vlmDialog').showModal();
    loadVlmPricePreview();
  } catch (err) { alert('读取 API 配置失败：' + err.message); }
}
$('btnOpenVlm').onclick = openVlmDialog;
$('btnCloseVlm').onclick = () => $('vlmDialog').close();
$('vlmProvider').onchange = () => {
  const p = VLM_PRESETS_MAP[$('vlmProvider').value] || {};
  $('vlmNote').textContent = p.note || '';
  if (p.id !== 'custom') {
    $('vlmBaseUrl').value = p.base_url || '';
    $('vlmModel').value = p.model || '';
  } else if (!$('vlmBaseUrl').value || Object.values(VLM_PRESETS_MAP).some(x => x.id !== 'custom' && x.base_url === $('vlmBaseUrl').value)) {
    $('vlmBaseUrl').value = '';
  }
  loadVlmPricePreview();
};
$('vlmModel').addEventListener('change', loadVlmPricePreview);
$('btnToggleCustomPrice').onclick = () => $('vlmCustomPriceBox').classList.toggle('hidden');
$('btnRefreshPrice').onclick = async () => {
  const btn = $('btnRefreshPrice');
  btn.disabled = true;
  $('vlmPriceText').textContent = '正在从各官网抓取最新定价...';
  try {
    const res = await api('/api/pricing/refresh', {
      method: 'POST',
      body: JSON.stringify({ model: $('vlmModel').value.trim(), provider: $('vlmProvider').value }),
    });
    $('vlmStatus').style.color = 'var(--primary)';
    $('vlmStatus').textContent = '已完成：' + (res.message || '官网定价已永久更新');
    await loadVlmPricePreview();
    await refreshOverview();
  } catch (err) {
    $('vlmStatus').style.color = 'var(--err)';
    $('vlmStatus').textContent = '抓取失败：' + err.message;
  } finally { btn.disabled = false; }
};
$('btnSaveCustomPrice').onclick = async () => {
  const model = $('vlmModel').value.trim();
  const pin = Number($('vlmPriceIn').value);
  const pout = Number($('vlmPriceOut').value);
  if (!model || isNaN(pin) || isNaN(pout) || pin < 0 || pout < 0) {
    $('vlmStatus').style.color = 'var(--err)';
    $('vlmStatus').textContent = '请填写有效的模型名称与非负单价';
    return;
  }
  try {
    const res = await api('/api/pricing/override', {
      method: 'POST',
      body: JSON.stringify({ model, input_per_m: pin, output_per_m: pout }),
    });
    $('vlmStatus').style.color = 'var(--primary)';
    $('vlmStatus').textContent = '已保存：' + (res.message || '已永久保存单价');
    $('vlmCustomPriceBox').classList.add('hidden');
    await loadVlmPricePreview();
    await refreshOverview();
  } catch (err) {
    $('vlmStatus').style.color = 'var(--err)';
    $('vlmStatus').textContent = '保存失败：' + err.message;
  }
};
$('btnTestVlm').onclick = async () => {
  $('btnTestVlm').disabled = true;
  $('vlmStatus').style.color = 'var(--muted)';
  $('vlmStatus').textContent = '正在测试视觉连通性...';
  try {
    const res = await api('/api/vlm/test', {
      method: 'POST',
      body: JSON.stringify({
        provider: $('vlmProvider').value,
        base_url: $('vlmBaseUrl').value.trim(),
        model: $('vlmModel').value.trim(),
        api_key: $('vlmApiKey').value.trim(),
      }),
    });
    $('vlmStatus').style.color = 'var(--primary)';
    $('vlmStatus').textContent = `连通成功${res.vision_verified ? '（支持看图）' : ''} · ${res.latency_ms}ms · ${res.returned_model || ''}${res.warning ? ' · ' + res.warning : ''}`;
  } catch (err) {
    $('vlmStatus').style.color = 'var(--err)';
    $('vlmStatus').textContent = '连通失败：' + err.message;
  } finally { $('btnTestVlm').disabled = false; }
};
$('btnSaveVlm').onclick = async () => {
  $('btnSaveVlm').disabled = true;
  $('vlmStatus').textContent = '';
  try {
    const res = await api('/api/vlm/config', {
      method: 'POST',
      body: JSON.stringify({
        provider: $('vlmProvider').value,
        base_url: $('vlmBaseUrl').value.trim(),
        model: $('vlmModel').value.trim(),
        api_key: $('vlmApiKey').value.trim(),
      }),
    });
    $('vlmStatus').style.color = 'var(--primary)';
    $('vlmStatus').textContent = res.message || '已保存';
    if (res.config) $('vlmKeyHint').textContent = res.config.has_key ? `（已存 ${res.config.api_key_masked}）` : '（未配置）';
    $('vlmApiKey').value = '';
    if (CHECK) renderCheck(await api('/api/check'));
  } catch (err) {
    $('vlmStatus').style.color = 'var(--err)';
    $('vlmStatus').textContent = '保存失败：' + err.message;
  } finally { $('btnSaveVlm').disabled = false; }
};
