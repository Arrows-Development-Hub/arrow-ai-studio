#!/usr/bin/env python3
"""Cross-platform launcher for Arrow AI Studio (Windows, macOS, Linux).

Double-click on Windows, run `python main.py` / `python3 main.py`, or run the compiled binary.
"""

import importlib.util
import sys

REQUIRED = ("requests", "mcp", "pydantic", "starlette", "uvicorn")


def _missing_packages() -> list[str]:
    return [pkg for pkg in REQUIRED if importlib.util.find_spec(pkg) is None]


def main() -> int:
    if "--run-mcp-bridge" in sys.argv[1:]:
        idx = sys.argv.index("--run-mcp-bridge")
        sys.argv = [sys.argv[0], *sys.argv[idx + 1 :]]
        import mcp_bridge

        mcp_bridge.main()
        return 0

    if not getattr(sys, "frozen", False):
        missing = _missing_packages()
        if missing:
            print(f"Missing packages: {', '.join(missing)}")
            print("Install them with: pip install -r requirements.txt")
            if sys.stdin and sys.stdin.isatty():
                input("Press Enter to exit...")
            return 1

    import chat_server

    args = sys.argv[1:]
    if "--open" not in args:
        args = ["--open", *args]
    return chat_server.main(args)


if __name__ == "__main__":
    raise SystemExit(main())
