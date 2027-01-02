"""Regression tests for v2.1.2 Intel Mac startup isolation, universal binary enforcement, and installer resilience."""

import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

import cinebridge

REPO_ROOT = Path(__file__).resolve().parents[1]


def _eval_cryptography_marker(marker_expr: str, env: dict[str, str]) -> bool:
    """Evaluate the exact PEP 508 sys_platform / platform_machine marker expression deterministically."""
    expr = marker_expr.strip()
    if expr == 'sys_platform == "darwin" and platform_machine == "x86_64"':
        return env["sys_platform"] == "darwin" and env["platform_machine"] == "x86_64"
    if expr == 'sys_platform != "darwin" or platform_machine != "x86_64"':
        return env["sys_platform"] != "darwin" or env["platform_machine"] != "x86_64"
    raise AssertionError(f"Unexpected PEP 508 marker expression: {expr!r}")


def test_version_212_synchronized_across_package_manifests_and_docs():
    assert cinebridge.__version__ == "2.1.3"

    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == "2.1.3"

    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "Cue-Mac-v2.1.3.dmg" in readme
    assert "Cue-Windows-x64-v2.1.3.zip" in readme
    assert "Cue-fnOS-x86_64-v2.1.3.fpk" in readme
    assert "v2.1.2" not in readme


def test_requirements_lock_splits_cryptography_for_intel_mac_and_other_platforms():
    lock_lines = [
        line.strip()
        for line in (REPO_ROOT / "requirements.lock").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    crypto_entries: list[tuple[str, str]] = []
    for line in lock_lines:
        if line.startswith("cryptography=="):
            assert ";" in line, f"cryptography entry missing PEP 508 marker: {line}"
            pkg_spec, marker = [part.strip() for part in line.split(";", 1)]
            crypto_entries.append((pkg_spec, marker))

    assert len(crypto_entries) == 2

    matrix = [
        ({"sys_platform": "darwin", "platform_machine": "x86_64"}, "cryptography==48.0.1"),
        ({"sys_platform": "darwin", "platform_machine": "arm64"}, "cryptography==50.0.2"),
        ({"sys_platform": "linux", "platform_machine": "x86_64"}, "cryptography==50.0.2"),
        ({"sys_platform": "linux", "platform_machine": "aarch64"}, "cryptography==50.0.2"),
        ({"sys_platform": "win32", "platform_machine": "AMD64"}, "cryptography==50.0.2"),
    ]
    for env, expected_pkg in matrix:
        matched = [pkg for pkg, marker in crypto_entries if _eval_cryptography_marker(marker, env)]
        assert matched == [expected_pkg], f"Marker mismatch for {env}: got {matched}"


def test_cue_app_swift_isolates_pure_python_app_dir_and_passes_dual_arch_typecheck():
    swift_path = REPO_ROOT / "packaging/macos/CueApp.swift"
    src = swift_path.read_text(encoding="utf-8")

    # Neither x86_64 nor arm64 branch may inject runtime/lib/python*/site-packages into CUE_BUNDLED_SITE
    assert "site-packages" not in src
    assert 'resURL.appendingPathComponent("app")' in src

    # Ensure Intel venv migration invalidates .deps-v211-ok, writes .deps-v212-ok, and heals partial venvs
    assert ".deps-v211-ok" in src
    assert ".deps-v212-ok" in src
    assert "pyvenv.cfg" in src

    x86_match = re.search(r"#if\s+arch\(x86_64\)(.*?)#else", src, re.S)
    assert x86_match is not None
    assert "runtime/lib/python" not in x86_match.group(1)

    if sys.platform == "darwin" and shutil.which("swiftc"):
        for target in ("arm64-apple-macos12.0", "x86_64-apple-macos12.0"):
            proc = subprocess.run(
                [
                    "swiftc",
                    "-typecheck",
                    "-target",
                    target,
                    "-framework",
                    "AppKit",
                    "-framework",
                    "Foundation",
                    str(swift_path),
                ],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            assert proc.returncode == 0, f"swiftc -typecheck failed for {target}:\n{proc.stderr}"


def test_build_mac_sh_enforces_universal_binary_and_pure_python_app_directory():
    build_sh = REPO_ROOT / "packaging/macos/build_mac.sh"
    raw = build_sh.read_bytes()
    assert b"\r" not in raw, "build_mac.sh must use pure LF line endings"
    text = raw.decode("utf-8")

    # Must NOT silently swallow x86_64 swiftc errors or fall back to arm64-only binary
    assert 'cp -f "$ARM_BIN" "$APP_BUNDLE/Contents/MacOS/Cue"' not in text
    assert "lipo -create" in text
    assert "lipo -archs" in text

    # cinebridge must be installed into Contents/Resources/app, never left in arm64 site-packages
    assert 'APP_PY_DIR="$APP_BUNDLE/Contents/Resources/app"' in text
    assert '"$APP_PY_DIR/cinebridge/"' in text
    assert 'DIST_INFO="$APP_PY_DIR/cinebridge-${VERSION}.dist-info"' in text
    assert 'rm -rf "$SITE_PKG/cinebridge"' in text

    if shutil.which("bash"):
        proc = subprocess.run(["bash", "-n", str(build_sh)], capture_output=True, text=True, timeout=10)
        assert proc.returncode == 0, proc.stderr


def test_install_scripts_encoding_syntax_and_broken_pip_uv_fallback(tmp_path):
    install_sh = REPO_ROOT / "scripts/install.sh"
    sh_raw = install_sh.read_bytes()
    assert not sh_raw.startswith(b"\xef\xbb\xbf")
    assert b"\r" not in sh_raw, "scripts/install.sh must strictly use LF line endings"
    sh_text = sh_raw.decode("utf-8")

    assert 'TARGET_VERSION="2.1.3"' in sh_text
    assert '"$py_bin" -m pip install' in sh_text
    assert "--progress-bar on" not in sh_text
    assert 'pip_fast_install "$VENV_DIR/bin/pip"' not in sh_text
    assert '"$VENV_DIR/bin/python" -m pip --version' in sh_text
    assert "系统 Python 环境安装组件未通过，正在自动切换独立运行引擎..." in sh_text

    install_ps1 = REPO_ROOT / "scripts/install.ps1"
    ps1_raw = install_ps1.read_bytes()
    assert not ps1_raw.startswith(b"\xef\xbb\xbf"), "install.ps1 must not contain UTF-8 BOM"
    assert all(b < 128 for b in ps1_raw), "install.ps1 must remain 100% pure ASCII"
    assert b"\r\n" in ps1_raw, "install.ps1 must use CRLF line endings"
    assert b"\n" not in ps1_raw.replace(b"\r\n", b""), "install.ps1 contains bare LF line endings"
    assert '$TargetVersion = "2.1.3"\r\n' in ps1_raw.decode("ascii")

    bash_bin = shutil.which("bash")
    if not bash_bin:
        pytest.skip("bash not available on this platform")

    proc_syntax = subprocess.run([bash_bin, "-n", str(install_sh)], capture_output=True, text=True, timeout=10)
    assert proc_syntax.returncode == 0, proc_syntax.stderr

    # Extract the exact venv + pip_fast_install -> bootstrap_with_uv fallback block and simulate:
    # 1) A broken/dangling shebang in .venv-cue/bin/pip;
    # 2) System Python pip install failing under `set -euo pipefail`, verifying automatic fallback to uv!
    start_marker = "pip_fast_install() {"
    end_marker = 'lan_ip="$(detect_lan_ip)"'
    start_idx = sh_text.index(start_marker)
    end_idx = sh_text.index(end_marker, start_idx)
    block = sh_text[start_idx:end_idx]

    fake_install_dir = tmp_path / "cue-app"
    fake_venv = fake_install_dir / ".venv-cue"
    (fake_venv / "bin").mkdir(parents=True)
    (fake_install_dir / "requirements.lock").write_text("anyio==4.15.1\n", encoding="utf-8")

    # Dangling shebang on bin/pip (simulates uninstalled/upgraded Homebrew Python)
    broken_pip = fake_venv / "bin/pip"
    broken_pip.write_text("#!/nonexistent/homebrew/cellar/python3.12/bin/python3.12\n", encoding="utf-8")
    broken_pip.chmod(0o755)

    # Working python binary whose `-m pip --version` succeeds, while `-m pip install` fails (exit 1)
    fake_py = fake_venv / "bin/python"
    fake_py.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "$1" == "-c" ]]; then exit 0; fi\n'
        'if [[ "$1" == "-m" && "$2" == "pip" && "$3" == "--version" ]]; then echo "pip 25.0"; exit 0; fi\n'
        'if [[ "$1" == "-m" && "$2" == "pip" && "$3" == "install" ]]; then exit 1; fi\n'
        "exit 1\n",
        encoding="utf-8",
    )
    fake_py.chmod(0o755)

    uv_marker = tmp_path / "uv_fallback_triggered"
    harness = tmp_path / "run_fallback_test.sh"
    harness.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        f'install_dir="{fake_install_dir}"\n'
        f'VENV_DIR="{fake_venv}"\n'
        'FORCE_UPDATE="1"\n'
        'PYPI_MIRRORS=("https://pypi.tuna.tsinghua.edu.cn/simple")\n'
        f'find_python311() {{ echo "{fake_py}"; }}\n'
        + block
        + "\n",
        encoding="utf-8",
    )
    # Override bootstrap_with_uv right before the `if ! venv_runtime_healthy` trigger to record fallback cleanly
    patched_harness = harness.read_text(encoding="utf-8").replace(
        "venv_runtime_healthy() {",
        f'bootstrap_with_uv() {{ touch "{uv_marker}"; mkdir -p "$VENV_DIR/bin"; return 0; }}\n'
        "venv_runtime_healthy() {",
        1,
    )
    harness.write_text(patched_harness, encoding="utf-8")

    res = subprocess.run([bash_bin, str(harness)], capture_output=True, text=True, timeout=15)
    assert res.returncode == 0, f"install.sh aborted instead of falling back to uv:\n{res.stdout}\n{res.stderr}"
    assert uv_marker.exists(), "bootstrap_with_uv fallback was not invoked after pip_fast_install failure"
    assert "正在自动切换独立运行引擎" in res.stdout
