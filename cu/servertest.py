"""python3 -m cu.servertest

Drives the MCP server over a real pipe, exactly as Claude Code would, and checks
the wire format as well as the behaviour.

Runs the server as a subprocess so the transport is genuinely exercised: a stray
print to stdout anywhere in the codebase would corrupt the stream and fail here.
"""

import base64
import json
import subprocess
import sys
import time

from .focus import FocusPolicy, activate
from .selftest import Scratch
from .windows import list_windows

BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[32m"
RED = "\033[31m"
RESET = "\033[0m"


class Client:
    """A minimal MCP client speaking to our server over stdio."""

    def __init__(self):
        self.proc = None
        self._id = 0

    def __enter__(self):
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "cu.server"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, bufsize=1,
        )
        self.request("initialize", {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "servertest", "version": "1"},
        })
        self.notify("notifications/initialized")
        return self

    def _send(self, payload):
        self.proc.stdin.write(json.dumps(payload) + "\n")
        self.proc.stdin.flush()

    def notify(self, method, params=None):
        self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def request(self, method, params=None, timeout=90):
        self._id += 1
        mid = self._id
        self._send({"jsonrpc": "2.0", "id": mid, "method": method,
                    "params": params or {}})
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            line = self.proc.stdout.readline()
            if not line:
                raise RuntimeError("server closed the stream")
            msg = json.loads(line)
            if msg.get("id") == mid:
                return msg
        raise TimeoutError(f"no reply to {method}")

    def call(self, tool, **args):
        return self.request("tools/call", {"name": tool, "arguments": args})

    def __exit__(self, *exc):
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.stdin.close()
                self.proc.wait(timeout=10)
            except Exception:
                self.proc.kill()
        return False


def blocks(reply):
    return reply.get("result", {}).get("content", [])


def text_of(reply):
    return "\n".join(b["text"] for b in blocks(reply) if b.get("type") == "text")


def images_of(reply):
    return [b for b in blocks(reply) if b.get("type") == "image"]


def is_error(reply):
    return reply.get("result", {}).get("isError", False)


def frame_id_in(reply):
    for token in text_of(reply).split():
        if token.startswith("frame="):
            return token.split("=", 1)[1]
    return None


def run():
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        tag = f"{GREEN}PASS{RESET}" if ok else f"{RED}FAIL{RESET}"
        print(f"  [{tag}] {name}")
        if detail:
            print(f"         {DIM}{detail}{RESET}")

    print(f"\n{BOLD}computer-use :: MCP server{RESET}\n")

    policy = FocusPolicy()
    own = policy.own_windows(list_windows())

    with Client() as c:
        # ---- protocol ----
        r = c.request("tools/list")
        tools = {t["name"]: t for t in r["result"]["tools"]}
        check("tools/list returns computer and desktop_state",
              set(tools) == {"computer", "desktop_state"},
              ", ".join(sorted(tools)))
        check("desktop_state is annotated read-only",
              tools["desktop_state"]["annotations"].get("readOnlyHint") is True,
              "so the client may treat it as concurrency-safe")
        check("computer is NOT annotated read-only",
              tools["computer"]["annotations"].get("readOnlyHint") is False,
              "parallel input injection would be a race")

        r = c.request("ping")
        check("ping answered", "result" in r)

        r = c.request("nonexistent/method")
        check("unknown method returns a JSON-RPC error",
              r.get("error", {}).get("code") == -32601, str(r.get("error")))

        # ---- desktop_state ----
        r = c.call("desktop_state", what="windows")
        body = text_of(r)
        check("desktop_state returns text and no image",
              body and not images_of(r),
              f"{len(body)} chars, 0 image tokens")
        check("window list carries titles and rects",
              "screen 5120x1440" in body and "windows:" in body,
              body.splitlines()[0] if body else "")

        r = c.call("desktop_state", what="status")
        check("status reports the guard state",
              "abort" in text_of(r) and "rate" in text_of(r))

        # ---- capture ----
        r = c.call("computer", action="screenshot")
        imgs = images_of(r)
        overview_frame = frame_id_in(r)
        first_is_text = blocks(r) and blocks(r)[0]["type"] == "text"
        check("screenshot returns text FIRST then an image",
              first_is_text and len(imgs) == 1,
              f"blocks: {[b['type'] for b in blocks(r)]}")
        check("the image is a real base64 PNG",
              imgs and base64.b64decode(imgs[0]["data"])[:8] == b"\x89PNG\r\n\x1a\n",
              f"mimeType={imgs[0]['mimeType'] if imgs else None}, "
              f"{len(imgs[0]['data']) // 1024 if imgs else 0} KB base64")
        check("the text carries a frame id and scale",
              overview_frame and "scale=0.3000" in text_of(r),
              text_of(r).splitlines()[1] if len(text_of(r).splitlines()) > 1 else "")
        check("the overview warns it is not a click target",
              "ORIENTATION ONLY" in text_of(r))

        r = c.call("computer", action="zoom", region=[2000, 400, 1280, 720])
        zoom_frame = frame_id_in(r)
        check("zoom returns a 1:1 frame",
              "scale=1.0000" in text_of(r) and len(images_of(r)) == 1,
              text_of(r).splitlines()[1] if zoom_frame else text_of(r)[:80])

        r = c.call("computer", action="zoom", region=[0, 0, 2000, 900])
        check("an oversized zoom is refused, not silently resized",
              is_error(r) and "1568" in text_of(r),
              text_of(r)[:110])

        r = c.call("computer", action="mouse_move", coordinate=[10, 10],
                   frame="f999")
        check("an unknown frame id is a hard error",
              is_error(r) and "unknown frame" in text_of(r),
              text_of(r)[:90])

        # ---- coordinate resolution through a frame ----
        r = c.call("computer", action="mouse_move", coordinate=[640, 360],
                   frame=zoom_frame)
        check("coordinates resolve through the frame registry",
              not is_error(r) and "(2640, 760)" in text_of(r),
              f"zoom origin (2000,400) + (640,360) -> {text_of(r).splitlines()[0]}")

        # ---- the self-denylist still holds through MCP ----
        if own:
            rect = own[0]["rect"]
            r = c.call("computer", action="left_click",
                       coordinate=[rect[0] + rect[2] // 2, rect[1] + rect[3] // 2])
            check("clicking into Claude Code's own terminal is refused",
                  is_error(r) and "own process tree" in text_of(r),
                  text_of(r)[:110])

        # ---- secret refusal ----
        r = c.call("computer", action="type", text="sk-ant-api03-" + "x" * 40)
        check("a credential-shaped string is refused",
              is_error(r) and "credential" in text_of(r),
              text_of(r)[:110])

        # ---- real actions against a scratch window ----
        with Scratch(400, 300, cols=70, rows=12, title="cu-servertest",
                     body="cat > /dev/null") as scratch:
            activate(scratch.wid)
            time.sleep(0.4)
            cx, cy = scratch.center()

            r = c.call("computer", action="left_click", coordinate=[cx, cy])
            check("a click on a neutral window succeeds",
                  not is_error(r), text_of(r).splitlines()[0] if not is_error(r)
                  else text_of(r)[:100])

            r = c.call("computer", action="type", text="hello from mcp")
            check("typing succeeds and reports the rate",
                  not is_error(r) and "wpm" in text_of(r),
                  text_of(r).splitlines()[0] if not is_error(r) else text_of(r)[:100])

            r = c.call("computer", action="key", text="Return")
            check("a named key works", not is_error(r),
                  text_of(r).splitlines()[0] if not is_error(r) else text_of(r)[:100])

            r = c.call("computer", action="scroll", scroll_direction="down",
                       scroll_amount=2, coordinate=[cx, cy])
            check("scrolling works", not is_error(r),
                  text_of(r).splitlines()[0] if not is_error(r) else text_of(r)[:100])

        # ---- context is attached to every result ----
        r = c.call("computer", action="cursor_position")
        check("results carry cursor context", "cursor=" in text_of(r), text_of(r)[:60])

        if own:
            activate(own[0]["id"])

        stderr_tail = ""
    passed = sum(1 for _, ok in results if ok)
    total = len(results)
    print()
    if passed == total:
        print(f"  {GREEN}{BOLD}{passed}/{total} checks passed{RESET} — "
              f"the server speaks MCP correctly.\n")
        return 0
    print(f"  {RED}{BOLD}{passed}/{total} checks passed{RESET}\n")
    for name, ok in results:
        if not ok:
            print(f"    {RED}x{RESET} {name}")
    print()
    return 1


def main():
    try:
        return run()
    except Exception as exc:
        print(f"\n{RED}servertest error:{RESET} {exc}\n", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
