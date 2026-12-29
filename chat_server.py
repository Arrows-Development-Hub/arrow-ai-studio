import argparse
import atexit
import json
import logging
import os
from logging.handlers import RotatingFileHandler
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import requests
import agent_test
import web_mcp_app

atexit.register(web_mcp_app.stop_bridge)

_RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
_APP_DIR = agent_test.get_app_data_dir()
HTML_PATH = _RESOURCE_DIR / "chat.html"
DB_PATH = _APP_DIR / "arrow_studio.db"
ENV_PATH = _APP_DIR / ".env"
LOG_DIR = _APP_DIR / "logs"
LOG_FILE = LOG_DIR / "arrow_studio.log"
PORT = 8000
APP_VERSION = "1.0.13"
DB_LOCK = threading.Lock()
ENV_LOCK = threading.Lock()

PROVIDER_ENV_VARS = {
    "gemini": "GEMINI_API_KEYS",
    "groq": "GROQ_API_KEYS",
    "openrouter": "OPENROUTER_API_KEYS",
    "huggingface": "HUGGINGFACE_API_KEYS",
    "openai_custom": "OPENAI_CUSTOM_API_KEYS",
}


def _init_db() -> None:
    """Ensure the SQLite kv_store table exists for durable chat/board persistence."""
    with DB_LOCK:
        conn = sqlite3.connect(DB_PATH, timeout=10)
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS kv_store ("
                "key TEXT PRIMARY KEY, "
                "value TEXT NOT NULL, "
                "updated_at REAL NOT NULL)"
            )
            conn.commit()
        finally:
            conn.close()


def _strip_secrets_from_state(data: dict) -> dict:
    """Return a copy of frontend state with raw API keys stripped before SQLite storage."""
    if not isinstance(data, dict):
        return {}
    clean = json.loads(json.dumps(data))
    clean["geminiKey"] = ""
    oai = clean.get("openaiConfigs")
    if isinstance(oai, dict):
        for cfg in oai.values():
            if isinstance(cfg, dict):
                cfg["apiKey"] = ""
    return clean


def storage_load() -> dict:
    """Load persisted Arrow AI Studio state from SQLite."""
    _init_db()
    with DB_LOCK:
        conn = sqlite3.connect(DB_PATH, timeout=10)
        try:
            row = conn.execute("SELECT value FROM kv_store WHERE key = ?", ("studio_state",)).fetchone()
        finally:
            conn.close()
    if not row:
        return {}
    try:
        parsed = json.loads(row[0])
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        LOG.warning("Failed to parse studio_state JSON from SQLite")
        return {}


def storage_save(data: dict) -> None:
    """Persist sanitized Arrow AI Studio state into SQLite."""
    _init_db()
    clean = _strip_secrets_from_state(data)
    raw = json.dumps(clean, ensure_ascii=False)
    now = time.time()
    with DB_LOCK:
        conn = sqlite3.connect(DB_PATH, timeout=10)
        try:
            conn.execute(
                "INSERT INTO kv_store (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                ("studio_state", raw, now),
            )
            conn.commit()
        finally:
            conn.close()


def _read_env_lines() -> list[str]:
    if not ENV_PATH.exists():
        return []
    return ENV_PATH.read_text(encoding="utf-8").splitlines()


def _read_env_map() -> dict[str, str]:
    out: dict[str, str] = {}
    for line in _read_env_lines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and ((v[0] == v[-1] == '"') or (v[0] == v[-1] == "'")):
            v = v[1:-1]
        out[k] = v
    return out


def _mask_key(k: str) -> str:
    if len(k) <= 12:
        return k[:3] + "••••" + k[-2:]
    return k[:6] + "••••" + k[-4:]


def _dedupe_keys(items: list[str]) -> list[str]:
    seen = set()
    out = []
    for raw in items:
        for part in str(raw or "").replace(",", "\n").splitlines():
            k = part.strip()
            if k and k not in seen:
                seen.add(k)
                out.append(k)
    return out


def _get_env_keys(provider: str) -> list[str]:
    env_var = PROVIDER_ENV_VARS.get(provider)
    if not env_var:
        return []
    with ENV_LOCK:
        env = _read_env_map()
    raw = env.get(env_var, "")
    if provider == "gemini" and not raw:
        raw = env.get("GEMINI_API_KEY", "")
    return _dedupe_keys([raw]) if raw else []


def _write_env_keys(updates: dict[str, list[str]]) -> None:
    """Atomically update provider API key vars in .env while preserving unrelated lines."""
    with ENV_LOCK:
        lines = _read_env_lines()
        pending = {PROVIDER_ENV_VARS[p]: ",".join(_dedupe_keys(ks)) for p, ks in updates.items() if p in PROVIDER_ENV_VARS}
        new_lines = []
        written = set()
        for line in lines:
            s = line.strip()
            if s and not s.startswith("#") and "=" in s:
                k = s.split("=", 1)[0].strip()
                if k in pending:
                    if pending[k]:
                        new_lines.append(f"{k}={pending[k]}")
                    written.add(k)
                    continue
            new_lines.append(line)
        for k, v in pending.items():
            if k not in written and v:
                new_lines.append(f"{k}={v}")
        tmp = ENV_PATH.with_suffix(".env.tmp")
        tmp.write_text("\n".join(new_lines) + ("\n" if new_lines else ""), encoding="utf-8")
        tmp.replace(ENV_PATH)


def get_env_keys_status() -> dict:
    """Return masked key metadata for all providers stored in .env (never raw keys)."""
    keys_meta = {}
    counts = {}
    for p in PROVIDER_ENV_VARS:
        ks = _get_env_keys(p)
        counts[p] = len(ks)
        keys_meta[p] = [{"index": i, "mask": _mask_key(k)} for i, k in enumerate(ks)]
    return {"ok": True, "envFile": str(ENV_PATH.name), "counts": counts, "keys": keys_meta}


def _resolve_provider_keys(provider: str, body: dict) -> list[str]:
    """Use keys sent in request if present, otherwise fall back to keys saved in .env."""
    req_keys = _parse_api_keys(body)
    return req_keys if req_keys else _get_env_keys(provider)


def _setup_logger() -> logging.Logger:
    """Configure a persistent rotating log file so errors survive terminal restarts."""
    logger = logging.getLogger("arrow_ai_studio")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        fh = RotatingFileHandler(LOG_FILE, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
        logger.addHandler(fh)
    except Exception:
        pass
    logger.propagate = False
    return logger


LOG = _setup_logger()
AGENT_SESSIONS = {}
AGENT_LOCK = threading.Lock()
BG_TASKS = {}
BG_TASKS_LOCK = threading.Lock()
_RETRY_TIME_RE = re.compile(r"try again in\s+([0-9]+(?:\.[0-9]+)?)\s*(ms|s|m)\b", re.IGNORECASE)

OPENAI_COMPAT_URLS = {
    "huggingface": "https://router.huggingface.co/v1",
    "groq": "https://api.groq.com/openai/v1",
    "openrouter": "https://openrouter.ai/api/v1",
}


class ApiHttpError(RuntimeError):
    """HTTP error carrying status code and optional retry delay for key rotation and backoff."""

    def __init__(self, status_code: int | None, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after


def _extract_error(resp: requests.Response) -> str:
    """Extract a readable error message from an API error response."""
    try:
        data = resp.json()
    except Exception:
        return resp.text or f"HTTP {resp.status_code}"
    err = data.get("error")
    if isinstance(err, dict):
        msg = err.get("message") or str(err)
        meta = err.get("metadata")
        if isinstance(meta, dict):
            raw = meta.get("raw")
            prov = meta.get("provider_name")
            extra = f"{prov + ': ' if prov else ''}{raw}" if raw else ""
            if extra and extra not in msg:
                return f"{msg} ({extra[:300]})"
        return msg
    return str(err or data or f"HTTP {resp.status_code}")


def _parse_api_keys(body: dict) -> list[str]:
    """Parse one or more deduplicated API keys from apiKeys list or apiKey text."""
    raw_items = []
    if isinstance(body.get("apiKeys"), list):
        raw_items.extend(str(x) for x in body["apiKeys"])
    raw_single = str(body.get("apiKey") or "")
    if raw_single:
        raw_items.extend(raw_single.replace(",", "\n").splitlines())
    seen = set()
    keys = []
    for item in raw_items:
        k = item.strip()
        if k and k not in seen:
            seen.add(k)
            keys.append(k)
    return keys


def _is_rotatable_error(status_code: int | None, err_msg: str) -> bool:
    """Return True when trying another API key may succeed (quota, auth, billing, or upstream 5xx)."""
    if status_code in (401, 402, 403, 429, 500, 502, 503, 504):
        return True
    lower = err_msg.lower()
    markers = (
        "quota",
        "rate limit",
        "rate-limit",
        "rate_limit",
        "exceeded",
        "resource_exhausted",
        "too many requests",
        "credit",
        "billing",
        "insufficient",
        "unauthorized",
        "invalid api key",
        "api key not valid",
        "api_key_invalid",
        "permission",
        "limit: 0",
    )
    return any(m in lower for m in markers)


def _parse_retry_after(resp: requests.Response | None, err_msg: str) -> float | None:
    """Extract wait duration in seconds from Retry-After header or provider message."""
    if resp is not None:
        raw_header = (resp.headers.get("Retry-After") or "").strip()
        if raw_header:
            try:
                return max(0.2, float(raw_header))
            except ValueError:
                pass
    match = _RETRY_TIME_RE.search(err_msg or "")
    if not match:
        return None
    val = float(match.group(1))
    unit = match.group(2).lower()
    if unit == "ms":
        return max(0.2, val / 1000.0)
    if unit == "m":
        return val * 60.0
    return max(0.2, val)


def _classify_error(status_code: int | None, err_msg: str) -> tuple[str, int]:
    """Classify provider/network errors into semantic errorType and HTTP status code."""
    low = (err_msg or "").lower()
    if status_code == 429 or "rate limit" in low or "rate_limit" in low or "too many requests" in low:
        return "rate_limit", 429
    if status_code == 402 or any(k in low for k in ("quota", "resource_exhausted", "credit", "billing", "insufficient", "limit: 0")):
        return "quota", 429 if status_code == 429 else 402
    if status_code in (401, 403) or any(k in low for k in ("unauthorized", "invalid api key", "api key not valid", "api_key_invalid", "permission")):
        return "auth", status_code or 401
    if status_code == 408 or status_code == 504 or "timed out" in low or "timeout" in low:
        return "timeout", 504
    if status_code in (400, 404, 413, 422):
        return "bad_request", status_code
    if status_code and 500 <= status_code < 600:
        return "server", status_code
    if any(k in low for k in ("connection", "name resolution", "dns", "refused", "unreachable", "ssl")):
        return "network", 502
    return "error", status_code or 502


def _make_api_error(resp: requests.Response) -> ApiHttpError:
    """Build ApiHttpError from an HTTP response including parsed Retry-After hint."""
    msg = _extract_error(resp)
    return ApiHttpError(resp.status_code, msg, _parse_retry_after(resp, msg))


def _sanitize_incoming_messages(messages: list) -> list:
    """Defense-in-depth filter so failed, error, or stopped bot messages never enter model context."""
    clean = []
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        meta = str(m.get("meta") or "").lower()
        if meta in ("failed", "stopped") or m.get("isError") is True:
            continue
        role = m.get("role", "user")
        text = str(m.get("text") or "").strip()
        if role in ("bot", "assistant", "model") and (
            not text or text.startswith("**Error:**") or text.startswith("Error:") or text == "*Stopped by user.*"
        ):
            continue
        clean.append(m)
    return clean


def _run_with_key_rotation(keys: list[str], start_idx: int, fn, allow_empty: bool = False, always_rotate: bool = False):
    """Try fn(api_key) across keys with rotation and brief auto-backoff on transient 429/503."""
    if not keys:
        if allow_empty:
            return fn(""), 0, 0
        raise ValueError("Missing API key")

    total = len(keys)
    base = start_idx % total if isinstance(start_idx, int) else 0
    order = [(base + offset) % total for offset in range(total)]
    max_attempts = 3
    last_exc = None
    failures = []

    for attempt in range(max_attempts):
        failures = []
        min_wait = None
        all_transient = True
        for idx in order:
            try:
                return fn(keys[idx]), idx, total
            except (ApiHttpError, agent_test.AgentHttpError) as exc:
                last_exc = exc
                failures.append(f"Key #{idx + 1}: {exc}")
                status = exc.status_code
                retry_hint = getattr(exc, "retry_after", None) or _parse_retry_after(None, str(exc))
                if status in (429, 502, 503):
                    wait_s = retry_hint if retry_hint is not None else 2.5
                    min_wait = wait_s if min_wait is None else min(min_wait, wait_s)
                else:
                    all_transient = False
                if not always_rotate and not _is_rotatable_error(status, str(exc)):
                    raise exc
            except requests.RequestException as exc:
                last_exc = exc
                all_transient = False
                failures.append(f"Key #{idx + 1}: {exc}")
                if not always_rotate:
                    raise

        if all_transient and attempt + 1 < max_attempts and min_wait is not None and min_wait <= 12.0:
            time.sleep(min(min_wait + 0.35, 12.5))
            continue
        break

    msg = failures[0].split(": ", 1)[-1] if total == 1 else f"All {total} API keys failed. " + " | ".join(failures[-3:])
    if isinstance(last_exc, (ApiHttpError, agent_test.AgentHttpError)):
        raise ApiHttpError(
            last_exc.status_code,
            msg,
            getattr(last_exc, "retry_after", None) or _parse_retry_after(None, msg),
        )
    raise RuntimeError(msg)


def _resolve_openai_base(provider: str, body: dict) -> str:
    """Resolve the /v1 base URL for built-in or custom OpenAI-compatible providers."""
    if provider == "openai_custom":
        base = body.get("url", "").strip().rstrip("/")
        if not base:
            raise ValueError("Missing Custom OpenAI Base URL (e.g. https://api.openai.com/v1)")
        return base
    return OPENAI_COMPAT_URLS[provider]


def call_kaggle(body: dict) -> str:
    """Forward prompt to the Kaggle Flask/Ollama endpoint."""
    base_url = body.get("url", "").strip().rstrip("/")
    if not base_url:
        raise ValueError("Missing Kaggle/Pinggy URL")
    r = requests.post(
        f"{base_url}/ask",
        json={"model": body["model"], "prompt": body["prompt"]},
        timeout=180,
    )
    if not r.ok:
        raise _make_api_error(r)
    return r.json().get("response", "")


def _build_single_turn_text(system_prompt: str, messages: list) -> str:
    """Flatten system instruction and conversation history into one single-turn prompt."""
    parts = []
    if system_prompt:
        parts.append("System Instruction: " + system_prompt)
    if len(messages) > 1:
        history = "\n".join(
            f"{i + 1}. {'User' if m.get('role') != 'bot' else 'Assistant'}: {m.get('text', '')}"
            for i, m in enumerate(messages[:-1])
        )
        parts.append("--- Conversation History ---\n" + history)
    latest = messages[-1].get("text", "") if messages else ""
    parts.append(latest if len(parts) == 0 else "--- New Question ---\nUser: " + latest)
    return "\n\n".join(parts)


def _extract_interaction_text(data: dict) -> str:
    """Extract text blocks from an Interactions API response payload."""
    texts = []
    for step in data.get("steps") or []:
        if step.get("type") == "model_output":
            for item in step.get("content") or []:
                if item.get("type") == "text" and item.get("text"):
                    texts.append(item["text"])
    for item in data.get("outputs") or []:
        if item.get("type") == "text" and item.get("text"):
            texts.append(item["text"])
    return "\n".join(texts).strip()


def _call_gemini_interactions(api_key: str, model: str, system_prompt: str, messages: list) -> str:
    """Call Gemini Interactions API (for agent/preview models that require v1beta/interactions)."""
    prompt_text = _build_single_turn_text(system_prompt, messages)
    is_agent = model.startswith(("antigravity-", "deep-research-"))
    payload = {"input": prompt_text}
    payload["agent" if is_agent else "model"] = model
    if model.startswith("antigravity-"):
        payload["environment"] = {"type": "remote"}
        payload["agent_config"] = {"type": "antigravity"}
    if system_prompt:
        payload["system_instruction"] = system_prompt

    headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
    base = "https://generativelanguage.googleapis.com/v1beta/interactions"
    r = requests.post(base, headers=headers, json=payload, timeout=120)
    if not r.ok:
        err_msg = _extract_error(r)
        if "background" in err_msg.lower():
            payload["background"] = True
            r = requests.post(base, headers=headers, json=payload, timeout=120)
            if not r.ok:
                raise _make_api_error(r)
        else:
            raise ApiHttpError(r.status_code, err_msg)
    data = r.json()

    deadline = time.time() + 120
    while data.get("status") in ("in_progress", "queued") and data.get("id") and time.time() < deadline:
        time.sleep(2)
        poll = requests.get(f"{base}/{data['id']}", headers=headers, timeout=30)
        if not poll.ok:
            raise _make_api_error(poll)
        data = poll.json()

    if data.get("status") == "failed":
        err = data.get("error") or {}
        raise RuntimeError(err.get("message") or str(err) or "Interaction failed")

    reply = _extract_interaction_text(data)
    return reply or f"(status: {data.get('status', 'unknown')})"


def _call_gemini_once(api_key: str, model: str, system_prompt: str, messages: list) -> str:
    """Send one Gemini chat request using a single API key."""
    contents = []
    for msg in messages:
        role = "model" if msg.get("role") == "bot" else "user"
        text = msg.get("text", "")
        if contents and contents[-1]["role"] == role:
            contents[-1]["parts"][0]["text"] += "\n" + text
        else:
            contents.append({"role": role, "parts": [{"text": text}]})

    payload = {"contents": contents}
    if system_prompt:
        payload["systemInstruction"] = {"parts": [{"text": system_prompt}]}

    headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    r = requests.post(endpoint, headers=headers, json=payload, timeout=120)
    if not r.ok:
        err_msg = _extract_error(r)
        lower_err = err_msg.lower()
        if "interactions api" in lower_err:
            return _call_gemini_interactions(api_key, model, system_prompt, messages)
        if "multiturn" in lower_err or "developer instruction" in lower_err or "system instruction" in lower_err:
            flat_text = _build_single_turn_text(system_prompt, messages)
            r = requests.post(
                endpoint,
                headers=headers,
                json={"contents": [{"parts": [{"text": flat_text}]}]},
                timeout=120,
            )
            if not r.ok:
                retry_err = _extract_error(r)
                if "interactions api" in retry_err.lower():
                    return _call_gemini_interactions(api_key, model, system_prompt, messages)
                raise ApiHttpError(r.status_code, retry_err)
        else:
            raise ApiHttpError(r.status_code, err_msg)

    data = r.json()
    candidates = data.get("candidates") or []
    parts = (candidates[0].get("content", {}).get("parts") or []) if candidates else []
    visible = [p.get("text", "") for p in parts if p.get("text") and not p.get("thought")]
    return "".join(visible if visible else [p.get("text", "") for p in parts])


def call_gemini(body: dict) -> tuple[str, int, int]:
    """Forward chat payload to Google Gemini REST API with multi-key rotation and fallbacks."""
    keys = _resolve_provider_keys("gemini", body)
    if not keys:
        raise ValueError("Missing Gemini API key")
    model = body.get("model", "").strip() or "gemini-3.5-flash-lite"
    messages = _sanitize_incoming_messages(body.get("messages", []))
    system_prompt = body.get("systemPrompt", "").strip()
    start_idx = int(body.get("preferredKeyIndex") or 0)
    return _run_with_key_rotation(
        keys,
        start_idx,
        lambda key: _call_gemini_once(key, model, system_prompt, messages),
    )


def call_openai_compat(provider: str, body: dict) -> tuple[str, int, int]:
    """Forward chat payload to any OpenAI-compatible provider with multi-key rotation."""
    base_url = _resolve_openai_base(provider, body)
    keys = _resolve_provider_keys(provider, body)
    model = body.get("model", "").strip()
    if provider != "openai_custom" and not keys:
        raise ValueError(f"Missing {provider} API key")
    if not model:
        raise ValueError("Missing model ID")

    messages = []
    system_prompt = body.get("systemPrompt", "").strip()
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    for msg in _sanitize_incoming_messages(body.get("messages", [])):
        role = "assistant" if msg.get("role") == "bot" else "user"
        messages.append({"role": role, "content": msg.get("text", "")})

    def _send_once(api_key: str) -> str:
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        r = requests.post(
            f"{base_url}/chat/completions",
            headers=headers,
            json={"model": model, "messages": messages, "stream": False},
            timeout=120,
        )
        if not r.ok:
            err_msg = _extract_error(r)
            low = err_msg.lower()
            if system_prompt and ("developer instruction" in low or "system instruction" in low or "system role" in low):
                folded = [{"role": m["role"], "content": m["content"]} for m in messages if m["role"] != "system"]
                if folded and folded[0]["role"] == "user":
                    folded[0]["content"] = f"System Instruction: {system_prompt}\n\n{folded[0]['content']}"
                else:
                    folded.insert(0, {"role": "user", "content": f"System Instruction: {system_prompt}"})
                r = requests.post(
                    f"{base_url}/chat/completions",
                    headers=headers,
                    json={"model": model, "messages": folded, "stream": False},
                    timeout=120,
                )
                if not r.ok:
                    raise _make_api_error(r)
            else:
                raise ApiHttpError(r.status_code, err_msg)
        choices = r.json().get("choices") or []
        if not choices:
            return ""
        msg_obj = choices[0].get("message") or {}
        return msg_obj.get("content") or msg_obj.get("reasoning") or ""

    start_idx = int(body.get("preferredKeyIndex") or 0)
    return _run_with_key_rotation(
        keys,
        start_idx,
        _send_once,
        allow_empty=(provider == "openai_custom"),
    )


def list_kaggle_models(body: dict) -> dict:
    """Fetch available models and status from the Kaggle Flask/Ollama endpoint."""
    base_url = body.get("url", "").strip().rstrip("/")
    if not base_url:
        raise ValueError("Missing Kaggle/Pinggy URL")
    r = requests.get(f"{base_url}/", timeout=20)
    if not r.ok:
        raise _make_api_error(r)
    data = r.json()
    models = [{"id": m, "label": m.split("/")[-1]} for m in data.get("models", [])]
    return {"status": data.get("status", "Connected"), "models": models}


def list_gemini_models(body: dict) -> dict:
    """Fetch live generateContent-capable models from Google Gemini REST API."""
    keys = _resolve_provider_keys("gemini", body)
    if not keys:
        raise ValueError("Missing Gemini API key")

    def _fetch(api_key: str) -> dict:
        r = requests.get(
            "https://generativelanguage.googleapis.com/v1beta/models",
            headers={"x-goog-api-key": api_key},
            timeout=20,
        )
        if not r.ok:
            raise _make_api_error(r)
        return r.json()

    start_idx = int(body.get("preferredKeyIndex") or 0)
    data, used_idx, total = _run_with_key_rotation(keys, start_idx, _fetch, always_rotate=True)
    models = []
    for m in data.get("models", []):
        if "generateContent" in m.get("supportedGenerationMethods", []):
            mid = m.get("name", "").removeprefix("models/")
            label = m.get("displayName") or mid
            models.append({"id": mid, "label": f"{label} ({mid})"})
    return {"status": f"{len(models)} models loaded", "models": models, "usedKeyIndex": used_idx, "totalKeys": total}


def list_openai_compat_models(provider: str, body: dict) -> dict:
    """Fetch live model list from Groq, OpenRouter, Hugging Face, or a Custom OpenAI endpoint."""
    base_url = _resolve_openai_base(provider, body)
    keys = _resolve_provider_keys(provider, body)
    if provider == "groq" and not keys:
        raise ValueError("Missing Groq API key")

    def _fetch(api_key: str) -> dict:
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        r = requests.get(f"{base_url}/models", headers=headers, timeout=20)
        if not r.ok:
            raise _make_api_error(r)
        return r.json()

    start_idx = int(body.get("preferredKeyIndex") or 0)
    data, used_idx, total = _run_with_key_rotation(
        keys,
        start_idx,
        _fetch,
        allow_empty=(provider != "groq"),
        always_rotate=True,
    )

    models = [{"id": m["id"], "label": m["id"]} for m in data.get("data", []) if m.get("id")]
    if provider == "openrouter":
        models.sort(key=lambda m: (0 if ":free" in m["id"] else 1, m["id"]))
    return {"status": f"{len(models)} models loaded", "models": models, "usedKeyIndex": used_idx, "totalKeys": total}


def _normalize_tool_policy(raw_policy: dict | None) -> dict:
    """Normalize tool policy dict from frontend request payload."""
    pol = raw_policy if isinstance(raw_policy, dict) else {}
    ws_dir = str(pol.get("workspaceDir") or pol.get("workspace_dir") or "").strip()
    if ws_dir:
        agent_test.resolve_workspace_root(ws_dir)
    perm = str(pol.get("permissionMode") or pol.get("permission_mode") or "review").strip().lower()
    if perm not in ("review", "auto", "turbo"):
        perm = "review"
    return {
        "workspaceDir": ws_dir,
        "allowNet": bool(pol.get("allowNet", pol.get("allow_net", True))),
        "allowConsole": bool(pol.get("allowConsole", pol.get("allow_console", True))),
        "restrictConsole": bool(pol.get("restrictConsole", pol.get("restrict_console", True))),
        "permissionMode": perm,
        "allowPassTurn": bool(pol.get("allowPassTurn", pol.get("allow_pass_turn", False))),
        "allowLeaveSession": bool(pol.get("allowLeaveSession", pol.get("allow_leave_session", False))),
    }


def _agent_system_prompt(user_system: str, policy: dict | None = None) -> str:
    """Build concise system instruction reflecting enabled tools and active safe workspace."""
    pol = policy or {}
    decls = agent_test.active_tool_declarations(pol)
    decl_names = [d["name"] for d in decls]
    enabled_names = ", ".join(decl_names)
    ws_label = pol.get("workspaceDir") or str(agent_test.WORKSPACE)
    base = (
        f"You are a helpful AI assistant operating strictly inside the workspace folder: {ws_label}. "
        f"Available tools: {enabled_names or 'none'}. "
        "Inspect relevant files before claiming file contents or command output."
    )
    if "write_file" in decl_names and "run_command" in decl_names:
        base += (
            " You DO have real persistent files (write_file/edit_file) and real local Python/shell execution (run_command) "
            "on the user's PC—do NOT reply with disclaimers claiming you lack a runtime or cannot write/run code/experiments here. "
            "For ambitious AI/SI/ML research requests, build concrete testable Python prototype experiments in files, run them via run_command, and iterate on measured results."
        )
    if not pol.get("allowNet", True):
        base += " Internet/network tools are disabled by user policy."
    if not pol.get("allowConsole", True):
        base += " Console/command execution is disabled by user policy."
    return f"{base}\n\nAdditional user instruction: {user_system}" if user_system else base


def _agent_call_model(session: dict) -> dict:
    """Invoke the next model turn for either Gemini or OpenAI-compatible tool-calling providers."""
    provider = session["provider"]
    keys = session["keys"]
    start_idx = session["key_idx"]
    model = session["model"]
    sys_prompt = session["system_prompt"]
    policy = session.get("policy") or {}

    if provider == "gemini":
        data, used_idx, total = _run_with_key_rotation(
            keys,
            start_idx,
            lambda k: agent_test.call_gemini_step(k, model, session["messages"], sys_prompt, policy=policy),
        )
        session["key_idx"] = used_idx
        session["total_keys"] = total
        candidates = data.get("candidates") or []
        cand0 = candidates[0] if candidates else {}
        parts = (cand0.get("content") or {}).get("parts") or []
        session["messages"].append({"role": "model", "parts": parts})
        fn_calls = [p["functionCall"] for p in parts if "functionCall" in p]
        if not fn_calls:
            visible = [p.get("text", "") for p in parts if p.get("text") and not p.get("thought")]
            text = "\n".join(visible if visible else [p.get("text", "") for p in parts if p.get("text")]).strip()
            if not text:
                reason = cand0.get("finishReason")
                text = f"(Empty reply: {reason})" if reason and reason != "STOP" else "(Empty reply)"
            return {"done": True, "text": text}
        return {
            "done": False,
            "calls": [{"id": fc.get("id", ""), "name": fc.get("name", ""), "args": fc.get("args") or {}} for fc in fn_calls],
        }

    base_url = session["base_url"]
    tools = agent_test.openai_tools_schema(policy)

    def _call_oai(api_key: str) -> dict:
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        req_body = {"model": model, "messages": session["messages"], "stream": False}
        if tools:
            req_body["tools"] = tools
        r = requests.post(
            f"{base_url}/chat/completions",
            headers=headers,
            json=req_body,
            timeout=120,
        )
        if not r.ok:
            raise _make_api_error(r)
        return r.json()

    data, used_idx, total = _run_with_key_rotation(
        keys,
        start_idx,
        _call_oai,
        allow_empty=(provider == "openai_custom"),
    )
    session["key_idx"] = used_idx
    session["total_keys"] = total
    choices = data.get("choices") or []
    msg = choices[0]["message"] if choices else {}
    tool_calls = msg.get("tool_calls") or []
    clean_assistant = {"role": "assistant", "content": msg.get("content") or ""}
    if tool_calls:
        clean_assistant["tool_calls"] = tool_calls
    session["messages"].append(clean_assistant)
    if not tool_calls:
        return {"done": True, "text": msg.get("content") or msg.get("reasoning") or "(Empty reply)"}
    calls = []
    for tc in tool_calls:
        fn = tc.get("function") or {}
        try:
            args = json.loads(fn.get("arguments") or "{}")
        except Exception:
            args = {}
        calls.append({"id": tc.get("id", ""), "name": fn.get("name", ""), "args": args})
    return {"done": False, "calls": calls}


def _append_agent_tool_results(session: dict) -> None:
    """Append completed batch tool results back into conversation history in provider format."""
    results = session.pop("pending_results", [])
    if session["provider"] == "gemini":
        parts = []
        for item in results:
            resp_obj = {"name": item["name"], "response": item["result"]}
            if item.get("id"):
                resp_obj["id"] = item["id"]
            parts.append({"functionResponse": resp_obj})
        session["messages"].append({"role": "user", "parts": parts})
    else:
        for item in results:
            session["messages"].append({
                "role": "tool",
                "tool_call_id": item.get("id") or item["name"],
                "content": json.dumps(item["result"], ensure_ascii=False),
            })


def _advance_agent_session(session: dict, approval_decision: bool | None = None) -> dict:
    """Advance agent session until next approval checkpoint or final completion."""
    while True:
        if session.get("pending_approval"):
            if approval_decision is None:
                return {
                    "status": "needs_approval",
                    "sessionId": session["id"],
                    "pendingTool": session["pending_approval"],
                    "steps": session["trace"],
                }
            pending = session.pop("pending_approval")
            approved = bool(approval_decision)
            approval_decision = None
            result = agent_test.execute_tool(pending["name"], pending["args"], approve_fn=lambda _n, _a: approved, policy=session.get("policy"))
            session["trace"].append({"name": pending["name"], "args": pending["args"], "result": result, "approved": approved})
            session.setdefault("pending_results", []).append({"id": pending.get("id", ""), "name": pending["name"], "result": result})

        while session.get("pending_calls"):
            call = session["pending_calls"].pop(0)
            pol = session.get("policy") or {}
            if agent_test.should_require_approval(call["name"], call["args"], pol):
                session["pending_approval"] = call
                return {
                    "status": "needs_approval",
                    "sessionId": session["id"],
                    "pendingTool": call,
                    "steps": session["trace"],
                }
            was_mutating = call["name"] in agent_test.MUTATING_TOOLS
            result = agent_test.execute_tool(call["name"], call["args"], approve_fn=lambda _n, _a: True, policy=pol)
            step_entry = {"name": call["name"], "args": call["args"], "result": result}
            if was_mutating:
                step_entry["autoApproved"] = pol.get("permissionMode", "review")
            session["trace"].append(step_entry)
            if call["name"] in agent_test.BOARD_CONTROL_TOOLS and result.get("ok"):
                if call["name"] == "pass_turn" and any(
                    st.get("name") in ("write_file", "edit_file", "run_command") for st in session["trace"][:-1]
                ):
                    result = {
                        "error": "Blocked: you already edited files or ran commands this turn. Summarize your actual work instead of calling pass_turn."
                    }
                    session["trace"][-1]["result"] = result
                else:
                    sig = "silent" if call["name"] == "pass_turn" else "step_out"
                    reason = str(result.get("reason") or "").strip()
                    msg_text = (
                        f"*(Stayed silent: {reason})*" if sig == "silent"
                        else f"*(Left session: {reason})*"
                    ) if reason else (
                        "*(Stayed silent this round)*" if sig == "silent" else "*(Stepped out of discussion)*"
                    )
                    return {
                        "status": "done",
                        "boardSignal": sig,
                        "signalReason": reason,
                        "response": msg_text,
                        "steps": session["trace"],
                        "usedKeyIndex": session["key_idx"],
                        "totalKeys": session["total_keys"],
                    }
            session.setdefault("pending_results", []).append({"id": call.get("id", ""), "name": call["name"], "result": result})

        if session.get("pending_results"):
            _append_agent_tool_results(session)

        perm_mode = (session.get("policy") or {}).get("permissionMode", "review")
        max_steps = 15 if perm_mode == "turbo" else (10 if perm_mode == "auto" else 8)
        if session["step_count"] >= max_steps:
            return {
                "status": "done",
                "response": f"(Stopped: reached max {max_steps} tool steps)",
                "steps": session["trace"],
                "usedKeyIndex": session["key_idx"],
                "totalKeys": session["total_keys"],
            }

        session["step_count"] += 1
        outcome = _agent_call_model(session)
        if outcome["done"]:
            return {
                "status": "done",
                "response": outcome["text"],
                "steps": session["trace"],
                "usedKeyIndex": session["key_idx"],
                "totalKeys": session["total_keys"],
            }
        session["pending_calls"] = outcome["calls"]


def start_agent_session(body: dict) -> dict:
    """Create and run an Agent Mode session from a chat request payload."""
    provider = body.get("provider", "")
    if provider == "kaggle":
        raise ValueError("Agent Mode supports Gemini, Groq, OpenRouter, or Custom OpenAI tool-calling models.")
    keys = _resolve_provider_keys(provider, body)
    if provider != "openai_custom" and not keys:
        raise ValueError(f"Missing {provider} API key")
    model = (body.get("model") or "").strip() or ("gemini-3.5-flash-lite" if provider == "gemini" else "")
    if not model:
        raise ValueError("Missing model ID")

    policy = _normalize_tool_policy(body.get("toolPolicy"))
    sys_prompt = _agent_system_prompt((body.get("systemPrompt") or "").strip(), policy=policy)
    raw_msgs = _sanitize_incoming_messages(body.get("messages") or [])
    if provider == "gemini":
        msgs = []
        for m in raw_msgs:
            role = "model" if m.get("role") == "bot" else "user"
            text = m.get("text", "")
            if msgs and msgs[-1]["role"] == role:
                msgs[-1]["parts"][0]["text"] += "\n" + text
            else:
                msgs.append({"role": role, "parts": [{"text": text}]})
        base_url = ""
    else:
        base_url = _resolve_openai_base(provider, body)
        msgs = [{"role": "system", "content": sys_prompt}]
        for m in raw_msgs:
            msgs.append({"role": "assistant" if m.get("role") == "bot" else "user", "content": m.get("text", "")})

    sid = uuid.uuid4().hex
    session = {
        "id": sid,
        "provider": provider,
        "base_url": base_url,
        "model": model,
        "keys": keys,
        "key_idx": int(body.get("preferredKeyIndex") or 0),
        "total_keys": len(keys),
        "policy": policy,
        "system_prompt": sys_prompt,
        "messages": msgs,
        "trace": [],
        "pending_calls": [],
        "pending_results": [],
        "pending_approval": None,
        "step_count": 0,
    }
    with AGENT_LOCK:
        if len(AGENT_SESSIONS) > 40:
            oldest = next(iter(AGENT_SESSIONS))
            AGENT_SESSIONS.pop(oldest, None)
        AGENT_SESSIONS[sid] = session

    result = _advance_agent_session(session)
    if result["status"] == "done":
        with AGENT_LOCK:
            AGENT_SESSIONS.pop(sid, None)
    return result


def resume_agent_session(body: dict) -> dict:
    """Apply user approval decision to a paused Agent Mode session and continue."""
    sid = (body.get("sessionId") or "").strip()
    approved = bool(body.get("approved"))
    with AGENT_LOCK:
        session = AGENT_SESSIONS.get(sid)
    if not session:
        raise ValueError("Agent session expired or not found")
    result = _advance_agent_session(session, approval_decision=approved)
    if result["status"] == "done":
        with AGENT_LOCK:
            AGENT_SESSIONS.pop(sid, None)
    return result


def _pick_folder_windows(initial_dir: str = "") -> str:
    """Open a native folder picker dialog on Windows, Linux, or macOS."""
    init = (initial_dir or str(agent_test.WORKSPACE)).strip()
    try:
        if sys.platform == "win32":
            # Avoid [sys.executable, "-c"] when frozen (PyInstaller .exe does not accept -c).
            if not getattr(sys, "frozen", False):
                tk_script = (
                    "import sys, tkinter as tk; from tkinter import filedialog; "
                    "r = tk.Tk(); r.withdraw(); r.attributes('-topmost', True); "
                    "p = filedialog.askdirectory(initialdir=sys.argv[1], title='Select Safe Workspace / Sandbox Folder'); "
                    "r.destroy(); print(p or '')"
                )
                proc = subprocess.run([sys.executable, "-c", tk_script, init], capture_output=True, text=True, timeout=120)
                if proc.returncode == 0 and proc.stdout.strip():
                    return proc.stdout.strip()
            ps_script = (
                "Add-Type -AssemblyName System.Windows.Forms; "
                "$d = New-Object System.Windows.Forms.FolderBrowserDialog; "
                "$d.Description = 'Select Safe Workspace / Sandbox Folder'; "
                "$d.ShowNewFolderButton = $true; "
                f"$d.SelectedPath = '{init.replace(chr(39), chr(39)*2)}'; "
                "if ($d.ShowDialog() -eq 'OK') { Write-Output $d.SelectedPath }"
            )
            proc2 = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", ps_script], capture_output=True, text=True, timeout=120)
            return proc2.stdout.strip() if proc2.returncode == 0 else ""
        if sys.platform == "darwin":
            script = f'POSIX path of (choose folder with prompt "Select Safe Workspace / Sandbox Folder" default location POSIX file "{init.replace(chr(34), chr(92)+chr(34))}")'
            proc = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=120)
            return proc.stdout.strip() if proc.returncode == 0 else ""
        # Linux / BSD: zenity -> kdialog -> tkinter (when not frozen)
        for cmd in (
            ["zenity", "--file-selection", "--directory", f"--filename={init.rstrip('/')}/", "--title=Select Safe Workspace / Sandbox Folder"],
            ["kdialog", "--getexistingdirectory", init, "--title", "Select Safe Workspace / Sandbox Folder"],
        ):
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
                if proc.returncode == 0 and proc.stdout.strip():
                    return proc.stdout.strip()
            except FileNotFoundError:
                continue
        if not getattr(sys, "frozen", False):
            tk_script = (
                "import sys, tkinter as tk; from tkinter import filedialog; "
                "r = tk.Tk(); r.withdraw(); "
                "p = filedialog.askdirectory(initialdir=sys.argv[1], title='Select Safe Workspace / Sandbox Folder'); "
                "r.destroy(); print(p or '')"
            )
            proc = subprocess.run([sys.executable, "-c", tk_script, init], capture_output=True, text=True, timeout=120)
            if proc.returncode == 0:
                return proc.stdout.strip()
    except Exception:
        pass
    return ""


_SECRET_REDACT_RE = re.compile(r"\b(AIza[0-9A-Za-z\-_]{16,}|sk-[0-9A-Za-z\-_]{16,}|gsk_[0-9A-Za-z\-_]{16,}|hf_[0-9A-Za-z\-_]{16,})\b")


def _redact_secrets(text: str) -> str:
    """Mask API-key-like tokens before exposing logs in the UI."""
    return _SECRET_REDACT_RE.sub("[REDACTED_KEY]", text or "")


def read_recent_logs(max_lines: int = 150) -> str:
    """Return the most recent log lines with secrets redacted."""
    n = max(10, min(500, int(max_lines or 150)))
    if not LOG_FILE.exists():
        return "(No logs recorded yet.)"
    try:
        lines = LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
        return _redact_secrets("\n".join(lines[-n:]))
    except Exception as exc:
        return f"(Could not read log file: {exc})"


def _stream_gemini_sse(api_key: str, model: str, system_prompt: str, messages: list):
    """Yield (text_delta, finish_reason) chunks from Gemini streamGenerateContent SSE."""
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:streamGenerateContent?alt=sse"
    contents = []
    for msg in messages:
        role = "model" if msg.get("role") == "bot" else "user"
        text = str(msg.get("text") or "")
        if not text:
            continue
        if contents and contents[-1]["role"] == role:
            contents[-1]["parts"][0]["text"] += "\n" + text
        else:
            contents.append({"role": role, "parts": [{"text": text}]})
    if not contents:
        contents.append({"role": "user", "parts": [{"text": ""}]})
    payload = {"contents": contents}
    if system_prompt:
        payload["systemInstruction"] = {"parts": [{"text": system_prompt}]}
    headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
    with requests.post(url, headers=headers, json=payload, stream=True, timeout=(15, 180)) as r:
        if not r.ok:
            raise _make_api_error(r)
        r.encoding = "utf-8"
        for raw_bytes in r.iter_lines(decode_unicode=False):
            if not raw_bytes:
                continue
            raw = raw_bytes.decode("utf-8", errors="replace")
            if not raw.startswith("data:"):
                continue
            chunk_str = raw[5:].strip()
            if not chunk_str or chunk_str == "[DONE]":
                continue
            try:
                data = json.loads(chunk_str)
            except Exception:
                continue
            cands = data.get("candidates") or []
            if not cands:
                continue
            c0 = cands[0]
            parts = (c0.get("content") or {}).get("parts") or []
            visible = "".join(p.get("text", "") for p in parts if p.get("text") and not p.get("thought"))
            finish = c0.get("finishReason") or ""
            if visible or finish:
                yield visible, finish


def _stream_openai_sse(base_url: str, api_key: str, model: str, system_prompt: str, messages: list):
    """Yield (text_delta, finish_reason) chunks from OpenAI-compatible SSE stream."""
    req_msgs = []
    if system_prompt:
        req_msgs.append({"role": "system", "content": system_prompt})
    for msg in messages:
        role = "assistant" if msg.get("role") == "bot" else "user"
        req_msgs.append({"role": role, "content": str(msg.get("text") or "")})
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    payload = {"model": model, "messages": req_msgs, "stream": True}
    with requests.post(f"{base_url}/chat/completions", headers=headers, json=payload, stream=True, timeout=(15, 180)) as r:
        if not r.ok:
            raise _make_api_error(r)
        r.encoding = "utf-8"
        for raw_bytes in r.iter_lines(decode_unicode=False):
            if not raw_bytes:
                continue
            raw = raw_bytes.decode("utf-8", errors="replace")
            if not raw.startswith("data:"):
                continue
            chunk_str = raw[5:].strip()
            if not chunk_str or chunk_str == "[DONE]":
                break
            try:
                data = json.loads(chunk_str)
            except Exception:
                continue
            choices = data.get("choices") or []
            if not choices:
                continue
            c0 = choices[0]
            delta = (c0.get("delta") or {}).get("content") or ""
            finish = c0.get("finish_reason") or ""
            if delta or finish:
                yield delta, finish


def start_background_task(body: dict) -> dict:
    """Launch a chat/agent generation job in a background thread and report status by taskId."""
    provider = str(body.get("provider") or "gemini").strip()
    chat_id = body.get("chatId")
    task_id = uuid.uuid4().hex[:10]
    now = time.time()
    task = {
        "id": task_id,
        "chatId": chat_id,
        "provider": provider,
        "model": str(body.get("model") or "").strip(),
        "status": "running",
        "progress": "Started background task...",
        "result": "",
        "error": "",
        "createdAt": now,
        "updatedAt": now,
        "cancelled": False,
    }
    with BG_TASKS_LOCK:
        if len(BG_TASKS) > 60:
            oldest = next(iter(BG_TASKS))
            BG_TASKS.pop(oldest, None)
        BG_TASKS[task_id] = task

    def _worker() -> None:
        try:
            with BG_TASKS_LOCK:
                if task["cancelled"]:
                    task["status"] = "cancelled"
                    task["updatedAt"] = time.time()
                    return
                task["progress"] = f"Running on {provider} ({task['model'] or 'default'})..."
                task["updatedAt"] = time.time()
            if provider == "kaggle":
                reply = call_kaggle(body)
            elif provider == "gemini":
                reply, _, _ = call_gemini(body)
            elif provider in OPENAI_COMPAT_URLS or provider == "openai_custom":
                reply, _, _ = call_openai_compat(provider, body)
            else:
                raise ValueError(f"Unknown provider: {provider}")
            with BG_TASKS_LOCK:
                if task["cancelled"]:
                    task["status"] = "cancelled"
                else:
                    task["status"] = "done"
                    task["result"] = reply
                    task["progress"] = "Completed"
                task["updatedAt"] = time.time()
        except Exception as exc:
            LOG.warning("Background task %s failed: %s", task_id, exc)
            with BG_TASKS_LOCK:
                task["status"] = "failed"
                task["error"] = _redact_secrets(str(exc))
                task["progress"] = "Failed"
                task["updatedAt"] = time.time()

    threading.Thread(target=_worker, daemon=True).start()
    return {"ok": True, "taskId": task_id, "status": "running", "progress": task["progress"]}


def get_background_task(task_id: str) -> dict | None:
    with BG_TASKS_LOCK:
        t = BG_TASKS.get(task_id)
        if not t:
            return None
        return {k: v for k, v in t.items() if k != "cancelled"}


class ChatProxyHandler(BaseHTTPRequestHandler):
    """Serves chat.html locally and routes API requests across all supported AI providers."""

    def _send_json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            LOG.info("Client disconnected before receiving HTTP %s on %s", code, self.path)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length > 0 else b"{}"
        return json.loads(raw.decode("utf-8"))

    def _is_allowed_origin(self) -> bool:
        """Block cross-origin websites from hitting the local loopback proxy API."""
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            return True
        parsed = urlparse(origin)
        return parsed.scheme in ("http", "https") and parsed.hostname in ("127.0.0.1", "localhost")

    def _send_sse_event(self, payload: dict) -> None:
        line = f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")
        self.wfile.write(line)
        self.wfile.flush()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/favicon.ico":
            ico_path = _RESOURCE_DIR / "arrow_ai_studio.ico"
            if not ico_path.is_file():
                ico_path = _RESOURCE_DIR / "installer" / "arrow_ai_studio.ico"
            if ico_path.is_file():
                data = ico_path.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "image/x-icon")
                self.send_header("Cache-Control", "public, max-age=86400")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            self.send_response(204)
            self.end_headers()
            return
        if path.startswith("/proxy/") and not self._is_allowed_origin():
            self._send_json(403, {"ok": False, "error": "Blocked cross-origin request"})
            return
        if path == "/proxy/health":
            self._send_json(200, {"ok": True, "version": APP_VERSION, "dataDir": str(_APP_DIR)})
            return
        if path == "/proxy/storage/load":
            data = storage_load()
            self._send_json(200, {"ok": True, "hasData": bool(data), "state": data, "dbFile": DB_PATH.name})
            return
        if path == "/proxy/keys/status":
            self._send_json(200, get_env_keys_status())
            return
        if path == "/proxy/task/status":
            qs = parse_qs(parsed.query)
            tid = (qs.get("id") or [""])[0].strip()
            t = get_background_task(tid)
            if not t:
                self._send_json(404, {"ok": False, "error": "Task not found"})
                return
            self._send_json(200, {"ok": True, "task": t})
            return
        if path == "/proxy/logs":
            qs = parse_qs(parsed.query)
            try:
                lines_n = int((qs.get("lines") or ["150"])[0])
            except ValueError:
                lines_n = 150
            self._send_json(200, {"ok": True, "logFile": LOG_FILE.name, "content": read_recent_logs(lines_n)})
            return
        if path == "/llms.txt":
            llms_path = _RESOURCE_DIR / "llms.txt"
            if not llms_path.is_file():
                self.send_error(404)
                return
            raw = llms_path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if path != "/":
            self.send_error(404)
            return
        html = HTML_PATH.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(html)))
        self.end_headers()
        self.wfile.write(html)

    def do_POST(self) -> None:
        if self.path.startswith("/proxy/") and not self._is_allowed_origin():
            self._send_json(403, {"ok": False, "error": "Blocked cross-origin request"})
            return
        try:
            body = self._read_json()
            provider = body.get("provider", "kaggle")

            if self.path == "/proxy/ask/stream":
                system_prompt = (body.get("systemPrompt") or "").strip()
                clean_msgs = _sanitize_incoming_messages(body.get("messages") or [])
                model = (body.get("model") or "").strip() or ("gemini-3.5-flash-lite" if provider == "gemini" else "")
                start_idx = int(body.get("preferredKeyIndex") or 0)
                if provider == "kaggle":
                    reply = call_kaggle(body)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                    try:
                        self._send_sse_event({"type": "delta", "text": reply})
                        self._send_sse_event({"type": "done", "usedKeyIndex": 0, "totalKeys": 1, "finishReason": "STOP", "truncated": False})
                    except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                        LOG.info("SSE client disconnected (kaggle)")
                    return

                keys = _resolve_provider_keys(provider, body)
                if provider != "openai_custom" and not keys:
                    raise ValueError(f"Missing {provider} API key")
                if not model:
                    raise ValueError("Missing model ID")

                if not keys and provider == "openai_custom":
                    keys = [""]
                total = len(keys)
                base_idx = start_idx % total
                order = [(base_idx + offset) % total for offset in range(total)]
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                emitted = False
                last_err = None
                used_idx = base_idx
                finish_reason = ""
                try:
                    for idx in order:
                        used_idx = idx
                        key = keys[idx]
                        try:
                            if provider == "gemini":
                                gen = _stream_gemini_sse(key, model, system_prompt, clean_msgs)
                            else:
                                base_url = _resolve_openai_base(provider, body)
                                gen = _stream_openai_sse(base_url, key, model, system_prompt, clean_msgs)
                            for delta, fin in gen:
                                if delta:
                                    emitted = True
                                    self._send_sse_event({"type": "delta", "text": delta})
                                if fin:
                                    finish_reason = fin
                            last_err = None
                            break
                        except (ApiHttpError, agent_test.AgentHttpError) as exc:
                            last_err = exc
                            if emitted or not _is_rotatable_error(exc.status_code, str(exc)):
                                break
                        except requests.RequestException as exc:
                            last_err = exc
                            break
                    if last_err is not None:
                        err_msg = str(last_err)
                        status_code = getattr(last_err, "status_code", None)
                        err_type, http_code = _classify_error(status_code, err_msg)
                        LOG.warning("Stream error on %s (%s): %s", provider, http_code, err_msg)
                        self._send_sse_event({"type": "error", "error": err_msg, "errorType": err_type, "statusCode": http_code})
                    else:
                        truncated = str(finish_reason).upper() in ("MAX_TOKENS", "LENGTH")
                        self._send_sse_event({
                            "type": "done",
                            "usedKeyIndex": used_idx,
                            "totalKeys": 0 if keys == [""] else total,
                            "finishReason": finish_reason,
                            "truncated": truncated,
                        })
                except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                    LOG.info("SSE client disconnected mid-stream (%s)", provider)
                return

            if self.path == "/proxy/status":
                if provider == "kaggle":
                    result = list_kaggle_models(body)
                elif provider == "gemini":
                    result = list_gemini_models(body)
                elif provider in OPENAI_COMPAT_URLS or provider == "openai_custom":
                    result = list_openai_compat_models(provider, body)
                else:
                    self._send_json(400, {"ok": False, "error": f"Unknown provider: {provider}"})
                    return
                self._send_json(200, {"ok": True, **result})
                return

            if self.path == "/proxy/ask":
                if provider == "kaggle":
                    reply, used_idx, total_keys = call_kaggle(body), 0, 1
                elif provider == "gemini":
                    reply, used_idx, total_keys = call_gemini(body)
                elif provider in OPENAI_COMPAT_URLS or provider == "openai_custom":
                    reply, used_idx, total_keys = call_openai_compat(provider, body)
                else:
                    self._send_json(400, {"ok": False, "error": f"Unknown provider: {provider}"})
                    return
                self._send_json(200, {
                    "ok": True,
                    "response": reply,
                    "usedKeyIndex": used_idx,
                    "totalKeys": total_keys,
                })
                return

            if self.path == "/proxy/task/start":
                self._send_json(200, start_background_task(body))
                return

            if self.path == "/proxy/task/cancel":
                tid = str(body.get("taskId") or "").strip()
                with BG_TASKS_LOCK:
                    t = BG_TASKS.get(tid)
                    if t:
                        t["cancelled"] = True
                        t["status"] = "cancelled"
                        t["updatedAt"] = time.time()
                self._send_json(200, {"ok": True})
                return

            if self.path == "/proxy/agent/start":
                result = start_agent_session(body)
                self._send_json(200, {"ok": True, **result})
                return

            if self.path == "/proxy/agent/resume":
                result = resume_agent_session(body)
                self._send_json(200, {"ok": True, **result})
                return

            if self.path == "/proxy/agent/cancel":
                sid = (body.get("sessionId") or "").strip()
                with AGENT_LOCK:
                    AGENT_SESSIONS.pop(sid, None)
                self._send_json(200, {"ok": True})
                return

            if self.path == "/proxy/init-sandbox":
                sandbox_dir = (agent_test.WORKSPACE / "sandbox").resolve()
                sandbox_dir.mkdir(parents=True, exist_ok=True)
                self._send_json(200, {"ok": True, "path": str(sandbox_dir)})
                return

            if self.path == "/proxy/pick-folder":
                selected = _pick_folder_windows(str(body.get("initialDir") or ""))
                self._send_json(200, {"ok": True, "path": selected, "cancelled": not bool(selected)})
                return

            if self.path == "/proxy/storage/save":
                st = body.get("state")
                if not isinstance(st, dict):
                    self._send_json(400, {"ok": False, "error": "Missing state object"})
                    return
                storage_save(st)
                self._send_json(200, {"ok": True, "dbFile": DB_PATH.name})
                return

            if self.path == "/proxy/keys/save":
                prov = str(body.get("provider") or "").strip()
                if prov not in PROVIDER_ENV_VARS:
                    self._send_json(400, {"ok": False, "error": f"Unsupported provider: {prov}"})
                    return
                incoming = _parse_api_keys(body)
                if body.get("mode") == "merge":
                    merged = _dedupe_keys(_get_env_keys(prov) + incoming)
                    _write_env_keys({prov: merged})
                else:
                    _write_env_keys({prov: incoming})
                self._send_json(200, get_env_keys_status())
                return

            if self.path == "/proxy/keys/delete":
                prov = str(body.get("provider") or "").strip()
                if prov not in PROVIDER_ENV_VARS:
                    self._send_json(400, {"ok": False, "error": f"Unsupported provider: {prov}"})
                    return
                idx = int(body.get("index", -1))
                cur = _get_env_keys(prov)
                if 0 <= idx < len(cur):
                    cur.pop(idx)
                    _write_env_keys({prov: cur})
                self._send_json(200, get_env_keys_status())
                return

            if self.path == "/proxy/keys/migrate":
                updates = {}
                gem_raw = str(body.get("geminiKey") or "")
                if gem_raw.strip():
                    updates["gemini"] = _dedupe_keys(_get_env_keys("gemini") + _dedupe_keys([gem_raw]))
                oai_cfgs = body.get("openaiConfigs")
                if isinstance(oai_cfgs, dict):
                    for prov, cfg in oai_cfgs.items():
                        if prov in PROVIDER_ENV_VARS and isinstance(cfg, dict):
                            raw = str(cfg.get("apiKey") or "")
                            if raw.strip():
                                updates[prov] = _dedupe_keys(_get_env_keys(prov) + _dedupe_keys([raw]))
                if updates:
                    _write_env_keys(updates)
                self._send_json(200, {**get_env_keys_status(), "migrated": list(updates.keys())})
                return

            if self.path == "/proxy/mcp-bridge/status":
                self._send_json(200, web_mcp_app.get_status())
                return

            if self.path == "/proxy/mcp-bridge/start":
                self._send_json(200, web_mcp_app.start_bridge(body))
                return

            if self.path == "/proxy/mcp-bridge/stop":
                web_mcp_app.stop_bridge()
                self._send_json(200, web_mcp_app.get_status())
                return

            self.send_error(404)
        except (ApiHttpError, agent_test.AgentHttpError) as exc:
            err_msg = str(exc)
            err_type, http_code = _classify_error(exc.status_code, err_msg)
            LOG.warning("API error on %s (%s): %s", self.path, http_code, err_msg)
            payload = {"ok": False, "error": err_msg, "errorType": err_type, "statusCode": http_code}
            retry_after = getattr(exc, "retry_after", None) or _parse_retry_after(None, err_msg)
            if retry_after is not None:
                payload["retryAfter"] = round(retry_after, 2)
            self._send_json(http_code, payload)
        except requests.Timeout as exc:
            LOG.warning("Upstream timeout on %s: %s", self.path, exc)
            self._send_json(504, {"ok": False, "error": "Upstream provider timed out.", "errorType": "timeout", "statusCode": 504})
        except requests.ConnectionError as exc:
            LOG.warning("Upstream connection error on %s: %s", self.path, exc)
            self._send_json(502, {"ok": False, "error": f"Upstream network error: {exc}", "errorType": "network", "statusCode": 502})
        except (ValueError, json.JSONDecodeError) as exc:
            LOG.warning("Bad request on %s: %s", self.path, exc)
            self._send_json(400, {"ok": False, "error": str(exc), "errorType": "bad_request", "statusCode": 400})
        except Exception as exc:
            err_msg = str(exc)
            err_type, http_code = _classify_error(None, err_msg)
            LOG.exception("Unhandled error on %s: %s", self.path, err_msg)
            self._send_json(http_code, {"ok": False, "error": err_msg, "errorType": err_type, "statusCode": http_code})


def _find_icon_path() -> Path | None:
    """Locate bundled app icon for favicon and system tray."""
    for candidate in (
        _RESOURCE_DIR / "arrow_ai_studio.ico",
        _RESOURCE_DIR / "installer" / "arrow_ai_studio.ico",
        _RESOURCE_DIR / "arrow_ai_studio.png",
        _RESOURCE_DIR / "installer" / "arrow_ai_studio.png",
    ):
        if candidate.is_file():
            return candidate
    return None


def _set_windows_console_icon() -> None:
    """Set console window title and taskbar/titlebar icon to Arrow AI Studio on Windows."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        user32 = ctypes.windll.user32
        kernel32.SetConsoleTitleW(f"Arrow AI Studio v{APP_VERSION}")
        hwnd = kernel32.GetConsoleWindow()
        ico_path = _find_icon_path()
        if not hwnd or not ico_path or ico_path.suffix.lower() != ".ico":
            return
        IMAGE_ICON = 1
        LR_LOADFROMFILE = 0x0010
        WM_SETICON = 0x0080
        ICON_SMALL = 0
        ICON_BIG = 1
        hicon_big = user32.LoadImageW(None, str(ico_path), IMAGE_ICON, 32, 32, LR_LOADFROMFILE)
        hicon_small = user32.LoadImageW(None, str(ico_path), IMAGE_ICON, 16, 16, LR_LOADFROMFILE)
        if hicon_big:
            user32.SendMessageW(hwnd, WM_SETICON, ICON_BIG, hicon_big)
        if hicon_small:
            user32.SendMessageW(hwnd, WM_SETICON, ICON_SMALL, hicon_small)
    except Exception:
        pass


def main(argv: list[str] | None = None) -> int:
    _set_windows_console_icon()
    parser = argparse.ArgumentParser(description="Arrow AI Studio Server")
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--open", action="store_true", help="Open Arrow AI Studio in default browser")
    cli_args = parser.parse_args(argv)
    url = f"http://127.0.0.1:{cli_args.port}"
    already_up = False
    try:
        with socket.create_connection(("127.0.0.1", cli_args.port), timeout=0.4):
            already_up = True
    except OSError:
        already_up = False

    if already_up:
        running_ver = None
        try:
            r = requests.get(f"{url}/proxy/health", timeout=0.8)
            if r.ok:
                running_ver = str(r.json().get("version") or "").strip() or None
        except Exception:
            running_ver = None
        if running_ver != APP_VERSION:
            found_label = f"v{running_ver}" if running_ver else "older/unknown version"
            print(
                f"WARNING: Arrow AI Studio ({found_label}) is already running at {url}. "
                f"Close the old process/window to run v{APP_VERSION}.",
                flush=True,
            )
        else:
            print(f"Arrow AI Studio v{APP_VERSION} already running at {url}", flush=True)
        if cli_args.open:
            webbrowser.open(url)
        return 0

    try:
        srv = ThreadingHTTPServer(("127.0.0.1", cli_args.port), ChatProxyHandler)
    except OSError as exc:
        print(f"Port {cli_args.port} busy: {exc}")
        if cli_args.open:
            webbrowser.open(url)
        return 0
    print(f"Arrow AI Studio v{APP_VERSION} running at {url} (data: {_APP_DIR}, logs: {LOG_FILE})", flush=True)
    LOG.info("Arrow AI Studio v%s server started at %s (data dir: %s)", APP_VERSION, url, _APP_DIR)
    if cli_args.open:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
