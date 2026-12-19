"""Loopback shell (the OBS Browser Source URL) and auth relay for the Office
page. Both bind 127.0.0.1 only. The relay adds the read-only X-Api-Key the
page needs, so no key ever sits in the OBS scene or a URL. It also injects a
small probe into the Office HTML that reports page fps and the WebGL
renderer, which is how the bench proves the page runs on the GPU."""
import json
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PROBE_JS = r"""
(function () {
  var frames = 0, last = performance.now(), errors = 0, renderer = "";
  // The page's own connection pill (the Office sets data-state on #conn). A page can
  // draw 30 fps of an empty scene while it is stuck "connecting".
  function connState() { var el = document.getElementById("conn"); return el ? String(el.getAttribute("data-state") || "") : ""; }
  try {
    var c = document.createElement("canvas");
    var gl = c.getContext("webgl2") || c.getContext("webgl");
    var ext = gl && gl.getExtension("WEBGL_debug_renderer_info");
    renderer = ext ? gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) : (gl ? "webgl-no-debug-info" : "no-webgl");
  } catch (e) { renderer = "error:" + e; }
  window.addEventListener("error", function () { errors++; });
  function tick(now) {
    frames++;
    if (now - last >= 2000) {
      var body = JSON.stringify({fps: frames * 1000 / (now - last), renderer: renderer, errors: errors, conn: connState()});
      try { fetch("/__aw/report", {method: "POST", body: body, keepalive: true}); } catch (e) {}
      frames = 0; last = now;
    }
    requestAnimationFrame(tick);
  }
  requestAnimationFrame(tick);
})();
"""

SHELL_HTML = """<!doctype html><meta charset="utf-8"><title>aw-obs-shell</title>
<style>html,body{margin:0;height:100%;background:#000;overflow:hidden}
iframe{border:0;width:100vw;height:100vh;display:block}
#cover{position:fixed;inset:0;background:#000;color:#9ab;font:28px sans-serif;
display:none;align-items:center;justify-content:center}</style>
<iframe id="f" src="__PAGE__"></iframe><div id="cover">Reconnecting...</div>
<script>
setInterval(function(){fetch("/__aw/health").then(function(r){return r.json()}).then(function(h){
document.getElementById("cover").style.display=h.cover?"flex":"none"}).catch(function(){})},3000);
</script>"""


class Stats:
    """Shared between the relay, the shell and the control server."""

    def __init__(self):
        self.lock = threading.Lock()
        self.reports = []          # (ts, fps)
        self.renderer = ""
        self.page_errors = 0
        self.conn_state = ""       # the page's own connection pill, "" when it has none
        self.upstream = []         # (ts, status)
        self.denied = []           # (ts, path, status) of page upstream 401/403
        self.audio_up = []         # (ts, status) of audio upstream answers (never the page layer)
        self.audio_denied = []     # (ts, path, status) of audio upstream 401/403
        self.audio_error = ""
        self.refused = {}          # path -> status: a refusal stays EVIDENCE until that path succeeds or OBS restarts
        self.audio_refused = {}
        self.last_ok = 0.0
        self.ok_total = 0          # successful upstream requests since the page was (re)loaded
        self.last_error = ""
        self.last_ping = 0.0       # the shell page's own 3 s poll: proves CEF is alive

    def reset(self):
        with self.lock:
            self.reports, self.upstream, self.denied = [], [], []
            self.audio_up, self.audio_denied, self.audio_error = [], [], ""
            self.refused, self.audio_refused = {}, {}
            self.renderer, self.page_errors, self.last_ok, self.last_error = "", 0, 0.0, ""
            self.conn_state = ""
            self.ok_total = 0
            self.last_ping = 0.0

    def clear_refusals(self):
        """OBS (re)started: what was refused before is no longer evidence about this run."""
        with self.lock:
            self.refused, self.audio_refused = {}, {}

    def record_report(self, fps, renderer, errors, conn=""):
        with self.lock:
            self.reports.append((time.time(), float(fps)))
            self.reports = self.reports[-600:]
            self.renderer = str(renderer)[:200]
            self.page_errors = int(errors)
            self.conn_state = str(conn or "")[:40]

    def record_ping(self):
        with self.lock:
            self.last_ping = time.time()

    def record_upstream(self, status, error="", path=""):
        with self.lock:
            now = time.time()
            self.upstream.append((now, status))
            self.upstream = [u for u in self.upstream if now - u[0] < 120]
            if status in (401, 403):
                self.denied.append((now, str(path)[:80], status))
                if path:
                    self.refused[str(path)[:80]] = status
            elif 200 <= status < 400 and path:
                self.refused.pop(str(path)[:80], None)
            self.denied = [d for d in self.denied if now - d[0] < 120][-50:]
            if 200 <= status < 400:
                self.last_ok = now
                self.ok_total += 1
            else:
                self.last_error = error or ("upstream %s" % status)

    def record_audio(self, status, error="", path=""):
        """An answer from the audio upstream. Kept apart from ``record_upstream``: a
        failing radio must not mark the page layer failed (or hide a failing page)."""
        with self.lock:
            now = time.time()
            self.audio_up.append((now, status))
            self.audio_up = [u for u in self.audio_up if now - u[0] < 120]
            if status in (401, 403):
                self.audio_denied.append((now, str(path)[:80], status))
                if path:
                    self.audio_refused[str(path)[:80]] = status
            elif 200 <= status < 400 and path:
                self.audio_refused.pop(str(path)[:80], None)
            self.audio_denied = [d for d in self.audio_denied if now - d[0] < 120][-50:]
            if not 200 <= status < 400:
                self.audio_error = error or ("audio upstream %s" % status)

    def snapshot(self, window=60.0):
        with self.lock:
            now = time.time()
            recent = [f for t, f in self.reports if now - t <= window]
            ups = [s for t, s in self.upstream if now - t <= window]
            return {
                "renderer": self.renderer,
                "page_fps": round(sum(recent) / len(recent), 2) if recent else None,
                "page_fps_min": round(min(recent), 2) if recent else None,
                "page_reports": len(recent),
                "last_report_age_s": round(now - self.reports[-1][0], 1) if self.reports else None,
                "page_errors": self.page_errors,
                "conn_state": self.conn_state,
                "upstream_ok_total": self.ok_total,
                "upstream_ok": sum(1 for s in ups if 200 <= s < 400),
                "upstream_bad": sum(1 for s in ups if not 200 <= s < 400),
                "denied_paths": sorted({p for t, p, c in self.denied if now - t <= 120.0 and p and c == 403}
                                       | {p for p, c in self.refused.items() if c == 403}),
                "rejected_paths": sorted({p for t, p, c in self.denied if now - t <= 120.0 and p and c == 401}
                                         | {p for p, c in self.refused.items() if c == 401}),
                "audio_upstream_ok": sum(1 for t, c in self.audio_up if now - t <= window and 200 <= c < 400),
                "audio_upstream_bad": sum(1 for t, c in self.audio_up if now - t <= window and not 200 <= c < 400),
                "audio_denied_paths": sorted({p for t, p, c in self.audio_denied if now - t <= 120.0 and p and c == 403}
                                             | {p for p, c in self.audio_refused.items() if c == 403}),
                "audio_rejected_paths": sorted({p for t, p, c in self.audio_denied if now - t <= 120.0 and p and c == 401}
                                               | {p for p, c in self.audio_refused.items() if c == 401}),
                "audio_last_error": self.audio_error,
                "last_ok_age_s": round(now - self.last_ok, 1) if self.last_ok else None,
                "last_error": self.last_error,
                "shell_ping_age_s": round(now - self.last_ping, 1) if self.last_ping else None,
            }


def inject_probe(html):
    tag = b"<script src=\"/__aw/probe.js\"></script>"
    low = html.lower()
    i = low.find(b"<head>")
    if i >= 0:
        i += len(b"<head>")
        return html[:i] + tag + html[i:]
    return tag + html


AUDIO_PREFIX = "/api/apps/dj/"


def is_audio_path(raw_path):
    """True for a request path under the DJ prefix. Dot segments are decided by the caller."""
    return raw_path.split("?")[0].startswith(AUDIO_PREFIX)


def make_relay(stats, upstream_base, read_key, port, audio_base="", read_audio_key=None):
    """``audio_base`` (with ``read_audio_key``) is the optional second upstream: only a GET
    under /api/apps/dj/ goes there, with the audio key. Each key goes to its own upstream
    only. Without ``audio_base`` every path goes to ``upstream_base`` as before."""
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_a):
            pass

        def _send(self, code, body=b"", ctype="text/plain"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def _audio_gate(self, method):
            """None when the request is not an audio-upstream one; else True once it is
            answered here (405/400) and False to go on proxying to the audio upstream."""
            if not audio_base or not is_audio_path(self.path):
                return None
            if method != "GET":
                self._send(405, b"method not allowed on the audio path")
                return True
            if any(seg == ".." for seg in self.path.split("?")[0].replace("%2e", ".").replace("%2E", ".").split("/")):
                self._send(400, b"bad path")
                return True
            return False

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            if self.path == "/__aw/report":
                try:
                    d = json.loads(body)
                    stats.record_report(d.get("fps", 0), d.get("renderer", ""), d.get("errors", 0), d.get("conn", ""))
                except (ValueError, TypeError):
                    pass
                return self._send(204)
            if self._audio_gate("POST") is True:
                return
            self._proxy("POST", body)

        def _other_method(self):
            """Methods the relay never proxies: 405 under the audio prefix when that
            upstream is configured, else the stock 501 as before."""
            if self._audio_gate("OTHER") is True:
                return
            self.send_error(501, "Unsupported method (%r)" % self.command)

        do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = _other_method

        def do_GET(self):
            if self.path == "/__aw/probe.js":
                return self._send(200, PROBE_JS.encode(), "application/javascript")
            gate = self._audio_gate("GET")
            if gate is True:
                return
            self._proxy("GET", None, audio=gate is False)

        def _stream(self, resp):
            """Forward an event stream line by line; drop the upstream when the
            client goes away."""
            stats.record_upstream(resp.status)
            self.send_response(resp.status)
            self.send_header("Content-Type", resp.headers.get("Content-Type"))
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            last_rec = time.time()
            try:
                while True:
                    line = resp.readline()
                    if not line:
                        break
                    if time.time() - last_rec >= 10:   # a long-lived stream is still upstream traffic
                        stats.record_upstream(resp.status)
                        last_rec = time.time()
                    self.wfile.write(line)
                    self.wfile.flush()
            except OSError:
                pass  # client disconnected or upstream timed out
            finally:
                resp.close()

        def _proxy_audio(self):
            """GET under /api/apps/dj/ to the audio upstream with the audio key only."""
            key = read_audio_key() if read_audio_key else ""
            if not key:
                stats.record_audio(0, "no audio key on the host", self.path.split("?")[0][:80])
                return self._send(503, b"audio key missing")
            req = urllib.request.Request(audio_base + self.path, method="GET")
            req.add_header("X-Api-Key", key)
            req.add_header("Accept-Encoding", "identity")
            for h in ("Accept", "User-Agent"):
                if self.headers.get(h):
                    req.add_header(h, self.headers[h])
            route = self.path.split("?")[0][:80]
            try:
                resp = urllib.request.urlopen(req, timeout=30)
                status, headers, data = resp.status, resp.headers, resp.read()
            except urllib.error.HTTPError as e:
                status, headers, data = e.code, e.headers, e.read()
            except (urllib.error.URLError, OSError) as e:
                stats.record_audio(0, "audio upstream unreachable: %s" % e, route)
                return self._send(502, b"audio upstream unreachable")
            stats.record_audio(status, "audio upstream %s GET %s" % (status, route) if status >= 400 else "", route)
            self._send(status, data, headers.get("Content-Type", "application/octet-stream"))

        def _proxy(self, method, body, audio=False):
            if audio:
                return self._proxy_audio()
            key = read_key()
            if not key:
                stats.record_upstream(0, "no office key on the host")
                return self._send(503, b"office key missing")
            req = urllib.request.Request(upstream_base + self.path, data=body, method=method)
            req.add_header("X-Api-Key", key)
            req.add_header("Accept-Encoding", "identity")
            for h in ("Accept", "Content-Type", "User-Agent", "Last-Event-ID"):
                if self.headers.get(h):
                    req.add_header(h, self.headers[h])
            try:
                resp = urllib.request.urlopen(req, timeout=30)
                if "text/event-stream" in resp.headers.get("Content-Type", ""):
                    return self._stream(resp)
                status, headers, data = resp.status, resp.headers, resp.read()
            except urllib.error.HTTPError as e:
                status, headers, data = e.code, e.headers, e.read()
            except (urllib.error.URLError, OSError) as e:
                stats.record_upstream(0, "upstream unreachable: %s" % e)
                return self._send(502, b"upstream unreachable")
            route = self.path.split("?")[0][:80]
            stats.record_upstream(status, "upstream %s %s %s" % (status, method, route) if status >= 400 else "", route)
            ctype = headers.get("Content-Type", "application/octet-stream")
            if "text/html" in ctype and status == 200:
                data = inject_probe(data)
            self._send(status, data, ctype)

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def make_shell(stats, page_url, port, cover_after_s=45.0):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_a):
            pass

        def do_GET(self):
            if self.path == "/__aw/health":
                stats.record_ping()
                snap = stats.snapshot(window=cover_after_s)
                body = json.dumps({"cover": snap["page_reports"] == 0}).encode()
                ctype = "application/json"
            else:
                body = (SHELL_HTML.replace("__PAGE__", page_url)).encode()
                ctype = "text/html; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)
