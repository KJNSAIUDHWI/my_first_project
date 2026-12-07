# -*- coding: utf-8 -*-
"""云端远程协作门户专项单测：鉴权门禁、双角色隔离、口令热踢人、VLM 预算熔断、WebP 零漂移与推拉无损合并。"""
from __future__ import annotations

import http.client
import io
import json
import re
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.parse import quote

from PIL import Image

from apps.cloud.auth import COOKIE_NAME, CloudAuthStore
from apps.cloud.server import make_cloud_server
from apps.cloud.sync import (
    check_naming_collisions,
    merge_dataset_logs,
    merge_feedback_json,
    merge_log_file,
    merge_results_json,
    prepare_batch_staging,
    prepare_dataset_staging,
)
from training import box_log

ROOT = Path(__file__).resolve().parents[1]
EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF\U0001F1E6-\U0001F1FF\u2600-\u26FF\u2700-\u27BF\uFE0F]")


def _make_sample_jpg(path: Path, size: tuple[int, int] = (800, 600), color=(240, 238, 232)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, format="JPEG", quality=90)


def _create_mock_batch(base_batches: Path, batch_name: str, img_size=(960, 720)) -> Path:
    bdir = base_batches / batch_name
    rec = bdir / "recognized"
    (rec / "images").mkdir(parents=True, exist_ok=True)
    _make_sample_jpg(rec / "images" / "p001.jpg", size=img_size)
    _make_sample_jpg(rec / "images" / "p001_thumb.jpg", size=(160, 120))
    (rec / "manifest.json").write_text(json.dumps({"batch": batch_name, "version": 1}), encoding="utf-8")
    (rec / "results.json").write_text(
        json.dumps(
            {
                "status": "done",
                "pages": [
                    {
                        "id": "p001",
                        "name": f"{batch_name}_001",
                        "image": "images/p001.jpg",
                        "thumbnail": "images/p001_thumb.jpg",
                        "width": img_size[0],
                        "height": img_size[1],
                        "boxes": [{"cls": 1, "box": [10, 20, 400, 300], "confidence": 0.95, "stage": "m1"}],
                        "items": [],
                        "issues": [],
                    }
                ],
                "stats": {"pages": 1},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return bdir


def _create_mock_dataset(data_root: Path, task: str, stems: list[str], img_size=(2000, 1400)) -> Path:
    tdir = data_root / task
    (tdir / "images").mkdir(parents=True, exist_ok=True)
    (tdir / "log").mkdir(parents=True, exist_ok=True)
    for stem in stems:
        _make_sample_jpg(tdir / "images" / f"{stem}.jpg", size=img_size)
        box_log.append_event(
            task,
            stem,
            {"e": "pred", "model": "test_m1", "boxes": [[1, 0.5, 0.5, 0.4, 0.3]]},
            data_root=data_root,
        )
    box_log.rebuild_progress(task, data_root=data_root)
    return tdir


class CloudPortalEndToEndTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="ag_cloud_test_")
        self.cloud_root = Path(self._td.name) / "cloud"
        self.local_root = Path(self._td.name) / "local"
        self.batch_name = "测试批次_物理"

        # 构造本地样本并通过 staging 推入云端根目录
        local_batch = _create_mock_batch(self.local_root / "batches", self.batch_name, img_size=(960, 720))
        prepare_batch_staging(local_batch, self.cloud_root, batch_id=self.batch_name, work_mode="grading")
        _create_mock_dataset(self.local_root / "data", "m1", ["2026.12.0001.物理"], img_size=(2000, 1400))
        _create_mock_dataset(self.local_root / "data", "m3", ["2026.12.0001.物理.填空题区"], img_size=(900, 600))
        prepare_dataset_staging(self.local_root / "data", "m1", self.cloud_root, max_side=1600)
        prepare_dataset_staging(self.local_root / "data", "m3", self.cloud_root, max_side=1600)

        self.srv, self.auth_store, self.registry, _ = make_cloud_server(
            self.cloud_root,
            host="127.0.0.1",
            port=0,
            admin_code="ADMIN9999",
            collab_code="HELP6666",
        )
        self.auth_store.save_vlm_secret_config(
            {
                "provider": "aliyun",
                "base_url": "https://example.invalid/v1",
                "api_key": "sk-secret-very-private-9876",
                "model": "qwen-vl-max",
            }
        )
        self.port = self.srv.server_address[1]
        self._th = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self._th.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self._td.cleanup()

    def _req(self, method: str, path: str, *, body: dict | None = None, cookie: str = "", headers: dict | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hdrs = dict(headers or {})
        if cookie:
            hdrs["Cookie"] = cookie
        raw = None
        if body is not None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=raw, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        out_headers = dict(resp.getheaders())
        conn.close()
        return resp.status, out_headers, data

    def _login(self, code: str, nickname: str = "", ip: str = "10.0.0.1") -> tuple[int, str, dict]:
        st, hdrs, data = self._req(
            "POST",
            "/api/cloud/login",
            body={"code": code, "nickname": nickname},
            headers={"X-Real-IP": ip},
        )
        set_cookie = hdrs.get("Set-Cookie") or hdrs.get("set-cookie") or ""
        cookie_pair = set_cookie.split(";", 1)[0] if set_cookie else ""
        return st, cookie_pair, json.loads(data.decode("utf-8"))

    def test_unauthenticated_blocked_everywhere_including_images(self):
        enc = quote(self.batch_name, safe="")
        st, _, data = self._req("GET", "/robots.txt")
        self.assertEqual(st, 200)
        self.assertIn("Disallow: /", data.decode("utf-8"))

        # HTML 入口跳转登录页
        st, hdrs, _ = self._req("GET", "/")
        self.assertEqual(st, 302)
        self.assertEqual(hdrs.get("Location"), "/login")

        # 所有 API 与试卷/训练图片未登录一律 401
        for url in (
            "/api/cloud/overview",
            f"/r/{enc}/api/state",
            f"/r/{enc}/asset/images/p001.jpg",
            f"/r/{enc}/asset/images/p001.webp",
            "/a/m1/api/list",
            "/a/m1/img/2026.12.0001.%E7%89%A9%E7%90%86.jpg",
        ):
            st, _, _ = self._req("GET", url)
            self.assertEqual(st, 401, f"URL {url} must require auth")

        # 公开脱敏交互式原理展示页免登录访问，且严防路径穿越
        st_dr, hdr_dr, _ = self._req("GET", "/demo")
        self.assertEqual(st_dr, 302)
        self.assertEqual(hdr_dr.get("Location"), "/demo/")
        st_dh, _, raw_dh = self._req("GET", "/demo/")
        self.assertEqual(st_dh, 200)
        self.assertIn('window.__DEMO_ASSET_BASE__="/demo/"', raw_dh.decode("utf-8"))
        for pub_demo in ("/demo/demo.css", "/demo/demo.js", "/demo/journey_data.js", "/demo/assets/paper.png"):
            st_p, _, raw_p = self._req("GET", pub_demo)
            self.assertEqual(st_p, 200, f"Public demo asset {pub_demo} must be accessible")
            self.assertGreater(len(raw_p), 100)
        for bad_demo in ("/demo/assets/..%2F..%2Fcloud_config.json", "/demo/assets/../../../etc/passwd", "/demo/secret.json"):
            st_b, _, _ = self._req("GET", bad_demo)
            self.assertIn(st_b, (403, 404))

    def test_bruteforce_rate_limit_locks_after_5_failures(self):
        for i in range(4):
            st, _, _ = self._login("WRONG", ip="192.0.2.55")
            self.assertEqual(st, 401)
        st5, _, body5 = self._login("WRONG", ip="192.0.2.55")
        self.assertEqual(st5, 429)
        self.assertGreater(body5.get("retry_after", 0), 0)
        # 锁定期间即使输对口令也必须拒绝
        st6, _, _ = self._login("HELP6666", ip="192.0.2.55")
        self.assertEqual(st6, 429)

    def test_dual_role_isolation_webp_mount_and_instant_revocation(self):
        enc = quote(self.batch_name, safe="")
        st_a, admin_cookie, body_a = self._login("ADMIN9999", "老师", ip="10.0.0.10")
        self.assertEqual(st_a, 200)
        self.assertEqual(body_a["role"], "admin")

        st_c, collab_cookie, body_c = self._login("HELP6666", "小红", ip="10.0.0.11")
        self.assertEqual(st_c, 200)
        self.assertEqual(body_c["role"], "collab")

        # 管理员看到所有批次/任务及脱敏后的 VLM Key（绝不泄露完整明文 Key）
        st, _, raw = self._req("GET", "/api/cloud/overview", cookie=admin_cookie)
        self.assertEqual(st, 200)
        ov_admin = json.loads(raw.decode("utf-8"))
        self.assertEqual(len(ov_admin["batches"]), 1)
        self.assertEqual(len(ov_admin["tasks"]), 2)
        self.assertNotIn("sk-secret-very-private-9876", raw.decode("utf-8"))
        self.assertEqual(ov_admin["vlm"]["api_key_masked"], "sk-s****9876")

        # 未开放前：协作者看不到批次和任务，且直接访问接口/管理路由一律 403
        st, _, raw_c = self._req("GET", "/api/cloud/overview", cookie=collab_cookie)
        ov_c = json.loads(raw_c.decode("utf-8"))
        self.assertEqual(ov_c["batches"], [])
        self.assertEqual(ov_c["tasks"], [])
        self.assertNotIn("vlm", ov_c)
        for forbidden_url in (
            f"/r/{enc}/api/state",
            "/a/m1/api/list",
        ):
            st_f, _, _ = self._req("GET", forbidden_url, cookie=collab_cookie)
            self.assertEqual(st_f, 403)
        st_adm, _, _ = self._req(
            "POST",
            "/api/cloud/admin/publish",
            body={"kind": "batch", "id": self.batch_name, "published": True},
            cookie=collab_cookie,
        )
        self.assertEqual(st_adm, 403)

        # 管理员开放批次与 m1/m3 后，协作者即可正常进入原版 8904 与 8900
        self.assertEqual(
            self._req("POST", "/api/cloud/admin/publish", body={"kind": "batch", "id": self.batch_name, "published": True}, cookie=admin_cookie)[0],
            200,
        )
        for t in ("m1", "m3"):
            self.assertEqual(
                self._req("POST", "/api/cloud/admin/publish", body={"kind": "task", "id": t, "published": True}, cookie=admin_cookie)[0],
                200,
            )

        # 8904 页面注入了 cloud_shim.js，且支持透明同分辨率 WebP 返回（960x720 零漂移）
        st, _, html_r = self._req("GET", f"/r/{enc}/", cookie=collab_cookie)
        self.assertEqual(st, 200)
        html_txt = html_r.decode("utf-8")
        self.assertIn("/cloud/static/cloud_shim.js", html_txt)
        self.assertIn(f"/r/{enc}/static/review.css", html_txt)

        st_img, img_hdrs, img_bytes = self._req(
            "GET",
            f"/r/{enc}/asset/images/p001.jpg",
            cookie=collab_cookie,
            headers={"Accept": "image/webp,image/*,*/*"},
        )
        self.assertEqual(st_img, 200)
        self.assertEqual(img_hdrs.get("Content-Type"), "image/webp")
        with Image.open(io.BytesIO(img_bytes)) as served_im:
            self.assertEqual(served_im.size, (960, 720))

        # 协作者不可导出整批成绩 CSV，管理员可以
        self.assertEqual(self._req("GET", f"/r/{enc}/api/grading.csv", cookie=collab_cookie)[0], 403)
        self.assertEqual(self._req("GET", f"/r/{enc}/api/grading.csv", cookie=admin_cookie)[0], 200)

        # 8900 多任务并发隔离：m1 与 m3 互不串台，且审核写入带 reviewer="小红" 的中文事件
        st_m1, _, raw_m1 = self._req("GET", "/a/m1/api/list", cookie=collab_cookie)
        st_m3, _, raw_m3 = self._req("GET", "/a/m3/api/list", cookie=admin_cookie)
        self.assertEqual(st_m1, 200)
        self.assertEqual(st_m3, 200)
        self.assertEqual(json.loads(raw_m1)["data"], "m1")
        self.assertEqual(json.loads(raw_m3)["data"], "m3")

        st_rev, _, rev_raw = self._req(
            "POST",
            "/a/m1/api/review",
            body={"stem": "2026.12.0001.物理", "text": "1 0.500000 0.500000 0.420000 0.310000\n"},
            cookie=collab_cookie,
        )
        self.assertEqual(st_rev, 200)
        self.assertEqual(json.loads(rev_raw)["reviewer"], "小红")

        # 管理员重置协作者口令后，旧协作者 Cookie 立刻失效 (401)
        st_rot, _, rot_raw = self._req(
            "POST",
            "/api/cloud/admin/rotate-code",
            body={"role": "collab"},
            cookie=admin_cookie,
        )
        self.assertEqual(st_rot, 200)
        new_code = json.loads(rot_raw)["new_code"]
        self.assertNotEqual(new_code, "HELP6666")
        self.assertEqual(self._req("GET", "/api/cloud/overview", cookie=collab_cookie)[0], 401)
        # 用新口令重新登录成功
        st_new, _, _ = self._login(new_code, "小红", ip="10.0.0.12")
        self.assertEqual(st_new, 200)

    def test_unicode_passphrase_auth_returns_uniform_401_on_mismatch(self):
        # 支持 UTF-8 中文短语口令（哈希存储，代码无硬编码），且错误口令返回统一 401 不泄露字符集特征
        self.auth_store.rotate_code("admin", "测试白名单口令")
        st_bad, _, body_bad = self._login("随便输个中文", ip="198.51.100.7")
        self.assertEqual(st_bad, 401)
        self.assertIn("无效", body_bad.get("error", ""))

        st_ok, _, body_ok = self._login("测试白名单口令", "管理员", ip="198.51.100.7")
        self.assertEqual(st_ok, 200)
        self.assertEqual(body_ok["role"], "admin")

    def test_vlm_budget_circuit_breaker(self):
        ok, _ = self.auth_store.check_vlm_allowed("collab")
        self.assertTrue(ok)
        # 禁止协作者调用时立刻拦截
        self.auth_store.update_vlm_policy(allow_collab=False)
        ok_c, msg_c = self.auth_store.check_vlm_allowed("collab")
        self.assertFalse(ok_c)
        self.assertIn("协作者", msg_c)
        # 管理员仍可用，直到触及每日预算上限
        self.assertTrue(self.auth_store.check_vlm_allowed("admin")[0])
        self.auth_store.update_vlm_policy(daily_budget_cny=0.05, daily_max_calls=100)
        self.auth_store.record_vlm_usage(nickname="老师", cost_cny=0.06)
        ok_over, msg_over = self.auth_store.check_vlm_allowed("admin")
        self.assertFalse(ok_over)
        self.assertIn("预算上限", msg_over)


class CloudSyncAndMergeTest(unittest.TestCase):
    def test_naming_collision_guard(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_root = root / "data"
            _make_sample_jpg(data_root / "m1" / "images" / "2026.12.0001.物理.jpg", (200, 200))
            res_p = root / "results.json"
            res_p.write_text(
                json.dumps(
                    {
                        "pages": [
                            {"id": "p001", "name": "IMG_0001"},
                            {"id": "p002", "name": "IMG_0001"},
                            {"id": "p003", "name": "2026.12.0001.物理"},
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            chk = check_naming_collisions(res_p, data_root=data_root)
            self.assertFalse(chk["ok"])
            self.assertEqual(chk["duplicates_in_batch"], ["IMG_0001"])
            self.assertIn("IMG_0001", chk["generic_stems"])
            self.assertEqual(chk["colliding_with_m1"], ["2026.12.0001.物理"])

    def test_dataset_staging_incremental_and_lossless_log_merge(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            local_data = root / "local_data"
            cloud_stage = root / "cloud_stage"
            _create_mock_dataset(local_data, "m1", ["2026.12.0001.物理", "2026.12.0002.物理"], img_size=(2200, 1500))

            # 首次推送默认保留原分辨率无损原图，并为 m1 同步 <=1600px 轻量 previews WebP
            info1 = prepare_dataset_staging(local_data, "m1", cloud_stage, max_side=1600)
            self.assertEqual(info1["uploaded_images"], 2)
            self.assertEqual(info1["uploaded_previews"], 2)
            orig_p = cloud_stage / "data" / "m1" / "images" / "2026.12.0001.物理.jpg"
            prev_p = cloud_stage / "data" / "m1" / "previews" / "2026.12.0001.物理.webp"
            with Image.open(orig_p) as im:
                self.assertEqual(im.size, (2200, 1500))
            with Image.open(prev_p) as im:
                self.assertLessEqual(max(im.size), 1600)

            # 增量推送跳过远端已有的图片
            info2 = prepare_dataset_staging(
                local_data, "m1", root / "stage2", existing_remote_stems={"2026.12.0001.物理"}, max_side=1600
            )
            self.assertEqual(info2["uploaded_images"], 1)
            self.assertEqual(info2["skipped_existing_images"], 1)

            # 模拟云端审核追加新事件，无损合回本机不丢本机已有行且去重
            remote_task = cloud_stage / "data" / "m1"
            box_log.append_event(
                "m1",
                "2026.12.0001.物理",
                {"e": "review", "reviewer": "云端协作者", "boxes": [[1, 0.5, 0.5, 0.45, 0.35]]},
                data_root=cloud_stage / "data",
            )
            mres = merge_dataset_logs(local_data, remote_task, "m1")
            self.assertEqual(mres["files_updated"], 1)
            self.assertEqual(mres["events_added"], 1)
            # 重复合并幂等（新增 0 条）
            mres2 = merge_dataset_logs(local_data, remote_task, "m1")
            self.assertEqual(mres2["events_added"], 0)
            st_local = box_log.load_state("m1", "2026.12.0001.物理", data_root=local_data)
            self.assertTrue(st_local["reviewed"])
            self.assertEqual(st_local["reviewer"], "云端协作者")

    def test_feedback_and_results_merge_preserves_local_source_and_creates_backup(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            l_fb = root / "local_fb.json"
            r_fb = root / "remote_fb.json"
            l_fb.write_text(
                json.dumps(
                    {
                        "revision": 2,
                        "items": {
                            "p001": {"label": "已确认", "updated_at": "2026-12-06T12:00:00"},
                            "p002": {"label": "待定", "updated_at": "2026-12-06T11:00:00"},
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            r_fb.write_text(
                json.dumps(
                    {
                        "revision": 5,
                        "items": {
                            "p001": {"label": "旧版本", "updated_at": "2026-12-06T10:00:00"},
                            "p002": {"label": "已订正", "updated_at": "2026-12-06T13:00:00"},
                            "p003": {"label": "已确认", "updated_at": "2026-12-06T13:05:00"},
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            mf = merge_feedback_json(l_fb, r_fb)
            self.assertTrue(mf["changed"])
            self.assertEqual(mf["updated_items"], 2)
            self.assertTrue(Path(mf["backup"]).is_file())
            merged = json.loads(l_fb.read_text(encoding="utf-8"))
            self.assertEqual(merged["items"]["p001"]["label"], "已确认")  # 本地更新的保留
            self.assertEqual(merged["items"]["p002"]["label"], "已订正")  # 远端更新的合入
            self.assertEqual(merged["items"]["p003"]["label"], "已确认")  # 远端新增的合入

            # results.json 合并保留本地 source 路径
            l_res = root / "local_res.json"
            r_res = root / "remote_res.json"
            l_res.write_text(json.dumps({"pages": [{"id": "p001", "source": "C:/orig/p1.jpg", "boxes": [], "items": []}]}), encoding="utf-8")
            r_res.write_text(json.dumps({"pages": [{"id": "p001", "source": "/opt/cloud/p1.jpg", "boxes": [{"cls": 1, "box": [1, 2, 3, 4]}], "items": []}]}), encoding="utf-8")
            mr = merge_results_json(l_res, r_res)
            self.assertTrue(mr["changed"])
            merged_r = json.loads(l_res.read_text(encoding="utf-8"))
            self.assertEqual(merged_r["pages"][0]["source"], "C:/orig/p1.jpg")
            self.assertEqual(len(merged_r["pages"][0]["boxes"]), 1)

    def test_cloud_static_has_zero_raw_emojis(self):
        static_dir = ROOT / "apps" / "cloud" / "static"
        for p in static_dir.iterdir():
            if p.is_file() and p.suffix.lower() in (".html", ".css", ".js"):
                txt = p.read_text(encoding="utf-8")
                self.assertIsNone(EMOJI_RE.search(txt), f"Raw emoji found in {p.name}")


class CloudZeroKnowledgeCryptoTest(unittest.TestCase):
    def test_python_and_pure_js_chacha20_poly1305_interop(self):
        import base64
        import hashlib
        import subprocess
        from apps.cloud import crypto, sync

        dk = crypto.generate_data_key()
        salt = crypto.generate_kdf_salt()
        tok, unlk = crypto.derive_passcode_keys("中文白名单口令X9", salt, 4000)
        env = crypto.seal_key_envelope(dk, unlk)
        raw_img = bytes(range(256)) * 512  # 128 KB
        enc_img = crypto.encrypt_bytes(raw_img, dk)
        self.assertTrue(crypto.is_encrypted_blob(enc_img))
        self.assertEqual(crypto.decrypt_bytes(enc_img, dk), raw_img)

        js_code = """
        const fs = require('fs');
        const nodeCrypto = require('crypto');
        Object.defineProperty(globalThis, 'crypto', {
          value: { getRandomValues: (a) => nodeCrypto.randomFillSync(a) },
          configurable: true
        });
        const CC = require('./apps/cloud/static/cloud_crypto.js');
        const d = JSON.parse(fs.readFileSync(0, 'utf8'));
        (async () => {
          const { loginToken, unlockKey } = await CC.derivePasscodeKeys(d.passcode, d.salt, d.iters);
          if (loginToken !== d.expected_tok) throw new Error('loginToken mismatch');
          const dk = CC.openKeyEnvelope(d.env, unlockKey);
          const enc = CC.base64ToBytes(d.enc_b64);
          const dec = CC.decryptBytes(enc, dk);
          const sha = nodeCrypto.createHash('sha256').update(dec).digest('hex');
          if (sha !== d.raw_sha) throw new Error('sha mismatch');
          enc[enc.length - 1] ^= 0x01;
          let tampered = false;
          try { CC.decryptBytes(enc, dk); } catch (_) { tampered = true; }
          if (!tampered) throw new Error('tamper undetected');
          console.log(JSON.stringify({ ok: true, js_env: CC.sealKeyEnvelope(dk, unlockKey) }));
        })();
        """
        payload = json.dumps({
            "passcode": "中文白名单口令X9",
            "salt": salt,
            "iters": 4000,
            "expected_tok": tok,
            "env": env,
            "enc_b64": base64.b64encode(enc_img).decode("ascii"),
            "raw_sha": hashlib.sha256(raw_img).hexdigest(),
        }).encode("utf-8")
        proc = subprocess.run(["node", "-e", js_code], cwd=str(ROOT), input=payload, capture_output=True, check=True)
        out = json.loads(proc.stdout.decode("utf-8"))
        self.assertTrue(out["ok"])
        self.assertEqual(crypto.open_key_envelope(out["js_env"], unlk), dk)

    def test_zero_knowledge_login_encrypted_media_rotation_and_mem_reocr(self):
        import base64
        import io
        from apps.cloud import crypto, sync

        with tempfile.TemporaryDirectory(prefix="ag_zk_") as td:
            root = Path(td)
            local_src = root / "local_src"
            cloud_root = root / "cloud_root"
            dk = crypto.generate_data_key()

            # 准备本地明文样本：1 个 8904 批次 + m1 训练集（含 splits.csv）
            _create_mock_batch(local_src / "batches", "加密演示批", img_size=(800, 600))
            _create_mock_dataset(local_src / "data", "m1", ["2026.12.0101.物理"], img_size=(2000, 1400))
            (local_src / "data" / "m1" / "splits.csv").write_text("new_name,split\n2026.12.0101.物理,train\n", encoding="utf-8")
            orig_m1_bytes = (local_src / "data" / "m1" / "images" / "2026.12.0101.物理.jpg").read_bytes()

            # 用 data_key 打包到云端目录（VPS 硬盘零明文图片）
            b_info = prepare_batch_staging(local_src / "batches" / "加密演示批", cloud_root, data_key=dk)
            self.assertTrue(b_info["encrypted"])
            batch_img_files = list((cloud_root / "batches" / "加密演示批" / "recognized" / "images").iterdir())
            self.assertTrue(all(f.name.endswith(".enc") for f in batch_img_files))

            d_info = prepare_dataset_staging(local_src / "data", "m1", cloud_root, keep_originals=True, data_key=dk)
            self.assertTrue(d_info["encrypted"])
            self.assertEqual(d_info["uploaded_images"], 1)
            self.assertEqual(d_info["uploaded_previews"], 1)
            self.assertTrue((cloud_root / "data" / "m1" / "splits.csv").is_file())
            enc_orig_p = cloud_root / "data" / "m1" / "images" / "2026.12.0101.物理.jpg.enc"
            self.assertTrue(enc_orig_p.is_file())
            self.assertEqual(crypto.decrypt_bytes(enc_orig_p.read_bytes(), dk), orig_m1_bytes)

            # 启动云端服务并配置零知识双口令信封（含中文管理员口令）
            srv, auth_store, _, _ = make_cloud_server(cloud_root, host="127.0.0.1", port=0)
            bundle = crypto.build_zero_knowledge_bundle(
                admin_code="测试中文特权口令",
                collab_code="ZKHELP88",
                data_key=dk,
                kdf_iters=2000,
            )
            auth_store.configure_zero_knowledge(**bundle)
            auth_store.set_publish(kind="batch", target_id="加密演示批", published=True)
            auth_store.set_publish(kind="task", target_id="m1", published=True)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                def req(method, path, body=None, cookie="", headers=None):
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                    hdrs = {"Accept": "image/webp,image/jpeg,*/*"}
                    if cookie:
                        hdrs["Cookie"] = cookie
                    if headers:
                        hdrs.update(headers)
                    raw = None
                    if body is not None:
                        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                        hdrs["Content-Type"] = "application/json"
                    conn.request(method, path, body=raw, headers=hdrs)
                    resp = conn.getresponse()
                    data = resp.read()
                    hmap = {k.lower(): v for k, v in resp.getheaders()}
                    conn.close()
                    return resp.status, hmap, data

                # 1. 公开接口返回 KDF 参数
                st_p, _, raw_p = req("GET", "/api/cloud/auth-params")
                self.assertEqual(st_p, 200)
                kp = json.loads(raw_p)
                self.assertTrue(kp["crypto_enabled"])
                self.assertEqual(kp["kdf_iters"], 2000)

                # 2. 无效口令走零知识令牌统一返回 401
                bad_tok, _ = crypto.derive_passcode_keys("随便输入中文", kp["kdf_salt"], kp["kdf_iters"])
                st_bad, _, raw_bad = req(
                    "POST",
                    "/api/cloud/login",
                    body={"login_token": bad_tok, "nickname": "路人"},
                    headers={"X-Real-IP": "10.9.0.1"},
                )
                self.assertEqual(st_bad, 401)
                self.assertIn("无效", json.loads(raw_bad).get("error", ""))

                # 3. 管理员中文口令零知识登录成功，本地解开信封拿到 data_key
                adm_tok, adm_unlk = crypto.derive_passcode_keys("测试中文特权口令", kp["kdf_salt"], kp["kdf_iters"])
                st_ok, h_adm, raw_ok = req(
                    "POST",
                    "/api/cloud/login",
                    body={"login_token": adm_tok, "nickname": "管理员"},
                    headers={"X-Real-IP": "10.9.0.1"},
                )
                self.assertEqual(st_ok, 200)
                adm_body = json.loads(raw_ok)
                self.assertEqual(adm_body["role"], "admin")
                self.assertEqual(crypto.open_key_envelope(adm_body["key_envelope"], adm_unlk), dk)
                adm_cookie = h_adm["set-cookie"].split(";", 1)[0]

                # 4. 8904 与 8900 请求图片返回 X-AG-Enc: 1 密文且能无损解密还原为合法图像
                st_rimg, h_rimg, enc_rimg = req("GET", f"/r/{quote('加密演示批', safe='')}/asset/images/p001.jpg", cookie=adm_cookie)
                self.assertEqual(st_rimg, 200)
                self.assertEqual(h_rimg.get("x-ag-enc"), "1")
                self.assertEqual(h_rimg.get("x-ag-mime"), "image/webp")
                with Image.open(io.BytesIO(crypto.decrypt_bytes(enc_rimg, dk))) as dec_im:
                    self.assertEqual(dec_im.size, (800, 600))

                st_aimg, h_aimg, enc_aimg = req("GET", f"/a/m1/img/{quote('2026.12.0101.物理.jpg', safe='')}", cookie=adm_cookie)
                self.assertEqual(st_aimg, 200)
                self.assertEqual(h_aimg.get("x-ag-enc"), "1")
                self.assertEqual(h_aimg.get("x-ag-mime"), "image/webp")
                with Image.open(io.BytesIO(crypto.decrypt_bytes(enc_aimg, dk))) as dec_prev:
                    self.assertLessEqual(max(dec_prev.size), 1600)

                # 5. 零知识轮换协作者口令：不传明文口令且保持同一 data_key
                new_ctok, new_cunlk = crypto.derive_passcode_keys("NEWCOL99", kp["kdf_salt"], kp["kdf_iters"])
                new_cenv = crypto.seal_key_envelope(dk, new_cunlk)
                st_rot, _, _ = req(
                    "POST",
                    "/api/cloud/admin/rotate-code",
                    body={"role": "collab", "new_login_token": new_ctok, "new_envelope": new_cenv, "collab_hint": "NE****"},
                    cookie=adm_cookie,
                )
                self.assertEqual(st_rot, 200)
                st_cl, _, raw_cl = req(
                    "POST",
                    "/api/cloud/login",
                    body={"login_token": new_ctok, "nickname": "新帮手"},
                    headers={"X-Real-IP": "10.9.0.2"},
                )
                self.assertEqual(st_cl, 200)
                self.assertEqual(crypto.open_key_envelope(json.loads(raw_cl)["key_envelope"], new_cunlk), dk)

                # 6. 验证无明文整页图时，re_ocr_subbox 可通过前端内存裁切 crop_image_b64 正常调 VLM
                from apps.review.server import ReviewStore

                rstore = ReviewStore(cloud_root / "batches" / "加密演示批" / "recognized")
                # 写入一个含填空大框的 item
                res_p = rstore.folder / "results.json"
                rj = json.loads(res_p.read_text(encoding="utf-8"))
                rj["pages"][0]["items"] = [{
                    "id": "p001_fill_1",
                    "type": "fill",
                    "number": "13",
                    "box": [10, 10, 200, 120],
                    "transcription": {"question_number": "13", "answers": {"无小题号": {"1": "旧答案"}}},
                }]
                res_p.write_text(json.dumps(rj, ensure_ascii=False), encoding="utf-8")
                crop_buf = io.BytesIO()
                Image.new("RGB", (120, 60), (255, 255, 255)).save(crop_buf, format="JPEG")
                crop_b64 = base64.b64encode(crop_buf.getvalue()).decode("ascii")

                class _FakeVlm:
                    def transcribe_subbox(self, im, *, question_number="", targets=None):
                        assert im.size == (120, 60)
                        return {"values": {"无小题号:1": "新答案42"}, "usage": {"prompt_tokens": 10, "completion_tokens": 5}}

                re_out = rstore.re_ocr_subbox(
                    page_id="p001",
                    item_id="p001_fill_1",
                    subbox=[20, 20, 140, 80],
                    targets=[{"sub": "无小题号", "blank": "1"}],
                    client_factory=lambda _f: _FakeVlm(),
                    crop_image_b64=crop_b64,
                )
                self.assertEqual(re_out["values"].get("无小题号:1"), "新答案42")
            finally:
                srv.shutdown()
                srv.server_close()

    def test_task_scoped_passcodes_and_direct_landing(self):
        from apps.cloud import crypto, sync
        from apps.cloud.sync import prepare_batch_staging, prepare_dataset_staging

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            local_src = root / "local_src"
            cloud_root = root / "cloud_data"
            _create_mock_batch(local_src / "batches", "物理一模")
            _create_mock_dataset(local_src / "data", "m1", ["2026.12.0101.物理"])
            _create_mock_dataset(local_src / "data", "m4", ["2026.12.0102.物理.填空1"])

            dk = crypto.generate_data_key()
            prepare_batch_staging(local_src / "batches" / "物理一模", cloud_root, data_key=dk)
            prepare_dataset_staging(local_src / "data", "m1", cloud_root, keep_originals=True, data_key=dk)
            prepare_dataset_staging(local_src / "data", "m4", cloud_root, keep_originals=True, data_key=dk)

            srv, auth_store, _, _ = make_cloud_server(cloud_root, host="127.0.0.1", port=0)
            bundle = crypto.build_zero_knowledge_bundle(
                admin_code="ADMIN999",
                collab_code="BACKUP88",
                data_key=dk,
                kdf_iters=2000,
            )
            auth_store.configure_zero_knowledge(**bundle)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                def req(method, path, body=None, cookie="", headers=None):
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                    hdrs = {"Accept": "application/json,*/*"}
                    if cookie:
                        hdrs["Cookie"] = cookie
                    if headers:
                        hdrs.update(headers)
                    raw = None
                    if body is not None:
                        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                        hdrs["Content-Type"] = "application/json"
                    conn.request(method, path, body=raw, headers=hdrs)
                    resp = conn.getresponse()
                    data = resp.read()
                    hmap = {k.lower(): v for k, v in resp.getheaders()}
                    conn.close()
                    return resp.status, hmap, data

                _, _, raw_p = req("GET", "/api/cloud/auth-params")
                kp = json.loads(raw_p)

                # 1. 管理员登录
                adm_tok, _ = crypto.derive_passcode_keys("ADMIN999", kp["kdf_salt"], kp["kdf_iters"])
                st_adm, h_adm, _ = req("POST", "/api/cloud/login", body={"login_token": adm_tok, "nickname": "老师"})
                self.assertEqual(st_adm, 200)
                adm_cookie = h_adm["set-cookie"].split(";", 1)[0]

                # 2. 给 m4 派发零知识专属任务口令（冲突检测：不能与通用口令 BACKUP88 冲突）
                dup_tok, dup_unlk = crypto.derive_passcode_keys("BACKUP88", kp["kdf_salt"], kp["kdf_iters"])
                st_dup, _, _ = req(
                    "POST",
                    "/api/cloud/admin/task-code",
                    body={
                        "kind": "task",
                        "id": "m4",
                        "login_token": dup_tok,
                        "envelope": crypto.seal_key_envelope(dk, dup_unlk),
                        "hint": "BA****",
                    },
                    cookie=adm_cookie,
                )
                self.assertEqual(st_dup, 400)

                m4_tok, m4_unlk = crypto.derive_passcode_keys("M4TASK77", kp["kdf_salt"], kp["kdf_iters"])
                st_set, _, raw_set = req(
                    "POST",
                    "/api/cloud/admin/task-code",
                    body={
                        "kind": "task",
                        "id": "m4",
                        "login_token": m4_tok,
                        "envelope": crypto.seal_key_envelope(dk, m4_unlk),
                        "hint": "M4****",
                    },
                    cookie=adm_cookie,
                )
                self.assertEqual(st_set, 200)
                self.assertTrue(json.loads(raw_set)["enabled"])

                # 3. 协作者用 m4 专属口令登录 -> 直接解开 data_key，返回直达开审 URL
                st_m4l, h_m4, raw_m4l = req(
                    "POST",
                    "/api/cloud/login",
                    body={"login_token": m4_tok, "nickname": "小王"},
                    headers={"X-Real-IP": "10.9.1.1"},
                )
                self.assertEqual(st_m4l, 200)
                m4_login = json.loads(raw_m4l)
                self.assertEqual(m4_login["role"], "collab")
                self.assertEqual(m4_login["scope_kind"], "task")
                self.assertEqual(m4_login["scope_id"], "m4")
                self.assertTrue(m4_login["direct_only"])
                self.assertEqual(m4_login["landing_url"], "/a/m4/?filter=pending&auto_claim=1")
                self.assertEqual(crypto.open_key_envelope(m4_login["key_envelope"], m4_unlk), dk)
                m4_cookie = h_m4["set-cookie"].split(";", 1)[0]

                # 访问 / 自动 302 跳回直达开审页
                st_root, h_root, _ = req("GET", "/", cookie=m4_cookie)
                self.assertEqual(st_root, 302)
                self.assertEqual(h_root.get("location"), "/a/m4/?filter=pending&auto_claim=1")

                # 严格隔离：仅能访问 m4，访问 m1 和 物理一模均 403
                self.assertEqual(req("GET", "/a/m4/api/list", cookie=m4_cookie)[0], 200)
                self.assertEqual(req("GET", "/a/m1/api/list", cookie=m4_cookie)[0], 403)
                self.assertEqual(req("GET", f"/r/{quote('物理一模', safe='')}/api/state", cookie=m4_cookie)[0], 403)

                # 改署名不破坏作用域隔离
                st_nk, h_nk, _ = req("POST", "/api/cloud/nickname", body={"nickname": "王同学"}, cookie=m4_cookie)
                self.assertEqual(st_nk, 200)
                m4_cookie_2 = h_nk["set-cookie"].split(";", 1)[0]
                self.assertEqual(req("GET", "/a/m4/api/list", cookie=m4_cookie_2)[0], 200)
                self.assertEqual(req("GET", "/a/m1/api/list", cookie=m4_cookie_2)[0], 403)

                # 4. 吊销 m4 专属口令 -> 现有会话立刻 401 失效，且旧口令不能再登录
                self.assertEqual(
                    req("POST", "/api/cloud/admin/task-code/revoke", body={"kind": "task", "id": "m4"}, cookie=adm_cookie)[0],
                    200,
                )
                self.assertEqual(req("GET", "/a/m4/api/list", cookie=m4_cookie_2)[0], 401)
                self.assertEqual(
                    req("POST", "/api/cloud/login", body={"login_token": m4_tok}, headers={"X-Real-IP": "10.9.1.2"})[0],
                    401,
                )

                # 5. 通用候补口令直达逻辑：0 项 -> /；1 项 -> 直达；2 项 -> /
                bk_tok, _ = crypto.derive_passcode_keys("BACKUP88", kp["kdf_salt"], kp["kdf_iters"])
                st_b0, h_b0, raw_b0 = req(
                    "POST",
                    "/api/cloud/login",
                    body={"login_token": bk_tok},
                    headers={"X-Real-IP": "10.9.1.3"},
                )
                self.assertEqual(st_b0, 200)
                self.assertEqual(json.loads(raw_b0)["landing_url"], "/")
                bk_cookie = h_b0["set-cookie"].split(";", 1)[0]
                self.assertEqual(req("GET", "/", cookie=bk_cookie)[0], 200)

                # 仅开放 1 项（物理一模）-> 通用口令自动直达 /r/物理一模/
                auth_store.set_publish(kind="batch", target_id="物理一模", published=True)
                st_b1, h_b1, _ = req("GET", "/", cookie=bk_cookie)
                self.assertEqual(st_b1, 302)
                self.assertEqual(h_b1.get("location"), f"/r/{quote('物理一模', safe='')}/")

                # 再开放第 2 项（m1）-> 回到极简选单 /
                auth_store.set_publish(kind="task", target_id="m1", published=True)
                self.assertEqual(req("GET", "/", cookie=bk_cookie)[0], 200)

                # 6. 回归保护：零知识配置下重启服务 / 调用 ensure_initialized 绝不能覆盖密钥信封或重置口令
                before_cfg = json.loads((cloud_root / "cloud_config.json").read_text(encoding="utf-8"))
                reinit = auth_store.ensure_initialized()
                self.assertFalse(reinit["created"])
                after_cfg = json.loads((cloud_root / "cloud_config.json").read_text(encoding="utf-8"))
                self.assertEqual(before_cfg["kdf_salt"], after_cfg["kdf_salt"])
                self.assertEqual(before_cfg["admin_envelope"], after_cfg["admin_envelope"])
                self.assertEqual(before_cfg["collab_envelope"], after_cfg["collab_envelope"])
                self.assertTrue(after_cfg["crypto_enabled"])
            finally:
                srv.shutdown()
                srv.server_close()

    def test_dataset_batch_scoped_m1_m4_dispatch_and_isolation(self):
        """验证按试卷批次 × M1~M4 聚合统计、零知识批次切片口令直达、严格跨批次 403 隔离与共享页锁。"""
        from apps.cloud import crypto, sync

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cloud_root = root / "cloud_data"
            local_src = root / "local_src"
            _create_mock_dataset(
                local_src / "data",
                "m1",
                ["2026.10.0001.物理", "2026.7.474.物理", "20261115_物理_0001", "20261115_物理_0002"],
            )
            _create_mock_dataset(
                local_src / "data",
                "m4",
                ["2026.7.002.物理.填空题区.单题1", "20261127_物理_0001.填空题区.单题1"],
            )
            # 写入 manifest.csv：包含 2026.7_misc、20261115_物理、2026.7_rebuild_v1 与 20261127
            (local_src / "data" / "m1" / "manifest.csv").write_text(
                "new_name,batch,subject\n"
                "2026.10.0001.物理,2026.10,物理\n"
                "2026.7.474.物理,2026.7_misc,物理\n"
                "20261115_物理_0001,20261115_物理,物理\n"
                "20261115_物理_0002,20261115_物理,物理\n",
                encoding="utf-8",
            )
            (local_src / "data" / "m4" / "manifest.csv").write_text(
                "new_name,batch,subject\n"
                "2026.7.002.物理.填空题区.单题1,2026.7_rebuild_v1,物理\n"
                "20261127_物理_0001.填空题区.单题1,20261127,物理\n",
                encoding="utf-8",
            )
            # 将 2026.10.0001.物理 与 2026.7.002.物理.填空题区.单题1 标为已审，便于验证待审/归档排序
            from training import box_log

            box_log.append_event("m1", "2026.10.0001.物理", {"e": "review", "boxes": [[0, 0.5, 0.1, 0.4, 0.1]], "reviewer": "主机"}, data_root=local_src / "data")
            box_log.sync_progress("m1", "2026.10.0001.物理", data_root=local_src / "data")
            box_log.append_event("m4", "2026.7.002.物理.填空题区.单题1", {"e": "review", "boxes": [[9, 0.5, 0.5, 0.3, 0.1]], "reviewer": "主机"}, data_root=local_src / "data")
            box_log.sync_progress("m4", "2026.7.002.物理.填空题区.单题1", data_root=local_src / "data")

            dk = crypto.generate_data_key()
            sync.prepare_dataset_staging(local_src / "data", "m1", cloud_root, data_key=dk)
            sync.prepare_dataset_staging(local_src / "data", "m4", cloud_root, data_key=dk)

            srv, auth_store, _reg, _ = make_cloud_server(cloud_root, host="127.0.0.1", port=0)
            kdf_salt = "bc" * 16
            adm_tok, adm_unlk = crypto.derive_passcode_keys("AdminPass99", kdf_salt, 2000)
            col_tok, col_unlk = crypto.derive_passcode_keys("BACKUP77", kdf_salt, 2000)
            auth_store.configure_zero_knowledge(
                kdf_salt=kdf_salt,
                kdf_iters=2000,
                admin_login_token=adm_tok,
                admin_envelope=crypto.seal_key_envelope(dk, adm_unlk),
                collab_login_token=col_tok,
                collab_envelope=crypto.seal_key_envelope(dk, col_unlk),
                collab_hint="BA****",
            )

            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            port = srv.server_address[1]

            def req(method, path, body=None, cookie="", headers=None):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                hdrs = dict(headers or {})
                if cookie:
                    hdrs["Cookie"] = cookie
                data = None
                if body is not None:
                    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                    hdrs["Content-Type"] = "application/json"
                conn.request(method, path, body=data, headers=hdrs)
                resp = conn.getresponse()
                raw = resp.read()
                resp_hdrs = {k.lower(): v for k, v in resp.getheaders()}
                conn.close()
                return resp.status, resp_hdrs, raw

            try:
                st_a, h_a, _ = req("POST", "/api/cloud/login", body={"login_token": adm_tok, "nickname": "老师"})
                self.assertEqual(st_a, 200)
                adm_cookie = h_a["set-cookie"].split(";", 1)[0]

                # 1. 管理员总览按试卷批次聚合 M1~M4
                st_ov, _, raw_ov = req("GET", "/api/cloud/overview", cookie=adm_cookie)
                self.assertEqual(st_ov, 200)
                ov = json.loads(raw_ov)
                ds_batches = {b["batch_id"]: b for b in ov["dataset_batches"]}
                self.assertIn("20261115_物理", ds_batches)
                self.assertIn("20261127_物理", ds_batches)
                self.assertIn("2026.7_misc", ds_batches)
                self.assertIn("2026.10", ds_batches)
                self.assertIn("2026.7", ds_batches)
                self.assertEqual(ds_batches["20261115_物理"]["stages"]["m1"]["total"], 2)
                self.assertEqual(ds_batches["20261115_物理"]["stages"]["m1"]["pending"], 2)
                self.assertIsNone(ds_batches["20261115_物理"]["stages"]["m2"])
                self.assertEqual(ds_batches["20261127_物理"]["stages"]["m4"]["total"], 1)
                self.assertEqual(ds_batches["2026.7"]["stages"]["m4"]["reviewed"], 1)
                # 有待审批次排在全审归档批次之前
                ids_order = [b["batch_id"] for b in ov["dataset_batches"]]
                self.assertLess(ids_order.index("20261115_物理"), ids_order.index("2026.10"))

                # 2. 为不存在的批次签发口令 -> 404
                bad_tok, bad_unlk = crypto.derive_passcode_keys("NOPE1234", kdf_salt, 2000)
                st_404, _, _ = req(
                    "POST",
                    "/api/cloud/admin/task-code",
                    body={
                        "kind": "task",
                        "id": "m1@不存在的批次",
                        "login_token": bad_tok,
                        "envelope": crypto.seal_key_envelope(dk, bad_unlk),
                        "hint": "NO****",
                    },
                    cookie=adm_cookie,
                )
                self.assertEqual(st_404, 404)

                # 3. 为 m1@20261115_物理 签发零知识专属口令
                target_id = "m1@20261115_物理"
                enc_target = quote(target_id, safe="")
                p_tok, p_unlk = crypto.derive_passcode_keys("PHYS1115", kdf_salt, 2000)
                st_set, _, raw_set = req(
                    "POST",
                    "/api/cloud/admin/task-code",
                    body={
                        "kind": "task",
                        "id": target_id,
                        "login_token": p_tok,
                        "envelope": crypto.seal_key_envelope(dk, p_unlk),
                        "hint": "PH****",
                    },
                    cookie=adm_cookie,
                )
                self.assertEqual(st_set, 200)
                self.assertTrue(json.loads(raw_set)["enabled"])

                # 4. 协作者登录 -> 直达 /a/m1%4020261115_%E7%89%A9%E7%90%86/?filter=pending&auto_claim=1
                st_cl, h_cl, raw_cl = req(
                    "POST",
                    "/api/cloud/login",
                    body={"login_token": p_tok, "nickname": "审卷员A"},
                    headers={"X-Real-IP": "10.9.2.1"},
                )
                self.assertEqual(st_cl, 200)
                cl_data = json.loads(raw_cl)
                self.assertTrue(cl_data["direct_only"])
                self.assertEqual(cl_data["scope_kind"], "task")
                self.assertEqual(cl_data["scope_id"], target_id)
                self.assertEqual(cl_data["landing_url"], f"/a/{enc_target}/?filter=pending&auto_claim=1")
                self.assertEqual(crypto.open_key_envelope(cl_data["key_envelope"], p_unlk), dk)
                cl_cookie = h_cl["set-cookie"].split(";", 1)[0]

                # HTML 注入应含批次标签与前缀，且 /api/list 返回 data="m1"（保证 8900 正确识别 M1 类别）与仅本批 2 张图
                st_html, _, raw_html = req("GET", f"/a/{enc_target}/", cookie=cl_cookie)
                self.assertEqual(st_html, 200)
                self.assertIn("20261115_物理 · M1", raw_html.decode("utf-8"))

                st_lst, _, raw_lst = req("GET", f"/a/{enc_target}/api/list", cookie=cl_cookie)
                self.assertEqual(st_lst, 200)
                lst = json.loads(raw_lst)
                self.assertEqual(lst["data"], "m1")
                self.assertEqual(lst["batch_filter"], "20261115_物理")
                self.assertEqual([x["stem"] for x in lst["items"]], ["20261115_物理_0001", "20261115_物理_0002"])

                # 5. 严格跨批次安全隔离（整库 /a/m1/、其他批次、跨批次读图/读标/提交均 403）
                self.assertEqual(req("GET", "/a/m1/api/list", cookie=cl_cookie)[0], 403)
                self.assertEqual(req("GET", f"/a/{quote('m1@2026.10', safe='')}/api/list", cookie=cl_cookie)[0], 403)
                self.assertEqual(req("GET", f"/a/{enc_target}/img/{quote('2026.10.0001.物理.jpg', safe='')}", cookie=cl_cookie)[0], 403)
                self.assertEqual(req("GET", f"/a/{enc_target}/api/label?stem={quote('2026.10.0001.物理', safe='')}", cookie=cl_cookie)[0], 403)
                self.assertEqual(
                    req("POST", f"/a/{enc_target}/api/review", body={"stem": "2026.10.0001.物理", "text": ""}, cookie=cl_cookie)[0],
                    403,
                )

                # 6. 本批内正常领图 + 加密读图 + 提交审核 + 共享锁互斥
                st_claim, _, raw_claim = req("POST", f"/a/{enc_target}/api/claim", body={"client_id": "c1", "user": "审卷员A"}, cookie=cl_cookie)
                self.assertEqual(st_claim, 200)
                claimed_stem = json.loads(raw_claim)["stem"]
                self.assertEqual(claimed_stem, "20261115_物理_0001")

                # 管理员在整库 /a/m1/ 尝试抢同一张图会被共享锁 409 拦截
                st_adm_acq, _, _ = req(
                    "POST",
                    "/a/m1/api/acquire",
                    body={"stem": "20261115_物理_0001", "client_id": "adm1", "user": "老师"},
                    cookie=adm_cookie,
                )
                self.assertEqual(st_adm_acq, 409)

                # 本批图片可读并可端侧解密
                st_img, h_img, raw_img = req("GET", f"/a/{enc_target}/img/{quote(claimed_stem + '.jpg', safe='')}", cookie=cl_cookie)
                self.assertEqual(st_img, 200)
                self.assertEqual(h_img.get("x-ag-enc"), "1")
                self.assertGreater(len(crypto.decrypt_bytes(raw_img, dk)), 50)

                # 本批提交审核成功，统计精确降至待审 1 张
                st_rev, _, _ = req(
                    "POST",
                    f"/a/{enc_target}/api/review",
                    body={"stem": claimed_stem, "text": "0 0.5 0.1 0.4 0.1", "client_id": "c1"},
                    cookie=cl_cookie,
                )
                self.assertEqual(st_rev, 200)
                st_stats, _, raw_stats = req("GET", f"/a/{enc_target}/api/stats", cookie=cl_cookie)
                self.assertEqual(st_stats, 200)
                self.assertEqual(json.loads(raw_stats)["counts"]["pending"], 1)

                # 7. 吊销批次口令 -> 立刻 401
                self.assertEqual(
                    req("POST", "/api/cloud/admin/task-code/revoke", body={"kind": "task", "id": target_id}, cookie=adm_cookie)[0],
                    200,
                )
                self.assertEqual(req("GET", f"/a/{enc_target}/api/list", cookie=cl_cookie)[0], 401)

                # 8. 通用候补通道开放单一批次切片 -> 登录通用口令直达该批次
                auth_store.set_publish(kind="task", target_id=target_id, published=True)
                st_bk, _, raw_bk = req("POST", "/api/cloud/login", body={"login_token": col_tok}, headers={"X-Real-IP": "10.9.2.2"})
                self.assertEqual(st_bk, 200)
                self.assertEqual(json.loads(raw_bk)["landing_url"], f"/a/{enc_target}/?filter=pending&auto_claim=1")
            finally:
                srv.shutdown()
                srv.server_close()

    def test_subject_scoped_dispatch_and_admin_box_free_gallery(self):
        """验证中文总表元数据展示、按「批次×学科×阶段」精准派发隔离，以及管理员专属无标框纯净看图解密。"""
        from apps.cloud import crypto, sync
        from engine import data_catalog

        with tempfile.TemporaryDirectory(prefix="ag_gal_subj_") as td:
            root = Path(td)
            cloud_root = root / "cloud_data"
            local_src = root / "local_src"
            stems_m1 = [
                "B003_20261021_政治_0001",
                "B003_20261021_历史_0001",
                "B004_20261207_物理_0001",
            ]
            _create_mock_dataset(local_src / "data", "m1", stems_m1)
            data_catalog.write_batches_meta(
                [
                    {
                        "批次编号": "B003",
                        "显示名称": "2026年10月全学科扫描卷",
                        "入库日期": "2026-10-21",
                        "入库时间": "2026-10-21 14:06:00",
                        "采集时间段": "2026-10-13 ~ 2026-10-14",
                        "来源方式": "高速扫描仪",
                        "用途": "训练主库",
                        "说明": "全科扫描测试",
                    },
                    {
                        "批次编号": "B004",
                        "显示名称": "2026年11月物理手机拍照卷",
                        "入库日期": "2026-12-07",
                        "入库时间": "2026-12-07 12:45:00",
                        "采集时间段": "2026-11-15 20:12 ~ 21:33",
                        "来源方式": "手机拍照",
                        "用途": "训练主库",
                        "说明": "手机实拍测试",
                    },
                ],
                data_root=local_src / "data",
            )
            data_catalog.write_catalog(
                [
                    {
                        "图名": "B003_20261021_政治_0001",
                        "批次": "B003",
                        "学科": "政治",
                        "采集时间": "2026-10-14 09:00:00",
                        "入库时间": "2026-10-21 14:06:00",
                        "来源方式": "高速扫描仪",
                        "扫描小节": "20261014090000",
                        "正反面": "A面",
                        "宽": "800",
                        "高": "600",
                        "文件指纹": "fp1",
                        "重复于": "",
                        "含M1原图": "是",
                        "原始来源": "sn_道德与法治.jpg",
                        "原图名": "2026.10.2001.政史",
                        "备注": "",
                    },
                    {
                        "图名": "B003_20261021_历史_0001",
                        "批次": "B003",
                        "学科": "历史",
                        "采集时间": "2026-10-14 09:01:00",
                        "入库时间": "2026-10-21 14:06:00",
                        "来源方式": "高速扫描仪",
                        "扫描小节": "20261014090000",
                        "正反面": "B面",
                        "宽": "800",
                        "高": "600",
                        "文件指纹": "fp2",
                        "重复于": "",
                        "含M1原图": "是",
                        "原始来源": "sn_历史.jpg",
                        "原图名": "2026.10.2002.政史",
                        "备注": "",
                    },
                    {
                        "图名": "B004_20261207_物理_0001",
                        "批次": "B004",
                        "学科": "物理",
                        "采集时间": "2026-11-15 20:15:00",
                        "入库时间": "2026-12-07 12:45:00",
                        "来源方式": "手机拍照",
                        "扫描小节": "",
                        "正反面": "",
                        "宽": "800",
                        "高": "600",
                        "文件指纹": "fp3",
                        "重复于": "",
                        "含M1原图": "是",
                        "原始来源": "IMG_20261115.jpg",
                        "原图名": "20261115_物理_0001",
                        "备注": "",
                    },
                ],
                data_root=local_src / "data",
            )

            dk = crypto.generate_data_key()
            sync.prepare_dataset_staging(local_src / "data", "m1", cloud_root, data_key=dk)
            self.assertTrue((cloud_root / "data" / "catalog.csv").is_file())
            self.assertTrue((cloud_root / "data" / "batches_meta.json").is_file())

            srv, auth_store, _reg, _ = make_cloud_server(cloud_root, host="127.0.0.1", port=0)
            kdf_salt = "de" * 16
            adm_tok, adm_unlk = crypto.derive_passcode_keys("AdminGal88", kdf_salt, 2000)
            col_tok, col_unlk = crypto.derive_passcode_keys("BackupGal77", kdf_salt, 2000)
            auth_store.configure_zero_knowledge(
                kdf_salt=kdf_salt,
                kdf_iters=2000,
                admin_login_token=adm_tok,
                admin_envelope=crypto.seal_key_envelope(dk, adm_unlk),
                collab_login_token=col_tok,
                collab_envelope=crypto.seal_key_envelope(dk, col_unlk),
                collab_hint="Ba****",
            )

            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            port = srv.server_address[1]

            def req(method, path, body=None, cookie="", headers=None):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                hdrs = dict(headers or {})
                if cookie:
                    hdrs["Cookie"] = cookie
                data = None
                if body is not None:
                    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                    hdrs["Content-Type"] = "application/json"
                conn.request(method, path, body=data, headers=hdrs)
                resp = conn.getresponse()
                raw = resp.read()
                resp_hdrs = {k.lower(): v for k, v in resp.getheaders()}
                conn.close()
                return resp.status, resp_hdrs, raw

            try:
                st_a, h_a, _ = req("POST", "/api/cloud/login", body={"login_token": adm_tok, "nickname": "管理员"})
                self.assertEqual(st_a, 200)
                adm_cookie = h_a["set-cookie"].split(";", 1)[0]

                # 1. 总览应带中文显示名、入库/采集时间、来源方式，且 B004 排在 B003 之前，B003 拆出政治与历史
                st_ov, _, raw_ov = req("GET", "/api/cloud/overview", cookie=adm_cookie)
                self.assertEqual(st_ov, 200)
                ov = json.loads(raw_ov)
                ids = [b["batch_id"] for b in ov["dataset_batches"]]
                self.assertEqual(ids, ["B004", "B003"])
                b3 = ov["dataset_batches"][1]
                self.assertEqual(b3["display_name"], "2026年10月全学科扫描卷")
                self.assertEqual(b3["ingested_date"], "2026-10-21")
                self.assertEqual(b3["source_type"], "高速扫描仪")
                self.assertEqual([s["subject"] for s in b3["subjects"]], ["政治", "历史"])

                # 2. 派发「批次×学科×阶段」专属口令 m1@B003:政治
                tid = "m1@B003:政治"
                enc_tid = quote(tid, safe="")
                pol_tok, pol_unlk = crypto.derive_passcode_keys("POL2026", kdf_salt, 2000)
                st_tc, _, _ = req(
                    "POST",
                    "/api/cloud/admin/task-code",
                    body={
                        "kind": "task",
                        "id": tid,
                        "login_token": pol_tok,
                        "envelope": crypto.seal_key_envelope(dk, pol_unlk),
                        "hint": "PO****",
                    },
                    cookie=adm_cookie,
                )
                self.assertEqual(st_tc, 200)

                # 协作者登录 -> 仅见 B003 的政治卷；访问同批次历史卷、其他批次或纯净看图一律 403
                st_cl, h_cl, raw_cl = req("POST", "/api/cloud/login", body={"login_token": pol_tok, "nickname": "政治审卷"}, headers={"X-Real-IP": "10.9.3.1"})
                self.assertEqual(st_cl, 200)
                self.assertEqual(json.loads(raw_cl)["landing_url"], f"/a/{enc_tid}/?filter=pending&auto_claim=1")
                cl_cookie = h_cl["set-cookie"].split(";", 1)[0]

                st_l, _, raw_l = req("GET", f"/a/{enc_tid}/api/list", cookie=cl_cookie)
                self.assertEqual(st_l, 200)
                lst = json.loads(raw_l)
                self.assertEqual(lst["data"], "m1")
                self.assertEqual(lst["subject_filter"], "政治")
                self.assertEqual([x["stem"] for x in lst["items"]], ["B003_20261021_政治_0001"])

                # 同批次不同学科（历史）读图/读标/提交均 403
                self.assertEqual(req("GET", f"/a/{enc_tid}/img/{quote('B003_20261021_历史_0001.jpg', safe='')}", cookie=cl_cookie)[0], 403)
                self.assertEqual(req("GET", f"/a/{enc_tid}/api/label?stem={quote('B003_20261021_历史_0001', safe='')}", cookie=cl_cookie)[0], 403)
                self.assertEqual(req("GET", f"/a/{quote('m1@B003', safe='')}/api/list", cookie=cl_cookie)[0], 403)
                self.assertEqual(req("GET", f"/a/{quote('m1@B003:历史', safe='')}/api/list", cookie=cl_cookie)[0], 403)
                # 协作者禁止访问纯净看图页与接口
                self.assertEqual(req("GET", "/gallery/B003/", cookie=cl_cookie)[0], 403)
                self.assertEqual(req("GET", "/api/cloud/gallery/B003", cookie=cl_cookie)[0], 403)

                # 3. 管理员访问纯净看图页 + 列表 + 密文预览/无损原图解密 + 跨批次防串图 403
                st_gh, _, raw_gh = req("GET", "/gallery/B003/", cookie=adm_cookie)
                self.assertEqual(st_gh, 200)
                self.assertIn("纯净看图", raw_gh.decode("utf-8"))

                st_ga, _, raw_ga = req("GET", "/api/cloud/gallery/B003?stage=m1", cookie=adm_cookie)
                self.assertEqual(st_ga, 200)
                ga = json.loads(raw_ga)
                self.assertEqual(ga["batch"]["display_name"], "2026年10月全学科扫描卷")
                self.assertEqual(ga["total"], 2)
                self.assertEqual({x["subject"] for x in ga["items"]}, {"政治", "历史"})

                st_gi, h_gi, raw_gi = req("GET", ga["items"][0]["preview_url"], cookie=adm_cookie)
                self.assertEqual(st_gi, 200)
                self.assertEqual(h_gi.get("x-ag-enc"), "1")
                self.assertGreater(len(crypto.decrypt_bytes(raw_gi, dk)), 50)

                st_gf, h_gf, raw_gf = req("GET", ga["items"][0]["full_url"], cookie=adm_cookie)
                self.assertEqual(st_gf, 200)
                self.assertEqual(h_gf.get("x-ag-enc"), "1")
                self.assertGreater(len(crypto.decrypt_bytes(raw_gf, dk)), 50)

                # 通过 B003 画廊接口请求 B004 图片 -> 403
                self.assertEqual(
                    req("GET", f"/api/cloud/gallery/B003/img/{quote('B004_20261207_物理_0001', safe='')}?stage=m1", cookie=adm_cookie)[0],
                    403,
                )
            finally:
                srv.shutdown()
                srv.server_close()

    def test_multi_assignment_range_isolation_and_independent_revocation(self):
        """同批次多人独立派发工单：编号区间 1~2 与 3~4 严格 403 隔离、默认署名、范围预览与各自独立吊销。"""
        from apps.cloud import crypto
        from engine import data_catalog

        with tempfile.TemporaryDirectory(prefix="ag_assign_range_") as td:
            root = Path(td)
            local_data = root / "local_data"
            cloud_root = root / "cloud"
            stems = [f"B004_20261207_物理_{i:04d}" for i in range(1, 5)]
            _create_mock_dataset(local_data, "m1", stems, img_size=(1200, 900))
            data_catalog.write_catalog(
                [
                    {
                        "图名": s,
                        "批次": "B004",
                        "学科": "物理",
                        "采集时间": "2026-11-15 20:12",
                        "入库时间": "2026-12-07 10:00",
                        "来源方式": "手机拍照",
                        "扫描小节": "",
                        "正反面": "",
                        "宽": "1200",
                        "高": "900",
                        "文件指纹": f"h_{idx}",
                        "重复于": "",
                        "含M1原图": "是",
                        "原始来源": "",
                        "原图名": "",
                        "备注": "",
                    }
                    for idx, s in enumerate(stems, 1)
                ],
                data_root=local_data,
            )

            dk = crypto.generate_data_key()
            salt = crypto.generate_kdf_salt()
            prepare_dataset_staging(local_data, "m1", cloud_root, max_side=800, data_key=dk)
            srv, auth_store, _, _ = make_cloud_server(cloud_root, host="127.0.0.1", port=0)
            adm_tok, adm_uk = crypto.derive_passcode_keys("ADMINRANGE9", salt, 2000)
            col_tok, col_uk = crypto.derive_passcode_keys("COLLABRANGE9", salt, 2000)
            auth_store.configure_zero_knowledge(
                kdf_salt=salt,
                kdf_iters=2000,
                admin_login_token=adm_tok,
                admin_envelope=crypto.seal_key_envelope(dk, adm_uk),
                collab_login_token=col_tok,
                collab_envelope=crypto.seal_key_envelope(dk, col_uk),
                collab_hint="CO****",
            )
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                def req(method, path, *, body=None, cookie="", headers=None):
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                    hdrs = dict(headers or {})
                    if cookie:
                        hdrs["Cookie"] = cookie
                    raw = None
                    if body is not None:
                        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                        hdrs.setdefault("Content-Type", "application/json")
                    conn.request(method, path, body=raw, headers=hdrs)
                    resp = conn.getresponse()
                    data = resp.read()
                    rh = {k.lower(): v for k, v in resp.getheaders()}
                    conn.close()
                    return resp.status, rh, data

                st_a, h_a, _ = req("POST", "/api/cloud/login", body={"login_token": adm_tok, "nickname": "管理员"}, headers={"X-Real-IP": "10.10.1.1"})
                self.assertEqual(st_a, 200)
                adm_cookie = h_a["set-cookie"].split(";", 1)[0]

                # 1. 范围预览接口
                st_pv, _, raw_pv = req("GET", "/api/cloud/admin/scope-preview?stage=m1&batch=B004&range_start=1&range_end=2", cookie=adm_cookie)
                self.assertEqual(st_pv, 200)
                pv = json.loads(raw_pv)
                self.assertEqual(pv["total_in_scope"], 4)
                self.assertEqual(pv["range_total"], 2)
                self.assertEqual(pv["first_stem"], stems[0])
                self.assertEqual(pv["last_stem"], stems[1])
                self.assertEqual(pv["suggested_next_start"], 1)

                # 2. 同批次创建两个独立区间派发工单：小王 (1~2)、小李 (3~4)
                w_tok, w_uk = crypto.derive_passcode_keys("WANG0001", salt, 2000)
                st_w, _, raw_w = req(
                    "POST",
                    "/api/cloud/admin/assignments",
                    body={
                        "kind": "task",
                        "target_id": "m1@B004",
                        "range_start": 1,
                        "range_end": 2,
                        "assignee": "小王",
                        "note": "前两张",
                        "login_token": w_tok,
                        "envelope": crypto.seal_key_envelope(dk, w_uk),
                        "hint": "WA****",
                    },
                    cookie=adm_cookie,
                )
                self.assertEqual(st_w, 200)
                asg_w = json.loads(raw_w)
                aid_w = asg_w["id"]

                # 续接下一段建议值应变为 3
                st_pv2, _, raw_pv2 = req("GET", "/api/cloud/admin/scope-preview?stage=m1&batch=B004", cookie=adm_cookie)
                self.assertEqual(st_pv2, 200)
                self.assertEqual(json.loads(raw_pv2)["suggested_next_start"], 3)

                l_tok, l_uk = crypto.derive_passcode_keys("LI000002", salt, 2000)
                st_l, _, raw_l = req(
                    "POST",
                    "/api/cloud/admin/assignments",
                    body={
                        "kind": "task",
                        "target_id": "m1@B004",
                        "range_start": 3,
                        "range_end": 4,
                        "assignee": "小李",
                        "login_token": l_tok,
                        "envelope": crypto.seal_key_envelope(dk, l_uk),
                        "hint": "LI****",
                    },
                    cookie=adm_cookie,
                )
                self.assertEqual(st_l, 200)
                aid_l = json.loads(raw_l)["id"]

                # 管理员 overview 包含两条独立工单及准确统计
                st_ov, _, raw_ov = req("GET", "/api/cloud/overview", cookie=adm_cookie)
                self.assertEqual(st_ov, 200)
                ov = json.loads(raw_ov)
                self.assertEqual(len(ov["assignments"]), 2)
                by_id = {a["id"]: a for a in ov["assignments"]}
                self.assertEqual(by_id[aid_w]["total"], 2)
                self.assertEqual(by_id[aid_w]["assignee"], "小王")
                self.assertEqual(by_id[aid_l]["total"], 2)
                self.assertEqual(by_id[aid_l]["first_stem"], stems[2])

                # 3. 小王不填署名登录 -> 自动默认署名为「小王」，直达 /a/asg:<aid_w>/
                st_lw, h_lw, raw_lw = req("POST", "/api/cloud/login", body={"login_token": w_tok, "nickname": ""}, headers={"X-Real-IP": "10.10.2.1"})
                self.assertEqual(st_lw, 200)
                body_lw = json.loads(raw_lw)
                self.assertEqual(body_lw["nickname"], "小王")
                enc_w = quote(f"asg:{aid_w}", safe="")
                self.assertEqual(body_lw["landing_url"], f"/a/{enc_w}/?filter=pending&auto_claim=1")
                w_cookie = h_lw["set-cookie"].split(";", 1)[0]

                # 小王仅能看到 stems[0..1]
                st_wl, _, raw_wl = req("GET", f"/a/{enc_w}/api/list", cookie=w_cookie)
                self.assertEqual(st_wl, 200)
                self.assertEqual([x["stem"] for x in json.loads(raw_wl)["items"]], stems[:2])

                # 小王越界访问第 3 张图、绕过区间直接访问 /a/m1@B004/ 或小李工单 -> 全部 403
                self.assertEqual(req("GET", f"/a/{enc_w}/img/{quote(stems[2] + '.jpg', safe='')}", cookie=w_cookie)[0], 403)
                self.assertEqual(req("GET", f"/a/{enc_w}/api/label?stem={quote(stems[2], safe='')}", cookie=w_cookie)[0], 403)
                self.assertEqual(
                    req("POST", f"/a/{enc_w}/api/review", body={"stem": stems[2], "text": ""}, cookie=w_cookie)[0],
                    403,
                )
                self.assertEqual(req("GET", f"/a/{quote('m1@B004', safe='')}/api/list", cookie=w_cookie)[0], 403)
                self.assertEqual(req("GET", f"/a/{quote('asg:' + aid_l, safe='')}/api/list", cookie=w_cookie)[0], 403)

                # 小王正常审第 1 张图成功并写入署名「小王」
                st_wr, _, raw_wr = req(
                    "POST",
                    f"/a/{enc_w}/api/review",
                    body={"stem": stems[0], "text": "1 0.500000 0.500000 0.400000 0.300000\n"},
                    cookie=w_cookie,
                )
                self.assertEqual(st_wr, 200)
                self.assertEqual(json.loads(raw_wr)["reviewer"], "小王")

                # 4. 小李登录仅见 stems[2..3]
                st_ll, h_ll, raw_ll = req("POST", "/api/cloud/login", body={"login_token": l_tok, "nickname": ""}, headers={"X-Real-IP": "10.10.2.2"})
                self.assertEqual(st_ll, 200)
                l_cookie = h_ll["set-cookie"].split(";", 1)[0]
                enc_l = quote(f"asg:{aid_l}", safe="")
                st_llist, _, raw_llist = req("GET", f"/a/{enc_l}/api/list", cookie=l_cookie)
                self.assertEqual(st_llist, 200)
                self.assertEqual([x["stem"] for x in json.loads(raw_llist)["items"]], stems[2:])

                # 5. 单独吊销小王 -> 小王立刻 401，小李不受影响保持 200
                st_rev, _, _ = req("POST", "/api/cloud/admin/assignments/revoke", body={"assignment_id": aid_w}, cookie=adm_cookie)
                self.assertEqual(st_rev, 200)
                self.assertEqual(req("GET", f"/a/{enc_w}/api/list", cookie=w_cookie)[0], 401)
                self.assertEqual(req("GET", f"/a/{enc_l}/api/list", cookie=l_cookie)[0], 200)
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
