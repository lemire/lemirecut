# 🎤 Karaoke Subtitles

Generate clean, word-synced karaoke subtitles for any video, then burn them in.

A few small scripts, full control over styling — powered by
[`whisper-timestamped`](https://github.com/linto-ai/whisper-timestamped) for
word-level timing, [`pysubs2`](https://pysubs2.readthedocs.io) for the `.ass`
file, and `ffmpeg` (libass) for the render.

```
 record.py ──▶ video ──▶ generate_subs.py ──▶ review_subs.py ──▶ burn_subs.py ──▶ subbed.mp4
 (optional:               (transcribe +         (Grok 4.6 if       (render with
  screen+cam)              word timing)          credentials.txt,    libass, trim silence)
                                                 then a review GUI)
```

Prefer a window to a terminal? `uv run karaoke_gui.py` drives every one of those
steps — see [below](#everything-in-one-window--karaoke_guipy).

---


## Example

[![Using AI to build your own software](https://img.youtube.com/vi/Falc7QnHy7k/maxresdefault.jpg)](https://www.youtube.com/watch?v=Falc7QnHy7k)

## Requirements

Everything runs through [**uv**](https://docs.astral.sh/uv/) — you don't create
or activate a virtualenv yourself. The first `uv run` reads the dependency
header inside each script and sets up an isolated, cached environment on Python
3.13 automatically.

| Tool | Install |
|------|---------|
| **uv** | `brew install uv` (already installed here) |
| **ffmpeg with libass** | `brew install ffmpeg-full` — the *regular* Homebrew `ffmpeg` bottle has **no** libass and cannot burn subtitles |

> `burn_subs.py` auto-detects `ffmpeg-full` at
> `/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg` (it's keg-only and not on your
> `PATH`). Override with `--ffmpeg /path/to/ffmpeg` if needed.

---

## Quick start

One command — video in, subtitled video out:

```bash
./karaoke.sh IMG_20612.mov
```

That runs the steps below and writes `IMG_20612_subbed.mp4`. In the middle it
pauses on a small GUI so you can fix any misheard words — **Save and continue**
to apply, **Skip** to keep the transcript as-is. Drop an xAI key in
`credentials.txt` (see below) and Grok 4.6 corrects the transcript first.
Skip the pause with `--no-review` (it's also skipped automatically when
there's no interactive terminal), or skip only Grok with `--no-grok`. Extra
flags are forwarded to step 1, e.g.
`./karaoke.sh IMG_20612.mov --model large-v3 --preset cyan`.

Prefer to run the steps yourself (to review/edit the `.ass` in between)? Read on.

---

## Everything in one window — `karaoke_gui.py`

```bash
uv run karaoke_gui.py
```

One GUI over all of the scripts: pick the window to record, transcribe, fix the
words, hand-edit the `.ass`, burn. Every flag the command-line scripts accept has
a control. The scripts stay the source of truth — each tab shells out to them and
streams their output into the log at the bottom.

At the top you set the **project video** once; the `.ass` and `.words.json` paths
follow from it (override either if you keep them elsewhere).

| Tab | What it does |
|-----|--------------|
| **Record** | Lists your windows (other Spaces included), then records the selected one, or the **entire screen** — size, mouse zoom, output name, and the `recordprompt.py` teleprompter overlay with its script. **Stop** sends Ctrl-C, so the capture is finalized and composited, and the result becomes the project video. |
| **Transcribe** | `generate_subs.py`: model, language, device, VAD, highlight mode, color preset, font/size/outline/shadow/margin, and the line-breaking limits. Also rebuilds the `.ass` from corrected words without transcribing again. |
| **Review** | `review_subs.py` in-process: **Ask Grok 4.6** corrects the transcript (needs `credentials.txt`), changed lines are highlighted, and saving remaps the text onto the original word timings. |
| **Subtitles** | Opens the `.ass` itself — add, duplicate, delete or retime events, edit the text and the override tags, shift the selection (or everything) by a few milliseconds, save or save-as. |
| **Burn** | `burn_subs.py`: output path, CRF and x264 preset, the trim controls (`--no-trim`, `--exact-start`, `--exact-end`, `--pad`, `--noise`), extra fonts dir, ffmpeg path — then **Open result**. |
| **Pipeline** | `karaoke.sh` in a window: transcribe → pause on the Review tab (with Grok, if keyed) → rebuild → burn. |

> **Permissions:** Screen Recording, Microphone and Camera are granted to the app
> that *launches* the GUI (your terminal), not to the scripts — the same grants
> `record.py` needs when you run it directly.

---

## Recording a screencast — `record.py`

Don't have a video yet? `record.py` records one: a chosen window with
microphone audio, your webcam as a rounded picture-in-picture, and a
Screen-Studio-style 2× zoom that follows the mouse.

```bash
uv run record.py                     # pick a window from the menu
uv run record.py safari              # only list windows matching "safari"
uv run record.py 1920x1080           # resize the window to 1920×1080 first
uv run record.py --screen            # record the entire screen (main display)
uv run record.py --no-zoom           # keep a static framing
```

Stop with **Ctrl-C** — the recording is then composited and saved as
`window_recording.mp4`, ready for `./karaoke.sh window_recording.mp4`.

What happens on a run:

1. A numbered menu lists your windows — including those on other Spaces
   (marked `[other space]`). With a single match it starts right away.
2. The chosen window is brought to the front and resized to a clean recording
   size (default **1280×720** points → 2560×1440 pixels on Retina; override
   with a `WxH` argument). Full-screen windows can't be resized.
3. Screen+mic and webcam are captured by **two separate ffmpeg processes**
   (two avfoundation inputs in one process starve each other to ~3 fps),
   then composited when you stop: webcam at ¼ of the window width,
   bottom-right, rounded corners, lip-sync aligned via the capture clock.
4. While the mouse moves, the view eases into a **2× zoom centered on the
   cursor** and eases back out after ~1.2 s of stillness (`--no-zoom` to
   disable; tunables are constants at the top of the script).

| Argument | Effect |
|----------|--------|
| `<text>` | filter the window list (app name or title substring) |
| `<W>x<H>` | resize the window to W×H points before recording (default `1280x720`) |
| `--screen` | record the entire main display instead of one window (no menu, no resize) |
| `--no-zoom` | disable the mouse-following zoom |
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
- If the webcam fails to start, the recording continues screen-only and the
  reason lands in `.cam_tmp.log`.
- The device names ("Capture screen 0", "Micro MacBook Pro", camera index
  `0`) are for this machine — list yours with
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
uv run recordprompt.py --script talk.txt
uv run recordprompt.py --script talk.txt safari
uv run recordprompt.py --script talk.txt 1280x720 --no-zoom
uv run recordprompt.py --script talk.txt --screen
uv run recordprompt.py --script talk.txt --lines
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

## Usage

### Step 1 — Generate the subtitles

```bash
uv run generate_subs.py IMG_20612.mov
```

This transcribes the audio and writes `IMG_20612.ass` plus a flat
`IMG_20612.words.json` (the word list with timings, used by the review step).

### Step 1.5 — Review the transcript *(optional)*

```bash
uv run review_subs.py IMG_20612.words.json      # Grok (if keyed) + GUI
uv run review_subs.py IMG_20612.words.json --print
```

Opens a small GUI so you can fix misheard words (Whisper loves to hear "Grok"
as "Grog"). Corrections are written back onto the original timings — a line
you leave the same length stays perfectly in sync; change a line's word count
and only that line's timing is re-spread. Then rebuild the `.ass` from the
corrected words (no re-transcribing):

```bash
uv run generate_subs.py IMG_20612.mov --from-words IMG_20612.words.json
```

`karaoke.sh` does this review-and-rebuild for you automatically. You can still
edit the `.ass` directly in any text editor (or [Aegisub](https://aegisub.org))
if you'd rather nudge timings by hand.

### Grok 4.6 auto-correct — `credentials.txt`

If a `credentials.txt` file is sitting next to these scripts (or in the
current directory), the review step sends the subtitle lines to **Grok 4.6**
*before* the GUI opens. Grok is told this is an automated Whisper transcript
and asked to correct misheard words **while preserving the same lines** (so
karaoke timings stay usable). The GUI then highlights what changed (yellow =
differs from Whisper); you still have to **Save and continue** to apply, or
**Revert to Whisper** / **Skip**.

Create an API key at [console.x.ai](https://console.x.ai), then:

```bash
# either the raw key, one line:
echo 'xai-...' > credentials.txt

# or an env-style line (comments and blank lines are ignored):
echo 'XAI_API_KEY=xai-...' > credentials.txt
```

The file is gitignored. `review_subs.py` looks for it next to the script, in
the working directory, or next to the `.words.json`. Skip Grok for one run
with `--no-grok` (also accepted by `karaoke.sh`). No file → no API call; the
GUI still opens on the Whisper text.

### Step 2 — Burn them into the video

```bash
uv run burn_subs.py IMG_20612.mov IMG_20612.ass
```

Produces `IMG_20612_subbed.mp4` (H.264, web-ready `+faststart`). By default the
output is **trimmed to the spoken range** — it starts at the first word and
ends at the next real silence after the last word (so untranscribed trailing
speech isn't chopped mid-sound). Pass `--exact-end` to cut exactly at the last
word, or `--no-trim` to keep the full video.

---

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

---

## Options (step 1)

| Flag | Default | Notes |
|------|---------|-------|
| `--mode` | `word` | `word` (one at a time) or `sweep` (progressive fill) |
| `--model` | `medium` | `tiny · base · small · medium · large-v3` — bigger = more accurate, slower |
| `--lang` | auto | force e.g. `en`, `fr` to skip detection |
| `--preset` | `yellow` | highlight color: `yellow · cyan · green · pink · orange` |
| `--font` | `Helvetica Neue` | any installed font |
| `--fontsize` | `64` | at 1080p |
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

---

## Tips

- **Wrong words?** Fix them in the review GUI (`review_subs.py`, or the pause
  `karaoke.sh` gives you). With `credentials.txt` present, Grok 4.6 proposes
  corrections first (see above). You can also re-run step 1 with
  `--model large-v3`, or edit the `.ass` text directly — the timings are
  preserved either way.
- **Video starts too early/late?** The trim snaps the start to where the audio
  actually begins; on a noisy recording override the detection with
  `--noise -30dB`, or disable it with `--exact-start` / `--no-trim`.
- **Different vibe?** `--preset cyan --font "Avenir Next" --fontsize 72`.
- **Fastest possible test run:** `--model small` (lower accuracy, seconds not
  minutes).

## Files

| File | |
|------|--|
| `karaoke_gui.py` | the GUI — record, transcribe, review, edit subtitles, burn |
| `record.py` | record a window: mic + webcam PiP + mouse-following zoom |
| `recordprompt.py` | same as `record.py`, plus a capture-excluded teleprompter overlay |
| `karaoke.sh` | one-command wrapper — transcribe → review → burn |
| `generate_subs.py` | Step 1 — transcribe → styled `.ass` (+ `.words.json`); `--from-words` rebuilds |
| `review_subs.py` | Step 1.5 — Grok 4.6 (if `credentials.txt`) + GUI, remap onto timings |
| `burn_subs.py` | Step 2 — burn `.ass` → mp4, trimmed to the spoken range |
| `credentials.txt` | optional xAI API key (gitignored) — turns on Grok 4.6 correction |
| `README.md` | this file |
