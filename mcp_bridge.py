"""Local StreamableHTTP MCP Server Bridge for Web AI Chats (Gemini Web, Claude Web).

Exposes agent_test.py's Safe-Folder sandboxed tools over HTTPS via Cloudflare Tunnel
or Pinggy SSH, protected by OAuth 2.1 (PKCE + DCR + Static Client ID/Secret + PIN).
"""

import argparse
import atexit
import base64
import html
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlencode, urlparse

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.fastmcp import FastMCP, Image
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.auth import InvalidRedirectUriError, OAuthClientInformationFull, OAuthToken
from mcp.types import ToolAnnotations
from pydantic import AnyUrl
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
import uvicorn

import agent_test
import browser_mcp_helper

AUTH_CONFIG_PATH = agent_test.WORKSPACE / ".mcp_bridge_auth.json"
TOKEN_STORE_PATH = agent_test.WORKSPACE / ".mcp_bridge_tokens.json"
DEFAULT_STATE_PATH = agent_test.WORKSPACE / "_mcp_bridge_state.json"

TRUSTED_REDIRECT_HOSTS = {
    "gemini.google.com",
    "vertexaisearch.cloud.google.com",
    "oauth-redirect.googleusercontent.com",
    "accounts.google.com",
    "developers.google.com",
    "claude.ai",
    "claude.com",
    "chatgpt.com",
    "chat.openai.com",
    "localhost",
    "127.0.0.1",
}

DEFAULT_STATIC_REDIRECT_URIS = [
    AnyUrl("https://oauth-redirect.googleusercontent.com/"),
    AnyUrl("https://vertexaisearch.cloud.google.com/oauth-redirect"),
    AnyUrl("https://gemini.google.com/oauth-redirect"),
    AnyUrl("https://claude.ai/api/mcp/auth_callback"),
    AnyUrl("https://claude.com/api/mcp/auth_callback"),
    AnyUrl("https://chatgpt.com/connector_platform_oauth_redirect"),
    AnyUrl("http://127.0.0.1:8001/oauth/callback"),
]


def _is_trusted_redirect_uri(uri: AnyUrl) -> bool:
    parsed = urlparse(str(uri))
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    if host in TRUSTED_REDIRECT_HOSTS:
        return parsed.scheme in ("https", "http") if host in ("localhost", "127.0.0.1") else parsed.scheme == "https"
    if parsed.scheme == "https" and (
        host.endswith(".google.com")
        or host.endswith(".googleusercontent.com")
        or host.endswith(".claude.ai")
        or host.endswith(".claude.com")
    ):
        return True
    return False


class FlexibleStaticOAuthClient(OAuthClientInformationFull):
    """Pre-registered OAuth client accepting both listed callbacks and trusted AI web domains."""

    def validate_redirect_uri(self, redirect_uri: AnyUrl | None) -> AnyUrl:
        if redirect_uri is None:
            return super().validate_redirect_uri(None)
        if self.redirect_uris and redirect_uri in self.redirect_uris:
            return redirect_uri
        if _is_trusted_redirect_uri(redirect_uri):
            return redirect_uri
        raise InvalidRedirectUriError(f"Redirect URI '{redirect_uri}' is not allowed for static bridge client")


def _load_or_create_static_creds() -> tuple[str, str]:
    """Persist static OAuth client credentials locally across restarts."""
    if AUTH_CONFIG_PATH.is_file():
        try:
            data = json.loads(AUTH_CONFIG_PATH.read_text(encoding="utf-8"))
            cid = str(data.get("client_id") or "").strip()
            csec = str(data.get("client_secret") or "").strip()
            if cid and csec:
                return cid, csec
        except (OSError, json.JSONDecodeError):
            pass
    cid = f"arrow-mcp-{secrets.token_hex(6)}"
    csec = secrets.token_urlsafe(24)
    AUTH_CONFIG_PATH.write_text(
        json.dumps({"client_id": cid, "client_secret": csec}, indent=2),
        encoding="utf-8",
    )
    return cid, csec


class BridgeOAuthProvider(
    OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]
):
    """Persistent-session OAuth 2.1 provider with DCR, static client support, and PIN approval."""

    def __init__(
        self,
        public_base_url: str,
        client_id: str,
        client_secret: str,
        pin: str,
        scope_key: dict | None = None,
    ) -> None:
        self.public_base_url = public_base_url.rstrip("/")
        self.pin = pin
        self._static_client_id = client_id
        self._scope_key = scope_key or {}
        self._lock = threading.Lock()
        self._clients: dict[str, OAuthClientInformationFull] = {}
        self._pending_auth: dict[str, dict] = {}
        self._auth_codes: dict[str, AuthorizationCode] = {}
        self._access_tokens: dict[str, AccessToken] = {}
        self._refresh_tokens: dict[str, RefreshToken] = {}
        self._token_pairs: dict[str, str] = {}

        static_client = FlexibleStaticOAuthClient(
            client_id=client_id,
            client_secret=client_secret,
            client_name="Arrow Local Workspace (Custom Client)",
            redirect_uris=DEFAULT_STATIC_REDIRECT_URIS,
            token_endpoint_auth_method="client_secret_post",
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            scope="mcp:tools",
        )
        self._clients[client_id] = static_client
        self._load_tokens()

    def _load_tokens(self) -> None:
        if not self._scope_key or not TOKEN_STORE_PATH.is_file():
            return
        try:
            raw = json.loads(TOKEN_STORE_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(raw, dict) or raw.get("scope") != self._scope_key:
            return
        now = time.time()
        for cid, cdata in (raw.get("clients") or {}).items():
            if cid == self._static_client_id:
                continue
            try:
                self._clients[cid] = OAuthClientInformationFull.model_validate(cdata)
            except Exception:
                pass
        for tok, adata in (raw.get("access_tokens") or {}).items():
            try:
                at = AccessToken.model_validate(adata)
                if at.expires_at is None or at.expires_at >= now:
                    self._access_tokens[tok] = at
            except Exception:
                pass
        for tok, rdata in (raw.get("refresh_tokens") or {}).items():
            try:
                rt = RefreshToken.model_validate(rdata)
                if rt.expires_at is None or rt.expires_at >= now:
                    self._refresh_tokens[tok] = rt
            except Exception:
                pass
        for k, v in (raw.get("token_pairs") or {}).items():
            if (k in self._access_tokens and v in self._refresh_tokens) or (
                k in self._refresh_tokens and v in self._access_tokens
            ):
                self._token_pairs[k] = v

    def _save_tokens(self) -> None:
        if not self._scope_key:
            return
        now = time.time()
        payload = {
            "scope": self._scope_key,
            "clients": {
                cid: c.model_dump(mode="json")
                for cid, c in self._clients.items()
                if cid != self._static_client_id
            },
            "access_tokens": {
                t: at.model_dump(mode="json")
                for t, at in self._access_tokens.items()
                if at.expires_at is None or at.expires_at >= now
            },
            "refresh_tokens": {
                t: rt.model_dump(mode="json")
                for t, rt in self._refresh_tokens.items()
                if rt.expires_at is None or rt.expires_at >= now
            },
            "token_pairs": dict(self._token_pairs),
        }
        try:
            TOKEN_STORE_PATH.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        except OSError:
            pass

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        with self._lock:
            return self._clients.get(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        with self._lock:
            if client_info.client_id:
                self._clients[client_info.client_id] = client_info
                self._save_tokens()

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        req_id = secrets.token_urlsafe(24)
        with self._lock:
            self._pending_auth[req_id] = {
                "client": client,
                "params": params,
                "created_at": time.time(),
            }
        return f"{self.public_base_url}/approve?req_id={req_id}"

    def peek_pending(self, req_id: str) -> dict | None:
        with self._lock:
            entry = self._pending_auth.get(req_id)
            if not entry or (time.time() - entry["created_at"] > 300):
                self._pending_auth.pop(req_id, None)
                return None
            return entry

    def complete_pending(self, req_id: str, approved: bool) -> str | None:
        with self._lock:
            entry = self._pending_auth.pop(req_id, None)
            if not entry or (time.time() - entry["created_at"] > 300):
                return None
            client: OAuthClientInformationFull = entry["client"]
            params: AuthorizationParams = entry["params"]
            if not approved:
                return construct_redirect_uri(
                    str(params.redirect_uri),
                    error="access_denied",
                    error_description="User denied MCP workspace access.",
                    state=params.state,
                )
            code = secrets.token_urlsafe(32)
            self._auth_codes[code] = AuthorizationCode(
                code=code,
                scopes=params.scopes or ["mcp:tools"],
                expires_at=time.time() + 180,
                client_id=client.client_id or "",
                code_challenge=params.code_challenge,
                redirect_uri=params.redirect_uri,
                redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
                resource=params.resource,
            )
            return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        with self._lock:
            ac = self._auth_codes.get(authorization_code)
            if not ac or ac.client_id != client.client_id or ac.expires_at < time.time():
                self._auth_codes.pop(authorization_code, None)
                return None
            return ac

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        with self._lock:
            stored = self._auth_codes.pop(authorization_code.code, None)
            if not stored or stored.client_id != client.client_id or stored.expires_at < time.time():
                raise TokenError("invalid_grant", "Authorization code expired or invalid")
            access_str = secrets.token_urlsafe(32)
            refresh_str = secrets.token_urlsafe(32)
            now = int(time.time())
            scopes = stored.scopes or ["mcp:tools"]
            self._access_tokens[access_str] = AccessToken(
                token=access_str,
                client_id=client.client_id or "",
                scopes=scopes,
                expires_at=now + 86400,
                resource=stored.resource,
            )
            self._refresh_tokens[refresh_str] = RefreshToken(
                token=refresh_str,
                client_id=client.client_id or "",
                scopes=scopes,
                expires_at=now + 7 * 86400,
            )
            self._token_pairs[access_str] = refresh_str
            self._token_pairs[refresh_str] = access_str
            self._save_tokens()
            return OAuthToken(
                access_token=access_str,
                token_type="Bearer",
                expires_in=86400,
                scope=" ".join(scopes),
                refresh_token=refresh_str,
            )

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        with self._lock:
            rt = self._refresh_tokens.get(refresh_token)
            if not rt or rt.client_id != client.client_id:
                return None
            if rt.expires_at is not None and rt.expires_at < time.time():
                self._refresh_tokens.pop(refresh_token, None)
                return None
            return rt

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        with self._lock:
            old_rt = self._refresh_tokens.pop(refresh_token.token, None)
            if not old_rt or old_rt.client_id != client.client_id:
                raise TokenError("invalid_grant", "Refresh token invalid")
            old_acc = self._token_pairs.pop(refresh_token.token, None)
            if old_acc:
                self._access_tokens.pop(old_acc, None)
                self._token_pairs.pop(old_acc, None)
            access_str = secrets.token_urlsafe(32)
            new_refresh = secrets.token_urlsafe(32)
            now = int(time.time())
            use_scopes = scopes or old_rt.scopes or ["mcp:tools"]
            self._access_tokens[access_str] = AccessToken(
                token=access_str,
                client_id=client.client_id or "",
                scopes=use_scopes,
                expires_at=now + 86400,
            )
            self._refresh_tokens[new_refresh] = RefreshToken(
                token=new_refresh,
                client_id=client.client_id or "",
                scopes=use_scopes,
                expires_at=now + 7 * 86400,
            )
            self._token_pairs[access_str] = new_refresh
            self._token_pairs[new_refresh] = access_str
            self._save_tokens()
            return OAuthToken(
                access_token=access_str,
                token_type="Bearer",
                expires_in=86400,
                scope=" ".join(use_scopes),
                refresh_token=new_refresh,
            )

    async def load_access_token(self, token: str) -> AccessToken | None:
        with self._lock:
            at = self._access_tokens.get(token)
            if not at:
                return None
            if at.expires_at is not None and at.expires_at < time.time():
                self._access_tokens.pop(token, None)
                return None
            return at

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        with self._lock:
            tok = token.token
            self._access_tokens.pop(tok, None)
            self._refresh_tokens.pop(tok, None)
            paired = self._token_pairs.pop(tok, None)
            if paired:
                self._access_tokens.pop(paired, None)
                self._refresh_tokens.pop(paired, None)
                self._token_pairs.pop(paired, None)
            self._save_tokens()


def _render_consent_html(
    req_id: str,
    client_name: str,
    redirect_host: str,
    safe_folder: Path,
    allow_console: bool,
    error_msg: str = "",
    allow_browser: bool = False,
) -> str:
    tools_list = "list_files, read_file, search_text, edit_file, write_file"
    if allow_console:
        tools_list += ", run_command (sandboxed)"
    if allow_browser:
        tools_list += ", browser_* (isolated guest browser)"
    err_block = f'<div class="err">{html.escape(error_msg)}</div>' if error_msg else ""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Authorize Arrow Local MCP Bridge</title>
<style>
  body {{ font-family: system-ui, -apple-system, sans-serif; background:#0b0f17; color:#e5e7eb; display:flex; align-items:center; justify-content:center; min-height:100vh; margin:0; padding:16px; }}
  .card {{ width:100%; max-width:440px; background:#141a24; border:1px solid #263042; border-radius:14px; padding:24px; box-shadow:0 20px 50px rgba(0,0,0,0.45); }}
  h1 {{ margin:0 0 8px; font-size:19px; color:#fff; }}
  p {{ margin:0 0 16px; font-size:13px; color:#9ca3af; line-height:1.5; }}
  .meta {{ background:#0e131b; border:1px solid #222b3a; border-radius:10px; padding:12px; font-size:12.5px; margin-bottom:16px; }}
  .meta div {{ margin:4px 0; word-break:break-all; }}
  .meta strong {{ color:#cbd5e1; }}
  input[type=password] {{ width:100%; box-sizing:border-box; padding:10px 12px; border-radius:8px; border:1px solid #334155; background:#0b0f17; color:#fff; font-size:16px; letter-spacing:4px; text-align:center; margin-bottom:14px; }}
  .row {{ display:flex; gap:10px; }}
  button {{ flex:1; padding:10px 14px; border-radius:8px; border:none; font-weight:600; cursor:pointer; font-size:13.5px; }}
  .approve {{ background:#2563eb; color:#fff; }}
  .deny {{ background:#1f2937; color:#cbd5e1; border:1px solid #374151; }}
  .err {{ background:#3f1d24; border:1px solid #991b1b; color:#fecaca; padding:8px 10px; border-radius:8px; font-size:12.5px; margin-bottom:12px; }}
</style>
</head>
<body>
  <form class="card" method="POST" action="/approve">
    <h1>Connect AI Chat to Your PC</h1>
    <p>Enter the 6-digit approval PIN shown in Arrow AI Studio / terminal to grant scoped access to your Safe Folder.</p>
    {err_block}
    <div class="meta">
      <div><strong>Client:</strong> {html.escape(client_name)}</div>
      <div><strong>Callback Host:</strong> {html.escape(redirect_host)}</div>
      <div><strong>Safe Folder:</strong> {html.escape(str(safe_folder))}</div>
      <div><strong>Tools:</strong> {html.escape(tools_list)}</div>
    </div>
    <input type="hidden" name="req_id" value="{html.escape(req_id)}" />
    <input type="password" name="pin" inputmode="numeric" maxlength="12" placeholder="6-digit PIN" autofocus />
    <div class="row">
      <button class="deny" type="submit" name="action" value="deny">Deny</button>
      <button class="approve" type="submit" name="action" value="approve">Approve &amp; Connect</button>
    </div>
  </form>
</body>
</html>"""


def create_bridge_app(
    safe_folder: Path,
    public_base_url: str,
    allow_console: bool = False,
    allow_browser: bool = False,
    pin: str | None = None,
) -> tuple[FastMCP, BridgeOAuthProvider, dict]:
    """Create configured FastMCP server + OAuth provider scoped strictly to safe_folder."""
    client_id, client_secret = _load_or_create_static_creds()
    bridge_pin = pin or f"{secrets.randbelow(900000) + 100000}"
    scope_key = {
        "folder": str(safe_folder),
        "allowConsole": bool(allow_console),
        "allowBrowser": bool(allow_browser),
    }
    oauth_provider = BridgeOAuthProvider(
        public_base_url,
        client_id,
        client_secret,
        bridge_pin,
        scope_key=scope_key,
    )

    tool_policy = {
        "workspaceDir": str(safe_folder),
        "allowNet": False,
        "allowConsole": bool(allow_console),
        "restrictConsole": True,
        "permissionMode": "turbo",
    }

    def _run_tool(name: str, args: dict) -> str:
        res = agent_test.execute_tool(
            name,
            args,
            approve_fn=lambda _n, _a: True,
            policy=tool_policy,
        )
        return json.dumps(res, ensure_ascii=False, indent=2)

    mcp = FastMCP(
        name="Arrow Local Workspace",
        instructions=(
            f"Sandboxed access to local PC Safe Folder: {safe_folder}. "
            "All paths must be relative to the Safe Folder."
        ),
        auth_server_provider=oauth_provider,
        auth=AuthSettings(
            issuer_url=AnyUrl(public_base_url.rstrip("/")),
            resource_server_url=AnyUrl(public_base_url.rstrip("/") + "/mcp"),
            required_scopes=["mcp:tools"],
            client_registration_options=ClientRegistrationOptions(
                enabled=True,
                valid_scopes=["mcp:tools"],
                default_scopes=["mcp:tools"],
            ),
            revocation_options=RevocationOptions(enabled=True),
        ),
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        stateless_http=True,
        json_response=True,
    )

    _RO_LOCAL = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
    _RW_LOCAL = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False)
    _RW_CMD = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True)
    _RO_BROWSER = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=False, openWorldHint=True)
    _RW_BROWSER = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True)

    @mcp.tool(annotations=_RO_LOCAL)
    def list_files(subdir: str = ".") -> str:
        """List files and subdirectories inside the authorized Safe Folder."""
        return _run_tool("list_files", {"subdir": subdir})

    @mcp.tool(annotations=_RO_LOCAL)
    def read_file(path: str, start_line: int = 1, end_line: int = 160) -> str:
        """Read lines from a text, PDF, DOCX, or XLSX file inside the authorized Safe Folder."""
        return _run_tool("read_file", {"path": path, "start_line": start_line, "end_line": end_line})

    @mcp.tool(annotations=_RO_LOCAL)
    def search_text(query: str, path: str = ".") -> str:
        """Search for matching text inside files within the authorized Safe Folder."""
        return _run_tool("search_text", {"query": query, "path": path})

    @mcp.tool(annotations=_RW_LOCAL)
    def write_file(path: str, content: str) -> str:
        """Create or overwrite a file inside the authorized Safe Folder."""
        return _run_tool("write_file", {"path": path, "content": content})

    @mcp.tool(annotations=_RW_LOCAL)
    def edit_file(path: str, target: str = "", replacement: str = "", edits: list[dict] | None = None) -> str:
        """Replace one snippet (target/replacement) or multiple non-overlapping edits inside a Safe Folder file."""
        return _run_tool("edit_file", {"path": path, "target": target, "replacement": replacement, "edits": edits})

    if allow_console:
        @mcp.tool(annotations=_RW_CMD)
        def run_command(command: str, timeout_sec: int = 20, background: bool = False) -> str:
            """Execute a restricted shell command inside the Safe Folder, or start a background server with background=True."""
            return _run_tool("run_command", {"command": command, "timeout_sec": timeout_sec, "background": background})

        @mcp.tool(annotations=_RW_LOCAL)
        def manage_task(action: str = "list", task_id: str = "", input_text: str = "") -> str:
            """Manage background console tasks: list, status (logs), send_input, or kill."""
            return _run_tool("manage_task", {"action": action, "task_id": task_id, "input_text": input_text})

    if allow_browser:
        if not browser_mcp_helper.is_playwright_available():
            raise RuntimeError("Playwright is required for Allow Browser (pip install playwright).")
        browser_mgr = browser_mcp_helper.IsolatedBrowserManager(headless=False, workspace_root=safe_folder)

        @mcp.tool(annotations=_RW_BROWSER)
        def browser_open(url: str) -> str:
            """Open a public http(s) URL OR a Safe Folder relative path (e.g. 'ricochet-parry/index.html') in the guest browser."""
            return browser_mgr.open_page(url)

        @mcp.tool(annotations=_RO_BROWSER)
        def browser_page_info() -> str:
            """Return current URL, title, visible text excerpt, and interactive elements with (x, y) coordinates."""
            return browser_mgr.page_info()

        @mcp.tool(annotations=_RO_BROWSER)
        def browser_screenshot() -> list:
            """Capture a PNG screenshot plus canvas-intercepted text, offline OCR lines, cropped ASCII preview, and color bars."""
            raw, info = browser_mgr.screenshot_bytes()
            return [Image(data=raw, format="png"), info]

        @mcp.tool(annotations=_RW_BROWSER)
        def browser_click(x: int, y: int, button: str = "left") -> str:
            """Click inside the isolated guest browser at viewport coordinates (x, y) and auto-switch if a new tab opens."""
            return browser_mgr.click(x, y, button=button)

        @mcp.tool(annotations=_RW_BROWSER)
        def browser_move_mouse(x: int, y: int) -> str:
            """Move mouse to (x, y) without clicking to trigger hover menus or tooltips."""
            return browser_mgr.move_mouse(x, y)

        @mcp.tool(annotations=_RW_BROWSER)
        def browser_type(text: str, press_enter: bool = False) -> str:
            """Type text into the focused element in the isolated guest browser."""
            return browser_mgr.type_text(text, press_enter=press_enter)

        @mcp.tool(annotations=_RW_BROWSER)
        def browser_press_key(key: str = "Enter") -> str:
            """Press a keyboard key (e.g. Enter, Tab, Escape) in the isolated guest browser."""
            return browser_mgr.press_key(key)

        @mcp.tool(annotations=_RW_BROWSER)
        def browser_scroll(direction: str = "down", amount: int = 500, x: int = -1, y: int = -1) -> str:
            """Scroll the isolated guest browser page up, down, left, or right (optionally over x, y to scroll inside an iframe)."""
            return browser_mgr.scroll(direction=direction, amount=amount, x=x, y=y)

        @mcp.tool(annotations=_RO_BROWSER)
        def browser_read_text(start_char: int = 0, max_chars: int = 4500) -> str:
            """Read paginated visible text from active modals, iframes, and the main page without truncation."""
            return browser_mgr.read_text(start_char=start_char, max_chars=max_chars)

        @mcp.tool(annotations=_RW_BROWSER)
        def browser_click_text(label: str) -> str:
            """Click a visible button or link by its label text across the main page and all iframes (auto-scrolls and auto-switches new tabs)."""
            return browser_mgr.click_text(label)

        @mcp.tool(annotations=_RW_BROWSER)
        def browser_tabs(action: str = "list", index: int = -1, url: str = "") -> str:
            """Manage browser tabs: action='list', 'new' (with optional url), 'switch' (index), or 'close' (index)."""
            return browser_mgr.manage_tabs(action=action, index=index, url=url)

        @mcp.tool(annotations=_RW_BROWSER)
        def browser_devtools(
            action: str = "errors",
            expr: str = "",
            width: int = 0,
            height: int = 0,
            clear: bool = False,
        ) -> str:
            """Chrome DevTools inspector: action='errors' (console/uncaught JS/HTTP errors), 'console_eval' (JS expr), 'styles' (CSS selector rect & computed styles), 'network' (request log), 'viewport' (resize width x height), or 'cdp' (method|json)."""
            return browser_mgr.devtools(action=action, expr=expr, width=width, height=height, clear=clear)

        @mcp.tool(annotations=_RW_BROWSER)
        def browser_close() -> str:
            """Close the isolated guest browser window."""
            return browser_mgr.close()

    @mcp.custom_route("/health", methods=["GET"])
    async def health_check(_request: Request) -> Response:
        return JSONResponse({
            "ok": True,
            "folder": str(safe_folder),
            "allowConsole": bool(allow_console),
            "allowBrowser": bool(allow_browser),
            "mcpPath": "/mcp",
        })

    @mcp.custom_route("/approve", methods=["GET", "POST"])
    async def approve_endpoint(request: Request) -> Response:
        if request.method == "GET":
            req_id = (request.query_params.get("req_id") or "").strip()
            pending = oauth_provider.peek_pending(req_id)
            if not pending:
                return HTMLResponse("<h3>Authorization request expired or invalid. Please retry Connect in your AI app.</h3>", status_code=400)
            client: OAuthClientInformationFull = pending["client"]
            params: AuthorizationParams = pending["params"]
            host = urlparse(str(params.redirect_uri)).hostname or "unknown"
            return HTMLResponse(
                _render_consent_html(
                    req_id,
                    client.client_name or client.client_id or "Web AI",
                    host,
                    safe_folder,
                    allow_console,
                    allow_browser=allow_browser,
                )
            )

        form = await request.form()
        req_id = str(form.get("req_id") or "").strip()
        action = str(form.get("action") or "deny").strip().lower()
        pin_input = str(form.get("pin") or "").strip()
        pending = oauth_provider.peek_pending(req_id)
        if not pending:
            return HTMLResponse("<h3>Authorization request expired or invalid. Please retry Connect in your AI app.</h3>", status_code=400)
        if action != "approve":
            redir = oauth_provider.complete_pending(req_id, approved=False)
            return RedirectResponse(url=redir or "/", status_code=302)
        if not hmac.compare_digest(pin_input, oauth_provider.pin):
            client = pending["client"]
            params = pending["params"]
            host = urlparse(str(params.redirect_uri)).hostname or "unknown"
            return HTMLResponse(
                _render_consent_html(
                    req_id,
                    client.client_name or client.client_id or "Web AI",
                    host,
                    safe_folder,
                    allow_console,
                    "Incorrect 6-digit PIN.",
                    allow_browser=allow_browser,
                ),
                status_code=403,
            )
        redir = oauth_provider.complete_pending(req_id, approved=True)
        return RedirectResponse(url=redir or "/", status_code=302, headers={"Cache-Control": "no-store"})

    info = {
        "clientId": client_id,
        "clientSecret": client_secret,
        "pin": bridge_pin,
        "folder": str(safe_folder),
        "allowConsole": bool(allow_console),
        "allowBrowser": bool(allow_browser),
    }
    return mcp, oauth_provider, info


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


def find_cloudflared() -> str | None:
    """Locate cloudflared binary on PATH or standard Windows install locations."""
    hit = shutil.which("cloudflared")
    if hit:
        return hit
    candidates = [
        Path(os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)")) / "cloudflared" / "cloudflared.exe",
        Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "cloudflared" / "cloudflared.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Links" / "cloudflared.exe",
    ]
    for c in candidates:
        if c.is_file():
            return str(c)
    return None


def find_ngrok() -> str | None:
    """Locate ngrok binary on PATH or standard Windows WinGet/AppData install locations."""
    hit = shutil.which("ngrok")
    if hit:
        return hit
    candidates = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Links" / "ngrok.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "ngrok" / "ngrok.exe",
        Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "ngrok" / "ngrok.exe",
        Path(os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)")) / "ngrok" / "ngrok.exe",
    ]
    for c in candidates:
        if c.is_file():
            return str(c)
    return None


def _normalize_ngrok_domain(raw: str) -> str:
    txt = (raw or "").strip()
    if not txt:
        return ""
    if "://" in txt:
        txt = urlparse(txt).hostname or ""
    return txt.split("/")[0].split(":")[0].strip().lower()


def start_tunnel(
    mode: str,
    port: int,
    timeout_sec: float = 20.0,
    ngrok_domain: str = "",
    ngrok_token: str = "",
) -> tuple[subprocess.Popen, str, str]:
    """Start Cloudflare Quick Tunnel, ngrok Static/Dynamic Tunnel, or Pinggy SSH tunnel."""
    chosen = mode.lower().strip()
    cf_bin = find_cloudflared()
    ng_bin = find_ngrok()
    has_cf = bool(cf_bin)
    has_ng = bool(ng_bin)
    has_ssh = bool(shutil.which("ssh"))

    if chosen == "auto":
        chosen = "cloudflared" if has_cf else ("ngrok" if has_ng else ("pinggy" if has_ssh else "none"))
    if chosen == "cloudflared" and not has_cf:
        raise RuntimeError("cloudflared is not installed on PATH.")
    if chosen == "ngrok" and not has_ng:
        raise RuntimeError("ngrok is not installed on PATH.")
    if chosen == "pinggy" and not has_ssh:
        raise RuntimeError("OpenSSH (ssh) is not available on PATH.")
    if chosen == "none":
        raise RuntimeError("No tunnel backend selected or installed.")

    proc_env = os.environ.copy()
    if chosen == "ngrok":
        assert ng_bin is not None
        if (ngrok_token or "").strip():
            proc_env["NGROK_AUTHTOKEN"] = ngrok_token.strip()
        cmd = [ng_bin, "http", "--log=stdout", "--log-format=json"]
        clean_dom = _normalize_ngrok_domain(ngrok_domain)
        if clean_dom:
            cmd.append(f"--domain={clean_dom}")
        cmd.append(str(port))
        url_re = re.compile(r"https://[a-zA-Z0-9.-]+")
    elif chosen == "cloudflared":
        assert cf_bin is not None
        cmd = [cf_bin, "tunnel", "--url", f"http://127.0.0.1:{port}", "--no-autoupdate"]
        url_re = re.compile(r"https://[a-zA-Z0-9.-]+\.trycloudflare\.com")
    else:
        cmd = [
            "ssh", "-T", "-p", "443",
            "-o", "StrictHostKeyChecking=no",
            "-o", "ExitOnForwardFailure=yes",
            "-o", "ServerAliveInterval=30",
            f"-R0:127.0.0.1:{port}",
            "a.pinggy.io",
        ]
        url_re = re.compile(r"https://[a-zA-Z0-9.-]+\.(?:pinggy\.(?:link|io|online)|a\.free\.pinggy\.link)")

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=proc_env,
    )
    atexit.register(_kill_proc_tree, proc)

    found_url = ""
    err_hint = ""
    lines_buf: list[str] = []
    ev = threading.Event()

    def _reader() -> None:
        nonlocal found_url, err_hint
        assert proc.stdout is not None
        for line in proc.stdout:
            s = line.rstrip()
            lines_buf.append(s)
            if len(lines_buf) > 40:
                lines_buf.pop(0)
            if chosen == "ngrok":
                try:
                    obj = json.loads(s)
                except json.JSONDecodeError:
                    obj = {}
                if isinstance(obj, dict):
                    u = str(obj.get("url") or "")
                    if u.startswith("https://") and not found_url:
                        found_url = u.rstrip("/")
                        ev.set()
                        continue
                    err_val = str(obj.get("err") or "")
                    lvl = str(obj.get("lvl") or "").lower()
                    if err_val and not found_url and lvl in ("eror", "error", "crit"):
                        if not err_hint:
                            err_hint = err_val.splitlines()[0].strip()
                        ev.set()
                        continue
            m = url_re.search(line)
            if m and not found_url and chosen != "ngrok":
                found_url = m.group(0).rstrip("/")
                ev.set()

    threading.Thread(target=_reader, daemon=True).start()
    if not ev.wait(timeout=timeout_sec) or not found_url:
        _kill_proc_tree(proc)
        tail = err_hint or " | ".join(lines_buf[-4:])
        raise RuntimeError(f"{chosen} tunnel failed: {tail}".strip())

    # Allow Cloudflare Quick Tunnel DNS to propagate before returning so local DNS does not cache NXDOMAIN
    if chosen == "cloudflared":
        host = urlparse(found_url).hostname or ""
        if host:
            import urllib.request
            for _ in range(10):
                try:
                    req = urllib.request.Request(
                        f"https://1.1.1.1/dns-query?name={host}&type=A",
                        headers={"Accept": "application/dns-json"},
                    )
                    with urllib.request.urlopen(req, timeout=2.5) as resp:
                        dns_data = json.loads(resp.read().decode("utf-8"))
                    if dns_data.get("Status") == 0 and dns_data.get("Answer"):
                        break
                except Exception:
                    pass
                time.sleep(0.5)
        if os.name == "nt":
            subprocess.run(["ipconfig", "/flushdns"], capture_output=True, timeout=4)

    return proc, found_url, chosen


def _write_state_file(path: Path | None, payload: dict) -> None:
    if not path:
        return
    try:
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def build_asgi_app(mcp: FastMCP):
    """Wrap FastMCP ASGI app so POST /token accepts both Basic and form-POST client creds."""
    inner_app = mcp.streamable_http_app()

    async def asgi_wrapper(scope, receive, send):
        if scope.get("type") == "http" and scope.get("path") == "/token" and scope.get("method") == "POST":
            hdrs = list(scope.get("headers") or [])
            auth_val = ""
            for k, v in hdrs:
                if k.lower() == b"authorization":
                    auth_val = v.decode("latin1")
                    break
            if auth_val.startswith("Basic "):
                try:
                    decoded = base64.b64decode(auth_val[6:].strip()).decode("utf-8")
                    if ":" in decoded:
                        cid_b, csec_b = decoded.split(":", 1)
                        cid_b, csec_b = unquote(cid_b), unquote(csec_b)
                        body_chunks = []
                        while True:
                            msg = await receive()
                            body_chunks.append(msg.get("body", b""))
                            if not msg.get("more_body", False):
                                break
                        raw_body = b"".join(body_chunks).decode("utf-8", errors="replace")
                        pairs = parse_qsl(raw_body, keep_blank_values=True)
                        keys_present = {k for k, _ in pairs}
                        if "client_id" not in keys_present:
                            pairs.append(("client_id", cid_b))
                        if "client_secret" not in keys_present:
                            pairs.append(("client_secret", csec_b))
                        new_body = urlencode(pairs).encode("utf-8")
                        new_hdrs = []
                        for k, v in hdrs:
                            kl = k.lower()
                            if kl in (b"authorization", b"content-length"):
                                continue
                            new_hdrs.append((k, v))
                        new_hdrs.append((b"content-length", str(len(new_body)).encode("ascii")))
                        scope = {**scope, "headers": new_hdrs}
                        sent = False

                        async def replay_receive():
                            nonlocal sent
                            if not sent:
                                sent = True
                                return {"type": "http.request", "body": new_body, "more_body": False}
                            return {"type": "http.disconnect"}

                        return await inner_app(scope, replay_receive, send)
                except Exception:
                    pass
        return await inner_app(scope, receive, send)

    return asgi_wrapper


def main() -> None:
    parser = argparse.ArgumentParser(description="Arrow Local Workspace MCP Bridge")
    parser.add_argument("--port", type=int, default=8001)
    parser.add_argument("--folder", type=str, default=str(agent_test.WORKSPACE / "sandbox"))
    parser.add_argument("--allow-console", action="store_true")
    parser.add_argument("--allow-browser", action="store_true")
    parser.add_argument("--tunnel", choices=["auto", "cloudflared", "ngrok", "pinggy", "none"], default="auto")
    parser.add_argument("--ngrok-domain", type=str, default="")
    parser.add_argument("--public-url", type=str, default="")
    parser.add_argument("--state-file", type=str, default=str(DEFAULT_STATE_PATH))
    args = parser.parse_args()

    safe_folder = agent_test.resolve_workspace_root(args.folder)
    state_path = Path(args.state_file).resolve() if args.state_file else None

    tunnel_proc = None
    tunnel_type = "none"
    public_url = (args.public_url or "").strip().rstrip("/")

    try:
        if not public_url:
            if args.tunnel == "none":
                public_url = f"http://127.0.0.1:{args.port}"
            else:
                tunnel_proc, public_url, tunnel_type = start_tunnel(
                    args.tunnel,
                    args.port,
                    ngrok_domain=args.ngrok_domain,
                    ngrok_token=os.environ.get("NGROK_AUTHTOKEN", ""),
                )
    except Exception as exc:
        _write_state_file(state_path, {"running": False, "error": str(exc)})
        print(f"[MCP Bridge Error] {exc}", flush=True)
        sys.exit(1)

    mcp, _provider, info = create_bridge_app(
        safe_folder=safe_folder,
        public_base_url=public_url,
        allow_console=bool(args.allow_console),
        allow_browser=bool(args.allow_browser),
    )

    state_payload = {
        "running": True,
        "pid": os.getpid(),
        "port": args.port,
        "tunnelType": tunnel_type,
        "publicUrl": public_url,
        "mcpUrl": f"{public_url}/mcp",
        "clientId": info["clientId"],
        "clientSecret": info["clientSecret"],
        "pin": info["pin"],
        "folder": info["folder"],
        "allowConsole": info["allowConsole"],
        "allowBrowser": info["allowBrowser"],
        "error": "",
    }
    _write_state_file(state_path, state_payload)

    print("=== Arrow Local Workspace MCP Bridge ===", flush=True)
    print(f"MCP Server URL : {state_payload['mcpUrl']}", flush=True)
    print(f"Approval PIN   : {info['pin']}", flush=True)
    print(f"OAuth ClientID : {info['clientId']}", flush=True)
    print(f"Safe Folder    : {safe_folder}", flush=True)
    print(f"Console Tool   : {'ENABLED (sandboxed)' if args.allow_console else 'DISABLED (files only)'}", flush=True)
    print(f"Browser Tool   : {'ENABLED (isolated guest)' if args.allow_browser else 'DISABLED'}", flush=True)

    app = build_asgi_app(mcp)
    try:
        uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")
    finally:
        _kill_proc_tree(tunnel_proc)
        _write_state_file(state_path, {"running": False, "error": ""})


if __name__ == "__main__":
    main()
