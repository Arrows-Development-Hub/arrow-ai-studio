#!/usr/bin/env python3
"""Cross-platform launcher for Arrow AI Studio (Windows, macOS, Linux).

Double-click on Windows or run `python launch.py` / `python3 launch.py` anywhere.
"""

import importlib.util
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SERVER = ROOT / "chat_server.py"
REQUIRED = ("requests", "mcp", "pydantic", "starlette", "uvicorn")


def _missing_packages() -> list[str]:
    return [pkg for pkg in REQUIRED if importlib.util.find_spec(pkg) is None]


def main() -> int:
    missing = _missing_packages()
    if missing:
        print(f"Missing packages: {', '.join(missing)}")
        print("Install them with: pip install -r requirements.txt")
        if sys.stdin and sys.stdin.isatty():
            input("Press Enter to exit...")
        return 1

    cmd = [sys.executable, "-u", str(SERVER), "--open", *sys.argv[1:]]
    try:
        return subprocess.call(cmd, cwd=str(ROOT))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
