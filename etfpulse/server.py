"""本机网页界面：只监听 127.0.0.1。

防护：校验 Host 头（防 DNS 重绑定）；会改变状态的 POST 必须带自定义头 X-Etfpulse（防跨站请求）。
"""
from __future__ import annotations

import json
import os
import re
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import config as C

WEB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
         ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml"}
CODE = re.compile(r"^[0-9]{6}$")
DAY = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")


def make_handler(engine, port_ref: list):
    class Handler(BaseHTTPRequestHandler):
        server_version = "etfpulse"

        def log_message(self, fmt, *args):  # 安静一点
            pass

        def _host_ok(self) -> bool:
            host = (self.headers.get("Host") or "").lower()
            return host in ("127.0.0.1:%d" % port_ref[0], "localhost:%d" % port_ref[0])

        def _send(self, status: int, body: bytes, ctype: str = "application/json; charset=utf-8") -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, data, status: int = 200) -> None:
            self._send(status, json.dumps(data, ensure_ascii=False).encode("utf-8"))

        def do_GET(self):
            if not self._host_ok():
                return self._json({"error": "forbidden"}, 403)
            url = urllib.parse.urlsplit(self.path)
            qs = urllib.parse.parse_qs(url.query)
            code = (qs.get("code") or [""])[0]
            if url.path == "/api/state":
                return self._json(engine.view())
            if url.path == "/api/bars":
                if not CODE.match(code) or code not in C.INDEX_CODES:
                    return self._json([])
                return self._json(engine.bars(code))
            if url.path == "/api/intraday":
                if not CODE.match(code):
                    return self._json({})
                return self._json(engine.intraday(code))
            if url.path == "/api/events":
                day = (qs.get("date") or [""])[0]
                return self._json(engine.events_on(day) if DAY.match(day) else [])
            name = "index.html" if url.path == "/" else url.path.lstrip("/")
            if not re.match(r"^[a-z]+\.(html|js|css|svg)$", name):
                return self._send(404, b"not found", "text/plain")
            path = os.path.join(WEB, name)
            if not os.path.isfile(path):
                return self._send(404, b"not found", "text/plain")
            with open(path, "rb") as f:
                return self._send(200, f.read(), TYPES[os.path.splitext(name)[1]])

        def do_POST(self):
            if not self._host_ok() or self.headers.get("X-Etfpulse") != "1":
                return self._json({"error": "forbidden"}, 403)
            length = min(int(self.headers.get("Content-Length") or 0), 4096)
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                body = {}
            path = urllib.parse.urlsplit(self.path).path
            if path == "/api/refresh":
                engine.refresh()
                return self._json({"ok": True})
            if path == "/api/notify":
                engine.set_notify(bool(body.get("on")))
                return self._json({"ok": True})
            if path == "/api/test-notify":
                from . import notify
                ok = notify.send("etfpulse 测试通知", "看到这条，说明盘中异动提醒可以正常弹出。")
                return self._json({"ok": ok})
            return self._json({"error": "not found"}, 404)

    return Handler


def serve(engine, port: int = 8765) -> ThreadingHTTPServer:
    port_ref = [port]
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(engine, port_ref))
    port_ref[0] = httpd.server_address[1]
    httpd.daemon_threads = True
    return httpd
