"""Main threaded HTTP + REST + SSE server for K1 Mobile QA Patrol Platform."""
from __future__ import annotations

import argparse
import base64
import http.server
import json
import os
import queue
import re
import socketserver
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .ai_codex import CodexService
from .config import PlatformConfig, WEB_DIR, load_config
from .db import PlatformDB, now_str
from .sync_jira_git import JiraGitSynchronizer
from .thumbnails import ensure_thumbnail
from .updater import UpdateManager


SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
VALID_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")


class SSEHub:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clients: set[queue.Queue[bytes]] = set()

    def register(self) -> tuple[queue.Queue[bytes], int]:
        q: queue.Queue[bytes] = queue.Queue(maxsize=128)
        with self._lock:
            self._clients.add(q)
            cnt = len(self._clients)
        return q, cnt

    def unregister(self, q: queue.Queue[bytes]) -> int:
        with self._lock:
            self._clients.discard(q)
            return len(self._clients)

    def online_count(self) -> int:
        with self._lock:
            return len(self._clients)

    def broadcast(self, event_name: str, payload: dict[str, Any]) -> None:
        frame = f"event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")
        dead: list[queue.Queue[bytes]] = []
        with self._lock:
            for q in list(self._clients):
                try:
                    q.put_nowait(frame)
                except queue.Full:
                    dead.append(q)
            for q in dead:
                self._clients.discard(q)


class PlatformContext:
    def __init__(self, cfg: PlatformConfig):
        self.cfg = cfg
        self.db = PlatformDB(cfg.db_path, cfg.assets_dir, cfg.thumbs_dir)
        self.sse = SSEHub()
        self.syncer = JiraGitSynchronizer(cfg, self.db, on_change=self.emit_event)
        self.codex = CodexService(cfg, self.db, self.syncer.jira, emit=self.emit_event)
        self.updater = UpdateManager(emit=self.emit_event)
        self._stop_evt = threading.Event()
        self._bg_threads: list[threading.Thread] = []

    def emit_event(self, event_name: str, payload: dict[str, Any]) -> None:
        self.sse.broadcast(event_name, payload)

    def send_webhook_if_needed(self, title: str, text: str, severity: str = "P2") -> None:
        if not (self.cfg.webhook_enabled and self.cfg.webhook_url):
            return
        rank = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
        if rank.get(severity, 2) > rank.get(self.cfg.webhook_min_severity, 1):
            return

        def _post():
            try:
                body = json.dumps({
                    "msg_type": "text",
                    "content": {"text": f"[K1 QA 平台] {title}\n{text}"},
                    "text": {"content": f"[K1 QA 平台] {title}\n{text}"},
                }, ensure_ascii=False).encode("utf-8")
                req = urllib.request.Request(
                    self.cfg.webhook_url,
                    data=body,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                urllib.request.urlopen(req, timeout=8).read()
            except Exception:
                pass

        threading.Thread(target=_post, daemon=True).start()

    def start_background_workers(self) -> None:
        t_ttl = threading.Thread(target=self._device_ttl_loop, daemon=True, name="device-ttl")
        t_sync = threading.Thread(target=self._sync_loop, daemon=True, name="jira-git-sync")
        self._bg_threads = [t_ttl, t_sync]
        for t in self._bg_threads:
            t.start()

    def stop_background_workers(self) -> None:
        self._stop_evt.set()

    def _device_ttl_loop(self) -> None:
        while not self._stop_evt.wait(15.0):
            try:
                expired = self.db.expire_stale_devices(self.cfg.device_ttl_sec)
                if expired:
                    for dev in expired:
                        notif = self.db.add_notification(
                            "state",
                            f"设备超时自动下线：{dev['name']}",
                            f"超过 {self.cfg.device_ttl_sec}s 未收到心跳（原包体 {dev['apk'] or '—'}）",
                            color="t-orange",
                        )
                        self.emit_event("notification", notif)
                    self.emit_event("devices", {"devices": self.db.list_devices()})
            except Exception:
                pass

    def _sync_loop(self) -> None:
        interval = max(30, self.cfg.sync_interval_sec)
        while not self._stop_evt.wait(float(interval)):
            try:
                self.syncer.sync_now()
            except Exception:
                pass

    def save_uploaded_asset(self, filename: str, raw_bytes: bytes) -> dict[str, str]:
        safe = SAFE_NAME_RE.sub("_", Path(filename or "shot.png").name)
        if not safe or safe.startswith("."):
            safe = f"shot_{int(time.time() * 1000)}.png"
        dst = self.cfg.assets_dir / safe
        if dst.exists():
            dst = self.cfg.assets_dir / f"{dst.stem}_{int(time.time() * 1000) % 100000}{dst.suffix}"
        dst.write_bytes(raw_bytes)
        thumb = ensure_thumbnail(dst, self.cfg.thumbs_dir)
        return {"rel": f"assets/{dst.name}", "thumb": thumb or f"assets/{dst.name}", "name": dst.name}

    def bootstrap_payload(self) -> dict[str, Any]:
        ver = self.updater.get_version_info(check_remote=False)
        return {
            "issues": self.db.list_issues(),
            "runs": self.db.list_runs(),
            "devices": self.db.list_devices(),
            "notifications": self.db.list_notifications(),
            "aiJobs": self.codex.list_jobs(15),
            "online": self.sse.online_count(),
            "lastSyncAt": self.db.get_meta("last_sync_at", ""),
            "appVersion": ver["commit"],
            "skillVersion": ver["skillVersion"],
            "capabilities": {
                "jiraConfigured": self.syncer.jira.configured,
                "codexAvailable": self.codex.codex_available(),
                "creatorSkillReady": self.codex.creator_skill_ready(),
                "gitRepos": len(self.cfg.git_repos),
            },
        }


def make_handler(ctx: PlatformContext):
    class PlatformHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            pass

        def _send_json(self, payload: Any, status: int = 200) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_file(self, path: Path, cache_control: str = "no-store") -> None:
            if not path.is_file():
                self.send_error(404, "Not Found")
                return
            ext = path.suffix.lower()
            ctype = {
                ".html": "text/html; charset=utf-8",
                ".js": "application/javascript; charset=utf-8",
                ".css": "text/css; charset=utf-8",
                ".json": "application/json; charset=utf-8",
                ".png": "image/png",
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".webp": "image/webp",
                ".svg": "image/svg+xml",
                ".ico": "image/x-icon",
            }.get(ext, "application/octet-stream")
            data = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", cache_control)
            self.end_headers()
            self.wfile.write(data)

        def _read_json_body(self, max_bytes: int = 25 * 1024 * 1024) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > max_bytes:
                raise ValueError("invalid content length")
            raw = self.rfile.read(length)
            obj = json.loads(raw.decode("utf-8"))
            if not isinstance(obj, dict):
                raise ValueError("JSON body must be an object")
            return obj

        def _handle_sse(self) -> None:
            q, cnt = ctx.sse.register()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()

            ver_info = ctx.updater.get_version_info(check_remote=False)
            init_data = json.dumps({
                "online": cnt,
                "lastSyncAt": ctx.db.get_meta("last_sync_at", ""),
                "appVersion": ver_info["commit"],
            }, ensure_ascii=False)
            try:
                self.wfile.write(f"retry: 2000\nevent: init\ndata: {init_data}\n\n".encode("utf-8"))
                self.wfile.flush()
                ctx.sse.broadcast("presence", {"online": cnt})
                while True:
                    try:
                        frame = q.get(timeout=15.0)
                        self.wfile.write(frame)
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            finally:
                left = ctx.sse.unregister(q)
                ctx.sse.broadcast("presence", {"online": left})

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path

            if path == "/api/events":
                self._handle_sse()
                return
            if path == "/api/health":
                ver = ctx.updater.get_version_info(check_remote=False)
                self._send_json({"ok": True, "time": now_str(), "online": ctx.sse.online_count(), "version": ver["commit"], "skillVersion": ver["skillVersion"]})
                return
            if path == "/api/system/version":
                qs = urllib.parse.parse_qs(parsed.query)
                check_remote = (qs.get("checkRemote") or ["0"])[0] in ("1", "true", "yes")
                self._send_json({"ok": True, **ctx.updater.get_version_info(check_remote=check_remote)})
                return
            if path == "/api/skill/manifest":
                ver = ctx.updater.get_version_info(check_remote=False)
                self._send_json({"ok": True, "commit": ver["commit"], **ctx.updater.get_skill_manifest()})
                return
            if path == "/api/skill/file":
                qs = urllib.parse.parse_qs(parsed.query)
                rel = (qs.get("path") or [""])[0]
                raw = ctx.updater.read_skill_file(rel)
                if raw is None:
                    self._send_json({"ok": False, "error": "skill file not found"}, 404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)
                return
            if path == "/api/bootstrap":
                self._send_json({"ok": True, **ctx.bootstrap_payload()})
                return
            if path == "/api/issues":
                self._send_json({"ok": True, "issues": ctx.db.list_issues()})
                return
            if path == "/api/runs":
                self._send_json({"ok": True, "runs": ctx.db.list_runs()})
                return
            if path == "/api/devices":
                self._send_json({"ok": True, "devices": ctx.db.list_devices()})
                return
            if path == "/api/notifications":
                self._send_json({"ok": True, "notifications": ctx.db.list_notifications()})
                return
            if path == "/api/marks":
                self._send_json({"ok": True, "marks": ctx.db.get_legacy_marks(), "online": ctx.sse.online_count()})
                return
            if path == "/api/ai/jobs":
                self._send_json({"ok": True, "jobs": ctx.codex.list_jobs()})
                return
            if path.startswith("/api/ai/jobs/"):
                job_id = path.split("/api/ai/jobs/", 1)[1].strip("/")
                job = ctx.codex.get_job(job_id)
                if not job:
                    self._send_json({"ok": False, "error": "job not found"}, 404)
                else:
                    self._send_json({"ok": True, "job": job})
                return

            # Static media (assets / thumbs)
            if path.startswith("/assets/"):
                rel = urllib.parse.unquote(path[len("/assets/"):]).lstrip("/")
                target = (ctx.cfg.assets_dir / rel).resolve()
                if str(target).startswith(str(ctx.cfg.assets_dir.resolve())):
                    self._send_file(target, cache_control="public, max-age=86400")
                    return
                self.send_error(403)
                return
            if path.startswith("/thumbs/"):
                rel = urllib.parse.unquote(path[len("/thumbs/"):]).lstrip("/")
                target = (ctx.cfg.thumbs_dir / rel).resolve()
                if str(target).startswith(str(ctx.cfg.thumbs_dir.resolve())):
                    self._send_file(target, cache_control="public, max-age=86400")
                    return
                self.send_error(403)
                return

            # Web UI
            if path in ("/", "/index.html"):
                self._send_file(WEB_DIR / "index.html", cache_control="no-store")
                return
            static_target = (WEB_DIR / path.lstrip("/")).resolve()
            if str(static_target).startswith(str(WEB_DIR.resolve())) and static_target.is_file():
                self._send_file(static_target, cache_control="no-store")
                return
            self.send_error(404, "Not Found")

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            try:
                # Binary asset upload (POST /api/assets?filename=foo.png) or JSON base64
                if path == "/api/assets":
                    ctype = (self.headers.get("Content-Type") or "").lower()
                    if "application/json" in ctype:
                        body = self._read_json_body()
                        raw = base64.b64decode(body.get("dataBase64", ""))
                        res = ctx.save_uploaded_asset(str(body.get("filename") or "shot.png"), raw)
                    else:
                        qs = urllib.parse.parse_qs(parsed.query)
                        fname = (qs.get("filename") or ["shot.png"])[0]
                        length = int(self.headers.get("Content-Length", "0"))
                        if length <= 0 or length > 25 * 1024 * 1024:
                            raise ValueError("invalid upload size")
                        raw = self.rfile.read(length)
                        res = ctx.save_uploaded_asset(fname, raw)
                    self._send_json({"ok": True, **res})
                    return

                body = self._read_json_body()

                # Device lifecycle (qa-patrol-sync Skill)
                if path in ("/api/devices/online", "/api/devices/heartbeat"):
                    prev_devices = {d["id"]: d["status"] for d in ctx.db.list_devices()}
                    dev = ctx.db.device_online(body)
                    was_online = prev_devices.get(dev["id"]) == "online"
                    devices = ctx.db.list_devices()
                    ctx.emit_event("devices", {"devices": devices})
                    if not was_online and path == "/api/devices/online":
                        notif = ctx.db.add_notification(
                            "state",
                            f"设备上线跑测：{dev['name']}",
                            f"{dev['owner'] or 'QA'} · {dev['apk'] or 'dev'}",
                            color="t-green",
                        )
                        ctx.emit_event("notification", notif)
                    self._send_json({"ok": True, "device": dev, "devices": devices})
                    return

                if path == "/api/devices/offline":
                    dev_id = str(body.get("deviceId") or body.get("id") or "").strip()
                    if not dev_id:
                        raise ValueError("deviceId is required")
                    dev = ctx.db.device_offline(dev_id)
                    devices = ctx.db.list_devices()
                    ctx.emit_event("devices", {"devices": devices})
                    if dev:
                        notif = ctx.db.add_notification(
                            "state",
                            f"设备停止跑测并下线：{dev['name']}",
                            f"已收到停测下线指令（{dev['apk'] or '—'}）",
                            color="t-orange",
                        )
                        ctx.emit_event("notification", notif)
                    self._send_json({"ok": True, "device": dev, "devices": devices})
                    return

                if path == "/api/devices/delete":
                    dev_id = str(body.get("deviceId") or body.get("id") or "").strip()
                    if not dev_id:
                        raise ValueError("deviceId is required")
                    deleted = ctx.db.delete_device(dev_id)
                    devices = ctx.db.list_devices()
                    ctx.emit_event("devices", {"devices": devices})
                    self._send_json({"ok": True, "deleted": deleted, "devices": devices})
                    return

                if path == "/api/devices/clear-offline":
                    cnt = ctx.db.clear_offline_devices()
                    devices = ctx.db.list_devices()
                    ctx.emit_event("devices", {"devices": devices})
                    self._send_json({"ok": True, "deletedCount": cnt, "devices": devices})
                    return

                # Client / Runner issue report (supports inline base64 screenshots!)
                if path == "/api/issues/report":
                    shots_in = body.get("screenshots") or []
                    shots_out = []
                    for idx, s in enumerate(shots_in):
                        if isinstance(s, dict) and s.get("dataBase64"):
                            saved = ctx.save_uploaded_asset(
                                str(s.get("filename") or f"report_{idx}.png"),
                                base64.b64decode(s["dataBase64"]),
                            )
                            shots_out.append({"rel": saved["rel"], "thumb": saved["thumb"], "caption": str(s.get("caption") or saved["name"])})
                        else:
                            shots_out.append(s)
                    body["screenshots"] = shots_out
                    existed = bool(body.get("id") and ctx.db.get_issue(str(body["id"])))
                    issue = ctx.db.upsert_issue(body)
                    notif = ctx.db.add_notification(
                        "new" if not existed else "state",
                        f"{'新问题上报' if not existed else '问题更新'}：{issue['id']} ({issue['severity']})",
                        issue["title"],
                        issue_id=issue["id"],
                        color="t-red" if issue["severity"] in ("P0", "P1") else "t-orange",
                    )
                    ctx.emit_event("issue_created" if not existed else "issue_updated", {"issue": issue, "notification": notif})
                    if not existed:
                        ctx.send_webhook_if_needed(f"新问题 {issue['id']} ({issue['severity']})", issue["title"], issue["severity"])
                    # Keep reporting device alive automatically
                    if issue.get("deviceId"):
                        try:
                            ctx.db.device_online({"deviceId": issue["deviceId"], "apk": issue.get("apkVersion") or ""})
                            ctx.emit_event("devices", {"devices": ctx.db.list_devices()})
                        except Exception:
                            pass
                    self._send_json({"ok": True, "issue": issue})
                    return

                # Patrol run report
                if path == "/api/runs/report":
                    run = ctx.db.add_run(body)
                    ctx.emit_event("run_created", {"run": run})
                    if run.get("deviceId"):
                        try:
                            ctx.db.device_online({
                                "deviceId": run["deviceId"],
                                "apk": run.get("apk") or "",
                                "focus": run.get("focus") or "",
                            })
                            ctx.emit_event("devices", {"devices": ctx.db.list_devices()})
                        except Exception:
                            pass
                    self._send_json({"ok": True, "run": run})
                    return

                # Workflow update (note / no_fix / undo)
                if path.startswith("/api/issues/") and path.endswith("/workflow"):
                    issue_id = path[len("/api/issues/") : -len("/workflow")].strip("/")
                    if not VALID_ID_RE.match(issue_id):
                        raise ValueError("invalid issue id")
                    action_text = str(body.get("actionText") or "更新状态")
                    updated = ctx.db.update_workflow(issue_id, body, history_text=action_text)
                    if not updated:
                        self._send_json({"ok": False, "error": "issue not found"}, 404)
                        return
                    notif = ctx.db.add_notification("state", f"{issue_id}：{action_text}", updated["title"], issue_id=issue_id, color="t-orange")
                    ctx.emit_event("issue_updated", {"issue": updated, "notification": notif})
                    self._send_json({"ok": True, "issue": updated})
                    return

                # Batch mark no_fix
                if path == "/api/issues/batch-no-fix":
                    ids = [str(x).strip() for x in (body.get("ids") or []) if VALID_ID_RE.match(str(x).strip())]
                    updated_list = []
                    for iid in ids:
                        cur = ctx.db.get_issue(iid)
                        if cur and not cur.get("submitted"):
                            up = ctx.db.update_workflow(iid, {"confirmFix": "no_fix"}, history_text="批量确认：不需要修改")
                            if up:
                                updated_list.append(up)
                                ctx.emit_event("issue_updated", {"issue": up})
                    if updated_list:
                        notif = ctx.db.add_notification(
                            "state",
                            f"批量标为不需要修改（{len(updated_list)} 条）",
                            ", ".join(x["id"] for x in updated_list[:5]),
                            issue_id=updated_list[0]["id"],
                            color="t-orange",
                        )
                        ctx.emit_event("notification", notif)
                    self._send_json({"ok": True, "count": len(updated_list)})
                    return

                # Trigger Jira + Git sync now
                if path == "/api/sync/refresh":
                    issue_ids = body.get("issueIds")
                    res = ctx.syncer.sync_now(issue_ids=issue_ids if isinstance(issue_ids, list) else None)
                    self._send_json(res)
                    return

                # Self-update server from GitHub (git pull --ff-only + launchd restart if server/ changed)
                if path == "/api/system/update":
                    allow_restart = bool(body.get("allowRestart", True))
                    res = ctx.updater.perform_update(allow_restart=allow_restart)
                    self._send_json(res, 200 if res.get("ok") else 400)
                    return

                # AI Submit Bugs (single or batch -> dedup -> jira-bug-creator)
                if path == "/api/ai/submit-bugs":
                    ids = [str(x).strip() for x in (body.get("ids") or []) if VALID_ID_RE.match(str(x).strip())]
                    note = str(body.get("extraNote") or "").strip()[:300]
                    job = ctx.codex.start_submit_job(ids, extra_note=note)
                    self._send_json({"ok": True, "job": job})
                    return

                if path.startswith("/api/ai/jobs/") and path.endswith("/link"):
                    job_id = path[len("/api/ai/jobs/") : -len("/link")].strip("/")
                    job = ctx.codex.resolve_duplicate_link(job_id, str(body.get("issueId") or ""), str(body.get("jiraKey") or ""))
                    if not job:
                        self._send_json({"ok": False, "error": "job not found"}, 404)
                        return
                    self._send_json({"ok": True, "job": job})
                    return

                if path.startswith("/api/ai/jobs/") and path.endswith("/force"):
                    job_id = path[len("/api/ai/jobs/") : -len("/force")].strip("/")
                    job = ctx.codex.resolve_duplicate_force(job_id, str(body.get("issueId") or ""))
                    if not job:
                        self._send_json({"ok": False, "error": "job not found"}, 404)
                        return
                    self._send_json({"ok": True, "job": job})
                    return

                # AI Copilot Q&A
                if path == "/api/ai/ask":
                    q = str(body.get("question") or "").strip()
                    if not q:
                        raise ValueError("question is required")
                    res = ctx.codex.ask_copilot(q)
                    self._send_json(res)
                    return

                # Legacy /api/marks compatibility
                if path == "/api/marks":
                    issue_id = str(body.get("id") or "").strip()
                    if not VALID_ID_RE.match(issue_id):
                        raise ValueError("invalid issue id")
                    st = str(body.get("state") or "none").strip().lower()
                    note = str(body.get("note") or "")
                    up = ctx.db.update_workflow(issue_id, {"confirmFix": st, "note": note}, history_text=f"评审标记：{st}")
                    if up:
                        ctx.emit_event("issue_updated", {"issue": up})
                    self._send_json({"ok": True, "marks": ctx.db.get_legacy_marks(), "online": ctx.sse.online_count()})
                    return

                self._send_json({"ok": False, "error": "Not Found"}, 404)
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, 400)

    return PlatformHandler


class ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def run_server(cfg: PlatformConfig) -> None:
    ctx = PlatformContext(cfg)
    ctx.start_background_workers()
    server = ThreadedHTTPServer((cfg.host, cfg.port), make_handler(ctx))
    print(
        f"K1 QA Platform listening on http://{cfg.host}:{cfg.port}/ "
        f"(db={cfg.db_path}, jira={ctx.syncer.jira.configured}, codex={ctx.codex.codex_available()})",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        ctx.stop_background_workers()
        server.server_close()


def main() -> None:
    parser = argparse.ArgumentParser(description="K1 Mobile QA Patrol Platform Server")
    parser.add_argument("--config", default=None, help="Path to config.json")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args()

    cfg = load_config(args.config)
    if args.host:
        cfg.host = args.host
    if args.port:
        cfg.port = args.port
    run_server(cfg)


if __name__ == "__main__":
    main()
