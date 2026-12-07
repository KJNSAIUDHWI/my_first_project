/* 自动改卷 · 《一张答题卡的旅程》交互式下拉原理演示脚本 */
(function () {
  "use strict";

  const DATA = window.__JOURNEY_DATA__;
  if (!DATA || !DATA.page) return;

  const P = DATA.page;
  const GRIDS = DATA.grids || [];
  const BENCH = DATA.benchmark || { pages: 10, seconds: 36.768, requests: 14, cost: 0.044868, m1: 1.21, m2: 0.82, m3: 4.37 };
  const ASSET_BASE = typeof window.__DEMO_ASSET_BASE__ === "string" && window.__DEMO_ASSET_BASE__
    ? window.__DEMO_ASSET_BASE__
    : "../宣传视频/public/";

  const COLORS = {
    ink: "#22362f",
    blue: "#2f75a3",
    orange: "#c26d35",
    sage: "#587863"
  };

  const CLS_NAMES = {
    0: "身份信息区（本地保留）",
    1: "选择题大区",
    2: "选择题题号",
    3: "选择题选项行",
    4: "填空 / 实验大区",
    5: "手写大题块",
    6: "大题题号"
  };

  function assetUrl(rel) {
    const clean = String(rel || "").replace(/^\/+/, "");
    return ASSET_BASE + clean;
  }

  function esc(s) {
    return String(s || "").replace(/[&<>"']/g, c => ({
      "&": "&amp;",
      "<": "&lt;",
      ">": "&gt;",
      "\"": "&quot;",
      "'": "&#39;"
    }[c]));
  }

  function prettyFormula(raw) {
    let s = String(raw || "").trim();
    if (!s) return "（空）";
    s = s.replace(/\$/g, "");
    s = s.replace(/\\frac\{([^}]+)\}\{([^}]+)\}/g, "$1 / $2");
    s = s.replace(/\\times/g, "×");
    s = s.replace(/\\angle/g, "∠");
    s = s.replace(/\\,/g, " ");
    s = s.replace(/\^\{([^}]+)\}/g, "^$1");
    s = s.replace(/_\{([^}]+)\}/g, "$1");
    return s;
  }

  // ==================== 1. 填充静态素材路径 ====================
  document.querySelectorAll("[data-asset]").forEach(el => {
    el.setAttribute("src", assetUrl(el.dataset.asset));
  });

  // ==================== 2. 相机舞台 & SVG 标框引擎 ====================
  const viewportEl = document.getElementById("cameraViewport");
  const worldEl = document.getElementById("cameraWorld");
  const svgEl = document.getElementById("cameraSvg");
  const cnnOverlayEl = document.getElementById("cnnOverlay");
  const stageBadgeEl = document.getElementById("stageBadgeText");
  const inspectorTitleEl = document.getElementById("inspectorTitle");
  const inspectorSubEl = document.getElementById("inspectorSub");
  const inspectorCropEl = document.getElementById("inspectorCrop");

  const choices = P.items.filter(it => it.kind === "choice").sort((a, b) => (a.number || 0) - (b.number || 0));
  const fills = P.items.filter(it => it.kind === "fill").sort((a, b) => (a.number || 0) - (b.number || 0));

  const layers = { m1: true, m2: false, m3: false };
  let activeStep = "step-full";
  let cameraTarget = { zoom: 1, cx: P.width / 2, cy: P.height / 2 };
  let highlightBoxKey = "";
  let selectedItemId = "";

  const STEP_CONFIG = {
    "step-full": {
      label: "全景 · 真实物理答题卡（脱敏副本）",
      camera: { zoom: 1, cx: 1504, cy: 1031 },
      layers: { m1: false, m2: false, m3: false },
      cnn: false,
      title: "示例卷 A（3008 × 2063 px）",
      sub: "顶部姓名、学校、考号与条形码已脱敏遮盖；上方图层按钮可随时自由开关查看检测框。",
      crop: ""
    },
    "step-m1": {
      label: "M1 · 整页版面分区（YOLO）",
      camera: { zoom: 1, cx: 1504, cy: 1031 },
      layers: { m1: true, m2: false, m3: false },
      cnn: false,
      title: "M1 检出 4 个顶层区域（10 页累计仅 1.21 秒）",
      sub: "灰绿=身份信息（留本地），蓝=选择题区，橙=左/右两块填空实验区。点击卷面任意框可看置信度。",
      crop: ""
    },
    "step-m2": {
      label: "M2 · 选择题定位与几何配对（YOLO + PaddleOCR）",
      camera: { zoom: 2.22, cx: 815, cy: 995 },
      layers: { m1: false, m2: true, m3: false },
      cnn: false,
      title: "M2 精准框出 12 道选择题的题号与选项行",
      sub: "按同行几何位置 1 对 1 配对（橙色虚线示意）防止串行；点任意题号胶囊查看该题裁图与识别结果。",
      crop: ""
    },
    "step-cnn": {
      label: "CNN · 192 × 48 多标签涂黑判别实验室",
      camera: { zoom: 2.22, cx: 815, cy: 995 },
      layers: { m1: false, m2: true, m3: false },
      cnn: true,
      title: "整行选项去题号后转为 192 × 48 反色灰度图送入 CNN",
      sub: "A/B/C/D 独立四路输出，天然支持多选（第 11 题 BC、第 12 题 AD）。",
      crop: ""
    },
    "step-m3": {
      label: "M3 · 手写大题与题号拆解（YOLO + OCR）",
      camera: { zoom: 1.52, cx: 2150, cy: 1245 },
      layers: { m1: false, m2: false, m3: true },
      cnn: false,
      title: "M3 将大区细拆为 10 道独立手写题（第 13~23 题）",
      sub: "每道题裁出同时绑定匿名来源编号（如 p004_001）；点击下方题号或卷面方框查看裁图与转录答案。",
      crop: ""
    }
  };

  function applyCameraTransform() {
    if (!viewportEl || !worldEl) return;
    const vw = viewportEl.clientWidth;
    const vh = viewportEl.clientHeight;
    if (!vw || !vh) return;
    const baseScale = Math.min(vw / P.width, vh / P.height);
    const scale = baseScale * cameraTarget.zoom;
    const tx = vw / 2 - cameraTarget.cx * scale;
    const ty = vh / 2 - cameraTarget.cy * scale;
    worldEl.style.width = P.width + "px";
    worldEl.style.height = P.height + "px";
    worldEl.style.transform = `translate3d(${tx.toFixed(1)}px, ${ty.toFixed(1)}px, 0) scale(${scale.toFixed(5)})`;
  }

  function updateInspector(title, sub, cropRel) {
    if (inspectorTitleEl) inspectorTitleEl.textContent = title || "";
    if (inspectorSubEl) inspectorSubEl.textContent = sub || "";
    if (inspectorCropEl) {
      if (cropRel) {
        inspectorCropEl.src = assetUrl(cropRel);
        inspectorCropEl.style.display = "block";
      } else {
        inspectorCropEl.style.display = "none";
      }
    }
  }

  function syncLayerButtons() {
    document.querySelectorAll("[data-layer]").forEach(btn => {
      const k = btn.dataset.layer;
      btn.classList.remove("on-sage", "on-blue", "on-orange");
      if (layers[k]) {
        btn.classList.add(k === "m1" ? "on-sage" : (k === "m2" ? "on-blue" : "on-orange"));
      }
    });
  }

  function renderSvgBoxes() {
    if (!svgEl) return;
    const parts = [];
    const activeBoxes = P.boxes.filter(b =>
      (layers.m1 && b.stage === "m1") ||
      (layers.m2 && b.stage === "m2") ||
      (layers.m3 && b.stage === "m3")
    );

    activeBoxes.forEach((b, idx) => {
      const [x1, y1, x2, y2] = b.box;
      const w = Math.max(2, x2 - x1);
      const h = Math.max(2, y2 - y1);
      const color = b.cls === 0 ? COLORS.sage : (b.cls === 1 || b.cls === 2 || b.cls === 3 ? COLORS.blue : COLORS.orange);
      const key = `${b.stage}-${idx}`;
      const isHl = highlightBoxKey === key;
      const sw = b.stage === "m1" ? (isHl ? 11 : 7) : (isHl ? 9 : 4.5);
      const fillAlpha = isHl ? "2a" : (b.stage === "m1" ? "16" : "0a");

      parts.push(
        `<g class="box-rect" data-box-key="${key}" data-box-idx="${P.boxes.indexOf(b)}">` +
        `<rect x="${x1}" y="${y1}" width="${w}" height="${h}" rx="8" fill="${color}${fillAlpha}" stroke="${color}" stroke-width="${sw}"/>`
      );
      if (b.stage === "m1") {
        const tagText = b.cls === 0 ? "身份信息（留本地）" : (b.cls === 1 ? "选择题区" : "填空 / 实验区");
        const tagW = b.cls === 0 ? 430 : (b.cls === 1 ? 250 : 320);
        parts.push(
          `<rect x="${x1}" y="${Math.max(0, y1 - 68)}" width="${tagW}" height="64" rx="10" fill="${color}"/>` +
          `<text x="${x1 + 18}" y="${Math.max(0, y1 - 68) + 46}" fill="#ffffff" font-size="38" font-weight="700">${tagText}</text>`
        );
      }
      parts.push(`</g>`);
    });

    // M2 几何同行配对示意连线（第 1 题）
    if (layers.m2) {
      parts.push(
        `<g pointer-events="none">` +
        `<rect x="196" y="857" width="42" height="46" rx="4" fill="none" stroke="${COLORS.orange}" stroke-width="5"/>` +
        `<line x1="238" y1="880" x2="395" y2="880" stroke="${COLORS.orange}" stroke-width="5" stroke-dasharray="14 9"/>` +
        `<circle cx="395" cy="880" r="9" fill="${COLORS.orange}"/>` +
        `</g>`
      );
    }

    // 如果用户选中了某道具体题目（选择题或填空大题），画出醒目的高亮聚焦框
    if (selectedItemId) {
      const it = P.items.find(x => x.id === selectedItemId);
      if (it && it.box) {
        const [x1, y1, x2, y2] = it.box;
        const c = it.kind === "choice" ? COLORS.blue : COLORS.orange;
        parts.push(
          `<g pointer-events="none">` +
          `<rect x="${x1 - 8}" y="${y1 - 8}" width="${(x2 - x1) + 16}" height="${(y2 - y1) + 16}" rx="12" fill="${c}24" stroke="${c}" stroke-width="10"/>` +
          `<rect x="${x1 - 8}" y="${Math.max(0, y1 - 64)}" width="210" height="54" rx="8" fill="${c}"/>` +
          `<text x="${x1 + 10}" y="${Math.max(0, y1 - 64) + 39}" fill="#ffffff" font-size="34" font-weight="800">第 ${it.number} 题</text>` +
          `</g>`
        );
      }
    }

    svgEl.innerHTML = parts.join("");
    svgEl.querySelectorAll("[data-box-idx]").forEach(g => {
      g.addEventListener("click", () => {
        const b = P.boxes[Number(g.dataset.boxIdx)];
        if (!b) return;
        highlightBoxKey = g.dataset.boxKey;
        selectedItemId = "";
        renderSvgBoxes();
        const confPct = (Number(b.confidence || 0) * 100).toFixed(1) + "%";
        updateInspector(
          `${b.stage.toUpperCase()} 检出：${CLS_NAMES[b.cls] || ("类别 " + b.cls)}`,
          `YOLO 置信度 ${confPct} · 像素坐标 [${b.box.map(v => Math.round(v)).join(", ")}]`,
          ""
        );
      });
    });
  }

  function activateStep(stepId, { force = false } = {}) {
    if (!STEP_CONFIG[stepId]) return;
    if (!force && activeStep === stepId) return;
    activeStep = stepId;
    const cfg = STEP_CONFIG[stepId];
    cameraTarget = { ...cfg.camera };
    layers.m1 = cfg.layers.m1;
    layers.m2 = cfg.layers.m2;
    layers.m3 = cfg.layers.m3;
    highlightBoxKey = "";
    selectedItemId = "";

    document.querySelectorAll(".step-card").forEach(el => {
      el.classList.toggle("is-active", el.id === stepId);
    });
    if (stageBadgeEl) stageBadgeEl.textContent = cfg.label;
    if (cnnOverlayEl) cnnOverlayEl.classList.toggle("show", !!cfg.cnn);
    syncLayerButtons();
    renderSvgBoxes();
    applyCameraTransform();
    updateInspector(cfg.title, cfg.sub, cfg.crop);
  }

  // 图层自由开关
  document.querySelectorAll("[data-layer]").forEach(btn => {
    btn.addEventListener("click", () => {
      const k = btn.dataset.layer;
      layers[k] = !layers[k];
      if (cnnOverlayEl) cnnOverlayEl.classList.remove("show");
      syncLayerButtons();
      renderSvgBoxes();
    });
  });

  // 点击左侧叙事卡片也可直接聚焦该步骤
  document.querySelectorAll(".step-card").forEach(card => {
    card.addEventListener("click", ev => {
      if (ev.target.closest("button, a, input")) return;
      activateStep(card.id, { force: true });
    });
  });

  // ==================== 3. 选择题 1~12 与大题 13~23 交互点选 ====================
  function renderQuestionPills() {
    const cWrap = document.getElementById("choicePillsWrap");
    if (cWrap) {
      cWrap.innerHTML = choices.map(it =>
        `<button class="q-pill" type="button" data-pick-choice="${esc(it.id)}">第${it.number}题 · ${esc(it.answer || "-")}</button>`
      ).join("");
      cWrap.querySelectorAll("[data-pick-choice]").forEach(btn => {
        btn.addEventListener("click", () => {
          const it = choices.find(x => x.id === btn.dataset.pickChoice);
          if (!it) return;
          cWrap.querySelectorAll(".q-pill").forEach(b => b.classList.toggle("active", b === btn));
          if (cnnOverlayEl) cnnOverlayEl.classList.remove("show");
          layers.m1 = false; layers.m2 = true; layers.m3 = false;
          syncLayerButtons();
          selectedItemId = it.id;
          const [x1, y1, x2, y2] = it.box;
          cameraTarget = { zoom: 3.1, cx: (x1 + x2) / 2, cy: (y1 + y2) / 2 };
          renderSvgBoxes();
          applyCameraTransform();
          const ansStr = String(it.answer || "").split("").join("、") || "未涂";
          updateInspector(
            `第 ${it.number} 题（${(it.answer || "").length > 1 ? "多选" : "单选"}）→ 读出：${ansStr}`,
            `匿名 ID：${it.id} · M2 配对题号与选项行，再由 CNN 识别涂黑`,
            it.crop
          );
        });
      });
    }

    const fWrap = document.getElementById("fillPillsWrap");
    if (fWrap) {
      fWrap.innerHTML = fills.map(it =>
        `<button class="q-pill q-pill-orange" type="button" data-pick-fill="${esc(it.id)}">第${it.number}题</button>`
      ).join("");
      fWrap.querySelectorAll("[data-pick-fill]").forEach(btn => {
        btn.addEventListener("click", () => {
          const it = fills.find(x => x.id === btn.dataset.pickFill);
          if (!it) return;
          fWrap.querySelectorAll(".q-pill").forEach(b => b.classList.toggle("active", b === btn));
          if (cnnOverlayEl) cnnOverlayEl.classList.remove("show");
          layers.m1 = false; layers.m2 = false; layers.m3 = true;
          syncLayerButtons();
          selectedItemId = it.id;
          const [x1, y1, x2, y2] = it.box;
          cameraTarget = { zoom: 2.05, cx: (x1 + x2) / 2, cy: (y1 + y2) / 2 };
          renderSvgBoxes();
          applyCameraTransform();
          const flatAns = summarizeTranscription(it.transcription && it.transcription.answers);
          updateInspector(
            `第 ${it.number} 题 · 来源编号 ${it.id}（装入拼图 ${it.grid_id || "-"}）`,
            flatAns ? ("VLM 转录结果：" + flatAns) : "已裁出等待拼图转录",
            it.crop
          );
        });
      });
    }
  }

  function summarizeTranscription(ansObj) {
    if (!ansObj || typeof ansObj !== "object") return "";
    const out = [];
    Object.entries(ansObj).forEach(([subNo, blanks]) => {
      if (!blanks || typeof blanks !== "object") return;
      const vals = Object.values(blanks).map(v => prettyFormula(v)).filter(v => v && v !== "（空）");
      if (!vals.length) return;
      const prefix = subNo === "无小题号" ? "" : `(${subNo}) `;
      out.push(prefix + vals.join(" / "));
    });
    return out.join("；");
  }

  // ==================== 4. CNN 涂黑实验室 ====================
  const cnnSamples = [
    choices.find(x => x.number === 11),
    choices.find(x => x.number === 12)
  ].filter(Boolean);
  let cnnIdx = 0;

  function renderCnnLab() {
    const s = cnnSamples[cnnIdx];
    if (!s) return;
    document.querySelectorAll("[data-cnn-pick]").forEach((btn, i) => {
      btn.classList.toggle("active-blue", i === cnnIdx);
    });
    const rawEl = document.getElementById("cnnRawImg");
    const tenEl = document.getElementById("cnnTensorImg");
    const titleEl = document.getElementById("cnnSampleTitle");
    const probsEl = document.getElementById("cnnProbsWrap");
    if (rawEl) rawEl.src = assetUrl(s.cnnInput || s.crop);
    if (tenEl) tenEl.src = assetUrl(s.cnnTensor || s.cnnInput);
    if (titleEl) titleEl.textContent = `第 ${s.number} 题（多选题）· 识别输出：${String(s.answer || "").split("").join("、")}`;
    if (probsEl) {
      const hits = new Set(String(s.answer || "").split(""));
      probsEl.innerHTML = ["A", "B", "C", "D"].map(ch => {
        const hit = hits.has(ch);
        return `<div class="cnn-opt ${hit ? "is-hit" : ""}"><b>${ch}</b><span>${hit ? "已涂黑" : "未涂黑"}</span></div>`;
      }).join("");
    }
  }

  document.querySelectorAll("[data-cnn-pick]").forEach((btn, i) => {
    btn.addEventListener("click", () => {
      cnnIdx = i;
      renderCnnLab();
    });
  });

  // ==================== 5. 紧凑拼图探针（g006 / g005） ====================
  const displayGrids = [
    GRIDS.find(g => g.id === "g006"),
    GRIDS.find(g => g.id === "g005")
  ].filter(Boolean);
  let activeGridIdx = 0;
  let activeTileId = "";

  function renderPackStage() {
    const g = displayGrids[activeGridIdx];
    if (!g) return;
    document.querySelectorAll("[data-grid-pick]").forEach((btn, i) => {
      btn.classList.toggle("active-orange", i === activeGridIdx);
    });
    const bg = document.getElementById("packBgImg");
    const hsWrap = document.getElementById("packHotspots");
    if (bg) bg.src = assetUrl(g.image);
    if (!hsWrap) return;

    if (!activeTileId || !g.items.some(it => it.id === activeTileId)) {
      const prefer = g.items.find(it => it.id === "p004_006") || g.items.find(it => it.page === "p004") || g.items[0];
      activeTileId = prefer ? prefer.id : "";
    }

    hsWrap.innerHTML = g.items.map(it => {
      const [x1, y1, x2, y2] = it.box;
      const left = (x1 / 1500 * 100).toFixed(2);
      const top = (y1 / 1500 * 100).toFixed(2);
      const width = ((x2 - x1) / 1500 * 100).toFixed(2);
      const height = ((y2 - y1) / 1500 * 100).toFixed(2);
      const isOther = it.page !== "p004";
      const isAct = it.id === activeTileId;
      const label = (isOther ? "其他卷" : "示例卷A") + (it.number ? (" · 第" + it.number + "题") : "");
      return `
        <button class="pack-hotspot ${isOther ? "other-page" : ""} ${isAct ? "active" : ""}"
                type="button"
                data-tile-id="${esc(it.id)}"
                style="left:${left}%;top:${top}%;width:${width}%;height:${height}%;"
                aria-label="${esc(label)}">
          <span class="pack-hotspot-tag">${esc(label)}</span>
        </button>
      `;
    }).join("");

    hsWrap.querySelectorAll("[data-tile-id]").forEach(btn => {
      btn.addEventListener("click", () => {
        activeTileId = btn.dataset.tileId;
        hsWrap.querySelectorAll(".pack-hotspot").forEach(b => b.classList.toggle("active", b === btn));
        renderPackDetail(g);
      });
    });

    renderPackDetail(g);
  }

  function renderPackDetail(g) {
    const it = g.items.find(x => x.id === activeTileId) || g.items[0];
    if (!it) return;
    const isMain = it.page === "p004";
    const metaEl = document.getElementById("packDetailMeta");
    const cropEl = document.getElementById("packDetailCrop");
    const ansEl = document.getElementById("packDetailAns");

    if (metaEl) {
      metaEl.innerHTML = `
        <span class="pill ${isMain ? "pill-orange" : "pill-blue"}">${isMain ? "示例卷 A (p004)" : ("其他卷 (" + esc(it.page) + ")")}</span>
        <span style="font-weight:800;font-size:15px;">第 ${esc(it.number || "?")} 题</span>
        <span style="font-family:ui-monospace,monospace;font-size:12.5px;color:var(--muted);">匿名编号：${esc(it.id)}</span>
      `;
    }
    if (cropEl) {
      cropEl.src = assetUrl(it.crop);
      cropEl.alt = `${it.id} 裁图`;
    }
    if (ansEl) {
      const rows = [];
      Object.entries(it.answers || {}).forEach(([subNo, blanks]) => {
        if (!blanks || typeof blanks !== "object") return;
        const vals = Object.entries(blanks).map(([bk, bv]) => {
          const text = prettyFormula(bv);
          return Object.keys(blanks).length > 1 ? `(${bk}) ${text}` : text;
        });
        const kLabel = subNo === "无小题号" ? "转录答案" : `第 ${subNo} 小题`;
        rows.push(`<div class="ans-row"><span class="ans-k">${esc(kLabel)}</span><span class="ans-v">${esc(vals.join("  ｜  "))}</span></div>`);
      });
      ansEl.innerHTML = rows.length ? rows.join("") : `<div class="ans-row"><span class="ans-v">（空白作答）</span></div>`;
    }
  }

  document.querySelectorAll("[data-grid-pick]").forEach((btn, i) => {
    btn.addEventListener("click", () => {
      activeGridIdx = i;
      activeTileId = "";
      renderPackStage();
    });
  });

  const btnAnimatePack = document.getElementById("btnAnimatePack");
  if (btnAnimatePack) {
    btnAnimatePack.addEventListener("click", () => {
      const nodes = Array.from(document.querySelectorAll("#packHotspots .pack-hotspot"));
      nodes.forEach((el, idx) => {
        const dx = idx % 2 === 0 ? -42 : 42;
        const dy = 28;
        el.style.transition = "none";
        el.style.opacity = "0";
        el.style.transform = `translate(${dx}px, ${dy}px) scale(0.92)`;
      });
      requestAnimationFrame(() => {
        requestAnimationFrame(() => {
          nodes.forEach((el, idx) => {
            el.style.transition = `transform 0.52s cubic-bezier(0.22,1,0.36,1) ${idx * 75}ms, opacity 0.42s ease ${idx * 75}ms`;
            el.style.opacity = "1";
            el.style.transform = "translate(0, 0) scale(1)";
          });
        });
      });
    });
  }

  // ==================== 6. 隐私数据包交互切换 ====================
  const packetModeBtns = document.querySelectorAll("[data-packet-mode]");
  const packetBox = document.getElementById("packetPreviewBox");
  const PACKET_CONTENT = {
    cloud: `<span class="packet-ok">// 实际发往云端 VLM 的请求体（零身份字段）</span>\n{\n  <span class="packet-key">"image"</span>: <span class="packet-str">"g006.png (1500×1500 匿名答题拼图)"</span>,\n  <span class="packet-key">"tiles"</span>: [\n    { <span class="packet-key">"tile_id"</span>: <span class="packet-str">"p004_006"</span>, <span class="packet-key">"question_no"</span>: 13 },\n    { <span class="packet-key">"tile_id"</span>: <span class="packet-str">"p004_002"</span>, <span class="packet-key">"question_no"</span>: 20 }\n  ],\n  <span class="packet-key">"student_name"</span>: <span class="packet-ok">undefined  // 永不上传</span>,\n  <span class="packet-key">"school_or_id"</span>: <span class="packet-ok">undefined  // 永不上传</span>\n}`,
    local: `<span class="packet-ok">// 仅存于自己电脑本地的映射表（永不联网）</span>\n{\n  <span class="packet-key">"page_id"</span>: <span class="packet-str">"p004"</span>,\n  <span class="packet-key">"identity_reader"</span>: <span class="packet-str">"本地 Qwen3.6 35B A3B（离线运行）"</span>,\n  <span class="packet-key">"choices_local"</span>: { <span class="packet-key">"11"</span>: <span class="packet-str">"BC"</span>, <span class="packet-key">"12"</span>: <span class="packet-str">"AD"</span> },\n  <span class="packet-key">"tile_back_map"</span>: {\n    <span class="packet-key">"p004_006"</span>: <span class="packet-str">"原卷 p004 · 第 13 题 → 相互 / 墙"</span>\n  }\n}`
  };
  function setPacketMode(mode) {
    packetModeBtns.forEach(b => {
      const active = b.dataset.packetMode === mode;
      b.classList.remove("active-orange", "active-sage");
      if (active) b.classList.add(mode === "cloud" ? "active-orange" : "active-sage");
    });
    if (packetBox) packetBox.innerHTML = PACKET_CONTENT[mode] || PACKET_CONTENT.cloud;
  }
  packetModeBtns.forEach(b => b.addEventListener("click", () => setPacketMode(b.dataset.packetMode)));
  setPacketMode("cloud");

  // ==================== 7. 班级 / 年级耗时与成本交互测算器 ====================
  const sliderEl = document.getElementById("pagesSlider");
  const pagesDispEl = document.getElementById("sliderPagesVal");
  const timeOutEl = document.getElementById("calcTimeOut");
  const costOutEl = document.getElementById("calcCostOut");
  const reqOutEl = document.getElementById("calcReqOut");

  const secPerPage = BENCH.seconds / BENCH.pages;
  const costPerPage = BENCH.cost / BENCH.pages;
  const reqPerPage = BENCH.requests / BENCH.pages;

  function formatDuration(totalSec) {
    const s = Math.round(totalSec);
    if (s < 60) return s + " 秒";
    const mins = Math.floor(s / 60);
    const rem = s % 60;
    if (mins < 60) return rem > 0 ? `${mins} 分 ${rem} 秒` : `${mins} 分钟`;
    const hrs = Math.floor(mins / 60);
    const rMin = mins % 60;
    return `${hrs} 小时 ${rMin} 分`;
  }

  function updateCalculator(nPages) {
    const n = Math.max(10, Math.min(1500, Number(nPages) || 10));
    if (sliderEl) sliderEl.value = String(n);
    if (pagesDispEl) pagesDispEl.textContent = n + " 页试卷";
    if (timeOutEl) timeOutEl.textContent = formatDuration(n * secPerPage);
    if (costOutEl) {
      const c = n * costPerPage;
      costOutEl.textContent = "¥ " + (c < 1 ? c.toFixed(3) : c.toFixed(2));
    }
    if (reqOutEl) reqOutEl.textContent = "约 " + Math.ceil(n * reqPerPage) + " 次拼图请求";
    document.querySelectorAll("[data-preset-pages]").forEach(btn => {
      btn.classList.toggle("active", Number(btn.dataset.presetPages) === n);
    });
  }

  if (sliderEl) {
    sliderEl.addEventListener("input", () => updateCalculator(sliderEl.value));
  }
  document.querySelectorAll("[data-preset-pages]").forEach(btn => {
    btn.addEventListener("click", () => updateCalculator(btn.dataset.presetPages));
  });
  updateCalculator(50);

  // ==================== 8. 灯箱放大（适配手机细看原图） ====================
  const modalBg = document.getElementById("zoomModal");
  const modalImg = document.getElementById("zoomModalImg");
  const modalTitle = document.getElementById("zoomModalTitle");

  function openZoom(src, title) {
    if (!modalBg || !modalImg) return;
    modalImg.src = src;
    if (modalTitle) modalTitle.textContent = title || "原图预览";
    modalBg.classList.add("open");
  }
  function closeZoom() {
    if (modalBg) modalBg.classList.remove("open");
  }

  const btnZoomStage = document.getElementById("btnZoomStage");
  if (btnZoomStage) {
    btnZoomStage.addEventListener("click", () => openZoom(assetUrl(P.image), "脱敏示例卷 A（3008 × 2063）"));
  }
  if (inspectorCropEl) {
    inspectorCropEl.style.cursor = "zoom-in";
    inspectorCropEl.addEventListener("click", () => {
      if (inspectorCropEl.src) openZoom(inspectorCropEl.src, inspectorTitleEl ? inspectorTitleEl.textContent : "局部裁图");
    });
  }
  const btnCloseModal = document.getElementById("btnCloseModal");
  if (btnCloseModal) btnCloseModal.addEventListener("click", closeZoom);
  if (modalBg) {
    modalBg.addEventListener("click", ev => { if (ev.target === modalBg) closeZoom(); });
  }
  window.addEventListener("keydown", ev => { if (ev.key === "Escape") closeZoom(); });

  // ==================== 9. 滚动监听（Scrollytelling 联动 + 顶栏进度） ====================
  const progressFillEl = document.getElementById("readProgressFill");
  const navChapterTagEl = document.getElementById("navChapterTag");
  const NAV_SECTIONS = [
    { id: "hero", label: "开篇" },
    { id: "step-m1", label: "M1 分区" },
    { id: "step-m2", label: "M2 选择" },
    { id: "step-cnn", label: "CNN 涂卡" },
    { id: "step-m3", label: "M3 大题" },
    { id: "sec-packing", label: "紧凑拼图" },
    { id: "sec-privacy", label: "本地隐私" },
    { id: "sec-cost", label: "实测成本" }
  ];

  function updateScrollUi() {
    const docH = Math.max(1, document.documentElement.scrollHeight - window.innerHeight);
    const pct = Math.max(0, Math.min(100, (window.scrollY / docH) * 100));
    if (progressFillEl) progressFillEl.style.width = pct.toFixed(1) + "%";

    // 根据视口参考线定位当前激活的 Scrollytelling 卡片
    const isMobile = window.innerWidth <= 980;
    const focusY = window.innerHeight * (isMobile ? 0.56 : 0.42);
    const stepCards = Array.from(document.querySelectorAll(".step-card"));
    let bestStep = null;
    let bestDist = Infinity;
    stepCards.forEach(card => {
      const r = card.getBoundingClientRect();
      if (r.bottom < 0 || r.top > window.innerHeight) return;
      const mid = (r.top + r.bottom) / 2;
      const d = Math.abs(mid - focusY);
      if (d < bestDist) {
        bestDist = d;
        bestStep = card.id;
      }
    });
    if (bestStep && bestStep !== activeStep) {
      activateStep(bestStep);
    }

    // 同步顶部导航点与章节徽章
    let currentNav = NAV_SECTIONS[0];
    const probeY = window.innerHeight * 0.35;
    for (const item of NAV_SECTIONS) {
      const el = document.getElementById(item.id);
      if (!el) continue;
      if (el.getBoundingClientRect().top <= probeY) {
        currentNav = item;
      }
    }
    if (navChapterTagEl) navChapterTagEl.textContent = currentNav.label;
    document.querySelectorAll(".nav-dot").forEach(btn => {
      btn.classList.toggle("active", btn.dataset.navTarget === currentNav.id);
    });
  }

  document.querySelectorAll(".nav-dot").forEach(btn => {
    btn.addEventListener("click", () => {
      const el = document.getElementById(btn.dataset.navTarget);
      if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
    });
  });

  let scrollTick = false;
  window.addEventListener("scroll", () => {
    if (!scrollTick) {
      scrollTick = true;
      requestAnimationFrame(() => {
        scrollTick = false;
        updateScrollUi();
      });
    }
  }, { passive: true });

  if (typeof ResizeObserver === "function" && viewportEl) {
    new ResizeObserver(() => applyCameraTransform()).observe(viewportEl);
  }
  window.addEventListener("resize", () => {
    applyCameraTransform();
    updateScrollUi();
  });

  // 初始化全部模块
  renderQuestionPills();
  renderCnnLab();
  renderPackStage();
  activateStep("step-full", { force: true });
  updateScrollUi();
})();
