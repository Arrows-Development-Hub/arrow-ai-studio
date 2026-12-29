"""Fast smoke tests for Arrow AI Studio (used locally and in GitHub Actions CI)."""

import sys
import threading
import time
import webbrowser
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import agent_test
import chat_server

TEST_PORT = 8095
BASE_URL = f"http://127.0.0.1:{TEST_PORT}"


def test_app_data_dir() -> None:
    src_dir = agent_test.get_app_data_dir()
    assert src_dir == ROOT, f"Expected source dir {ROOT}, got {src_dir}"

    orig_frozen = getattr(sys, "frozen", None)
    try:
        sys.frozen = True  # type: ignore[attr-defined]
        frz_dir = agent_test.get_app_data_dir()
        assert frz_dir != ROOT, "Frozen app data dir must not be the source dir"
        assert "arrow" in frz_dir.name.lower(), f"Unexpected frozen dir name: {frz_dir}"
    finally:
        if orig_frozen is None:
            delattr(sys, "frozen")
        else:
            sys.frozen = orig_frozen  # type: ignore[attr-defined]
    print("OK test_app_data_dir")


def test_http_endpoints() -> None:
    orig_open = webbrowser.open
    webbrowser.open = lambda *_a, **_kw: True  # never open a real browser during CI
    try:
        t = threading.Thread(
            target=lambda: chat_server.main(["--port", str(TEST_PORT)]),
            daemon=True,
        )
        t.start()

        health = None
        for _ in range(30):
            try:
                r = requests.get(f"{BASE_URL}/proxy/health", timeout=1)
                if r.ok:
                    health = r.json()
                    break
            except Exception:
                time.sleep(0.15)
        assert health is not None, "Server did not respond to /proxy/health in time"
        assert health.get("ok") is True, health
        assert health.get("version") == chat_server.APP_VERSION, health

        r_home = requests.get(f"{BASE_URL}/", timeout=3)
        assert r_home.status_code == 200 and "Arrow AI Studio" in r_home.text

        r_fav = requests.get(f"{BASE_URL}/favicon.ico", timeout=3)
        assert r_fav.status_code == 200 and len(r_fav.content) > 1000

        r_keys = requests.get(f"{BASE_URL}/proxy/keys/status", timeout=3)
        assert r_keys.status_code == 200

        r_csrf = requests.get(
            f"{BASE_URL}/proxy/keys/status",
            headers={"Origin": "https://evil.example"},
            timeout=3,
        )
        assert r_csrf.status_code == 403, f"Expected 403 CSRF block, got {r_csrf.status_code}"

        r_llms = requests.get(f"{BASE_URL}/llms.txt", timeout=3)
        assert r_llms.status_code == 200 and "Arrow's Development Hub" in r_llms.text

        print(f"OK test_http_endpoints (v{health['version']})")
    finally:
        webbrowser.open = orig_open


def main() -> int:
    test_app_data_dir()
    test_http_endpoints()
    print("ALL SMOKE TESTS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
