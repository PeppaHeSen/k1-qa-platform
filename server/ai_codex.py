"""Codex CLI integration + jira-bug-creator async submission pipeline.

Workflow for bug submission:
  1. User clicks single/batch create -> confirms in lightweight sheet -> POST /api/ai/submit-bugs
  2. Backend enqueues background job; for each issue:
     a) Dedup phase: fetches recent Jira (NK) bugs + platform issues and asks Codex CLI
        (sandbox=read-only) whether a duplicate already exists.
     b) If duplicate found -> marks item `dup_found`, notifies frontend so user can choose
        either "Link Existing Jira" or "Force Create New".
     c) If no duplicate -> asks Codex CLI to assemble the strict 12-field JSON required by
        `jira-bug-creator/scripts/submit_from_json.py`, validates via `--check`, then
        executes `submit_from_json.py` to file the real Jira issue + upload screenshots.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import traceback
import uuid
from pathlib import Path
from typing import Any, Callable

from .config import PlatformConfig
from .db import PlatformDB, now_str
from .sync_jira_git import JiraClient


JIRA_KEY_RE = re.compile(r"\b([A-Z]{2,10}-\d+)\b")


class CodexService:
    def __init__(
        self,
        cfg: PlatformConfig,
        db: PlatformDB,
        jira: JiraClient,
        emit: Callable[[str, dict[str, Any]], None],
    ):
        self.cfg = cfg
        self.db = db
        self.jira = jira
        self.emit = emit
        self._sem = threading.Semaphore(cfg.codex_max_concurrency)
        self._jobs_lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._load_persisted_jobs()

    def _load_persisted_jobs(self) -> None:
        try:
            cached = self.db.get_meta("ai_jobs_cache") or []
            if isinstance(cached, list):
                for j in cached[-12:]:
                    if isinstance(j, dict) and j.get("jobId"):
                        # Mark interrupted running jobs as error so UI won't spin forever
                        if j.get("status") == "running":
                            j["status"] = "done"
                        self._jobs[j["jobId"]] = j
        except Exception:
            pass

    def _persist_jobs(self) -> None:
        try:
            with self._jobs_lock:
                recent = list(self._jobs.values())[-12:]
            self.db.set_meta("ai_jobs_cache", recent)
        except Exception:
            pass

    def _enrich_duplicate(self, dup: dict[str, Any] | None, candidates: list[dict[str, Any]]) -> dict[str, Any] | None:
        if not dup or not isinstance(dup, dict):
            return None
        dkey = str(dup.get("duplicateKey") or "").strip()
        did = str(dup.get("duplicateIssueId") or "").strip()
        summary = str(dup.get("summary") or "").strip()
        status = str(dup.get("status") or "").strip()
        url = str(dup.get("url") or "").strip()
        reason = str(dup.get("reason") or "语义高度相似").strip()

        matched = None
        for c in candidates:
            ckey = str(c.get("key") or c.get("jira") or "").strip()
            cid = str(c.get("id") or "").strip()
            if (dkey and (ckey == dkey or cid == dkey)) or (did and cid == did):
                matched = c
                break
        if matched:
            if not dkey:
                dkey = str(matched.get("key") or matched.get("jira") or matched.get("id") or "").strip()
            if not did and matched.get("id"):
                did = str(matched.get("id") or "").strip()
            if not summary:
                summary = str(matched.get("summary") or matched.get("title") or "").strip()
            if not status:
                status = str(matched.get("status") or "").strip()
        if not url and dkey and JIRA_KEY_RE.fullmatch(dkey) and self.jira.base_url:
            url = f"{self.jira.base_url}/browse/{dkey}"
        return {
            "duplicateKey": dkey,
            "duplicateIssueId": did,
            "summary": summary[:140],
            "status": status,
            "url": url,
            "reason": reason,
        }

    def codex_available(self) -> bool:
        return bool(self.cfg.codex_enabled and shutil.which(self.cfg.codex_command))

    def creator_skill_ready(self) -> bool:
        if not self.cfg.jira_creator_skill_dir:
            return False
        return (Path(self.cfg.jira_creator_skill_dir) / "scripts" / "submit_from_json.py").is_file()

    def list_jobs(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._jobs_lock:
            jobs = list(self._jobs.values())
        return list(reversed(jobs[-limit:]))

    def _run_codex_exec(
        self,
        prompt: str,
        images: list[Path] | None = None,
        output_schema: dict[str, Any] | None = None,
    ) -> str:
        cmd = [self.cfg.codex_command, "exec", "--sandbox", "read-only"]
        if self.cfg.codex_model:
            cmd += ["-m", self.cfg.codex_model]
        if self.cfg.codex_profile:
            cmd += ["-p", self.cfg.codex_profile]

        tmp_files: list[Path] = []
        out_file = Path(tempfile.mkstemp(prefix="codex_out_", suffix=".txt")[1])
        tmp_files.append(out_file)
        cmd += ["-o", str(out_file)]

        if output_schema:
            schema_file = Path(tempfile.mkstemp(prefix="codex_schema_", suffix=".json")[1])
            schema_file.write_text(json.dumps(output_schema, ensure_ascii=False), encoding="utf-8")
            tmp_files.append(schema_file)
            cmd += ["--output-schema", str(schema_file)]

        for img in (images or [])[:2]:
            if img.is_file():
                cmd += ["-i", str(img)]

        cmd.append(prompt)

        try:
            with self._sem:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=self.cfg.codex_timeout_sec,
                    encoding="utf-8",
                    errors="replace",
                )
            if out_file.is_file():
                txt = out_file.read_text(encoding="utf-8", errors="replace").strip()
                if txt:
                    return txt
            if proc.returncode != 0:
                raise RuntimeError(proc.stderr.strip() or proc.stdout.strip() or f"codex exited {proc.returncode}")
            return proc.stdout.strip()
        finally:
            for f in tmp_files:
                try:
                    f.unlink(missing_ok=True)
                except Exception:
                    pass

    def _local_dup_fallback(self, issue: dict[str, Any], candidates: list[dict[str, Any]]) -> dict[str, Any] | None:
        mod_a = (issue.get("module") or "").split("/")[0].strip()
        words = re.findall(r"[\u4e00-\u9fa5]{2,4}|[A-Za-z0-9_]{4,}", issue.get("title") or "")
        for c in candidates:
            if c.get("id") == issue["id"]:
                continue
            title_b = str(c.get("summary") or c.get("title") or "")
            hit = [w for w in words if len(w) >= 2 and w in title_b]
            same_mod = bool(mod_a and mod_a in (c.get("module") or title_b))
            if (same_mod and len(hit) >= 2) or len(hit) >= 4:
                return self._enrich_duplicate({
                    "duplicateKey": c.get("key") or c.get("jira") or c.get("id") or "",
                    "duplicateIssueId": c.get("id") or "",
                    "summary": title_b[:140],
                    "status": c.get("status") or "",
                    "reason": f"关键词重合：{' / '.join(hit[:3])}",
                }, candidates)
        return None

    @staticmethod
    def _pick_jira_version(active_vers: list[str], apk_version: str) -> str:
        if not active_vers:
            return "1.0.605"
        # Try matching 3-digit minor version from apkVersion (e.g. 605 in 1.0.605.9031)
        m = re.search(r"(?:1\.0\.|v)?(\d{3})\b", str(apk_version or ""))
        if m:
            code = m.group(1)
            for v in reversed(active_vers):
                if code in v:
                    return v
        return active_vers[-1]

    @staticmethod
    def _extract_json_obj(raw: str) -> dict[str, Any]:
        txt = raw.strip()
        m = re.search(r"```(?:json)?\s*(\{[\s\S]*\})\s*```", txt)
        if m:
            txt = m.group(1)
        else:
            start = txt.find("{")
            end = txt.rfind("}")
            if start >= 0 and end > start:
                txt = txt[start : end + 1]
        obj = json.loads(txt)
        if not isinstance(obj, dict):
            raise ValueError("Codex response JSON is not an object")
        return obj

    @staticmethod
    def _pick_jira_priority(allowed_prios: list[str], sev: str, candidate: str = "") -> str:
        # Allowed values accepted by submit_from_json.py & Jira NK project
        if allowed_prios and candidate in allowed_prios:
            return candidate
        # Normalize common synonyms (e.g. 普通/中/一般) against real Jira allowed list
        pref_by_sev = {
            "P0": ["非常高", "最高", "高"],
            "P1": ["高", "较高", "非常高"],
            "P2": ["中", "一般", "高", "低"],
            "P3": ["低", "较低", "最低", "中", "一般"],
        }
        if candidate in ("普通", "一般", "中"):
            prefs = ["中", "一般", "低", "高"]
        else:
            prefs = pref_by_sev.get(sev, ["一般", "中", "高", "低"])
        if allowed_prios:
            for p in prefs:
                if p in allowed_prios:
                    return p
            return allowed_prios[min(len(allowed_prios) - 1, 2)]
        return {"P0": "非常高", "P1": "高", "P2": "一般", "P3": "低"}.get(sev, "一般")

    def _check_dup_and_draft(
        self,
        issue: dict[str, Any],
        extra_note: str,
        recent_jira: list[dict[str, Any]],
        existing_issues: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Ask Codex CLI to (1) check duplicate against Jira & platform, (2) draft 12-field JSON."""
        active_vers = self.db.get_meta("jira_active_versions") or []
        allowed_prios = self.db.get_meta("jira_allowed_priorities") or []
        if self.cfg.jira_enabled and self.jira.configured:
            if not active_vers:
                try:
                    active_vers = self.jira.fetch_active_versions(self.cfg.jira_project)
                    if active_vers:
                        self.db.set_meta("jira_active_versions", active_vers)
                except Exception as e:
                    print(f"[Codex] fetch_active_versions warn: {e}", file=sys.stderr, flush=True)
            if not allowed_prios:
                try:
                    allowed_prios = self.jira.fetch_allowed_priorities(self.cfg.jira_project)
                    if allowed_prios:
                        self.db.set_meta("jira_allowed_priorities", allowed_prios)
                except Exception as e:
                    print(f"[Codex] fetch_allowed_priorities warn: {e}", file=sys.stderr, flush=True)
        default_ver = self._pick_jira_version(active_vers, str(issue.get("apkVersion") or ""))
        sev = str(issue.get("severity") or "P2").upper()
        default_prio = self._pick_jira_priority(allowed_prios, sev)

        candidates = [
            {"key": j["key"], "summary": j["summary"], "status": j["status"]}
            for j in recent_jira[:60]
        ] + [
            {
                "id": x["id"],
                "jira": x.get("jira", ""),
                "module": x.get("module", ""),
                "title": x.get("title", ""),
                "status": x.get("jiraStatus") or ("已关闭" if x.get("verified") else ("待复验" if x.get("fixState") == "fixed" else "已建单")),
            }
            for x in existing_issues
            if x["id"] != issue["id"] and (x.get("submitted") or x.get("jira"))
        ]

        # Build deterministic fallback draft aligned with submit_from_json.py
        sev = str(issue.get("severity") or "P2").upper()
        feat = (issue.get("module") or "游戏功能").split("/")[0].strip() or "游戏功能"
        steps_txt = "\n".join(f"{i + 1}. {s}" for i, s in enumerate(issue.get("steps") or []))
        attachments = []
        for s in issue.get("screenshots") or []:
            rel = s.get("rel") or ""
            if rel.startswith("assets/"):
                fp = self.cfg.assets_dir / rel[len("assets/"):]
                if fp.is_file():
                    attachments.append(str(fp))

        jira_user = self.jira.username.split("@")[0] if self.jira.username else ""
        default_assignee = (
            os.environ.get("JIRA_DEFAULT_ASSIGNEE")
            or jira_user
            or "hesen"
        )
        raw_title = str(issue.get("title") or "").strip()
        summary_str = raw_title if raw_title.startswith("【") else f"【{feat}】{raw_title}"
        if len(summary_str) > 120:
            summary_str = summary_str[:119] + "…"
        fallback_draft = {
            "summary": summary_str,
            "feature": feat,
            "department": "策划" if any(k in raw_title for k in ("文案", "错别字", "配置")) else "客户端",
            "bug_level": {"P0": "A", "P1": "B", "P2": "C", "P3": "D"}.get(sev, "C"),
            "priority": default_prio,
            "version": default_ver,
            "affect_version": default_ver,
            "description": "\n".join(filter(None, [
                f"包体：{issue.get('apkVersion') or 'dev'}",
                f"复现步骤：\n{steps_txt}" if steps_txt else "",
                f"补充说明：{extra_note}" if extra_note else "",
            ])),
            "actual": issue.get("summary") or raw_title,
            "expected": "功能与界面表现正常，无报错、遮挡或状态残留。",
            "assignee": default_assignee,
            "reproduce_rate": "Always",
            "attachment": attachments,
        }

        if not self.codex_available():
            dup = self._local_dup_fallback(issue, candidates)
            return {
                "isDuplicate": bool(dup),
                "duplicate": dup,
                "draft": fallback_draft,
                "engine": "local-fallback",
            }

        skill_md = ""
        if self.cfg.jira_creator_skill_dir:
            sp = Path(self.cfg.jira_creator_skill_dir) / "SKILL.md"
            if sp.is_file():
                skill_md = sp.read_text(encoding="utf-8", errors="ignore")[:3000]

        schema = {
            "type": "object",
            "additionalProperties": False,
            "required": ["isDuplicate", "duplicateKey", "duplicateReason", "draft"],
            "properties": {
                "isDuplicate": {"type": "boolean"},
                "duplicateKey": {"type": "string"},
                "duplicateReason": {"type": "string"},
                "draft": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": [
                        "summary", "feature", "department", "bug_level", "priority",
                        "version", "affect_version", "description", "expected",
                        "actual", "assignee", "reproduce_rate",
                    ],
                    "properties": {
                        "summary": {"type": "string"},
                        "feature": {"type": "string"},
                        "department": {"type": "string", "enum": ["策划", "客户端", "服务器", "运营", "测试"]},
                        "bug_level": {"type": "string", "enum": ["A", "B", "C", "D"]},
                        "priority": {"type": "string", "enum": ["非常高", "高", "普通", "一般", "低", "最低"]},
                        "version": {"type": "string"},
                        "affect_version": {"type": "string"},
                        "description": {"type": "string"},
                        "expected": {"type": "string"},
                        "actual": {"type": "string"},
                        "assignee": {"type": "string"},
                        "reproduce_rate": {"type": "string", "enum": ["Always", "High", "Medium", "Low", "Once"]},
                    },
                },
            },
        }

        prio_choices_str = "|".join(allowed_prios) if allowed_prios else "非常高|高|一般|低"
        prompt = (
            "你是 K1 手游 QA 平台建单助手。请仅返回一个合法的 JSON 对象（不要输出任何额外解释文字或 Markdown 以外的内容），包含字段：\n"
            '{"isDuplicate": bool, "duplicateKey": "NK-xxxx或空字符串", "duplicateReason": "简短原因", "draft": {'
            '"summary": "【功能名】简洁清晰标题", "feature": "功能名", '
            '"department": "策划|客户端|服务器|运营|测试", "bug_level": "A|B|C|D", '
            f'"priority": "必须严格从以下优先级取值：{prio_choices_str}（推荐 {default_prio}）", '
            f'"version": "必须严格从活跃版本列表中选，推荐 {default_ver}", '
            f'"affect_version": "必须严格从活跃版本列表中选，推荐 {default_ver}", '
            '"description": "测试包、服务器、前置条件与复现步骤", '
            '"expected": "预期表现", "actual": "实际表现", '
            f'"assignee": "Jira 英文用户名（若用户未指定则填 {default_assignee}）", '
            '"reproduce_rate": "Always|High|Medium|Low|Once"}}\n'
            f"Jira 允许的优先级列表（禁止输出列表之外的值如「普通」）：{json.dumps(allowed_prios or ['非常高', '高', '一般', '低'], ensure_ascii=False)}\n"
            f"Jira 活跃版本列表（version/affect_version 必须严格从中取值）：{json.dumps(active_vers, ensure_ascii=False)}\n"
            f"用户附加要求：{extra_note or '无'}\n\n"
            f"=== jira-bug-creator 规范摘要 ===\n{skill_md[:1800]}\n\n"
            f"=== 待提交 QA 问题 ===\n{json.dumps(issue, ensure_ascii=False)[:3200]}\n\n"
            f"=== 近期已有 Jira / 已提交单据（用于查重）===\n{json.dumps(candidates[:45], ensure_ascii=False)[:4200]}\n"
        )

        try:
            raw = self._run_codex_exec(prompt)
            parsed = self._extract_json_obj(raw)
            draft = {**fallback_draft, **(parsed.get("draft") or {})}
            # Enforce valid Jira version & priority from live project metadata
            if active_vers:
                if draft.get("version") not in active_vers:
                    draft["version"] = default_ver
                if draft.get("affect_version") not in active_vers:
                    draft["affect_version"] = default_ver
            draft["priority"] = self._pick_jira_priority(allowed_prios, sev, str(draft.get("priority") or ""))
            draft["attachment"] = attachments
            is_dup = bool(parsed.get("isDuplicate"))
            dup_obj = None
            if is_dup:
                dup_obj = self._enrich_duplicate({
                    "duplicateKey": str(parsed.get("duplicateKey") or "").strip(),
                    "reason": str(parsed.get("duplicateReason") or "语义高度相似").strip(),
                }, candidates)
            return {"isDuplicate": is_dup, "duplicate": dup_obj, "draft": draft, "engine": "codex-cli"}
        except Exception as e:
            print(f"[Codex] dedup/draft fallback reason: {e}", file=sys.stderr, flush=True)
            dup = self._local_dup_fallback(issue, candidates)
            return {
                "isDuplicate": bool(dup),
                "duplicate": dup,
                "draft": fallback_draft,
                "engine": f"fallback({e})",
            }

    def _execute_jira_creator(self, draft: dict[str, Any]) -> dict[str, Any]:
        """Run jira-bug-creator/scripts/submit_from_json.py on the Mac build machine."""
        skill_dir = Path(self.cfg.jira_creator_skill_dir) if self.cfg.jira_creator_skill_dir else None
        script = (skill_dir / "scripts" / "submit_from_json.py") if skill_dir else None
        if not script or not script.is_file():
            raise RuntimeError(
                "未配置有效的 jira.creatorSkillDir（缺少 scripts/submit_from_json.py），请在 Mac 的 config.json 中配置路径。"
            )

        tmp_json = Path(tempfile.mkstemp(prefix="k1_qa_bug_", suffix=".json")[1])
        try:
            tmp_json.write_text(json.dumps(draft, ensure_ascii=False, indent=2), encoding="utf-8")
            runner = ["uv", "run", "--script", str(script)] if shutil.which("uv") else ["python3", str(script)]

            # 1. Local schema --check
            chk = subprocess.run([*runner, "--check", str(tmp_json)], capture_output=True, text=True, timeout=30)
            if chk.returncode != 0:
                raise RuntimeError(f"submit_from_json --check 校验失败: {chk.stderr or chk.stdout}")

            # 2. Real Jira submission
            res = subprocess.run([*runner, str(tmp_json)], capture_output=True, text=True, timeout=120)
            out_txt = (res.stdout or "").strip()
            if res.returncode != 0:
                raise RuntimeError(res.stderr.strip() or out_txt or f"建单脚本退出码 {res.returncode}")

            # Parse JSON result or extract NK-xxxx key
            try:
                parsed = json.loads(out_txt)
                key = str(parsed.get("key") or parsed.get("issue_key") or "")
                url = str(parsed.get("url") or parsed.get("issue_url") or "")
                if key:
                    return {"key": key, "url": url, "raw": parsed}
            except Exception:
                pass
            m = JIRA_KEY_RE.search(out_txt)
            if not m:
                raise RuntimeError(f"建单成功但未解析到 Jira 单号：{out_txt[:200]}")
            return {"key": m.group(1), "url": f"{self.jira.base_url}/browse/{m.group(1)}" if self.jira.base_url else ""}
        finally:
            try:
                tmp_json.unlink(missing_ok=True)
            except Exception:
                pass

    def start_submit_job(self, issue_ids: list[str], extra_note: str = "") -> dict[str, Any]:
        job_id = f"job_{uuid.uuid4().hex[:10]}"
        items = []
        for iid in issue_ids:
            it = self.db.get_issue(iid)
            if not it or it.get("submitted"):
                continue
            shots = it.get("screenshots") or []
            items.append({
                "id": it["id"],
                "title": it["title"],
                "severity": it["severity"],
                "cover": shots[0].get("thumb") or shots[0].get("rel") if shots else "",
                "stage": "queued",
                "statusText": "排队中…",
                "duplicate": None,
                "draft": None,
                "createdJira": "",
                "error": "",
            })

        job = {
            "jobId": job_id,
            "extraNote": extra_note,
            "status": "running",
            "createdAt": now_str(),
            "items": items,
        }
        with self._jobs_lock:
            self._jobs[job_id] = job

        if not items:
            job["status"] = "done"
            return job

        t = threading.Thread(target=self._run_job, args=(job_id,), daemon=True)
        t.start()
        return job

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._jobs_lock:
            return self._jobs.get(job_id)

    def _emit_job(self, job: dict[str, Any]) -> None:
        self.emit("ai_job", job)

    def _run_job(self, job_id: str) -> None:
        job = self.get_job(job_id)
        if not job:
            return
        print(f"[AI-Job {job_id}] started for {[x['id'] for x in job['items']]}", file=sys.stderr, flush=True)
        try:
            for item in job["items"]:
                item["stage"] = "dedup"
                item["statusText"] = "拉取 Jira 近期单据…"
            self._emit_job(job)

            recent_jira: list[dict[str, Any]] = []
            if self.cfg.jira_enabled and self.jira.configured:
                try:
                    recent_jira = self.jira.fetch_recent_project_issues(self.cfg.jira_project, limit=100)
                except Exception as e:
                    print(f"[AI-Job {job_id}] Jira recent fetch warn: {e}", file=sys.stderr, flush=True)
                    recent_jira = []
            existing_issues = self.db.list_issues()

            created_list: list[str] = []
            error_list: list[str] = []
            dup_items: list[dict[str, str]] = []

            for item in job["items"]:
                it = self.db.get_issue(item["id"])
                if not it:
                    continue
                item["stage"] = "dedup"
                item["statusText"] = "Codex 检索查重中…"
                self._emit_job(job)

                res = self._check_dup_and_draft(it, job["extraNote"], recent_jira, existing_issues)
                item["draft"] = res["draft"]
                print(f"[AI-Job {job_id}] {item['id']} dedup engine={res.get('engine')} dup={res.get('isDuplicate')}", file=sys.stderr, flush=True)

                if res["isDuplicate"] and res["duplicate"]:
                    item["stage"] = "dup_found"
                    item["duplicate"] = res["duplicate"]
                    item["statusText"] = "疑似重复"
                    dup = res["duplicate"]
                    dup_items.append({
                        "id": item["id"],
                        "key": dup.get("duplicateKey") or dup.get("duplicateIssueId") or "已有单",
                        "summary": dup.get("summary") or "",
                        "status": dup.get("status") or "",
                        "reason": dup.get("reason") or "",
                    })
                    self._emit_job(job)
                    continue

                self._submit_single_item(job, item)
                if item["stage"] == "done" and item["createdJira"]:
                    created_list.append(f"{item['id']}→{item['createdJira']}")
                elif item["stage"] == "error":
                    error_list.append(f"{item['id']}: {item.get('error', '失败')}")

            job["status"] = "waiting_dup" if dup_items else "done"
            self._persist_jobs()
            self._emit_job(job)

            if created_list:
                notif = self.db.add_notification(
                    "fix",
                    f"AI 建单完成（{len(created_list)} 单）" if len(created_list) > 1 else f"AI 建单完成：{created_list[0]}",
                    "，".join(created_list[:5]),
                    issue_id=job["items"][0]["id"],
                    color="t-green",
                )
                self.emit("notification", notif)
            if error_list:
                notif = self.db.add_notification(
                    "new",
                    f"AI 建单失败（{len(error_list)} 条）",
                    "；".join(error_list[:2])[:200],
                    issue_id=job["items"][0]["id"],
                    color="t-red",
                )
                self.emit("notification", notif)
            if dup_items:
                if len(dup_items) == 1:
                    d0 = dup_items[0]
                    st_part = f" [{d0['status']}]" if d0["status"] else ""
                    sum_part = f"「{d0['summary'][:48]}」" if d0["summary"] else ""
                    rsn_part = f"（{d0['reason']}）" if d0["reason"] else ""
                    n_title = f"AI 查重拦截：{d0['id']} 疑似与 {d0['key']} 重复"
                    n_desc = f"相似单 {d0['key']}{st_part}{sum_part}{rsn_part} · 点击打开详情选择关联或仍要新建"
                else:
                    n_title = f"AI 查重拦截了 {len(dup_items)} 条疑似重复单"
                    n_desc = "；".join(
                        f"{x['id']}≈{x['key']}" + (f"「{x['summary'][:20]}」" if x["summary"] else "")
                        for x in dup_items[:4]
                    )
                notif = self.db.add_notification(
                    "state",
                    n_title,
                    n_desc[:240],
                    issue_id=dup_items[0]["id"],
                    color="t-orange",
                )
                self.emit("notification", notif)
        except Exception as exc:
            print(f"[AI-Job {job_id}] FATAL: {exc}\n{traceback.format_exc()}", file=sys.stderr, flush=True)
            for item in job["items"]:
                if item["stage"] not in ("done", "dup_found", "error"):
                    item["stage"] = "error"
                    item["error"] = str(exc)
                    item["statusText"] = "建单异常"
            job["status"] = "done"
            self._emit_job(job)
            notif = self.db.add_notification("new", "AI 建单任务异常", str(exc)[:200], color="t-red")
            self.emit("notification", notif)

    def _submit_single_item(self, job: dict[str, Any], item: dict[str, Any]) -> None:
        item["stage"] = "submitting"
        item["statusText"] = "调用 jira-bug-creator 建单中…"
        self._emit_job(job)
        try:
            created = self._execute_jira_creator(item["draft"])
            jkey = created["key"]
            jurl = created.get("url") or ""
            updated = self.db.update_workflow(
                item["id"],
                {"submitted": True, "jira": jkey, "jiraUrl": jurl, "confirmFix": "need_fix"},
                history_text=f"[Codex AI 自动建单] 查重通过 → 创建 {jkey}",
            )
            item["stage"] = "done"
            item["createdJira"] = jkey
            item["statusText"] = f"已建单 {jkey}"
            self._emit_job(job)
            if updated:
                self.emit("issue_updated", {"issue": updated})
        except Exception as e:
            print(f"[AI-Job {job['jobId']}] {item['id']} creator error: {e}", file=sys.stderr, flush=True)
            item["stage"] = "error"
            item["error"] = str(e)
            item["statusText"] = "建单失败"
            self._emit_job(job)

    def resolve_duplicate_link(self, job_id: str, issue_id: str, dup_key: str) -> dict[str, Any] | None:
        job = self.get_job(job_id)
        if not job:
            return None
        jurl = f"{self.jira.base_url}/browse/{dup_key}" if (JIRA_KEY_RE.fullmatch(dup_key or "") and self.jira.base_url) else ""
        for item in job["items"]:
            if item["id"] == issue_id:
                wf_patch: dict[str, Any] = {"submitted": True, "jira": dup_key, "confirmFix": "need_fix"}
                if jurl:
                    wf_patch["jiraUrl"] = jurl
                updated = self.db.update_workflow(
                    issue_id,
                    wf_patch,
                    history_text=f"[AI 查重关联] 关联已有单 {dup_key}，未重复建单",
                )
                item["stage"] = "done"
                item["createdJira"] = dup_key
                item["statusText"] = f"已关联 {dup_key}"
                if all(x["stage"] in ("done", "error") for x in job["items"]):
                    job["status"] = "done"
                self._persist_jobs()
                self._emit_job(job)
                if updated:
                    notif = self.db.add_notification("state", f"{issue_id} 已关联已有单 {dup_key}", "AI 查重归并", issue_id=issue_id, color="t-orange")
                    self.emit("issue_updated", {"issue": updated, "notification": notif})
                return job
        return job

    def resolve_duplicate_force(self, job_id: str, issue_id: str) -> dict[str, Any] | None:
        job = self.get_job(job_id)
        if not job:
            return None
        for item in job["items"]:
            if item["id"] == issue_id and item.get("draft"):
                item["stage"] = "submitting"
                item["statusText"] = "跳过查重，强制建单中…"
                job["status"] = "running"
                self._emit_job(job)

                def _run():
                    self._submit_single_item(job, item)
                    if all(x["stage"] in ("done", "error") for x in job["items"]):
                        job["status"] = "done"
                    else:
                        job["status"] = "waiting_dup" if any(x["stage"] == "dup_found" for x in job["items"]) else "done"
                    self._persist_jobs()
                    self._emit_job(job)
                    if item["stage"] == "done" and item.get("createdJira"):
                        notif = self.db.add_notification(
                            "fix",
                            f"AI 建单完成：{issue_id}→{item['createdJira']}",
                            "已跳过查重并创建新 Jira 单",
                            issue_id=issue_id,
                            color="t-green",
                        )
                        self.emit("notification", notif)
                    elif item["stage"] == "error":
                        notif = self.db.add_notification(
                            "new",
                            f"AI 建单失败（{issue_id}）",
                            str(item.get("error") or "执行异常")[:200],
                            issue_id=issue_id,
                            color="t-red",
                        )
                        self.emit("notification", notif)

                threading.Thread(target=_run, daemon=True).start()
                return job
        return job

    def ask_copilot(self, question: str) -> dict[str, Any]:
        issues = self.db.list_issues()
        compact = [
            {
                "id": it["id"],
                "sev": it["severity"],
                "mod": it["module"],
                "title": it["title"][:60],
                "submitted": it["submitted"],
                "jira": it["jira"],
                "fixState": it["fixState"],
                "verified": it["verified"],
                "confirmFix": it["confirmFix"],
            }
            for it in issues[:120]
        ]

        if not self.codex_available():
            # Built-in smart analytics fallback when Codex CLI is not installed locally
            p0 = [x for x in issues if x["severity"] == "P0"]
            p1 = [x for x in issues if x["severity"] == "P1"]
            unsub = [x for x in issues if not x["submitted"] and x["confirmFix"] != "no_fix"]
            if any(k in question for k in ("摘要", "总结", "日报", "风险")):
                top = "\n".join(f"• [{x['severity']}] {x['id']}：{x['title'][:40]}" for x in (p0 + p1)[:5])
                reply = (
                    f"【QA 巡检状态摘要】\n"
                    f"• 问题总数：{len(issues)} 条（P0: {len(p0)} / P1: {len(p1)}）\n"
                    f"• 未建单待处理：{len(unsub)} 条\n\n"
                    f"高优关注：\n{top or '暂无 P0/P1'}"
                )
            else:
                q_low = question.lower()
                matched = [x for x in issues if q_low in f"{x['id']} {x['title']} {x['module']} {x['summary']}".lower()]
                if matched:
                    reply = f"找到 {len(matched)} 条相关问题：\n" + "\n".join(
                        f"• {x['id']} [{x['severity']}] {x['title'][:46]}" for x in matched[:6]
                    )
                else:
                    reply = f"当前共记录 {len(issues)} 条问题（未建单 {len(unsub)} 条）。Mac 上启用 Codex CLI 后可支持跨日志、代码与截图深度分析。"
            return {"ok": True, "engine": "local-fallback", "answer": reply}

        prompt = (
            "你是 K1 手游真机 QA 跑测平台的内置 AI 助手，请基于以下当前问题清单，简洁准确地用中文回答用户问题。\n"
            f"用户提问：{question}\n\n"
            f"当前问题数据（共 {len(issues)} 条）：\n{json.dumps(compact, ensure_ascii=False)}"
        )
        try:
            ans = self._run_codex_exec(prompt)
            return {"ok": True, "engine": "codex-cli", "answer": ans}
        except Exception as e:
            return {"ok": False, "engine": "codex-cli", "answer": f"Codex CLI 调用异常：{e}"}
