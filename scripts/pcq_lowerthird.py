#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13,<3.14"
# dependencies = [
#   "pysubs2",
#   "pillow",
#   "fonttools",
# ]
# ///
"""
Lower-third karaoke in the Parti conservateur du Québec colours.

A navy panel (#172852) with a red accent bar (#ed1e39) sits in the lower third;
the current line is set in white Poppins Bold and a red pill slides from word
to word under the one being spoken.

Word positions are measured with the same font file libass renders, so the
pill lands on the word. Burn with the bundled fonts:

    uv run scripts/pcq_lowerthird.py marie.words.json marie.mov -o marie_pcq.ass
    uv run scripts/burn_subs.py marie.mov marie_pcq.ass --fonts-dir fonts
"""

import argparse
import json
import os
import subprocess

import pysubs2
from fontTools.ttLib import TTFont
from PIL import ImageFont

NAVY = (0x17, 0x28, 0x52)   # --gcid-primary-color
RED = (0xED, 0x1E, 0x39)    # --gcid-secondary-color
WHITE = (0xFF, 0xFF, 0xFF)

SENTENCE_ENDINGS = (".", "!", "?", "…", ":", ";")
HERE = os.path.dirname(os.path.abspath(__file__))


def ass_rgb(rgb):
    r, g, b = rgb
    return "&H%02X%02X%02X&" % (b, g, r)


def rounded_rect(w, h, r):
    """ASS vector drawing of a w×h rectangle with corner radius r (origin top-left)."""
    r = min(r, w / 2, h / 2)
    k = r * 0.4477  # cubic-bezier circle approximation (1 - 0.5523)
    f = lambda v: f"{v:.1f}".rstrip("0").rstrip(".")
    return " ".join([
        f"m {f(r)} 0", f"l {f(w - r)} 0",
        f"b {f(w - k)} 0 {f(w)} {f(k)} {f(w)} {f(r)}", f"l {f(w)} {f(h - r)}",
        f"b {f(w)} {f(h - k)} {f(w - k)} {f(h)} {f(w - r)} {f(h)}", f"l {f(r)} {f(h)}",
        f"b {f(k)} {f(h)} 0 {f(h - k)} 0 {f(h - r)}", f"l 0 {f(r)}",
        f"b 0 {f(k)} {f(k)} 0 {f(r)} 0",
    ])


def video_info(path):
    """(width, height, duration_s) of the first video stream."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=width,height:format=duration", "-of", "csv=p=0", path],
        capture_output=True, text=True, check=True).stdout.split()
    w, h = out[0].split(",")[:2]
    return int(w), int(h), float(out[1])


class Measure:
    """Advance widths in PlayRes pixels, matching libass's font sizing."""

    def __init__(self, font_path, ass_size):
        f = TTFont(font_path)
        os2 = f["OS/2"]
        # libass scales so that usWinAscent + usWinDescent spans the font size
        em = ass_size * f["head"].unitsPerEm / (os2.usWinAscent + os2.usWinDescent)
        self.scale = em / 1000.0
        self.font = ImageFont.truetype(font_path, 1000)

    def __call__(self, text):
        return self.font.getlength(text) * self.scale


def build_lines(words, measure, max_width, max_gap, gap_pct):
    lines, cur = [], []
    for w in words:
        if cur:
            prev = cur[-1]
            text = " ".join(x["text"] for x in cur + [w])
            too_wide = measure(text) + measure(" ") * (len(cur)) * (gap_pct / 100 - 1) > max_width
            long_pause = w["start"] - prev["end"] > max_gap
            sentence_end = (prev["text"].endswith(SENTENCE_ENDINGS)
                            and measure(" ".join(x["text"] for x in cur)) > max_width * 0.45)
            if too_wide or long_pause or sentence_end:
                lines.append(cur)
                cur = []
        cur.append(w)
    if cur:
        lines.append(cur)
    return lines


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("words", help="reviewed <video>.words.json")
    p.add_argument("video", help="the video (for its resolution)")
    p.add_argument("-o", "--output", required=True)
    p.add_argument("--font", default=os.path.join(os.path.dirname(HERE), "fonts", "Poppins-Bold.ttf"))
    p.add_argument("--fontsize", type=float, default=None,
                   help="ASS font size (default: 6.25%% of the height)")
    p.add_argument("--max-gap", type=float, default=0.7,
                   help="pause (s) forcing a new line")
    p.add_argument("--hold-gap", type=float, default=1.2,
                   help="pauses shorter than this keep the panel on screen")
    p.add_argument("--slide", type=int, default=110, help="pill slide time (ms)")
    p.add_argument("--word-gap", type=int, default=180,
                   help="space width between words, %% of a normal space")
    p.add_argument("--plain", metavar="RRGGBB", default=None,
                   help="no panel or pill: white outlined text, the current word "
                        "coloured RRGGBB (e.g. 7CC8FF for light blue)")
    args = p.parse_args()
    plain = tuple(int(args.plain[i:i + 2], 16) for i in (0, 2, 4)) if args.plain else None

    W, H, duration = video_info(args.video)
    size = args.fontsize or round(H * 0.0625)
    measure = Measure(args.font, size)
    family = TTFont(args.font)["name"].getBestFamilyName()

    # --- geometry (PlayRes = video pixels) -----------------------------------
    margin = round(W * 0.045)                 # panel inset from the frame edges
    bar_w = round(W * 0.014)                  # red accent bar
    pad_x = round(size * 0.55)                # text inset inside the panel
    panel_x, panel_w = margin, W - 2 * margin
    panel_h = round(size * 2.6)
    panel_y = round(H * 2 / 3 + (H / 3 - panel_h) * 0.7)  # low in the lower third
    text_cy = panel_y + panel_h / 2
    text_left = panel_x + bar_w + pad_x
    text_right = panel_x + panel_w - pad_x
    max_width = text_right - text_left
    text_cx = (text_left + text_right) / 2
    if plain:  # no panel: centre on the frame and use the panel's full width
        text_left, text_right = margin, W - margin
        max_width, text_cx = text_right - text_left, W / 2
        if args.word_gap == 180:  # wide gaps only exist to clear the pill
            args.word_gap = 110
    pill_h = round(size * 0.92)
    pill_pad = round(size * 0.16)
    # centre the pill on the cap height rather than the line box
    pill_y = round(text_cy - pill_h / 2 - size * 0.03)

    with open(args.words, encoding="utf-8") as f:
        words = [w for w in json.load(f) if w["text"].strip()]
    for w in words:
        w["text"] = w["text"].strip()
    lines = build_lines(words, measure, max_width, args.max_gap, args.word_gap)

    subs = pysubs2.SSAFile()
    subs.info["PlayResX"] = str(W)
    subs.info["PlayResY"] = str(H)
    subs.info["ScaledBorderAndShadow"] = "yes"
    subs.info["WrapStyle"] = "2"  # never let libass rewrap: lines are pre-broken
    st = pysubs2.SSAStyle()
    st.fontname = family
    st.fontsize = size
    st.bold = True
    st.primarycolor = pysubs2.Color(*WHITE)
    st.secondarycolor = pysubs2.Color(*WHITE)
    st.outlinecolor = pysubs2.Color(*NAVY)
    st.backcolor = pysubs2.Color(0, 0, 0, 255)
    st.outline = 0
    st.shadow = 0
    if plain:  # no panel behind the text: outline + soft shadow for legibility
        st.outlinecolor = pysubs2.Color(0, 0, 0)
        st.backcolor = pysubs2.Color(0, 0, 0, 120)
        st.outline = size * 0.05
        st.shadow = size * 0.03
    st.alignment = pysubs2.Alignment.MIDDLE_CENTER
    st.marginl = st.marginr = st.marginv = 0
    subs.styles["PCQ"] = st
    subs.styles["Shape"] = st.copy()

    ms = lambda s: round(s * 1000)

    # Each line stays up until the next one starts (short pause) or briefly
    # after its last word (long pause).
    spans = []
    for i, line in enumerate(lines):
        start = line[0]["start"]
        nxt = lines[i + 1][0]["start"] if i + 1 < len(lines) else None
        if nxt is not None and nxt - line[-1]["end"] < args.hold_gap:
            end = nxt
        else:
            end = line[-1]["end"] + 0.35
            if nxt is not None:
                end = min(end, nxt)
        spans.append((start, end))

    # The panel and its accent bar stay on screen for the whole video.
    s, e = 0, 0 if plain else ms(duration)
    panel = rounded_rect(panel_w, panel_h, size * 0.22)
    bar = (f"m 0 0 l {bar_w} 0 l {bar_w} {panel_h} l 0 {panel_h}")
    if not plain:
      subs.append(pysubs2.SSAEvent(start=s, end=e, layer=0, style="Shape", text=(
        r"{\an7\pos(%d,%d)\bord0\shad0\1c%s\p1}%s{\p0}"
        % (panel_x, panel_y, ass_rgb(NAVY), panel))))
      # accent bar clipped to the panel's rounded left edge
      subs.append(pysubs2.SSAEvent(start=s, end=e, layer=1, style="Shape", text=(
        r"{\an7\pos(%d,%d)\bord0\shad0\1c%s\clip(%s)\p1}%s{\p0}"
        % (panel_x, panel_y, ass_rgb(RED), _shift(panel, panel_x, panel_y), bar))))

    for li, line in enumerate(lines):
        texts = [w["text"] for w in line]
        # widened spaces so the pill never touches the neighbouring words
        gap = measure(" ") * args.word_gap / 100
        widths = [measure(t) for t in texts]
        full = (r"{\fscx%d} {\fscx100}" % args.word_gap).join(texts)
        left = text_cx - (sum(widths) + gap * (len(texts) - 1)) / 2
        boxes = []
        for j in range(len(texts)):
            x0 = left + sum(widths[:j]) + gap * j
            boxes.append((x0 - pill_pad, widths[j] + 2 * pill_pad))
        ls, le = spans[li]
        if plain:
            # one event per word: the whole line, the current word recoloured
            sep = r"{\fscx%d} {\fscx100}" % args.word_gap
            for j, w in enumerate(line):
                s = w["start"] if j else ls
                e = line[j + 1]["start"] if j + 1 < len(line) else le
                if e <= s:
                    continue
                txt = sep.join(r"{\1c%s}%s" % (ass_rgb(plain if k == j else WHITE), t)
                               for k, t in enumerate(texts))
                subs.append(pysubs2.SSAEvent(start=ms(s), end=ms(e), layer=3, style="PCQ",
                                             text=r"{\pos(%.1f,%.1f)}%s" % (text_cx, text_cy, txt)))
            continue
        subs.append(pysubs2.SSAEvent(start=ms(ls), end=ms(le), layer=3, style="PCQ",
                                     text=r"{\pos(%.1f,%.1f)}%s" % (text_cx, text_cy, full)))
        for j, w in enumerate(line):
            s = w["start"] if j else ls
            e = line[j + 1]["start"] if j + 1 < len(line) else le
            if e <= s:
                continue
            x, pw = boxes[j]
            shape = rounded_rect(pw, pill_h, pill_h / 2)
            if j:
                px, ppw = boxes[j - 1]
                anim = (r"\move(%.1f,%d,%.1f,%d,0,%d)\fscx%.1f\t(0,%d,\fscx100)"
                        % (px, pill_y, x, pill_y, args.slide, 100 * ppw / pw, args.slide))
            else:
                anim = r"\pos(%.1f,%d)" % (x, pill_y)
            subs.append(pysubs2.SSAEvent(start=ms(s), end=ms(e), layer=2, style="Shape",
                                         text=r"{\an7%s\bord0\shad0\1c%s\p1}%s{\p0}"
                                         % (anim, ass_rgb(RED), shape)))

    subs.save(args.output)
    print(f"✓ wrote {args.output}: {len(lines)} lines, "
          f"{'plain, highlight #' + args.plain if plain else f'panel 0–{duration:.2f}s'}, "
          f"font {family} {size}, {W}×{H}")
    print(f"  burn: uv run scripts/burn_subs.py {args.video} {args.output} --fonts-dir fonts")


def _shift(drawing, dx, dy):
    """Offset an ASS drawing's coordinates (for use in a vector \\clip)."""
    out, toks = [], drawing.split()
    i, coord = 0, 0
    for t in toks:
        if t in ("m", "l", "b"):
            out.append(t)
            coord = 0
            continue
        v = float(t) + (dx if coord % 2 == 0 else dy)
        out.append(f"{v:.1f}")
        coord += 1
    return " ".join(out)


if __name__ == "__main__":
    main()
