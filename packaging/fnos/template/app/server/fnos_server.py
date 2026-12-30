#!/usr/bin/env python3
"""fnOS service entrypoint for Cue (cinebridge)."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys

SERVER_DIR = Path(__file__).resolve().parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))


def check_runtime() -> int:
    import sqlite3  # noqa: F401
    import bs4  # noqa: F401
    import cryptography  # noqa: F401
    import fastapi  # noqa: F401
    import google.protobuf  # noqa: F401
    import grpc  # noqa: F401
    import httpx  # noqa: F401
    import uvicorn  # noqa: F401

    import cinebridge
    from cinebridge.app import create_app  # noqa: F401
    from cinebridge.cli import main as cli_main  # noqa: F401

    print(f"Cue runtime verified: v{cinebridge.__version__}", flush=True)
    return 0


def initialize_storage(data_dir: Path) -> int:
    data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    from cinebridge.core import Store

    store = Store(data_dir)
    _ = store.token
    print(f"Cue storage initialized at {data_dir}", flush=True)
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="Cue fnOS runner")
    p.add_argument("--check-runtime", action="store_true")
    p.add_argument("--initialize", action="store_true")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8766)
    args = p.parse_args()

    if args.check_runtime:
        return check_runtime()

    pkg_var = os.environ.get("TRIM_PKGVAR", "").strip()
    default_data = str(Path(pkg_var) / "data") if pkg_var else str(Path.home() / ".local/share/cinebridge")
    data_dir = Path(os.environ.get("CINEBRIDGE_DATA", default_data)).resolve()
    os.environ["CINEBRIDGE_DATA"] = str(data_dir)

    if args.initialize:
        return initialize_storage(data_dir)

    data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    from cinebridge.cli import main as cinebridge_main

    sys.argv = [
        "cinebridge",
        "--data",
        str(data_dir),
        "serve",
        "--host",
        args.host,
        "--port",
        str(args.port),
    ]
    cinebridge_main()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
