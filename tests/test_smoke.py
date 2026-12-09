"""End-to-end smoke test for K1 QA Patrol Platform (uses ephemeral port & temp dir)."""
from __future__ import annotations

import base64
import json
import re
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from server.app import PlatformContext, ThreadedHTTPServer, make_handler
from server.config import PlatformConfig, WEB_DIR


# 1x1 valid PNG bytes
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a8b8AAAAASUVORK5CYII="
)


def req_json(base: str, path: str, method: str = "GET", payload: dict | None = None) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    r = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
    with urllib.request.urlopen(r, timeout=10) as resp:
        assert resp.status == 200
        return json.loads(resp.read().decode("utf-8"))


def run_smoke() -> None:
    # 1. Verify frontend JS syntax with Node if available
    html_text = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    m = re.search(r"<script>([\s\S]*?)</script>", html_text)
    assert m, "Missing <script> block in web/index.html"
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as tf:
        tf.write(m.group(1))
        js_path = tf.name
    try:
        chk = subprocess.run(["node", "--check", js_path], capture_output=True, text=True)
        assert chk.returncode == 0, f"JS syntax error: {chk.stderr}"
    finally:
        Path(js_path).unlink(missing_ok=True)

    # 2. Spin up server on ephemeral port 0 in temp data dir
    with tempfile.TemporaryDirectory(prefix="k1_qa_smoke_") as td:
        cfg = PlatformConfig(
            host="127.0.0.1",
            port=0,
            data_dir=Path(td),
            device_ttl_sec=20,
            jira_enabled=False,
            git_enabled=False,
            codex_enabled=False,
        )
        cfg.ensure_dirs()
        ctx = PlatformContext(cfg)
        srv = ThreadedHTTPServer(("127.0.0.1", 0), make_handler(ctx))
        port = srv.server_address[1]
        base = f"http://127.0.0.1:{port}"
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()

        try:
            # Health + HTML
            assert req_json(base, "/api/health")["ok"] is True
            with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
                assert resp.status == 200 and b"K1" in resp.read()

            # Device online -> heartbeat -> offline
            on = req_json(base, "/api/devices/online", "POST", {
                "deviceId": "DEV-SMOKE-1",
                "deviceName": "OPPO PHT110",
                "owner": "hesen",
                "apk": "1.0.605.9035",
                "focus": "KVK4",
            })
            assert on["device"]["status"] == "online"

            # Upload binary asset
            up_req = urllib.request.Request(
                f"{base}/api/assets?filename=smoke.png",
                data=TINY_PNG,
                headers={"Content-Type": "application/octet-stream"},
                method="POST",
            )
            with urllib.request.urlopen(up_req, timeout=10) as resp:
                up = json.loads(resp.read().decode("utf-8"))
                assert up["ok"] and up["rel"].startswith("assets/")

            # Report 2 issues (one with Jira, one similar for dedup test)
            iss1 = req_json(base, "/api/issues/report", "POST", {
                "id": "QA-001",
                "severity": "P0",
                "module": "KVK4 / 大地图",
                "title": "KVK4 迁城选点预览绿圈却被服务端拒绝",
                "summary": "实机复现",
                "jira": "NK-11271",
                "screenshots": [{"rel": up["rel"], "caption": "smoke"}],
            })
            assert iss1["issue"]["submitted"] is True

            iss2 = req_json(base, "/api/issues/report", "POST", {
                "id": "QA-002",
                "severity": "P1",
                "module": "KVK4 / 迁城",
                "title": "KVK4 迁城选点绿色预览被拒绝",
                "summary": "相似问题测试查重",
            })
            assert iss2["issue"]["submitted"] is False

            # Report run
            run = req_json(base, "/api/runs/report", "POST", {
                "deviceId": "DEV-SMOKE-1",
                "apk": "1.0.605.9035",
                "focus": "KVK4 回归",
                "result": "PASS",
            })
            assert run["run"]["round"] == 1

            # AI submit job -> should detect duplicate against QA-001 (NK-11271)
            job_res = req_json(base, "/api/ai/submit-bugs", "POST", {"ids": ["QA-002"], "extraNote": ""})
            job_id = job_res["job"]["jobId"]
            for _ in range(25):
                cur = req_json(base, f"/api/ai/jobs/{job_id}")["job"]
                if cur["status"] != "running":
                    break
                time.sleep(0.1)
            assert cur["items"][0]["stage"] == "dup_found", f"Expected dup_found, got {cur}"

            # Resolve duplicate by linking NK-11271
            linked = req_json(base, f"/api/ai/jobs/{job_id}/link", "POST", {"issueId": "QA-002", "jiraKey": "NK-11271"})
            assert linked["job"]["items"][0]["stage"] == "done"

            # Copilot ask
            ai_ans = req_json(base, "/api/ai/ask", "POST", {"question": "生成风险摘要"})
            assert ai_ans["ok"] and "QA" in ai_ans["answer"]

            # Device offline & delete
            off = req_json(base, "/api/devices/offline", "POST", {"deviceId": "DEV-SMOKE-1"})
            assert off["device"]["status"] == "offline"

            # Bootstrap check
            boot = req_json(base, "/api/bootstrap")
            assert len(boot["issues"]) == 2
            assert len(boot["runs"]) == 1
            assert len(boot["devices"]) == 1
            assert len(boot["notifications"]) >= 3
            assert boot.get("appVersion")

            del_res = req_json(base, "/api/devices/delete", "POST", {"deviceId": "DEV-SMOKE-1"})
            assert del_res["ok"] and del_res["deleted"] is True and len(del_res["devices"]) == 0

            # System version & skill manifest + file download + traversal guard
            ver = req_json(base, "/api/system/version")
            assert ver["ok"] and ver["commit"] and ver["skillVersion"]
            man = req_json(base, "/api/skill/manifest")
            assert man["ok"] and len(man["files"]) == 2
            with urllib.request.urlopen(f"{base}/api/skill/file?path=SKILL.md", timeout=5) as resp:
                assert resp.status == 200 and b"qa-patrol-sync" in resp.read()
            try:
                urllib.request.urlopen(f"{base}/api/skill/file?path=../server/app.py", timeout=5)
                raise AssertionError("Path traversal should be rejected")
            except urllib.error.HTTPError as he:
                assert he.code == 404

            # Real qa_sync.py self-update E2E check in isolated temp skill copy
            import shutil
            tmp_skill = Path(td) / "runner_skill"
            shutil.copytree(Path(__file__).resolve().parent.parent / "skills" / "qa-patrol-sync", tmp_skill)
            (tmp_skill / "SKILL.md").write_text("stale content", encoding="utf-8")
            cli_res = subprocess.run(
                ["python", str(tmp_skill / "scripts" / "qa_sync.py"), "--url", base, "self-update"],
                capture_output=True,
                text=True,
                timeout=15,
            )
            assert cli_res.returncode == 0, cli_res.stderr
            up_out = json.loads(cli_res.stdout)
            assert up_out["ok"] and "SKILL.md" in up_out["updated"]
            assert "qa-patrol-sync" in (tmp_skill / "SKILL.md").read_text(encoding="utf-8")

            print("ALL SMOKE TESTS PASSED!")
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    run_smoke()
