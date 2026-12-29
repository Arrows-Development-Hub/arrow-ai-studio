"""Standalone Web MCP Bridge Control App (separate from Chat UI).

Runs on http://127.0.0.1:8002 and manages mcp_bridge.py + Cloudflare HTTPS tunnel
so Gemini Web (gemini.google.com) and Claude Web (claude.ai) can securely access a chosen folder.
"""

import argparse
import atexit
from collections import deque
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import agent_test
import browser_mcp_helper
import mcp_bridge

APP_PORT = 8002
MCP_PORT = 8001
BRIDGE_LOCK = threading.Lock()
BRIDGE_PROC = None
BRIDGE_LOG_TAIL: deque[str] = deque(maxlen=80)
STATE_PATH = agent_test.WORKSPACE / "_mcp_bridge_state.json"
SETTINGS_PATH = agent_test.WORKSPACE / ".mcp_bridge_settings.json"


def _load_settings() -> dict:
    if not SETTINGS_PATH.is_file():
        return {}
    try:
        data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_settings(updates: dict) -> dict:
    cur = _load_settings()
    cur.update(updates)
    try:
        SETTINGS_PATH.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass
    return cur

DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Web MCP Bridge — PC Connector</title>
<style>
  :root {
    --bg: #0b0e14; --panel: #141923; --card: #0e131b; --border: #253042;
    --text: #e5e7eb; --muted: #94a3b8; --accent: #3b82f6; --ok: #22c55e; --warn: #f59e0b; --err: #ef4444;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; background: var(--bg); color: var(--text); min-height: 100vh; display: flex; align-items: center; justify-content: center; padding: 20px; }
  .wrap { width: 100%; max-width: 680px; background: var(--panel); border: 1px solid var(--border); border-radius: 16px; padding: 24px; box-shadow: 0 24px 60px rgba(0,0,0,0.45); display: flex; flex-direction: column; gap: 16px; }
  .head { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
  h1 { margin: 0; font-size: 19px; color: #fff; }
  .badge { font-size: 12px; padding: 4px 10px; border-radius: 999px; border: 1px solid var(--border); background: var(--card); color: var(--muted); }
  .badge.live { color: var(--ok); border-color: rgba(34,197,94,0.45); }
  .desc { font-size: 13px; color: var(--muted); line-height: 1.5; margin: 0; }
  .row { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
  label.lbl { min-width: 104px; font-size: 12.5px; color: var(--muted); }
  input[type=text], select { flex: 1; min-width: 180px; padding: 8px 10px; border-radius: 8px; border: 1px solid var(--border); background: var(--card); color: var(--text); font-size: 12.5px; }
  button { padding: 8px 13px; border-radius: 8px; border: 1px solid var(--border); background: #1e2636; color: var(--text); cursor: pointer; font-size: 12.5px; font-weight: 600; }
  button:hover:not(:disabled) { border-color: var(--accent); }
  button:disabled { opacity: 0.55; cursor: not-allowed; }
  .btn-primary { background: var(--accent); border-color: var(--accent); color: #fff; }
  .btn-danger { background: rgba(239,68,68,0.14); border-color: var(--err); color: #fca5a5; }
  .box { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 14px; display: flex; flex-direction: column; gap: 10px; }
  .hidden { display: none !important; }
  .status { font-size: 12.5px; color: var(--muted); min-height: 18px; }
  .pin { font-weight: 700; letter-spacing: 3px; font-size: 15px !important; }
  .tips { font-size: 12px; color: var(--muted); line-height: 1.55; border-top: 1px solid var(--border); padding-top: 10px; }
  code { background: #1b2230; padding: 1px 5px; border-radius: 4px; color: #cbd5e1; }
</style>
</head>
<body>
  <main class="wrap">
    <div class="head">
      <h1>Web MCP Bridge (PC ↔ Gemini / Claude)</h1>
      <span id="badge" class="badge">Stopped</span>
    </div>
    <p class="desc">
      Standalone local MCP bridge (separate from Chat UI). Exposes only your chosen <strong>Safe Folder</strong> over HTTPS via Cloudflare Tunnel with OAuth 2.1 + 6-digit PIN protection.
    </p>

    <div class="box">
      <div class="row">
        <label class="lbl" for="folderInput">Safe Folder</label>
        <input id="folderInput" type="text" placeholder="Path to allowed folder (defaults to ./sandbox)" />
        <button id="browseBtn" type="button">Browse...</button>
        <button id="sandboxBtn" type="button">./sandbox</button>
      </div>
      <div class="row">
        <label class="lbl" for="tunnelSelect">HTTPS Tunnel</label>
        <select id="tunnelSelect">
          <option value="auto">Auto (Cloudflared → Pinggy SSH)</option>
          <option value="cloudflared">Cloudflare Quick Tunnel</option>
          <option value="pinggy">Pinggy SSH Tunnel</option>
          <option value="none">Localhost Only (Testing)</option>
        </select>
        <label class="row" style="gap:6px;cursor:pointer;font-size:12.5px;color:var(--muted);">
          <input id="allowConsoleChk" type="checkbox" />
          <span>Allow Console (run_command)</span>
        </label>
      </div>
      <div class="row" style="justify-content:space-between;margin-top:4px;">
        <div id="statusMsg" class="status">Checking status...</div>
        <div class="row">
          <button id="startBtn" class="btn-primary" type="button">Start Bridge</button>
          <button id="stopBtn" class="btn-danger hidden" type="button">Stop Bridge</button>
        </div>
      </div>
    </div>

    <div id="detailsBox" class="box hidden">
      <div class="row">
        <label class="lbl">MCP Server URL</label>
        <input id="mcpUrl" type="text" readonly />
        <button id="copyUrl" type="button">Copy</button>
      </div>
      <div class="row">
        <label class="lbl">Approval PIN</label>
        <input id="pinVal" class="pin" type="text" readonly />
        <button id="copyPin" type="button">Copy</button>
      </div>
      <div class="row">
        <label class="lbl">OAuth Client ID</label>
        <input id="cidVal" type="text" readonly />
        <button id="copyCid" type="button">Copy</button>
      </div>
      <div class="row">
        <label class="lbl">Client Secret</label>
        <input id="secVal" type="text" readonly />
        <button id="copySec" type="button">Copy</button>
      </div>
      <div class="tips">
        • <strong>Gemini Web:</strong> <code>Connectors → + Custom</code> → paste <code>MCP Server URL</code> (optionally paste Client ID &amp; Secret under <em>Additional settings</em>) → Next → approve with your 6-digit PIN.<br/>
        • <strong>Claude Free:</strong> <code>claude.ai/plugins → Add ▾</code> → paste <code>MCP Server URL</code> → approve with your 6-digit PIN.<br/>
        • Click <strong>Stop Bridge</strong> whenever you finish so the tunnel closes immediately.
      </div>
    </div>
  </main>

  <script>
    const els = {
      badge: document.getElementById("badge"),
      folderInput: document.getElementById("folderInput"),
      browseBtn: document.getElementById("browseBtn"),
      sandboxBtn: document.getElementById("sandboxBtn"),
      tunnelSelect: document.getElementById("tunnelSelect"),
      allowConsoleChk: document.getElementById("allowConsoleChk"),
      statusMsg: document.getElementById("statusMsg"),
      startBtn: document.getElementById("startBtn"),
      stopBtn: document.getElementById("stopBtn"),
      detailsBox: document.getElementById("detailsBox"),
      mcpUrl: document.getElementById("mcpUrl"),
      pinVal: document.getElementById("pinVal"),
      cidVal: document.getElementById("cidVal"),
      secVal: document.getElementById("secVal"),
      copyUrl: document.getElementById("copyUrl"),
      copyPin: document.getElementById("copyPin"),
      copyCid: document.getElementById("copyCid"),
      copySec: document.getElementById("copySec"),
    };

    function bindCopy(btn, input) {
      btn.onclick = () => {
        navigator.clipboard.writeText(input.value || "").then(() => {
          const prev = btn.textContent;
          btn.textContent = "Copied";
          setTimeout(() => { btn.textContent = prev; }, 1200);
        }).catch(() => {});
      };
    }
    bindCopy(els.copyUrl, els.mcpUrl);
    bindCopy(els.copyPin, els.pinVal);
    bindCopy(els.copyCid, els.cidVal);
    bindCopy(els.copySec, els.secVal);

    function render(data) {
      if (!els.folderInput.value && data.folder) els.folderInput.value = data.folder;
      const live = Boolean(data.running);
      els.badge.textContent = live ? `Live (${data.tunnelType || "local"})` : "Stopped";
      els.badge.classList.toggle("live", live);
      els.startBtn.classList.toggle("hidden", live);
      els.stopBtn.classList.toggle("hidden", !live);
      els.detailsBox.classList.toggle("hidden", !live);
      els.folderInput.disabled = live;
      els.browseBtn.disabled = live;
      els.sandboxBtn.disabled = live;
      els.tunnelSelect.disabled = live;
      els.allowConsoleChk.disabled = live;

      if (live) {
        els.mcpUrl.value = data.mcpUrl || "";
        els.pinVal.value = data.pin || "";
        els.cidVal.value = data.clientId || "";
        els.secVal.value = data.clientSecret || "";
        els.statusMsg.style.color = "var(--ok)";
        els.statusMsg.textContent = `Running (${data.allowConsole ? "Files + Console" : "Files only"}). Keep this window open while connected.`;
      } else {
        els.statusMsg.style.color = data.error ? "var(--err)" : "var(--muted)";
        const cfNote = data.cloudflaredAvailable ? "cloudflared ready" : "cloudflared not found";
        els.statusMsg.textContent = data.error || `Ready (${cfNote}). Choose a Safe Folder and click Start Bridge.`;
      }
    }

    async function refresh() {
      const res = await fetch("/api/status", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
      const data = await res.json();
      render(data);
    }

    els.browseBtn.onclick = async () => {
      const res = await fetch("/api/pick-folder", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ initialDir: els.folderInput.value.trim() }),
      });
      const data = await res.json();
      if (data.ok && data.path) els.folderInput.value = data.path;
    };

    els.sandboxBtn.onclick = async () => {
      const res = await fetch("/api/init-sandbox", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
      const data = await res.json();
      if (data.ok && data.path) els.folderInput.value = data.path;
    };

    els.startBtn.onclick = async () => {
      els.startBtn.disabled = true;
      els.statusMsg.style.color = "var(--warn)";
      els.statusMsg.textContent = "Starting MCP server & HTTPS tunnel (up to 20s)...";
      try {
        const res = await fetch("/api/start", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            folder: els.folderInput.value.trim(),
            allowConsole: els.allowConsoleChk.checked,
            tunnelMode: els.tunnelSelect.value,
          }),
        });
        const data = await res.json();
        if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`);
        render(data);
      } catch (err) {
        els.statusMsg.style.color = "var(--err)";
        els.statusMsg.textContent = `Error: ${err.message || err}`;
      } finally {
        els.startBtn.disabled = false;
      }
    };

    els.stopBtn.onclick = async () => {
      els.stopBtn.disabled = true;
      try {
        const res = await fetch("/api/stop", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
        render(await res.json());
      } finally {
        els.stopBtn.disabled = false;
      }
    };

    refresh().catch(() => {});
  </script>
</body>
</html>
"""


def _pick_folder_windows(initial_dir: str = "") -> str:
    init = (initial_dir or str(agent_test.WORKSPACE)).strip()
    try:
        if sys.platform == "win32":
            init_js = json.dumps(init)
            ps_script = (
                "Add-Type -AssemblyName System.Windows.Forms; "
                "$d = New-Object System.Windows.Forms.FolderBrowserDialog; "
                "$d.Description = 'Select Safe Folder for Web MCP Bridge'; "
                "$d.ShowNewFolderButton = $true; "
                f"$p = {init_js}; if ($p -and (Test-Path $p)) {{ $d.SelectedPath = $p }}; "
                "if ($d.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $d.SelectedPath }"
            )
            proc = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", ps_script], capture_output=True, text=True, timeout=120)
            return proc.stdout.strip() if proc.returncode == 0 else ""
        if sys.platform == "darwin":
            script = f'POSIX path of (choose folder with prompt "Select Safe Folder for Web MCP Bridge" default location POSIX file "{init.replace(chr(34), chr(92)+chr(34))}")'
            proc = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=120)
            return proc.stdout.strip() if proc.returncode == 0 else ""
        for cmd in (
            ["zenity", "--file-selection", "--directory", f"--filename={init.rstrip('/')}/", "--title=Select Safe Folder for Web MCP Bridge"],
            ["kdialog", "--getexistingdirectory", init, "--title", "Select Safe Folder for Web MCP Bridge"],
        ):
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
                if proc.returncode == 0 and proc.stdout.strip():
                    return proc.stdout.strip()
            except FileNotFoundError:
                continue
    except Exception:
        pass
    return ""


def _kill_proc_tree(proc: subprocess.Popen | None) -> None:
    if not proc or proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=5)
        else:
            proc.terminate()
    except Exception:
        pass


def stop_bridge() -> None:
    global BRIDGE_PROC
    with BRIDGE_LOCK:
        _kill_proc_tree(BRIDGE_PROC)
        BRIDGE_PROC = None
        try:
            STATE_PATH.write_text(json.dumps({"running": False, "error": ""}), encoding="utf-8")
        except OSError:
            pass


atexit.register(stop_bridge)


def _find_free_port(preferred: int = MCP_PORT, tries: int = 20) -> int:
    """Return preferred loopback port if free, otherwise a free port avoiding APP_PORT (8002)."""
    candidates = [preferred] + [8010 + i for i in range(tries)]
    for port in candidates:
        if port == APP_PORT:
            continue
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    return preferred


def get_status() -> dict:
    global BRIDGE_PROC
    with BRIDGE_LOCK:
        alive = bool(BRIDGE_PROC and BRIDGE_PROC.poll() is None)
        if not alive:
            BRIDGE_PROC = None
        state = {}
        if STATE_PATH.is_file():
            try:
                state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                state = {}
        if not alive:
            state["running"] = False
        saved = _load_settings()
        return {
            "ok": True,
            "running": alive and bool(state.get("running")),
            "cloudflaredAvailable": bool(mcp_bridge.find_cloudflared()),
            "ngrokAvailable": bool(mcp_bridge.find_ngrok()),
            "sshAvailable": bool(shutil.which("ssh")),
            "browserAvailable": browser_mcp_helper.is_playwright_available(),
            "mcpUrl": state.get("mcpUrl", "") if alive else "",
            "publicUrl": state.get("publicUrl", "") if alive else "",
            "tunnelType": state.get("tunnelType", "") if alive else "",
            "clientId": state.get("clientId", "") if alive else "",
            "clientSecret": state.get("clientSecret", "") if alive else "",
            "pin": state.get("pin", "") if alive else "",
            "folder": state.get("folder") or saved.get("folder") or str((agent_test.WORKSPACE / "sandbox").resolve()),
            "allowConsole": bool(state.get("allowConsole", saved.get("allowConsole", False))),
            "allowBrowser": bool(state.get("allowBrowser", saved.get("allowBrowser", False))),
            "playwrightAvailable": browser_mcp_helper.is_playwright_available(),
            "savedSettings": {
                "folder": str(saved.get("folder") or (agent_test.WORKSPACE / "sandbox").resolve()),
                "tunnelMode": str(saved.get("tunnelMode") or "auto"),
                "ngrokDomain": str(saved.get("ngrokDomain") or ""),
                "ngrokToken": "",
                "hasNgrokToken": bool(saved.get("ngrokToken")),
                "allowConsole": bool(saved.get("allowConsole", False)),
                "allowBrowser": bool(saved.get("allowBrowser", False)),
                "ngrokReady": bool(saved.get("ngrokReady", False)),
            },
            "error": state.get("error", ""),
        }


def start_bridge(body: dict) -> dict:
    global BRIDGE_PROC
    # Validate inputs BEFORE stopping an already-running bridge
    saved = _load_settings()
    raw_folder = str(body.get("folder") or "").strip() or str(saved.get("folder") or "").strip() or str((agent_test.WORKSPACE / "sandbox").resolve())
    legacy_sb = str((agent_test.WORKSPACE.parent / "sandbox").resolve())
    if raw_folder == legacy_sb and not Path(raw_folder).is_dir():
        raw_folder = str((agent_test.WORKSPACE / "sandbox").resolve())
    safe_folder = agent_test.resolve_workspace_root(raw_folder)
    allow_console = bool(body.get("allowConsole", False))
    allow_browser = bool(body.get("allowBrowser", False))
    if allow_browser and not browser_mcp_helper.is_playwright_available():
        if getattr(sys, "frozen", False):
            raise RuntimeError("Browser tools (Playwright) are not bundled in the pre-built app. Uncheck 'Allow Browser' or run from source with Playwright installed.")
        raise RuntimeError("Playwright is not installed (run: pip install playwright && playwright install chromium).")
    tunnel_mode = str(body.get("tunnelMode") or "auto").strip().lower()
    if tunnel_mode not in ("auto", "cloudflared", "ngrok", "pinggy", "none"):
        tunnel_mode = "auto"
    ngrok_domain = str(body.get("ngrokDomain") or "").strip() or str(saved.get("ngrokDomain") or "").strip()
    ngrok_token = str(body.get("ngrokToken") or "").strip() or str(saved.get("ngrokToken") or "").strip()
    stop_bridge()
    mcp_port = _find_free_port(MCP_PORT)
    _save_settings({
        "folder": str(safe_folder),
        "allowConsole": allow_console,
        "allowBrowser": allow_browser,
        "tunnelMode": tunnel_mode,
        "ngrokDomain": ngrok_domain,
        "ngrokToken": ngrok_token,
    })

    base_cmd = (
        [sys.executable, "--run-mcp-bridge"]
        if getattr(sys, "frozen", False)
        else [sys.executable, "-u", str(Path(__file__).with_name("mcp_bridge.py"))]
    )
    cmd = [
        *base_cmd,
        "--port",
        str(mcp_port),
        "--folder",
        str(safe_folder),
        "--tunnel",
        tunnel_mode,
        "--state-file",
        str(STATE_PATH),
    ]
    if ngrok_domain:
        cmd.extend(["--ngrok-domain", ngrok_domain])
    if allow_console:
        cmd.append("--allow-console")
    if allow_browser:
        cmd.append("--allow-browser")

    try:
        STATE_PATH.unlink(missing_ok=True)
    except OSError:
        pass

    proc_env = os.environ.copy()
    if ngrok_token:
        proc_env["NGROK_AUTHTOKEN"] = ngrok_token

    def _drain_proc_stdout(proc: subprocess.Popen) -> None:
        """Continuously drain child stdout so the OS pipe buffer never fills and deadlocks."""
        stream = proc.stdout
        if not stream:
            return
        try:
            for line in stream:
                BRIDGE_LOG_TAIL.append(line.rstrip())
        except Exception:
            pass

    BRIDGE_LOG_TAIL.clear()
    with BRIDGE_LOCK:
        BRIDGE_PROC = subprocess.Popen(
            cmd,
            cwd=str(agent_test.WORKSPACE),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=proc_env,
        )
        threading.Thread(target=_drain_proc_stdout, args=(BRIDGE_PROC,), daemon=True).start()

    deadline = time.time() + 30.0
    while time.time() < deadline:
        proc_dead = False
        with BRIDGE_LOCK:
            if not BRIDGE_PROC or BRIDGE_PROC.poll() is not None:
                proc_dead = True
        if STATE_PATH.is_file():
            try:
                st = json.loads(STATE_PATH.read_text(encoding="utf-8"))
                if st.get("running") and st.get("mcpUrl"):
                    if st.get("tunnelType") == "ngrok":
                        _save_settings({"ngrokReady": True, "tunnelMode": "ngrok"})
                    return get_status()
                if st.get("error"):
                    err_txt = str(st["error"])
                    stop_bridge()
                    raise RuntimeError(err_txt)
            except (OSError, json.JSONDecodeError):
                pass
        if proc_dead:
            out_tail = "\n".join(list(BRIDGE_LOG_TAIL)[-12:])
            stop_bridge()
            raise RuntimeError(out_tail.strip() or "MCP Bridge exited unexpectedly.")
        time.sleep(0.35)

    stop_bridge()
    raise RuntimeError("Timed out waiting for MCP Bridge tunnel URL.")


class WebMcpHandler(BaseHTTPRequestHandler):
    """Serves the standalone Web MCP Bridge control UI and management JSON API."""

    def _is_allowed_origin(self) -> bool:
        """Block cross-origin websites from controlling the local Web MCP dashboard."""
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            return True
        parsed = urlparse(origin)
        return parsed.scheme in ("http", "https") and parsed.hostname in ("127.0.0.1", "localhost")

    def _send_json(self, code: int, payload: dict) -> None:
        raw = json.dumps(payload).encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass

    def do_GET(self) -> None:
        if self.path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        if self.path != "/":
            self.send_error(404)
            return
        html_bytes = DASHBOARD_HTML.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(html_bytes)))
        self.end_headers()
        self.wfile.write(html_bytes)

    def do_POST(self) -> None:
        if not self._is_allowed_origin():
            self._send_json(403, {"ok": False, "error": "Blocked cross-origin request"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            body = json.loads(raw.decode("utf-8"))
            if self.path == "/api/status":
                self._send_json(200, get_status())
            elif self.path == "/api/start":
                self._send_json(200, start_bridge(body))
            elif self.path == "/api/stop":
                stop_bridge()
                self._send_json(200, get_status())
            elif self.path == "/api/init-sandbox":
                sb = (agent_test.WORKSPACE / "sandbox").resolve()
                sb.mkdir(parents=True, exist_ok=True)
                self._send_json(200, {"ok": True, "path": str(sb)})
            elif self.path == "/api/pick-folder":
                p = _pick_folder_windows(str(body.get("initialDir") or ""))
                self._send_json(200, {"ok": True, "path": p})
            else:
                self.send_error(404)
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})


def main() -> None:
    parser = argparse.ArgumentParser(description="Standalone Web MCP Bridge Control App")
    parser.add_argument("--port", type=int, default=APP_PORT)
    parser.add_argument("--open", action="store_true", help="Open dashboard in default browser")
    args = parser.parse_args()
    url = f"http://127.0.0.1:{args.port}"
    print(f"Web MCP Bridge Dashboard running at {url}", flush=True)
    if args.open:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    ThreadingHTTPServer(("127.0.0.1", args.port), WebMcpHandler).serve_forever()


if __name__ == "__main__":
    main()
