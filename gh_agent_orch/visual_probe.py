"""Zero-dependency headless Chrome/Chromium CDP probe for Stage 4C visual & usability checks."""

from __future__ import annotations

import base64
from dataclasses import asdict, dataclass, field
import functools
import hashlib
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import struct
import subprocess
import tempfile
import threading
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import urlopen


_DOM_AUDIT_JS = r"""
(() => {
  const isVisible = (el) => {
    const cs = window.getComputedStyle(el);
    if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') === 0) {
      return false;
    }
    const r = el.getBoundingClientRect();
    return r.width > 0.5 && r.height > 0.5;
  };

  const describe = (el) => {
    const tag = el.tagName.toLowerCase();
    const id = el.id ? '#' + el.id : '';
    const cls = typeof el.className === 'string' && el.className.trim()
      ? '.' + el.className.trim().split(/\s+/).slice(0, 2).join('.')
      : '';
    const txt = (el.innerText || el.getAttribute('aria-label') || el.getAttribute('alt') || '')
      .replace(/\s+/g, ' ')
      .trim()
      .slice(0, 40);
    return `${tag}${id}${cls}${txt ? `("${txt}")` : ''}`;
  };

  const vw = document.documentElement.clientWidth || window.innerWidth;
  const vh = window.innerHeight;
  const scrollW = document.documentElement.scrollWidth;
  const horizontal_overflow = scrollW > vw + 1
    ? { scroll_width: Math.round(scrollW), client_width: Math.round(vw), delta_px: Math.round(scrollW - vw) }
    : null;

  const broken_images = [];
  for (const img of document.querySelectorAll('img')) {
    if (!img.complete || img.naturalWidth === 0) {
      broken_images.push({
        element: describe(img),
        src: img.getAttribute('src') || '',
      });
    }
  }

  const interactiveSel = 'a, button, input, select, textarea, [role="button"]';
  const interactives = Array.from(document.querySelectorAll(interactiveSel)).filter(isVisible);

  const overlapping_interactive = [];
  for (let i = 0; i < interactives.length; i++) {
    const a = interactives[i];
    const ra = a.getBoundingClientRect();
    for (let j = i + 1; j < interactives.length; j++) {
      const b = interactives[j];
      if (a.contains(b) || b.contains(a)) continue;
      const rb = b.getBoundingClientRect();
      const ix = Math.max(0, Math.min(ra.right, rb.right) - Math.max(ra.left, rb.left));
      const iy = Math.max(0, Math.min(ra.bottom, rb.bottom) - Math.max(ra.top, rb.top));
      const area = ix * iy;
      if (area >= 16) {
        overlapping_interactive.push({
          a: describe(a),
          b: describe(b),
          overlap_px: [Math.round(ix), Math.round(iy)],
          area_px2: Math.round(area),
        });
      }
      if (overlapping_interactive.length >= 15) break;
    }
    if (overlapping_interactive.length >= 15) break;
  }

  const offscreen_controls = [];
  for (const el of interactives) {
    const r = el.getBoundingClientRect();
    if (r.right > vw + 1 || r.left < -1) {
      offscreen_controls.push({
        element: describe(el),
        left: Math.round(r.left),
        right: Math.round(r.right),
        viewport_width: Math.round(vw),
      });
    }
    if (offscreen_controls.length >= 15) break;
  }

  const clipped_text = [];
  for (const el of document.querySelectorAll('h1,h2,h3,h4,p,a,button,span,div,label,li,td,th')) {
    if (!isVisible(el)) continue;
    const cs = window.getComputedStyle(el);
    const clipsX = cs.overflowX === 'hidden' || cs.overflowX === 'clip';
    const clipsY = cs.overflowY === 'hidden' || cs.overflowY === 'clip';
    if (!clipsX && !clipsY) continue;
    const text = (el.textContent || '').replace(/\s+/g, ' ').trim();
    if (!text) continue;
    const ow = clipsX && el.scrollWidth > el.clientWidth + 2;
    const oh = clipsY && el.scrollHeight > el.clientHeight + 2;
    if (ow || oh) {
      clipped_text.push({
        element: describe(el),
        scroll: [Math.round(el.scrollWidth), Math.round(el.scrollHeight)],
        client: [Math.round(el.clientWidth), Math.round(el.clientHeight)],
      });
    }
    if (clipped_text.length >= 15) break;
  }

  const misaligned_siblings = [];
  for (const container of document.querySelectorAll('header, nav, [role="toolbar"], div, section, ul')) {
    if (!isVisible(container)) continue;
    const cs = window.getComputedStyle(container);
    const isRowFlex = cs.display.includes('flex') && cs.flexDirection.startsWith('row');
    const isGrid = cs.display.includes('grid');
    if (!isRowFlex && !isGrid) continue;
    const children = Array.from(container.children).filter(
      (c) => isVisible(c) && (c.matches(interactiveSel) || c.querySelector(interactiveSel) || c.tagName === 'LI')
    );
    if (children.length < 2) continue;
    const rects = children.map((c) => ({ el: c, r: c.getBoundingClientRect() }));
    // Compare siblings on the same horizontal band (or all items in a nowrap flex row).
    const sameRow = isRowFlex && cs.flexWrap === 'nowrap';
    const band = [rects[0]];
    for (let i = 1; i < rects.length; i++) {
      const a = rects[0].r;
      const b = rects[i].r;
      const overlapY = Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top);
      if (sameRow || overlapY > 0) band.push(rects[i]);
    }
    if (band.length < 2) continue;
    const centers = band.map((x) => x.r.top + x.r.height / 2);
    const drift = Math.max(...centers) - Math.min(...centers);
    if (drift > 4) {
      misaligned_siblings.push({
        container: describe(container),
        drift_px: Math.round(drift),
        items: band.map((x) => ({
          element: describe(x.el),
          center_y: Math.round(x.r.top + x.r.height / 2),
        })),
      });
    }
    if (misaligned_siblings.length >= 10) break;
  }

  return {
    viewport: { width: Math.round(vw), height: Math.round(vh) },
    title: document.title || '',
    horizontal_overflow,
    broken_images,
    overlapping_interactive,
    clipped_text,
    offscreen_controls,
    misaligned_siblings,
  };
})()
"""


@dataclass
class VisualCapture:
    label: str  # "after" | "before"
    route: str
    viewport: str  # e.g. "1280x800"
    screenshot_path: str
    dom_audit: dict[str, Any] = field(default_factory=dict)
    console_errors: list[str] = field(default_factory=list)
    page_errors: list[str] = field(default_factory=list)

    @property
    def defect_count(self) -> int:
        a = self.dom_audit
        n = 1 if a.get("horizontal_overflow") else 0
        for k in (
            "broken_images",
            "overlapping_interactive",
            "clipped_text",
            "offscreen_controls",
            "misaligned_siblings",
        ):
            n += len(a.get(k) or [])
        n += len(self.console_errors) + len(self.page_errors)
        return n


@dataclass
class VisualProbeReport:
    ok: bool
    browser_bin: str
    captures: list[VisualCapture] = field(default_factory=list)
    error: str | None = None

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "browser_bin": self.browser_bin,
            "error": self.error,
            "captures": [
                {
                    **asdict(c),
                    "defect_count": c.defect_count,
                }
                for c in self.captures
            ],
        }


def _find_browser(configured: str = "") -> str:
    candidates = [configured] if configured else []
    candidates.extend(["google-chrome", "chromium", "chromium-browser", "/snap/bin/chromium"])
    for cand in candidates:
        if not cand:
            continue
        p = Path(cand)
        if p.is_absolute() and p.exists() and os.access(p, os.X_OK):
            return str(p)
        resolved = shutil.which(cand)
        if resolved:
            return resolved
    raise FileNotFoundError(
        "No headless Chrome/Chromium binary found (checked google-chrome, chromium, chromium-browser, /snap/bin/chromium)"
    )


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _kill_proc_group(proc: subprocess.Popen[Any] | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGTERM)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(pgid, signal.SIGKILL)
            proc.wait(timeout=5)
    except ProcessLookupError:
        pass
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _wait_http_ready(url: str, timeout_s: float) -> None:
    deadline = time.monotonic() + timeout_s
    last_err = ""
    while time.monotonic() < deadline:
        try:
            with urlopen(url, timeout=2) as resp:
                if resp.status < 500:
                    return
                last_err = f"HTTP {resp.status}"
        except HTTPError as exc:
            if exc.code < 500:
                return
            last_err = f"HTTP {exc.code}"
        except (URLError, OSError, TimeoutError) as exc:
            last_err = str(exc)
        time.sleep(0.2)
    raise TimeoutError(f"Timed out waiting for {url} after {timeout_s:.1f}s (last: {last_err})")


class _QuietHandler(SimpleHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        super().do_GET()

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return


def _start_static_server(root: Path) -> tuple[ThreadingHTTPServer, threading.Thread, str]:
    handler = functools.partial(_QuietHandler, directory=str(root))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = int(server.server_address[1])
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server, t, f"http://127.0.0.1:{port}"


class _CDPClient:
    """Minimal RFC-6455 WebSocket client for localhost Chrome DevTools Protocol."""

    def __init__(self, ws_url: str, timeout: float = 20.0) -> None:
        parsed = urlparse(ws_url)
        if parsed.scheme != "ws":
            raise ValueError(f"Unsupported CDP scheme: {ws_url}")
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._sock.settimeout(timeout)
        key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self._sock.sendall(req.encode("ascii"))

        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise ConnectionError("CDP WebSocket handshake closed early")
            buf += chunk
        header_bytes, self._buf = buf.split(b"\r\n\r\n", 1)
        header_text = header_bytes.decode("latin-1")
        status_line = header_text.splitlines()[0] if header_text else ""
        if " 101 " not in status_line:
            raise ConnectionError(f"CDP WebSocket handshake rejected: {status_line}")
        expected_accept = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")
        if expected_accept.lower() not in header_text.lower():
            raise ConnectionError("CDP WebSocket Sec-WebSocket-Accept mismatch")

        self._next_id = 1
        self.events: list[dict[str, Any]] = []

    def close(self) -> None:
        try:
            self._send_frame(0x8, b"")
        except Exception:
            pass
        try:
            self._sock.close()
        except Exception:
            pass

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise ConnectionError("CDP WebSocket connection closed")
            self._buf += chunk
        out = self._buf[:n]
        self._buf = self._buf[n:]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        header = bytearray([0x80 | (opcode & 0x0F)])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        mask = secrets.token_bytes(4)
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def _recv_message(self) -> dict[str, Any] | None:
        fragments: list[bytes] = []
        current_opcode: int | None = None
        while True:
            b0, b1 = self._read_exact(2)
            fin = bool(b0 & 0x80)
            opcode = b0 & 0x0F
            masked = bool(b1 & 0x80)
            length = b1 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            mask = self._read_exact(4) if masked else b""
            data = self._read_exact(length) if length else b""
            if masked:
                data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))

            if opcode == 0x8:  # close
                return None
            if opcode == 0x9:  # ping
                self._send_frame(0xA, data)
                continue
            if opcode == 0xA:  # pong
                continue

            if opcode != 0x0:
                current_opcode = opcode
                fragments = [data]
            else:
                fragments.append(data)

            if fin:
                if current_opcode == 0x1:
                    return json.loads(b"".join(fragments).decode("utf-8"))
                fragments = []
                current_opcode = None

    def call(self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 30.0) -> dict[str, Any]:
        msg_id = self._next_id
        self._next_id += 1
        payload: dict[str, Any] = {"id": msg_id, "method": method}
        if params is not None:
            payload["params"] = params
        self._send_frame(0x1, json.dumps(payload).encode("utf-8"))
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"CDP call {method} timed out after {timeout:.1f}s")
            self._sock.settimeout(remaining)
            msg = self._recv_message()
            if msg is None:
                raise ConnectionError(f"CDP closed while awaiting {method}")
            if msg.get("id") == msg_id:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} error: {msg['error']}")
                return msg.get("result") or {}
            if "method" in msg:
                self.events.append(msg)

    def wait_event(self, event_name: str, *, timeout: float = 20.0) -> dict[str, Any] | None:
        for i, evt in enumerate(self.events):
            if evt.get("method") == event_name:
                return self.events.pop(i)
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            self._sock.settimeout(remaining)
            try:
                msg = self._recv_message()
            except (socket.timeout, TimeoutError):
                return None
            if msg is None:
                return None
            if msg.get("method") == event_name:
                return msg
            if "method" in msg:
                self.events.append(msg)


def _route_slug(route: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "-", route.strip("/")).strip("-").lower()
    return s or "root"


def _drain_errors(events: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    console_errs: list[str] = []
    page_errs: list[str] = []
    for evt in events:
        method = evt.get("method")
        params = evt.get("params") or {}
        if method == "Runtime.consoleAPICalled" and params.get("type") == "error":
            parts = []
            for arg in params.get("args") or []:
                val = arg.get("value")
                desc = arg.get("description")
                if val is not None:
                    parts.append(str(val))
                elif desc:
                    parts.append(str(desc))
            console_errs.append(" ".join(parts) or "console.error")
        elif method == "Runtime.exceptionThrown":
            details = params.get("exceptionDetails") or {}
            exc_obj = details.get("exception") or {}
            txt = exc_obj.get("description") or details.get("text") or "Uncaught exception"
            page_errs.append(str(txt)[:400])
        elif method == "Log.entryAdded":
            entry = params.get("entry") or {}
            if entry.get("level") == "error":
                src = entry.get("source") or "log"
                txt = entry.get("text") or "error"
                url = entry.get("url") or ""
                suffix = f" ({url})" if url else ""
                console_errs.append(f"[{src}] {txt}{suffix}"[:400])
    return console_errs, page_errs


def _get_page_ws_url(cdp_port: int, timeout_s: float = 15.0) -> str:
    deadline = time.monotonic() + timeout_s
    last_err = ""
    while time.monotonic() < deadline:
        try:
            with urlopen(f"http://127.0.0.1:{cdp_port}/json/list", timeout=2) as resp:
                targets = json.loads(resp.read().decode("utf-8"))
            for t in targets:
                if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                    return str(t["webSocketDebuggerUrl"])
            last_err = "no page target yet"
        except Exception as exc:
            last_err = str(exc)
        time.sleep(0.15)
    raise TimeoutError(f"CDP target unavailable on port {cdp_port}: {last_err}")


def run_visual_probe(
    worktree: Path,
    out_dir: Path,
    *,
    label: str = "after",
    routes: tuple[str, ...] = ("/",),
    viewports: tuple[tuple[int, int], ...] = ((1280, 800), (390, 844)),
    serve_command: str = "",
    target_url: str = "",
    ready_timeout_s: int = 30,
    browser_bin: str = "",
    settle_s: float = 0.3,
) -> VisualProbeReport:
    """Serve worktree (or connect to target_url), audit DOM & capture PNG screenshots via CDP."""
    resolved_browser = ""
    out_dir.mkdir(parents=True, exist_ok=True)
    server_proc: subprocess.Popen[Any] | None = None
    static_server: ThreadingHTTPServer | None = None
    chrome_proc: subprocess.Popen[Any] | None = None
    cdp: _CDPClient | None = None
    profile_dir: Path | None = None

    try:
        resolved_browser = _find_browser(browser_bin)

        if target_url:
            base_url = target_url.rstrip("/")
        elif serve_command.strip():
            app_port = _pick_free_port()
            cmd_str = serve_command.replace("{port}", str(app_port))
            server_proc = subprocess.Popen(
                cmd_str,
                cwd=str(worktree),
                shell=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            base_url = f"http://127.0.0.1:{app_port}"
            first_route = routes[0] if routes else "/"
            if not first_route.startswith("/"):
                first_route = "/" + first_route
            _wait_http_ready(base_url + first_route, float(ready_timeout_s))
        else:
            static_server, _, base_url = _start_static_server(worktree)

        cdp_port = _pick_free_port()
        profile_dir = Path(tempfile.mkdtemp(prefix="gh-orch-cdp-"))
        chrome_cmd = [
            resolved_browser,
            "--headless=new",
            "--disable-gpu",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-background-networking",
            "--no-first-run",
            f"--remote-debugging-port={cdp_port}",
            "--remote-allow-origins=*",
            f"--user-data-dir={profile_dir}",
            "about:blank",
        ]
        chrome_proc = subprocess.Popen(
            chrome_cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        ws_url = _get_page_ws_url(cdp_port, timeout_s=15.0)
        cdp = _CDPClient(ws_url, timeout=25.0)
        cdp.call("Page.enable")
        cdp.call("Runtime.enable")
        cdp.call("Log.enable")

        captures: list[VisualCapture] = []
        for route in routes:
            norm_route = route if route.startswith("/") else "/" + route
            url = base_url + norm_route
            slug = _route_slug(norm_route)
            for width, height in viewports:
                vp_label = f"{width}x{height}"
                cdp.events.clear()
                cdp.call(
                    "Emulation.setDeviceMetricsOverride",
                    {
                        "width": int(width),
                        "height": int(height),
                        "deviceScaleFactor": 1,
                        "mobile": width < 600,
                    },
                )
                cdp.call("Page.navigate", {"url": url})
                cdp.wait_event("Page.loadEventFired", timeout=20.0)
                if settle_s > 0:
                    time.sleep(settle_s)
                eval_res = cdp.call(
                    "Runtime.evaluate",
                    {"expression": _DOM_AUDIT_JS, "returnByValue": True},
                )
                dom_audit = (eval_res.get("result") or {}).get("value") or {}
                console_errs, page_errs = _drain_errors(cdp.events)
                shot_res = cdp.call(
                    "Page.captureScreenshot",
                    {"format": "png", "captureBeyondViewport": False},
                )
                png_bytes = base64.b64decode(shot_res["data"])
                png_path = out_dir / f"{label}-{slug}-{vp_label}.png"
                png_path.write_bytes(png_bytes)
                captures.append(
                    VisualCapture(
                        label=label,
                        route=norm_route,
                        viewport=vp_label,
                        screenshot_path=str(png_path),
                        dom_audit=dom_audit,
                        console_errors=console_errs,
                        page_errors=page_errs,
                    )
                )

        return VisualProbeReport(ok=True, browser_bin=resolved_browser, captures=captures)
    except Exception as exc:
        return VisualProbeReport(
            ok=False,
            browser_bin=resolved_browser,
            captures=[],
            error=f"{type(exc).__name__}: {exc}",
        )
    finally:
        if cdp is not None:
            cdp.close()
        _kill_proc_group(chrome_proc)
        _kill_proc_group(server_proc)
        if static_server is not None:
            try:
                static_server.shutdown()
                static_server.server_close()
            except Exception:
                pass
        if profile_dir is not None and profile_dir.exists():
            shutil.rmtree(profile_dir, ignore_errors=True)
