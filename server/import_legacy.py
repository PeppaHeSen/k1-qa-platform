"""One-click lossless importer for legacy qa-patrol-live (issues.json + user-marks.json + assets/)."""
from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path

from .config import load_config
from .db import PlatformDB
from .thumbnails import ensure_thumbnail


def import_legacy_dir(src_dir: Path, config_path: str | None = None) -> dict[str, int]:
    cfg = load_config(config_path)
    db = PlatformDB(cfg.db_path, cfg.assets_dir, cfg.thumbs_dir)

    issues_file = src_dir / "issues.json"
    marks_file = src_dir / "user-marks.json"
    assets_src = src_dir / "assets"

    copied_assets = 0
    thumbs_built = 0
    if assets_src.is_dir():
        for fp in assets_src.iterdir():
            if fp.is_file():
                dst = cfg.assets_dir / fp.name
                if not dst.exists() or dst.stat().st_size != fp.stat().st_size:
                    shutil.copy2(fp, dst)
                    copied_assets += 1
                if ensure_thumbnail(dst, cfg.thumbs_dir):
                    thumbs_built += 1

    marks = {}
    if marks_file.is_file():
        marks = json.loads(marks_file.read_text(encoding="utf-8"))

    imported_issues = 0
    imported_runs = 0
    if issues_file.is_file():
        raw = json.loads(issues_file.read_text(encoding="utf-8"))
        for it in raw.get("issues") or []:
            iid = str(it.get("id") or "").strip()
            mk = marks.get(iid) or {}
            if mk.get("state"):
                it["confirmFix"] = mk["state"]
            if mk.get("note"):
                it["note"] = mk["note"]
            db.upsert_issue(it, history_entry="从历史 issues.json 无损导入")
            imported_issues += 1

        for r in raw.get("runs") or []:
            db.add_run(r)
            imported_runs += 1

        if raw.get("environment"):
            db.set_meta("legacy_environment", raw["environment"])

    return {
        "issues": imported_issues,
        "runs": imported_runs,
        "assetsCopied": copied_assets,
        "thumbsReady": thumbs_built,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Import legacy qa-patrol-live directory into SQLite + thumbnails")
    parser.add_argument("source_dir", type=Path, help="Path to qa-patrol-live directory")
    parser.add_argument("--config", default=None, help="Path to config.json")
    args = parser.parse_args()
    stats = import_legacy_dir(args.source_dir, args.config)
    print(json.dumps(stats, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
