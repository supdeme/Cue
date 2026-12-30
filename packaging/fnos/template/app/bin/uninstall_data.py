#!/usr/bin/env python3
"""Safely clear private Cue application data inside TRIM_PKGVAR on explicit user request."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import sys


def main() -> int:
    raw = os.environ.get("TRIM_PKGVAR", "").strip()
    if not raw:
        print("缺少 TRIM_PKGVAR 环境变量。", file=sys.stderr)
        return 1
    pkg_var = Path(raw).resolve(strict=True)
    # Safety rail: only clear inside fnOS @appdata/cue directory
    if pkg_var.name != "cue" or "@appdata" not in pkg_var.parts:
        print(f"拒绝清理非标准数据目录：{pkg_var}", file=sys.stderr)
        return 1
    for child in pkg_var.iterdir():
        if child.is_symlink() or child.is_file():
            child.unlink(missing_ok=True)
        elif child.is_dir():
            shutil.rmtree(child)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
