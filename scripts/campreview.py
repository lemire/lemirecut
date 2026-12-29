# /// script
# requires-python = ">=3.9"
# dependencies = [
#     "pyobjc-framework-Quartz",
#     "ffmpeg-python",
# ]
# ///
"""Live webcam preview shown while recording (record.py, recordprompt.py).

The ffmpeg process that records the webcam gets a second, small output: a
single JPEG that it keeps replacing. The frames shown are thus the recorded
ones, the camera is opened only once, and a slow (or dead) preview can never
hold the recording back, as a pipe would.

The preview must not end up in the video. ffmpeg captures the screen itself,
and since macOS 15 that includes windows marked NSWindowSharingNone, so the
preview goes *outside* the recorded area, or is not shown at all. A
ScreenCaptureKit capture that leaves the preview out can pass excluded=True.

Run as a script, it only shows the webcam and records nothing: the app does
so before a recording, to get ready in front of the camera.

  uv run scripts/campreview.py [--beside X,Y,W,H] [--parent PID]
"""
import os
import signal
import subprocess
import sys
import tempfile
import time

import ffmpeg
import objc
from AppKit import (
    NSApplication,
    NSApplicationActivationPolicyAccessory,
    NSBackingStoreBuffered,
    NSColor,
    NSEventMaskAny,
    NSFloatingWindowLevel,
    NSFont,
    NSImage,
    NSImageScaleProportionallyUpOrDown,
    NSImageView,
    NSScreen,
    NSTextAlignmentCenter,
    NSTextField,
    NSWindow,
    NSWindowCollectionBehaviorCanJoinAllSpaces,
    NSWindowCollectionBehaviorFullScreenAuxiliary,
    NSWindowCollectionBehaviorStationary,
    NSWindowStyleMaskBorderless,
)
from Foundation import NSData, NSDate, NSDefaultRunLoopMode, NSMakeRect, NSRunLoop

FRAME_FILE = ".cam_preview.jpg"
TEMP_FILES = [FRAME_FILE, FRAME_FILE + ".tmp"]  # .tmp: ffmpeg's atomic writes

MIRROR = True                     # flip the webcam left/right, here and in the video
FPS = 30
ASPECT = 16 / 9
MAX_WIDTH, MIN_WIDTH = 360, 160   # points
MARGIN = 8                        # gap to the recorded area and screen edges
STALE_AFTER = 2.0                 # seconds without a new frame
FIRST_FRAME_AFTER = 10.0          # the camera takes a moment to start


def camera():
    """The webcam as an ffmpeg input: the same for recordings and previews."""
    return ffmpeg.input(
        "0",  # [0] Caméra MacBook Pro (matching by accented name fails)
        f="avfoundation", framerate=30,
        video_size=(1920, 1080),  # tuple! ffmpeg-python unpacks a string into "1x9".
                                  # Without size+format the camera opens at 3fps portrait.
        pixel_format="nv12",
    )


def mirrored(video):
    """Flip like a mirror: pointing to the right of the screen then points to
    the right in the picture. The recordings do it when compositing."""
    return video.filter("hflip") if MIRROR else video


def preview_output(cam_in, path=FRAME_FILE):
    small = cam_in.video.filter("fps", FPS).filter("scale", 2 * MAX_WIDTH, -2)
    return ffmpeg.output(mirrored(small), path, f="image2", update=1, atomic_writing=1,
                         vcodec="mjpeg", **{"q:v": 4})


def with_preview(cam_in, cam_out):
    """Add the preview's output to a webcam capture; cam_out is untouched."""
    return ffmpeg.merge_outputs(cam_out, preview_output(cam_in))


def _fit(x, y, w, h):
    """Width of the largest preview that fits in a rectangle, margins included."""
    return int(min(MAX_WIDTH, w - 2 * MARGIN, (h - 2 * MARGIN) * ASPECT))


def find_spot(region, screens, excluded=False):
    """Preview frame (x, y, w, h) for a recorded region, or None if there is
    no room. Cocoa coordinates; screens are visible frames, main one first."""
    rx, ry, rw, rh = region

    def beside(screen):
        sx, sy, sw, sh = screen
        left, right = max(sx, min(rx, sx + sw)), min(sx + sw, max(rx + rw, sx))
        bottom, top = max(sy, min(ry, sy + sh)), min(sy + sh, max(ry + rh, sy))
        if left >= right or bottom >= top:       # the region is on another screen
            return [(sx, sy, sw, sh)]
        return [(right, sy, sx + sw - right, sh), (sx, sy, left - sx, sh),
                (sx, sy, sw, bottom - sy), (sx, top, sw, sy + sh - top)]

    def place(area):
        ax, ay, aw, ah = area
        w = _fit(*area)
        h = int(w / ASPECT)
        # As close as possible to the region's lower right corner, which is
        # where the webcam goes in the video.
        x = min(max(rx + rw - w, ax + MARGIN), ax + aw - w - MARGIN)
        y = min(max(ry, ay + MARGIN), ay + ah - h - MARGIN)
        return x, y, w, h

    for i, screen in enumerate(screens):
        best = max(beside(screen), key=lambda a: _fit(*a))
        if _fit(*best) >= MIN_WIDTH:
            return place(best)
        if i == 0 and excluded:                  # over the region: not captured
            sx, sy, sw, sh = screen
            x0, y0 = max(rx, sx), max(ry, sy)
            x1 = min(rx + rw, sx + sw)
            w = min(MAX_WIDTH, max(MIN_WIDTH, int((x1 - x0) / 4)))
            return x1 - w - MARGIN, y0 + MARGIN, w, int(w / ASPECT)
    return None


class Preview:
    """Floating window with the latest webcam frame."""

    def __init__(self, region, excluded=False, path=FRAME_FILE, movable=False):
        """region: the recorded area, in points from the main display's top left.
        movable: can be dragged with the mouse; otherwise clicks go through it."""
        self.path = path
        for old in (path, path + ".tmp"):        # never show an old recording
            if os.path.exists(old):
                os.remove(old)
        app = NSApplication.sharedApplication()
        app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
        self.excluded = excluded
        self.last_mtime = None
        self.last_frame = time.monotonic()
        self.next_poll = 0.0

        rect = NSMakeRect(0, 0, MAX_WIDTH, MAX_WIDTH / ASPECT)
        self.window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            rect, NSWindowStyleMaskBorderless, NSBackingStoreBuffered, False)
        self.window.setReleasedWhenClosed_(False)
        self.window.setLevel_(NSFloatingWindowLevel)
        self.window.setBackgroundColor_(NSColor.blackColor())
        self.window.setIgnoresMouseEvents_(not movable)
        self.window.setMovableByWindowBackground_(movable)
        self.window.setHasShadow_(False)         # it would reach the recorded area
        self.window.setCollectionBehavior_(
            NSWindowCollectionBehaviorCanJoinAllSpaces
            | NSWindowCollectionBehaviorStationary
            | NSWindowCollectionBehaviorFullScreenAuxiliary)

        self.image = NSImageView.alloc().initWithFrame_(rect)
        self.image.setImageScaling_(NSImageScaleProportionallyUpOrDown)
        self.window.setContentView_(self.image)
        self.label = NSTextField.labelWithString_("Webcam starting…")
        self.label.setTextColor_(NSColor.whiteColor())
        self.label.setFont_(NSFont.systemFontOfSize_(12))
        self.label.setAlignment_(NSTextAlignmentCenter)
        self.image.addSubview_(self.label)
        self.shown = self.place(region)

    def place(self, region):
        """Move next to the region; hides and returns False if there is no room."""
        screens = NSScreen.screens()             # the first is the main display
        x, y, w, h = region
        region = (x, screens[0].frame().size.height - y - h, w, h)
        visible = []
        for s in screens:
            f = s.visibleFrame()
            visible.append((f.origin.x, f.origin.y, f.size.width, f.size.height))
        spot = find_spot(region, visible, self.excluded)
        if spot is None:
            self.window.orderOut_(None)
            return False
        self.window.setFrame_display_(NSMakeRect(*spot), True)
        self.label.setFrame_(NSMakeRect(0, spot[3] / 2 - 9, spot[2], 18))
        self.window.orderFrontRegardless()
        return True

    def tick(self):
        """Show the newest frame; cheap enough for a 60 Hz loop."""
        now = time.monotonic()
        if now < self.next_poll:
            return
        self.next_poll = now + 1 / (2 * FPS)
        try:
            mtime = os.stat(self.path).st_mtime_ns
        except OSError:
            mtime = None
        # Without a pool of its own, every frame would stay in memory until exit.
        with objc.autorelease_pool():
            if mtime is not None and mtime != self.last_mtime:
                with open(self.path, "rb") as f:
                    raw = f.read()
                image = NSImage.alloc().initWithData_(
                    NSData.dataWithBytes_length_(raw, len(raw)))
                if image is not None:
                    self.last_mtime, self.last_frame = mtime, now
                    self.image.setImage_(image)
                    self.label.setHidden_(True)
            elif now - self.last_frame > (STALE_AFTER if self.last_mtime
                                          else FIRST_FRAME_AFTER):
                # A frozen picture would look as if all were well.
                self.image.setImage_(None)
                self.label.setStringValue_("No picture from the webcam")
                self.label.setHidden_(False)

    def close(self):
        self.window.orderOut_(None)
        NSRunLoop.currentRunLoop().runUntilDate_(
            NSDate.dateWithTimeIntervalSinceNow_(0.05))


def main(argv):
    """Show the webcam until SIGTERM, Ctrl-C, or the end of the parent process."""
    region, parent = None, None
    args = iter(argv)
    for arg in args:
        if arg == "--beside":
            region = tuple(int(v) for v in next(args).split(","))
        elif arg == "--parent":
            parent = int(next(args))
        else:
            sys.exit(f"unknown argument: {arg}")
    if region is None:                           # the main display's corner
        size = NSScreen.screens()[0].frame().size
        region = (0, 0, size.width, size.height)

    stop = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.append(True))

    def orphaned():
        if parent is None:
            return False
        try:
            os.kill(parent, 0)
        except ProcessLookupError:
            return True
        return False

    # A folder of its own: a recording may be writing its preview at the same time.
    with tempfile.TemporaryDirectory(prefix="campreview-") as folder:
        path = os.path.join(folder, "frame.jpg")
        cmd = ffmpeg.compile(preview_output(camera(), path)
                             .global_args("-nostdin", "-nostats"), overwrite_output=True)
        preview = Preview(region, excluded=True, path=path, movable=True)
        app = NSApplication.sharedApplication()
        proc, retry_at, next_check = None, 0.0, 0.0
        try:
            while not stop:
                now = time.monotonic()
                if now >= next_check:
                    next_check = now + 1
                    if orphaned():
                        break
                    if proc is not None and proc.poll() is not None:
                        print(f"webcam preview: ffmpeg exited ({proc.returncode}), "
                              "trying again", file=sys.stderr)
                        proc, retry_at = None, now + 2
                if proc is None and now >= retry_at:
                    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                                            stdout=subprocess.DEVNULL,
                                            stderr=subprocess.DEVNULL)
                preview.tick()
                with objc.autorelease_pool():
                    # Handling events, unlike running the run loop, lets it be dragged.
                    event = app.nextEventMatchingMask_untilDate_inMode_dequeue_(
                        NSEventMaskAny, NSDate.dateWithTimeIntervalSinceNow_(1 / 60),
                        NSDefaultRunLoopMode, True)
                    if event is not None:
                        app.sendEvent_(event)
        finally:
            # Only leave once the camera is free: a recording may be waiting for it.
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            preview.close()


if __name__ == "__main__":
    main(sys.argv[1:])
