"""Server self-update (git pull + launchd restart) and runner Skill distribution."""
from __future__ import annotations

import hashlib
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .config import ROOT_DIR


SKILL_ROOT = ROOT_DIR / "skills" / "qa-patrol-sync"
SKILL_FILES = ("SKILL.md", "scripts/qa_sync.py")


def _run_git(args: list[str], timeout: int = 20) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["git", "-c", "core.fileMode=false", "-C", str(ROOT_DIR), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding="utf-8",
            errors="replace",
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except Exception as e:
        return -1, "", str(e)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    h.update(path.read_bytes())
    return h.hexdigest()


class UpdateManager:
    def __init__(self, emit: Callable[[str, dict[str, Any]], None]):
        self.emit = emit
        self._lock = threading.Lock()

    def get_skill_manifest(self) -> dict[str, Any]:
        files = []
        combo = hashlib.sha256()
        for rel in SKILL_FILES:
            fp = (SKILL_ROOT / rel).resolve()
            if fp.is_file():
                digest = _sha256_file(fp)
                files.append({"path": rel, "sha256": digest, "size": fp.stat().st_size})
                combo.update(f"{rel}:{digest}\n".encode("utf-8"))
        return {
            "skillVersion": combo.hexdigest()[:12],
            "files": files,
        }

    def read_skill_file(self, rel_path: str) -> bytes | None:
        clean = rel_path.replace("\\", "/").lstrip("/")
        if clean not in SKILL_FILES:
            return None
        fp = (SKILL_ROOT / clean).resolve()
        if not str(fp).startswith(str(SKILL_ROOT.resolve())) or not fp.is_file():
            return None
        return fp.read_bytes()

    def get_version_info(self, check_remote: bool = False) -> dict[str, Any]:
        rc, commit, _ = _run_git(["rev-parse", "--short", "HEAD"])
        if rc != 0 or not commit:
            commit = "dev"
        _, commit_date, _ = _run_git(["log", "-1", "--format=%ci"])
        _, commit_msg, _ = _run_git(["log", "-1", "--format=%s"])
        manifest = self.get_skill_manifest()

        info: dict[str, Any] = {
            "commit": commit,
            "commitDate": commit_date[:16] if commit_date else "",
            "commitMessage": commit_msg,
            "skillVersion": manifest["skillVersion"],
            "behindCount": 0,
            "remoteCommit": commit,
        }

        if check_remote and commit != "dev":
            f_rc, _, f_err = _run_git(["fetch", "--quiet"], timeout=25)
            if f_rc == 0:
                b_rc, behind_s, _ = _run_git(["rev-list", "--count", "HEAD..@{u}"])
                if b_rc == 0 and behind_s.isdigit():
                    info["behindCount"] = int(behind_s)
                r_rc, r_sha, _ = _run_git(["rev-parse", "--short", "@{u}"])
                if r_rc == 0 and r_sha:
                    info["remoteCommit"] = r_sha
            else:
                info["fetchError"] = f_err
        return info

    def perform_update(self, allow_restart: bool = True) -> dict[str, Any]:
        with self._lock:
            before = self.get_version_info(check_remote=False)
            old_commit = before["commit"]
            if old_commit == "dev":
                return {"ok": False, "error": "当前运行目录不是 Git 仓库，无法自动拉取更新"}

            # Check tracked dirty files (untracked files like config.json/data are ignored)
            st_rc, st_out, _ = _run_git(["status", "--porcelain", "--untracked-files=no"])
            if st_rc == 0 and st_out:
                return {"ok": False, "error": f"服务端工作区存在未提交改动，已取消自动更新：{st_out.splitlines()[0]}"}

            f_rc, _, f_err = _run_git(["fetch", "--quiet"], timeout=25)
            if f_rc != 0:
                return {"ok": False, "error": f"git fetch 失败：{f_err}"}

            _, diff_files, _ = _run_git(["diff", "--name-only", "HEAD..@{u}"])
            changed_list = [ln.strip() for ln in diff_files.splitlines() if ln.strip()]
            if not changed_list:
                return {
                    "ok": True,
                    "updated": False,
                    "restarting": False,
                    "oldCommit": old_commit,
                    "newCommit": old_commit,
                    "message": "服务端已是最新版本",
                }

            p_rc, p_out, p_err = _run_git(["pull", "--ff-only"], timeout=30)
            if p_rc != 0:
                return {"ok": False, "error": f"git pull --ff-only 失败：{p_err or p_out}"}

            after = self.get_version_info(check_remote=False)
            new_commit = after["commit"]
            needs_restart = any(f.startswith("server/") for f in changed_list)

            self.emit("version_changed", {
                "oldCommit": old_commit,
                "newCommit": new_commit,
                "restarting": bool(needs_restart and allow_restart),
                "changedFiles": changed_list[:20],
                "commitMessage": after.get("commitMessage", ""),
            })

            if needs_restart and allow_restart:
                def _delayed_exit():
                    time.sleep(0.8)
                    # launchd KeepAlive=true restarts the service cleanly within ~1s
                    os._exit(0)

                threading.Thread(target=_delayed_exit, daemon=True).start()

            return {
                "ok": True,
                "updated": True,
                "restarting": bool(needs_restart and allow_restart),
                "oldCommit": old_commit,
                "newCommit": new_commit,
                "changedFiles": changed_list,
                "message": f"已更新 {old_commit} → {new_commit}" + ("，后端正在重启（约 2 秒后自动恢复）" if needs_restart else "，前端刷新即可生效"),
            }
