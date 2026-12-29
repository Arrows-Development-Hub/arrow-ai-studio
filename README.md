# Arrow AI Studio

A local-first AI power tool combining a **PC ↔ Gemini Web / Claude Web MCP Bridge**, a **Multi-Model Open Board**, and a **1:1 Streaming Chat Studio** — built with minimal Python dependencies and strong local security defaults.

## Screenshots

| Web MCP Bridge | Open Board |
| --- | --- |
| ![Web MCP Bridge](docs/screenshots/web-mcp.png) | ![Open Board](docs/screenshots/open-board.png) |

![1:1 Streaming Chat](docs/screenshots/chat-ui.png)

## Key Features

### 1. Web MCP Bridge (`Web MCP` tab — Default)
Connect **Gemini Web** (`gemini.google.com`), **Claude Web** (`claude.ai`), or other MCP-compatible web clients (such as **ChatGPT Connectors**) to a chosen **Safe Folder** on your PC:
- **OAuth 2.1 + 6-digit Approval PIN** protection
- **Permanent Static URL (Recommended):** 1-time free `ngrok` static domain setup so your connector URL never changes across restarts
- **Temporary Quick Test:** Cloudflare Quick Tunnel / Pinggy fallback (no signup, URL changes on restart)
- **Strict Sandbox Policy:** optional console execution toggle and optional Playwright browser tools
- Auto-fallback port selection if port `8001` is already busy

### 2. Open Board (`Open Board` tab)
Run structured sequential discussions between **2–4 different models** (Gemini, Groq, OpenRouter, Hugging Face, Custom OpenAI, Kaggle/Ollama):
- Direct `@ModelName` targeting, blind mode, auto-stop, and optional workspace tools
- Automatic retry with `Retry-After` backoff on transient rate limits

### 3. 1:1 Chat Studio (`1:1 Chat` tab)
- **SSE Streaming** for Gemini and OpenAI-compatible providers
- **Multi-API-key rotation** with automatic backoff
- **Background Tasks (`/bg <prompt>`):** run a task asynchronously while chatting elsewhere; the report is posted back to the same chat when finished
- **Per-chat parallel generation**, **Edit & Resend**, **Retry**, **Continue** (on `MAX_TOKENS`), **Smart Auto-Scroll**, and **Context Compaction**
- **In-UI Server Logs Viewer** (`Logs` button) backed by rotating log files (`logs/arrow_studio.log`)

## Architecture & Security

### Web MCP Bridge Flow
```mermaid
flowchart LR
    Web["Gemini / Claude / ChatGPT Web"] -- "HTTPS (ngrok / Cloudflare) + OAuth 2.1 + PIN" --> MCP["mcp_bridge.py"]
    MCP --> Sandbox["Selected Safe Folder"]
```

### Local Studio Flow
```mermaid
flowchart LR
    Browser["Local Browser UI (127.0.0.1:8000)"] -- "Same-Origin API" --> Server["chat_server.py"]
    Server --> DB["SQLite (arrow_studio.db)"]
    Server --> ENV[".env (API Keys)"]
    Server --> LOG["logs/arrow_studio.log (Redacted)"]
```

- **Chats & Boards:** stored locally in **SQLite (`arrow_studio.db`)** — no 5 MB `localStorage` limit, auto-migrated from legacy `localStorage`
- **API Keys:** auto-migrated to **`.env`** and stripped from browser `localStorage` and SQLite; masked previews only in the UI
- **Cross-Origin (CSRF) Protection:** loopback `Origin` checks block external websites from calling local `/proxy/*` or `/api/*` endpoints
- **Secret Redaction:** `/proxy/logs` masks API-key-like tokens before displaying them in the UI

> **Security Warning:** Only select a dedicated project/sandbox folder — never your OS root, home directory, or folders with secrets. Enabling **Allow Console (`run_command`)** allows real local command execution inside that folder. Never share your MCP Server URL or 6-digit PIN, and click **Stop Bridge** when done.

## Download (Pre-built Binaries)

Download the latest single-file build for your OS from **[GitHub Releases](https://github.com/Arrows-Development-Hub/arrow-ai-studio/releases/latest)**:

- **Windows Installer (Recommended):** [ArrowAIStudio-Setup.exe](https://github.com/Arrows-Development-Hub/arrow-ai-studio/releases/latest/download/ArrowAIStudio-Setup.exe) (no admin required, adds Start Menu shortcut & uninstaller)
- **Windows Portable:** [arrow-ai-studio-windows.exe](https://github.com/Arrows-Development-Hub/arrow-ai-studio/releases/latest/download/arrow-ai-studio-windows.exe)
- **Linux Installer (.deb, Recommended for Ubuntu/Debian):** [arrow-ai-studio-linux.deb](https://github.com/Arrows-Development-Hub/arrow-ai-studio/releases/latest/download/arrow-ai-studio-linux.deb) (`sudo dpkg -i arrow-ai-studio-linux.deb`)
- **Linux Standalone:** [arrow-ai-studio-linux](https://github.com/Arrows-Development-Hub/arrow-ai-studio/releases/latest/download/arrow-ai-studio-linux) (`chmod +x arrow-ai-studio-linux && ./arrow-ai-studio-linux`)
- **macOS:** [arrow-ai-studio-macos](https://github.com/Arrows-Development-Hub/arrow-ai-studio/releases/latest/download/arrow-ai-studio-macos) (`chmod +x arrow-ai-studio-macos && ./arrow-ai-studio-macos`)

> **Data Location (Pre-built Binaries):** Your chats (`arrow_studio.db`), API keys (`.env`), and logs are stored in your OS App Data folder (`%LOCALAPPDATA%\ArrowAIStudio\` on Windows, `~/Library/Application Support/ArrowAIStudio/` on macOS, `~/.local/share/arrow-ai-studio/` on Linux), so updates preserve your data and nothing is dumped into `Downloads/`.

> **Troubleshooting (`Client ID not found`):** If you switch between running from source (`python main.py`) and a pre-built binary (or change tool permissions) and Gemini/Claude shows `Client ID ... not found`, **disconnect/remove the old connector** in your AI client's Connectors settings and reconnect using the current **Client ID & Secret** shown in Step 3.

> **Note:** Binaries are built automatically via GitHub Actions and are unsigned, so Windows Defender / macOS Gatekeeper may show a warning on first launch. You can always run from source below.

## Requirements
- **Python 3.10+** (works on **Windows, macOS, and Linux**)
- Packages in `requirements.txt` (`requests`, `mcp`, `pydantic`, `starlette`, `uvicorn`)
- Optional: `playwright` for Web MCP browser automation

## Quick Start

```bash
git clone https://github.com/Arrows-Development-Hub/arrow-ai-studio.git
cd arrow-ai-studio
pip install -r requirements.txt
python main.py
```

On Windows, you can also double-click **`main.py`** directly. On macOS/Linux, run `python3 main.py`.

Standalone Web MCP Bridge dashboard (optional):
```bash
python -u web_mcp_app.py --open
```

### Optional: Permanent MCP URL with ngrok (Free)
1. Create a free account at [ngrok.com](https://dashboard.ngrok.com/) and copy your **Authtoken**.
2. Claim 1 free **Static Domain** under *Domains*.
3. Open the **Web MCP** tab → choose **Permanent URL (ngrok)** → paste your domain & authtoken → click **Start Bridge**.

### Optional: Browser Automation Tool for Web MCP
```bash
pip install playwright
playwright install chromium
```

## License

MIT — see [LICENSE](LICENSE). Built by **Arrow's Development Hub**.
