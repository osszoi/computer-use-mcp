# computer-use

Driver-level desktop control for Claude Code, over MCP. Claude sees the screen
through screenshots and drives the mouse and keyboard through a **virtual kernel
input device** — not through XTEST.

## Why kernel-level

`xdotool` and friends inject via XTEST, which enters *inside* the X server,
downstream of libinput. Those events are flagged synthetic, are invisible to
anything reading `/dev/input/*` directly (games, VMs, remote-desktop clients),
and do not exist at all on Wayland.

This creates a real device with `/dev/uinput`. Events enter at the kernel and
traverse kernel → libinput → X → app, exactly like a physical keyboard.

```
$ python3 -m cu.proof

  Phase A — XTEST via xdotool
  Phase B — our kernel device

  [PASS] XTEST motion is invisible to libinput (0 events, want 0)
  [PASS] our motion reaches libinput (12 events, want 12)
         all attributed to event30  kind=POINTER_MOTION_ABSOLUTE
  [PASS] libinput enumerates our device
  [PASS] XTEST device self-identifies as synthetic
  [PASS] our device carries no XTEST marker
  [PASS] our device is driven by the libinput X driver (16 properties)
  [PASS] our device has NO pointer acceleration
  [PASS] our device exposes absolute axes
  [PASS] our device is a real kernel input device

  9/9 checks passed — input is driver-level.
```

That asymmetry is structural, not incidental: XTEST *cannot* appear in
libinput's stream.

## Status

| Stage | | |
|---|---|---|
| S1 | driver core + proof | **done** |
| S2 | pointer accuracy, buttons, scroll, drag | **done** |
| S3 | capture + coordinate round-trip | **done** |
| S4 | focus contract | **done** |
| S5 | keyboard | **done** |
| S6 | guards | **done** |
| S7 | MCP wiring | **done** |

```
$ python3 -m cu.sweep

  X sweep   (all 5120 columns, y=720)        5120 probes   ok
  Y sweep   (all 1440 rows, x=2560)          1440 probes   ok
  corners   (4)                                 4 probes   ok
  random    (5000, seed 1337)                5000 probes   ok
  repeat    (200x same pixel)                 200 probes   ok

  11,764 probes in 9.3s  (0.791 ms/probe)
  0 errors — every pixel reachable exactly.
```

`python3 -m cu.selftest` covers buttons, scroll and drag against a scratch
xterm it spawns itself, verified through libinput's event stream.

## Requirements

Everything the driver needs is stdlib. No compiler, no wheels, no venv.

- Linux with `uinput` (built in on Ubuntu 24.04; a module on Arch, loaded on demand)
- python3 >= 3.11, `libxkbcommon`, `ffmpeg`
- write access to `/dev/uinput` (see below); membership of the `input` group
  for the touch-to-abort guard to read your real devices
- **X11** (Ubuntu/GNOME on Xorg): `libX11.so.6`, `xinput`, `xdotool`, `xprop`,
  `xwininfo`, `xmodmap`
- **Hyprland** (Omarchy): `grim` for capture, `wl-clipboard` for the Unicode
  fallback, nothing else — window state, cursor and keymap come over Hyprland's
  own IPC socket
- `libinput debug-events` (`libinput-tools`) and `xterm` for the self-tests only

Any other Wayland compositor is refused at startup rather than half-served
through XWayland, where native windows are invisible and focus reads as `0x0`.

## Setup

`/dev/uinput` needs to be writable by your user. On both Ubuntu 24.04 and Arch
that ACL is granted by a udev `uaccess` tag — and by default the *only* rule
providing it ships with Steam (`steam-devices` / `60-steam-input.rules`).
Install our own so the driver does not silently depend on Steam staying
installed:

```sh
sudo ./install/install-udev-rule.sh
```

Verify:

```sh
getfacl -p /dev/uinput | grep '^user:'
#  user:<you>:rw-
```

## Display servers

The driver is a kernel device and does not care what is drawing the screen.
Everything around it does — where the cursor is, what windows exist, what the
keymap is, how to grab pixels — so that lives behind `cu/backend.py`, picked
from the environment at startup: `HYPRLAND_INSTANCE_SIGNATURE` set → Hyprland,
otherwise X11, `CU_BACKEND=x11|hyprland` to force. The same `session`, `focus`,
`capture` and `keyboard` code runs on both; `python3 -m cu.settings`,
`cu.proof` and `cu.keytest` print which one is in effect.

| | X11 | Hyprland |
|---|---|---|
| cursor, screen | `libX11` via ctypes (25µs) | IPC socket (20µs; `hyprctl` would be 4ms) |
| windows, focus | `xdotool`/`xprop`/`xwininfo`, EWMH | one `clients` JSON call; `hl.dsp.focus({ window = "address:…" })` |
| capture | `ffmpeg x11grab` | `grim`, scaled through `ffmpeg` for the overview |
| device bound? | `xinput list` | `devices` JSON |
| keymap source | `_XKB_RULES_NAMES` on the root window | `getoption input:kb_*` — XWayland's root drops the options |
| Unicode fallback | spare keycode + `xmodmap` | `wl-copy` + a real `ctrl+v` |
| screen locked? | `org.gnome.ScreenSaver` | `LOCK` in a monitor's `solitaryBlockedBy` |
| pref pinning | `xinput set-prop` | `hl.device({ name, natural_scroll = false, left_handed = false })` |

**Absolute motion maps to the whole layout on Hyprland too.** Measured on a
5120×1440 monitor: every one of the sweep's 11,764 probes landed on the exact
pixel, with no acceleration, and the device is bound ~56ms after creation.
Multi-monitor layouts are untested; the coordinate space is the bounding box of
all outputs in logical pixels.

**Hyprland names devices by slug and dedupes with a suffix.** `Logitech M720
Triathlon` becomes `logitech-m720-triathlon`, and a second device with the same
kernel name becomes `logitech-m720-triathlon-2`. Since our devices deliberately
borrow real hardware names, nothing here identifies them by name: bind detection
waits for a *new* matching entry, and the guards tell our nodes apart by vendor
id `0xC1A0` in `/proc/bus/input/devices`.

**Hyprland ≥ 0.56 dispatches are Lua.** `hyprctl dispatch focuswindow
address:…` no longer parses; the argument is evaluated as `hl.dispatch(<text>)`.
The backend sends the Lua form (`hl.dsp.focus({ window = "address:0x…" })`) and
falls back to the classic string on older releases. An unknown window comes back
as a *warning*, not `ok`, so anything but `ok` is treated as failure.

**No z-order query exists on Hyprland.** `window_at` ranks fullscreen above
floating above tiled (which never overlap), the special workspace above all,
and breaks ties by focus recency. Windows on other workspaces are listed but
marked not visible, exactly as on X.

**Unicode on Wayland is a paste.** There is no per-client keycode table to
borrow from, so a run of characters the layout cannot type goes to the
clipboard and is pasted with a real `ctrl+v` on our keyboard device; the
previous clipboard text is put back afterwards. Terminals want `ctrl+shift+v`
and will not receive it — the ASCII path is unaffected. `cu.keytest` skips that
one check on Hyprland for this reason.

## Design notes

**Two devices, not one.** The pointer declares `ABS_X`/`ABS_Y` plus
`BTN_LEFT/RIGHT/MIDDLE`; the keyboard declares only key codes 1–247. Mixing
`KEY_*` and `BTN_*` on one node makes X misclassify the keyboard as a mouse.
Declaring `REL_X`/`REL_Y` alongside `ABS_X`/`ABS_Y` is fatal — libinput logs
*"Discarding absolute event from relative device"* and every absolute move
fails.

**`BTN_LEFT` is load-bearing.** An ABS device without a mouse button gets
`ID_INPUT=1` but not `ID_INPUT_MOUSE`, so X never binds it as a pointer at all:
writes succeed and the cursor never moves.

**Absolute, not relative.** Relative motion goes through libinput pointer
acceleration — a requested 1000px delta was measured arriving as 3500px,
nonlinearly. Absolute devices bypass acceleration entirely, which is why
`xinput list-props` on our device shows no `Accel Profile` at all.

**Interior-pixel aiming with an alternating fraction.** The kernel silently
drops an `EV_ABS` whose value equals the axis's last reported value, so asking
for the same pixel twice would be a no-op. Each emit alternates between 0.35
and 0.65 of the way into the target pixel: the code always changes, the pixel
never does.

**Settle detection, not a sleep.** `UI_DEV_CREATE` returns in ~0.3ms and the
devnode appears at ~0.5ms, but X does not bind the device until 46–70ms.
Injecting before that loses events *silently*. The session polls for the device
to appear in `xinput` rather than guessing.

**Crash safety comes from the kernel.** On process death the device disappears
and the kernel calls `input_dev_release_keys()`, synthesizing releases for
anything held. No reaper needed.

**Scroll signs are inverted between layers.** The kernel's `REL_WHEEL_HI_RES`
treats positive as *away from the user* (up); libinput normalises to positive
being *down*. A correct down-scroll therefore emits `-120` and is reported as
`+15`. One detent is 120 hi-res units, and whole detents are the default —
X only converts the smooth-scroll valuator to legacy buttons 4/5 once the
accumulated distance crosses a hardcoded increment of 15, so sub-detent
scrolling is invisible to apps that only handle those buttons.

**Desktop preferences are pinned off on our device.** gnome-settings-daemon
pushes the user's mouse settings onto every new pointer, and Hyprland's global
`input` block applies to every device. Left-handed would swap
`BTN_LEFT`/`BTN_RIGHT` and turn every `left_click` into a context menu; natural
scrolling would invert every scroll. Claude's "left click" is a semantic primary
click, not a hand preference, so both are forced to 0 at startup.

**The kernel adds a joystick node.** `joydev_match()` only rejects devices
declaring `BTN_TOUCH` or `BTN_DIGI`, so an ABS-plus-buttons pointer gets a
`/dev/input/js*` node whether it wants one or not. Harmless in practice: udev
tags the device `ID_INPUT_MOUSE` and *not* `ID_INPUT_JOYSTICK`, which is what
SDL2 and Steam filter on, so nothing enumerates it as a controller.

## The coordinate contract

Three downscalers stack on a capture and this process controls none of them:
the Claude Code client clamps to a 2000x2000 box, then the API clamps to the
model's tier. The server cannot know which model is calling, and the model
returns coordinates in whatever space it *finally* saw — so an oversized image
means clicks land at a fraction of the intended offset, with clean exit codes
everywhere and no error at any layer.

The invariant: **every image the model clicks from is ≤1568px on its long
edge**, where all three stages are a no-op and scale is exactly 1.0 on every
model. Oversized regions are refused, never resized.

| mode | resolution | scale | visual tokens | purpose |
|---|---|---|---|---|
| `overview` | 1536×432 | exactly 0.300 | ~880 | orientation only — a 15px label renders at 4.5px |
| `zoom` | ≤1568 long edge | 1.000 | ~1196 at 1280×720 | what you actually click from |
| `desktop_state` | text | — | **0** | window titles and rects, exact and free |

Every capture mints a frame id; the server keeps an 8-entry LRU of
`{origin, scale}` and resolves `screen = origin + image / scale` itself. The
model reads pixels off the picture in front of it and names which picture —
it never does arithmetic. An unknown or evicted frame id is a hard error.

`python3 -m cu.roundtrip` proves the formula matches reality: it puts a
uniquely-coloured window on screen, finds it *in the captured image*, converts
those pixels back to screen coordinates, and moves the real cursor there. The
0.3× and 1:1 paths independently resolve the same physical point to within one
pixel of each other.

## The focus contract

uinput has no per-window targeting. Unlike `xdotool type --window <id>`, events
always follow focus, exactly like a physical keyboard. And Claude Code runs in a
terminal *on the screen it is driving* — so without a gate, the first `type`
call types into its own prompt, `Return` submits it, and the agent reads its own
injected text back as a user turn.

The server resolves its own process ancestry at startup and denies any window
owned by it:

```
bash → claude → bash → kitty (pid 806015) → systemd

DENIED: window 0x900000b belongs to pid 806015 (kitty),
        which is an ancestor of this server
```

**Keyboard and pointer need separate gates**, because X routes them
differently: keystrokes go to the *focused* window, clicks and scrolls go to the
window *under the pointer*. A focus-only denylist would happily let a click
through to a window it would refuse to type into. So `check()` guards keys and
`check_point()` guards clicks, the latter resolving the topmost window at a
coordinate through `_NET_CLIENT_LIST_STACKING`. Drags check both endpoints — one
that starts safely can still release into our own window.

Cursor movement and capture are never gated. They are observation, not input.

Focus is also verified *after* every burst, not only before: a GNOME overview,
an Alt-Tab, or a notification stealing focus mid-sequence would silently
redirect the remaining keystrokes somewhere else.

Activation uses an EWMH `_NET_ACTIVE_WINDOW` client message — X protocol, not
input injection — so `focus_window` does not weaken the driver-level guarantee.

**Window geometry comes from `xwininfo` only** (X11; Hyprland reports `at`
and `size` directly). Both `xdotool
getwindowgeometry` and `wmctrl -lG` add a window's offset-within-frame to an
already-absolute coordinate — measured here, they report `1812,700` where
`xwininfo` correctly reports `1800,644` with a relative offset of `12,56`. The
wrong numbers look entirely plausible, so the bug presents as bad aim rather
than as a geometry error. CSD windows additionally carry invisible
`_GTK_FRAME_EXTENTS` shadow, which is subtracted — clicks computed from the raw
rect land in transparent shadow and pass through to whatever is behind.

## Connecting it to Claude Code

```sh
claude mcp add desktop -s user -- /home/eduardo/Work/personal/computer-use/bin/computer-use-mcp
```

That writes a single entry to `~/.claude.json` saying how to *launch* the
server. There is no daemon and no port: Claude Code spawns the command as a
subprocess when a session starts, talks to it over that subprocess's
stdin/stdout, and kills it when the session ends. The virtual input devices
exist only while it runs.

The tools arrive as `mcp__desktop__computer` and `mcp__desktop__desktop_state`.
A session already running when you add the server will not see them until it
reconnects.

**stdio only, deliberately.** An HTTP transport would turn a local tool into a
desktop-control endpoint reachable by anything that can open that port. There is
no bind address to harden and no auth to write because there is no socket.

The launcher exists so the config entry depends on neither the working directory
nor `PYTHONPATH`. The driver is stdlib-only, so any `python3 >= 3.11` on PATH
works — there is no venv to go stale on a `brew upgrade`.

## Configuration

Settings live in **`config.toml`** at the repo root. Precedence is
`argument > environment variable > config file > built-in default`.

```sh
python3 -m cu.settings          # what is in effect, and where each value came from
```

### Typing speed

```toml
[typing]
wpm = 65        # words per minute; CU_WPM overrides
jitter = 0.0    # randomise each interval by +/- this fraction; CU_JITTER overrides
```

`wpm` uses the standard typing-test definition — **5 characters = 1 word**,
spaces included — so a score from an online typing test can be pasted straight
in and Claude will type at your speed.

```sh
python3 -m cu.typespeed --table   # WPM -> ms per character reference
python3 -m cu.typespeed 65        # type a sample and report the rate achieved
```

Pacing is deadline-based rather than a fixed sleep per character, so emit time
does not accumulate into drift — a requested 65 WPM measures 65 WPM. 40 is an
average adult, 65–75 a developer who types all day, 90–120 fast. Speed does not
affect correctness; the driver is byte-exact at every rate tested. It does
affect wall-clock: at 65 WPM a 200-character string takes about 37 seconds.

## The keyboard

Scancodes are positional: `KEY_Q` means *the physical key where Q sits*, and X
applies the layout to decide what character that produces. So the char→scancode
table is compiled from the live keymap through libxkbcommon, seeded from
`_XKB_RULES_NAMES` on the root window — never from a hardcoded US table, which
is the bug behind ydotool's "keyboard layout setting ignored".

**XKB virtual keycodes are not real keys.** `LVL3`, `LVL5`, `ALT`, `META`,
`SUPR` and `HYPR` sit in the keycode range and report keysyms, so subtracting 8
yields an evdev code that no physical key produces — pressing it does nothing
while the table claims it works. They are excluded by XKB key name; real keys
carry physical position names like `AE01` and `LFSH`. On this machine that
correctly reports Level3/Level5 as *unavailable* rather than pointing at
phantom keys, because `compose:ralt` binds Right Alt to `Multi_key` and there is
no AltGr at all.

**Tables are keyed by keysym value, not name.** `Page_Down` and `Next` are the
same keysym (`0xff56`), and X defines neither `Esc` nor `Enter` — both resolve
to 0. Keying by value plus an alias table means the names a model actually
reaches for all work.

**Type one character per write.** Batching keystrokes into a single `os.write`
delivers them to X in one instant and applications drop them: measured, 64-char
batches lost 22 of 95 characters and 8-char batches lost 8, while
one-character-per-write was byte-exact at every delay tried. Average rate was
not the variable — burstiness was.

**Unicode goes through a spare X keycode** (on X11; see *Display servers* for
Wayland). Characters the layout cannot
produce get a temporarily-bound spare keycode (`xmodmap -e "keycode 93 =
U00E1"`), a tap, and a restore in a `finally`. The pool is read before use so a
live binding belonging to another tool is never clobbered, and X needs ~30ms to
process the `MappingNotify` before the tap — without that wait the first
character of a Unicode run is silently dropped.

**Modifiers work on pointer actions.** `modifiers: "ctrl"` or `"ctrl+shift"` on
any click, on `left_click_drag` and on `scroll` — so ctrl+click, shift+click and
ctrl+scroll-to-zoom all work. The modifier is held on the keyboard device while
the pointer acts, which is what a hand does, with a 20ms settle so X sees it
before the button event arrives. Release happens in a `finally` routed through
the abort latch's unwinding path: an exception or a mid-action abort cannot
strand ctrl in the down state, which would silently change the meaning of every
later keystroke. A keyboard-only chord stays `action="key"` with
`text="ctrl+s"`.

**Your hands are checked first.** Every burst is preceded by an `EVIOCGKEY`
sweep of the real keyboards. If a modifier is physically held the burst is
refused, because the corruption cannot be undone from here: the kernel drops a
release for a key our device never pressed, so emitting an explicit Shift-up
does nothing.

```
$ python3 -m cu.keytest

  [PASS] refuses to type into Claude Code's own terminal
  [PASS] all 95 printable ASCII characters arrive byte-exact
  [PASS] ctrl+d reached the shell as EOF
  [PASS] Unicode the layout cannot type: áñ─中
  [PASS] Return, BackSpace and Tab behave as named keys
  [PASS] the spare-keycode pool is restored after Unicode typing
```

It types into a scratch xterm running `cat > file` and compares the bytes that
actually arrived, so layout translation errors cannot hide.

## Chaining

A newline in typed text presses Return, as in `xdotool type` -- left to the
keymap it resolved to `KEY_LINEFEED` (evdev 101), a key no physical keyboard
has, so it silently did nothing. "Type the query and submit" is therefore one
call: `type "broodyquest\n"`.

For several inputs in a row, `action="batch"` takes `steps`, an ordered list of
the same argument objects (`key`, `type`, clicks, `scroll`, `focus_window`,
`wait`, ...), run under one driver lease with nothing observed between them.
Each step is still gated individually -- rate cap, blind streak, focus, abort
latch -- and the first failure stops the batch and names the step. The tool
description tells the model to look again only after something changes what
is on screen, not after every keystroke.

## Sharing one desktop between sessions

The virtual devices can only be owned by one process at a time — two would
create two device pairs fighting over a single cursor. But a session only
*needs* them while it is actually clicking or typing, which is a tiny fraction
of the time it spends thinking.

So the driver is taken on demand and handed back after a few seconds idle.
A session that wants it waits rather than failing, and the handoff happens with
nobody killing a process:

```
$ python3 -m cu.sharetest

  [PASS] both servers start and list tools
  [PASS] both can read desktop state simultaneously
  [PASS] both can screenshot simultaneously
  [PASS] no driver was taken just to look
  [PASS] A takes the driver when it acts
  [PASS] B takes over once A goes idle, without anyone being killed
  [PASS] still only one device pair after the handoff
```

**Looking never takes the lease.** Screenshots, zoom and window listing are
ffmpeg and X queries, not uinput, so any number of sessions can watch the same
screen at once. Only input contends.

Re-acquiring costs ~73ms — cheap enough that holding on between actions buys
almost nothing, which is why `idle_release_seconds` defaults to 3. A failed
acquire names the process holding it rather than just refusing.

## Guards

**Cancel.** When the client cancels a call (Esc in Claude Code sends
`notifications/cancelled`), it stops at the next keystroke or pointer step,
releases whatever it was holding and the next call runs normally. It does not
count towards the hard latch.

**Touch to abort.** Any input from your real keyboard or mouse aborts whatever
is in flight. The latch is checked *between emitted events*, so a drag stops
mid-motion and a typed string stops mid-word rather than after finishing.

```sh
python3 -m cu.guardtest --live   # it types; you touch the mouse; it stops
```

The subtle part is unwinding. Aborting while `BTN_LEFT` is down means the
button must still be released — and the release is itself an emit, so a naive
latch blocks its own cleanup and leaves the button held until the process dies.
Cleanup therefore runs inside `unwinding()`, a thread-local depth counter that
lets those emits through while everything else stays refused. The test verifies
the result with `EVIOCGKEY` against our own device node, i.e. the kernel's
opinion rather than our bookkeeping.

It **auto-clears** after `abort_quiet_seconds` of stillness. Aborting only the
current action would let the model retry straight back into a runaway, but
demanding a manual re-arm after every accidental brush would be unusable — so
it stays blocked while you are still touching things and releases itself once
you stop. After `hard_latch_after` aborts that were never explicitly resumed it
stops auto-clearing, so a runaway cannot simply be waited out.

With `carry_on_after_touch = true` (or `CU_CARRY_ON=1`) a touch still cuts the
action that is running, but the next one waits until you have been still for
`abort_quiet_seconds` (`CU_ABORT_QUIET`) and then goes on, without hard latch
and without telling the model to ask you. Off by default.

Measured on this machine: **zero events across 30 device nodes in 8 seconds of
idle**, so the watcher does not false-positive on a quiet desk.

**Screen lock and VT.** Refuses to act while the screen is locked
(`org.gnome.ScreenSaver.GetActive`, ~7 ms uncached and 1 s TTL) or while another
virtual terminal is in the foreground (session `VTNr` vs
`/sys/class/tty/tty0/active`). The lock check **fails closed** — an unanswerable
D-Bus query during automation is exactly when acting blind is worst.

**Rate caps.** `actions_per_minute` bounds runaway loops. Separately,
`max_actions_without_capture` refuses to keep acting blind, which structurally
enforces the screenshot-and-verify step the model otherwise skips by assuming
its last action worked. Both raise rather than throttle silently — an error
makes the model re-plan, a throttle just makes it think the machine is slow.

**Secret scanning** at the single text-typing choke point, with only
structurally distinctive prefixes on by default. Entropy-style rules
(`long_base64`, `long_hex`) exist but are off, because they match git SHAs and
checksums — a false positive here costs more than a miss, since it teaches you
to distrust the guard.

**Audit log** at `~/.local/state/computer-use`, directory `0700` and files
`0600`, written atomically via a `.part` file and `os.replace`. Frames are
unredacted screen contents by explicit choice, so retention (`audit_max_frames`,
`audit_max_age_days`) is a security control and is enforced on **every** write —
enforcing it periodically leaves the overshoot sitting on disk.

There is deliberately **no window blocklist**. Anything focused is reachable
except this server's own terminal (see the focus contract). That was a choice:
supervision plus instant abort, rather than a static policy that has to be kept
correct.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

Covers the uinput ABI (ioctl numbers re-derived from `_IOC` arithmetic, struct
sizes) and the absolute encoder arithmetic. Neither test creates a device or
injects input.

## Layout

```
cu/_uapi.py     kernel ABI constants and struct formats
cu/device.py    one virtual device: declare, create, emit, destroy
cu/x11.py       ctypes libX11 for XQueryPointer and screen geometry
cu/session.py   both devices, flock singleton, lifecycle, absolute encoder
cu/watch.py     read the real input devices (interference, and S6's abort latch)
cu/capture.py   ffmpeg x11grab, the frame registry, the size invariant
cu/windows.py   desktop state as text, z-order, geometry via xwininfo
cu/focus.py     process-ancestry denylist, EWMH activation, focus guards
cu/keymap.py    libxkbcommon: char -> (scancode, modifiers)
cu/keyboard.py  typing, chords, Unicode fallback, EVIOCGKEY pre-flight
cu/guard.py     abort latch, lock/VT, rate caps, secret scan, audit log
cu/config.py    config.toml loader with env overrides
cu/lease.py     on-demand driver ownership, so sessions can share the desktop
cu/protocol.py  MCP stdio transport (JSON-RPC 2.0, dependency-free)
cu/server.py    the two tools; python3 -m cu.server
bin/computer-use-mcp   launcher used by the MCP config entry

python3 -m cu.proof       driver-level injection proof
python3 -m cu.sweep       absolute encoder accuracy sweep
python3 -m cu.selftest    buttons, scroll, drag
python3 -m cu.roundtrip   capture -> coordinate -> cursor
python3 -m cu.focustest   focus contract
python3 -m cu.keytest     keyboard round-trip
python3 -m cu.guardtest   guards (--live to abort it yourself)
python3 -m cu.servertest  MCP server over a real pipe
python3 -m cu.sharetest   two sessions sharing one desktop
python3 -m cu.canceltest  a cancelled call stops halfway (no devices, types nothing)
python3 -m cu.settings    what configuration is in effect
python3 -m cu.typespeed   type a sample at a given WPM
```
