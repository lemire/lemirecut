# Karaoke Studio

A Mac app that records your screen, transcribes what you say, and burns
word-by-word karaoke subtitles into the video.

![The Review page of Karaoke Studio](docs/review.png)

[![Using AI to build your own software](https://img.youtube.com/vi/Falc7QnHy7k/maxresdefault.jpg)](https://www.youtube.com/watch?v=Falc7QnHy7k)

*A video made with it.*

## Install

You need a Mac with [Homebrew](https://brew.sh) and Apple's command line tools
(`xcode-select --install`).

```bash
brew install uv ffmpeg ffmpeg-full
./install_app.sh
```

Then open **Karaoke Studio** from Spotlight. A short guide opens the first time; it
stays available in the Help menu. The first launch takes longer, while it
downloads what it needs; so does the first transcription, which downloads the
speech model.

`ffmpeg` does the recording. `ffmpeg-full` burns the subtitles, which the regular
one cannot do.

The app runs the code in this folder: after an update, quit it and open it again.
Run `./install_app.sh` again only if you move the folder or change `app/`.

## Make a video

1. **Record.** Pick a window, or the entire screen, and press **Start recording**.
   Press **Stop and composite** when you're done. Already have a video? Choose it
   at the top of the window instead.
2. **Run the pipeline.** On the **Pipeline** page, press **Run pipeline**. It
   transcribes the video, corrects the transcript with Grok if you have a key, and
   burns in the subtitles, showing its progress at each step. The finished video then
   opens. It is saved next to the original, with `_subbed` added to its name.
3. **Review, if you like.** Tick **Pause so I can review the transcript before
   burning**, and the pipeline waits while you fix misheard words.

## The pages

Switch with the sidebar or ⌘1 to ⌘6.

| Page | What it does |
|------|--------------|
| **Record** | Records a window or the entire screen with your microphone, and your webcam in a corner. A small window shows the webcam live as soon as you open the page, so that you can get ready, and stays next to the recorded area while you record; it is not in the video. While the mouse moves, a window in the upper right shows the area around it at 2×; you can change the level, zoom the whole picture instead, or turn it off. |
| **Pipeline** | Does all the steps below by itself, and shows the progress of each. You can turn off Grok's corrections, or ask for a pause to review the transcript. |
| **Transcribe** | Sets the Whisper model, the language, and how the subtitles look. **Rebuild subtitles only** applies a new look without transcribing again. |
| **Review** | Corrects the transcript; the timings follow. Changed lines are highlighted, ⌘F searches, and you are asked to save before leaving with unsaved corrections. |
| **Subtitles** | Edits single subtitles: text, timing, style. |
| **Burn** | Makes the final video, trimmed to where you speak. Sets the quality and the trimming. |

The video at the top is shared by all the pages. **Files** shows where its subtitles
and transcript are. **Log**, at the bottom right, shows the details of what is
running, and opens by itself when something fails.

### Corrections by Grok (optional)

Grok 4.6 can correct the transcript before you review it, which saves time. Create an
API key at [console.x.ai](https://console.x.ai) and put it in a file named
`credentials.txt` in this folder (git ignores it). The transcript is then sent to
xAI; without a key, nothing is.

The app looks for the key when it starts. If there is none, it says so and turns this
feature off; everything else works. After adding the key, press **Check again**.

### Teleprompter

On the Record page, tick **Teleprompter overlay** and choose a text file, with a
blank line between passages. The text floats over the window but is not recorded.

| Keys | |
|------|--|
| ⌃⇧→ or ⌃⇧N | next passage |
| ⌃⇧← or ⌃⇧P | previous passage |
| ⌃⇧R | back to the start |
| ⌃⇧C | stop recording |

## If something goes wrong

- **macOS asks for permissions.** Recording needs Screen Recording, Microphone and
  Camera. Resizing the window also needs Accessibility and Automation. They are in
  System Settings → Privacy & Security, under Karaoke Studio.
- **The app doesn't start.** Look in `~/Library/Logs/Karaoke Studio.log`.
- **The recording shows the wrong thing.** Without the teleprompter, the app records
  an area of the screen, so keep the window visible and don't move it.
- **The wrong webcam or microphone is used.** The app takes the first camera and the
  default microphone, which you choose in System Settings → Sound → Input.
- **The video starts too early or too late.** Change the trimming on the Burn page.

## What's in this folder

| | |
|--|--|
| `install_app.sh` | installs the app |
| `app/` | the launcher and the icons |
| `scripts/` | the app's code, and the scripts it runs |
| `docs/` | [using the scripts from the command line](docs/command-line.md) |
| `fonts/` | Poppins, for the lower-third style |

Recordings are saved here too, and git ignores them.
