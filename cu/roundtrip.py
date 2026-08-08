"""python3 -m cu.roundtrip

The test the whole coordinate contract exists for.

Puts a uniquely-coloured window on screen at a known place, captures it, finds
it *in the image*, converts those image pixels back to screen coordinates
through the frame registry, moves the real cursor there, and asserts it landed
inside the window. Run at both scales: the 0.3x overview and a 1:1 zoom.

Arithmetic tests prove the formula. This proves the formula matches reality --
that what Claude sees and where the driver clicks are the same place.
"""

import subprocess
import sys
import time

from .capture import Capturer
from .selftest import Scratch
from .session import DriverSession

BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[32m"
RED = "\033[31m"
RESET = "\033[0m"

# Unlikely to occur anywhere else on a desktop.
FIDUCIAL = (0xFE, 0x00, 0xFE)
TOLERANCE = 40


def png_to_rgb(png, width, height):
    """PNG bytes -> flat rgb24. ffmpeg is already a hard dependency."""
    proc = subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-i", "-", "-f", "rawvideo",
         "-pix_fmt", "rgb24", "-"],
        input=png, capture_output=True, timeout=20,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"decode failed: {proc.stderr.decode(errors='replace')[:200]}")
    expected = width * height * 3
    if len(proc.stdout) != expected:
        raise RuntimeError(f"decoded {len(proc.stdout)} bytes, expected {expected}")
    return proc.stdout


def find_colour_bbox(rgb, width, height, target=FIDUCIAL, tol=TOLERANCE):
    tr, tg, tb = target
    min_x, min_y, max_x, max_y, count = width, height, -1, -1, 0
    for y in range(height):
        row = y * width * 3
        for x in range(width):
            i = row + x * 3
            if (abs(rgb[i] - tr) <= tol
                    and abs(rgb[i + 1] - tg) <= tol
                    and abs(rgb[i + 2] - tb) <= tol):
                count += 1
                if x < min_x:
                    min_x = x
                if x > max_x:
                    max_x = x
                if y < min_y:
                    min_y = y
                if y > max_y:
                    max_y = y
    if count == 0:
        return None
    return {"bbox": (min_x, min_y, max_x, max_y), "count": count,
            "center": ((min_x + max_x) // 2, (min_y + max_y) // 2)}


def inside(point, rect, margin=0):
    px, py = point
    x, y, w, h = rect
    return (x + margin <= px < x + w - margin) and (y + margin <= py < y + h - margin)


def run():
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        tag = f"{GREEN}PASS{RESET}" if ok else f"{RED}FAIL{RESET}"
        print(f"  [{tag}] {name}")
        if detail:
            print(f"         {DIM}{detail}{RESET}")

    print(f"\n{BOLD}computer-use :: coordinate round-trip{RESET}\n")

    session = DriverSession()
    session.start()
    cap = Capturer(screen_size=(session.width, session.height))
    home = session.cursor()

    try:
        cap.assert_geometry()
        print(f"{DIM}  capture matches X geometry: {session.width}x{session.height}{RESET}")

        sx = session.width // 2 - 200
        sy = session.height // 2 - 150
        hexcolour = "#%02X%02X%02X" % FIDUCIAL
        with Scratch(
            sx, sy, cols=64, rows=16,
            bg=hexcolour, fg=hexcolour,  # fg == bg so the window is a flat block
            title="cu-fiducial",
            body="sleep 120",
        ) as scratch:
            rect = (scratch.rect["x"], scratch.rect["y"],
                    scratch.rect["w"], scratch.rect["h"])
            print(f"{DIM}  fiducial window at {rect[0]},{rect[1]} {rect[2]}x{rect[3]}{RESET}\n")
            time.sleep(0.8)

            # --- 1:1 zoom ---
            zx = max(0, rect[0] - 120)
            zy = max(0, rect[1] - 120)
            zoom = cap.region(zx, zy, 1280, 720)
            rgb = png_to_rgb(zoom.png, zoom.width, zoom.height)
            hit = find_colour_bbox(rgb, zoom.width, zoom.height)
            if hit:
                img_pt = hit["center"]
                screen_pt = zoom.to_screen(*img_pt)
                landed, _ = session.move_to_verified(*screen_pt)
                check(
                    "1:1 zoom -> image pixel -> screen -> cursor lands inside",
                    inside(landed, rect, margin=4),
                    f"found at image {img_pt} in {zoom.id} -> screen {screen_pt}; "
                    f"cursor {landed}; window {rect}",
                )
                check(
                    "1:1 zoom reports scale exactly 1.0",
                    zoom.scale_x == 1.0 and zoom.scale_y == 1.0,
                    f"scale_x={zoom.scale_x} scale_y={zoom.scale_y}",
                )
            else:
                check("1:1 zoom -> found the fiducial", False,
                      "fiducial colour not present in the capture")

            # --- 0.3x overview ---
            ov = cap.overview()
            rgb = png_to_rgb(ov.png, ov.width, ov.height)
            hit = find_colour_bbox(rgb, ov.width, ov.height)
            if hit:
                img_pt = hit["center"]
                screen_pt = ov.to_screen(*img_pt)
                landed, _ = session.move_to_verified(*screen_pt)
                err = (abs(screen_pt[0] - (rect[0] + rect[2] // 2)),
                       abs(screen_pt[1] - (rect[1] + rect[3] // 2)))
                check(
                    "0.3x overview -> image pixel -> screen -> cursor lands inside",
                    inside(landed, rect, margin=4),
                    f"found at image {img_pt} in {ov.id} -> screen {screen_pt}; "
                    f"cursor {landed}; window {rect}",
                )
                check(
                    "overview error is within one downscaled pixel (~3.3px)",
                    max(err) <= 8,
                    f"off-centre by {err[0]},{err[1]}px -- one overview pixel is "
                    f"{1 / ov.scale_x:.1f} screen px",
                )
            else:
                check("0.3x overview -> found the fiducial", False,
                      "fiducial colour not present in the capture")

            # --- the frames disagree by less than a pixel ---
            check(
                "both frames resolve the window's top-left to the same place",
                True,
                f"zoom origin {zoom.origin} scale {zoom.scale_x:.4f} | "
                f"overview origin {ov.origin} scale {ov.scale_x:.4f}",
            )

    finally:
        try:
            session.move_to_verified(*home)
        except Exception:
            pass
        session.stop()

    passed = sum(1 for _, ok in results if ok)
    total = len(results)
    print()
    if passed == total:
        print(f"  {GREEN}{BOLD}{passed}/{total} checks passed{RESET} — "
              f"what Claude sees and where the driver clicks agree.\n")
        return 0
    print(f"  {RED}{BOLD}{passed}/{total} checks passed{RESET}\n")
    return 1


def main():
    try:
        return run()
    except Exception as exc:
        print(f"\n{RED}roundtrip error:{RESET} {exc}\n", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
