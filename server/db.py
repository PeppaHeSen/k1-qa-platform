"""SQLite (WAL mode) persistence layer for K1 QA Patrol Platform."""
from __future__ import annotations

import datetime
import json
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any


def now_str() -> str:
    return datetime.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M")


def now_ts() -> float:
    return time.time()


def _json_dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False)


def _json_loads(s: str | None, default: Any) -> Any:
    if not s:
        return default
    try:
        return json.loads(s)
    except Exception:
        return default


def normalize_severity(sev: str | None) -> str:
    s = str(sev or "P2").strip().upper()
    return s if s in ("P0", "P1", "P2", "P3") else "P2"


def normalize_screenshots(shots: Any, thumbs_dir: Path | None = None, assets_dir: Path | None = None) -> list[dict[str, str]]:
    from .thumbnails import ensure_thumbnail

    out: list[dict[str, str]] = []
    for item in shots or []:
        if isinstance(item, dict):
            rel = str(item.get("rel") or "").strip()
            cap = str(item.get("caption") or "").strip()
            thumb = str(item.get("thumb") or "").strip()
        elif isinstance(item, str):
            rel = item.strip()
            cap = Path(rel).name
            thumb = ""
        else:
            continue
        if not rel:
            continue
        rel = rel.replace("\\", "/")
        if not rel.startswith("assets/") and not rel.startswith("http") and not rel.startswith("data:"):
            rel = f"assets/{rel}"
        if not thumb and thumbs_dir and assets_dir and rel.startswith("assets/"):
            fname = rel[len("assets/"):]
            gen = ensure_thumbnail(assets_dir / fname, thumbs_dir)
            if gen:
                thumb = gen
        out.append({"rel": rel, "caption": cap or Path(rel).name, "thumb": thumb or rel})
    return out


class PlatformDB:
    def __init__(self, db_path: Path, assets_dir: Path, thumbs_dir: Path):
        self.db_path = db_path
        self.assets_dir = assets_dir
        self.thumbs_dir = thumbs_dir
        self._lock = threading.RLock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS issues (
                    id TEXT PRIMARY KEY,
                    severity TEXT NOT NULL DEFAULT 'P2',
                    category TEXT NOT NULL DEFAULT 'new_bug',
                    module TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL DEFAULT '',
                    steps_json TEXT NOT NULL DEFAULT '[]',
                    evidence TEXT NOT NULL DEFAULT '',
                    suggestion TEXT NOT NULL DEFAULT '',
                    screenshots_json TEXT NOT NULL DEFAULT '[]',
                    found_at TEXT NOT NULL DEFAULT '',
                    apk_version TEXT NOT NULL DEFAULT '',
                    branch_status TEXT NOT NULL DEFAULT '',
                    device_id TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT 'patrol',

                    -- Workflow fields
                    confirm_fix TEXT NOT NULL DEFAULT 'none',
                    submitted INTEGER NOT NULL DEFAULT 0,
                    jira_key TEXT NOT NULL DEFAULT '',
                    jira_url TEXT NOT NULL DEFAULT '',
                    jira_status TEXT NOT NULL DEFAULT '',
                    jira_assignee TEXT NOT NULL DEFAULT '',
                    jira_fix_version TEXT NOT NULL DEFAULT '',
                    fix_state TEXT NOT NULL DEFAULT 'unfixed',
                    verified INTEGER NOT NULL DEFAULT 0,
                    note TEXT NOT NULL DEFAULT '',

                    -- Git & build sync metadata
                    git_branch TEXT NOT NULL DEFAULT '',
                    git_commit TEXT NOT NULL DEFAULT '',
                    git_merged_at TEXT NOT NULL DEFAULT '',
                    git_in_apk INTEGER NOT NULL DEFAULT 0,
                    git_label TEXT NOT NULL DEFAULT '',
                    git_detail TEXT NOT NULL DEFAULT '',

                    history_json TEXT NOT NULL DEFAULT '[]',
                    updated_at TEXT NOT NULL DEFAULT '',
                    created_ts REAL NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    round_num INTEGER,
                    run_time TEXT NOT NULL DEFAULT '',
                    device_id TEXT NOT NULL DEFAULT '',
                    apk TEXT NOT NULL DEFAULT '',
                    server TEXT NOT NULL DEFAULT '',
                    focus TEXT NOT NULL DEFAULT '',
                    result TEXT NOT NULL DEFAULT '',
                    details TEXT NOT NULL DEFAULT '',
                    screenshots_json TEXT NOT NULL DEFAULT '[]',
                    created_ts REAL NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS devices (
                    device_id TEXT PRIMARY KEY,
                    device_name TEXT NOT NULL DEFAULT '',
                    owner TEXT NOT NULL DEFAULT '',
                    apk TEXT NOT NULL DEFAULT '',
                    server TEXT NOT NULL DEFAULT '',
                    focus TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'offline',
                    started_at TEXT NOT NULL DEFAULT '',
                    last_heartbeat REAL NOT NULL DEFAULT 0,
                    offline_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS notifications (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL DEFAULT 'state',
                    title TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    issue_id TEXT NOT NULL DEFAULT '',
                    color TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT '',
                    created_ts REAL NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL DEFAULT ''
                );
                """
            )

    def set_meta(self, key: str, value: Any) -> None:
        val_str = value if isinstance(value, str) else _json_dumps(value)
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, val_str),
            )

    def get_meta(self, key: str, default: Any = None) -> Any:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            if not row:
                return default
            try:
                return json.loads(row["value"])
            except Exception:
                return row["value"]

    def _row_to_issue(self, r: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": r["id"],
            "severity": r["severity"],
            "category": r["category"],
            "module": r["module"],
            "title": r["title"],
            "summary": r["summary"],
            "steps": _json_loads(r["steps_json"], []),
            "evidence": r["evidence"],
            "suggestion": r["suggestion"],
            "screenshots": _json_loads(r["screenshots_json"], []),
            "foundAt": r["found_at"],
            "apkVersion": r["apk_version"],
            "branchStatus": r["branch_status"],
            "deviceId": r["device_id"],
            "source": r["source"],
            "confirmFix": r["confirm_fix"],
            "submitted": bool(r["submitted"]),
            "jira": r["jira_key"],
            "jiraUrl": r["jira_url"],
            "jiraStatus": r["jira_status"],
            "jiraAssignee": r["jira_assignee"],
            "jiraFixVersion": r["jira_fix_version"],
            "fixState": r["fix_state"],
            "verified": bool(r["verified"]),
            "note": r["note"],
            "gitSync": {
                "branch": r["git_branch"],
                "commit": r["git_commit"],
                "mergedAt": r["git_merged_at"],
                "inApk": bool(r["git_in_apk"]),
                "label": r["git_label"],
                "detail": r["git_detail"],
            } if (r["git_label"] or r["git_commit"] or r["git_branch"]) else None,
            "history": _json_loads(r["history_json"], []),
            "updatedAt": r["updated_at"],
        }

    def list_issues(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM issues ORDER BY created_ts DESC, id DESC").fetchall()
            return [self._row_to_issue(r) for r in rows]

    def get_issue(self, issue_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM issues WHERE id=?", (issue_id,)).fetchone()
            return self._row_to_issue(row) if row else None

    def next_issue_id(self, prefix: str = "QA") -> str:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT id FROM issues").fetchall()
            max_n = 0
            for r in rows:
                m = re.search(r"(\d+)$", r["id"])
                if m:
                    max_n = max(max_n, int(m.group(1)))
            return f"{prefix}-{max_n + 1:03d}"

    def upsert_issue(self, data: dict[str, Any], history_entry: str | None = None) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            issue_id = str(data.get("id") or "").strip() or self.next_issue_id()
            existing = conn.execute("SELECT * FROM issues WHERE id=?", (issue_id,)).fetchone()
            t = now_str()

            shots = normalize_screenshots(
                data.get("screenshots"),
                thumbs_dir=self.thumbs_dir,
                assets_dir=self.assets_dir,
            )
            steps = data.get("steps") or []
            if isinstance(steps, str):
                steps = [ln.strip() for ln in steps.splitlines() if ln.strip()]

            sev = normalize_severity(data.get("severity"))
            cat = str(data.get("category") or "new_bug").strip()
            jira_key = str(data.get("jira") or "").strip()
            submitted = int(bool(data.get("submitted")) or bool(jira_key))
            confirm_fix = str(data.get("confirmFix") or ("need_fix" if submitted else "none"))
            fix_state = str(data.get("fixState") or (
                "fixed" if cat in ("verified_pass", "fixed_wait_apk") else "unfixed"
            ))
            verified = int(bool(data.get("verified")) or cat == "verified_pass")

            if existing:
                hist = _json_loads(existing["history_json"], [])
                if history_entry:
                    hist.insert(0, {"time": t, "text": history_entry})
                conn.execute(
                    """
                    UPDATE issues SET
                        severity=?, category=?, module=?, title=?, summary=?,
                        steps_json=?, evidence=?, suggestion=?, screenshots_json=?,
                        found_at=?, apk_version=?, branch_status=?, device_id=?,
                        jira_key=CASE WHEN ? != '' THEN ? ELSE jira_key END,
                        submitted=CASE WHEN ? = 1 THEN 1 ELSE submitted END,
                        history_json=?, updated_at=?
                    WHERE id=?
                    """,
                    (
                        sev,
                        cat,
                        str(data.get("module") or existing["module"]),
                        str(data.get("title") or existing["title"]),
                        str(data.get("summary") or existing["summary"]),
                        _json_dumps(steps) if steps else existing["steps_json"],
                        str(data.get("evidence") or existing["evidence"]),
                        str(data.get("suggestion") or existing["suggestion"]),
                        _json_dumps(shots) if shots else existing["screenshots_json"],
                        str(data.get("foundAt") or existing["found_at"] or t),
                        str(data.get("apkVersion") or existing["apk_version"]),
                        str(data.get("branchStatus") or existing["branch_status"]),
                        str(data.get("deviceId") or existing["device_id"]),
                        jira_key,
                        jira_key,
                        submitted,
                        _json_dumps(hist[:50]),
                        t,
                        issue_id,
                    ),
                )
            else:
                hist = [{"time": str(data.get("foundAt") or t), "text": history_entry or f"真机跑测上报（{data.get('apkVersion') or 'dev'}）"}]
                conn.execute(
                    """
                    INSERT INTO issues (
                        id, severity, category, module, title, summary,
                        steps_json, evidence, suggestion, screenshots_json,
                        found_at, apk_version, branch_status, device_id, source,
                        confirm_fix, submitted, jira_key, jira_url, fix_state, verified,
                        note, history_json, updated_at, created_ts
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        issue_id,
                        sev,
                        cat,
                        str(data.get("module") or ""),
                        str(data.get("title") or ""),
                        str(data.get("summary") or data.get("actual") or ""),
                        _json_dumps(steps),
                        str(data.get("evidence") or ""),
                        str(data.get("suggestion") or ""),
                        _json_dumps(shots),
                        str(data.get("foundAt") or t),
                        str(data.get("apkVersion") or ""),
                        str(data.get("branchStatus") or ""),
                        str(data.get("deviceId") or ""),
                        str(data.get("source") or "patrol"),
                        confirm_fix,
                        submitted,
                        jira_key,
                        str(data.get("jiraUrl") or ""),
                        fix_state,
                        verified,
                        str(data.get("note") or ""),
                        _json_dumps(hist),
                        t,
                        now_ts(),
                    ),
                )
            row = conn.execute("SELECT * FROM issues WHERE id=?", (issue_id,)).fetchone()
            return self._row_to_issue(row)  # type: ignore

    def update_workflow(self, issue_id: str, patch: dict[str, Any], history_text: str | None = None) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM issues WHERE id=?", (issue_id,)).fetchone()
            if not row:
                return None
            t = now_str()
            hist = _json_loads(row["history_json"], [])
            if history_text:
                hist.insert(0, {"time": t, "text": history_text})

            submitted = int(patch["submitted"]) if "submitted" in patch else row["submitted"]
            jira_key = str(patch["jira"]).strip() if "jira" in patch else row["jira_key"]
            if jira_key:
                submitted = 1
            confirm_fix = str(patch["confirmFix"]) if "confirmFix" in patch else row["confirm_fix"]
            if submitted:
                confirm_fix = "need_fix"

            jira_url = str(patch["jiraUrl"]).strip() if "jiraUrl" in patch else row["jira_url"]
            jira_status = str(patch["jiraStatus"]).strip() if "jiraStatus" in patch else row["jira_status"]
            jira_assignee = str(patch["jiraAssignee"]).strip() if "jiraAssignee" in patch else row["jira_assignee"]
            jira_fix_ver = str(patch["jiraFixVersion"]).strip() if "jiraFixVersion" in patch else row["jira_fix_version"]
            fix_state = str(patch["fixState"]) if "fixState" in patch else row["fix_state"]
            verified = int(patch["verified"]) if "verified" in patch else row["verified"]
            note = str(patch["note"])[:300] if "note" in patch else row["note"]

            git_sync = patch.get("gitSync")
            git_branch = str(git_sync.get("branch", "")) if isinstance(git_sync, dict) else row["git_branch"]
            git_commit = str(git_sync.get("commit", "")) if isinstance(git_sync, dict) else row["git_commit"]
            git_merged_at = str(git_sync.get("mergedAt", "")) if isinstance(git_sync, dict) else row["git_merged_at"]
            git_in_apk = int(bool(git_sync.get("inApk", False))) if isinstance(git_sync, dict) else row["git_in_apk"]
            git_label = str(git_sync.get("label", "")) if isinstance(git_sync, dict) else row["git_label"]
            git_detail = str(git_sync.get("detail", "")) if isinstance(git_sync, dict) else row["git_detail"]

            conn.execute(
                """
                UPDATE issues SET
                    confirm_fix=?, submitted=?, jira_key=?, jira_url=?,
                    jira_status=?, jira_assignee=?, jira_fix_version=?,
                    fix_state=?, verified=?, note=?,
                    git_branch=?, git_commit=?, git_merged_at=?, git_in_apk=?, git_label=?, git_detail=?,
                    history_json=?, updated_at=?
                WHERE id=?
                """,
                (
                    confirm_fix, submitted, jira_key, jira_url,
                    jira_status, jira_assignee, jira_fix_ver,
                    fix_state, verified, note,
                    git_branch, git_commit, git_merged_at, git_in_apk, git_label, git_detail,
                    _json_dumps(hist[:50]), t, issue_id,
                ),
            )
            updated_row = conn.execute("SELECT * FROM issues WHERE id=?", (issue_id,)).fetchone()
            return self._row_to_issue(updated_row) if updated_row else None

    # Compatibility marks dict for legacy /api/marks consumers
    def get_legacy_marks(self) -> dict[str, dict[str, str]]:
        out: dict[str, dict[str, str]] = {}
        for it in self.list_issues():
            if it["confirmFix"] != "none" or it["note"]:
                out[it["id"]] = {
                    "state": it["confirmFix"],
                    "note": it["note"],
                    "updatedAt": it["updatedAt"],
                }
        return out

    # Patrol Runs
    def add_run(self, data: dict[str, Any]) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            shots = normalize_screenshots(
                data.get("screenshots"),
                thumbs_dir=self.thumbs_dir,
                assets_dir=self.assets_dir,
            )
            t = now_str()
            round_num = data.get("round")
            if round_num is None:
                row = conn.execute("SELECT COALESCE(MAX(round_num), 0) AS m FROM runs").fetchone()
                round_num = int(row["m"]) + 1
            cur = conn.execute(
                """
                INSERT INTO runs(round_num, run_time, device_id, apk, server, focus, result, details, screenshots_json, created_ts)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(round_num),
                    str(data.get("time") or t),
                    str(data.get("deviceId") or ""),
                    str(data.get("apk") or ""),
                    str(data.get("server") or ""),
                    str(data.get("focus") or data.get("scenarios") or ""),
                    str(data.get("result") or ""),
                    str(data.get("details") or ""),
                    _json_dumps(shots),
                    now_ts(),
                ),
            )
            row = conn.execute("SELECT * FROM runs WHERE id=?", (cur.lastrowid,)).fetchone()
            return self._row_to_run(row)

    def _row_to_run(self, r: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": r["id"],
            "round": r["round_num"],
            "time": r["run_time"],
            "deviceId": r["device_id"],
            "apk": r["apk"],
            "server": r["server"],
            "focus": r["focus"],
            "result": r["result"],
            "details": r["details"],
            "screenshots": _json_loads(r["screenshots_json"], []),
        }

    def list_runs(self, limit: int = 80) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM runs ORDER BY round_num DESC, id DESC LIMIT ?", (limit,)).fetchall()
            return [self._row_to_run(r) for r in rows]

    # Devices (Online / Heartbeat / Offline / TTL Expiry)
    def device_online(self, data: dict[str, Any]) -> dict[str, Any]:
        dev_id = str(data.get("deviceId") or data.get("id") or "").strip()
        if not dev_id:
            raise ValueError("deviceId is required")
        t = now_str()
        ts = now_ts()
        raw_name = str(data.get("deviceName") or data.get("name") or "").strip()
        with self._lock, self._connect() as conn:
            existing = conn.execute("SELECT * FROM devices WHERE device_id=?", (dev_id,)).fetchone()
            started = existing["started_at"] if (existing and existing["status"] == "online") else t
            final_name = raw_name or (existing["device_name"] if existing else dev_id)
            conn.execute(
                """
                INSERT INTO devices(device_id, device_name, owner, apk, server, focus, status, started_at, last_heartbeat, offline_at)
                VALUES (?, ?, ?, ?, ?, ?, 'online', ?, ?, '')
                ON CONFLICT(device_id) DO UPDATE SET
                    device_name=excluded.device_name,
                    owner=CASE WHEN excluded.owner != '' THEN excluded.owner ELSE devices.owner END,
                    apk=CASE WHEN excluded.apk != '' THEN excluded.apk ELSE devices.apk END,
                    server=CASE WHEN excluded.server != '' THEN excluded.server ELSE devices.server END,
                    focus=CASE WHEN excluded.focus != '' THEN excluded.focus ELSE devices.focus END,
                    status='online',
                    started_at=excluded.started_at,
                    last_heartbeat=excluded.last_heartbeat,
                    offline_at=''
                """,
                (
                    dev_id,
                    final_name,
                    str(data.get("owner") or ""),
                    str(data.get("apk") or ""),
                    str(data.get("server") or ""),
                    str(data.get("focus") or ("" if existing else "真机巡检中")),
                    started,
                    ts,
                ),
            )
            row = conn.execute("SELECT * FROM devices WHERE device_id=?", (dev_id,)).fetchone()
            return self._row_to_device(row)

    def device_offline(self, dev_id: str) -> dict[str, Any] | None:
        t = now_str()
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM devices WHERE device_id=?", (dev_id,)).fetchone()
            if not row:
                return None
            conn.execute("UPDATE devices SET status='offline', offline_at=? WHERE device_id=?", (t, dev_id))
            row = conn.execute("SELECT * FROM devices WHERE device_id=?", (dev_id,)).fetchone()
            return self._row_to_device(row)

    def delete_device(self, dev_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM devices WHERE device_id=?", (dev_id,))
            return cur.rowcount > 0

    def clear_offline_devices(self) -> int:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM devices WHERE status != 'online'")
            return cur.rowcount

    def expire_stale_devices(self, ttl_sec: int) -> list[dict[str, Any]]:
        cutoff = now_ts() - max(15, ttl_sec)
        t = now_str()
        expired: list[dict[str, Any]] = []
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM devices WHERE status='online' AND last_heartbeat < ?",
                (cutoff,),
            ).fetchall()
            for r in rows:
                conn.execute("UPDATE devices SET status='offline', offline_at=? WHERE device_id=?", (t, r["device_id"]))
                d = self._row_to_device(r)
                d["status"] = "offline"
                d["offlineAt"] = t
                expired.append(d)
        return expired

    def _row_to_device(self, r: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": r["device_id"],
            "name": r["device_name"],
            "owner": r["owner"],
            "apk": r["apk"],
            "server": r["server"],
            "focus": r["focus"],
            "status": r["status"],
            "startedAt": r["started_at"],
            "lastHeartbeat": r["last_heartbeat"],
            "offlineAt": r["offline_at"],
        }

    def list_devices(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM devices ORDER BY CASE status WHEN 'online' THEN 0 ELSE 1 END, last_heartbeat DESC"
            ).fetchall()
            return [self._row_to_device(r) for r in rows]

    # Notifications
    def add_notification(self, event_type: str, title: str, description: str = "", issue_id: str = "", color: str = "") -> dict[str, Any]:
        t = now_str()
        ts = now_ts()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO notifications(event_type, title, description, issue_id, color, created_at, created_ts) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (event_type, title, description, issue_id, color, t, ts),
            )
            nid = cur.lastrowid
        return {
            "id": f"n_{nid}",
            "type": event_type,
            "title": title,
            "desc": description,
            "issueId": issue_id,
            "color": color,
            "time": t[5:] if len(t) >= 16 else t,
        }

    def list_notifications(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM notifications ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return [
                {
                    "id": f"n_{r['id']}",
                    "type": r["event_type"],
                    "title": r["title"],
                    "desc": r["description"],
                    "issueId": r["issue_id"],
                    "color": r["color"],
                    "time": r["created_at"][5:] if len(r["created_at"]) >= 16 else r["created_at"],
                }
                for r in rows
            ]
