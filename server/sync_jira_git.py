"""Periodic & on-demand Jira + local Git status synchronizer for Mac build machine."""
from __future__ import annotations

import base64
import json
import os
import re
import ssl
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from .config import PlatformConfig, load_env_file
from .db import PlatformDB, now_str


JIRA_KEY_RE = re.compile(r"\b([A-Z]{2,10}-\d+)\b")


def map_jira_status(status_name: str, resolution: str = "") -> tuple[str, bool]:
    """Map Jira status/resolution -> (fixState, verified)."""
    s = f"{status_name} {resolution}".lower()
    if any(k in s for k in ("closed", "已关闭", "完成", "done", "verified", "已验收")):
        return ("fixed", True)
    if any(k in s for k in ("resolved", "已解决", "待验收", "待验证", "待复验", "待测试", "待回归", "fixed", "已修复")):
        return ("fixed", False)
    if any(k in s for k in ("in progress", "处理中", "开发中", "修改中", "fixing")):
        return ("fixing", False)
    return ("unfixed", False)


class JiraClient:
    """Zero-dependency Jira REST API client reading ~/.env.jira (compatible with jira-bug-creator)."""

    def __init__(self, cfg: PlatformConfig):
        self.cfg = cfg
        env = {**load_env_file(cfg.jira_env_file), **os.environ}
        self.base_url = (
            cfg.jira_base_url
            or env.get("JIRA_URL")
            or env.get("JIRA_BASE_URL")
            or env.get("JIRA_SERVER")
            or ""
        ).rstrip("/")
        self.token = (
            env.get("JIRA_PAT")
            or env.get("JIRA_TOKEN")
            or env.get("JIRA_API_TOKEN")
            or ""
        )
        self.username = env.get("JIRA_USERNAME") or env.get("JIRA_EMAIL") or env.get("JIRA_USER") or ""
        self.password = env.get("JIRA_PASSWORD") or ""
        self._ssl_ctx = self._build_ssl_context(env)

    @staticmethod
    def _build_ssl_context(env: dict[str, str]) -> ssl.SSLContext:
        # Respect explicit CA bundle or macOS native system trust store (/etc/ssl/cert.pem)
        for ca in (
            env.get("JIRA_CA_BUNDLE"),
            env.get("SSL_CERT_FILE"),
            "/etc/ssl/cert.pem",
            "/opt/homebrew/etc/openssl@3/cert.pem",
            "/usr/local/etc/openssl@3/cert.pem",
        ):
            if ca and os.path.isfile(ca):
                return ssl.create_default_context(cafile=ca)
        try:
            import certifi  # type: ignore
            return ssl.create_default_context(cafile=certifi.where())
        except Exception:
            pass
        return ssl.create_default_context()

    @property
    def configured(self) -> bool:
        return bool(self.base_url and (self.token or (self.username and self.password)))

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if self.username and (self.password or self.token):
            secret = self.password or self.token
            b64 = base64.b64encode(f"{self.username}:{secret}".encode("utf-8")).decode("ascii")
            headers["Authorization"] = f"Basic {b64}"
        elif self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def _get_json(self, path: str, params: dict[str, Any] | None = None, timeout: int = 15) -> Any:
        url = f"{self.base_url}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers=self._headers(), method="GET")
        with urllib.request.urlopen(req, timeout=timeout, context=self._ssl_ctx) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def fetch_issues_by_keys(self, keys: list[str]) -> dict[str, dict[str, Any]]:
        clean = sorted({k.strip().upper() for k in keys if JIRA_KEY_RE.fullmatch(k.strip().upper())})
        if not clean or not self.configured:
            return {}
        out: dict[str, dict[str, Any]] = {}
        # Batch 60 keys per JQL request
        for i in range(0, len(clean), 60):
            batch = clean[i : i + 60]
            jql = f"key in ({','.join(batch)})"
            data = self._get_json(
                "/rest/api/2/search",
                {
                    "jql": jql,
                    "maxResults": len(batch),
                    "fields": "summary,status,assignee,fixVersions,resolution,updated",
                },
            )
            for item in data.get("issues") or []:
                f = item.get("fields") or {}
                key = item.get("key", "")
                if not key:
                    continue
                status_name = (f.get("status") or {}).get("name") or ""
                resolution = (f.get("resolution") or {}).get("name") or ""
                assignee = (f.get("assignee") or {}).get("displayName") or (f.get("assignee") or {}).get("name") or ""
                fix_vers = [v.get("name", "") for v in (f.get("fixVersions") or []) if v.get("name")]
                out[key] = {
                    "key": key,
                    "url": f"{self.base_url}/browse/{key}",
                    "summary": f.get("summary") or "",
                    "status": status_name,
                    "resolution": resolution,
                    "assignee": assignee,
                    "fixVersion": ", ".join(fix_vers),
                    "updated": f.get("updated") or "",
                }
        return out

    def fetch_recent_project_issues(self, project: str, limit: int = 120) -> list[dict[str, Any]]:
        if not self.configured:
            return []
        jql = f'project = "{project}" AND issuetype = Bug ORDER BY updated DESC'
        data = self._get_json(
            "/rest/api/2/search",
            {
                "jql": jql,
                "maxResults": limit,
                "fields": "summary,status,assignee,fixVersions,labels",
            },
        )
        out = []
        for item in data.get("issues") or []:
            f = item.get("fields") or {}
            out.append({
                "key": item.get("key", ""),
                "summary": f.get("summary") or "",
                "status": (f.get("status") or {}).get("name") or "",
                "assignee": (f.get("assignee") or {}).get("displayName") or "",
            })
        return out

    def fetch_active_versions(self, project: str) -> list[str]:
        if not self.configured:
            return []
        data = self._get_json(f"/rest/api/2/project/{project}/versions")
        vers = [v.get("name", "") for v in (data or []) if not v.get("archived") and not v.get("released") and v.get("name")]
        return vers[-12:]

    def fetch_allowed_priorities(self, project: str) -> list[str]:
        if not self.configured:
            return []
        try:
            meta = self._get_json(
                "/rest/api/2/issue/createmeta",
                {"projectKeys": project, "issuetypeNames": "Bug", "expand": "projects.issuetypes.fields"},
            )
            for proj in meta.get("projects") or []:
                for itype in proj.get("issuetypes") or []:
                    prio = (itype.get("fields") or {}).get("priority") or {}
                    vals = [str(v.get("name") or "").strip() for v in (prio.get("allowedValues") or []) if v.get("name")]
                    if vals:
                        return vals
        except Exception:
            pass
        try:
            # Jira 9+ endpoint fallback
            types = self._get_json(f"/rest/api/2/issue/createmeta/{project}/issuetypes")
            for itype in (types.get("values") or types.get("issueTypes") or []):
                if str(itype.get("name") or "").lower() in ("bug", "缺陷"):
                    fields = self._get_json(f"/rest/api/2/issue/createmeta/{project}/issuetypes/{itype['id']}")
                    for f in (fields.get("values") or fields.get("fields") or []):
                        if f.get("fieldId") == "priority" or f.get("key") == "priority":
                            vals = [str(v.get("name") or "").strip() for v in (f.get("allowedValues") or []) if v.get("name")]
                            if vals:
                                return vals
        except Exception:
            pass
        try:
            all_p = self._get_json("/rest/api/2/priority")
            return [str(v.get("name") or "").strip() for v in (all_p or []) if v.get("name")]
        except Exception:
            return []


class GitScanner:
    """Scans local Mac build-machine Git repos for NK-xxxx branches, merges into dev, and APK inclusion."""

    def __init__(self, cfg: PlatformConfig):
        self.cfg = cfg

    def _run_git(self, repo_path: Path, args: list[str], timeout: int = 20) -> str:
        res = subprocess.run(
            ["git", "-C", str(repo_path), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return res.stdout.strip() if res.returncode == 0 else ""

    def _read_latest_apk_head(self) -> tuple[str, str]:
        """Optional JSON or text file on Mac build machine storing latest dev APK commit & build label."""
        p_str = self.cfg.latest_apk_head_file
        if not p_str:
            return ("", "")
        p = Path(p_str)
        if not p.is_file():
            return ("", "")
        raw = p.read_text(encoding="utf-8", errors="ignore").strip()
        try:
            obj = json.loads(raw)
            return (str(obj.get("commit") or obj.get("head") or ""), str(obj.get("build") or obj.get("apk") or ""))
        except Exception:
            parts = raw.split()
            return (parts[0] if parts else "", parts[1] if len(parts) > 1 else "")

    def scan_keys(self, jira_keys: list[str]) -> dict[str, dict[str, Any]]:
        if not self.cfg.git_enabled or not self.cfg.git_repos or not jira_keys:
            return {}
        wanted = {k.upper() for k in jira_keys if k}
        results: dict[str, dict[str, Any]] = {}
        apk_head, apk_label = self._read_latest_apk_head()

        for repo in self.cfg.git_repos:
            rpath = Path(os.path.expandvars(os.path.expanduser(str(repo.get("path") or ""))))
            if not (rpath / ".git").exists():
                continue
            dev_branch = str(repo.get("devBranch") or "origin/dev")
            rname = str(repo.get("name") or rpath.name)

            # Fast quiet fetch (ignore transient network errors)
            try:
                self._run_git(rpath, ["fetch", "--quiet", "--prune"], timeout=25)
            except Exception:
                pass

            # 1. Check merged commits on devBranch in last 21 days
            log_out = self._run_git(
                rpath,
                ["log", dev_branch, "--since=21 days ago", "--pretty=format:%H\t%cs\t%an\t%s"],
                timeout=20,
            )
            for ln in log_out.splitlines():
                parts = ln.split("\t", 3)
                if len(parts) < 4:
                    continue
                sha, date_s, author, subject = parts
                for m in JIRA_KEY_RE.findall(subject.upper()):
                    if m in wanted and m not in results:
                        in_apk = False
                        if apk_head:
                            chk = subprocess.run(
                                ["git", "-C", str(rpath), "merge-base", "--is-ancestor", sha, apk_head],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                timeout=8,
                            )
                            in_apk = chk.returncode == 0
                        label = f"📦 已合 dev · 进包 {apk_label}" if (in_apk and apk_label) else (
                            "📦 已合 dev · 已进包" if in_apk else f"🔀 已合 dev ({sha[:7]})"
                        )
                        results[m] = {
                            "branch": dev_branch,
                            "commit": sha[:10],
                            "mergedAt": date_s,
                            "inApk": in_apk,
                            "label": label,
                            "detail": f"[{rname}] {sha[:8]} ({author}, {date_s}): {subject}",
                        }

            # 2. Check remote feature branches for remaining keys
            remaining = wanted - set(results.keys())
            if remaining:
                br_out = self._run_git(rpath, ["branch", "-r"], timeout=15)
                for br in br_out.splitlines():
                    bname = br.strip()
                    for m in JIRA_KEY_RE.findall(bname.upper()):
                        if m in remaining and m not in results:
                            results[m] = {
                                "branch": bname,
                                "commit": "",
                                "mergedAt": "",
                                "inApk": False,
                                "label": "🌿 分支开发中",
                                "detail": f"[{rname}] 检测到开发分支 {bname}",
                            }
        return results


class JiraGitSynchronizer:
    def __init__(self, cfg: PlatformConfig, db: PlatformDB, on_change: Callable[[str, dict[str, Any]], None]):
        self.cfg = cfg
        self.db = db
        self.on_change = on_change
        self.jira = JiraClient(cfg)
        self.git = GitScanner(cfg)

    def sync_now(self, issue_ids: list[str] | None = None) -> dict[str, Any]:
        issues = self.db.list_issues()
        if issue_ids:
            wanted_ids = set(issue_ids)
            issues = [it for it in issues if it["id"] in wanted_ids]

        linked = [it for it in issues if it.get("jira")]
        jira_keys = [it["jira"].upper() for it in linked]

        jira_map: dict[str, dict[str, Any]] = {}
        git_map: dict[str, dict[str, Any]] = {}
        errors: list[str] = []

        if self.cfg.jira_enabled and self.jira.configured and jira_keys:
            try:
                jira_map = self.jira.fetch_issues_by_keys(jira_keys)
                vers = self.jira.fetch_active_versions(self.cfg.jira_project)
                if vers:
                    self.db.set_meta("jira_active_versions", vers)
                prios = self.jira.fetch_allowed_priorities(self.cfg.jira_project)
                if prios:
                    self.db.set_meta("jira_allowed_priorities", prios)
            except Exception as e:
                errors.append(f"Jira: {e}")

        if self.cfg.git_enabled and jira_keys:
            try:
                git_map = self.git.scan_keys(jira_keys)
            except Exception as e:
                errors.append(f"Git: {e}")

        changed_ids: list[str] = []
        for it in linked:
            jkey = it["jira"].upper()
            jinfo = jira_map.get(jkey)
            ginfo = git_map.get(jkey)
            if not jinfo and not ginfo:
                continue

            patch: dict[str, Any] = {}
            notes: list[str] = []

            if jinfo:
                new_fix, new_ver = map_jira_status(jinfo["status"], jinfo["resolution"])
                if jinfo["status"] != it.get("jiraStatus"):
                    notes.append(f"Jira {jkey} → {jinfo['status']}")
                patch.update({
                    "jiraUrl": jinfo["url"],
                    "jiraStatus": jinfo["status"],
                    "jiraAssignee": jinfo["assignee"],
                    "jiraFixVersion": jinfo["fixVersion"],
                    "fixState": new_fix,
                    "verified": new_ver,
                })

            if ginfo:
                prev_git = it.get("gitSync") or {}
                if ginfo.get("label") != prev_git.get("label") or ginfo.get("commit") != prev_git.get("commit"):
                    notes.append(f"Git: {ginfo['label']}")
                patch["gitSync"] = ginfo
                if not jinfo and ginfo.get("branch") and it.get("fixState") == "unfixed":
                    patch["fixState"] = "fixing"

            if notes:
                hist_txt = f"[Jira/Git 自动同步] {' · '.join(notes)}"
                updated = self.db.update_workflow(it["id"], patch, history_text=hist_txt)
                if updated:
                    changed_ids.append(it["id"])
                    notif = self.db.add_notification(
                        "fix",
                        f"{it['id']} ({jkey}) 研发状态更新",
                        " · ".join(notes),
                        issue_id=it["id"],
                        color="t-green" if updated["fixState"] == "fixed" else "t-orange",
                    )
                    self.on_change("issue_updated", {"issue": updated, "notification": notif})

        synced_at = now_str()
        self.db.set_meta("last_sync_at", synced_at)
        summary = {
            "ok": len(errors) == 0,
            "syncedAt": synced_at,
            "checked": len(linked),
            "changed": changed_ids,
            "jiraConfigured": self.jira.configured,
            "activeVersions": self.db.get_meta("jira_active_versions") or [],
            "allowedPriorities": self.db.get_meta("jira_allowed_priorities") or [],
            "errors": errors,
        }
        self.on_change("sync_status", summary)
        return summary
