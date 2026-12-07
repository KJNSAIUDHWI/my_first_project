/* 自动改卷 · 云端挂载前缀桥接脚本（仅在云端门户注入，零侵入复用原版 8904 / 8900 前端） */
(function () {
  "use strict";
  const cfg = window.__CLOUD_MOUNT__;
  if (!cfg || !cfg.prefix) return;

  const PREFIX = String(cfg.prefix).replace(/\/+$/, "");
  const ROLE = String(cfg.role || "collab");
  const NICKNAME = String(cfg.nickname || "").trim();
  const LOBBY_URL = String(cfg.lobbyUrl || "/");
  const APP_KIND = String(cfg.kind || "review");
  const CRYPTO_ENABLED = !!cfg.cryptoEnabled;
  const DIRECT_ONLY = !!cfg.directOnly;
  const BATCH_LABEL = String(cfg.batchLabel || "").trim();

  // 若云端启用零知识端侧加密但当前标签页尚未解锁 data_key，先平滑跳转登录页本地解封
  if (CRYPTO_ENABLED && window.CloudCrypto && !window.CloudCrypto.loadDataKey()) {
    window.location.replace("/login?unlock=1&next=" + encodeURIComponent(window.location.pathname + window.location.search));
    return;
  }

  // LRU 密文图片 Blob URL 缓存（切页 0ms 瞬开，超额自动 revoke 防内存泄漏）
  const MAX_BLOB_CACHE = 120;
  const blobCache = new Map();
  const inflightMap = new Map();
  let lastReviewPageImg = null;

  function cacheGet(key) {
    if (!blobCache.has(key)) return null;
    const val = blobCache.get(key);
    blobCache.delete(key);
    blobCache.set(key, val);
    return val;
  }

  function cacheSet(key, url) {
    if (blobCache.has(key)) {
      blobCache.delete(key);
    } else if (blobCache.size >= MAX_BLOB_CACHE) {
      const oldestKey = blobCache.keys().next().value;
      const oldestUrl = blobCache.get(oldestKey);
      blobCache.delete(oldestKey);
      try { URL.revokeObjectURL(oldestUrl); } catch (_) {}
    }
    blobCache.set(key, url);
  }

  window.addEventListener("pagehide", function () {
    blobCache.forEach(function (u) {
      try { URL.revokeObjectURL(u); } catch (_) {}
    });
    blobCache.clear();
  });

  function isCloudMediaUrl(rewritten) {
    if (typeof rewritten !== "string") return false;
    return (
      rewritten.startsWith(PREFIX + "/asset/images/") ||
      rewritten.startsWith(PREFIX + "/img/")
    );
  }

  function cropFromReviewImg(box, padThin) {
    const im = lastReviewPageImg;
    if (!im || !im.complete || !im.naturalWidth || !im.naturalHeight) return null;
    if (!Array.isArray(box) || box.length !== 4) return null;
    const pw = im.naturalWidth;
    const ph = im.naturalHeight;
    let x1 = Number(box[0]), y1 = Number(box[1]), x2 = Number(box[2]), y2 = Number(box[3]);
    if (x1 > x2) { const t = x1; x1 = x2; x2 = t; }
    if (y1 > y2) { const t = y1; y1 = y2; y2 = t; }
    let cx1 = Math.max(0, Math.min(pw - 1, Math.round(x1)));
    let cy1 = Math.max(0, Math.min(ph - 1, Math.round(y1)));
    let cx2 = Math.max(cx1 + 1, Math.min(pw, Math.round(x2)));
    let cy2 = Math.max(cy1 + 1, Math.min(ph, Math.round(y2)));
    if (padThin) {
      cx1 = Math.max(0, cx1 - 4);
      cx2 = Math.min(pw, cx2 + 4);
      cy2 = Math.min(ph, cy2 + 4);
      if (cy2 - cy1 < 38) {
        const extra = 38 - (cy2 - cy1);
        cy1 = Math.max(0, cy1 - Math.floor(extra / 2));
        cy2 = Math.min(ph, cy1 + 38);
      }
    }
    const cw = cx2 - cx1;
    const ch = cy2 - cy1;
    if (cw < 8 || ch < 8) return null;
    try {
      const cvs = document.createElement("canvas");
      cvs.width = cw;
      cvs.height = ch;
      const ctx = cvs.getContext("2d");
      ctx.drawImage(im, cx1, cy1, cw, ch, 0, 0, cw, ch);
      const dataUrl = cvs.toDataURL("image/jpeg", 0.92);
      const idx = dataUrl.indexOf(",");
      return { b64: idx >= 0 ? dataUrl.slice(idx + 1) : dataUrl, rect: [cx1, cy1, cx2, cy2] };
    } catch (_) {
      return null;
    }
  }

  // 同步云端登录昵称到原版 8904 / 8900 的 localStorage，进门即带昵称领卷
  if (NICKNAME) {
    try {
      localStorage.setItem("reviewUserName", NICKNAME);
      localStorage.setItem("annotationReviewerName", NICKNAME);
    } catch (_) {}
  }

  function rewriteUrl(u) {
    if (typeof u !== "string") return u;
    if (!u.startsWith("/")) return u;
    if (u.startsWith(PREFIX + "/") || u === PREFIX) return u;
    if (u.startsWith("/cloud/") || u.startsWith("/api/cloud/") || u === "/login") return u;
    if (
      u.startsWith("/api/") ||
      u.startsWith("/asset/") ||
      u.startsWith("/img/") ||
      u.startsWith("/static/") ||
      u.startsWith("/shared/")
    ) {
      return PREFIX + u;
    }
    return u;
  }

  // 1. 拦截 fetch
  const origFetch = window.fetch.bind(window);
  window.fetch = function (input, init) {
    let nextInput = input;
    let rawUrl = "";
    if (typeof input === "string") {
      rawUrl = input;
      nextInput = rewriteUrl(input);
    } else if (input && typeof input.url === "string") {
      try {
        const parsed = new URL(input.url, window.location.origin);
        if (parsed.origin === window.location.origin) {
          rawUrl = parsed.pathname + parsed.search;
          const rw = rewriteUrl(rawUrl);
          if (rw !== rawUrl) {
            nextInput = new Request(rw, input);
          }
        }
      } catch (_) {}
    }

    // 8900 标框页切换数据集时改为按 URL 跳转，彻底隔离多用户并发切换
    if (APP_KIND === "annotator" && rawUrl === "/api/switch" && init && init.body) {
      try {
        const bodyObj = JSON.parse(String(init.body));
        const nextTask = String(bodyObj.name || "").trim();
        if (nextTask && /^m[1-4](@[^/\\]+)?$/.test(nextTask)) {
          window.location.href = "/a/" + encodeURIComponent(nextTask) + "/";
          return Promise.resolve(
            new Response(JSON.stringify({ ok: true, redirect: true }), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            })
          );
        }
      } catch (_) {}
    }

    // 云端零知识加密模式：8904 调用 VLM 局部重识/子框预标时，由浏览器从已解密画布图内存裁切附带 crop_image_b64（服务端绝不落盘明文图）
    if (
      CRYPTO_ENABLED &&
      APP_KIND === "review" &&
      (rawUrl === "/api/review/re-ocr-subbox" || rawUrl === "/api/review/prelabel-child") &&
      init &&
      typeof init.body === "string"
    ) {
      try {
        const bodyObj = JSON.parse(init.body);
        if (!bodyObj.crop_image_b64) {
          const box = rawUrl === "/api/review/re-ocr-subbox" ? bodyObj.box : (bodyObj.parent_box || bodyObj.box);
          const padThin = rawUrl === "/api/review/prelabel-child" && (bodyObj.target === "m4" || Number(bodyObj.parent_cls) === 5);
          const cropped = cropFromReviewImg(box, padThin);
          if (cropped && cropped.b64) {
            bodyObj.crop_image_b64 = cropped.b64;
            bodyObj.crop_rect = cropped.rect;
            init = Object.assign({}, init, { body: JSON.stringify(bodyObj) });
          }
        }
      } catch (_) {}
    }

    return origFetch(nextInput, init).then(function (resp) {
      if (resp.status === 401 && !rawUrl.startsWith("/api/hub/")) {
        window.location.href = "/login?expired=1";
      }
      return resp;
    });
  };

  // 2. 拦截 EventSource (8904 SSE)
  if (typeof window.EventSource === "function") {
    const OrigES = window.EventSource;
    window.EventSource = function (url, conf) {
      const u = String(url || "");
      // 云端不开放本地 8888 hub SSE，返回静默空壳避免反复重连报错
      if (u === "/api/hub/events" || u.startsWith("/api/hub/")) {
        return {
          readyState: 2,
          close: function () {},
          addEventListener: function () {},
          removeEventListener: function () {},
        };
      }
      return new OrigES(rewriteUrl(u), conf);
    };
    window.EventSource.prototype = OrigES.prototype;
  }

  // 3. 拦截 navigator.sendBeacon（页面离开释放页锁）
  if (navigator && typeof navigator.sendBeacon === "function") {
    const origBeacon = navigator.sendBeacon.bind(navigator);
    navigator.sendBeacon = function (url, data) {
      return origBeacon(rewriteUrl(String(url || "")), data);
    };
  }

  // 4. 拦截 window.open（如管理员导出 /api/grading.csv）
  const origOpen = window.open.bind(window);
  window.open = function (url, target, features) {
    return origOpen(rewriteUrl(String(url || "")), target, features);
  };

  function resolveDecryptedImageUrl(rewrittenUrl) {
    const cached = cacheGet(rewrittenUrl);
    if (cached) return Promise.resolve(cached);
    if (inflightMap.has(rewrittenUrl)) return inflightMap.get(rewrittenUrl);

    const p = origFetch(rewrittenUrl, {
      headers: { Accept: "image/webp,image/png,image/jpeg,*/*" },
      credentials: "same-origin",
    })
      .then(function (resp) {
        if (resp.status === 401) {
          window.location.href = "/login?expired=1";
          throw new Error("未登录");
        }
        if (!resp.ok) throw new Error("图片加载失败 " + resp.status);
        const isEnc = resp.headers.get("X-AG-Enc") === "1";
        const mime = resp.headers.get("X-AG-Mime") || resp.headers.get("Content-Type") || "image/jpeg";
        return resp.arrayBuffer().then(function (buf) {
          let bytes = new Uint8Array(buf);
          if (isEnc) {
            const dk = window.CloudCrypto && window.CloudCrypto.loadDataKey();
            if (!dk) {
              window.location.replace("/login?unlock=1&next=" + encodeURIComponent(window.location.pathname + window.location.search));
              throw new Error("缺少本地解密密钥");
            }
            bytes = window.CloudCrypto.decryptBytes(bytes, dk);
          }
          const blobUrl = URL.createObjectURL(new Blob([bytes], { type: mime }));
          cacheSet(rewrittenUrl, blobUrl);
          return blobUrl;
        });
      })
      .finally(function () {
        inflightMap.delete(rewrittenUrl);
      });

    inflightMap.set(rewrittenUrl, p);
    return p;
  }

  // 5. 拦截 HTMLImageElement.prototype.src（覆盖 new Image().src = "/asset/..." 与 "/img/..."，密文图自动端侧解密）
  const imgDesc = Object.getOwnPropertyDescriptor(HTMLImageElement.prototype, "src");
  if (imgDesc && imgDesc.set && imgDesc.get) {
    function assignImageSrc(el, rawVal) {
      const s = String(rawVal || "");
      if (!s || s.startsWith("blob:") || s.startsWith("data:")) {
        return imgDesc.set.call(el, s);
      }
      const rw = rewriteUrl(s);
      if (CRYPTO_ENABLED && isCloudMediaUrl(rw)) {
        const seq = (el.__agImgSeq || 0) + 1;
        el.__agImgSeq = seq;
        el.__agLogicalSrc = rw;
        resolveDecryptedImageUrl(rw)
          .then(function (blobUrl) {
            if (el.__agImgSeq !== seq) return;
            if (APP_KIND === "review" && rw.indexOf("/asset/images/") >= 0) {
              lastReviewPageImg = el;
            }
            imgDesc.set.call(el, blobUrl);
          })
          .catch(function () {
            if (el.__agImgSeq !== seq) return;
            try {
              el.dispatchEvent(new Event("error"));
            } catch (_) {}
          });
        return;
      }
      return imgDesc.set.call(el, rw);
    }

    Object.defineProperty(HTMLImageElement.prototype, "src", {
      configurable: true,
      enumerable: imgDesc.enumerable,
      get: function () {
        return imgDesc.get.call(this);
      },
      set: function (val) {
        return assignImageSrc(this, val);
      },
    });

    const origSetAttr = Element.prototype.setAttribute;
    Element.prototype.setAttribute = function (name, value) {
      if (this instanceof HTMLImageElement && String(name || "").toLowerCase() === "src") {
        return assignImageSrc(this, value);
      }
      return origSetAttr.call(this, name, value);
    };
  }

  // 6. DOM 就绪后接管「返回工作台」按钮与隐藏云端无意义的本地 8888 控件
  function patchUi() {
    const backBtn = document.getElementById("btnBackWorkbench");
    if (backBtn) {
      const span = backBtn.querySelector("span");
      if (DIRECT_ONLY && ROLE !== "admin") {
        if (span) span.textContent = "退出登录";
        backBtn.title = "退出当前审核会话";
      } else if (ROLE === "admin") {
        if (span) span.textContent = "返回管理后台";
        backBtn.title = "返回云端管理后台";
      } else {
        if (span) span.textContent = "切换任务";
        backBtn.title = "返回任务列表";
      }
      backBtn.addEventListener(
        "click",
        function (ev) {
          ev.preventDefault();
          ev.stopImmediatePropagation();
          try {
            const cid = (typeof window.CLIENT_ID !== "undefined" && window.CLIENT_ID)
              || sessionStorage.getItem("annotationClientId")
              || "";
            if (cid) {
              navigator.sendBeacon(
                "/api/release",
                new Blob([JSON.stringify({ client_id: cid })], { type: "application/json" })
              );
            }
          } catch (_) {}
          if (DIRECT_ONLY && ROLE !== "admin") {
            if (window.CloudCrypto) window.CloudCrypto.clearDataKey();
            origFetch("/api/cloud/logout", { method: "POST" }).catch(function () {}).finally(function () {
              window.location.href = "/login";
            });
            return;
          }
          window.location.href = LOBBY_URL;
        },
        true
      );
    }

    // 云端无本地 8888 AI 命令行帮手，隐藏入口防报错
    const aiBtn = document.getElementById("btnReviewAi");
    if (aiBtn) aiBtn.style.display = "none";

    // 协作者隐藏模式切换与整批成绩导出（仅管理员可用）
    if (ROLE !== "admin") {
      const swMode = document.getElementById("btnSwitchWorkMode");
      if (swMode) swMode.style.display = "none";
      const csvBtn = document.getElementById("btnExportCsv");
      if (csvBtn) csvBtn.style.setProperty("display", "none", "important");
    }

    // 8900 单任务直通模式下隐藏数据集下拉切换框，避免协作者分心；批次切片模式在顶栏展示当前批次徽标
    if (APP_KIND === "annotator") {
      if ((DIRECT_ONLY && ROLE !== "admin") || BATCH_LABEL) {
        const dsSel = document.getElementById("dsSelect");
        if (dsSel) dsSel.style.display = "none";
      }
      if (BATCH_LABEL) {
        document.title = BATCH_LABEL + " · 答题卡标注";
        const brandEl = document.querySelector(".top .brand");
        if (brandEl && !document.getElementById("cloudBatchBadge")) {
          const pill = document.createElement("span");
          pill.id = "cloudBatchBadge";
          pill.textContent = "批次：" + BATCH_LABEL;
          pill.style.cssText =
            "display:inline-flex;align-items:center;padding:3px 10px;border-radius:999px;" +
            "font-size:12px;font-weight:700;background:#FDF2E9;color:#C25E1A;border:1px solid rgba(194,94,26,0.28);";
          brandEl.insertAdjacentElement("afterend", pill);
        }
      }
    }

    // 8900 标框页：自动填入云端登录昵称
    const revInput = document.getElementById("reviewerName");
    if (revInput && NICKNAME && !revInput.value) {
      revInput.value = NICKNAME;
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", patchUi);
  } else {
    patchUi();
  }
})();
