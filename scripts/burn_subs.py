#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""
Step 2 of 2 — Burn a karaoke .ass subtitle file into a video with ffmpeg.

By default the output is trimmed to the spoken range — it starts at the first
word and ends at the last word (read from the .ass timings). Disable with
--no-trim; adjust the breathing room with --pad.

Usage:
    uv run scripts/burn_subs.py IMG_20612.mov IMG_20612.ass
    uv run scripts/burn_subs.py IMG_20612.mov IMG_20612.ass -o final.mp4 --crf 20
    uv run scripts/burn_subs.py IMG_20612.mov IMG_20612.ass --no-trim
    uv run scripts/burn_subs.py IMG_20612.mov IMG_20612.ass --pad 0.3

The .ass styling (fonts, colors, karaoke sweep) is rendered by libass, so what
you see matches the .ass file exactly.
"""

import argparse
import os
import re
import shutil
import subprocess
import sys


def find_ffmpeg(explicit):
    """Locate an ffmpeg binary that has the libass 'ass' filter compiled in.

    The regular Homebrew `ffmpeg` bottle ships WITHOUT libass; `ffmpeg-full`
    (keg-only, not on PATH) has it. Prefer an explicit path, then ffmpeg-full,
    then whatever is on PATH.
    """
    candidates = []
    if explicit:
        candidates.append(explicit)
    candidates.append("/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg")  # Apple Silicon
    candidates.append("/usr/local/opt/ffmpeg-full/bin/ffmpeg")     # Intel
    path_ff = shutil.which("ffmpeg")
    if path_ff:
        candidates.append(path_ff)

    for ff in candidates:
        if not ff or not (os.path.isabs(ff) and os.path.exists(ff) or shutil.which(ff)):
            continue
        try:
            out = subprocess.run([ff, "-hide_banner", "-filters"],
                                 capture_output=True, text=True).stdout
        except OSError:
            continue
        if any(line.split()[1:2] == ["ass"] for line in out.splitlines() if line.split()):
            return ff
    return None


def escape_for_filter(path):
    """Escape a path for use inside an ffmpeg filtergraph value."""
    # ffmpeg filter parsing: escape backslash, then ':' and quotes.
    p = path.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")
    return p


def _parse_ass_time(t):
    """ASS timestamp 'H:MM:SS.cc' -> seconds (float)."""
    h, m, s = t.split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def ass_spoken_range(path):
    """Return (first_start_s, last_end_s) across all Dialogue events, or None."""
    starts, ends = [], []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if line.startswith("Dialogue:"):
                # Dialogue: Layer,Start,End,Style,Name,ML,MR,MV,Effect,Text
                fields = line.split(",", 9)
                if len(fields) >= 3:
                    try:
                        starts.append(_parse_ass_time(fields[1].strip()))
                        ends.append(_parse_ass_time(fields[2].strip()))
                    except ValueError:
                        continue
    if not starts:
        return None
    return min(starts), max(ends)


def noise_floor(ffmpeg, video, headroom=21.0, lo=-45.0, hi=-24.0, default="-35dB"):
    """Pick a silencedetect threshold from the file's peak level.

    A fixed threshold is fragile: on a noisy recording the ambient hiss sits
    *above* it, so every frame reads as 'sound', the leading-silence trim never
    fires, and the clip keeps its dead air at the head (the bug this fixes).
    Speech peaks far above the noise floor, so anchoring the threshold a fixed
    `headroom` below the file's peak separates hiss from speech across takes.
    Result is clamped to a sane band and returned as an ffmpeg dB string.
    """
    r = subprocess.run(
        [ffmpeg, "-hide_banner", "-i", video, "-af", "volumedetect",
         "-f", "null", "-"], capture_output=True, text=True)
    m = re.search(r"max_volume:\s*([-\d.]+) dB", r.stderr)
    if not m:
        return default
    thr = max(lo, min(hi, float(m.group(1)) - headroom))
    return f"{thr:.0f}dB"


def media_duration(ffmpeg, video):
    """Container duration in seconds (from ffmpeg's banner), or None."""
    r = subprocess.run([ffmpeg, "-hide_banner", "-i", video],
                       capture_output=True, text=True)
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", r.stderr)
    if not m:
        return None
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))


def _fmt_time(seconds):
    m, s = divmod(int(max(seconds, 0)), 60)
    return f"{m}:{s:02d}"


def run_with_progress(cmd, total):
    """Run ffmpeg, printing a \\r-updated progress line (elapsed / total, %,
    speed) from its -progress stream; stderr passes through as usual.  The
    GUI log rewrites \\r lines in place and mirrors them in its status bar."""
    cmd = cmd[:1] + ["-nostats", "-progress", "pipe:1"] + cmd[1:]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True)
    done_s, speed = 0.0, ""
    for line in p.stdout:
        key, _, val = line.strip().partition("=")
        if key == "out_time_us" and val.lstrip("-").isdigit():
            done_s = max(int(val), 0) / 1e6
        elif key == "speed":
            speed = val.strip()
        elif key == "progress":
            pct = f"{100 * min(done_s / total, 1):3.0f}%" if total else ""
            print(f"\rburning  {_fmt_time(done_s)} / {_fmt_time(total or 0)}"
                  f"  {pct}  {speed}".rstrip() + "   ", end="", flush=True)
    rc = p.wait()
    print("\r" + " " * 60 + "\r", end="", flush=True)
    return rc


def _silence_intervals(ffmpeg, video, noise, min_dur):
    """Run silencedetect and return (starts, ends, duration) or (None, None, None)."""
    r = subprocess.run(
        [ffmpeg, "-hide_banner", "-i", video,
         "-af", f"silencedetect=noise={noise}:d={min_dur}", "-f", "null", "-"],
        capture_output=True, text=True)
    starts = [float(m.group(1))
              for m in re.finditer(r"silence_start: ([-\d.]+)", r.stderr)]
    ends = [float(m.group(1))
            for m in re.finditer(r"silence_end: ([-\d.]+)", r.stderr)]
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", r.stderr)
    if not m:
        return starts, ends, None
    duration = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    return starts, ends, duration


def start_of_sound(ffmpeg, video, noise=None, min_dur=0.5, head_tolerance=1.0):
    """Latest silence_end before which the audio holds less than
    `head_tolerance` seconds of total sound from the start of the file.
    Skips over short lead-in pauses but ignores stray blips (a lip smack, a
    breath) before real speech begins. None if the sound starts at the very
    beginning (no leading silence to trim).

    Symmetric to `end_of_sound`: Whisper's first-word timestamp is unreliable
    at the head of a take (it often pins to 0.0), so snap to the audio instead.
    """
    if noise is None:
        noise = noise_floor(ffmpeg, video)
    starts, ends, _ = _silence_intervals(ffmpeg, video, noise, min_dur)
    if not starts or not ends:
        return None
    # No silence at t~0 means sound runs from the start; nothing to trim.
    if starts[0] > head_tolerance:
        return None
    best, sound_before, prev_end = None, 0.0, 0.0
    for s, e in zip(starts, ends):
        sound_before += max(0.0, s - prev_end)
        if sound_before > head_tolerance:
            break
        best, prev_end = e, e
    return best


def end_of_sound(ffmpeg, video, noise=None, min_dur=0.5, tail_tolerance=1.0):
    """Earliest silence_start after which the audio holds less than
    `tail_tolerance` seconds of total sound through the end of the file.
    Skips over mid-speech pauses but ignores stray end-of-take blips (the
    Ctrl-C keystroke, a chair creak). None if the sound runs to the end.
    """
    if noise is None:
        noise = noise_floor(ffmpeg, video)
    starts, ends, duration = _silence_intervals(ffmpeg, video, noise, min_dur)
    if not starts or duration is None:
        return None
    if len(ends) < len(starts):
        ends.append(duration)  # final silence runs to EOF
    best, sound_after, next_start = None, 0.0, duration
    for s, e in zip(reversed(starts), reversed(ends)):
        sound_after += max(0.0, next_start - e)
        if sound_after > tail_tolerance:
            break
        best, next_start = s, s
    return best


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("video", help="input video")
    p.add_argument("subs", help="input .ass subtitle file")
    p.add_argument("-o", "--output", help="output file (default: <video>_subbed.mp4)")
    p.add_argument("--crf", type=int, default=18,
                   help="x264 quality, lower=better (default: 18)")
    p.add_argument("--preset", default="medium",
                   help="x264 speed preset (default: medium)")
    p.add_argument("--fonts-dir", default=None,
                   help="directory of extra fonts for libass")
    p.add_argument("--ffmpeg", default=None,
                   help="path to a libass-enabled ffmpeg (auto-detects ffmpeg-full)")
    p.add_argument("--no-trim", action="store_true",
                   help="keep the full video (default: trim to first..last word)")
    p.add_argument("--exact-start", action="store_true",
                   help="start exactly at the first word instead of skipping "
                        "leading silence in the audio")
    p.add_argument("--exact-end", action="store_true",
                   help="cut exactly at the last word instead of extending to "
                        "the next silence in the audio")
    p.add_argument("--pad", type=float, default=0.1,
                   help="seconds of lead/tail around the speech so words aren't "
                        "clipped (default: 0.1; use 0 for an exact cut)")
    p.add_argument("--noise", default=None,
                   help="silence threshold for trim detection, e.g. -30dB "
                        "(default: auto, from the file's peak level)")
    p.add_argument("-y", "--yes", action="store_true", help="overwrite output")
    args = p.parse_args()

    ffmpeg = find_ffmpeg(args.ffmpeg)
    if not ffmpeg:
        sys.exit("error: no libass-enabled ffmpeg found.\n"
                 "       install one with:  brew install ffmpeg-full")
    for f in (args.video, args.subs):
        if not os.path.exists(f):
            sys.exit(f"error: no such file: {f}")

    out = args.output or os.path.splitext(args.video)[0] + "_subbed.mp4"

    ass = f"ass=filename={escape_for_filter(args.subs)}"
    if args.fonts_dir:
        ass += f":fontsdir={escape_for_filter(args.fonts_dir)}"

    # Decide whether/how to trim to the spoken range.
    trim_args, audio_args = [], ["-c:a", "copy"]
    total = media_duration(ffmpeg, args.video)  # seconds of output, for progress
    if not args.no_trim:
        rng = ass_spoken_range(args.subs)
        if rng is None:
            print("note: no subtitle events found — not trimming.", flush=True)
        else:
            start = max(0.0, rng[0] - args.pad)
            end = rng[1] + args.pad
            # One volumedetect pass picks a threshold above the ambient hiss so
            # background noise isn't mistaken for speech; both edge detectors
            # reuse it.
            noise = args.noise or noise_floor(ffmpeg, args.video)
            print(f"silence threshold for trimming: {noise}", flush=True)
            # Whisper's first-word timestamp is unreliable at the head of a
            # take (it often pins to 0.0 while the speaker is still silent),
            # so snap the start to where the audio actually begins.
            if not args.exact_start:
                sos = start_of_sound(ffmpeg, args.video, noise=noise)
                if sos is not None and sos > start:
                    print(f"skipping leading silence: speech starts at "
                          f"{sos:.2f}s", flush=True)
                    start = max(0.0, sos - args.pad)
            # Whisper's last-word timestamp often lands well before the audio
            # actually goes quiet (untranscribed speech, trailing sounds), and
            # cutting there chops the sound off. Extend the end to the next
            # real silence in the audio.
            if not args.exact_end:
                eos = end_of_sound(ffmpeg, args.video, noise=noise)
                if eos is None:
                    print("audio never goes quiet — keeping the tail",
                          flush=True)
                    end = None
                elif eos > end:
                    print(f"extending end past the last word to the end of "
                          f"sound at {eos:.2f}s", flush=True)
                    end = eos + args.pad
            # Output-side seek: subs keep their absolute times and render
            # correctly, then the window is muxed from 0. Audio is re-encoded
            # because stream-copy can't cut precisely.
            trim_args = ["-ss", f"{start:.3f}"]
            if end is not None:
                trim_args += ["-t", f"{end - start:.3f}"]
                total = end - start
            elif total is not None:
                total -= start
            audio_args = ["-c:a", "aac", "-b:a", "192k"]
            shown = f"{end:.2f}s" if end is not None else "end of file"
            print(f"trimming to spoken range: {start:.2f}s .. {shown} "
                  f"(pad {args.pad}s)", flush=True)

    cmd = [
        ffmpeg, "-y" if args.yes else "-n",
        "-i", args.video,
        *trim_args,
        "-vf", ass,
        "-c:v", "libx264", "-crf", str(args.crf), "-preset", args.preset,
        "-pix_fmt", "yuv420p",
        *audio_args,
        "-movflags", "+faststart",
        out,
    ]
    print("running:", " ".join(cmd), "\n", flush=True)
    rc = run_with_progress(cmd, total)
    if rc == 0:
        print(f"\n✓ wrote {out}")
    else:
        sys.exit(rc)


if __name__ == "__main__":
    main()
