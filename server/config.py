"""Configuration loader for K1 QA Patrol Platform."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


ROOT_DIR = Path(__file__).resolve().parent.parent
WEB_DIR = ROOT_DIR / "web"


def _expand(p: str) -> str:
    if not p:
        return ""
    return str(Path(os.path.expandvars(os.path.expanduser(p))).resolve())


@dataclass
class PlatformConfig:
    host: str = "0.0.0.0"
    port: int = 8765
    data_dir: Path = field(default_factory=lambda: ROOT_DIR / "data")
    device_ttl_sec: int = 900
    sync_interval_sec: int = 180

    jira_enabled: bool = True
    jira_project: str = "NK"
    jira_env_file: str = "~/.env.jira"
    jira_base_url: str = ""
    jira_creator_skill_dir: str = ""

    git_enabled: bool = True
    git_repos: list[dict[str, str]] = field(default_factory=list)
    latest_apk_head_file: str = ""

    codex_enabled: bool = True
    codex_command: str = "codex"
    codex_model: str = ""
    codex_profile: str = ""
    codex_timeout_sec: int = 120
    codex_max_concurrency: int = 2

    webhook_enabled: bool = False
    webhook_url: str = ""
    webhook_min_severity: str = "P1"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "qa_platform.db"

    @property
    def assets_dir(self) -> Path:
        return self.data_dir / "assets"

    @property
    def thumbs_dir(self) -> Path:
        return self.data_dir / "thumbs"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.assets_dir.mkdir(parents=True, exist_ok=True)
        self.thumbs_dir.mkdir(parents=True, exist_ok=True)


def load_env_file(path_str: str) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path_str:
        return out
    p = Path(os.path.expandvars(os.path.expanduser(path_str)))
    if not p.is_file():
        return out
    for raw_line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k:
            out[k] = v
    return out


def load_config(config_path: str | None = None) -> PlatformConfig:
    cfg_file = Path(config_path) if config_path else (
        Path(os.environ["K1_QA_CONFIG"]) if os.environ.get("K1_QA_CONFIG") else ROOT_DIR / "config.json"
    )
    raw: dict[str, Any] = {}
    if cfg_file.is_file():
        raw = json.loads(cfg_file.read_text(encoding="utf-8"))

    jira = raw.get("jira") or {}
    git_cfg = raw.get("git") or {}
    codex = raw.get("codex") or {}
    webhook = raw.get("webhook") or {}

    data_dir_raw = os.environ.get("K1_QA_DATA_DIR") or raw.get("dataDir") or "./data"
    data_dir = Path(os.path.expandvars(os.path.expanduser(data_dir_raw)))
    if not data_dir.is_absolute():
        data_dir = (ROOT_DIR / data_dir).resolve()

    cfg = PlatformConfig(
        host=os.environ.get("K1_QA_HOST") or raw.get("host") or "0.0.0.0",
        port=int(os.environ.get("K1_QA_PORT") or raw.get("port") or 8765),
        data_dir=data_dir,
        device_ttl_sec=int(raw.get("deviceHeartbeatTtlSec", 900)),
        sync_interval_sec=int(raw.get("syncIntervalSec", 180)),
        jira_enabled=bool(jira.get("enabled", True)),
        jira_project=str(jira.get("project", "NK")),
        jira_env_file=str(jira.get("envFile", "~/.env.jira")),
        jira_base_url=str(jira.get("baseUrl", "")),
        jira_creator_skill_dir=_expand(str(jira.get("creatorSkillDir", ""))) if jira.get("creatorSkillDir") else "",
        git_enabled=bool(git_cfg.get("enabled", True)),
        git_repos=list(git_cfg.get("repos") or []),
        latest_apk_head_file=_expand(str(git_cfg.get("latestApkHeadFile", ""))) if git_cfg.get("latestApkHeadFile") else "",
        codex_enabled=bool(codex.get("enabled", True)),
        codex_command=str(codex.get("command", "codex")),
        codex_model=str(codex.get("model", "")),
        codex_profile=str(codex.get("profile", "")),
        codex_timeout_sec=int(codex.get("timeoutSec", 120)),
        codex_max_concurrency=max(1, int(codex.get("maxConcurrency", 2))),
        webhook_enabled=bool(webhook.get("enabled", False)),
        webhook_url=str(webhook.get("url", "")),
        webhook_min_severity=str(webhook.get("minSeverity", "P1")),
    )
    cfg.ensure_dirs()
    return cfg
