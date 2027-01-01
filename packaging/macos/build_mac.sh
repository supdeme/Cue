#!/usr/bin/env bash
# Cue macOS Native Menu Bar App + Native DMG Idempotent One-Click Builder
# Outputs:
#   /Volumes/4TB/Projects/cue-v21-staging/dist/Cue-Mac-v<VERSION>.dmg
#   /Volumes/4TB/Projects/cue-v21-staging/packaging/macos/build/Cue.app
# Note: Performs local Developer ID signing ONLY (never notarizes unless --notarize is explicitly passed).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
DIST_DIR="$REPO_ROOT/dist"
BUILD_DIR="$SCRIPT_DIR/build"
CACHE_DIR="$SCRIPT_DIR/.cache"
ASSETS_DIR="$SCRIPT_DIR/assets"
WIN_ASSETS_DIR="$REPO_ROOT/packaging/windows/assets"

PACKAGER_DIR="${PACKAGER_DIR:-$HOME/.agents/skills/mac-app-packager/scripts}"
SIGN_SCRIPT="$PACKAGER_DIR/sign_and_notarize.sh"
BUILD_DMG_SCRIPT="$PACKAGER_DIR/build_dmg.sh"

DO_NOTARIZE=0
REGEN_ICONS=0
REBUILD_RUNTIME_CACHE=0

while [[ $# -gt 0 ]]; do
    case "$1" in
        --notarize) DO_NOTARIZE=1; shift ;;
        --regen-icons) REGEN_ICONS=1; shift ;;
        --rebuild-cache) REBUILD_RUNTIME_CACHE=1; shift ;;
        *) echo "Unknown option: $1" >&2; exit 1 ;;
    esac
done

VERSION="$(python3 -c '
import pathlib, re
txt = pathlib.Path("'"$REPO_ROOT"'/pyproject.toml").read_text(encoding="utf-8")
m = re.search(r"^version\s*=\s*\"([^\"]+)\"", txt, re.M)
if not m:
    raise SystemExit("Could not parse version from pyproject.toml")
print(m.group(1))
')"

echo "==> Building Cue.app and Cue-Mac-v${VERSION}.dmg (version=${VERSION})"

mkdir -p "$DIST_DIR" "$BUILD_DIR" "$CACHE_DIR" "$ASSETS_DIR"

# 1. Ensure Tahoe-compliant AppIcon.icns exists
if [[ "$REGEN_ICONS" -eq 1 || ! -f "$ASSETS_DIR/AppIcon.icns" ]]; then
    echo "==> Generating Tahoe-compliant AppIcon.icns and Windows cue.ico..."
    python3 "$SCRIPT_DIR/gen_icons.py" --mac-dir "$ASSETS_DIR" --win-dir "$WIN_ASSETS_DIR"
fi

# 2. Locate standalone relocatable Python (prefer 3.12 standalone, fallback to uv 3.11 standalone)
find_standalone_python_root() {
    local candidates=(
        "$HOME/.local/share/mise/installs/python/3.12"
    )
    local p
    for p in "$HOME"/.local/share/uv/python/cpython-3.12*-macos-aarch64-none \
             "$HOME"/.local/share/uv/python/cpython-3.11*-macos-aarch64-none; do
        [[ -d "$p" ]] && candidates+=("$p")
    done

    for p in "${candidates[@]}"; do
        if [[ -d "$p" ]]; then
            local real_p
            real_p="$(cd "$p" && pwd -P)"
            local py_bin=""
            if [[ -x "$real_p/bin/python3.12" ]]; then
                py_bin="$real_p/bin/python3.12"
            elif [[ -x "$real_p/bin/python3.11" ]]; then
                py_bin="$real_p/bin/python3.11"
            fi
            if [[ -n "$py_bin" ]]; then
                # Must NOT link /opt/homebrew or /usr/local
                if ! otool -L "$py_bin" | grep -Eq '(/opt/homebrew|/usr/local)'; then
                    printf '%s' "$real_p"
                    return 0
                fi
            fi
        fi
    done
    return 1
}

PY_SRC_ROOT="$(find_standalone_python_root || true)"
if [[ -z "$PY_SRC_ROOT" ]]; then
    echo "ERROR: No relocatable standalone Python 3.11/3.12 found on this Mac." >&2
    exit 1
fi

if [[ -x "$PY_SRC_ROOT/bin/python3.12" ]]; then
    PY_VER="3.12"
else
    PY_VER="3.11"
fi
echo "==> Using standalone Python ${PY_VER} from: ${PY_SRC_ROOT}"

LOCK_HASH="$(shasum -a 256 "$REPO_ROOT/requirements.lock" | awk '{print substr($1,1,16)}')"
BASE_RUNTIME_CACHE="$CACHE_DIR/runtime_py${PY_VER}_${LOCK_HASH}"

# 3. Build & cache pruned third-party runtime (idempotent, fast rebuilds)
if [[ "$REBUILD_RUNTIME_CACHE" -eq 1 || ! -f "$BASE_RUNTIME_CACHE/.ready" ]]; then
    echo "==> Assembling & pruning self-contained Python ${PY_VER} runtime cache..."
    rm -rf "$BASE_RUNTIME_CACHE"
    mkdir -p "$BASE_RUNTIME_CACHE/bin" "$BASE_RUNTIME_CACHE/lib/python${PY_VER}"

    cp -fL "$PY_SRC_ROOT/bin/python${PY_VER}" "$BASE_RUNTIME_CACHE/bin/python${PY_VER}"
    chmod 0755 "$BASE_RUNTIME_CACHE/bin/python${PY_VER}"
    ln -sf "python${PY_VER}" "$BASE_RUNTIME_CACHE/bin/python3"
    ln -sf "python${PY_VER}" "$BASE_RUNTIME_CACHE/bin/python"

    if [[ -f "$PY_SRC_ROOT/lib/libpython${PY_VER}.dylib" ]]; then
        cp -fL "$PY_SRC_ROOT/lib/libpython${PY_VER}.dylib" "$BASE_RUNTIME_CACHE/lib/libpython${PY_VER}.dylib"
        chmod 0755 "$BASE_RUNTIME_CACHE/lib/libpython${PY_VER}.dylib"
    fi

    # Copy stdlib EXCEPT site-packages and unused heavy GUI/test modules
    rsync -a \
        --exclude='site-packages' \
        --exclude='site-packages/*' \
        --exclude='__pycache__' \
        --exclude='*.pyc' \
        --exclude='*.pyo' \
        --exclude='test' \
        --exclude='tests' \
        --exclude='tkinter' \
        --exclude='idlelib' \
        --exclude='turtledemo' \
        --exclude='turtle.py' \
        --exclude='pydoc_data' \
        --exclude='ensurepip' \
        --exclude='lib2to3' \
        --exclude='venv' \
        --exclude='distutils' \
        --exclude="config-${PY_VER}-darwin" \
        --exclude='_tkinter*.so' \
        --exclude='_test*.so' \
        "$PY_SRC_ROOT/lib/python${PY_VER}/" \
        "$BASE_RUNTIME_CACHE/lib/python${PY_VER}/"

    mkdir -p "$BASE_RUNTIME_CACHE/lib/python${PY_VER}/site-packages"

    # Install exact locked runtime dependencies using uv (offline cache first, no .pyc)
    UV_BIN="$(command -v uv || echo "$HOME/.local/bin/uv")"
    "$UV_BIN" pip install \
        --link-mode=copy \
        --python "$BASE_RUNTIME_CACHE/bin/python${PY_VER}" \
        --target "$BASE_RUNTIME_CACHE/lib/python${PY_VER}/site-packages" \
        --no-deps \
        --no-compile \
        --only-binary=:all: \
        -r "$REPO_ROOT/requirements.lock"

    # Prune caches, static archives, headers, and thin universal2 .so extensions to native arm64
    find "$BASE_RUNTIME_CACHE" -type d \( -name "__pycache__" -o -name "tests" -o -name "test" \) -prune -exec rm -rf {} +
    find "$BASE_RUNTIME_CACHE" -type f \( -name "*.pyc" -o -name "*.pyo" -o -name "*.a" -o -name "*.c" -o -name "*.h" \) -delete

    while IFS= read -r -d '' sofile; do
        if file "$sofile" | grep -q "universal binary"; then
            lipo -thin arm64 "$sofile" -output "${sofile}.arm64" && mv -f "${sofile}.arm64" "$sofile"
            chmod 0755 "$sofile"
        fi
        if [[ "$sofile" == *.so ]]; then
            strip -x "$sofile" 2>/dev/null || true
        else
            strip -S "$sofile" 2>/dev/null || true
        fi
    done < <(find "$BASE_RUNTIME_CACHE" -type f \( -name "*.so" -o -name "*.dylib" \) -print0)
    strip -S "$BASE_RUNTIME_CACHE/bin/python${PY_VER}" 2>/dev/null || true

    # Pre-sign all Mach-O binaries in base runtime with Developer ID + Hardened Runtime
    MACHO_FILES=()
    while IFS= read -r -d '' f; do
        MACHO_FILES+=("$f")
    done < <(find "$BASE_RUNTIME_CACHE" -type f \( -name "*.dylib" -o -name "*.so" \) -print0)

    "$SIGN_SCRIPT" sign "$BASE_RUNTIME_CACHE/bin/python${PY_VER}" "${MACHO_FILES[@]}"

    touch "$BASE_RUNTIME_CACHE/.ready"
fi

# 4. Assemble Cue.app bundle
APP_BUNDLE="$BUILD_DIR/Cue.app"
rm -rf "$APP_BUNDLE"
mkdir -p "$APP_BUNDLE/Contents/MacOS" "$APP_BUNDLE/Contents/Resources/runtime" "$APP_BUNDLE/Contents/Resources/app"

echo "==> Compiling native Swift AppKit menu bar universal binary (arm64 + x86_64)..."
ARM_BIN="$BUILD_DIR/Cue-arm64"
X64_BIN="$BUILD_DIR/Cue-x86_64"
swiftc -Osize -whole-module-optimization \
    -target arm64-apple-macos12.0 \
    -framework AppKit -framework Foundation \
    "$SCRIPT_DIR/CueApp.swift" \
    -o "$ARM_BIN"
strip -x "$ARM_BIN"

swiftc -Osize -whole-module-optimization \
    -target x86_64-apple-macos12.0 \
    -framework AppKit -framework Foundation \
    "$SCRIPT_DIR/CueApp.swift" \
    -o "$X64_BIN"
strip -x "$X64_BIN"

lipo -create "$ARM_BIN" "$X64_BIN" -output "$APP_BUNDLE/Contents/MacOS/Cue"
rm -f "$ARM_BIN" "$X64_BIN"
chmod 0755 "$APP_BUNDLE/Contents/MacOS/Cue"

CUE_ARCHS="$(lipo -archs "$APP_BUNDLE/Contents/MacOS/Cue")"
if [[ " $CUE_ARCHS " != *" arm64 "* || " $CUE_ARCHS " != *" x86_64 "* ]]; then
    echo "ERROR: Cue universal binary must include both arm64 and x86_64 (got: ${CUE_ARCHS})" >&2
    exit 1
fi
cp -f "$REPO_ROOT/requirements.lock" "$APP_BUNDLE/Contents/Resources/requirements.lock"
echo "    Cue binary size: $(stat -f%z "$APP_BUNDLE/Contents/MacOS/Cue") bytes (archs: ${CUE_ARCHS})"

cp -f "$ASSETS_DIR/AppIcon.icns" "$APP_BUNDLE/Contents/Resources/AppIcon.icns"
cp -f "$SCRIPT_DIR/bootstrap_serve.py" "$APP_BUNDLE/Contents/Resources/bootstrap_serve.py"

# Copy cached signed runtime into Cue.app and ensure no cinebridge files exist inside arm64 site-packages
ditto "$BASE_RUNTIME_CACHE" "$APP_BUNDLE/Contents/Resources/runtime"
rm -f "$APP_BUNDLE/Contents/Resources/runtime/.ready"
SITE_PKG="$APP_BUNDLE/Contents/Resources/runtime/lib/python${PY_VER}/site-packages"
rm -rf "$SITE_PKG/cinebridge" "$SITE_PKG"/cinebridge-*.dist-info

# Install pure-Python cinebridge package into isolated Resources/app (zero native .so/.dylib extensions)
APP_PY_DIR="$APP_BUNDLE/Contents/Resources/app"
rm -rf "$APP_PY_DIR"
mkdir -p "$APP_PY_DIR"
rsync -a \
    --exclude='__pycache__' \
    --exclude='*.pyc' \
    --exclude='*.pyo' \
    --exclude='*.so' \
    --exclude='*.dylib' \
    "$REPO_ROOT/cinebridge/" "$APP_PY_DIR/cinebridge/"

DIST_INFO="$APP_PY_DIR/cinebridge-${VERSION}.dist-info"
mkdir -p "$DIST_INFO"
cat > "$DIST_INFO/METADATA" << META_EOF
Metadata-Version: 2.1
Name: cinebridge
Version: ${VERSION}
Summary: A self-hosted bridge from watchlists to your media library
META_EOF
cat > "$DIST_INFO/WHEEL" << WHEEL_EOF
Wheel-Version: 1.0
Generator: cue-mac-packager
Root-Is-Purelib: true
Tag: py3-none-any
WHEEL_EOF
cat > "$DIST_INFO/entry_points.txt" << EP_EOF
[console_scripts]
cinebridge = cinebridge.cli:main
EP_EOF

if [[ -n "$(find "$APP_PY_DIR" -type f \( -name '*.so' -o -name '*.dylib' \) -print -quit)" ]]; then
    echo "ERROR: Pure-Python Resources/app directory must not contain native .so/.dylib binaries!" >&2
    exit 1
fi

cat > "$APP_BUNDLE/Contents/Info.plist" << PLIST_EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleDisplayName</key>
    <string>Cue</string>
    <key>CFBundleExecutable</key>
    <string>Cue</string>
    <key>CFBundleIconFile</key>
    <string>AppIcon</string>
    <key>CFBundleIdentifier</key>
    <string>com.mukicheung.cue</string>
    <key>CFBundleInfoDictionaryVersion</key>
    <string>6.0</string>
    <key>CFBundleName</key>
    <string>Cue</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>CFBundleShortVersionString</key>
    <string>${VERSION}</string>
    <key>CFBundleVersion</key>
    <string>${VERSION}</string>
    <key>LSMinimumSystemVersion</key>
    <string>12.0</string>
    <key>LSUIElement</key>
    <true/>
    <key>NSHighResolutionCapable</key>
    <true/>
</dict>
</plist>
PLIST_EOF

# Sign outer Cue.app bundle (sealing all pre-signed runtime binaries) and verify strictly
echo "==> Signing Cue.app with Developer ID..."
"$SIGN_SCRIPT" sign "$APP_BUNDLE"

OUT_DMG="$DIST_DIR/Cue-Mac-v${VERSION}.dmg"
echo "==> Packaging native adaptive Finder DMG -> $OUT_DMG"
DMG_ARGS=(
    --mode app
    --name "Cue"
    --app "$APP_BUNDLE"
    --out "$OUT_DMG"
)
if [[ "$DO_NOTARIZE" -eq 1 ]]; then
    DMG_ARGS+=(--notarize)
fi

"$BUILD_DMG_SCRIPT" "${DMG_ARGS[@]}"

echo "==> Build complete:"
ls -lh "$OUT_DMG"
