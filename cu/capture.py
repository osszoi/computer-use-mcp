"""Screen capture and the coordinate contract.

Three downscalers stack on a capture and this process controls none of them:
the Claude Code client clamps to a 2000x2000 box, then the API clamps to the
model's tier (1568px long edge on some models, 2576px on others). The server
cannot know which model is calling, and the model returns coordinates in
whatever space it finally saw.

So the invariant is: every image the model clicks from is <= MAX_LONG_EDGE on
its long edge, where all three stages are a no-op and scale is exactly 1.0 on
every model. Exceeding it is refused, never silently downscaled -- a silent
downscale is precisely the failure this design exists to prevent, and it
produces clean exit codes with clicks landing at ~78% of the intended offset.
"""

import shutil
import subprocess
import time
from collections import OrderedDict

# Above this, an image is resized by something we do not control.
MAX_LONG_EDGE = 1568

# 5120 * 0.3 = 1536 and 1440 * 0.3 = 432, both exact, so the inverse is a clean
# x10/3 with no half-pixel drift. 1536 also costs fewer visual tokens than 1568.
OVERVIEW_LONG_EDGE = 1536

FRAME_CACHE = 8


class CaptureError(RuntimeError):
    pass


class Frame:
    __slots__ = ("id", "origin", "scale_x", "scale_y", "width", "height", "png", "kind", "at")

    def __init__(self, fid, origin, scale_x, scale_y, width, height, png, kind):
        self.id = fid
        self.origin = origin
        self.scale_x = scale_x
        self.scale_y = scale_y
        self.width = width
        self.height = height
        self.png = png
        self.kind = kind
        self.at = time.time()

    @property
    def scale(self):
        return self.scale_x

    def to_screen(self, ix, iy):
        if not (0 <= ix < self.width and 0 <= iy < self.height):
            raise CaptureError(
                f"({ix},{iy}) is outside frame {self.id}, which is "
                f"{self.width}x{self.height}"
            )
        return (
            int(round(self.origin[0] + ix / self.scale_x)),
            int(round(self.origin[1] + iy / self.scale_y)),
        )

    def describe(self):
        ox, oy = self.origin
        return (
            f"frame={self.id} kind={self.kind} "
            f"image={self.width}x{self.height} "
            f"region={ox},{oy},{ox + int(round(self.width / self.scale_x))},"
            f"{oy + int(round(self.height / self.scale_y))} "
            f"scale={self.scale_x:.4f}"
        )


class Capturer:
    def __init__(self, display=":0", screen_size=None):
        self.display = display
        if shutil.which("ffmpeg") is None:
            raise CaptureError("ffmpeg not found; it is the capture backend")
        self.width, self.height = screen_size or self._x_geometry()
        self._frames = OrderedDict()
        self._n = 0

    @staticmethod
    def _x_geometry():
        out = subprocess.run(
            ["xdotool", "getdisplaygeometry"], capture_output=True, text=True, timeout=5
        )
        if out.returncode != 0:
            raise CaptureError("xdotool getdisplaygeometry failed")
        w, h = out.stdout.split()
        return int(w), int(h)

    def assert_geometry(self):
        """A capture whose size disagrees with X means the coordinate space moved.

        Enabling fractional scaling or plugging in a second monitor breaks the
        1:1 premise everything else rests on. Catch it at startup rather than as
        a week of mysterious click offsets.
        """
        png = self._grab(0, 0, self.width, self.height)
        w, h = png_size(png)
        if (w, h) != (self.width, self.height):
            raise CaptureError(
                f"capture is {w}x{h} but X reports {self.width}x{self.height}. "
                "Fractional scaling or a monitor change would do this; the 1:1 "
                "coordinate mapping is not safe."
            )
        return w, h

    def _grab(self, x, y, w, h, scale_to=None):
        cmd = [
            "ffmpeg", "-loglevel", "error",
            "-f", "x11grab",
            "-draw_mouse", "1",
            "-video_size", f"{w}x{h}",
            "-i", f"{self.display}+{x},{y}",
            "-frames:v", "1",
        ]
        if scale_to:
            cmd += ["-vf", f"scale={scale_to[0]}:{scale_to[1]}:flags=lanczos"]
        cmd += ["-f", "image2", "-c:v", "png", "-"]
        proc = subprocess.run(cmd, capture_output=True, timeout=20)
        if proc.returncode != 0 or not proc.stdout:
            raise CaptureError(
                f"ffmpeg x11grab failed: {proc.stderr.decode(errors='replace').strip()[:300]}"
            )
        return proc.stdout

    def _register(self, origin, scale_x, scale_y, w, h, png, kind):
        self._n += 1
        fid = f"f{self._n}"
        frame = Frame(fid, origin, scale_x, scale_y, w, h, png, kind)
        self._frames[fid] = frame
        while len(self._frames) > FRAME_CACHE:
            self._frames.popitem(last=False)
        return frame

    def overview(self):
        """The whole desktop, downscaled. Orientation only, not a click target."""
        long_edge = max(self.width, self.height)
        scale = OVERVIEW_LONG_EDGE / long_edge
        tw = int(round(self.width * scale))
        th = int(round(self.height * scale))
        tw -= tw % 2
        th -= th % 2
        png = self._grab(0, 0, self.width, self.height, scale_to=(tw, th))
        aw, ah = png_size(png)
        return self._register((0, 0), aw / self.width, ah / self.height, aw, ah, png, "overview")

    def region(self, x, y, w, h):
        """A 1:1 crop. Never resized -- oversized requests are refused."""
        x = max(0, min(int(x), self.width - 1))
        y = max(0, min(int(y), self.height - 1))
        w = max(2, min(int(w), self.width - x))
        h = max(2, min(int(h), self.height - y))
        w -= w % 2
        h -= h % 2
        if max(w, h) > MAX_LONG_EDGE:
            raise CaptureError(
                f"region {w}x{h} exceeds {MAX_LONG_EDGE}px on its long edge. "
                "Pick a smaller box: resizing it here would put your coordinates "
                "in a space the server cannot compute."
            )
        png = self._grab(x, y, w, h)
        aw, ah = png_size(png)
        if (aw, ah) != (w, h):
            raise CaptureError(f"asked for {w}x{h}, ffmpeg returned {aw}x{ah}")
        return self._register((x, y), 1.0, 1.0, aw, ah, png, "zoom")

    def get(self, frame_id):
        frame = self._frames.get(frame_id)
        if frame is None:
            known = ", ".join(self._frames) or "none"
            raise CaptureError(
                f"unknown frame {frame_id!r}; it may have been evicted. Known: {known}. "
                "Take a fresh capture rather than reusing coordinates."
            )
        self._frames.move_to_end(frame_id)
        return frame

    def resolve(self, frame_id, ix, iy):
        return self.get(frame_id).to_screen(ix, iy)

    @property
    def latest(self):
        return next(reversed(self._frames.values())) if self._frames else None


def png_size(data):
    """Width and height straight out of the IHDR chunk."""
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n":
        raise CaptureError("not a PNG")
    return (
        int.from_bytes(data[16:20], "big"),
        int.from_bytes(data[20:24], "big"),
    )
