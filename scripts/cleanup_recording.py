"""Paint the top strip of a recording white (hides captured window chrome)
and reduce steady background hum in the audio.  Writes a new file; the
input is never modified.

Usage:
  python3 scripts/cleanup_recording.py window_recording.mp4
  python3 scripts/cleanup_recording.py in.mp4 -o out.mp4 --top 200 --nr 25 --nf -35
"""
import argparse
import os
import subprocess
import sys

p = argparse.ArgumentParser(description=__doc__,
                            formatter_class=argparse.RawDescriptionHelpFormatter)
p.add_argument("input")
p.add_argument("-o", "--output", help="default: <input>_clean.mp4")
p.add_argument("--top", type=int, default=200,
               help="pixel rows to paint white from the top (0 = leave video alone)")
p.add_argument("--nr", type=float, default=25, help="afftdn noise reduction, dB")
p.add_argument("--nf", type=float, default=-35, help="afftdn noise floor, dB")
p.add_argument("--bitrate", default="24M", help="video bitrate")
args = p.parse_args()

out = args.output or os.path.splitext(args.input)[0] + "_clean.mp4"
if os.path.abspath(out) == os.path.abspath(args.input):
    sys.exit("Output must differ from input.")

# Hum measured in window_recording.mp4: peaks near 98, 167 and 322 Hz over a
# low rumble.  Notch those, cut below 70 Hz, then let afftdn track and
# subtract the remaining stationary noise.
audio = ",".join([
    "highpass=f=70",
    *(f"bandreject=f={f}:width_type=q:w=8" for f in (98, 167, 322)),
    f"afftdn=nr={args.nr}:nf={args.nf}:tn=1",
])
video = f"drawbox=x=0:y=0:w=iw:h={args.top}:color=white:t=fill"

cmd = ["ffmpeg", "-hide_banner", "-y", "-i", args.input,
       "-map", "0:v:0", "-map", "0:a:0?",
       *(["-vf", video] if args.top > 0 else []),  # drawbox h=0 means full height
       "-c:v", "h264_videotoolbox", "-b:v", args.bitrate, "-pix_fmt", "yuv420p",
       "-af", audio, "-c:a", "aac", "-b:a", "160k",
       "-movflags", "+faststart", out]
print(" ".join(cmd))
sys.exit(subprocess.call(cmd))
