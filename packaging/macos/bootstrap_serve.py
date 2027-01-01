#!/usr/bin/env python3
"""
Cue bundled runtime bootstrapper.
Monitors parent process lifetime via stdin EOF pipe so that even if Cue.app crashes
or receives SIGKILL, the Python server exits immediately without leaving orphan ports.
"""
import os
import signal
import sys
import threading
import time


def _watch_parent_stdin() -> None:
    try:
        while True:
            chunk = sys.stdin.buffer.read(64)
            if not chunk:
                break
    except Exception:
        pass
    try:
        os.kill(os.getpid(), signal.SIGTERM)
    except Exception:
        os._exit(0)
    time.sleep(1.5)
    os._exit(0)


def main() -> None:
    extra_site = os.environ.get("CUE_BUNDLED_SITE", "").strip()
    if extra_site and extra_site not in sys.path:
        sys.path.insert(0, extra_site)
    args = list(sys.argv[1:])
    if "--watch-stdin" in args:
        args.remove("--watch-stdin")
        t = threading.Thread(target=_watch_parent_stdin, name="cue-parent-watchdog", daemon=True)
        t.start()

    sys.argv = ["cinebridge"] + args
    from cinebridge.cli import main as cli_main

    cli_main()


if __name__ == "__main__":
    main()
