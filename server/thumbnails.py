"""Lightweight thumbnail generator for smooth 60FPS Grid rendering.

Uses Pillow (WebP ~12KB) when available, falls back to macOS native `sips`
(JPEG ~18KB, zero Python dependencies), and gracefully falls back to the
original image path if neither is installed.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path


def ensure_thumbnail(src_path: Path, thumbs_dir: Path, max_width: int = 360) -> str | None:
    """Return relative URL path (e.g. 'thumbs/foo.webp' or 'thumbs/foo.jpg') or None."""
    if not src_path.is_file():
        return None
    thumbs_dir.mkdir(parents=True, exist_ok=True)
    stem = src_path.stem

    # 1. Prefer Pillow -> WebP (smallest & sharpest)
    try:
        from PIL import Image  # type: ignore

        out = thumbs_dir / f"{stem}.webp"
        if out.is_file() and out.stat().st_mtime >= src_path.stat().st_mtime:
            return f"thumbs/{out.name}"
        with Image.open(src_path) as im:
            im = im.convert("RGB")
            w, h = im.size
            if w > max_width:
                nh = max(1, int(h * (max_width / float(w))))
                im = im.resize((max_width, nh), Image.Resampling.LANCZOS)
            im.save(out, format="WEBP", quality=76, method=4)
        return f"thumbs/{out.name}"
    except Exception:
        pass

    # 2. macOS built-in `sips` fallback (zero pip dependencies on Mac build machine!)
    if shutil.which("sips"):
        out = thumbs_dir / f"{stem}.jpg"
        if out.is_file() and out.stat().st_mtime >= src_path.stat().st_mtime:
            return f"thumbs/{out.name}"
        try:
            subprocess.run(
                [
                    "sips",
                    "--resampleWidth",
                    str(max_width),
                    "-s",
                    "format",
                    "jpeg",
                    "-s",
                    "formatOptions",
                    "75",
                    str(src_path),
                    "--out",
                    str(out),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
            )
            if out.is_file():
                return f"thumbs/{out.name}"
        except Exception:
            pass

    return None
