#!/usr/bin/env python3
"""fnOS-native process lifecycle controller for Cue using Linux process identity & pidfds."""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request


class LifecycleError(Exception):
    pass


def fail(message: str) -> None:
    target = os.environ.get("TRIM_TEMP_LOGFILE")
    if target:
        try:
            Path(target).write_text(message + "\n", encoding="utf-8")
        except OSError:
            pass
    print(message, file=sys.stderr)


def process_starttime(raw: str) -> int:
    fields = raw.rpartition(") ")[2].split()
    if len(fields) < 20 or fields[0] == "Z":
        raise ValueError("not a live process")
    return int(fields[19])


def identity(pid: int) -> dict:
    proc = Path("/proc") / str(pid)
    command = (proc / "cmdline").read_bytes().split(b"\0")
    try:
        executable: str | None = str((proc / "exe").resolve(strict=True))
    except PermissionError:
        # Under Linux yama.ptrace_scope >= 1, a non-ancestor process of the same
        # package UID cannot readlink(/proc/<pid>/exe) once detached.
        executable = None
    return {
        "pid": pid,
        "starttime": process_starttime((proc / "stat").read_text()),
        "uid": proc.stat().st_uid,
        "executable": executable,
        "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        "command": [os.fsdecode(value) for value in command if value],
    }


class Controller:
    def __init__(self) -> None:
        self.app = Path(os.environ["TRIM_APPDEST"]).resolve()
        self.data = Path(os.environ["TRIM_PKGVAR"]).resolve()
        self.config = Path(os.environ["TRIM_PKGETC"]).resolve()
        self.run = self.data / "run"
        self.logs = self.data / "logs"
        self.storage = self.data / "data"
        self.python = self.data / "venv/bin/python"
        self.runner = self.app / "server/fnos_server.py"
        self.state = self.run / "service.json"
        raw_port = os.environ.get("TRIM_SERVICE_PORT", "8766").strip() or "8766"
        try:
            port = int(raw_port)
        except ValueError:
            raise LifecycleError(f"无效的服务端口配置：{raw_port}") from None
        if not (1 <= port <= 65535):
            raise LifecycleError(f"服务端口超出范围：{port}")
        self.port = port

    def load(self) -> dict | None:
        try:
            state = json.loads(self.state.read_text(encoding="utf-8"))
            pid = state.get("pid")
            if not isinstance(state, dict) or isinstance(pid, bool) or not isinstance(pid, int) or pid < 2:
                return None
            return state
        except (OSError, ValueError, TypeError, AttributeError):
            return None

    def matches(self, state: dict | None) -> bool:
        if not state:
            return False
        try:
            live = identity(state["pid"])
            for field in ("pid", "starttime", "uid", "boot_id", "command"):
                if live[field] != state[field]:
                    return False
            expected_python = str(self.python.resolve(strict=True))
            if live["executable"] is not None and live["executable"] != expected_python:
                return False
            if state.get("executable") is not None and state["executable"] != expected_python:
                return False
            caller_uid = os.geteuid()
            return (
                caller_uid in (0, state["uid"])
                and live["command"][:2] == [str(self.python), str(self.runner)]
                and live["command"][2:] == ["--host", "0.0.0.0", "--port", str(self.port)]
            )
        except (OSError, ValueError, KeyError, TypeError):
            return False

    def save(self, state: dict) -> None:
        temporary = self.state.with_suffix(".tmp")
        temporary.write_text(json.dumps(state, ensure_ascii=False) + "\n", encoding="utf-8")
        temporary.chmod(0o600)
        temporary.replace(self.state)

    def status(self) -> int:
        return 0 if self.matches(self.load()) else 3

    def environment(self) -> dict:
        env = os.environ.copy()
        env.update(
            {
                "PYTHONUNBUFFERED": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
                "TZ": env.get("TZ") or "Asia/Shanghai",
                "CINEBRIDGE_DATA": str(self.storage),
                "HOME": env.get("TRIM_PKGHOME") or str(self.data),
            }
        )
        return env

    def _preflight(self) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind(("0.0.0.0", self.port))
            except OSError:
                raise LifecycleError(f"{self.port} 端口已被其他服务占用，请先释放该端口后重试。") from None

    def _health_ready(self) -> bool:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(f"http://127.0.0.1:{self.port}/healthz", timeout=0.5) as resp:
                return resp.status == 200
        except (OSError, urllib.error.URLError):
            return False

    def start(self) -> int:
        if self.status() == 0:
            return 0
        if not self.python.is_file() or not self.runner.is_file():
            raise LifecycleError("Cue 运行环境缺失，请重新安装完整应用包。")
        self.storage.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._preflight()
        descriptor = os.open(self.logs / "service.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(descriptor, "ab", buffering=0) as log:
            child = subprocess.Popen(
                [str(self.python), str(self.runner), "--host", "0.0.0.0", "--port", str(self.port)],
                cwd=self.app / "server",
                env=self.environment(),
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                start_new_session=True,
                close_fds=True,
            )
        state = None
        for _ in range(80):
            if child.poll() is not None:
                self.state.unlink(missing_ok=True)
                raise LifecycleError("Cue 服务启动失败，详情见应用日志 service.log。")
            try:
                current = identity(child.pid)
                if current["command"][:2] == [str(self.python), str(self.runner)]:
                    state = current
                    self.save(state)
                    break
            except (OSError, ValueError):
                pass
            time.sleep(0.05)
        if not state:
            raise LifecycleError("Cue 服务进程尚未就绪，请查看 service.log。")
        for _ in range(100):
            if not self.matches(state):
                self.state.unlink(missing_ok=True)
                raise LifecycleError("Cue 服务启动后退出，详情见应用日志 service.log。")
            if self._health_ready():
                return 0
            time.sleep(0.1)
        self.stop()
        raise LifecycleError("Cue 服务未能在等待时间内通过健康检查，请查看 service.log。")

    def stop(self) -> int:
        state = self.load()
        if not self.matches(state):
            self.state.unlink(missing_ok=True)
            return 0
        if hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal"):
            try:
                descriptor = os.pidfd_open(state["pid"], 0)
            except ProcessLookupError:
                self.state.unlink(missing_ok=True)
                return 0
            except OSError:
                raise LifecycleError("无法取得应用进程句柄，未发送停止信号。") from None
            try:
                if not self.matches(state):
                    self.state.unlink(missing_ok=True)
                    return 0
                try:
                    signal.pidfd_send_signal(descriptor, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                for _ in range(100):
                    if not self.matches(state):
                        self.state.unlink(missing_ok=True)
                        return 0
                    time.sleep(0.1)
                if self.matches(state):
                    try:
                        signal.pidfd_send_signal(descriptor, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                for _ in range(20):
                    if not self.matches(state):
                        self.state.unlink(missing_ok=True)
                        return 0
                    time.sleep(0.1)
                raise LifecycleError("Cue 服务进程未能停止，请检查系统状态。")
            finally:
                os.close(descriptor)
        else:
            pid = state["pid"]
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                self.state.unlink(missing_ok=True)
                return 0
            for _ in range(100):
                if not self.matches(state):
                    self.state.unlink(missing_ok=True)
                    return 0
                time.sleep(0.1)
            if self.matches(state):
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            self.state.unlink(missing_ok=True)
            return 0


def main() -> int:
    os.umask(0o077)
    try:
        action = sys.argv[1]
        if action not in ("start", "stop", "status"):
            raise LifecycleError("不支持的应用生命周期操作。")
        controller = Controller()
        controller.run.mkdir(parents=True, exist_ok=True, mode=0o700)
        controller.logs.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (controller.run / "lifecycle.lock").open("a", encoding="utf-8") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            return getattr(controller, action)()
    except (LifecycleError, OSError, KeyError, IndexError) as error:
        fail(str(error) if isinstance(error, LifecycleError) else "应用生命周期操作失败，请检查目录权限与安装包。")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
