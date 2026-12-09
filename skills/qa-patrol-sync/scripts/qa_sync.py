#!/usr/bin/env python3
"""Zero-dependency CLI & background heartbeat client for K1 Mobile QA Patrol Platform."""
from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


def get_base_url(cli_url: str | None) -> str:
    url = (cli_url or os.environ.get("QA_PLATFORM_URL") or "").strip().rstrip("/")
    if not url:
        raise SystemExit("Error: 请设置环境变量 QA_PLATFORM_URL 或传入 --url http://<Mac打包机IP>:8765")
    return url


def pid_file_for(device_id: str) -> Path:
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in device_id)
    return Path(tempfile.gettempdir()) / f"k1_qa_hb_{safe}.pid"


def http_json(url: str, method: str = "GET", payload: dict[str, Any] | None = None, timeout: int = 15) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json; charset=utf-8"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def upload_asset(base_url: str, file_path: Path) -> dict[str, str]:
    qs = urllib.parse.urlencode({"filename": file_path.name})
    url = f"{base_url}/api/assets?{qs}"
    req = urllib.request.Request(
        url,
        data=file_path.read_bytes(),
        headers={"Content-Type": "application/octet-stream"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        res = json.loads(resp.read().decode("utf-8"))
        return {"rel": res["rel"], "thumb": res.get("thumb", res["rel"]), "caption": file_path.stem}


def stop_existing_heartbeat(device_id: str) -> None:
    pf = pid_file_for(device_id)
    if not pf.is_file():
        return
    try:
        pid = int(pf.read_text(encoding="utf-8").strip())
        if pid > 0 and pid != os.getpid():
            os.kill(pid, signal.SIGTERM)
    except Exception:
        pass
    try:
        pf.unlink(missing_ok=True)
    except Exception:
        pass


def spawn_heartbeat_daemon(base_url: str, device_id: str, interval: int) -> None:
    stop_existing_heartbeat(device_id)
    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "_hb-loop",
        "--url",
        base_url,
        "--device-id",
        device_id,
        "--interval",
        str(interval),
    ]
    kwargs: dict[str, Any] = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "stdin": subprocess.DEVNULL,
    }
    if os.name == "nt":
        # Try breaking away from parent Windows Job Object (e.g. agent shell timeout/close)
        CREATE_BREAKAWAY_FROM_JOB = 0x01000000
        base_flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
        try:
            proc = subprocess.Popen(cmd, creationflags=base_flags | CREATE_BREAKAWAY_FROM_JOB, **kwargs)
        except OSError:
            proc = subprocess.Popen(cmd, creationflags=base_flags, **kwargs)
    else:
        kwargs["start_new_session"] = True
        proc = subprocess.Popen(cmd, **kwargs)
    pid_file_for(device_id).write_text(str(proc.pid), encoding="utf-8")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    h.update(path.read_bytes())
    return h.hexdigest()


def self_update_from_server(base_url: str, silent: bool = True) -> dict[str, Any]:
    """Pull latest SKILL.md and scripts/qa_sync.py directly from the Mac QA server."""
    skill_dir = Path(__file__).resolve().parent.parent
    try:
        manifest = http_json(f"{base_url}/api/skill/manifest", timeout=6)
        if not manifest.get("ok"):
            return {"ok": False, "updated": []}
        updated: list[str] = []
        for entry in manifest.get("files") or []:
            rel = str(entry.get("path") or "").strip().lstrip("/")
            remote_sha = str(entry.get("sha256") or "")
            if not rel or not remote_sha:
                continue
            target = (skill_dir / rel).resolve()
            if not str(target).startswith(str(skill_dir.resolve())):
                continue
            local_sha = sha256_file(target) if target.is_file() else ""
            if local_sha == remote_sha:
                continue
            qs = urllib.parse.urlencode({"path": rel})
            with urllib.request.urlopen(f"{base_url}/api/skill/file?{qs}", timeout=10) as resp:
                raw = resp.read()
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(target.suffix + ".tmp")
            tmp.write_bytes(raw)
            os.replace(tmp, target)
            updated.append(rel)
        return {
            "ok": True,
            "skillVersion": manifest.get("skillVersion", ""),
            "serverCommit": manifest.get("commit", ""),
            "updated": updated,
        }
    except Exception as e:
        if not silent:
            return {"ok": False, "error": str(e), "updated": []}
        return {"ok": False, "updated": []}


def cmd_ping(args: argparse.Namespace) -> None:
    base = get_base_url(args.url)
    up = None if args.no_auto_update else self_update_from_server(base, silent=True)
    res = http_json(f"{base}/api/health")
    if up and up.get("updated"):
        res["skillUpdated"] = up["updated"]
    print(json.dumps(res, ensure_ascii=False))


def cmd_self_update(args: argparse.Namespace) -> None:
    base = get_base_url(args.url)
    res = self_update_from_server(base, silent=False)
    print(json.dumps(res, ensure_ascii=False))
    if not res.get("ok"):
        raise SystemExit(1)


def cmd_start(args: argparse.Namespace) -> None:
    base = get_base_url(args.url)
    up = None if args.no_auto_update else self_update_from_server(base, silent=True)
    owner = args.owner or os.environ.get("QA_OWNER") or getpass.getuser()
    payload = {
        "deviceId": args.device_id,
        "deviceName": args.device_name or args.device_id,
        "owner": owner,
        "apk": args.apk or "",
        "server": args.server or "",
        "focus": args.focus or "真机巡检中",
    }
    res = http_json(f"{base}/api/devices/online", method="POST", payload=payload)
    if not args.no_heartbeat:
        spawn_heartbeat_daemon(base, args.device_id, args.interval)
    out: dict[str, Any] = {"ok": True, "device": res.get("device"), "heartbeat": not args.no_heartbeat}
    if up and up.get("updated"):
        out["skillUpdated"] = up["updated"]
    print(json.dumps(out, ensure_ascii=False))


def cmd_heartbeat(args: argparse.Namespace) -> None:
    base = get_base_url(args.url)
    payload: dict[str, Any] = {"deviceId": args.device_id}
    if args.focus:
        payload["focus"] = args.focus
    if args.apk:
        payload["apk"] = args.apk
    res = http_json(f"{base}/api/devices/heartbeat", method="POST", payload=payload)
    print(json.dumps({"ok": True, "device": res.get("device")}, ensure_ascii=False))


def cmd_hb_loop(args: argparse.Namespace) -> None:
    base = args.url.rstrip("/")
    interval = max(10, int(args.interval))
    while True:
        time.sleep(interval)
        try:
            http_json(f"{base}/api/devices/heartbeat", method="POST", payload={"deviceId": args.device_id}, timeout=8)
        except Exception:
            pass


def cmd_stop(args: argparse.Namespace) -> None:
    base = get_base_url(args.url)
    stop_existing_heartbeat(args.device_id)
    res = http_json(f"{base}/api/devices/offline", method="POST", payload={"deviceId": args.device_id})
    print(json.dumps({"ok": True, "device": res.get("device")}, ensure_ascii=False))


def cmd_report_issue(args: argparse.Namespace) -> None:
    base = get_base_url(args.url)
    if args.json:
        payload = json.loads(Path(args.json).read_text(encoding="utf-8-sig"))
    else:
        payload = {
            "id": args.id or "",
            "severity": args.severity or "P2",
            "category": args.category or "new_bug",
            "module": args.module or "",
            "title": args.title or "",
            "summary": args.summary or "",
            "steps": args.steps or [],
            "evidence": args.evidence or "",
            "suggestion": args.suggestion or "",
            "apkVersion": args.apk or "",
            "branchStatus": args.branch_status or "",
            "deviceId": args.device_id or "",
            "source": "qa-patrol-sync",
        }

    uploaded_shots = list(payload.get("screenshots") or [])
    for sp in args.screenshot or []:
        fp = Path(sp)
        if fp.is_file():
            uploaded_shots.append(upload_asset(base, fp))
    # Also resolve any local paths already in json screenshots list
    final_shots = []
    for item in uploaded_shots:
        if isinstance(item, str) and Path(item).is_file():
            final_shots.append(upload_asset(base, Path(item)))
        elif isinstance(item, dict) and item.get("localPath") and Path(item["localPath"]).is_file():
            up = upload_asset(base, Path(item["localPath"]))
            if item.get("caption"):
                up["caption"] = item["caption"]
            final_shots.append(up)
        else:
            final_shots.append(item)
    payload["screenshots"] = final_shots

    res = http_json(f"{base}/api/issues/report", method="POST", payload=payload, timeout=30)
    print(json.dumps({"ok": True, "issue": res.get("issue")}, ensure_ascii=False))


def cmd_report_run(args: argparse.Namespace) -> None:
    base = get_base_url(args.url)
    shots = []
    for sp in args.screenshot or []:
        fp = Path(sp)
        if fp.is_file():
            shots.append(upload_asset(base, fp))
    payload = {
        "round": args.round,
        "deviceId": args.device_id or "",
        "apk": args.apk or "",
        "server": args.server or "",
        "focus": args.focus or "",
        "result": args.result or "",
        "details": args.details or "",
        "screenshots": shots,
    }
    res = http_json(f"{base}/api/runs/report", method="POST", payload=payload, timeout=30)
    if args.device_id:
        try:
            http_json(f"{base}/api/devices/heartbeat", method="POST", payload={"deviceId": args.device_id, "focus": args.focus or ""})
        except Exception:
            pass
    print(json.dumps({"ok": True, "run": res.get("run")}, ensure_ascii=False))


def main() -> None:
    parser = argparse.ArgumentParser(description="K1 QA Patrol Platform sync client")
    parser.add_argument("--url", default=None, help="Platform base URL (or env QA_PLATFORM_URL)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ping = sub.add_parser("ping")
    p_ping.add_argument("--no-auto-update", action="store_true")
    p_ping.set_defaults(func=cmd_ping)

    p_up = sub.add_parser("self-update")
    p_up.set_defaults(func=cmd_self_update)

    p_start = sub.add_parser("start")
    p_start.add_argument("--device-id", required=True)
    p_start.add_argument("--device-name", default="")
    p_start.add_argument("--owner", default="")
    p_start.add_argument("--apk", default="")
    p_start.add_argument("--server", default="")
    p_start.add_argument("--focus", default="")
    p_start.add_argument("--interval", type=int, default=30)
    p_start.add_argument("--no-heartbeat", action="store_true")
    p_start.add_argument("--no-auto-update", action="store_true")
    p_start.set_defaults(func=cmd_start)

    p_hb = sub.add_parser("heartbeat")
    p_hb.add_argument("--device-id", required=True)
    p_hb.add_argument("--focus", default="")
    p_hb.add_argument("--apk", default="")
    p_hb.set_defaults(func=cmd_heartbeat)

    p_loop = sub.add_parser("_hb-loop")
    p_loop.add_argument("--device-id", required=True)
    p_loop.add_argument("--interval", type=int, default=30)
    p_loop.set_defaults(func=cmd_hb_loop)

    p_stop = sub.add_parser("stop")
    p_stop.add_argument("--device-id", required=True)
    p_stop.set_defaults(func=cmd_stop)

    p_iss = sub.add_parser("report-issue")
    p_iss.add_argument("--json", default=None)
    p_iss.add_argument("--id", default="")
    p_iss.add_argument("--severity", default="P2")
    p_iss.add_argument("--category", default="new_bug")
    p_iss.add_argument("--module", default="")
    p_iss.add_argument("--title", default="")
    p_iss.add_argument("--summary", default="")
    p_iss.add_argument("--steps", action="append", default=[])
    p_iss.add_argument("--evidence", default="")
    p_iss.add_argument("--suggestion", default="")
    p_iss.add_argument("--apk", default="")
    p_iss.add_argument("--branch-status", default="")
    p_iss.add_argument("--device-id", default="")
    p_iss.add_argument("--screenshot", action="append", default=[])
    p_iss.set_defaults(func=cmd_report_issue)

    p_run = sub.add_parser("report-run")
    p_run.add_argument("--round", type=int, default=None)
    p_run.add_argument("--device-id", default="")
    p_run.add_argument("--apk", default="")
    p_run.add_argument("--server", default="")
    p_run.add_argument("--focus", default="")
    p_run.add_argument("--result", default="")
    p_run.add_argument("--details", default="")
    p_run.add_argument("--screenshot", action="append", default=[])
    p_run.set_defaults(func=cmd_report_run)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
