#!/usr/bin/env bash
# Cue Windows Zero-Console System Tray (Cue.exe) & Offline Portable Zip Idempotent Builder
# Compiles natively on Windows workstation `ssh 5090` via Framework64 csc.exe and copies artifacts back to:
#   /Volumes/4TB/Projects/cue-v21-staging/dist/Cue.exe
#   /Volumes/4TB/Projects/cue-v21-staging/dist/Cue-Windows-x64-v<VERSION>.zip
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
DIST_DIR="$REPO_ROOT/dist"
WIN_ASSETS_DIR="$SCRIPT_DIR/assets"
MAC_ASSETS_DIR="$REPO_ROOT/packaging/macos/assets"
WIN_HOST="${CUE_WIN_BUILD_HOST:-5090}"

VERSION="$(python3 -c '
import pathlib, re
txt = pathlib.Path("'"$REPO_ROOT"'/pyproject.toml").read_text(encoding="utf-8")
m = re.search(r"^version\s*=\s*\"([^\"]+)\"", txt, re.M)
if not m:
    raise SystemExit("Could not parse version from pyproject.toml")
print(m.group(1))
')"

LOCK_HASH="$(shasum -a 256 "$REPO_ROOT/requirements.lock" | awk '{print substr($1,1,16)}')"

echo "==> Building Cue.exe and Cue-Windows-x64-v${VERSION}.zip via ${WIN_HOST} (version=${VERSION})"
mkdir -p "$DIST_DIR" "$WIN_ASSETS_DIR"

if [[ ! -f "$WIN_ASSETS_DIR/cue.ico" ]]; then
    echo "==> Generating cue.ico..."
    python3 "$REPO_ROOT/packaging/macos/gen_icons.py" --mac-dir "$MAC_ASSETS_DIR" --win-dir "$WIN_ASSETS_DIR"
fi

# Stage clean read-only snapshot into temporary tarball (never touches $REPO_ROOT/cinebridge!)
TMP_STAGE="$(mktemp -d /tmp/cue_win_stage.XXXXXX)"
trap 'rm -rf "$TMP_STAGE"' EXIT

mkdir -p "$TMP_STAGE/src" "$TMP_STAGE/pkg"
cp -f "$REPO_ROOT/pyproject.toml" "$TMP_STAGE/src/pyproject.toml"
cp -f "$REPO_ROOT/requirements.lock" "$TMP_STAGE/src/requirements.lock"
[[ -f "$REPO_ROOT/README.md" ]] && cp -f "$REPO_ROOT/README.md" "$TMP_STAGE/src/README.md"
[[ -f "$REPO_ROOT/LICENSE" ]] && cp -f "$REPO_ROOT/LICENSE" "$TMP_STAGE/src/LICENSE"
rsync -a --exclude='__pycache__' --exclude='*.pyc' "$REPO_ROOT/cinebridge/" "$TMP_STAGE/src/cinebridge/"

cp -f "$SCRIPT_DIR/CueTray.cs" "$TMP_STAGE/pkg/CueTray.cs"
cp -f "$SCRIPT_DIR/remote_build.ps1" "$TMP_STAGE/pkg/remote_build.ps1"
cp -f "$WIN_ASSETS_DIR/cue.ico" "$TMP_STAGE/pkg/cue.ico"

BUNDLE_TGZ="$TMP_STAGE/win_bundle.tar.gz"
COPYFILE_DISABLE=1 tar -czf "$BUNDLE_TGZ" -C "$TMP_STAGE" src pkg

echo "==> Syncing build bundle to ${WIN_HOST}:C:/temp/cue-win-build..."
ssh "$WIN_HOST" "New-Item -ItemType Directory -Force -Path 'C:\temp\cue-win-build' | Out-Null; Remove-Item -Recurse -Force 'C:\temp\cue-win-build\src','C:\temp\cue-win-build\pkg' -ErrorAction SilentlyContinue; tar.exe -xzf - -C 'C:\temp\cue-win-build'" < "$BUNDLE_TGZ"

echo "==> Running remote build on ${WIN_HOST}..."
ssh "$WIN_HOST" "powershell.exe -NoProfile -ExecutionPolicy Bypass -File 'C:\temp\cue-win-build\pkg\remote_build.ps1' -Version '${VERSION}' -LockHash '${LOCK_HASH}'"

echo "==> Copying Cue.exe and Cue-Windows-x64-v${VERSION}.zip back to $DIST_DIR..."
scp -O -q "${WIN_HOST}:C:/temp/cue-win-build/out/Cue.exe" "$DIST_DIR/Cue.exe" || scp -q "${WIN_HOST}:/C:/temp/cue-win-build/out/Cue.exe" "$DIST_DIR/Cue.exe"
scp -O -q "${WIN_HOST}:C:/temp/cue-win-build/out/Cue-Windows-x64-v${VERSION}.zip" "$DIST_DIR/Cue-Windows-x64-v${VERSION}.zip" || scp -q "${WIN_HOST}:/C:/temp/cue-win-build/out/Cue-Windows-x64-v${VERSION}.zip" "$DIST_DIR/Cue-Windows-x64-v${VERSION}.zip"

echo "==> Windows build complete:"
ls -lh "$DIST_DIR/Cue.exe" "$DIST_DIR/Cue-Windows-x64-v${VERSION}.zip"
