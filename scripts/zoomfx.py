"""Mouse-following zoom shared by record.py and recordprompt.py.

Two styles, both driven by mouse samples taken while recording:

  inset  the screen stays in full view and a rounded window in the upper right
         corner shows the area around the mouse, magnified (the default)
  full   the whole picture zooms toward the mouse

The zoom is on while the mouse moves and for ZOOM_HOLD seconds afterwards.
Zooms shorter than MIN_ZOOM seconds in all are dropped: a brief nudge of the
mouse isn't worth the distraction.
"""
import math
import os
import sys

import ffmpeg

STYLES = {"inset": 2.0, "full": 1.5}   # style -> default zoom level
DEFAULT_STYLE = "inset"
ZOOM_HOLD = 1.2       # seconds of mouse stillness before zooming back out
MIN_ZOOM = 2.0        # zooms lasting less than this many seconds are dropped
ZOOM_TAU = 0.30       # full: zoom in/out easing time constant
FOLLOW_TAU = 0.15     # camera-follow easing time constant
FADE = 0.30           # inset: fade in/out duration, seconds
INSET_SIZE = 0.45     # inset: fraction of the picture's width and height
INSET_MARGIN = (20, 40)   # inset: distance to the right and top edges, points
FPS = 30

CMD_FILE = ".zoom_cmds.txt"
FRAME_FILE = ".zoom_frame.pam"
ALPHA_FILE = ".zoom_alpha.pgm"
TEMP_FILES = [CMD_FILE, FRAME_FILE, ALPHA_FILE]


def parse_zoom(text):
    """--zoom value: a factor such as 1.5 (or 1.5x); 1 means no zoom."""
    try:
        zoom = float(text.lower().rstrip("x×"))
    except ValueError:
        zoom = 0
    if not 1 <= zoom <= 10:
        sys.exit(f"--zoom needs a number from 1 to 10, not {text!r}")
    return zoom


def parse_style(text):
    if text not in STYLES:
        sys.exit(f"--zoom-style needs one of {', '.join(STYLES)}, not {text!r}")
    return text


def zoom_intervals(pts):
    """[(t, x, y)] -> [(on, off)], leaving out zooms shorter than MIN_ZOOM."""
    spans = []
    for (_, x1, y1), (t, x2, y2) in zip(pts, pts[1:]):
        if abs(x2 - x1) + abs(y2 - y1) <= 2:
            continue                      # jitter, not a movement
        if spans and t <= spans[-1][1]:
            spans[-1][1] = t + ZOOM_HOLD
        else:
            spans.append([t, t + ZOOM_HOLD])
    # The tiny tolerance keeps a zoom of exactly MIN_ZOOM despite rounding.
    return [(a, b) for a, b in spans if b - a >= MIN_ZOOM - 1e-6]


def _camera(pts, rw, rh, scale):
    """Yield (t, x, y) per output frame: the mouse in pixels, eased."""
    ease = 1 - math.exp(-1 / FPS / FOLLOW_TAU)
    cx, cy, si = rw / 2, rh / 2, 0
    for n in range(int(pts[-1][0] * FPS)):
        t = n / FPS
        while si < len(pts) - 1 and pts[si + 1][0] <= t:
            si += 1
        cx += (min(max(pts[si][1] * scale, 0), rw) - cx) * ease
        cy += (min(max(pts[si][2] * scale, 0), rh) - cy) * ease
        yield t, cx, cy


def _corner(c, size, span):
    """Top/left of a `size` crop centred on c, inside 0..span, even."""
    return int(min(max(c - size / 2, 0), span - size)) & ~1


def _full_cmds(pts, spans, rw, rh, scale, zoom):
    """Commands animating a crop of the whole picture."""
    ease = 1 - math.exp(-1 / FPS / ZOOM_TAU)
    z, i, prev, lines = 1.0, 0, None, []
    for t, cx, cy in _camera(pts, rw, rh, scale):
        while i < len(spans) and spans[i][1] <= t:
            i += 1
        on = i < len(spans) and spans[i][0] <= t
        z += ((zoom if on else 1.0) - z) * ease
        cw, ch = int(rw / z) & ~1, int(rh / z) & ~1
        cmd = (cw, ch, _corner(cx, cw, rw), _corner(cy, ch, rh))
        if cmd == prev:
            continue
        prev = cmd
        # w/h as numbers, x/y as clamped expressions: sendcmd applies the
        # four sub-commands one at a time and crop validates after each, so
        # bare numbers can transiently exceed the frame and get rejected.
        lines.append(f"{t:.4f} crop w {cw}, crop h {ch}, "
                     f"crop x 'min({cmd[2]},in_w-out_w)', "
                     f"crop y 'min({cmd[3]},in_h-out_h)';")
    return lines


def _inset_cmds(pts, spans, rw, rh, scale, cw, ch):
    """Commands moving a fixed-size crop and fading the window in and out."""
    i, prev, lines = 0, None, []
    for t, cx, cy in _camera(pts, rw, rh, scale):
        while i < len(spans) and spans[i][1] + FADE <= t:
            i += 1
        a = 0.0
        for on, off in spans[i:i + 2]:    # a fade-out can meet a fade-in
            a = max(a, min((t - on) / FADE, (off + FADE - t) / FADE, 1.0))
        if a <= 0:
            cmd = (0.0, *(prev[1:] if prev else (0, 0)))   # hidden: stay put
        else:
            cmd = (round(a, 3), _corner(cx, cw, rw), _corner(cy, ch, rh))
        if cmd == prev:
            continue
        prev = cmd
        lines.append(f"{t:.4f} crop x {cmd[1]}, crop y {cmd[2]}, "
                     f"colorchannelmixer aa {cmd[0]};")
    return lines


def _write_window(iw, ih, scale):
    """Write the window's border (RGBA) and its opacity, shadow included.
    Both are symmetrical, so only a quarter is computed. Returns the pad."""
    pad = int(14 * scale) & ~1
    radius, line, soft = 18 * scale, 2 * scale, 13 * scale
    w, h = iw + 2 * pad, ih + 2 * pad
    alpha, frame = [], []
    for y in range(h // 2):
        qy = y + 0.5
        arow, frow = bytearray(), bytearray()
        for x in range(w // 2):
            # signed distance to the rounded rectangle (negative inside)
            dx, dy = pad + radius - (x + 0.5), pad + radius - qy
            if dx > 0 and dy > 0:
                d = math.hypot(dx, dy) - radius
            else:
                d = max(dx, dy) - radius
            inside = min(max(0.5 - d, 0), 1)
            shadow = 0.4 * max(0.0, 1 - max(d, 0) / soft) ** 2
            arow.append(int(255 * (inside + (1 - inside) * shadow)))
            # opaque outside (black) and on the border line, clear inside
            edge = min(max(d + line + 0.5, 0), 1)
            frow += bytes((int(60 * inside), int(110 * inside), int(160 * inside),
                           int(255 * edge)))
        alpha.append(bytes(arow) + bytes(arow[::-1]))
        px = [bytes(frow[k:k + 4]) for k in range(0, len(frow), 4)]
        frame.append(bytes(frow) + b"".join(px[::-1]))
    with open(ALPHA_FILE, "wb") as f:
        f.write(b"P5\n%d %d\n255\n" % (w, h) + b"".join(alpha + alpha[::-1]))
    with open(FRAME_FILE, "wb") as f:
        f.write(b"P7\nWIDTH %d\nHEIGHT %d\nDEPTH 4\nMAXVAL 255\n"
                b"TUPLTYPE RGB_ALPHA\nENDHDR\n" % (w, h)
                + b"".join(frame + frame[::-1]))
    return pad


def prepare(samples, t0, rw, rh, scale, zoom=None, style=DEFAULT_STYLE):
    """Turn mouse samples into a function that adds the zoom to a video stream
    (an ffmpeg-python one), or None when there is nothing to zoom.

    samples: [(monotonic_t, x, y)], in points from the recorded region's
    origin; t0: capture start on the same clock; rw/rh: region size in pixels;
    scale: pixels per point. Uses TEMP_FILES, which the caller deletes once
    the video is written.
    """
    zoom = zoom or STYLES[style]
    if zoom <= 1 or not t0:
        return None
    pts = [(t - t0, x, y) for t, x, y in samples if t >= t0]
    spans = zoom_intervals(pts)
    if not spans:
        return None

    if style == "full":
        lines = _full_cmds(pts, spans, rw, rh, scale, zoom)
    else:
        iw, ih = int(rw * INSET_SIZE) & ~1, int(rh * INSET_SIZE) & ~1
        cw, ch = int(iw / zoom) & ~1, int(ih / zoom) & ~1
        pad = _write_window(iw, ih, scale)
        lines = _inset_cmds(pts, spans, rw, rh, scale, cw, ch)
    if not lines:
        return None
    with open(CMD_FILE, "w") as f:
        f.write("\n".join(lines))

    def full(video):
        return (video.filter("sendcmd", f=CMD_FILE)
                     .filter("crop")
                     .filter("scale", rw, rh))

    def inset(video):
        both = video.filter_multi_output("split")
        window = (both[1].filter("sendcmd", f=CMD_FILE)
                         .filter("crop", cw, ch, 0, 0)
                         .filter("scale", iw, ih, flags="bicubic")
                         .filter("pad", iw + 2 * pad, ih + 2 * pad, pad, pad))
        window = ffmpeg.filter([window, ffmpeg.input(FRAME_FILE)], "overlay")
        window = (ffmpeg.filter([window, ffmpeg.input(ALPHA_FILE)], "alphamerge")
                        .filter("colorchannelmixer", aa=0))
        mx, my = (int(m * scale) for m in INSET_MARGIN)
        return ffmpeg.filter([both[0], window], "overlay",
                             x=rw - iw - mx - pad, y=my - pad)

    return full if style == "full" else inset


def cleanup():
    for f in TEMP_FILES:
        if os.path.exists(f):
            os.remove(f)
