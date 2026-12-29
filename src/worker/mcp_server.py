"""Minimal MCP server (Streamable HTTP, legacy JSON-RPC handshake) for channel tools.

Hermes v1.0.7 exposes custom tools through native MCP servers configured in
``config.yaml`` (``mcp_servers.<name>`` with ``url`` + ``headers``; the
``protocol: legacy`` mode uses the standard ``initialize`` handshake instead of
the newer ``server/discover`` flow). This module serves that endpoint from the
worker container on the compose network only (no published host port)::

    POST /mcp   JSON-RPC 2.0: initialize, notifications/*, ping, tools/list, tools/call
    GET/DELETE  405 Method Not Allowed (no server-initiated stream or session)

Authentication: ``Authorization: Bearer <token>`` where the token is one of the
per-profile Hermes API keys; the matched profile is passed to the tools
service, so a turn context bound to one profile cannot be used by another.

Privacy: request bodies and tool arguments are never logged; the bearer token
is never echoed in responses or logs.
"""

from __future__ import annotations

import hmac
import json
import logging
import time
import threading
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from worker.channels import TOOL_NAMES, ChannelToolError, tool_schemas
from worker.mission_tools import MISSION_TOOL_NAMES, mission_tool_schemas
from worker.reply_drafts import REPLY_DRAFT_TOOL_NAMES, reply_draft_tool_schemas

logger = logging.getLogger("worker.mcp")

MCP_SERVER_NAME = "harpy-channels"
MCP_SERVER_VERSION = "1.0.0"
MCP_PATH = "/mcp"
MISSIONS_WEBHOOK_PATH = "/webhooks/missions"
MISSION_WEBHOOK_SECRET_HEADER = "X-Mission-Webhook-Secret"
CONTACT_NOTICES_WEBHOOK_PATH = "/webhooks/contact-notices"
CONTACT_NOTICE_WEBHOOK_SECRET_HEADER = "X-Contact-Notice-Webhook-Secret"
HANDSHAKE_PROTOCOL_VERSIONS: tuple[str, ...] = (
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)
DEFAULT_PROTOCOL_VERSION = "2025-11-25"
MAX_REQUEST_BYTES = 256 * 1024

JSONRPC_PARSE_ERROR = -32700
JSONRPC_INVALID_REQUEST = -32600
JSONRPC_METHOD_NOT_FOUND = -32601
JSONRPC_INVALID_PARAMS = -32602


class ChannelToolsMcpServer:
    """Threaded HTTP server exposing the channel tools over MCP."""

    def __init__(
        self,
        *,
        host: str,
        port: int,
        tools: Any,
        profile_tokens: Mapping[str, str],
        mission_engine: Any | None = None,
        mission_webhook_secret: str = "",
        mission_tools: Any | None = None,
        reply_drafts: Any | None = None,
        contact_notices_webhook_secret: str = "",
    ) -> None:
        self._host = host
        self._port = int(port)
        self._tools = tools
        self._profile_tokens = [
            (str(profile), str(token))
            for profile, token in profile_tokens.items()
            if token
        ]
        self._mission_engine = mission_engine
        self._mission_webhook_secret = str(mission_webhook_secret or "").strip()
        self._mission_tools = mission_tools
        self._reply_drafts = reply_drafts
        self._contact_notices_webhook_secret = str(
            contact_notices_webhook_secret or ""
        ).strip()
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        if self._httpd is not None:
            return int(self._httpd.server_address[1])
        return self._port

    def start(self) -> None:
        if self._httpd is not None:
            return
        httpd = _McpHttpServer((self._host, self._port), _McpRequestHandler, mcp=self)
        self._httpd = httpd
        self._thread = threading.Thread(
            target=httpd.serve_forever, name="harpy-mcp-server", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        httpd, self._httpd = self._httpd, None
        thread, self._thread = self._thread, None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        if thread is not None:
            thread.join(timeout=5.0)
        stop_missions = getattr(self._mission_engine, "stop", None)
        if callable(stop_missions):
            stop_missions()

    def profile_for_token(self, token: str) -> str | None:
        if not token:
            return None
        matched: str | None = None
        encoded = token.encode("utf-8")
        for profile, expected in self._profile_tokens:
            if hmac.compare_digest(encoded, expected.encode("utf-8")):
                matched = profile
        return matched

    def advertised_tool_schemas(self) -> list[dict[str, Any]]:
        schemas = list(tool_schemas())
        if self._mission_tools is not None:
            schemas.extend(mission_tool_schemas())
        if self._reply_drafts is not None:
            schemas.extend(reply_draft_tool_schemas())
        return schemas

    def is_known_tool(self, name: str) -> bool:
        if name in TOOL_NAMES:
            return True
        if self._mission_tools is not None and name in MISSION_TOOL_NAMES:
            return True
        return self._reply_drafts is not None and name in REPLY_DRAFT_TOOL_NAMES

    def call_tool(self, name: str, arguments: Mapping[str, Any], *, profile: str) -> str:
        if self._mission_tools is not None and name in MISSION_TOOL_NAMES:
            return self._mission_tools.call(name, arguments, profile=profile)
        if self._reply_drafts is not None and name in REPLY_DRAFT_TOOL_NAMES:
            return self._reply_drafts.call_tool(name, arguments, profile=profile)
        return self._tools.call(name, arguments, profile=profile)

    @property
    def mission_webhook_enabled(self) -> bool:
        return self._mission_engine is not None and bool(self._mission_webhook_secret)

    def verify_mission_webhook_secret(self, provided: str) -> bool:
        if not self._mission_webhook_secret or not provided:
            return False
        return hmac.compare_digest(
            provided.encode("utf-8"),
            self._mission_webhook_secret.encode("utf-8"),
        )

    def handle_mission_webhook(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self._mission_engine.handle_inbound(payload)

    @property
    def contact_notices_webhook_enabled(self) -> bool:
        return self._reply_drafts is not None and bool(
            self._contact_notices_webhook_secret
        )

    def verify_contact_notice_webhook_secret(self, provided: str) -> bool:
        if not self._contact_notices_webhook_secret or not provided:
            return False
        return hmac.compare_digest(
            provided.encode("utf-8"),
            self._contact_notices_webhook_secret.encode("utf-8"),
        )

    def handle_contact_notice_webhook(
        self, payload: Mapping[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        return self._reply_drafts.handle_webhook(payload)


class _McpHttpServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        *,
        mcp: ChannelToolsMcpServer,
    ) -> None:
        self.mcp = mcp
        super().__init__(server_address, handler_cls)

    def handle_error(self, request: Any, client_address: Any) -> None:
        # Default handler prints tracebacks and client addresses; log the type only.
        logger.warning("mcp_request_error")


class _McpRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _McpHttpServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib signature
        return

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _send_empty(
        self, status: int, extra_headers: Mapping[str, str] | None = None
    ) -> None:
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()

    def _jsonrpc_error(self, status: int, request_id: Any, code: int, message: str) -> None:
        self._send_json(
            status,
            {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}},
        )

    def _authorized_profile(self) -> str | None:
        header = self.headers.get("Authorization") or ""
        prefix = "Bearer "
        if not header.startswith(prefix):
            return None
        return self.server.mcp.profile_for_token(header[len(prefix):].strip())

    def do_GET(self) -> None:  # noqa: N802 - stdlib naming
        self._send_empty(405, {"Allow": "POST"})

    def do_DELETE(self) -> None:  # noqa: N802 - stdlib naming
        self._send_empty(405, {"Allow": "POST"})

    def do_POST(self) -> None:  # noqa: N802 - stdlib naming
        path = self.path.split("?", 1)[0]
        if path == MISSIONS_WEBHOOK_PATH:
            self._handle_mission_webhook()
            return
        if path == CONTACT_NOTICES_WEBHOOK_PATH:
            self._handle_contact_notice_webhook()
            return
        if path != MCP_PATH:
            self._send_empty(404)
            return
        profile = self._authorized_profile()
        if profile is None:
            self._send_empty(401, {"WWW-Authenticate": "Bearer"})
            return
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = -1
        if length < 0:
            self._jsonrpc_error(400, None, JSONRPC_INVALID_REQUEST, "Invalid Request")
            return
        if length > MAX_REQUEST_BYTES:
            self._send_empty(413)
            return
        raw = self.rfile.read(length) if length else b""
        try:
            message = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._jsonrpc_error(400, None, JSONRPC_PARSE_ERROR, "Parse error")
            return
        if not isinstance(message, dict):
            self._jsonrpc_error(400, None, JSONRPC_INVALID_REQUEST, "Invalid Request")
            return
        method = message.get("method")
        request_id = message.get("id")
        if message.get("jsonrpc") != "2.0" or not isinstance(method, str):
            safe_id = request_id if isinstance(request_id, (str, int)) and not isinstance(request_id, bool) else None
            self._jsonrpc_error(400, safe_id, JSONRPC_INVALID_REQUEST, "Invalid Request")
            return
        if request_id is None:
            # Notifications (e.g. notifications/initialized) never get a response.
            self._send_empty(202)
            return
        params = message.get("params")
        if params is not None and not isinstance(params, dict):
            self._jsonrpc_error(200, request_id, JSONRPC_INVALID_PARAMS, "Invalid params")
            return
        params = params or {}

        if method == "initialize":
            self._send_json(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": _initialize_result(params),
                },
            )
        elif method == "ping":
            self._send_json(200, {"jsonrpc": "2.0", "id": request_id, "result": {}})
        elif method == "tools/list":
            self._send_json(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {"tools": self.server.mcp.advertised_tool_schemas()},
                },
            )
        elif method == "tools/call":
            self._handle_tools_call(request_id, params, profile)
        else:
            self._jsonrpc_error(200, request_id, JSONRPC_METHOD_NOT_FOUND, "Method not found")

    def _handle_tools_call(
        self, request_id: Any, params: Mapping[str, Any], profile: str
    ) -> None:
        name = params.get("name")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(name, str) or not isinstance(arguments, dict):
            self._jsonrpc_error(200, request_id, JSONRPC_INVALID_PARAMS, "Invalid params")
            return
        if not self.server.mcp.is_known_tool(name):
            self._jsonrpc_error(200, request_id, JSONRPC_INVALID_PARAMS, "Unknown tool")
            return
        try:
            text = self.server.mcp.call_tool(name, arguments, profile=profile)
        except ChannelToolError as exc:
            logger.info(
                "mcp_tool_call tool=%s profile=%s outcome=denied reason=%s",
                name,
                profile,
                exc.reason,
            )
            result: dict[str, Any] = {
                "content": [{"type": "text", "text": exc.message}],
                "isError": True,
            }
        except Exception as exc:  # noqa: BLE001 - never leak internals to the model
            logger.warning(
                "mcp_tool_call_failed tool=%s profile=%s error_type=%s",
                name,
                profile,
                type(exc).__name__,
            )
            result = {
                "content": [{"type": "text", "text": "Internal error while running the tool."}],
                "isError": True,
            }
        else:
            logger.info("mcp_tool_call tool=%s profile=%s outcome=ok", name, profile)
            result = {"content": [{"type": "text", "text": text}], "isError": False}
        self._send_json(200, {"jsonrpc": "2.0", "id": request_id, "result": result})


    def _handle_mission_webhook(self) -> None:
        if not self.server.mcp.mission_webhook_enabled:
            self._send_json(503, {"error": "missions_webhook_disabled"})
            return
        provided = (self.headers.get(MISSION_WEBHOOK_SECRET_HEADER) or "").strip()
        if not self.server.mcp.verify_mission_webhook_secret(provided):
            self._send_json(401, {"error": "unauthorized"})
            return
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = -1
        if length < 0:
            self._send_json(400, {"error": "invalid_request"})
            return
        if length > MAX_REQUEST_BYTES:
            self._send_empty(413)
            return
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._send_json(400, {"error": "invalid_json"})
            return
        if not isinstance(payload, dict):
            self._send_json(400, {"error": "invalid_payload"})
            return
        received = time.monotonic()
        logger.info("mission_webhook_received")
        try:
            result = self.server.mcp.handle_mission_webhook(payload)
        except Exception as exc:  # noqa: BLE001 - never leak internals to webhook caller
            logger.warning(
                "mission_webhook_failed error_type=%s",
                type(exc).__name__,
            )
            self._send_json(500, {"error": "internal_error"})
            return
        logger.info(
            "mission_webhook_handled status=%s reason=%s duration_ms=%d",
            result.get("status", "-") if isinstance(result, dict) else "-",
            result.get("reason", "-") if isinstance(result, dict) else "-",
            int((time.monotonic() - received) * 1000),
        )
        self._send_json(200, result)

    def _handle_contact_notice_webhook(self) -> None:
        if not self.server.mcp.contact_notices_webhook_enabled:
            self._send_json(503, {"error": "contact_notices_webhook_disabled"})
            return
        provided = (
            self.headers.get(CONTACT_NOTICE_WEBHOOK_SECRET_HEADER) or ""
        ).strip()
        if not self.server.mcp.verify_contact_notice_webhook_secret(provided):
            self._send_json(401, {"error": "unauthorized"})
            return
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = -1
        if length < 0:
            self._send_json(400, {"error": "invalid_request"})
            return
        if length > MAX_REQUEST_BYTES:
            self._send_empty(413)
            return
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._send_json(400, {"error": "invalid_json"})
            return
        if not isinstance(payload, dict):
            self._send_json(400, {"error": "invalid_payload"})
            return
        received = time.monotonic()
        logger.info("contact_notice_webhook_received")
        try:
            status_code, result = self.server.mcp.handle_contact_notice_webhook(
                payload
            )
        except Exception as exc:  # noqa: BLE001 - never leak internals to webhook caller
            logger.warning(
                "contact_notice_webhook_failed error_type=%s",
                type(exc).__name__,
            )
            self._send_json(500, {"error": "internal_error"})
            return
        logger.info(
            "contact_notice_webhook_handled status_code=%d status=%s reason=%s duration_ms=%d",
            status_code,
            result.get("status", "-") if isinstance(result, dict) else "-",
            result.get("reason", "-") if isinstance(result, dict) else "-",
            int((time.monotonic() - received) * 1000),
        )
        self._send_json(status_code, result)


def _initialize_result(params: Mapping[str, Any]) -> dict[str, Any]:
    requested = params.get("protocolVersion")
    version = (
        requested
        if isinstance(requested, str) and requested in HANDSHAKE_PROTOCOL_VERSIONS
        else DEFAULT_PROTOCOL_VERSION
    )
    return {
        "protocolVersion": version,
        "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": {"name": MCP_SERVER_NAME, "version": MCP_SERVER_VERSION},
    }
