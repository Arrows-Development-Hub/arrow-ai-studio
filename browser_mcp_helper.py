"""Isolated Guest Playwright browser controller for Arrow Web MCP Bridge."""

import atexit
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from functools import partial
import http.server
import io
import ipaddress
import json
import os
from pathlib import Path
import socket
import socketserver
import subprocess
import tempfile
import threading
import time
from urllib.parse import quote, urlparse

VIEWPORT = {"width": 1280, "height": 800}

_CANVAS_INIT_JS = """(() => {
  if (window.__arrowCanvasHooked) return;
  window.__arrowCanvasHooked = true;
  const store = (window.__arrowCanvasTexts = { items: [], lastPrune: 0 });
  const wrap = (orig) => {
    if (typeof orig !== 'function') return orig;
    return function(text, x, y) {
      try {
        const s = String(text ?? '').replace(/\\s+/g, ' ').trim();
        if (s) {
          const now = Date.now();
          const cv = this && this.canvas;
          const cw = (cv && cv.width) || 0;
          const ch = (cv && cv.height) || 0;
          const rx = Math.round(Number(x) || 0);
          const ry = Math.round(Number(y) || 0);
          const key = s.slice(0, 60) + '@' + (rx >> 2) + ',' + (ry >> 2);
          const items = store.items;
          if (now - store.lastPrune > 800 || items.length > 90) {
            store.items = items.filter((it) => now - it.ts <= 3000);
            store.lastPrune = now;
          }
          const cur = store.items;
          const idx = cur.findIndex((it) => it.k === key);
          const entry = { k: key, t: s.slice(0, 80), x: rx, y: ry, cw, ch, ts: now };
          if (idx >= 0) cur[idx] = entry;
          else {
            if (cur.length >= 60) cur.shift();
            cur.push(entry);
          }
        }
      } catch (_e) {}
      return orig.apply(this, arguments);
    };
  };
  try {
    const proto = window.CanvasRenderingContext2D && window.CanvasRenderingContext2D.prototype;
    if (proto) {
      proto.fillText = wrap(proto.fillText);
      proto.strokeText = wrap(proto.strokeText);
    }
  } catch (_e) {}
})();"""

_ELEMENT_JS = """() => {
  const vw = window.innerWidth || 1280;
  const vh = window.innerHeight || 800;
  const sel = 'a[href], button, input, textarea, select, [role="button"], [role="link"], [tabindex], [onclick]';
  const out = [];
  for (const el of document.querySelectorAll(sel)) {
    const r = el.getBoundingClientRect();
    if (r.width < 4 || r.height < 4 || r.bottom < 0 || r.top > vh || r.right < 0 || r.left > vw) continue;
    const style = window.getComputedStyle(el);
    if (style.visibility === 'hidden' || style.display === 'none') continue;
    const label = (el.innerText || el.value || el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.getAttribute('title') || '').replace(/\\s+/g, ' ').trim();
    const tag = el.tagName.toLowerCase();
    if (!label && tag === 'a' && !el.getAttribute('href')) continue;
    out.push({
      tag,
      type: el.getAttribute('type') || '',
      label: label.slice(0, 70),
      x: Math.round(r.left + r.width / 2),
      y: Math.round(r.top + r.height / 2),
    });
    if (out.length >= 35) break;
  }
  const canvases = [];
  for (const cv of document.querySelectorAll('canvas')) {
    const cr = cv.getBoundingClientRect();
    if (cr.width < 40 || cr.height < 40 || cr.bottom <= 0 || cr.top >= vh || cr.right <= 0 || cr.left >= vw) continue;
    const st = window.getComputedStyle(cv);
    if (st.display === 'none' || st.visibility === 'hidden') continue;
    canvases.push({
      x: Math.round(cr.left),
      y: Math.round(cr.top),
      w: Math.round(cr.width),
      h: Math.round(cr.height),
      cw: cv.width || Math.round(cr.width),
      ch: cv.height || Math.round(cr.height),
    });
    if (canvases.length >= 5) break;
  }
  const canvasTexts = [];
  try {
    const store = window.__arrowCanvasTexts;
    if (store && Array.isArray(store.items)) {
      const now = Date.now();
      const cv0 = canvases[0];
      for (const it of store.items) {
        if (now - it.ts > 3000) continue;
        let gx = it.x;
        let gy = it.y;
        if (cv0 && it.cw > 0 && it.ch > 0) {
          gx = Math.round(cv0.x + (it.x * cv0.w) / it.cw);
          gy = Math.round(cv0.y + (it.y * cv0.h) / it.ch);
        }
        canvasTexts.push({ text: it.t, x: gx, y: gy });
        if (canvasTexts.length >= 40) break;
      }
    }
  } catch (_e) {}
  const modalTexts = [];
  for (const m of document.querySelectorAll('[role="dialog"], [aria-modal="true"], dialog[open], .modal, [class*="modal" i]')) {
    const st = window.getComputedStyle(m);
    const mr = m.getBoundingClientRect();
    if (st.display === 'none' || st.visibility === 'hidden' || mr.width < 20 || mr.height < 20) continue;
    const txt = (m.innerText || '').replace(/\\s+/g, ' ').trim();
    if (txt) modalTexts.push(txt);
  }
  const bodyText = (document.body ? document.body.innerText : '').replace(/\\s+/g, ' ').trim();
  return {
    url: location.href,
    title: document.title || '',
    scrollY: Math.round(window.scrollY || 0),
    modalText: modalTexts.join('\\n').slice(0, 3500),
    textExcerpt: bodyText.slice(0, 4000),
    fullText: bodyText.slice(0, 24000),
    elements: out,
    canvases,
    canvasTexts,
  };
}"""


def is_playwright_available() -> bool:
    """Return True if the playwright package is importable."""
    try:
        import playwright  # noqa: F401
        return True
    except ImportError:
        return False


def _validate_browser_url(raw_url: str) -> str:
    """Allow http/https URLs while blocking link-local metadata endpoints and non-web schemes."""
    url = (raw_url or "").strip()
    if url and "://" not in url:
        url = "https://" + url
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Invalid URL: only http:// and https:// URLs are allowed.")
    host = parsed.hostname
    try:
        ip = ipaddress.ip_address(socket.gethostbyname(host))
        if ip.is_link_local:
            raise ValueError("Blocked: link-local metadata addresses are not allowed.")
    except socket.gaierror:
        pass
    return parsed.geturl()


_WIN_OCR_PS = r"""
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Media.Ocr, ContentType=WindowsRuntime]
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
  $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]
function Await($op, $type) {
  $t = $asTaskGeneric.MakeGenericMethod($type).Invoke($null, @($op))
  $t.Wait()
  return $t.Result
}
$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($env:ARROW_OCR_IMG)) ([Windows.Storage.StorageFile])
$stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
try {
  $dec = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
  $bmp = Await ($dec.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
  $eng = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
  if ($null -ne $eng) {
    $res = Await ($eng.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
    foreach ($ln in $res.Lines) {
      $cx = 0; $cy = 0
      $words = @($ln.Words)
      if ($words.Count -gt 0) {
        $br = $words[0].BoundingRect
        $cx = [int][double]$br.X
        $cy = [int][double]$br.Y
      }
      Write-Output ("@$cx,${cy}: " + $ln.Text)
    }
  }
} finally {
  if ($null -ne $stream) { $stream.Dispose() }
}
"""


def _win_ocr_lines(raw_png: bytes, max_lines: int = 45) -> list[str]:
    """Run offline Windows built-in OcrEngine on viewport PNG bytes."""
    if os.name != "nt" or not raw_png:
        return []
    tmp_path = ""
    try:
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
            tf.write(raw_png)
            tmp_path = tf.name
        env = os.environ.copy()
        env["ARROW_OCR_IMG"] = tmp_path
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", _WIN_OCR_PS],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=7,
            env=env,
        )
        if proc.returncode != 0:
            return []
        out = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
        return out[:max_lines]
    except Exception:
        return []
    finally:
        if tmp_path:
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _classify_rgb(r: int, g: int, b: int) -> str:
    hi = max(r, g, b)
    lo = min(r, g, b)
    if hi < 80 or (hi - lo) < 55:
        return ""
    if r >= g + 45 and r >= b + 45:
        return "red"
    if g >= r + 35 and g >= b + 35:
        return "green"
    if r >= 160 and g >= 130 and b < 110:
        return "yellow"
    if b >= r + 35 and b >= g - 15:
        return "cyan" if (g - r) >= 0.55 * max(1, b - r) else "blue"
    if r >= 120 and b >= 120 and g < 110:
        return "purple"
    return ""


def _detect_color_bars(crop_rgb, grid_w: int = 100, grid_h: int = 50) -> list[dict]:
    """Detect horizontal colored UI/HP/energy bars inside the cropped canvas region."""
    from PIL import Image as _PilImage

    resample = getattr(_PilImage, "Resampling", _PilImage).BILINEAR
    small = crop_rgb.resize((grid_w, grid_h), resample=resample)
    px = list(small.getdata())
    bars: list[dict] = []
    for row in range(grid_h):
        off = row * grid_w
        col = 0
        while col < grid_w:
            c = _classify_rgb(*px[off + col])
            if not c:
                col += 1
                continue
            start = col
            while col < grid_w and _classify_rgb(*px[off + col]) == c:
                col += 1
            span = col - start
            if 8 <= span < 90:
                bars.append({
                    "color": c,
                    "y": row,
                    "x0": start,
                    "x1": col,
                })
    merged: list[dict] = []
    for b in bars:
        match = None
        for m in reversed(merged):
            if b["y"] - m["y_end"] > 2:
                break
            if (
                m["color"] == b["color"]
                and abs(m["y_end"] - b["y"]) <= 1
                and abs(m["x0"] - b["x0"]) <= 5
                and abs(m["x1"] - b["x1"]) <= 5
            ):
                match = m
                break
        if match is not None:
            match["y_end"] = b["y"]
            match["x0"] = min(match["x0"], b["x0"])
            match["x1"] = max(match["x1"], b["x1"])
        else:
            merged.append({
                "color": b["color"],
                "y_start": b["y"],
                "y_end": b["y"],
                "x0": b["x0"],
                "x1": b["x1"],
            })
    return [
        {
            "color": m["color"],
            "yPct": round(((m["y_start"] + m["y_end"]) / 2.0) * (100.0 / grid_h)),
            "xRangePct": [m["x0"], m["x1"]],
            "widthPct": m["x1"] - m["x0"],
        }
        for m in merged[:10]
    ]


def _analyze_screenshot_visuals(raw_png: bytes, canvases: list[dict]) -> dict:
    """Build cropped <canvas> (or viewport) ASCII preview and color-bar stats."""
    try:
        from PIL import Image as _PilImage

        im = _PilImage.open(io.BytesIO(raw_png)).convert("RGB")
        iw, ih = im.size
        box = None
        if canvases:
            best = max(canvases, key=lambda c: int(c.get("w", 0)) * int(c.get("h", 0)))
            l = max(0, int(best["x"]))
            t = max(0, int(best["y"]))
            r = min(iw, l + int(best["w"]))
            b = min(ih, t + int(best["h"]))
            if r - l >= 80 and b - t >= 80:
                box = [l, t, r, b]
        crop = im.crop(tuple(box)) if box else im
        cols, rows = (64, 22) if box else (56, 20)
        resample = getattr(_PilImage, "Resampling", _PilImage).BILINEAR
        small_l = crop.convert("L").resize((cols, rows), resample=resample)
        ramp = " .:-=+*#%@"
        scale = (len(ramp) - 1) / 255.0
        px = list(small_l.getdata())
        ascii_lines = [
            "".join(ramp[int(px[r * cols + c] * scale)] for c in range(cols))
            for r in range(rows)
        ]
        out: dict = {
            "asciiScope": "canvas" if box else "viewport",
            "asciiPreview": "\n".join(ascii_lines),
        }
        if box:
            out["canvasBox"] = box
            bars = _detect_color_bars(crop)
            if bars:
                out["colorBars"] = bars
        return out
    except Exception:
        return {}


class _QuietWorkspaceHTTPHandler(http.server.SimpleHTTPRequestHandler):
    def do_GET(self):
        if self.path.split("?", 1)[0] == "/favicon.ico":
            fpath = Path(self.translate_path(self.path))
            if not fpath.is_file():
                self.send_response(204)
                self.end_headers()
                return
        return super().do_GET()

    def log_message(self, *args):
        pass


class _WorkspaceHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


class IsolatedBrowserManager:
    """Thread-pinned Playwright manager running an isolated ephemeral guest browser window."""

    def __init__(self, headless: bool = False, workspace_root: Path | None = None) -> None:
        self._headless = headless
        self._workspace_root = Path(workspace_root).resolve() if workspace_root else None
        self._local_srv = None
        self._local_port = 0
        self._viewport = dict(VIEWPORT)
        self._console_errors: deque[str] = deque(maxlen=60)
        self._console_warnings: deque[str] = deque(maxlen=40)
        self._network_logs: deque[dict] = deque(maxlen=60)
        self._network_errors: deque[str] = deque(maxlen=40)
        self._hooked_page_ids: set[int] = set()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pw-guest")
        self._lock = threading.Lock()
        self._pw = None
        self._browser = None
        self._context = None
        self._page = None
        atexit.register(self.close)

    def _attach_page_listeners(self, page) -> None:
        if page is None:
            return
        pid = id(page)
        if pid in self._hooked_page_ids:
            return
        self._hooked_page_ids.add(pid)

        def _on_pageerror(err) -> None:
            self._console_errors.append(f"[uncaught] {str(err)[:500]}")

        def _on_console(msg) -> None:
            try:
                mtype = (msg.type or "").lower()
                if mtype not in ("error", "warning", "assert"):
                    return
                loc = msg.location or {}
                loc_url = self._mask_url(str(loc.get("url") or ""))
                line_no = loc.get("lineNumber")
                where = f"{loc_url}:{int(line_no) + 1}" if (loc_url and line_no is not None) else loc_url
                txt = (msg.text or "").strip()[:400]
                entry = f"[{mtype}] {txt}" + (f" ({where})" if where else "")
                if mtype == "warning":
                    self._console_warnings.append(entry)
                else:
                    self._console_errors.append(entry)
            except Exception:
                pass

        def _on_request_failed(req) -> None:
            try:
                url = self._mask_url(req.url or "")
                fail = req.failure or "failed"
                self._network_errors.append(f"[net] {req.method} {url} -> {fail}")
                self._network_logs.append({"method": req.method, "url": url[:180], "status": 0, "error": str(fail)[:120], "type": req.resource_type})
            except Exception:
                pass

        def _on_response(resp) -> None:
            try:
                url = self._mask_url(resp.url or "")
                st = int(resp.status or 0)
                req = resp.request
                self._network_logs.append({"method": req.method, "url": url[:180], "status": st, "type": req.resource_type})
                if st >= 400:
                    self._network_errors.append(f"[HTTP {st}] {req.method} {url}")
            except Exception:
                pass

        page.on("pageerror", _on_pageerror)
        page.on("console", _on_console)
        page.on("requestfailed", _on_request_failed)
        page.on("response", _on_response)

    def _ensure_local_server(self) -> int:
        if self._workspace_root is None:
            raise ValueError("Safe Folder is not configured for local preview.")
        if self._local_srv is None:
            handler = partial(_QuietWorkspaceHTTPHandler, directory=str(self._workspace_root))
            self._local_srv = _WorkspaceHTTPServer(("127.0.0.1", 0), handler)
            self._local_port = int(self._local_srv.server_address[1])
            threading.Thread(target=self._local_srv.serve_forever, daemon=True, name="pw-local-srv").start()
        return self._local_port

    def _resolve_target_url(self, raw_url: str) -> str:
        raw = (raw_url or "").strip()
        if not raw:
            raise ValueError("Empty URL or Safe Folder path.")
        if self._workspace_root is not None:
            is_local_scheme = raw.lower().startswith("local://")
            clean_rel = raw[8:] if is_local_scheme else raw
            clean_rel = clean_rel.lstrip("/\\")
            if is_local_scheme or ("://" not in raw):
                candidate = (self._workspace_root / (clean_rel or ".")).resolve()
                try:
                    rel = candidate.relative_to(self._workspace_root)
                except ValueError as exc:
                    raise ValueError(f"Access denied outside safe folder: {raw}") from exc
                if is_local_scheme or candidate.exists() or clean_rel.lower().endswith((".html", ".htm")):
                    if not candidate.exists():
                        raise ValueError(f"Safe Folder path not found: {clean_rel}")
                    port = self._ensure_local_server()
                    rel_url = quote(str(rel).replace("\\", "/"))
                    if candidate.is_dir() and rel_url and not rel_url.endswith("/"):
                        rel_url += "/"
                    return f"http://127.0.0.1:{port}/{rel_url}"
        return _validate_browser_url(raw)

    def _mask_url(self, u: str) -> str:
        if self._local_port and u:
            prefix = f"http://127.0.0.1:{self._local_port}/"
            if u.startswith(prefix):
                return "local://" + u[len(prefix):]
        return u

    def _run(self, fn):
        return self._executor.submit(fn).result(timeout=45)

    def _ensure_page_locked(self):
        from playwright.sync_api import sync_playwright

        if self._pw is None:
            self._pw = sync_playwright().start()
        if self._browser is None or not self._browser.is_connected():
            try:
                self._browser = self._pw.chromium.launch(headless=self._headless)
            except Exception:
                self._browser = self._pw.chromium.launch(channel="msedge", headless=self._headless)
            self._context = None
            self._page = None
        if self._context is None:
            self._context = self._browser.new_context(viewport=self._viewport)
            self._context.add_init_script(_CANVAS_INIT_JS)
            self._context.on("page", self._attach_page_listeners)
            self._page = None
        if self._page is None or self._page.is_closed():
            self._page = self._context.new_page()
            self._page.set_default_timeout(15000)
            self._attach_page_listeners(self._page)
        return self._page

    def _collect_frames_and_text(self, page) -> tuple[dict, str, list[dict]]:
        base = {
            "url": self._mask_url(page.url),
            "title": "",
            "scrollY": 0,
            "textExcerpt": "",
            "elements": [],
        }
        main_body = ""
        main_modals = []
        canvases: list[dict] = []
        canvas_texts: list[dict] = []
        try:
            snap = page.evaluate(_ELEMENT_JS)
            if isinstance(snap, dict):
                base["url"] = self._mask_url(snap.get("url") or page.url)
                base["title"] = snap.get("title") or ""
                base["scrollY"] = snap.get("scrollY") or 0
                base["elements"] = list(snap.get("elements") or [])
                canvases.extend(snap.get("canvases") or [])
                canvas_texts.extend(snap.get("canvasTexts") or [])
                if snap.get("modalText"):
                    main_modals.append(f"[modal] {snap['modalText']}")
                main_body = snap.get("fullText") or snap.get("textExcerpt") or ""
        except Exception:
            pass

        iframe_modals = []
        iframe_texts = []
        merged_elements = list(base["elements"])
        clipped_below = 0

        for frame in page.frames:
            if frame == page.main_frame:
                continue
            try:
                f_url = frame.url or ""
                if not f_url or f_url == "about:blank":
                    continue
                fe = frame.frame_element()
                box = fe.bounding_box()
                if not box or box.get("width", 0) < 20 or box.get("height", 0) < 20:
                    continue
                fsnap = frame.evaluate(_ELEMENT_JS)
                if not isinstance(fsnap, dict):
                    continue
                ox = float(box["x"])
                oy = float(box["y"])
                clip_l = max(0.0, ox)
                clip_r = min(float(self._viewport["width"]), ox + float(box["width"]))
                clip_t = max(0.0, oy)
                clip_b = min(float(self._viewport["height"]), oy + float(box["height"]))

                for cv in (fsnap.get("canvases") or []):
                    cl = max(clip_l, ox + float(cv["x"]))
                    ct = max(clip_t, oy + float(cv["y"]))
                    cr = min(clip_r, ox + float(cv["x"]) + float(cv["w"]))
                    cb = min(clip_b, oy + float(cv["y"]) + float(cv["h"]))
                    if cr - cl >= 40 and cb - ct >= 40:
                        canvases.append({
                            "x": int(round(cl)),
                            "y": int(round(ct)),
                            "w": int(round(cr - cl)),
                            "h": int(round(cb - ct)),
                        })
                for ct_item in (fsnap.get("canvasTexts") or []):
                    gx = int(round(ox + float(ct_item["x"])))
                    gy = int(round(oy + float(ct_item["y"])))
                    if clip_l <= gx < clip_r and clip_t <= gy < clip_b and len(canvas_texts) < 40:
                        canvas_texts.append({"text": ct_item["text"], "x": gx, "y": gy})

                if fsnap.get("modalText"):
                    iframe_modals.append(f"[iframe modal] {fsnap['modalText']}")
                ftxt = (fsnap.get("fullText") or fsnap.get("textExcerpt") or "").strip()
                if ftxt and fsnap.get("modalText"):
                    m_txt = fsnap["modalText"]
                    if m_txt in ftxt:
                        ftxt = ftxt.replace(m_txt, "", 1).strip()
                if ftxt:
                    iframe_texts.append(f"[iframe] {ftxt}")
                for el in (fsnap.get("elements") or []):
                    gx = int(round(ox + el["x"]))
                    gy = int(round(oy + el["y"]))
                    if clip_l <= gx < clip_r and clip_t <= gy < clip_b:
                        merged_elements.append({
                            **el,
                            "x": gx,
                            "y": gy,
                            "inFrame": True,
                        })
                    elif gy >= clip_b:
                        clipped_below += 1
                    if len(merged_elements) >= 75:
                        break
            except Exception:
                continue

        # Prioritize active modals & embedded iframe text before outer page boilerplate
        prioritized_parts = main_modals + iframe_modals + iframe_texts
        if main_body:
            prioritized_parts.append(f"[page] {main_body}")
        full_combined = "\n".join(p for p in prioritized_parts if p).strip()
        base["textExcerpt"] = full_combined[:5000]
        base["totalTextChars"] = len(full_combined)
        if clipped_below:
            base["clippedFrameElementsBelow"] = clipped_below
        if canvas_texts:
            base["canvasTexts"] = canvas_texts[:40]
        base["elements"] = merged_elements[:75]
        return base, full_combined, canvases

    def _live_pages(self) -> list:
        if self._context is None:
            return []
        try:
            return [p for p in self._context.pages if not p.is_closed()]
        except Exception:
            return []

    def _check_new_tab(self, prev_pages: list, cur_page):
        live = self._live_pages()
        prev_ids = {id(p) for p in prev_pages}
        added = [p for p in live if id(p) not in prev_ids]
        if not added:
            return cur_page, False
        new_p = added[-1]
        new_p.set_default_timeout(15000)
        try:
            new_p.wait_for_load_state("domcontentloaded", timeout=5000)
        except Exception:
            pass
        try:
            new_p.bring_to_front()
        except Exception:
            pass
        self._page = new_p
        return new_p, True

    def _tabs_summary(self, active_page) -> list[dict]:
        out = []
        for idx, p in enumerate(self._live_pages()):
            try:
                title = (p.title() or "")[:80]
            except Exception:
                title = ""
            out.append({
                "index": idx,
                "url": self._mask_url(p.url),
                "title": title,
                "active": p == active_page,
            })
        return out

    def _snapshot(self, page) -> dict:
        snap, _, _ = self._collect_frames_and_text(page)
        tabs = self._tabs_summary(page)
        if len(tabs) > 1:
            snap["tabs"] = tabs
            snap["activeTab"] = next((t["index"] for t in tabs if t["active"]), 0)
        if self._console_errors:
            snap["consoleErrors"] = list(self._console_errors)[-8:]
        if self._network_errors:
            snap["networkErrors"] = list(self._network_errors)[-6:]
        return snap

    def read_text(self, start_char: int = 0, max_chars: int = 4500) -> str:
        start = max(0, int(start_char or 0))
        cap = max(200, min(12000, int(max_chars or 4500)))

        def _work():
            page = self._ensure_page_locked()
            snap, full, _ = self._collect_frames_and_text(page)
            end = min(len(full), start + cap)
            return json.dumps({
                "ok": True,
                "url": snap.get("url"),
                "title": snap.get("title"),
                "startChar": start,
                "endChar": end,
                "totalChars": len(full),
                "hasMore": end < len(full),
                "text": full[start:end],
            }, ensure_ascii=False, indent=2)

        return self._run(_work)

    def click_text(self, label: str) -> str:
        target = (label or "").strip()
        if not target:
            raise ValueError("Empty button/link label.")

        def _work():
            page = self._ensure_page_locked()
            prev = self._live_pages()
            frames = [f for f in page.frames if f != page.main_frame] + [page.main_frame]
            last_err = ""
            for frame in frames:
                for loc_fn in (
                    lambda fr: fr.get_by_role("button", name=target),
                    lambda fr: fr.get_by_role("link", name=target),
                    lambda fr: fr.get_by_text(target, exact=False),
                ):
                    try:
                        loc = loc_fn(frame).first
                        if loc.count() == 0:
                            continue
                        loc.scroll_into_view_if_needed(timeout=2000)
                        loc.click(timeout=4000)
                        page.wait_for_timeout(450)
                        page, switched = self._check_new_tab(prev, page)
                        res = {"ok": True, "clickedLabel": target, **self._snapshot(page)}
                        if switched:
                            res["switchedToNewTab"] = True
                        return json.dumps(res, ensure_ascii=False, indent=2)
                    except Exception as exc:
                        last_err = str(exc).splitlines()[0]
                        continue
            return json.dumps({
                "ok": False,
                "error": f"Could not click '{target}'" + (f": {last_err}" if last_err else ""),
                **self._snapshot(page),
            }, ensure_ascii=False, indent=2)

        return self._run(_work)

    def open_page(self, url: str) -> str:
        safe_url = self._resolve_target_url(url)

        def _work():
            page = self._ensure_page_locked()
            page.goto(safe_url, wait_until="domcontentloaded", timeout=20000)
            try:
                page.wait_for_load_state("networkidle", timeout=2500)
            except Exception:
                pass
            return json.dumps({"ok": True, **self._snapshot(page)}, ensure_ascii=False, indent=2)

        return self._run(_work)

    def page_info(self) -> str:
        def _work():
            page = self._ensure_page_locked()
            return json.dumps({"ok": True, **self._snapshot(page)}, ensure_ascii=False, indent=2)

        return self._run(_work)

    def click(self, x: int, y: int, button: str = "left") -> str:
        btn = button if button in ("left", "right", "middle") else "left"

        def _work():
            page = self._ensure_page_locked()
            prev = self._live_pages()
            cx = max(0, min(self._viewport["width"] - 1, int(x)))
            cy = max(0, min(self._viewport["height"] - 1, int(y)))
            page.mouse.click(cx, cy, button=btn)
            page.wait_for_timeout(450)
            page, switched = self._check_new_tab(prev, page)
            res = {"ok": True, "clicked": [cx, cy, btn], **self._snapshot(page)}
            if switched:
                res["switchedToNewTab"] = True
            return json.dumps(res, ensure_ascii=False, indent=2)

        return self._run(_work)

    def move_mouse(self, x: int, y: int) -> str:
        def _work():
            page = self._ensure_page_locked()
            cx = max(0, min(self._viewport["width"] - 1, int(x)))
            cy = max(0, min(self._viewport["height"] - 1, int(y)))
            page.mouse.move(cx, cy)
            page.wait_for_timeout(250)
            return json.dumps({"ok": True, "movedTo": [cx, cy], **self._snapshot(page)}, ensure_ascii=False, indent=2)

        return self._run(_work)

    def manage_tabs(self, action: str = "list", index: int = -1, url: str = "") -> str:
        act = (action or "list").strip().lower()
        safe_url = self._resolve_target_url(url) if (act == "new" and (url or "").strip()) else ""

        def _work():
            page = self._ensure_page_locked()
            live = self._live_pages()
            if act == "list":
                tabs = self._tabs_summary(page)
                return json.dumps({
                    "ok": True,
                    "activeTab": next((t["index"] for t in tabs if t["active"]), 0),
                    "tabs": tabs,
                }, ensure_ascii=False, indent=2)
            if act == "new":
                np = self._context.new_page()
                np.set_default_timeout(15000)
                if safe_url:
                    np.goto(safe_url, wait_until="domcontentloaded", timeout=20000)
                    try:
                        np.wait_for_load_state("networkidle", timeout=2000)
                    except Exception:
                        pass
                np.bring_to_front()
                self._page = np
                return json.dumps({"ok": True, "openedTab": len(self._live_pages()) - 1, **self._snapshot(np)}, ensure_ascii=False, indent=2)
            if act == "switch":
                if not (0 <= int(index) < len(live)):
                    return json.dumps({"ok": False, "error": f"Invalid tab index {index} (0..{max(0, len(live) - 1)})", "tabs": self._tabs_summary(page)})
                target_p = live[int(index)]
                target_p.bring_to_front()
                self._page = target_p
                return json.dumps({"ok": True, "switchedTo": int(index), **self._snapshot(target_p)}, ensure_ascii=False, indent=2)
            if act == "close":
                idx = int(index) if int(index) >= 0 else next((i for i, p in enumerate(live) if p == page), 0)
                if not (0 <= idx < len(live)):
                    return json.dumps({"ok": False, "error": f"Invalid tab index {index}", "tabs": self._tabs_summary(page)})
                victim = live[idx]
                try:
                    victim.close()
                except Exception:
                    pass
                rem = self._live_pages()
                if not rem:
                    self._page = None
                    return json.dumps({"ok": True, "closedTab": idx, "tabs": []})
                if victim == page or self._page is None or self._page.is_closed():
                    self._page = rem[min(idx, len(rem) - 1)]
                    try:
                        self._page.bring_to_front()
                    except Exception:
                        pass
                return json.dumps({"ok": True, "closedTab": idx, **self._snapshot(self._page)}, ensure_ascii=False, indent=2)
            return json.dumps({"ok": False, "error": f"Unknown action '{act}'. Use list, new, switch, or close."})

        return self._run(_work)

    def type_text(self, text: str, press_enter: bool = False) -> str:
        def _work():
            page = self._ensure_page_locked()
            page.keyboard.type(str(text or ""), delay=15)
            if press_enter:
                page.keyboard.press("Enter")
                page.wait_for_timeout(500)
            return json.dumps({"ok": True, "typedChars": len(str(text or "")), **self._snapshot(page)}, ensure_ascii=False, indent=2)

        return self._run(_work)

    def press_key(self, key: str) -> str:
        allowed = (str(key or "Enter").strip())[:32] or "Enter"

        def _work():
            page = self._ensure_page_locked()
            page.keyboard.press(allowed)
            page.wait_for_timeout(350)
            return json.dumps({"ok": True, "pressed": allowed, **self._snapshot(page)}, ensure_ascii=False, indent=2)

        return self._run(_work)

    def scroll(self, direction: str = "down", amount: int = 500, x: int = -1, y: int = -1) -> str:
        d = (direction or "down").lower().strip()
        amt = max(50, min(3000, abs(int(amount or 500))))
        dx, dy = 0, amt
        if d == "up":
            dx, dy = 0, -amt
        elif d == "left":
            dx, dy = -amt, 0
        elif d == "right":
            dx, dy = amt, 0

        def _work():
            page = self._ensure_page_locked()
            if x >= 0 and y >= 0:
                mx = max(0, min(self._viewport["width"] - 1, int(x)))
                my = max(0, min(self._viewport["height"] - 1, int(y)))
                page.mouse.move(mx, my)
            page.mouse.wheel(dx, dy)
            page.wait_for_timeout(300)
            return json.dumps({"ok": True, "scrolled": [dx, dy], **self._snapshot(page)}, ensure_ascii=False, indent=2)

        return self._run(_work)

    def devtools(
        self,
        action: str = "errors",
        expr: str = "",
        width: int = 0,
        height: int = 0,
        clear: bool = False,
    ) -> str:
        act = (action or "errors").strip().lower()

        def _work():
            page = self._ensure_page_locked()
            if act in ("errors", "console", "network", "requests"):
                page.wait_for_timeout(60)
            if act in ("errors", "console"):
                out = {
                    "ok": True,
                    "url": self._mask_url(page.url),
                    "viewport": dict(self._viewport),
                    "consoleErrors": list(self._console_errors),
                    "consoleWarnings": list(self._console_warnings),
                    "networkErrors": list(self._network_errors),
                }
                if clear:
                    self._console_errors.clear()
                    self._console_warnings.clear()
                    self._network_errors.clear()
                return json.dumps(out, ensure_ascii=False, indent=2)

            if act in ("network", "requests"):
                out = {
                    "ok": True,
                    "requests": list(self._network_logs)[-40:],
                    "networkErrors": list(self._network_errors),
                }
                if clear:
                    self._network_logs.clear()
                    self._network_errors.clear()
                return json.dumps(out, ensure_ascii=False, indent=2)

            if act in ("viewport", "resize", "emulate"):
                vw = max(320, min(1920, int(width or self._viewport["width"])))
                vh = max(320, min(1200, int(height or self._viewport["height"])))
                self._viewport = {"width": vw, "height": vh}
                page.set_viewport_size(self._viewport)
                page.wait_for_timeout(250)
                return json.dumps({"ok": True, "viewport": dict(self._viewport), **self._snapshot(page)}, ensure_ascii=False, indent=2)

            if act in ("eval", "console_eval"):
                code = (expr or "").strip()
                if not code:
                    return json.dumps({"ok": False, "error": "expr is required for console_eval"})
                try:
                    try:
                        val = page.evaluate(f"() => {{ return ({code}); }}")
                    except Exception:
                        val = page.evaluate(f"() => {{ {code} }}")
                    encoded = json.dumps({"ok": True, "result": val, "consoleErrors": list(self._console_errors)[-5:]}, ensure_ascii=False, indent=2, default=str)
                    return encoded[:7000]
                except Exception as exc:
                    return json.dumps({"ok": False, "error": str(exc)[:600], "consoleErrors": list(self._console_errors)[-5:]}, ensure_ascii=False, indent=2)

            if act in ("styles", "inspect", "layout"):
                sel = (expr or "body").strip()
                info = page.evaluate("""(sel) => {
                  const els = Array.from(document.querySelectorAll(sel)).slice(0, 8);
                  if (!els.length) return { found: 0, elements: [] };
                  const vw = window.innerWidth, vh = window.innerHeight;
                  return {
                    found: els.length,
                    viewport: { width: vw, height: vh },
                    elements: els.map((el) => {
                      const r = el.getBoundingClientRect();
                      const st = window.getComputedStyle(el);
                      return {
                        tag: el.tagName.toLowerCase(),
                        id: el.id || '',
                        className: typeof el.className === 'string' ? el.className : '',
                        text: (el.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 80),
                        rect: { x: Math.round(r.left), y: Math.round(r.top), right: Math.round(r.right), bottom: Math.round(r.bottom), width: Math.round(r.width), height: Math.round(r.height) },
                        inViewport: r.bottom > 0 && r.top < vh && r.right > 0 && r.left < vw,
                        styles: {
                          display: st.display,
                          visibility: st.visibility,
                          position: st.position,
                          zIndex: st.zIndex,
                          fontSize: st.fontSize,
                          color: st.color,
                          backgroundColor: st.backgroundColor,
                          overflow: st.overflow,
                        },
                      };
                    }),
                  };
                }""", sel)
                return json.dumps({"ok": True, "selector": sel, **info}, ensure_ascii=False, indent=2)

            if act == "cdp":
                raw = (expr or "").strip()
                method, sep, raw_params = raw.partition("|")
                method = method.strip()
                allowed_prefixes = ("Performance.", "Page.getLayoutMetrics", "DOM.getDocument", "DOM.querySelector", "CSS.", "Runtime.")
                if not method or not any(method.startswith(p) for p in allowed_prefixes):
                    return json.dumps({"ok": False, "error": f"Allowed CDP methods/domains: {', '.join(allowed_prefixes)}"})
                params = json.loads(raw_params) if (sep and raw_params.strip()) else {}
                cdp = self._context.new_cdp_session(page)
                try:
                    res = cdp.send(method, params)
                    return json.dumps({"ok": True, "method": method, "result": res}, ensure_ascii=False, indent=2, default=str)[:7000]
                finally:
                    try:
                        cdp.detach()
                    except Exception:
                        pass

            return json.dumps({"ok": False, "error": f"Unknown devtools action '{act}'. Use errors, console_eval, styles, network, viewport, or cdp."})

        return self._run(_work)

    def screenshot_bytes(self) -> tuple[bytes, str]:
        def _work():
            page = self._ensure_page_locked()
            raw = page.screenshot(type="png")
            snap, _, canvases = self._collect_frames_and_text(page)
            payload = {"ok": True, **snap}
            visuals = _analyze_screenshot_visuals(raw, canvases)
            if visuals:
                payload.update(visuals)
            ocr_lines = _win_ocr_lines(raw)
            if ocr_lines:
                payload["ocrLines"] = ocr_lines
            return raw, json.dumps(payload, ensure_ascii=False, indent=2)

        return self._run(_work)

    def close(self) -> str:
        def _work():
            for obj_name in ("_page", "_context", "_browser"):
                obj = getattr(self, obj_name, None)
                if obj is not None:
                    try:
                        obj.close()
                    except Exception:
                        pass
                    setattr(self, obj_name, None)
            if self._pw is not None:
                try:
                    self._pw.stop()
                except Exception:
                    pass
                self._pw = None
            if self._local_srv is not None:
                try:
                    self._local_srv.shutdown()
                    self._local_srv.server_close()
                except Exception:
                    pass
                self._local_srv = None
                self._local_port = 0
            self._console_errors.clear()
            self._console_warnings.clear()
            self._network_logs.clear()
            self._network_errors.clear()
            self._hooked_page_ids.clear()
            return json.dumps({"ok": True, "closed": True})

        try:
            if threading.current_thread().name.startswith("pw-guest"):
                return _work()
            return self._executor.submit(_work).result(timeout=10)
        except Exception:
            return json.dumps({"ok": True, "closed": True})
