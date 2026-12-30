param(
    [Parameter(Mandatory = $true)][string]$Version,
    [Parameter(Mandatory = $true)][string]$LockHash
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$WorkRoot = "C:\temp\cue-win-build"
$CacheRoot = "C:\temp\cue-win-cache"
$SrcDir = Join-Path $WorkRoot "src"
$PkgDir = Join-Path $WorkRoot "pkg"
$OutDir = Join-Path $WorkRoot "out"

New-Item -ItemType Directory -Force -Path $CacheRoot, $OutDir | Out-Null
if (Test-Path -LiteralPath $OutDir) {
    Get-ChildItem -LiteralPath $OutDir -Force | Remove-Item -Recurse -Force
}

$CueRoot = Join-Path $OutDir "Cue"
$RuntimeDir = Join-Path $CueRoot "runtime"
New-Item -ItemType Directory -Force -Path $CueRoot, $RuntimeDir | Out-Null

# 1. Compile native zero-console C# System Tray executable Cue.exe
$CscExe = "C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
if (-not (Test-Path -LiteralPath $CscExe)) {
    throw "csc.exe not found at $CscExe"
}

$CsFile = Join-Path $PkgDir "CueTray.cs"
$IcoFile = Join-Path $PkgDir "cue.ico"
$OutExe = Join-Path $CueRoot "Cue.exe"
$StandaloneExe = Join-Path $OutDir "Cue.exe"

Write-Host "==> [5090] Compiling Cue.exe via Framework64 csc.exe..."
& $CscExe /nologo /codepage:65001 /target:winexe /optimize+ /platform:x64 `
    "/win32icon:$IcoFile" `
    "/resource:$IcoFile,Cue.Icon.ico" `
    /r:System.dll /r:System.Drawing.dll /r:System.Windows.Forms.dll `
    "/out:$OutExe" `
    $CsFile
if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $OutExe)) {
    throw "csc.exe compilation failed with exit code $LASTEXITCODE"
}
Copy-Item -LiteralPath $OutExe -Destination $StandaloneExe -Force

# 2. Download/cache official Python 3.12.10 embeddable amd64 zip
$PyEmbedVer = "3.12.10"
$EmbedZip = Join-Path $CacheRoot "python-$PyEmbedVer-embed-amd64.zip"
if (-not (Test-Path -LiteralPath $EmbedZip) -or ((Get-Item -LiteralPath $EmbedZip).Length -lt 5000000)) {
    Write-Host "==> [5090] Downloading official python-$PyEmbedVer-embed-amd64.zip..."
    $EmbedUrls = @(
        "https://www.python.org/ftp/python/$PyEmbedVer/python-$PyEmbedVer-embed-amd64.zip",
        "https://registry.npmmirror.com/-/binary/python/$PyEmbedVer/python-$PyEmbedVer-embed-amd64.zip"
    )
    $GotEmbed = $false
    foreach ($u in $EmbedUrls) {
        try {
            Invoke-WebRequest -Uri $u -OutFile $EmbedZip -UseBasicParsing -TimeoutSec 60
            if ((Test-Path -LiteralPath $EmbedZip) -and ((Get-Item -LiteralPath $EmbedZip).Length -gt 5000000)) {
                $GotEmbed = $true
                break
            }
        } catch {}
    }
    if (-not $GotEmbed) {
        throw "Failed to download python-$PyEmbedVer-embed-amd64.zip"
    }
}

Add-Type -AssemblyName System.IO.Compression.FileSystem
[System.IO.Compression.ZipFile]::ExtractToDirectory($EmbedZip, $RuntimeDir)

# Configure python312._pth for isolated portable site-packages
$PthFile = Join-Path $RuntimeDir "python312._pth"
$PthLines = @(
    "python312.zip",
    ".",
    "Lib\site-packages",
    "import site"
)
[System.IO.File]::WriteAllLines($PthFile, $PthLines, (New-Object System.Text.UTF8Encoding($false)))

# 3. Download/cache cp312 win_amd64 binary wheels for requirements.lock
$HostPy = (Get-Command python -ErrorAction Stop).Source
$WheelCache = Join-Path $CacheRoot "wheels_cp312_$LockHash"
$WheelReady = Join-Path $WheelCache ".ready"

if (-not (Test-Path -LiteralPath $WheelReady)) {
    Write-Host "==> [5090] Caching cp312-win_amd64 binary wheels for requirements.lock..."
    if (Test-Path -LiteralPath $WheelCache) {
        Remove-Item -LiteralPath $WheelCache -Recurse -Force
    }
    New-Item -ItemType Directory -Force -Path $WheelCache | Out-Null
    $LockFile = Join-Path $SrcDir "requirements.lock"
    $Mirrors = @(
        "https://pypi.tuna.tsinghua.edu.cn/simple",
        "https://mirrors.aliyun.com/pypi/simple/",
        "https://pypi.org/simple"
    )
    $WheelOk = $false
    foreach ($m in $Mirrors) {
        & $HostPy -m pip download --disable-pip-version-check `
            --dest $WheelCache `
            --platform win_amd64 `
            --python-version 3.12 `
            --implementation cp `
            --abi cp312 `
            --only-binary=:all: `
            --no-deps `
            -i $m `
            -r $LockFile
        if ($LASTEXITCODE -eq 0) {
            $WheelOk = $true
            break
        }
    }
    if (-not $WheelOk) {
        throw "Failed to download cp312 win_amd64 wheels"
    }
    New-Item -ItemType File -Force -Path $WheelReady | Out-Null
}

# Build pure-python wheel for current cinebridge staging tree
$CineWheelDir = Join-Path $WorkRoot "cine_whl"
if (Test-Path -LiteralPath $CineWheelDir) {
    Remove-Item -LiteralPath $CineWheelDir -Recurse -Force
}
New-Item -ItemType Directory -Force -Path $CineWheelDir | Out-Null
& $HostPy -m pip wheel --disable-pip-version-check --no-deps -w $CineWheelDir $SrcDir
if ($LASTEXITCODE -ne 0) {
    throw "Failed to build cinebridge wheel"
}

# 4. Unpack all wheels cleanly into Cue\runtime\Lib\site-packages (zero pip/setuptools bloat!)
$SitePkg = Join-Path $RuntimeDir "Lib\site-packages"
New-Item -ItemType Directory -Force -Path $SitePkg | Out-Null

$UnpackPy = @"
import os, pathlib, shutil, sys, zipfile

site_pkg = pathlib.Path(sys.argv[1])
wheel_dirs = [pathlib.Path(p) for p in sys.argv[2:]]

for wd in wheel_dirs:
    for whl in sorted(wd.glob("*.whl")):
        with zipfile.ZipFile(whl, "r") as zf:
            for member in zf.infolist():
                if member.is_dir():
                    continue
                parts = member.filename.split("/")
                # Handle rare .data/purelib or .data/platlib wheel entries
                if len(parts) > 2 and parts[0].endswith(".data") and parts[1] in ("purelib", "platlib"):
                    rel = pathlib.Path(*parts[2:])
                elif parts[0].endswith(".data"):
                    continue
                else:
                    rel = pathlib.Path(*parts)
                dest = site_pkg / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member, "r") as src, open(dest, "wb") as dst:
                    shutil.copyfileobj(src, dst)

# Prune any tests / caches / static headers
for root, dirs, files in os.walk(site_pkg):
    for d in list(dirs):
        if d in ("__pycache__", "tests", "test"):
            shutil.rmtree(os.path.join(root, d), ignore_errors=True)
            dirs.remove(d)
    for f in files:
        if f.endswith((".pyc", ".pyo", ".c", ".h", ".a")):
            try:
                os.remove(os.path.join(root, f))
            except OSError:
                pass
"@

$UnpackScript = Join-Path $WorkRoot "unpack_wheels.py"
[System.IO.File]::WriteAllText($UnpackScript, $UnpackPy, (New-Object System.Text.UTF8Encoding($false)))
& $HostPy $UnpackScript $SitePkg $WheelCache $CineWheelDir
if ($LASTEXITCODE -ne 0) {
    throw "Wheel extraction failed"
}

# 5. Smoke-test bundled portable runtime offline imports
$BundledPy = Join-Path $RuntimeDir "python.exe"
Write-Host "==> [5090] Verifying portable runtime C extensions & cinebridge imports..."
& $BundledPy -s -B -c "import ssl, sqlite3, cryptography, grpc, google._upb._message, pydantic_core, fastapi, uvicorn, cinebridge; print('PORTABLE_RUNTIME_OK version=' + cinebridge.__version__)"
if ($LASTEXITCODE -ne 0) {
    throw "Bundled portable Python smoke test failed"
}

# 6. Create portable zip archive Cue-Windows-x64-v<Version>.zip with clean forward-slash entries
$OutZip = Join-Path $OutDir "Cue-Windows-x64-v$Version.zip"
$ZipPy = @"
import os, pathlib, sys, zipfile

src_dir = pathlib.Path(sys.argv[1])  # ...\out\Cue
out_zip = pathlib.Path(sys.argv[2])
base_parent = src_dir.parent

with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
    for root, dirs, files in os.walk(src_dir):
        dirs.sort()
        files.sort()
        for f in files:
            full = pathlib.Path(root) / f
            arc = full.relative_to(base_parent).as_posix()
            zf.write(full, arc)
print(f"Created {out_zip} ({out_zip.stat().st_size} bytes)")
"@
$ZipScript = Join-Path $WorkRoot "make_zip.py"
[System.IO.File]::WriteAllText($ZipScript, $ZipPy, (New-Object System.Text.UTF8Encoding($false)))
& $HostPy $ZipScript $CueRoot $OutZip
if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $OutZip)) {
    throw "Portable zip creation failed"
}

Get-Item $StandaloneExe, $OutZip | Select-Object Name, Length
