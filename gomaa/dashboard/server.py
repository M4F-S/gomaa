"""
Gomaa Embedded Web Dashboard HTTP Server.
Zero external dependencies - uses Python standard library http.server.
"""

import hmac
import json
import logging
import os
import secrets
import threading
import urllib.parse
import webbrowser
from http.server import HTTPServer, BaseHTTPRequestHandler
from typing import Optional

from gomaa.core import UnifiedMemorySystem

logger = logging.getLogger("gomaa-dashboard")

MAX_POST_BYTES = 1024 * 1024  # 1 MiB
_LOOPBACK_BIND_HOSTS = {"127.0.0.1", "localhost", "::1"}
_LOOPBACK_HOST_HEADERS = {"127.0.0.1", "localhost", "[::1]", "::1"}


def _parse_host_header(raw_host: str) -> tuple[str, Optional[int]]:
    """Split a Host header into (hostname_lower, port_or_None)."""
    host = (raw_host or "").strip().lower()
    if not host:
        return "", None
    if host.startswith("["):
        end = host.find("]")
        if end == -1:
            return "", None
        name = host[: end + 1]
        rest = host[end + 1 :]
        if rest.startswith(":"):
            try:
                return name, int(rest[1:])
            except ValueError:
                return "", None
        return (name, None) if not rest else ("", None)
    if ":" in host:
        name, _, port_s = host.rpartition(":")
        try:
            return name, int(port_s)
        except ValueError:
            return "", None
    return host, None


class DashboardRequestHandler(BaseHTTPRequestHandler):
    memory: Optional[UnifiedMemorySystem] = None
    static_dir: str = os.path.join(os.path.dirname(__file__), "static")
    csrf_token: str = secrets.token_urlsafe(32)

    def _allowed_origin(self) -> Optional[str]:
        configured = (os.environ.get("GOMAA_DASHBOARD_ORIGIN") or "").strip().rstrip("/")
        if not configured:
            return None
        origin = (self.headers.get("Origin") or "").strip().rstrip("/")
        if origin and origin == configured:
            return configured
        return None

    def _same_loopback_origins(self) -> set[str]:
        port = self.server.server_address[1]
        return {
            f"http://127.0.0.1:{port}",
            f"http://localhost:{port}",
            f"http://[::1]:{port}",
        }

    def _host_ok(self) -> bool:
        """Reject DNS-rebinding Host headers when bound to loopback (CWE-350)."""
        bound_host = str(self.server.server_address[0]).lower()
        bound_port = int(self.server.server_address[1])
        raw_host = self.headers.get("Host") or ""
        name, port = _parse_host_header(raw_host)
        if not name:
            self._send_json({"error": "invalid Host header"}, status=400)
            return False
        if bound_host in _LOOPBACK_BIND_HOSTS:
            if name not in _LOOPBACK_HOST_HEADERS or (port is not None and port != bound_port):
                self._send_json({"error": "forbidden host"}, status=403)
                return False
        return True

    def _csrf_ok(self, *, require_csrf_header: bool = False) -> bool:
        """Block cross-site browser requests (GHSA-39ch-prg6-mj25 / CWE-352)."""
        origin = (self.headers.get("Origin") or "").strip().rstrip("/")
        sec_fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        sec_fetch_mode = (self.headers.get("Sec-Fetch-Mode") or "").strip().lower()
        allowed_cors = self._allowed_origin()

        if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
            if not (allowed_cors and os.environ.get("GOMAA_DASHBOARD_TOKEN")):
                self._send_json({"error": "cross-site request blocked"}, status=403)
                return False

        if origin:
            valid_origins = self._same_loopback_origins()
            if allowed_cors:
                valid_origins.add(allowed_cors)
            if origin not in valid_origins:
                self._send_json({"error": "forbidden origin"}, status=403)
                return False

        is_browser = bool(origin or sec_fetch_site or sec_fetch_mode)
        if require_csrf_header and is_browser and not os.environ.get("GOMAA_DASHBOARD_TOKEN"):
            supplied_csrf = (self.headers.get("X-Gomaa-CSRF") or "").strip()
            expected_csrf = getattr(self.server, "csrf_token", self.csrf_token)
            if not supplied_csrf or not hmac.compare_digest(supplied_csrf, expected_csrf):
                self._send_json({"error": "missing or invalid CSRF token"}, status=403)
                return False
        return True

    def _send_json(self, data: dict, status: int = 200):
        body = json.dumps(data, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        allowed_origin = self._allowed_origin()
        if allowed_origin:
            self.send_header("Access-Control-Allow-Origin", allowed_origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Gomaa-CSRF")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        if not self._host_ok():
            return
        allowed_origin = self._allowed_origin()
        if not allowed_origin:
            self.send_response(403)
            self.end_headers()
            return
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", allowed_origin)
        self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Gomaa-CSRF")
        self.end_headers()

    def do_HEAD(self):
        self.do_GET()

    def _auth_ok(self) -> bool:
        """Optional bearer auth. With GOMAA_DASHBOARD_TOKEN unset the dashboard
        stays open on loopback, protected by Host, Origin, Content-Type, and CSRF checks."""
        token = os.environ.get("GOMAA_DASHBOARD_TOKEN")
        if not token:
            return True
        supplied = (self.headers.get("Authorization") or "").replace("Bearer ", "").strip()
        if hmac.compare_digest(supplied, token):
            return True
        self._send_json({"error": "unauthorized"}, status=401)
        return False

    def do_GET(self):
        if not self._host_ok() or not self._auth_ok():
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path in ["/", "/dashboard", "/index.html"]:
            html_file = os.path.join(self.static_dir, "index.html")
            if os.path.exists(html_file):
                with open(html_file, "r", encoding="utf-8") as f:
                    html_text = f.read()
                csrf = getattr(self.server, "csrf_token", self.csrf_token)
                meta_tag = f'  <meta name="gomaa-csrf" content="{csrf}" />\n</head>'
                if "</head>" in html_text:
                    html_text = html_text.replace("</head>", meta_tag, 1)
                content = html_text.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return
            else:
                self.send_error(404, "Dashboard HTML not found")
                return

        if not self._csrf_ok(require_csrf_header=False):
            return

        if path == "/api/stats":
            stats = self.memory.stats() if self.memory else {}

            # Layer heuristics
            # Read-only listing: search_keyword bumps access_count, so using it
            # here made every dashboard refresh look like retrieval and skewed
            # ranking/decay. It also capped the total at the top-N sample.
            raw_notes = self.memory.db.list_notes(limit=10000) if self.memory else []
            total_notes = self.memory.db.count_notes() if self.memory else 0
            layer_counts = {
                "episodic": 0,
                "semantic": 0,
                "procedural": 0,
                "social": 0,
                "preferential": 0,
            }

            for n in raw_notes:
                w = (n.get("wing") or "").lower()
                r = (n.get("room") or "").lower()
                tags = [t.lower() for t in (n.get("tags") or [])]
                all_tokens = set([w, r] + tags)

                if any(k in all_tokens for k in ["session", "sessions", "episodic", "dialog", "turn", "history"]):
                    layer_counts["episodic"] += 1
                elif any(k in all_tokens for k in ["rule", "rules", "policy", "procedural", "guide", "sop", "pinned"]):
                    layer_counts["procedural"] += 1
                elif any(k in all_tokens for k in ["user", "social", "contact", "person", "team", "collaborator"]):
                    layer_counts["social"] += 1
                elif any(
                    k in all_tokens for k in ["preference", "preferential", "config", "setting", "style", "taste"]
                ):
                    layer_counts["preferential"] += 1
                else:
                    layer_counts["semantic"] += 1

            data = {
                "system": {
                    "version": __import__("gomaa").__version__,
                    "status": "healthy",
                    "backend": self.memory.db.__class__.__name__ if self.memory else "None",
                    "vault_path": str(self.memory.vault.vault_path) if self.memory else "None",
                },
                "stats": stats,
                "layers": layer_counts,
                "total_notes": total_notes,
            }
            self._send_json(data)
            return

        if path == "/api/notes":
            raw_notes = self.memory.db.list_notes(limit=150) if self.memory else []
            notes_data = []
            for n in raw_notes:
                notes_data.append(
                    {
                        "id": n.get("id"),
                        "title": n.get("title"),
                        "wing": n.get("wing", "general"),
                        "room": n.get("room", "general"),
                        "salience": n.get("salience", 0.5),
                        "pinned": bool(n.get("pinned", False)),
                        "tags": n.get("tags", []),
                        "created_at": n.get("created_at"),
                    }
                )
            self._send_json({"notes": notes_data})
            return

        if path == "/api/timeline":
            events = self.memory.timeline(limit=30) if self.memory else []
            self._send_json({"timeline": events})
            return

        self.send_error(404, "Endpoint not found")

    def do_POST(self):
        if not self._host_ok() or not self._auth_ok() or not self._csrf_ok(require_csrf_header=True):
            return
        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            self._send_json({"error": "Content-Type must be application/json"}, status=415)
            return

        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            self._send_json({"error": "Invalid Content-Length"}, status=400)
            return
        if length < 0 or length > MAX_POST_BYTES:
            self._send_json({"error": "Payload too large"}, status=413)
            return
        body_bytes = self.rfile.read(length) if length > 0 else b"{}"

        try:
            payload = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
        except Exception:
            self._send_json({"error": "Invalid JSON payload"}, status=400)
            return
        if not isinstance(payload, dict):
            self._send_json({"error": "JSON payload must be an object"}, status=400)
            return

        if path == "/api/search":
            query = payload.get("query", "")
            mode = payload.get("mode", "hybrid")
            top_k = int(payload.get("top_k", 5))
            scope = payload.get("scope")

            results = (
                self.memory.recall(
                    query=query,
                    mode=mode,
                    top_k=top_k,
                    scope=scope,
                )
                if self.memory
                else []
            )
            self._send_json({"query": query, "mode": mode, "results": results})
            return

        if path == "/api/assemble-context":
            query = payload.get("query", "")
            max_tokens = int(payload.get("max_tokens", 1500))
            scope = payload.get("scope")

            res = (
                self.memory.assemble_context(
                    query=query,
                    max_tokens=max_tokens,
                    scope=scope,
                )
                if self.memory
                else {}
            )
            self._send_json(res)
            return

        if path == "/api/remember":
            title = payload.get("title")
            content = payload.get("content")
            tags = payload.get("tags", [])
            salience = float(payload.get("salience", 0.5))
            wing = payload.get("wing", "general")
            room = payload.get("room", "general")
            pinned = bool(payload.get("pinned", False))

            if not title or not content:
                self._send_json({"success": False, "error": "Title and content are required"}, status=400)
                return

            res = (
                self.memory.remember(
                    title=title,
                    content=content,
                    tags=tags,
                    salience=salience,
                    wing=wing,
                    room=room,
                    pinned=pinned,
                )
                if self.memory
                else {"success": False, "error": "No memory instance"}
            )
            self._send_json(res)
            return

        self.send_error(404, "Endpoint not found")

    def log_message(self, format, *args):
        # Silence default request logging to avoid cluttering agent stdio
        pass


def _refuse_open_bind(host: str) -> None:
    """A dashboard exposing agent memory must not listen on a public interface
    without a token. Loopback is fine; anything else needs GOMAA_DASHBOARD_TOKEN."""
    if host in ("127.0.0.1", "localhost", "::1"):
        return
    if not os.environ.get("GOMAA_DASHBOARD_TOKEN"):
        raise RuntimeError(
            f"Refusing to bind the dashboard to {host} without GOMAA_DASHBOARD_TOKEN — "
            "it serves the contents of agent memory."
        )


def create_dashboard_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    memory: Optional[UnifiedMemorySystem] = None,
) -> HTTPServer:
    _refuse_open_bind(host)
    DashboardRequestHandler.memory = memory or UnifiedMemorySystem()
    server = HTTPServer((host, port), DashboardRequestHandler)
    server.csrf_token = secrets.token_urlsafe(32)
    return server


def run_dashboard(
    host: str = "127.0.0.1",
    port: int = 8765,
    memory: Optional[UnifiedMemorySystem] = None,
    open_browser: bool = True,
):
    _refuse_open_bind(host)
    mem = memory or UnifiedMemorySystem()
    DashboardRequestHandler.memory = mem
    server = HTTPServer((host, port), DashboardRequestHandler)
    server.csrf_token = secrets.token_urlsafe(32)

    url = f"http://{host}:{port}/dashboard"
    print("=" * 65)
    print("🧠 Gomaa Knowledge Graph Dashboard")
    print("=" * 65)
    print(f"🌐 Dashboard URL: {url}")
    print(f"💾 Storage Mode:  {mem.db.__class__.__name__}")
    print(f"📁 Vault Path:    {mem.vault.vault_path}")
    print("=" * 65)
    print("Press Ctrl+C to stop the dashboard server.\n")

    if open_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nDashboard server stopped.")
    finally:
        server.server_close()
