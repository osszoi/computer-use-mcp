"""python3 -m cu.canceltest

Proves a cancelled call stops where it is. No devices, nothing is typed: a fake
tool steps through the real abort latch over the real protocol.
"""

import contextlib
import io
import json
import os
import sys
import threading
import time

from .guard import AbortError, AbortLatch
from .protocol import Protocol


class Slow:
    def __init__(self):
        self.latch = AbortLatch()
        self.steps = 0

    def tools(self):
        return []

    def cancel(self):
        self.latch.cancel()

    def uncancel(self):
        self.latch.uncancel()

    def call(self, name, args):
        self.steps = 0
        if name == "wait":
            self.latch.sleep(5)
        for _ in range(args.get("steps", 0)):
            self.latch.check()
            self.steps += 1
            time.sleep(0.02)
        return [{"type": "text", "text": f"{self.steps} steps"}]


def run():
    failed = []

    def check(name, ok):
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}")
        if not ok:
            failed.append(name)

    slow = Slow()
    r, w = os.pipe()
    client = os.fdopen(w, "w", buffering=1)
    out = io.StringIO()

    def send(method, mid=None, **params):
        msg = {"jsonrpc": "2.0", "method": method, "params": params}
        client.write(json.dumps(msg if mid is None else {**msg, "id": mid}) + "\n")

    def answers():
        return {m["id"]: m for m in map(json.loads, out.getvalue().splitlines())}

    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        proto = Protocol("t", "1", slow)
        server = threading.Thread(target=proto.serve, args=(os.fdopen(r),))
        server.start()

        send("tools/call", 1, name="type", arguments={"steps": 500})
        time.sleep(0.2)
        send("notifications/cancelled", requestId=1)
        time.sleep(0.1)
        stopped_at = slow.steps
        time.sleep(0.2)
        still = slow.steps

        send("tools/call", 2, name="type", arguments={"steps": 3})
        time.sleep(0.2)

        started = time.monotonic()
        send("tools/call", 3, name="wait", arguments={})
        time.sleep(0.1)
        send("notifications/cancelled", requestId=3)
        send("tools/call", 4, name="type", arguments={"steps": 1})
        while 4 not in answers() and time.monotonic() - started < 6:
            time.sleep(0.02)
        waited = time.monotonic() - started

        send("tools/call", 5, name="type", arguments={"steps": 10})
        send("tools/call", 6, name="type", arguments={"steps": 10})
        send("notifications/cancelled", requestId=6)
        send("notifications/cancelled", requestId=99)
        time.sleep(0.6)
        client.close()
        server.join(3)

    got = answers()
    check("a cancelled call stops in the middle", 0 < stopped_at < 100 and still == stopped_at)
    check("a cancelled call is not answered", 1 not in got and 3 not in got)
    check("the next call runs as if nothing happened", "3 steps" in json.dumps(got.get(2)))
    check("a wait is cut short", waited < 1.5)
    check("a call cancelled while queued never runs", 5 in got and 6 not in got)
    check("cancelling never trips the hard latch", slow.latch.status()["trips"] == 0)

    latch = AbortLatch()
    latch.cancel()
    with latch.unwinding():
        latch.check()
    try:
        latch.check()
        lifted = False
    except AbortError:
        lifted = True
    check("held buttons can still be released after a cancel", lifted)
    return not failed


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
