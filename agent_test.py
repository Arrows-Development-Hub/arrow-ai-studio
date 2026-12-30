"""Standalone Agent + Tool-Calling test harness (isolated from chat_server.py and chat.html)."""

import argparse
import atexit
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import getpass
import html as html_lib
from html.parser import HTMLParser
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse
import xml.etree.ElementTree as ET
import zipfile
import zlib
import requests

def get_app_data_dir() -> Path:
    """Return the project dir when running from source, or OS-standard app data dir when frozen."""
    if not getattr(sys, "frozen", False):
        return Path(__file__).resolve().parent
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        app_dir = base / "ArrowAIStudio"
    elif sys.platform == "darwin":
        app_dir = Path.home() / "Library" / "Application Support" / "ArrowAIStudio"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
        app_dir = base / "arrow-ai-studio"
    try:
        app_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return app_dir


WORKSPACE = get_app_data_dir()
DEFAULT_MODEL = "gemini-3.5-flash-lite"
MUTATING_TOOLS = {"write_file", "edit_file", "run_command", "manage_task"}
NET_TOOLS = {"web_search", "web_fetch"}
CONSOLE_TOOLS = {"run_command", "manage_task"}
BOARD_CONTROL_TOOLS = {"pass_turn", "leave_session"}
_WINDOWS_PATH_RE = re.compile(r"(?<![A-Za-z0-9_:])([A-Za-z]:[/\\][^\s\"'|;&<>]+)")
_MAX_BG_RUNNING = 6


class AgentHttpError(RuntimeError):
    """HTTP error carrying status code for provider rotation."""

    def __init__(self, status_code: int | None, message: str):
        super().__init__(message)
        self.status_code = status_code

TOOL_DECLARATIONS = [
    {
        "name": "list_files",
        "description": "List files inside the workspace folder.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "subdir": {"type": "STRING", "description": "Relative directory path (default '.')"},
            },
        },
    },
    {
        "name": "read_file",
        "description": "Read a specific line range from a text file in the workspace.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "path": {"type": "STRING", "description": "Relative file path inside workspace"},
                "start_line": {"type": "INTEGER", "description": "1-based start line (default 1)"},
                "end_line": {"type": "INTEGER", "description": "1-based inclusive end line (default 120)"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "search_text",
        "description": "Search for a keyword or phrase across files (or one specific file) in the workspace.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "query": {"type": "STRING", "description": "Text to search for (case-insensitive)"},
                "path": {"type": "STRING", "description": "Relative file or directory path (default '.')"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "edit_file",
        "description": "Replace one exact target snippet or a list of non-overlapping edits inside an existing file.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "path": {"type": "STRING", "description": "Relative file path inside workspace"},
                "target": {"type": "STRING", "description": "Exact existing text to replace (for single edit)"},
                "replacement": {"type": "STRING", "description": "New text to replace the target"},
                "edits": {
                    "type": "ARRAY",
                    "description": "Optional list of {target, replacement} objects to apply together",
                    "items": {
                        "type": "OBJECT",
                        "properties": {
                            "target": {"type": "STRING"},
                            "replacement": {"type": "STRING"},
                        },
                        "required": ["target", "replacement"],
                    },
                },
            },
            "required": ["path"],
        },
    },
    {
        "name": "web_search",
        "description": "Search the public web for up-to-date facts, docs, or URLs (returns titles, URLs, and snippets).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "query": {"type": "STRING", "description": "Search query keywords"},
                "max_results": {"type": "INTEGER", "description": "Max results 1-8 (default 5)"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "web_fetch",
        "description": "Fetch readable text content from a public http(s) webpage URL.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "url": {"type": "STRING", "description": "Public https:// or http:// URL to read"},
            },
            "required": ["url"],
        },
    },
    {
        "name": "write_file",
        "description": "Create or overwrite a file in the workspace (asks user permission first).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "path": {"type": "STRING", "description": "Relative file path inside workspace"},
                "content": {"type": "STRING", "description": "Full text content to write"},
            },
            "required": ["path", "content"],
        },
    },
    {
        "name": "run_command",
        "description": "Run a shell command inside the workspace, or start a background server/process with background=true.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "command": {"type": "STRING", "description": "Command line to execute in the workspace"},
                "timeout_sec": {"type": "INTEGER", "description": "Timeout 1-60 seconds for foreground commands (default 20)"},
                "background": {"type": "BOOLEAN", "description": "Run continuously in the background and return a taskId (default false)"},
            },
            "required": ["command"],
        },
    },
    {
        "name": "manage_task",
        "description": "List, inspect logs, send stdin input, or kill background console tasks started with run_command(background=true).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "description": "One of: list, status, send_input, kill"},
                "task_id": {"type": "STRING", "description": "Task ID such as bg-1 (required for status, send_input, kill)"},
                "input_text": {"type": "STRING", "description": "Line of text to send to stdin (for send_input)"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "pass_turn",
        "description": "Open Board only: stay silent and skip THIS round without leaving the discussion. Use by default whenever you have no new verified file edit or critical bug.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "reason": {"type": "STRING", "description": "Brief 1-line reason for passing this round"},
            },
            "required": ["reason"],
        },
    },
    {
        "name": "leave_session",
        "description": "Open Board only: permanently step yourself out of remaining rounds (other participants continue).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "reason": {"type": "STRING", "description": "Brief 1-line reason for leaving the board"},
            },
            "required": ["reason"],
        },
    },
]


def resolve_workspace_root(workspace_dir: str | None = None) -> Path:
    """Resolve active workspace/sandbox root; defaults to WORKSPACE if omitted."""
    raw = (workspace_dir or "").strip()
    if not raw:
        return WORKSPACE
    root = Path(raw).expanduser().resolve()
    if root == (WORKSPACE / "sandbox").resolve():
        root.mkdir(parents=True, exist_ok=True)
    if not root.is_dir():
        raise ValueError(f"Safe folder does not exist: {raw}")
    return root


def _safe_path(rel_path: str, root: Path = WORKSPACE) -> Path:
    """Resolve rel_path strictly inside root; raise ValueError on escape attempts."""
    target = (root / (rel_path or ".")).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"Access denied outside safe folder ({root}): {rel_path}") from exc
    return target


def _validate_command_in_workspace(cmd: str, root: Path, allow_net: bool = True) -> None:
    """Block obvious parent-directory escapes, external paths, and net commands when restricted."""
    if re.search(r"(?:^|[\s\"'/\\])\.\.(?:$|[\s\"'/\\])", cmd):
        raise ValueError("Blocked by sandbox policy: '..' parent-directory traversal is not allowed")
    if re.search(r"(?:^|[\s\"'])~(?:$|[/\\])", cmd) or re.search(r"%[A-Za-z_][A-Za-z0-9_]*%|\$env:", cmd, re.IGNORECASE):
        raise ValueError("Blocked by sandbox policy: home/environment variable paths are not allowed")
    if "\\\\" in cmd:
        raise ValueError("Blocked by sandbox policy: UNC network paths are not allowed")

    for match in _WINDOWS_PATH_RE.findall(cmd):
        candidate = Path(match.rstrip(".,;:)")).resolve()
        try:
            candidate.relative_to(root)
        except ValueError as exc:
            raise ValueError(f"Blocked by sandbox policy: path '{match}' is outside {root}") from exc

    if not allow_net:
        cmd_no_loopback = re.sub(
            r"https?://(?:127\.0\.0\.1|localhost)(?::\d+)?(?:/[^\s\"']*)?",
            "",
            cmd,
            flags=re.IGNORECASE,
        )
        net_pat = r"\b(?:curl|wget|iwr|irm|invoke-webrequest|invoke-restmethod|start-bitstransfer|ssh|scp|ftp)\b|https?://"
        if re.search(net_pat, cmd_no_loopback, re.IGNORECASE):
            raise ValueError("Blocked by sandbox policy: network commands/URLs are disabled (Net is OFF)")


def active_tool_declarations(policy: dict | None = None) -> list:
    """Return tool declarations filtered by active policy (net, console, and Open Board turn tools)."""
    pol = policy or {}
    allow_net = pol.get("allow_net", pol.get("allowNet", True))
    allow_console = pol.get("allow_console", pol.get("allowConsole", True))
    allow_pass = pol.get("allow_pass_turn", pol.get("allowPassTurn", False))
    allow_leave = pol.get("allow_leave_session", pol.get("allowLeaveSession", False))
    decls = []
    for d in TOOL_DECLARATIONS:
        name = d["name"]
        if not allow_net and name in NET_TOOLS:
            continue
        if not allow_console and name in CONSOLE_TOOLS:
            continue
        if name == "pass_turn" and not allow_pass:
            continue
        if name == "leave_session" and not allow_leave:
            continue
        decls.append(d)
    return decls


def tool_list_files(subdir: str = ".", root: Path = WORKSPACE) -> dict:
    """List workspace files and sizes cleanly."""
    target = _safe_path(subdir, root)
    if not target.is_dir():
        return {"error": f"Not a directory: {subdir}"}
    items = []
    for p in sorted(target.iterdir()):
        if p.name.startswith(".") or p.name == "__pycache__":
            continue
        kind = "dir" if p.is_dir() else f"{p.stat().st_size} B"
        items.append(f"{p.name} ({kind})")
        if len(items) >= 100:
            break
    rel_dir = str(target.relative_to(root)) if target != root else "."
    return {"directory": rel_dir, "workspace": str(root), "items": items}


def _extract_docx_lines(path: Path) -> list[str]:
    with zipfile.ZipFile(path, "r") as zf:
        raw = zf.read("word/document.xml")
    root = ET.fromstring(raw)
    ns_p = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}p"
    ns_t = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}t"
    lines: list[str] = []
    for p in root.iter(ns_p):
        txt = "".join(t.text or "" for t in p.iter(ns_t)).strip()
        if txt:
            lines.append(txt)
    return lines or ["(empty document)"]


def _col_to_index(col_ref: str) -> int:
    idx = 0
    for ch in col_ref:
        if "A" <= ch <= "Z":
            idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return max(0, idx - 1)


def _extract_xlsx_lines(path: Path) -> list[str]:
    try:
        import openpyxl  # type: ignore

        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        out: list[str] = []
        for sname in wb.sheetnames:
            ws = wb[sname]
            out.append(f"=== Sheet: {sname} ===")
            for r_idx, row in enumerate(ws.iter_rows(values_only=True), 1):
                vals = ["" if v is None else str(v) for v in row]
                if any(vals):
                    out.append(f"R{r_idx}: " + " | ".join(vals))
                if r_idx >= 500:
                    out.append("... (truncated at 500 rows)")
                    break
        wb.close()
        return out or ["(empty workbook)"]
    except ImportError:
        pass

    with zipfile.ZipFile(path, "r") as zf:
        names = set(zf.namelist())
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            s_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in s_root:
                if si.tag.endswith("si"):
                    shared.append("".join(el.text or "" for el in si.iter() if el.tag.endswith("t")))
        sheet_paths = sorted(n for n in names if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"))
        if not sheet_paths:
            return ["(no worksheets found)"]
        out = []
        for sp in sheet_paths:
            out.append(f"=== {Path(sp).stem} ===")
            w_root = ET.fromstring(zf.read(sp))
            for r_idx, row in enumerate(w_root.iter(), 0):
                if not row.tag.endswith("}row") and row.tag != "row":
                    continue
                row_vals: dict[int, str] = {}
                for cell in row:
                    if not cell.tag.endswith("}c") and cell.tag != "c":
                        continue
                    ref = cell.attrib.get("r", "")
                    col_letters = "".join(ch for ch in ref if ch.isalpha()).upper()
                    c_idx = _col_to_index(col_letters) if col_letters else len(row_vals)
                    ctype = cell.attrib.get("t", "")
                    val = ""
                    if ctype == "inlineStr":
                        val = "".join(el.text or "" for el in cell.iter() if el.tag.endswith("t"))
                    else:
                        v_el = next((ch for ch in cell if ch.tag.endswith("v")), None)
                        if v_el is not None and v_el.text is not None:
                            raw_v = v_el.text
                            if ctype == "s" and raw_v.isdigit() and int(raw_v) < len(shared):
                                val = shared[int(raw_v)]
                            else:
                                val = raw_v
                    row_vals[c_idx] = val
                if row_vals:
                    max_c = min(40, max(row_vals.keys()) + 1)
                    cols = [row_vals.get(i, "") for i in range(max_c)]
                    if any(cols):
                        out.append(" | ".join(cols))
                if len(out) >= 1200:
                    break
        return out or ["(empty workbook)"]


def _decode_pdf_literal(raw: str) -> str:
    raw = raw.replace("\\(", "(").replace("\\)", ")").replace("\\\\", "\\")
    raw = raw.replace("\\n", "\n").replace("\\r", " ").replace("\\t", "\t")
    return raw


def _extract_pdf_lines(path: Path) -> list[str]:
    for mod_name in ("pypdf", "PyPDF2"):
        try:
            mod = __import__(mod_name)
            reader = mod.PdfReader(str(path))
            lines: list[str] = []
            for idx, page in enumerate(reader.pages, 1):
                lines.append(f"--- Page {idx} ---")
                txt = (page.extract_text() or "").strip()
                lines.extend(txt.splitlines() if txt else ["(no selectable text)"])
            return lines or ["(empty PDF)"]
        except ImportError:
            continue
    try:
        import fitz  # type: ignore

        doc = fitz.open(str(path))
        lines = []
        for idx, page in enumerate(doc, 1):
            lines.append(f"--- Page {idx} ---")
            txt = (page.get_text() or "").strip()
            lines.extend(txt.splitlines() if txt else ["(no selectable text)"])
        doc.close()
        return lines or ["(empty PDF)"]
    except ImportError:
        pass

    data = path.read_bytes()
    chunks: list[bytes] = [data]
    for m in re.finditer(rb"stream\r?\n(.*?)\r?\n?endstream", data, re.S):
        raw_stream = m.group(1)
        try:
            chunks.append(zlib.decompress(raw_stream))
        except Exception:
            chunks.append(raw_stream)
    extracted: list[str] = []
    for chunk in chunks:
        txt = chunk.decode("latin1", errors="ignore")
        for m in re.finditer(r"\(((?:\\.|[^\\()])+)\)\s*Tj|\[((?:[^\[\]]|\([^)]*\))+)\]\s*TJ", txt):
            if m.group(1):
                val = _decode_pdf_literal(m.group(1)).strip()
                if val:
                    extracted.append(val)
            elif m.group(2):
                parts = [_decode_pdf_literal(p.group(1)) for p in re.finditer(r"\(((?:\\.|[^\\()])*)\)", m.group(2))]
                joined = "".join(parts).strip()
                if joined:
                    extracted.append(joined)
    if not extracted:
        return ["(No plain text extracted from PDF; install 'pypdf' for full compressed/scanned PDF support)"]
    joined_all = " ".join(extracted)
    return [line.strip() for line in joined_all.splitlines() if line.strip()] or [joined_all]


def tool_read_file(path: str, start_line: int = 1, end_line: int = 120, root: Path = WORKSPACE) -> dict:
    """Read up to 200 lines from a text, PDF, DOCX, or XLSX file in the workspace."""
    target = _safe_path(path, root)
    if not target.is_file():
        return {"error": f"File not found: {path}"}
    start = max(1, int(start_line or 1))
    end = min(start + 199, max(start, int(end_line or start + 119)))
    ext = target.suffix.lower()
    if ext == ".docx":
        lines = _extract_docx_lines(target)
    elif ext == ".xlsx":
        lines = _extract_xlsx_lines(target)
    elif ext == ".pdf":
        lines = _extract_pdf_lines(target)
    else:
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    slice_lines = [f"{i}: {lines[i - 1]}" for i in range(start, min(end, len(lines)) + 1)]
    return {"path": path, "total_lines": len(lines), "lines": "\n".join(slice_lines)}


def tool_search_text(query: str, path: str = ".", root: Path = WORKSPACE) -> dict:
    """Find up to 30 matching lines for a case-insensitive query inside workspace."""
    target = _safe_path(path, root)
    needle = (query or "").strip().lower()
    if not needle:
        return {"error": "Empty query"}
    files = [target] if target.is_file() else sorted(p for p in target.rglob("*") if p.is_file())
    matches = []
    for f in files:
        if any(part.startswith(".") or part == "__pycache__" for part in f.parts):
            continue
        try:
            if f.stat().st_size > 2_000_000:
                continue
        except OSError:
            continue
        rel = str(f.relative_to(root)).replace("\\", "/")
        for lineno, line in enumerate(f.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if needle in line.lower():
                matches.append(f"{rel}:{lineno}: {line[:160]}")
                if len(matches) >= 30:
                    return {"query": query, "matches": matches, "truncated": True}
    return {"query": query, "matches": matches, "truncated": False}


class _TextExtractor(HTMLParser):
    """Extract readable plain text from HTML while ignoring scripts, styles, and layout boilerplate."""

    _SKIP_TAGS = {"script", "style", "noscript", "nav", "header", "footer", "svg", "aside"}

    def __init__(self):
        super().__init__()
        self._skip = 0
        self._parts = []

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP_TAGS:
            self._skip += 1

    def handle_endtag(self, tag):
        if tag in self._SKIP_TAGS and self._skip > 0:
            self._skip -= 1

    def handle_data(self, data):
        if self._skip == 0 and data.strip():
            self._parts.append(data.strip())

    def get_text(self) -> str:
        return re.sub(r"\s+", " ", " ".join(self._parts)).strip()


def _lowercase_schema(node):
    """Convert Gemini uppercase JSON schema types to lowercase OpenAI JSON Schema types."""
    if isinstance(node, dict):
        out = {}
        for k, v in node.items():
            if k == "type" and isinstance(v, str):
                out[k] = v.lower()
            else:
                out[k] = _lowercase_schema(v)
        return out
    if isinstance(node, list):
        return [_lowercase_schema(x) for x in node]
    return node


def openai_tools_schema(policy: dict | None = None) -> list:
    """Build OpenAI-compatible function-calling tool definitions filtered by active policy."""
    return [
        {
            "type": "function",
            "function": {
                "name": d["name"],
                "description": d["description"],
                "parameters": _lowercase_schema(d.get("parameters", {"type": "OBJECT", "properties": {}})),
            },
        }
        for d in active_tool_declarations(policy)
    ]


def tool_edit_file(
    path: str,
    target: str = "",
    replacement: str = "",
    edits: list[dict] | None = None,
    root: Path = WORKSPACE,
) -> dict:
    """Replace one exact snippet or multiple non-overlapping edits atomically inside a workspace file."""
    file_path = _safe_path(path, root)
    if not file_path.is_file():
        return {"error": f"File not found: {path}"}

    pairs: list[tuple[str, str]] = []
    if isinstance(edits, list) and edits:
        for idx, item in enumerate(edits):
            if not isinstance(item, dict):
                return {"error": f"Invalid edit item at index {idx}"}
            t = item.get("target")
            r = item.get("replacement")
            if not isinstance(t, str) or not t or not isinstance(r, str):
                return {"error": f"Edit item {idx} must provide non-empty string 'target' and string 'replacement'"}
            pairs.append((t, r))
    else:
        if not target:
            return {"error": "Target text cannot be empty"}
        pairs.append((target, replacement or ""))

    text = file_path.read_text(encoding="utf-8", errors="replace")
    located: list[tuple[int, int, str]] = []
    for idx, (t, r) in enumerate(pairs):
        count = text.count(t)
        if count == 0:
            return {"error": f"Target text not found in file (edit #{idx + 1})"}
        if count > 1:
            return {"error": f"Target matched {count} times (edit #{idx + 1}); provide more surrounding lines to make it unique"}
        pos = text.index(t)
        located.append((pos, pos + len(t), r))

    located.sort(key=lambda x: x[0])
    for i in range(1, len(located)):
        if located[i][0] < located[i - 1][1]:
            return {"error": "Edits overlap; merge neighboring changes into one edit item"}

    new_text = text
    for start_i, end_i, r in reversed(located):
        new_text = new_text[:start_i] + r + new_text[end_i:]
    file_path.write_text(new_text, encoding="utf-8")
    return {"ok": True, "path": path, "edits_applied": len(located)}


def _clean_search_snippet(text: str, limit: int = 240) -> str:
    """Strip markup/entities from search snippets cleanly."""
    plain = html_lib.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    plain = re.sub(r"\s+", " ", plain).strip()
    return plain[:limit]


def _search_google_news_rss(query: str, limit: int, headers: dict) -> list[dict]:
    """Fetch recent news articles via Google News public RSS feed."""
    out = []
    try:
        r = requests.get(
            "https://news.google.com/rss/search",
            params={"q": query, "hl": "en-US", "gl": "US", "ceid": "US:en"},
            headers=headers,
            timeout=10,
        )
        if not r.ok:
            return out
        root = ET.fromstring(r.text[:400_000])
        for item in root.findall(".//item")[:limit]:
            title = _clean_search_snippet(item.findtext("title") or "", 180)
            url = (item.findtext("link") or "").strip()
            pub = (item.findtext("pubDate") or "").strip()
            desc = _clean_search_snippet(item.findtext("description") or "", 200)
            snippet = f"{pub} — {desc}".strip(" —") if pub else desc
            if title or url:
                out.append({"title": title, "url": url, "snippet": snippet, "source": "Google News"})
    except Exception:
        pass
    return out


def _search_wikipedia_api(query: str, limit: int, headers: dict) -> list[dict]:
    """Fetch encyclopedic summaries via Wikipedia MediaWiki API."""
    out = []
    try:
        r = requests.get(
            "https://en.wikipedia.org/w/api.php",
            params={"action": "query", "list": "search", "srsearch": query, "format": "json", "srlimit": limit},
            headers=headers,
            timeout=10,
        )
        if not r.ok:
            return out
        for hit in (r.json().get("query", {}).get("search") or [])[:limit]:
            title = str(hit.get("title") or "").strip()
            if not title:
                continue
            out.append({
                "title": title,
                "url": f"https://en.wikipedia.org/wiki/{quote(title.replace(' ', '_'))}",
                "snippet": _clean_search_snippet(hit.get("snippet") or "", 220),
                "source": "Wikipedia",
            })
    except Exception:
        pass
    return out


def _search_hn_algolia(query: str, limit: int, headers: dict) -> list[dict]:
    """Fetch tech/AI discussions and articles via Hacker News Algolia API."""
    out = []
    try:
        r = requests.get(
            "https://hn.algolia.com/api/v1/search",
            params={"query": query, "hitsPerPage": limit},
            headers=headers,
            timeout=10,
        )
        if not r.ok:
            return out
        for hit in (r.json().get("hits") or [])[:limit]:
            title = _clean_search_snippet(hit.get("title") or hit.get("story_title") or "", 180)
            oid = hit.get("objectID") or ""
            url = (hit.get("url") or hit.get("story_url") or (f"https://news.ycombinator.com/item?id={oid}" if oid else "")).strip()
            if not title and not url:
                continue
            pts = hit.get("points") or 0
            dt = str(hit.get("created_at") or "")[:10]
            out.append({
                "title": title,
                "url": url,
                "snippet": f"HN ({pts} pts, {dt})".strip(),
                "source": "Hacker News",
            })
    except Exception:
        pass
    return out


def _search_ddg_instant(query: str, limit: int, headers: dict) -> list[dict]:
    """Fetch instant factual definitions via DuckDuckGo Instant Answer JSON API."""
    out = []
    try:
        r = requests.get(
            "https://api.duckduckgo.com/",
            params={"q": query, "format": "json", "no_html": "1", "skip_disambig": "1"},
            headers=headers,
            timeout=10,
        )
        if not r.ok:
            return out
        jd = r.json()
        if jd.get("AbstractText"):
            out.append({"title": jd.get("Heading") or query, "url": jd.get("AbstractURL") or "", "snippet": jd["AbstractText"], "source": "DuckDuckGo IA"})
        for item in (jd.get("RelatedTopics") or []):
            if isinstance(item, dict) and item.get("Text"):
                out.append({"title": item["Text"][:80], "url": item.get("FirstURL") or "", "snippet": item["Text"], "source": "DuckDuckGo IA"})
            if len(out) >= limit:
                break
    except Exception:
        pass
    return out


def tool_web_search(query: str, max_results: int = 5) -> dict:
    """Search public web news, Wikipedia, Hacker News, and Instant Answer APIs in parallel."""
    q = (query or "").strip()
    if not q:
        return {"error": "Empty search query"}
    cap = max(1, min(8, int(max_results or 5)))
    headers = {"User-Agent": "ArrowAIStudio/1.0 (local workspace agent)"}

    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [
            pool.submit(_search_google_news_rss, q, cap, headers),
            pool.submit(_search_hn_algolia, q, cap, headers),
            pool.submit(_search_wikipedia_api, q, cap, headers),
            pool.submit(_search_ddg_instant, q, cap, headers),
        ]
        buckets = [f.result() for f in futs]

    merged = []
    seen = set()
    # Round-robin interleave across providers so news, tech, and encyclopedic results mix cleanly
    max_bucket = max((len(b) for b in buckets), default=0)
    for idx in range(max_bucket):
        for b in buckets:
            if idx >= len(b):
                continue
            item = b[idx]
            key = (item.get("url") or item.get("title") or "").lower()
            if not key or key in seen:
                continue
            seen.add(key)
            merged.append(item)
            if len(merged) >= cap:
                return {"query": q, "results": merged, "count": len(merged)}
    return {"query": q, "results": merged, "count": len(merged)}


def tool_web_fetch(url: str) -> dict:
    """Fetch public webpage text safely (blocks non-HTTP schemes and private/loopback IPs)."""
    parsed = urlparse((url or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return {"error": "Invalid URL; must start with http:// or https://"}
    try:
        ip = ipaddress.ip_address(socket.gethostbyname(parsed.hostname))
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            return {"error": "Access to private or local network addresses is blocked"}
    except Exception as exc:
        return {"error": f"Could not resolve host: {exc}"}

    r = requests.get(parsed.geturl(), headers={"User-Agent": "ArrowAIStudio/1.0"}, timeout=15)
    if not r.ok:
        return {"error": f"HTTP {r.status_code}"}
    ctype = r.headers.get("Content-Type", "").lower()
    if "html" in ctype:
        parser = _TextExtractor()
        parser.feed(r.text[:250_000])
        text = parser.get_text()
    else:
        text = r.text
    return {"url": parsed.geturl(), "content": text[:4000], "truncated": len(text) > 4000}


def should_require_approval(tool_name: str, args: dict, policy: dict | None = None) -> bool:
    """Decide whether tool_name requires user Allow/Deny approval under active permissionMode."""
    if tool_name not in MUTATING_TOOLS:
        return False
    pol = policy or {}
    mode = str(pol.get("permissionMode") or pol.get("permission_mode") or "review").strip().lower()
    if mode == "turbo":
        return False
    if mode != "auto":
        return True

    allow_net = pol.get("allow_net", pol.get("allowNet", True))
    root = resolve_workspace_root(pol.get("workspace_dir") or pol.get("workspaceDir"))
    if tool_name in ("write_file", "edit_file"):
        return root == WORKSPACE

    if tool_name == "run_command":
        cmd = str((args or {}).get("command") or "").strip()
        if not cmd:
            return True
        try:
            _validate_command_in_workspace(cmd, root, allow_net=bool(allow_net))
        except ValueError:
            return True
        destructive = r"\b(?:del|erase|rd|rmdir|rm|remove-item|taskkill|stop-process|shutdown|format|reg|net|pip\s+uninstall|npm\s+uninstall)\b"
        if re.search(destructive, cmd, re.IGNORECASE):
            return True
        safe_head = r"^\s*(?:python|python3|py|pytest|dir|ls|type|cat|echo|findstr|where)\b"
        return not bool(re.match(safe_head, cmd, re.IGNORECASE))
    return True


def ask_cli_approval(tool_name: str, args: dict) -> bool:
    """Prompt the user interactively before executing a write or shell command."""
    preview = json.dumps(args, ensure_ascii=False)
    if len(preview) > 220:
        preview = preview[:220] + "..."
    ans = input(f"\n[APPROVAL REQUIRED] Allow {tool_name}({preview})? [y/N]: ").strip().lower()
    return ans in ("y", "yes")


def _terminate_proc_tree(proc: subprocess.Popen | None) -> None:
    if not proc or proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=5)
        else:
            proc.terminate()
    except Exception:
        pass


class _BackgroundTaskManager:
    """Track sandboxed background console processes and drain their logs safely."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tasks: dict[str, dict] = {}
        self._seq = 0
        atexit.register(self.kill_all)

    def start(self, cmd: str, root: Path) -> dict:
        with self._lock:
            running = sum(1 for t in self._tasks.values() if t["proc"].poll() is None)
            if running >= _MAX_BG_RUNNING:
                return {"error": f"Too many background tasks running (max {_MAX_BG_RUNNING}). Kill one first."}
            self._seq += 1
            tid = f"bg-{self._seq}"

        run_env = os.environ.copy()
        run_env["PYTHONIOENCODING"] = "utf-8"
        proc = subprocess.Popen(
            cmd,
            cwd=str(root),
            shell=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=run_env,
        )
        buf: deque[str] = deque(maxlen=250)
        entry = {
            "id": tid,
            "command": cmd,
            "workspace": str(root),
            "proc": proc,
            "logs": buf,
            "started_at": time.strftime("%H:%M:%S"),
        }

        def _drain() -> None:
            assert proc.stdout is not None
            try:
                for line in proc.stdout:
                    buf.append(line.rstrip("\r\n"))
            except Exception:
                pass

        t = threading.Thread(target=_drain, daemon=True, name=f"bg-drain-{tid}")
        t.start()
        with self._lock:
            self._tasks[tid] = entry
        time.sleep(0.55)
        rc = proc.poll()
        return {
            "ok": True,
            "task_id": tid,
            "running": rc is None,
            "exit_code": rc,
            "workspace": str(root),
            "output": "\n".join(list(buf)[-40:])[-3000:],
        }

    def manage(self, action: str, task_id: str = "", input_text: str = "") -> dict:
        act = (action or "list").strip().lower()
        if act == "list":
            with self._lock:
                items = [
                    {
                        "task_id": tid,
                        "command": t["command"][:100],
                        "running": t["proc"].poll() is None,
                        "exit_code": t["proc"].poll(),
                        "started_at": t["started_at"],
                        "log_lines": len(t["logs"]),
                    }
                    for tid, t in self._tasks.items()
                ]
            return {"ok": True, "tasks": items}

        tid = (task_id or "").strip()
        if not tid:
            return {"error": f"task_id is required for action '{act}'"}
        with self._lock:
            entry = self._tasks.get(tid)
        if not entry:
            return {"error": f"Unknown task_id: {tid}"}
        proc: subprocess.Popen = entry["proc"]

        if act == "status":
            rc = proc.poll()
            return {
                "ok": True,
                "task_id": tid,
                "command": entry["command"],
                "running": rc is None,
                "exit_code": rc,
                "output": "\n".join(list(entry["logs"])[-100:])[-4000:],
            }
        if act == "send_input":
            if proc.poll() is not None:
                return {"error": f"Task {tid} already exited (code {proc.returncode})"}
            if proc.stdin is None:
                return {"error": f"Task {tid} stdin is not available"}
            proc.stdin.write((input_text or "") + "\n")
            proc.stdin.flush()
            time.sleep(0.35)
            rc = proc.poll()
            return {
                "ok": True,
                "task_id": tid,
                "running": rc is None,
                "exit_code": rc,
                "output": "\n".join(list(entry["logs"])[-60:])[-3000:],
            }
        if act == "kill":
            _terminate_proc_tree(proc)
            time.sleep(0.15)
            rc = proc.poll()
            return {
                "ok": True,
                "task_id": tid,
                "killed": True,
                "running": rc is None,
                "exit_code": rc,
                "output": "\n".join(list(entry["logs"])[-40:])[-2000:],
            }
        return {"error": f"Unknown manage_task action '{act}'. Use list, status, send_input, or kill."}

    def kill_all(self) -> None:
        with self._lock:
            entries = list(self._tasks.values())
        for entry in entries:
            _terminate_proc_tree(entry.get("proc"))


_BG_TASKS = _BackgroundTaskManager()


def execute_tool(name: str, args: dict, approve_fn=ask_cli_approval, policy: dict | None = None) -> dict:
    """Dispatch a single tool call with configurable safe-folder sandboxing, policy checks, and approval gating."""
    try:
        pol = policy or {}
        allow_net = pol.get("allow_net", pol.get("allowNet", True))
        allow_console = pol.get("allow_console", pol.get("allowConsole", True))
        restrict_console = pol.get("restrict_console", pol.get("restrictConsole", True))
        root = resolve_workspace_root(pol.get("workspace_dir") or pol.get("workspaceDir"))

        if not allow_net and name in NET_TOOLS:
            return {"error": f"Blocked by policy: '{name}' is disabled because Net is OFF."}
        if not allow_console and name in CONSOLE_TOOLS:
            return {"error": f"Blocked by policy: '{name}' is disabled because Console is OFF."}

        if name == "list_files":
            return tool_list_files(args.get("subdir", "."), root=root)
        if name == "read_file":
            return tool_read_file(args.get("path", ""), args.get("start_line", 1), args.get("end_line", 120), root=root)
        if name == "search_text":
            return tool_search_text(args.get("query", ""), args.get("path", "."), root=root)
        if name == "web_search":
            return tool_web_search(args.get("query", ""), args.get("max_results", 5))
        if name == "web_fetch":
            return tool_web_fetch(args.get("url", ""))
        if name == "edit_file":
            if not approve_fn(name, args):
                return {"error": "User denied edit_file"}
            return tool_edit_file(
                args.get("path", ""),
                args.get("target", ""),
                args.get("replacement", ""),
                edits=args.get("edits"),
                root=root,
            )
        if name == "write_file":
            if not approve_fn(name, args):
                return {"error": "User denied write_file"}
            target = _safe_path(args.get("path", ""), root=root)
            target.parent.mkdir(parents=True, exist_ok=True)
            content = args.get("content", "")
            target.write_text(content, encoding="utf-8")
            return {"ok": True, "path": args.get("path"), "workspace": str(root), "bytes": len(content.encode("utf-8"))}
        if name == "run_command":
            if not approve_fn(name, args):
                return {"error": "User denied run_command"}
            cmd = args.get("command", "").strip()
            if not cmd:
                return {"error": "Empty command"}
            if restrict_console:
                _validate_command_in_workspace(cmd, root, allow_net=bool(allow_net))
            if args.get("background"):
                return _BG_TASKS.start(cmd, root)
            t_sec = max(1, min(60, int(args.get("timeout_sec") or 20)))
            run_env = os.environ.copy()
            run_env["PYTHONIOENCODING"] = "utf-8"
            proc = subprocess.run(
                cmd,
                cwd=str(root),
                shell=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=run_env,
                timeout=t_sec,
            )
            return {
                "exit_code": proc.returncode,
                "workspace": str(root),
                "stdout": proc.stdout[-3000:],
                "stderr": proc.stderr[-1500:],
            }
        if name == "manage_task":
            if not approve_fn(name, args):
                return {"error": "User denied manage_task"}
            return _BG_TASKS.manage(
                args.get("action", "list"),
                args.get("task_id", ""),
                args.get("input_text", ""),
            )
        if name == "pass_turn":
            if not pol.get("allow_pass_turn", pol.get("allowPassTurn", False)):
                return {"error": "Blocked by policy: pass_turn is disabled."}
            return {"ok": True, "action": "pass_turn", "reason": str(args.get("reason") or "No new edit or critical bug").strip()}
        if name == "leave_session":
            if not pol.get("allow_leave_session", pol.get("allowLeaveSession", False)):
                return {"error": "Blocked by policy: leave_session is disabled."}
            return {"ok": True, "action": "leave_session", "reason": str(args.get("reason") or "Finished").strip()}
        return {"error": f"Unknown tool: {name}"}
    except Exception as exc:
        return {"error": str(exc)}


def call_gemini_step(api_key: str, model: str, contents: list, system_prompt: str, policy: dict | None = None) -> dict:
    """Call Gemini generateContent with policy-filtered native functionDeclarations."""
    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    decls = active_tool_declarations(policy)
    payload = {
        "contents": contents,
        "systemInstruction": {"parts": [{"text": system_prompt}]},
    }
    if decls:
        payload["tools"] = [{"functionDeclarations": decls}]
    for attempt in range(2):
        r = requests.post(
            endpoint,
            headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
            json=payload,
            timeout=180,
        )
        if r.ok:
            return r.json()
        if r.status_code in (429, 503) and attempt == 0:
            time.sleep(2)
            continue
        raise AgentHttpError(r.status_code, f"HTTP {r.status_code}: {r.text[:400]}")
    raise RuntimeError("Request failed")


def run_agent(user_prompt: str, api_key: str, model: str = DEFAULT_MODEL, max_steps: int = 8, approve_fn=ask_cli_approval, step_fn=call_gemini_step) -> str:
    """Execute a multi-step tool-calling agent loop until a final answer is produced."""
    system_prompt = (
        "You are a precise coding assistant working inside the user's workspace. "
        "Use tools (list_files, read_file, search_text, web_fetch, edit_file, write_file, run_command) before making claims about files or outputs. "
        "Reply clearly in the same language the user uses."
    )
    contents = [{"role": "user", "parts": [{"text": user_prompt}]}]

    for step in range(1, max_steps + 1):
        data = step_fn(api_key, model, contents, system_prompt)
        candidates = data.get("candidates") or []
        if not candidates:
            return "(No response candidate returned)"
        model_content = candidates[0].get("content") or {}
        parts = model_content.get("parts") or []
        contents.append({"role": "model", "parts": parts})

        fn_calls = [p["functionCall"] for p in parts if "functionCall" in p]
        if not fn_calls:
            texts = [p.get("text", "") for p in parts if p.get("text")]
            return "\n".join(texts).strip() or "(Empty reply)"

        tool_responses = []
        for fc in fn_calls:
            name = fc.get("name", "")
            args = fc.get("args") or {}
            print(f"[Step {step}] Tool -> {name}({json.dumps(args, ensure_ascii=False)})")
            result = execute_tool(name, args, approve_fn=approve_fn)
            print(f"[Step {step}] Result <- {json.dumps(result, ensure_ascii=False)[:180]}")
            resp_obj = {"name": name, "response": result}
            if fc.get("id"):
                resp_obj["id"] = fc["id"]
            tool_responses.append({"functionResponse": resp_obj})

        contents.append({"role": "user", "parts": tool_responses})

    return "(Stopped: max tool steps reached)"


def main() -> None:
    """Run CLI test mode or interactive chat loop using GEMINI_API_KEY."""
    parser = argparse.ArgumentParser(description="Standalone Tool-Calling Agent Test")
    parser.add_argument("--model", default=DEFAULT_MODEL, help="Gemini model ID")
    parser.add_argument("--prompt", default="", help="Single prompt to execute non-interactively")
    args = parser.parse_args()

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        api_key = getpass.getpass("Enter GEMINI_API_KEY (hidden): ").strip()
    if not api_key:
        print("No API key provided.", file=sys.stderr)
        sys.exit(1)

    if args.prompt:
        print(run_agent(args.prompt, api_key, model=args.model))
        return

    print(f"Agent Test Ready (model={args.model}, workspace={WORKSPACE}). Type 'exit' to quit.")
    while True:
        try:
            q = input("\nYou> ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not q or q.lower() in ("exit", "quit"):
            break
        print("\nAgent>\n" + run_agent(q, api_key, model=args.model))


if __name__ == "__main__":
    main()
