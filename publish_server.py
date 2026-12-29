import http.server
import json
import os
import threading
import time
import urllib.request
from pathlib import Path

TOKEN = os.environ["HORIZON_PUBLISH_TOKEN"]
OUT_FILE = Path("/var/www/akeno-horizon/index.html")
TG_TOKEN = os.environ.get("TG_BOT_TOKEN", "").strip()
TG_OWNER = os.environ.get("TG_OWNER_ID", "").strip()

_last_report_ts = 0.0
_report_lock = threading.Lock()


class PublishHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_POST(self):
        if self.path != "/publish":
            self.send_response(404)
            self.end_headers()
            return
        if self.headers.get("X-Horizon-Token", "") != TOKEN:
            self.send_response(403)
            self.end_headers()
            return
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > 5 * 1024 * 1024:
            self.send_response(400)
            self.end_headers()
            return
        body = self.rfile.read(length)
        OUT_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = OUT_FILE.with_suffix(".tmp")
        tmp.write_bytes(body)
        tmp.chmod(0o644)
        tmp.replace(OUT_FILE)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")


class ReportHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_POST(self):
        global _last_report_ts
        if self.path != "/report":
            self.send_response(404)
            self.end_headers()
            return
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > 4096:
            self.send_response(400)
            self.end_headers()
            return
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            self.send_response(400)
            self.end_headers()
            return

        name = str(data.get("name", "")).strip()[:60]
        target = str(data.get("target", "")).strip()[:50]
        details = str(data.get("details", "")).strip()[:300]
        if not name or not target:
            self.send_response(400)
            self.end_headers()
            self.wfile.write(b'{"error":"missing fields"}')
            return

        with _report_lock:
            now = time.time()
            if now - _last_report_ts < 8.0:
                self.send_response(429)
                self.end_headers()
                self.wfile.write(b'{"error":"too fast"}')
                return
            _last_report_ts = now

        if TG_TOKEN and TG_OWNER:
            msg = (
                "🚨 Милый, тут обращение с Horizon!\n"
                f"👤 Имя: {name}\n"
                f"🔌 Узел: {target}\n"
                f"📝 Описание: {details or 'без комментария'}"
            )
            payload = json.dumps({"chat_id": TG_OWNER, "text": msg}).encode("utf-8")
            req = urllib.request.Request(
                f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                data=payload,
                headers={"Content-Type": "application/json"},
            )
            try:
                with urllib.request.urlopen(req, timeout=8) as r:
                    pass
            except Exception:
                self.send_response(502)
                self.end_headers()
                return

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok":true}')


if __name__ == "__main__":
    srv_pub = http.server.ThreadingHTTPServer((os.getenv("PUBLISH_BIND_HOST", "127.0.0.1"), int(os.getenv("PUBLISH_BIND_PORT", "8778"))), PublishHandler)
    srv_rep = http.server.ThreadingHTTPServer((os.getenv("REPORT_BIND_HOST", "127.0.0.1"), int(os.getenv("REPORT_BIND_PORT", "8779"))), ReportHandler)
    threading.Thread(target=srv_pub.serve_forever, daemon=True).start()
    srv_rep.serve_forever()
