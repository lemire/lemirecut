#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13,<3.14"
# dependencies = [
#   "pysubs2",
#   "openai",
#   "pyside6-essentials",
# ]
# ///
"""
Between transcribe and burn — review the transcript and fix misheard words.

Whisper mishears names and jargon ("Grog" for "Grok", "work trees" for
"worktrees"). If credentials.txt is present (an xAI API key), Grok 4.6
first corrects the automated transcript while preserving subtitle lines.
A small GUI then opens so you can accept, tweak, or revert. Corrections
are written back onto the original word timings — the karaoke sync is
preserved.

Usage:
    uv run scripts/review_subs.py video.words.json            # Grok (if keyed) + GUI
    uv run scripts/review_subs.py video.words.json --print     # just print, no edit
    uv run scripts/review_subs.py video.words.json --no-grok   # skip Grok 4.6
    uv run scripts/review_subs.py video.words.json --editor    # $EDITOR instead of GUI
    uv run scripts/review_subs.py video.words.json --editor "code --wait"

Editing rules:
  - Fix the words; keep one subtitle line per line.
  - A line whose word count you keep the same stays perfectly in sync.
  - Change a line's word count, or the lines themselves, and only the words
    you changed get approximate timings (the rest stay exact).
  - Lines starting with '#' and blank lines are ignored.
"""

import argparse
import difflib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time

from generate_subs import build_lines

# Exit code telling the caller (karaoke.sh) the transcript was left as-is, so it
# can skip rebuilding the .ass. Any other nonzero code is a real error.
UNCHANGED = 20
GROK_MODEL = "grok-4.6"
XAI_BASE_URL = "https://api.x.ai/v1"

HEADER = """\
# Review the transcript below and fix any misheard words.
# ── rules ──────────────────────────────────────────────────────────────
#   * Keep ONE subtitle line per line of text.
#   * Correct words freely. If a line keeps the same number of words, its
#     karaoke timing stays exact; if the count changes, only the
#     changed words get approximate timings.
#   * Lines starting with '#' and blank lines are ignored.
#   * Save and close the editor to continue; leave it unchanged to keep the
#     transcript as-is.
# ───────────────────────────────────────────────────────────────────────
"""

GROK_SYSTEM = """\
You are correcting an automated speech-to-text transcript. It will be burned
as karaoke subtitles on a video, so line breaks are load-bearing.

The text is a Whisper transcription of spoken audio — often a software /
programming talk. It frequently mishears names, APIs, jargon, and punctuation
(e.g. "Grog" for "Grok", "work trees" for "worktrees").

Correct the transcript:
- Fix misheard words, names, and obvious ASR errors.
- Restore likely technical terms, product names, and proper casing.
- Add light punctuation only when it clearly helps.
- Keep the speaker's meaning. Do not rewrite, summarize, or add words they
  did not say.
- Preserve the EXACT number of lines, in the same order. Do not merge, split,
  add, or drop lines.
- Prefer keeping the same word count on a line when a one-word fix will do
  (karaoke timings stay exact that way).

Return ONLY the corrected subtitle lines: one line of spoken text per line,
no numbering, no markdown fences, no commentary.
"""


def group_words(words):
    """Group the flat word list into readable subtitle lines (same heuristic
    generate_subs uses to lay out the .ass)."""
    return build_lines(words, max_chars=38, max_gap=0.7, max_words=9)


def transcript_text(groups):
    """Render groups as one plain line each, for editing."""
    return "\n".join(" ".join(w["text"].strip() for w in g) for g in groups)


def _respread(tokens, start, end):
    """Distribute `tokens` evenly across [start, end]."""
    n = len(tokens)
    span = max(end - start, 0.01)
    out = []
    for i, tok in enumerate(tokens):
        out.append({"text": tok,
                    "start": start + span * i / n,
                    "end": start + span * (i + 1) / n})
    return out


def _key(token):
    """What two spellings of a word must share to be the same word."""
    return re.sub(r"\W", "", token).casefold() or token


def _align(words, tokens):
    """Give `tokens` the timings of `words` by matching the words themselves.

    A word found in both keeps its exact timing. Replaced words share the time
    of the ones they replace, and added words share their neighbor's, so an
    edit never moves the words around it.
    """
    if not words or not tokens:
        return []
    out = []
    ops = difflib.SequenceMatcher(None, [_key(w["text"]) for w in words],
                                  [_key(t) for t in tokens],
                                  autojunk=False).get_opcodes()
    pending = []                     # words added before the first timed one
    for _, i1, i2, j1, j2 in ops:
        old, new = words[i1:i2], pending + tokens[j1:j2]
        if not new:
            continue                 # these words were removed
        if not old:
            if not out:
                pending = new
                continue
            last = out.pop()
            out += _respread([last["text"]] + new, last["start"], last["end"])
        elif len(old) == len(new):
            out += [{"text": t, "start": w["start"], "end": w["end"]}
                    for t, w in zip(new, old)]
        elif pending:
            n = len(pending) + 1     # squeeze them into the first timed word
            out += _respread(new[:n], old[0]["start"], old[0]["end"])
            out += _align(old[1:], new[n:])
        else:
            out += _respread(new, old[0]["start"], old[-1]["end"])
        pending = []
    return out


def remap(groups, edited_lines):
    """Map edited text back onto timings.

    If the number of lines matches, go line by line: a line with an unchanged
    word count keeps every original timing. Otherwise (Grok sometimes merges or
    splits lines) match the words over the whole transcript.
    """
    if len(edited_lines) != len(groups):
        return (_align([w for g in groups for w in g],
                       [t for line in edited_lines for t in line.split()]),
                "word-by-word: the number of lines changed")
    new_words = []
    for g, line in zip(groups, edited_lines):
        toks = line.split()
        if len(toks) == len(g):
            new_words += [{"text": t, "start": w["start"], "end": w["end"]}
                          for t, w in zip(toks, g)]
        else:
            new_words += _align(g, toks)
    return new_words, "line-by-line"


def parse_edited_text(raw):
    """Drop blanks and '#' comments; return stripped subtitle lines."""
    return [ln.strip() for ln in raw.splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")]


def find_credentials_file(explicit=None, words_path=None):
    """credentials.txt in the project folder, next to this script or the words
    file, or in cwd."""
    if explicit:
        return explicit if os.path.isfile(explicit) else None
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [os.path.join(os.path.dirname(here), "credentials.txt"),
                  os.path.join(here, "credentials.txt"),
                  os.path.join(os.getcwd(), "credentials.txt")]
    if words_path:
        candidates.append(os.path.join(os.path.dirname(os.path.abspath(words_path)),
                                       "credentials.txt"))
    seen = set()
    for path in candidates:
        path = os.path.abspath(path)
        if path in seen:
            continue
        seen.add(path)
        if os.path.isfile(path):
            return path
    return None


def load_api_key(path):
    """Read an xAI key from credentials.txt (raw key or XAI_API_KEY=...)."""
    with open(path, encoding="utf-8") as f:
        raw = f.read()
    for line in raw.splitlines():
        line = line.strip().strip("\ufeff")
        if not line or line.startswith("#"):
            continue
        if "=" in line:
            key, value = line.split("=", 1)
            if key.strip().upper() in {"XAI_API_KEY", "API_KEY", "KEY"}:
                return value.strip().strip("'").strip('"')
        return line
    return None


def parse_grok_lines(raw):
    """Turn Grok's reply into subtitle lines; strip fences / numbering."""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    boxed = re.search(r"<<<\s*\n(.*)\n\s*>>>", text, re.S)
    if boxed:
        text = boxed.group(1)
    lines = []
    for ln in text.splitlines():
        s = ln.strip()
        if not s:
            continue
        s = re.sub(r"^Line\s+\d+\s*:\s*", "", s, flags=re.I)
        s = re.sub(r"^\d+[\.)]\s+", "", s)
        if s and not s.startswith("#"):
            lines.append(s)
    return lines


def _response_text(resp):
    text = getattr(resp, "output_text", None)
    if text:
        return text
    chunks = []
    for item in getattr(resp, "output", None) or []:
        for part in getattr(item, "content", None) or []:
            t = getattr(part, "text", None)
            if t:
                chunks.append(t)
    return "\n".join(chunks)


def grok_correct(lines, api_key):
    """Send subtitle lines to Grok 4.6; return (lines, note)."""
    from openai import OpenAI

    n = len(lines)
    numbered = "\n".join(f"{i}. {ln}" for i, ln in enumerate(lines, 1))
    user = (
        f"This is an automated transcript of spoken video, already split into "
        f"exactly {n} karaoke subtitle lines. Correct it while preserving "
        f"those {n} lines.\n\n{numbered}"
    )
    # grok-4.6 defaults to reasoning_effort=high, which thinks for minutes on
    # a task this simple. low is enough for ASR cleanup and much faster.
    print(f"    sending {n} subtitle line(s) to {GROK_MODEL} "
          f"(not the .ass — plain lines only) ...", flush=True)
    client = OpenAI(api_key=api_key, base_url=XAI_BASE_URL, timeout=300.0)
    t0 = time.monotonic()
    resp = client.responses.create(
        model=GROK_MODEL,
        reasoning={"effort": "low"},
        input=[
            {"role": "system", "content": GROK_SYSTEM},
            {"role": "user", "content": user},
        ],
        store=False,
    )
    dt = time.monotonic() - t0
    print(f"    {GROK_MODEL} replied in {dt:.1f}s", flush=True)
    parsed = parse_grok_lines(_response_text(resp))
    if not parsed:
        return None, "Grok returned an empty correction"
    n_changed = sum(1 for a, b in zip(lines, parsed) if a != b)
    extra = abs(len(parsed) - n)
    if extra:
        note = (f"Grok returned {len(parsed)} lines (expected {n}); "
                f"the timings are matched word by word")
    elif n_changed:
        note = f"Grok 4.6 corrected {n_changed} of {n} lines — review, then save"
    else:
        note = "Grok 4.6 left the transcript as-is"
    return parsed, note


def pick_editor(explicit):
    if explicit:
        return shlex.split(explicit)
    env = os.environ.get("VISUAL") or os.environ.get("EDITOR")
    if env:
        return shlex.split(env)
    for cand in ("nano", "vi"):
        if any(os.access(os.path.join(d, cand), os.X_OK)
               for d in os.environ.get("PATH", "").split(os.pathsep)):
            return [cand]
    return None


def _bring_to_front():
    """On macOS, Qt windows often open behind the terminal — pull ours up."""
    if sys.platform != "darwin":
        return
    try:
        subprocess.run(
            ["osascript", "-e",
             f'tell application "System Events" to set frontmost of '
             f'every process whose unix id is {os.getpid()} to true'],
            check=False, capture_output=True)
    except OSError:
        pass


def edit_gui(original_body, body, note):
    """Simple transcript editor. Returns the edited text, or None if skipped."""
    from PySide6.QtCore import Qt
    from PySide6.QtGui import (
        QColor, QFont, QKeySequence, QShortcut, QTextCharFormat, QTextCursor,
        QTextFormat,
    )
    from PySide6.QtWidgets import (
        QApplication, QHBoxLayout, QLabel, QMainWindow, QPlainTextEdit,
        QPushButton, QTextEdit, QVBoxLayout, QWidget,
    )

    original_lines = original_body.split("\n") if original_body else []
    result = {"text": None}

    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("Karaoke transcript")
    app.setQuitOnLastWindowClosed(True)

    win = QMainWindow()
    win.setWindowTitle("Review karaoke transcript")
    win.resize(780, 640)

    root = QWidget()
    layout = QVBoxLayout(root)
    layout.setContentsMargins(16, 16, 16, 16)
    layout.setSpacing(10)

    title = QLabel("Review karaoke transcript")
    title.setStyleSheet("font-size: 20px; font-weight: 600;")
    layout.addWidget(title)

    rules = ("Keep one subtitle per line. Same word count on a line = exact "
             "karaoke timing.")
    if note:
        hint = QLabel(note + "\n" + rules
                      + " Highlighted lines differ from Whisper.")
    else:
        hint = QLabel("Fix any misheard words. " + rules)
    hint.setWordWrap(True)
    hint.setStyleSheet("color: #444; font-size: 13px;")
    layout.addWidget(hint)

    editor = QPlainTextEdit()
    editor.setPlainText(body)
    editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
    font = QFont("Menlo")
    if not font.exactMatch():
        font = QFont("Monaco")
    font.setPointSize(14)
    editor.setFont(font)
    editor.setTabChangesFocus(True)
    layout.addWidget(editor, 1)

    status = QLabel()
    status.setStyleSheet("color: #555; font-size: 12px;")
    layout.addWidget(status)

    def current_lines():
        return parse_edited_text(editor.toPlainText())

    def refresh():
        cur = current_lines()
        n_orig = len(original_lines)
        n_cur = len(cur)
        changed = sum(1 for a, b in zip(original_lines, cur) if a != b)
        changed += abs(n_cur - n_orig)
        bits = [f"{n_cur} line{'s' if n_cur != 1 else ''}"]
        if n_cur != n_orig:
            bits.append(f"original had {n_orig}")
        if changed:
            bits.append(f"{changed} differ from Whisper")
        else:
            bits.append("matches Whisper")
        status.setText(" · ".join(bits))

        extras = []
        fmt = QTextCharFormat()
        fmt.setBackground(QColor("#FFF3BF"))
        fmt.setProperty(QTextFormat.FullWidthSelection, True)
        block = editor.document().firstBlock()
        i = 0
        while block.isValid():
            text = block.text().strip()
            orig = original_lines[i] if i < n_orig else None
            if text and text != orig:
                sel = QTextEdit.ExtraSelection()
                sel.format = fmt
                sel.cursor = QTextCursor(block)
                sel.cursor.select(QTextCursor.SelectionType.LineUnderCursor)
                extras.append(sel)
            i += 1
            block = block.next()
        editor.setExtraSelections(extras)

    def save():
        result["text"] = editor.toPlainText()
        win.close()

    def skip():
        result["text"] = None
        win.close()

    def revert():
        editor.setPlainText(original_body)
        refresh()

    buttons = QHBoxLayout()
    revert_btn = QPushButton("Revert to Whisper")
    revert_btn.clicked.connect(revert)
    buttons.addWidget(revert_btn)
    buttons.addStretch(1)
    skip_btn = QPushButton("Skip")
    skip_btn.clicked.connect(skip)
    buttons.addWidget(skip_btn)
    save_btn = QPushButton("Save and continue")
    save_btn.setDefault(True)
    save_btn.clicked.connect(save)
    buttons.addWidget(save_btn)
    layout.addLayout(buttons)

    editor.textChanged.connect(refresh)
    QShortcut(QKeySequence.StandardKey.Save, win, save)
    QShortcut(QKeySequence(Qt.Key.Key_Escape), win, skip)
    refresh()

    win.setCentralWidget(root)
    win.show()
    win.raise_()
    win.activateWindow()
    _bring_to_front()
    app.exec()
    return result["text"]


def edit_in_editor(body, editor):
    """Open $EDITOR on a scratch file; return the edited text."""
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False,
                                     encoding="utf-8") as tf:
        tf.write(HEADER + body + "\n")
        scratch = tf.name
    try:
        subprocess.run(editor + [scratch], check=True)
        with open(scratch, encoding="utf-8") as f:
            return f.read()
    finally:
        os.unlink(scratch)


def interactive_enough():
    """GUI/editor only make sense with a real session (not a pipe)."""
    if sys.stdin.isatty():
        return True
    # macOS Terminal/GUI apps often have no TTY when launched from a wrapper,
    # but Aqua is still there unless this is SSH.
    return sys.platform == "darwin" and not os.environ.get("SSH_CONNECTION")


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("words", help="<video>.words.json from generate_subs.py")
    p.add_argument("--editor", nargs="?", const="", default=None,
                   help="use a text editor instead of the GUI "
                        "(optional command; default: $VISUAL/$EDITOR, then nano/vi)")
    p.add_argument("--print", dest="just_print", action="store_true",
                   help="print the transcript and exit (no editing)")
    p.add_argument("--no-grok", action="store_true",
                   help="skip Grok 4.6 even if credentials.txt is present")
    p.add_argument("--credentials", default=None,
                   help="path to credentials.txt (default: in the project folder)")
    args = p.parse_args()

    if not os.path.exists(args.words):
        sys.exit(f"error: no such file: {args.words}")
    with open(args.words, encoding="utf-8") as f:
        words = json.load(f)
    if not words:
        sys.exit("error: no words to review.")

    groups = group_words(words)
    original_body = transcript_text(groups)
    body = original_body
    grok_note = ""

    if args.just_print:
        print(original_body)
        return

    creds = None if args.no_grok else find_credentials_file(args.credentials, args.words)
    if creds:
        key = load_api_key(creds)
        if not key:
            print(f"warning: {creds} has no API key — skipping Grok", flush=True)
        else:
            try:
                corrected, grok_note = grok_correct(original_body.split("\n"), key)
            except Exception as e:
                print(f"warning: Grok 4.6 failed ({e}) — opening the original",
                      flush=True)
                corrected, grok_note = None, ""
            if corrected:
                body = "\n".join(corrected)
                print(f"    {grok_note}", flush=True)
            elif grok_note:
                print(f"    {grok_note} — keeping Whisper text", flush=True)
                grok_note = grok_note + " — showing Whisper text"

    raw = None
    use_editor = args.editor is not None
    if not use_editor and interactive_enough():
        try:
            raw = edit_gui(original_body, body, grok_note)
        except Exception as e:
            print(f"warning: GUI unavailable ({e}) — falling back to $EDITOR",
                  flush=True)
            use_editor = True

    if raw is None and use_editor:
        editor = pick_editor(args.editor or None)
        if editor and sys.stdin.isatty():
            raw = edit_in_editor(body, editor)
        else:
            raw = None

    if raw is None:
        # Skip was clicked, or no interactive UI. If Grok already corrected
        # and there was no GUI/editor to confirm, keep Whisper (don't silently
        # rewrite) unless we are non-interactive *and* Grok ran unattended —
        # still require an explicit save in the GUI/editor.
        if not interactive_enough():
            print("── transcript (not editing: no interactive session) ──")
            print(body)
            print("─────────────────────────────────────────────────────")
        else:
            print("transcript skipped — keeping the original.")
        sys.exit(UNCHANGED)

    edited_lines = parse_edited_text(raw)
    if "\n".join(edited_lines) == original_body:
        print("transcript unchanged — keeping the original.")
        sys.exit(UNCHANGED)
    if not edited_lines:
        print("transcript emptied — keeping the original.")
        sys.exit(UNCHANGED)

    new_words, how = remap(groups, edited_lines)
    with open(args.words, "w", encoding="utf-8") as f:
        json.dump(new_words, f, ensure_ascii=False, indent=1)
    print(f"✓ applied edits ({how}); updated {args.words} "
          f"({len(words)} → {len(new_words)} words)")


if __name__ == "__main__":
    main()
