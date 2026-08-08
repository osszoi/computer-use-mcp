"""Minimal MCP stdio transport: newline-delimited JSON-RPC 2.0.

Deliberately dependency-free. Installing the official SDK here would mean a venv
(this interpreter is EXTERNALLY-MANAGED), and a venv hardcodes an absolute
interpreter path into the MCP config that breaks on the next `brew upgrade
python` with an unhelpful error. A tools-only server needs three methods.

stdout carries protocol frames and nothing else. Every diagnostic goes to
stderr; a stray print corrupts the stream.
"""

import json
import sys
import traceback

# Echoed back when the client asks for one of these; otherwise we answer with
# PREFERRED and let the client decide whether it can proceed.
SUPPORTED_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
PREFERRED_VERSION = SUPPORTED_VERSIONS[0]

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


def log(*parts):
    print(*parts, file=sys.stderr, flush=True)


class Protocol:
    def __init__(self, server_name, server_version, handler):
        self.name = server_name
        self.version = server_version
        self.handler = handler
        self.initialized = False

    # --- framing ---

    @staticmethod
    def _send(payload):
        sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        sys.stdout.flush()

    def _result(self, mid, result):
        self._send({"jsonrpc": "2.0", "id": mid, "result": result})

    def _error(self, mid, code, message, data=None):
        err = {"code": code, "message": message}
        if data is not None:
            err["data"] = data
        self._send({"jsonrpc": "2.0", "id": mid, "error": err})

    # --- dispatch ---

    def serve(self, stream=None):
        stream = stream or sys.stdin
        for line in stream:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                self._error(None, PARSE_ERROR, f"invalid JSON: {exc}")
                continue
            try:
                self._dispatch(msg)
            except Exception as exc:  # never let one bad call kill the server
                log("unhandled:", traceback.format_exc())
                if isinstance(msg, dict) and msg.get("id") is not None:
                    self._error(msg.get("id"), INTERNAL_ERROR, str(exc))

    def _dispatch(self, msg):
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            self._error(msg.get("id") if isinstance(msg, dict) else None,
                        INVALID_REQUEST, "expected JSON-RPC 2.0")
            return

        method = msg.get("method")
        mid = msg.get("id")
        params = msg.get("params") or {}

        # notifications carry no id and must never be answered
        if mid is None:
            if method == "notifications/initialized":
                self.initialized = True
            return

        if method == "initialize":
            asked = params.get("protocolVersion")
            version = asked if asked in SUPPORTED_VERSIONS else PREFERRED_VERSION
            client = (params.get("clientInfo") or {}).get("name", "?")
            log(f"initialize from {client}, protocol {version}")
            self._result(mid, {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": self.name, "version": self.version},
            })
            return

        if method == "ping":
            self._result(mid, {})
            return

        if method == "tools/list":
            self._result(mid, {"tools": self.handler.tools()})
            return

        if method == "tools/call":
            name = params.get("name")
            args = params.get("arguments") or {}
            if not name:
                self._error(mid, INVALID_PARAMS, "missing tool name")
                return
            try:
                content = self.handler.call(name, args)
            except Exception as exc:
                # A failed tool is a result with isError, not a protocol error:
                # the model needs to read the reason and adapt.
                log(f"tool {name} failed:", traceback.format_exc())
                self._result(mid, {
                    "content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}],
                    "isError": True,
                })
                return
            self._result(mid, {"content": content, "isError": False})
            return

        # We advertise no resources or prompts, but answering these keeps
        # clients that probe anyway from logging errors.
        if method == "resources/list":
            self._result(mid, {"resources": []})
            return
        if method == "prompts/list":
            self._result(mid, {"prompts": []})
            return

        self._error(mid, METHOD_NOT_FOUND, f"unknown method {method!r}")
