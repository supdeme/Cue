# Cue Windows 一键安装与启动脚本（PowerShell 免装 Docker / Git / Python 自动绿色引导）
$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$Port = if ($env:CUE_PORT) { $env:CUE_PORT } else { "8766" }
$MirrorBase = if ($env:CUE_MIRROR_BASE) { $env:CUE_MIRROR_BASE } else { "https://cue.mukicheung.com" }
$Url = "http://127.0.0.1:$Port"

try {
    $resp = Invoke-WebRequest -Uri "$Url/healthz" -UseBasicParsing -TimeoutSec 2 -ErrorAction Stop
    if ($resp.StatusCode -eq 200) {
        Write-Host "Cue 已在运行，正在打开浏览器：$Url" -ForegroundColor Green
        Start-Process $Url
        return
    }
} catch {}

if ((Test-Path ".\pyproject.toml") -and (Select-String -Path ".\pyproject.toml" -Pattern 'name = "cinebridge"' -Quiet)) {
    $InstallDir = (Get-Location).Path
} else {
    $InstallDir = if ($env:CUE_INSTALL_DIR) { $env:CUE_INSTALL_DIR } else { Join-Path $HOME "Cue" }
    if (-not (Test-Path (Join-Path $InstallDir "pyproject.toml"))) {
        Write-Host "正在下载 Cue 最新正式版..." -ForegroundColor Cyan
        New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
        $TmpTgz = Join-Path $env:TEMP ("cue-latest-" + [guid]::NewGuid().ToString("N") + ".tar.gz")
        $Downloaded = $false
        foreach ($Src in @("$MirrorBase/cue-latest.tar.gz", "https://codeload.github.com/Mukicheung/Cue/tar.gz/refs/heads/main")) {
            try {
                Invoke-WebRequest -Uri $Src -OutFile $TmpTgz -UseBasicParsing -TimeoutSec 45
                $Downloaded = $true
                break
            } catch {}
        }
        if (-not $Downloaded) {
            Write-Host "下载 Cue 失败，请检查网络连接后重试。" -ForegroundColor Red
            exit 1
        }
        tar.exe -xzf $TmpTgz -C $InstallDir --strip-components=1
        Remove-Item -Force $TmpTgz -ErrorAction SilentlyContinue
    }
}

Set-Location $InstallDir
$VenvDir = Join-Path $InstallDir ".venv-cue"
$CueExe = Join-Path $VenvDir "Scripts\cinebridge.exe"

function Find-Python311 {
    foreach ($cmd in @("python", "python3", "py")) {
        $bin = Get-Command $cmd -ErrorAction SilentlyContinue
        if ($bin) {
            try {
                $ok = & $bin.Source -c "import sys; print(1 if sys.version_info >= (3, 11) else 0)" 2>$null
                if ($ok -match "1") { return $bin.Source }
            } catch {}
        }
    }
    return $null
}

if (-not (Test-Path $CueExe)) {
    $PyBin = Find-Python311
    if ($PyBin) {
        Write-Host "[1/2] 检测到本机 Python，正在创建独立环境..." -ForegroundColor Cyan
        & $PyBin -m venv $VenvDir
        $PipBin = Join-Path $VenvDir "Scripts\pip.exe"
        Write-Host "[2/2] 正在通过国内高速源安装 Cue 组件（约 20 秒）..." -ForegroundColor Cyan
        $Installed = $false
        foreach ($Mirror in @("https://pypi.tuna.tsinghua.edu.cn/simple", "https://mirrors.aliyun.com/pypi/simple/", "https://pypi.org/simple")) {
            try {
                & $PipBin install --disable-pip-version-check -i $Mirror -e $InstallDir
                if ($LASTEXITCODE -eq 0) { $Installed = $true; break }
            } catch {}
        }
        if (-not $Installed) { throw "依赖安装失败，请检查网络连接。" }
    } else {
        Write-Host "本机未找到 Python 3.11+，正在自动下载轻量绿色运行环境（无需手动安装 Python）..." -ForegroundColor Cyan
        $UvDir = Join-Path $env:LOCALAPPDATA "Cue\bin"
        New-Item -ItemType Directory -Force -Path $UvDir | Out-Null
        $UvExe = Join-Path $UvDir "uv.exe"
        if (-not (Test-Path $UvExe)) {
            $env:UV_UNMANAGED_INSTALL = $UvDir
            try {
                Invoke-RestMethod "$MirrorBase/uv-install.ps1" | Invoke-Expression
            } catch {
                Invoke-RestMethod "https://astral.sh/uv/install.ps1" | Invoke-Expression
            }
        }
        & $UvExe venv --python 3.12 $VenvDir
        $VenvPy = Join-Path $VenvDir "Scripts\python.exe"
        & $UvExe pip install --python $VenvPy --index-url https://pypi.tuna.tsinghua.edu.cn/simple --extra-index-url https://mirrors.aliyun.com/pypi/simple/ -e $InstallDir
    }
}

Write-Host ""
Write-Host "正在启动 Cue 服务：$Url （就绪后自动弹出浏览器，保持本窗口最小化即可）" -ForegroundColor Green
Start-Job -ScriptBlock {
    param($TargetUrl)
    for ($i = 0; $i -lt 60; $i++) {
        try {
            $r = Invoke-WebRequest -Uri "$TargetUrl/healthz" -UseBasicParsing -TimeoutSec 2 -ErrorAction Stop
            if ($r.StatusCode -eq 200) {
                Start-Process $TargetUrl
                break
            }
        } catch {}
        Start-Sleep -Milliseconds 500
    }
} -ArgumentList $Url | Out-Null

& $CueExe serve --host 0.0.0.0 --port $Port
