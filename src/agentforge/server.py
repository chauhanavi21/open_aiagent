"""Local HTTP API. Loopback only, bearer-token auth, bounded bodies, generic errors."""
from __future__ import annotations

import hmac
import json
import logging
import re
import secrets
import sys
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock

from .agent import Runtime
from .buyers import BuyerResearch, BuyerSearchFailed, UnknownBuyerRecord
from .company import Company, CompanyRun
from .run_history import RunConflict, RunHistory, RunQueueFull
from .run_queue import RunQueue
from .tools import ToolContext, build_tools
from .webui import APP_JS, INDEX_HTML
from .workspace import WorkspaceError

MAX_BODY = 64 * 1024
log = logging.getLogger("agentforge.server")
BUYER_POST = {"products": "add_product", "evidence": "add_evidence", "search": "search",
              "review": "review", "outcome": "outcome", "draft": "draft"}


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        data = {"level": record.levelname, "msg": record.getMessage()}
        data.update({k: v for k, v in record.__dict__.items() if k in ("event", "method", "path", "status", "client", "brain", "error")})
        if record.exc_info:  # detailed errors stay server-side (stderr), never in responses
            data["exc"] = self.formatException(record.exc_info)
        return json.dumps(data)


def configure_logging() -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(_JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)


def _company_result(run: CompanyRun) -> dict:
    return {"name": run.name, "folder": run.folder, "report": run.report,
            "files": [outcome.file for outcome in run.outcomes]}


def make_server(runtime: Runtime, token: str) -> ThreadingHTTPServer:
    company = Company(runtime.agent, runtime.workspace, runtime.memory)
    saved_company = Company(runtime.agent, runtime.workspace, runtime.memory,
                            scoped_tools=lambda workspace: build_tools(ToolContext(runtime.memory, workspace, runtime.config)))
    token_bytes = token.encode()

    class Handler(BaseHTTPRequestHandler):
        timeout = 30
        server_version = "AgentForge"
        sys_version = ""

        def log_message(self, *args) -> None:  # silence default access log
            pass

        def _send(self, status: int, payload: dict) -> None:
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            try:
                self.wfile.write(body)
            except ConnectionError:
                return
            log.info("request", extra={"method": self.command, "path": self.path.partition("?")[0], "status": status})

        def _authorized(self) -> bool:
            header = self.headers.get("Authorization", "")
            return header.startswith("Bearer ") and hmac.compare_digest(header[7:].encode(), token_bytes)

        def _require_auth(self) -> bool:
            if self._authorized():
                return True
            log.warning("authentication failed", extra={"event": "auth_failure", "path": self.path.partition("?")[0],
                                                        "client": self.client_address[0]})
            # Windows can reset a connection on close if a small POST body is still unread.
            if self.command == "POST" and (length := self._body_length()):
                self.connection.settimeout(1)
                try:
                    self.rfile.read(length)
                except OSError:
                    return False
                finally:
                    self.connection.settimeout(self.timeout)
            self._send(401, {"error": "unauthorized"})
            return False

        def _body_length(self) -> int | None:
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                return None
            return length if 0 < length <= MAX_BODY else None

        def _read_json(self) -> dict | None:
            if "application/json" not in self.headers.get("Content-Type", "") or not (length := self._body_length()):
                return None
            try:
                data = json.loads(self.rfile.read(length))
            except ValueError:
                return None
            return data if isinstance(data, dict) else None

        def _send_static(self, content_type: str, text: str) -> None:
            body = text.encode()
            self.send_response(200)
            self.send_header("Content-Type", content_type + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path == "/health":
                self._send(200, {"status": "ok"})
            elif self.path == "/":
                self._send_static("text/html", INDEX_HTML)
            elif self.path == "/app.js":
                self._send_static("text/javascript", APP_JS)
            elif self.path == "/buyers" or self.path.startswith("/buyers/"):
                if self._require_auth():
                    self._buyer_request()
            elif self.path.partition("?")[0] == "/company/runs" or self.path.startswith("/company/runs/"):
                if self._require_auth():
                    try:
                        self._get_runs()
                    except Exception:
                        log.exception("could not read company history")
                        self._send(500, {"error": "Could not read company history."})
            else:
                self._send(404, {"error": "not found"})

        def _get_runs(self) -> None:
            path, _, query = self.path.partition("?")
            if path == "/company/runs":
                offset = re.fullmatch(r"offset=([0-9]{1,6})", query)
                if query and not offset:
                    return self._send(400, {"error": "Invalid history page."})
                return self._send(200, history.list(int(offset[1]) if offset else 0))
            match = re.fullmatch(r"/company/runs/([0-9a-f]{32})(?:/documents/([a-z0-9_-]{1,40}))?", path)
            if not match or query:
                return self._send(404, {"error": "not found"})
            run_id, key = match.groups()
            if key is None:
                run = history.get(run_id)
                return self._send(200, run) if run else self._send(404, {"error": "Run not found."})
            file = history.document(run_id, key)
            if file:
                try:
                    document = runtime.workspace.read(file)
                except WorkspaceError:
                    return self._send(404, {"error": "Document not available."})
                return self._send(200, {"name": file.rsplit("/", 1)[-1], "content": document})
            self._send(404, {"error": "Document not available."})

        def do_POST(self) -> None:
            if self.path not in ("/agent", "/company", "/company/stream", "/company/runs") and self.path.removeprefix("/buyers/") not in BUYER_POST:
                return self._send(404, {"error": "not found"})
            if not self._require_auth():
                return
            body = self._read_json()
            if body is None:
                return self._send(400, {"error": "invalid request"})
            try:
                if self.path.startswith("/buyers/"):
                    return self._buyer_request(body)
                if self.path == "/agent":
                    goal = body.get("goal")
                    if not isinstance(goal, str):
                        return self._send(400, {"error": "invalid request"})
                    res = runtime.agent.run(goal)
                    return self._send(200, {"answer": res.answer, "brain": res.brain, "degraded": res.degraded,
                                            "steps": [{"tool": s.tool, "ok": s.ok} for s in res.steps]})
                mission, name = body.get("mission"), body.get("name", "")
                if not isinstance(mission, str) or not isinstance(name, str):
                    return self._send(400, {"error": "invalid request"})
                if self.path == "/company/runs":
                    key = self.headers.get("Idempotency-Key")
                    if key is not None and not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", key):
                        return self._send(400, {"error": "Invalid request key."})
                    if len(name.strip()) > 120:
                        return self._send(400, {"error": "Use a run name of up to 120 characters."})
                    return self._send(202, {"id": run_queue.submit(mission, name, key)})
                if self.path == "/company/stream":
                    return self._stream_company(mission, name)
                self._send(200, _company_result(company.run(mission, name)))
            except RunConflict as exc:
                self._send(409, {"error": str(exc)})
            except RunQueueFull as exc:
                self._send(503, {"error": str(exc)})
            except ValueError:
                self._send(400, {"error": "invalid request"})
            except Exception:  # noqa: BLE001 - never leak internals to clients
                log.exception("unhandled error")
                self._send(500, {"error": "internal error"})

        def _buyer_request(self, body=None) -> None:
            try:
                if body is not None:
                    method = BUYER_POST.get(self.path.removeprefix("/buyers/"))
                    if method is None:
                        return self._send(404, {"error": "not found"})
                    return self._send(200, getattr(buyers, method)(body) or {"ok": True})
                if self.path == "/buyers":
                    return self._send(200, buyers.overview())
                product = re.fullmatch(r"/buyers/([0-9a-f]{24})", self.path)
                if product:
                    return self._send(200, buyers.leads(product[1]))
                self._send(404, {"error": "not found"})
            except UnknownBuyerRecord as exc:
                self._send(404, {"error": str(exc)})
            except BuyerSearchFailed as exc:
                self._send(502, {"error": str(exc)})
            except ValueError as exc:
                self._send(400, {"error": str(exc)})
            except Exception:
                log.exception("buyer request failed")
                self._send(500, {"error": "Buyer research request failed."})

        def _stream_company(self, mission: str, name: str) -> None:
            started = False
            connected = True
            lock = Lock()

            def publish(event: str, data: dict[str, object]) -> None:
                nonlocal started, connected
                with lock:  # Concurrent workers must write a whole event at a time.
                    if not connected:
                        return
                    try:
                        if not started:
                            started = True
                            self.close_connection = True
                            self.send_response(200)
                            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                            self.send_header("Cache-Control", "no-store, no-transform")
                            self.send_header("X-Content-Type-Options", "nosniff")
                            self.send_header("Connection", "close")
                            self.end_headers()
                            log.info("request", extra={"method": self.command, "path": self.path, "status": 200})
                        body = json.dumps(data, separators=(",", ":"))
                        self.wfile.write(f"event: {event}\ndata: {body}\n\n".encode())
                        self.wfile.flush()
                    except OSError:
                        # The accepted run still writes its report if the viewer disconnects.
                        connected = False

            try:
                run = company.run(mission, name, on_progress=publish, separate_folder=True)
            except Exception:
                if not started:
                    raise
                log.exception("company stream failed")
                publish("run_failed", {"error": "The company run could not finish."})
            else:
                result = _company_result(run)
                result["failed_tasks"] = [outcome.task for outcome in run.outcomes if outcome.failed]
                publish("run_completed", result)

    class Server(ThreadingHTTPServer):
        queue: RunQueue | None = None

        def server_close(self) -> None:
            try:
                super().server_close()
            finally:
                if self.queue is not None:
                    self.queue.close()

    server = Server((runtime.config.host, runtime.config.port), Handler)
    try:
        workspace_key = sha256(str(runtime.workspace.root).encode()).hexdigest()[:16]
        buyers = BuyerResearch(Path(runtime.config.data_dir) / "buyers.sqlite3")
        history = RunHistory(Path(runtime.config.data_dir) / f"runs-{workspace_key}.sqlite3")
        run_queue = RunQueue(saved_company, history)
        server.queue = run_queue
    except Exception:
        server.server_close()
        raise
    return server


def new_token() -> str:
    return secrets.token_urlsafe(32)
