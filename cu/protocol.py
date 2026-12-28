"""Minimal MCP stdio transport: newline-delimited JSON-RPC 2.0.

Deliberately dependency-free. Installing the official SDK here would mean a venv
(this interpreter is EXTERNALLY-MANAGED), and a venv hardcodes an absolute
interpreter path into the MCP config that breaks on the next `brew upgrade
python` with an unhelpful error. A tools-only server needs three methods.

stdout carries protocol frames and nothing else. Every diagnostic goes to
stderr; a stray print corrupts the stream.
"""

import json
import queue
import sys
import threading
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
        self._lock = threading.Lock()
        self._current = None
        self._cancelled = set()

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
        lines = queue.Queue()
        threading.Thread(target=self._read, args=(stream or sys.stdin, lines), daemon=True).start()
        while (line := lines.get()) is not None:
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

    def _read(self, stream, lines):
        # its own thread so a cancel gets through while a tool is still running
        try:
            for line in stream:
                line = line.strip()
                if line and not self._cancel(line):
                    lines.put(line)
        finally:
            lines.put(None)

    def _cancel(self, line):
        if '"notifications/cancelled"' not in line:
            return False
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            return False
        if not isinstance(msg, dict) or msg.get("method") != "notifications/cancelled":
            return False
        mid = (msg.get("params") or {}).get("requestId")
        with self._lock:
            self._cancelled.add(mid)
            if mid is not None and mid == self._current:
                log(f"request {mid} cancelled")
                self.handler.cancel()
        return True

    def _begin(self, mid):
        with self._lock:
            if mid in self._cancelled:
                self._cancelled.discard(mid)
                return False
            self._current = mid
            self.handler.uncancel()
            return True

    def _end(self, mid):
        """False when the client gave up on it: a cancelled request gets no answer."""
        with self._lock:
            self._current = None
            wanted = mid not in self._cancelled
            self._cancelled.discard(mid)
            return wanted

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
            if not self._begin(mid):
                return
            try:
                result = {"content": self.handler.call(name, args), "isError": False}
            except Exception as exc:
                # A failed tool is a result with isError, not a protocol error:
                # the model needs to read the reason and adapt.
                log(f"tool {name} failed:", traceback.format_exc())
                result = {
                    "content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}],
                    "isError": True,
                }
            if self._end(mid):
                self._result(mid, result)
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
