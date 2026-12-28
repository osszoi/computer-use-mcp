"""python3 -m cu.server

The MCP server. Exposes `computer` and `desktop_state` over stdio.

Result contract: a TEXT block ALWAYS comes first, then the image if there is
one. The text carries the frame id, the region in screen coordinates, the scale,
the cursor position and the focused window -- everything needed to turn a pixel
in the picture back into a place on the screen.

`structuredContent` is never set. Claude Code drops every text block from a
result that has it, which here would silently delete the frame id while the
image survives.
"""

import base64
import sys
import time

from . import backend as _backend
from . import windows
from .capture import CaptureError, Capturer
from .focus import FocusError, FocusPolicy, activate
from .guard import AbortError, GuardError, Guards
from .keyboard import Keyboard, KeyboardError
from .keymap import Keymap, KeymapError
from .lease import DriverLease
from .protocol import Protocol, log

NAME = "computer-use"
VERSION = "0.1.0"

COMPUTER_DESCRIPTION = """Control the real desktop: see the screen, move the mouse, click, type.

HOW TO AIM. Never guess coordinates.
1. desktop_state -> window titles and exact rects as text. Free, no image. Start here.
2. action="screenshot" -> the whole 5120x1440 desktop at 0.3 scale. This is an
   ORIENTATION MAP ONLY: a 15px label renders at 4.5px and will be misread.
   Use it to find WHICH window and ROUGHLY where.
3. action="zoom" with a region -> that rectangle at 1:1, legible. CLICK FROM THIS.
4. After acting, zoom again and check it worked. Do not assume.

COORDINATES. Every capture returns a frame id (f1, f2...). Read coordinates
straight off the image you were given and pass its frame id; the server converts
to screen space. Never do the arithmetic yourself. Omit `frame` only when you
mean raw screen coordinates.

Put the cursor tip on the CENTRE of the target. Prefer keyboard shortcuts over
mouse for menus, dropdowns and scrollbars -- they are far more reliable.

CHAINING. Do not stop to look between steps that need no observation. A newline
in `text` presses Return, so "type the query and submit" is ONE call:
action="type", text="broodyquest\n". For several inputs in a row use
action="batch" with `steps`, an ordered list of the same argument objects:
  steps=[{"action":"key","text":"ctrl+l"}, {"action":"type","text":"youtube.com\n"}]
  steps=[{"action":"left_click","coordinate":[x,y],"frame":"f4"}, {"action":"type","text":"query\n"}]
Every step is still gated (focus, abort, rate) and the batch stops at the first
failure, naming the step. Look again (zoom) only after something that changes
what is on screen -- a page load, a dialog, a submit -- not after every keystroke.

MODIFIERS. Pass `modifiers` to qualify a pointer action: ctrl+click, shift+click,
ctrl+scroll to zoom. It works on every click, on left_click_drag and on scroll.
A keyboard-only chord is action="key" with text="ctrl+s".

Input is injected as a real kernel input device, so it goes wherever focus is.
Typing into the wrong window is the main hazard; use desktop_state and
focus_window first. The user can abort anything by touching their own mouse."""

DESKTOP_STATE_DESCRIPTION = """Desktop state as text. No image, no visual tokens, exact numbers.

what="windows" (default): every window with its title, WM_CLASS, and exact
screen rect, topmost first, plus which one has focus and which are on other
workspaces. This is the cheapest and most reliable way to orient -- reading
titles off a downscaled screenshot does not work.
what="screen": resolution, work area, monitors.
what="cursor": pointer position.
what="status": guard state -- abort latch, rate limits, audit log."""

ACTIONS = [
    "screenshot", "zoom", "cursor_position", "mouse_move",
    "left_click", "right_click", "middle_click", "double_click", "triple_click",
    "left_click_drag", "left_mouse_down", "left_mouse_up",
    "scroll", "type", "key", "hold_key", "wait", "focus_window", "resume", "batch",
]

# Steps a batch may contain: everything that acts, nothing that only looks.
BATCH_ACTIONS = [
    a for a in ACTIONS
    if a not in ("screenshot", "zoom", "cursor_position", "resume", "batch")
]

CLICKS = {
    "left_click": ("left", 1),
    "right_click": ("right", 1),
    "middle_click": ("middle", 1),
    "double_click": ("left", 2),
    "triple_click": ("left", 3),
}


class Handler:
    """Looking is free; acting takes the driver.

    Screenshots, zoom and window listing need no virtual devices, so several
    Claude Code sessions can watch the same screen at once. Only input takes the
    machine-wide driver lease, and it is handed back when idle so another
    session can pick it up without anyone killing a process.
    """

    def __init__(self):
        self.capturer = None
        self.backend = None
        self.policy = None
        self.guards = None
        self.lease = None
        self._keymap = None

    # --- lazy start, so tools/list works even if the display is unavailable ---

    def _ensure_view(self):
        """Everything needed to look at the screen. No uinput, no lock."""
        if self.capturer is not None:
            return
        self.backend = _backend.get()
        width, height = self.backend.screen_size()
        self.capturer = Capturer(screen_size=(width, height))
        self.capturer.assert_geometry()
        self.policy = FocusPolicy()
        self.guards = Guards()
        self.guards.__enter__()
        self.lease = DriverLease(
            policy=self.policy, guards=self.guards, on_acquire=self._on_acquire
        ).start_watchdog()
        log(f"view ready: {self.backend.name} {width}x{height}; driver acquired on demand")

    def _on_acquire(self, session):
        log(f"driver acquired: pointer {session.pointer.evdev_path}")

    @property
    def width(self):
        return self.capturer.width

    @property
    def height(self):
        return self.capturer.height

    def _keyboard_for(self, session):
        """A Keyboard bound to the current lease, reusing the compiled keymap."""
        if self._keymap is None:
            self._keymap = Keymap()
        return Keyboard(session, keymap=self._keymap)

    def shutdown(self):
        if self.lease is not None:
            self.lease.shutdown()
            self.lease = None
        if self.guards is not None:
            self.guards.__exit__(None, None, None)
            self.guards = None
        if self.backend is not None:
            _backend.shutdown()
            self.backend = None

    # --- tool declarations ---

    def tools(self):
        return [
            {
                "name": "computer",
                "description": COMPUTER_DESCRIPTION,
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ACTIONS,
                                   "description": "what to do"},
                        "coordinate": {
                            "type": "array", "items": {"type": "integer"},
                            "minItems": 2, "maxItems": 2,
                            "description": "[x, y] read off the frame given in `frame`",
                        },
                        "start_coordinate": {
                            "type": "array", "items": {"type": "integer"},
                            "minItems": 2, "maxItems": 2,
                            "description": "[x, y] where a drag begins",
                        },
                        "region": {
                            "type": "array", "items": {"type": "integer"},
                            "minItems": 4, "maxItems": 4,
                            "description": "[x, y, width, height] for zoom; "
                                           "max 1568 on the long edge",
                        },
                        "frame": {
                            "type": "string",
                            "description": "frame id the coordinates were read from "
                                           "(f1, f2...). Omit for raw screen coordinates.",
                        },
                        "text": {"type": "string",
                                 "description": "text to type, or a key name such as "
                                                "'Return', 'ctrl+s', 'Page_Down'"},
                        "scroll_direction": {"type": "string",
                                             "enum": ["up", "down", "left", "right"]},
                        "scroll_amount": {"type": "integer",
                                          "description": "wheel detents (default 3)"},
                        "repeat": {"type": "integer", "description": "repeat a key"},
                        "modifiers": {
                            "type": "string",
                            "description": "modifiers to hold during a click, drag or "
                                           "scroll, e.g. 'ctrl', 'shift', 'ctrl+shift'. "
                                           "For a keyboard chord use action='key' with "
                                           "text='ctrl+s' instead.",
                        },
                        "duration": {"type": "number",
                                     "description": "seconds, for wait and hold_key"},
                        "wpm": {"type": "number",
                                "description": "typing speed override; defaults to config"},
                        "window_id": {"type": "string",
                                      "description": "window to focus, e.g. 0x2c00083"},
                        "steps": {
                            "type": "array",
                            "items": {"type": "object"},
                            "description": "for action='batch': ordered list of "
                                           "argument objects, each with its own "
                                           "`action`, run in one call with no "
                                           "observation between them",
                        },
                        "allow_own_window": {
                            "type": "boolean",
                            "description": "Bypass the refusal to touch Claude Code's "
                                           "own terminal. Only set this when the user "
                                           "explicitly asked for that window. Audited.",
                        },
                    },
                    "required": ["action"],
                },
                "annotations": {
                    "title": "Computer",
                    # deliberately not read-only: parallel input injection is a race
                    "readOnlyHint": False,
                    "destructiveHint": False,
                    "openWorldHint": False,
                },
            },
            {
                "name": "desktop_state",
                "description": DESKTOP_STATE_DESCRIPTION,
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "what": {"type": "string",
                                 "enum": ["windows", "screen", "cursor", "status"]},
                    },
                },
                "annotations": {
                    "title": "Desktop state",
                    "readOnlyHint": True,
                    "openWorldHint": False,
                },
            },
        ]

    # --- helpers ---

    def _resolve(self, coordinate, frame_id):
        if coordinate is None:
            return None
        x, y = int(coordinate[0]), int(coordinate[1])
        if frame_id:
            return self.capturer.resolve(frame_id, x, y)
        return x, y

    def _context(self, extra=None):
        bits = []
        if extra:
            bits.append(extra)
        try:
            bits.append(f"cursor={self.backend.cursor()}")
        except Exception:
            pass
        try:
            wid = windows.active_window_id()
            if wid:
                props = windows.window_props(wid)
                bits.append(
                    f"focused=0x{wid:x} {props.get('wm_class') or '?'} "
                    f"{(props.get('title') or '')[:48]!r}"
                )
        except Exception:
            pass
        st = self.guards.latch.status() if self.guards else {}
        if st.get("latched") and not self.guards.latch.carry_on:
            bits.append("ABORT LATCHED")
        return "\n".join(bits)

    @staticmethod
    def _text(s):
        return {"type": "text", "text": s}

    @staticmethod
    def _image(png):
        return {"type": "image",
                "data": base64.b64encode(png).decode(),
                "mimeType": "image/png"}

    def _frame_result(self, frame, note=""):
        header = frame.describe()
        if note:
            header = f"{note}\n{header}"
        # text FIRST, then the image
        return [self._text(f"{header}\n{self._context()}"), self._image(frame.png)]

    # --- dispatch ---

    def cancel(self):
        if self.guards is not None:
            self.guards.latch.cancel()

    def uncancel(self):
        if self.guards is not None:
            self.guards.latch.uncancel()

    def call(self, name, args):
        if name == "desktop_state":
            return self._desktop_state(args)
        if name != "computer":
            raise ValueError(f"unknown tool {name!r}")
        return self._computer(args)

    def _desktop_state(self, args):
        what = args.get("what", "windows")
        self._ensure_view()
        if what == "status":
            state = dict(self.guards.status())
            state["driver_lease"] = self.lease.status()
            lines = [f"{k}: {v}" for k, v in state.items()]
            return [self._text("\n".join(lines))]
        if what == "cursor":
            return [self._text(f"cursor={self.backend.cursor()}")]
        if what == "screen":
            return [self._text(
                f"screen {self.width}x{self.height}\n"
                f"work area {windows.work_area()}\n"
                f"monitors {windows.monitors()}\n"
                f"current desktop {windows.current_desktop()}"
            )]
        return [self._text(windows.describe(self.width, self.height))]

    def _computer(self, args):
        action = args.get("action")
        if self.guards is not None:
            self.guards.latch.wait_for_quiet()
        if action not in ACTIONS:
            raise ValueError(f"action must be one of {ACTIONS}")
        self._ensure_view()

        frame_id = args.get("frame")
        coord = args.get("coordinate")

        if action == "resume":
            self.guards.latch.resume()
            return [self._text("abort latch cleared; actions are allowed again.\n"
                               + self._context())]

        if action == "cursor_position":
            return [self._text(f"cursor={self.backend.cursor()}")]

        if action == "wait":
            duration = min(float(args.get("duration", 1.0)), 10.0)
            self.guards.latch.check()
            self.guards.latch.sleep(duration)
            return [self._text(f"waited {duration}s\n{self._context()}")]

        if action == "screenshot":
            self.guards.session.check()
            frame = self.capturer.overview()
            self.guards.note_capture()
            self._audit("screenshot", {"frame": frame.id}, frame.png)
            return self._frame_result(
                frame,
                "ORIENTATION ONLY at 0.3 scale -- small text is unreadable here. "
                "Zoom before clicking anything smaller than a window.",
            )

        if action == "zoom":
            region = args.get("region")
            if not region:
                raise ValueError("zoom needs region=[x, y, width, height]")
            x, y, w, h = (int(v) for v in region)
            if frame_id:
                x, y = self.capturer.resolve(frame_id, x, y)
                src = self.capturer.get(frame_id)
                w = int(round(w / src.scale_x))
                h = int(round(h / src.scale_y))
            self.guards.session.check()
            frame = self.capturer.region(x, y, w, h)
            self.guards.note_capture()
            self._audit("zoom", {"frame": frame.id, "region": [x, y, w, h]}, frame.png)
            return self._frame_result(frame, "1:1 -- click from this frame.")

        if action == "focus_window":
            return [self._text(f"{self._focus_window(args)}\n{self._context()}")]

        allow_own = bool(args.get("allow_own_window"))

        if action == "batch":
            return self._batch(args.get("steps"), allow_own)

        # Everything below produces input, so it needs the driver. The lease is
        # taken here and handed back when idle, which is what lets another
        # Claude Code session use the desktop without this one exiting.
        self.guards.before_action(action)
        pre = self._pre_frame()

        with self.lease.use() as s:
            if allow_own:
                log(f"OVERRIDE: {action} allowed against our own window")
                with s.unguarded("allow_own_window"):
                    return self._perform(s, action, args, frame_id, coord, pre, allow_own)
            return self._perform(s, action, args, frame_id, coord, pre, allow_own)

    def _focus_window(self, args):
        wid = args.get("window_id")
        if not wid:
            raise ValueError("focus_window needs window_id")
        target = int(wid, 16) if str(wid).startswith("0x") else int(wid)
        denied, reason, _ = self.policy.inspect(target)
        if denied:
            raise FocusError(f"refusing to focus that window: {reason}")
        ok = activate(target)
        return f"{'focused' if ok else 'could not focus'} 0x{target:x}"

    def _batch(self, steps, allow_own):
        """Several input actions under one lease, with nothing observed between.

        Each step is gated exactly as if it were its own call: rate cap, blind
        streak, focus, abort latch. The first failure stops the batch and names
        the step, so the model knows how far it got.
        """
        if not isinstance(steps, list) or not steps:
            raise ValueError("batch needs steps=[{action:..., ...}, ...]")
        for n, step in enumerate(steps, 1):
            if not isinstance(step, dict) or step.get("action") not in BATCH_ACTIONS:
                raise ValueError(
                    f"step {n}: action must be one of {BATCH_ACTIONS}, got "
                    f"{step.get('action') if isinstance(step, dict) else step!r}"
                )

        lines = []
        pre = self._pre_frame()
        with self.lease.use() as s:
            for n, step in enumerate(steps, 1):
                action = step["action"]
                try:
                    if action == "wait":
                        duration = min(float(step.get("duration", 1.0)), 10.0)
                        self.guards.latch.check()
                        self.guards.latch.sleep(duration)
                        summary = f"waited {duration}s"
                    elif action == "focus_window":
                        summary = self._focus_window(step)
                    else:
                        self.guards.before_action(action)
                        if allow_own:
                            log(f"OVERRIDE: {action} allowed against our own window")
                            with s.unguarded("allow_own_window"):
                                out = self._perform(s, action, step, step.get("frame"),
                                                    step.get("coordinate"), pre, allow_own)
                        else:
                            out = self._perform(s, action, step, step.get("frame"),
                                                step.get("coordinate"), pre, allow_own)
                        summary = out[0]["text"].split("\n", 1)[0]
                except Exception as exc:
                    done = "\n".join(lines) + ("\n" if lines else "")
                    raise type(exc)(
                        f"{done}step {n}/{len(steps)} ({action}) failed: {exc} -- "
                        f"steps {n}..{len(steps)} did not run"
                    ) from exc
                lines.append(f"step {n}/{len(steps)}: {summary}")
        return [self._text("\n".join(lines) + f"\n{self._context()}")]

    def _perform(self, s, action, args, frame_id, coord, pre, allow_own=False):

        if action == "mouse_move":
            x, y = self._resolve(coord, frame_id)
            landed, _ = s.move_to_verified(x, y)
            self._audit(action, {"screen": [x, y], "override": allow_own}, pre)
            return [self._text(f"moved to {landed}\n{self._context()}")]

        if action in CLICKS:
            button, count = CLICKS[action]
            point = self._resolve(coord, frame_id)
            mods = args.get("modifiers")
            with self._keyboard_for(s).holding(mods):
                if point:
                    s.click(button, count=count, x=point[0], y=point[1])
                else:
                    s.click(button, count=count)
            self._audit(action, {"screen": list(point) if point else None,
                                 "modifiers": mods, "override": allow_own}, pre)
            label = f"{mods}+{action}" if mods else action
            return [self._text(
                f"{label} at {point or s.cursor()}\n{self._context()}")]

        if action == "left_mouse_down":
            point = self._resolve(coord, frame_id)
            if point:
                s.move_to_verified(*point)
            s.button("left", True)
            self._audit(action, {"screen": list(point) if point else None}, pre)
            return [self._text(f"left button down at {s.cursor()}\n{self._context()}")]

        if action == "left_mouse_up":
            s.button("left", False)
            self._audit(action, {}, pre)
            return [self._text(f"left button up at {s.cursor()}\n{self._context()}")]

        if action == "left_click_drag":
            start = self._resolve(args.get("start_coordinate"), frame_id)
            end = self._resolve(coord, frame_id)
            if not start or not end:
                raise ValueError("left_click_drag needs start_coordinate and coordinate")
            mods = args.get("modifiers")
            with self._keyboard_for(s).holding(mods):
                s.drag(start[0], start[1], end[0], end[1])
            self._audit(action, {"from": list(start), "to": list(end),
                                 "modifiers": mods}, pre)
            label = f"{mods}+drag" if mods else "dragged"
            return [self._text(f"{label} {start} -> {end}\n{self._context()}")]

        if action == "scroll":
            direction = args.get("scroll_direction")
            if not direction:
                raise ValueError("scroll needs scroll_direction")
            amount = int(args.get("scroll_amount", 3))
            point = self._resolve(coord, frame_id)
            mods = args.get("modifiers")
            with self._keyboard_for(s).holding(mods):
                if point:
                    s.scroll(direction, amount, x=point[0], y=point[1])
                else:
                    s.scroll(direction, amount)
            self._audit(action, {"direction": direction, "detents": amount,
                                 "modifiers": mods}, pre)
            label = f"{mods}+scroll" if mods else "scrolled"
            return [self._text(
                f"{label} {direction} {amount} detents at {point or s.cursor()}"
                f"\n{self._context()}")]

        if action == "type":
            text = args.get("text")
            if not text:
                raise ValueError("type needs text")
            self.guards.secrets.check(text)
            stats = self._keyboard_for(s).type_text(text, wpm=args.get("wpm"))
            self._audit(action, {"chars": len(text), "wpm": stats.get("wpm"),
                                 "override": allow_own}, pre)
            return [self._text(
                f"typed {stats['typed']} characters at {stats['wpm']} wpm "
                f"({stats['direct']} direct, {stats['unicode']} via keymap remap)"
                f"\n{self._context()}")]

        if action == "key":
            combo = args.get("text")
            if not combo:
                raise ValueError("key needs text, e.g. 'ctrl+s' or 'Return'")
            self._keyboard_for(s).key(combo, repeat=int(args.get("repeat", 1)))
            self._audit(action, {"combo": combo, "override": allow_own}, pre)
            return [self._text(f"pressed {combo}\n{self._context()}")]

        if action == "hold_key":
            combo = args.get("text")
            duration = float(args.get("duration", 0.2))
            self._keyboard_for(s).hold(combo, duration)
            self._audit(action, {"key": combo, "duration": duration}, pre)
            return [self._text(f"held {combo} for {duration}s\n{self._context()}")]

        raise ValueError(f"unhandled action {action!r}")

    # --- audit ---

    # Capturing a fresh overview costs ~180ms, which is more than most actions.
    # The model is supposed to look before acting, so a recent frame is usually
    # already in hand; its age is recorded so the log stays honest.
    PRE_FRAME_MAX_AGE = 2.0

    def _pre_frame(self):
        if not (self.guards and self.guards.audit and self.guards.audit.capture_frames):
            return None, None
        latest = self.capturer.latest
        if latest is not None:
            age = time.time() - latest.at
            if age <= self.PRE_FRAME_MAX_AGE:
                return latest.png, round(age, 3)
        try:
            frame = self.capturer.overview()
            return frame.png, 0.0
        except CaptureError:
            return None, None

    def _audit(self, action, detail, pre):
        if not (self.guards and self.guards.audit):
            return
        png, age = pre if isinstance(pre, tuple) else (pre, None)
        detail = dict(detail or {})
        if age is not None:
            detail["frame_age_s"] = age
        try:
            self.guards.audit.record(action, detail, png)
        except Exception as exc:
            log(f"audit write failed: {exc}")


def main():
    handler = Handler()
    proto = Protocol(NAME, VERSION, handler)
    log(f"{NAME} {VERSION} starting on stdio")
    try:
        proto.serve()
    except KeyboardInterrupt:
        pass
    finally:
        handler.shutdown()
        log("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
