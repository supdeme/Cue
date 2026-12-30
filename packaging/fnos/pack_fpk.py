#!/usr/bin/env python3
"""Fast fnpack-1.3.3 compatible .fpk builder (pure Python stdlib, <1.5s local build).

Produces the exact archive layout and MD5 manifest checksum verified against fnpack 1.3.3:
  - app.tgz: contents of staging/app/* + config/privilege + config/resource
  - manifest: staging/manifest with `checksum = <md5(app.tgz)>`
  - cmd/*, config/*, wizard/*, ICON.PNG, ICON_256.PNG
Strips any macOS .DS_Store, ._* AppleDouble files, and __pycache__ / *.pyc.
"""
from __future__ import annotations

import gzip
import hashlib
import io
import os
from pathlib import Path
import stat
import sys
import tarfile
import time

EXCLUDED_NAMES = {".DS_Store", "__pycache__"}


def _should_skip(path: Path) -> bool:
    name = path.name
    if name in EXCLUDED_NAMES or name.startswith("._") or name.endswith((".pyc", ".pyo")):
        return True
    return False


def _normalize_tarinfo(ti: tarfile.TarInfo, arcname: str, is_dir: bool, mode: int, mtime: int) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name=arcname)
    info.mtime = mtime
    info.uid = 0
    info.gid = 0
    info.uname = "root"
    info.gname = "root"
    if is_dir:
        info.type = tarfile.DIRTYPE
        info.mode = 0o755
        info.size = 0
    else:
        info.type = tarfile.REGTYPE
        info.mode = mode
        info.size = ti.size
    return info


def _add_tree(tf: tarfile.TarFile, root: Path, prefix: str, mtime: int, exec_dirs: set[str]) -> None:
    for item in sorted(root.iterdir(), key=lambda p: p.name):
        if _should_skip(item):
            continue
        arcname = f"{prefix}/{item.name}" if prefix else item.name
        top = arcname.split("/", 1)[0]
        if item.is_dir():
            ti = _normalize_tarinfo(tarfile.TarInfo(), arcname, True, 0o755, mtime)
            tf.addfile(ti)
            _add_tree(tf, item, arcname, mtime, exec_dirs)
        elif item.is_file():
            data = item.read_bytes()
            is_exec = (
                top in exec_dirs
                or arcname.endswith((".sh", ".py"))
                or bool(item.stat().st_mode & stat.S_IXUSR)
            )
            if arcname == "config/resource":
                mode = 0o600
            elif is_exec and top in ("cmd", "bin"):
                mode = 0o755
            else:
                mode = 0o644
            raw_ti = tarfile.TarInfo(name=arcname)
            raw_ti.size = len(data)
            ti = _normalize_tarinfo(raw_ti, arcname, False, mode, mtime)
            tf.addfile(ti, io.BytesIO(data))


def build_fpk(stage_dir: Path, out_fpk: Path) -> tuple[str, int]:
    mtime = int(time.time())
    app_dir = stage_dir / "app"
    config_dir = stage_dir / "config"

    # 1. Build app.tgz (compresslevel=3: text compresses well, .whl files are already deflate-compressed)
    app_tgz_path = stage_dir / "_app.tgz.tmp"
    with gzip.GzipFile(filename=str(app_tgz_path), mode="wb", compresslevel=3, mtime=mtime) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.GNU_FORMAT) as tf:
            _add_tree(tf, app_dir, "", mtime, exec_dirs={"bin"})
            if config_dir.is_dir():
                ti = _normalize_tarinfo(tarfile.TarInfo(), "config", True, 0o755, mtime)
                tf.addfile(ti)
                _add_tree(tf, config_dir, "config", mtime, exec_dirs=set())

    md5 = hashlib.md5()
    with app_tgz_path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            md5.update(chunk)
    checksum = md5.hexdigest()

    # 2. Append checksum to manifest (idempotent)
    manifest_lines = [
        ln
        for ln in (stage_dir / "manifest").read_text(encoding="utf-8").splitlines()
        if not ln.strip().startswith("checksum")
    ]
    manifest_lines.append(f"checksum                   = {checksum}")
    manifest_bytes = ("\n".join(manifest_lines) + "\n").encode("utf-8")

    # 3. Build outer .fpk (compresslevel=1 since app.tgz is already gzip-compressed)
    out_fpk.parent.mkdir(parents=True, exist_ok=True)
    tmp_fpk = out_fpk.with_suffix(".fpk.tmp")
    with gzip.GzipFile(filename=str(tmp_fpk), mode="wb", compresslevel=1, mtime=mtime) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.GNU_FORMAT) as tf:
            # app.tgz
            app_size = app_tgz_path.stat().st_size
            raw_ti = tarfile.TarInfo(name="app.tgz")
            raw_ti.size = app_size
            ti = _normalize_tarinfo(raw_ti, "app.tgz", False, 0o644, mtime)
            with app_tgz_path.open("rb") as af:
                tf.addfile(ti, af)

            # cmd, config, wizard
            for subdir in ("cmd", "config", "wizard"):
                sd = stage_dir / subdir
                if sd.is_dir():
                    dti = _normalize_tarinfo(tarfile.TarInfo(), subdir, True, 0o755, mtime)
                    tf.addfile(dti)
                    _add_tree(tf, sd, subdir, mtime, exec_dirs={"cmd"})

            # ICON.PNG, ICON_256.PNG
            for icon_name in ("ICON.PNG", "ICON_256.PNG"):
                ip = stage_dir / icon_name
                idata = ip.read_bytes()
                rti = tarfile.TarInfo(name=icon_name)
                rti.size = len(idata)
                tf.addfile(_normalize_tarinfo(rti, icon_name, False, 0o644, mtime), io.BytesIO(idata))

            # manifest
            mti = tarfile.TarInfo(name="manifest")
            mti.size = len(manifest_bytes)
            tf.addfile(_normalize_tarinfo(mti, "manifest", False, 0o644, mtime), io.BytesIO(manifest_bytes))

    app_tgz_path.unlink(missing_ok=True)
    os.replace(tmp_fpk, out_fpk)
    return checksum, out_fpk.stat().st_size


def main() -> int:
    if len(sys.argv) != 3:
        print(f"Usage: {sys.argv[0]} <stage_dir> <out_fpk>", file=sys.stderr)
        return 1
    stage_dir = Path(sys.argv[1]).resolve()
    out_fpk = Path(sys.argv[2]).resolve()
    checksum, size = build_fpk(stage_dir, out_fpk)
    print(f"Built {out_fpk} ({size / (1024 * 1024):.2f} MiB, checksum={checksum})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
