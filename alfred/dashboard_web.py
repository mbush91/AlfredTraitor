"""Private operator HTTP dashboard; use only behind a trusted TLS proxy or SSH tunnel."""
import base64
import binascii
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import os
from pathlib import Path
import re
import sqlite3
import sys

from alfred.ai_budget import _units
from alfred.dashboard import dashboard_data, render_dashboard

CSP = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
REFRESH_SECONDS = 30


@dataclass(frozen=True)
class DashboardWebSettings:
    database: Path
    password: str = field(repr=False)
    daily_limit: Decimal | None = None

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        try:
            path = env.get("DATABASE_PATH", "data/alfred.db")
            secret = env.get("DASHBOARD_PASSWORD_FILE", "")
            if not isinstance(path, str) or not path.strip() or not secret:
                raise ValueError("Invalid configuration")
            with Path(secret).open("rb") as stream:
                raw = stream.read(131)
            if raw.endswith(b"\n"):
                raw = raw[:-1]
            if not re.fullmatch(rb"[A-Za-z0-9_-]{32,128}", raw):
                raise ValueError("Invalid password format")
            limit = None
            value = env.get("DASHBOARD_DAILY_BUDGET_USD", "")
            if value != "":
                if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]{1,9})?", value):
                    raise ValueError("Invalid daily budget")
                limit = Decimal(value)
                if _units(limit, ROUND_FLOOR) < 1:
                    raise ValueError("Invalid daily budget")
            return cls(Path(path), raw.decode("ascii"), limit)
        except (OSError, ValueError, TypeError, InvalidOperation):
            raise ValueError("Invalid dashboard configuration") from None


class PrivateServer(HTTPServer):
    # One bounded connection at a time: no unbounded thread creation.
    request_queue_size = 8

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(5)
        return connection, address

    def handle_error(self, request, client_address):
        # Never log headers, URLs, exception contents or journal details.
        pass


def make_server(settings, *, host="127.0.0.1", port=8080):
    if not isinstance(settings, DashboardWebSettings) or not re.fullmatch(
            r"[A-Za-z0-9_-]{32,128}", settings.password):
        raise ValueError("Invalid dashboard configuration")
    expected = ("operator:" + settings.password).encode("ascii")

    class Handler(BaseHTTPRequestHandler):
        server_version = "AlfredTraitor"
        sys_version = ""

        def log_message(self, *_):
            pass

        def _authorized(self):
            values = self.headers.get_all("Authorization", [])
            if len(values) != 1 or len(values[0]) > 256:
                return False
            scheme, sep, payload = values[0].partition(" ")
            if scheme.lower() != "basic" or not sep:
                return False
            try:
                decoded = base64.b64decode(payload, validate=True)
            except (ValueError, binascii.Error):
                return False
            return hmac.compare_digest(decoded, expected)

        def _reply(self, status, body, content_type="text/plain; charset=utf-8"):
            data = body.encode("utf-8")
            self.close_connection = True
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store, private")
            self.send_header("Content-Security-Policy", CSP)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Connection", "close")
            if status == 401:
                self.send_header("WWW-Authenticate", 'Basic realm="AlfredTraitor", charset="UTF-8"')
            if status == 405:
                self.send_header("Allow", "GET, HEAD")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def send_error(self, code, message=None, explain=None):
            # Parser and unsupported-method errors must not echo request text.
            self._reply(code, "Request rejected\n")

        def _read(self):
            if self.path == "/healthz":
                self._reply(200, "ok\n")
                return
            if not self._authorized():
                self._reply(401, "Authentication required\n")
                return
            if self.path != "/":
                self._reply(404, "Not found\n")
                return
            try:
                # Heartbeat PID is meaningful only inside the scheduler's PID
                # namespace; never mistake this web process for the scheduler.
                report = dashboard_data(settings.database, daily_limit=settings.daily_limit)
                html = render_dashboard(report).replace("</head>",
                    f'<meta http-equiv="refresh" content="{REFRESH_SECONDS}"></head>', 1)
                if len(html.encode("utf-8")) > 262144:
                    raise ValueError("Dashboard exceeds output bound")
            except (OSError, ValueError, TypeError, sqlite3.Error, ArithmeticError):
                self._reply(503, "Dashboard unavailable\n")
                return
            self._reply(200, html, "text/html; charset=utf-8")

        do_GET = _read
        do_HEAD = _read

        def _reject_write(self):
            if not self._authorized():
                self._reply(401, "Authentication required\n")
            else:
                self._reply(405, "Method not allowed\n")

        do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _reject_write

    return PrivateServer((host, port), Handler)


def main():
    try:
        settings = DashboardWebSettings.from_env()
        # Container uses a private network interface; host publishing is
        # loopback only. TLS is deliberately handled outside this process.
        with make_server(settings, host="0.0.0.0", port=8080) as server:
            server.serve_forever()
    except (OSError, ValueError):
        print("Dashboard server unavailable", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
