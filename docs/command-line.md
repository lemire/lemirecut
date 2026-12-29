# Command line

Karaoke Studio runs the scripts in `scripts/`, and they work without it too. Run
them from the project folder with [uv](https://docs.astral.sh/uv/), which installs
each script's dependencies on first use.

| Script | |
|--------|--|
| `karaoke.sh` | the whole pipeline: transcribe, review, burn |
| `record.py` | record a window or the screen, with mic, webcam and mouse zoom |
| `recordprompt.py` | the same, with a teleprompter that stays out of the recording |
| `generate_subs.py` | transcribe to a styled `.ass` and a `.words.json` |
| `review_subs.py` | correct the transcript, with Grok and a small window |
| `burn_subs.py` | render the subtitles into the video |
| `pcq_lowerthird.py` | another subtitle style: an animated lower third |
| `cleanup_recording.py` | reduce background hum, and paint the top strip of the picture white |
| `zoomfx.py`, `karaoke_theme.py` | shared code: the mouse zoom, and the app's look |

## Everything at once — `karaoke.sh`

```bash
scripts/karaoke.sh talk.mov                                # writes talk_subbed.mp4
scripts/karaoke.sh talk.mov --model medium --preset cyan   # extra flags go to generate_subs.py
```

It pauses on a small window so you can fix misheard words. `--no-review` skips the
pause, `--no-grok` skips only Grok's corrections.

## Recording a screencast — `record.py`

Don't have a video yet? `record.py` records one: a chosen window with
microphone audio, your webcam as a rounded picture-in-picture, and a
2× zoom window in the upper right corner that follows the mouse.

```bash
uv run scripts/record.py                     # pick a window from the menu
uv run scripts/record.py safari              # only list windows matching "safari"
uv run scripts/record.py 1920x1080           # resize the window to 1920×1080 first
uv run scripts/record.py --screen            # record the entire screen (main display)
uv run scripts/record.py --zoom 2.5          # magnify more (default 2)
uv run scripts/record.py --zoom-style full   # zoom the whole picture instead
uv run scripts/record.py --no-zoom           # keep a static framing
```

Stop with **Ctrl-C** — the recording is then composited and saved as
`window_recording.mp4`, ready for `scripts/karaoke.sh window_recording.mp4`.

What happens on a run:

1. A numbered menu lists your windows — including those on other Spaces
   (marked `[other space]`). With a single match it starts right away.
2. The chosen window is brought to the front and resized to a clean recording
   size (default **1280×720** points → 2560×1440 pixels on Retina; override
   with a `WxH` argument). Full-screen windows can't be resized.
3. Screen and webcam are captured by **two separate ffmpeg processes**
   (two avfoundation inputs in one process starve each other to ~3 fps), and
   the microphone by macOS itself (ffmpeg drops some of its audio). They are
   then composited when you stop: webcam at ¼ of the window width,
   bottom-right, rounded corners, lip-sync aligned via the capture clock.
4. While the mouse moves, a **window in the upper right corner** shows the
   area around the cursor at **2×**; the screen itself stays in full view. It
   fades out after ~1.2 s of stillness, and zooms that would last less than
   2 s are dropped. `--zoom-style full` zooms the whole picture instead (1.5×
   by default), `--zoom` sets the level, `--no-zoom` turns it off; the other
   tunables are constants at the top of `zoomfx.py`.

| Argument | Effect |
|----------|--------|
| `<text>` | filter the window list (app name or title substring) |
| `<W>x<H>` | resize the window to W×H points before recording (default `1280x720`) |
| `--screen` | record the entire main display instead of one window (no menu, no resize) |
| `--zoom <n>` | zoom level while the mouse moves, from 1 to 10 (default `2`, or `1.5` with `--zoom-style full`) |
| `--zoom-style <s>` | `inset`: a zoom window in the upper right (default); `full`: the whole picture |
| `--no-zoom` | disable the mouse-following zoom |
| `--no-preview` | do not show the webcam live while recording |
| `--window-id <n>` | record that exact window, skipping the menu (what the GUI uses) |
| `--list-json` | print the window list as JSON and exit |
| `-o`, `--output <file>` | write somewhere other than `window_recording.mp4` |

`recordprompt.py` accepts all of these as well, on top of its own `--script`
and `--lines`.

**Permissions** (System Settings → Privacy & Security, all for your terminal
app): **Screen Recording** (capture), **Microphone** (audio), **Camera**
(webcam PiP — without it you get a screen-only recording), **Accessibility** +
**Automation → System Events** (the automatic window resize).

**Notes**

- Keep the window visible while recording: the capture crops the *screen*, so
  covering or moving the window records whatever replaces it.
- A small window next to the recorded area shows the webcam live. It is not in
  the video: this capture records everything on that part of the screen, so the
  preview is only shown where there is room outside it. With `--screen` that
  takes a second display; `recordprompt.py` can always show it.
- The webcam is flipped left/right, like a mirror, in the video and in the live
  preview: pointing to the right of the screen points to the right in the video.
  Text held up to the camera reads backwards; set `MIRROR = False` in
  `campreview.py` to turn it off.
- If the webcam fails to start, the recording continues screen-only and the
  reason lands in `.cam_tmp.log`.
- It uses the default microphone, the first camera (index `0`) and the main
  display ("Capture screen 0"). List your devices with
  `ffmpeg -f avfoundation -list_devices true -i ""`.

## Recording with a teleprompter — `recordprompt.py`

Same output as `record.py` (window + mic + webcam PiP + mouse zoom), plus a
**click-through teleprompter overlay** on the window that you advance while
speaking. The overlay is **excluded from the recording**: the screen is
captured with ScreenCaptureKit as a desktop-independent *window* stream (only
that app window’s surface), so the floating prompter never appears in the
video. With `--screen` it records the whole main display minus the prompter’s
window.

```bash
# talk.txt — blank line between chunks (or use --lines for one line per advance)
uv run scripts/recordprompt.py --script talk.txt
uv run scripts/recordprompt.py --script talk.txt safari
uv run scripts/recordprompt.py --script talk.txt 1280x720 --no-zoom
uv run scripts/recordprompt.py --script talk.txt --screen
uv run scripts/recordprompt.py --script talk.txt --lines
```

**Hotkeys** (work while the demo app has focus):

| Shortcut | Action |
|----------|--------|
| **Ctrl+Shift+→** or **Ctrl+Shift+N** | next chunk |
| **Ctrl+Shift+←** or **Ctrl+Shift+P** | previous chunk |
| **Ctrl+Shift+R** | restart from the first chunk |
| **Ctrl+Shift+C** | stop recording (same as Ctrl-C) |

Stop with **Ctrl+Shift+C** or **Ctrl-C** — compositing writes `window_recording.mp4`.

**Script format:** paragraphs separated by a blank line are one advance each.
If the file is a single paragraph with many lines, it advances line by line
(or force that with `--lines`).

Hotkeys are read from the keyboard HID state (no Accessibility/Input Monitoring
grant required for the chord itself). You still need Screen Recording, Mic,
and Camera as with `record.py`.

## Subtitling, step by step

### Step 1 — Generate the subtitles

```bash
uv run scripts/generate_subs.py IMG_20612.mov
```

This transcribes the audio and writes `IMG_20612.ass` plus a flat
`IMG_20612.words.json` (the word list with timings, used by the review step).

### Step 1.5 — Review the transcript *(optional)*

```bash
uv run scripts/review_subs.py IMG_20612.words.json      # Grok (if keyed) + GUI
uv run scripts/review_subs.py IMG_20612.words.json --print
```

Opens a small GUI so you can fix misheard words (Whisper loves to hear "Grok"
as "Grog"). Corrections are written back onto the original timings — a line
you leave the same length stays perfectly in sync; change a line's word count
and only the words you changed get approximate timings. Then rebuild the `.ass` from the
corrected words (no re-transcribing):

```bash
uv run scripts/generate_subs.py IMG_20612.mov --from-words IMG_20612.words.json
```

`karaoke.sh` does this review-and-rebuild for you automatically. You can still
edit the `.ass` directly in any text editor (or [Aegisub](https://aegisub.org))
if you'd rather nudge timings by hand.

### Step 2 — Burn them into the video

```bash
uv run scripts/burn_subs.py IMG_20612.mov IMG_20612.ass
```

Produces `IMG_20612_subbed.mp4` (H.264, web-ready `+faststart`). By default the
output is **trimmed to the spoken range** — it starts at the first word and
ends at the next real silence after the last word (so untranscribed trailing
speech isn't chopped mid-sound). Pass `--exact-end` to cut exactly at the last
word, or `--no-trim` to keep the full video.

## Highlight modes

| Mode | Look | Flag |
|------|------|------|
| **word** *(default)* | One word lit at a time — the highlight jumps word to word. | `--mode word` |
| **sweep** | Classic karaoke — each word fills with color and stays lit. | `--mode sweep` |

<sub>Example — the current word in gold, everything else white:</sub>

```
first  for  you  know  for  war  we  wanted
 ▲ lit
```

## Options (step 1)

| Flag | Default | Notes |
|------|---------|-------|
| `--mode` | `word` | `word` (one at a time) or `sweep` (progressive fill) |
| `--model` | `turbo` | `tiny · base · small · medium · large-v3 · turbo` — turbo matches large-v3 on English and is much faster |
| `--lang` | auto | force e.g. `en`, `fr` to skip detection |
| `--preset` | `yellow` | highlight color: `yellow · cyan · green · pink · orange` |
| `--font` | `Helvetica Neue` | any installed font |
| `--fontsize` | `64` | at 1080p |
| `--beam-size` | `1` | `1` is greedy decoding; `5` is beam search, much slower and rarely better |
| `--vad` | off | segment on detected speech (`--vad` = auditok, `--vad silero`); known hallucinations ("Sous-titrage…", "subtitles by…") are always dropped |
| `--max-chars` | `38` | line length before wrapping |
| `--max-words` | `9` | words per line cap |
| `--max-gap` | `0.7` | pause (seconds) that forces a new line |

## Options (step 2)

| Flag | Default | Notes |
|------|---------|-------|
| `--no-trim` | off | keep the full video (default trims to the spoken range) |
| `--exact-start` | off | start at the first word instead of snapping to where the audio actually begins |
| `--exact-end` | off | cut at the last word instead of extending to the next silence |
| `--pad` | `0.1` | seconds of lead/tail around the speech so words aren't clipped (`0` = exact cut) |
| `--noise` | auto | silence threshold for trim detection, e.g. `-30dB` (default: derived from the file's peak level so ambient hiss isn't mistaken for speech) |
| `--crf` | `18` | x264 quality — lower is better/larger |
| `--preset` | `medium` | x264 speed preset |
| `--fonts-dir` | — | extra font directory for libass |
| `--ffmpeg` | auto | path to a libass-enabled ffmpeg |
| `-y` | — | overwrite the output |
