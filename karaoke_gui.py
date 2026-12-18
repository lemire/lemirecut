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
Karaoke Studio — one window for everything the scripts in this repo do.

    uv run karaoke_gui.py

Tabs:
  Record      pick a window or the entire screen (with or without the teleprompter overlay) and
              record it — record.py / recordprompt.py
  Transcribe  whisper-timestamped -> karaoke .ass (+ .words.json) with every
              styling flag exposed — generate_subs.py
  Review      fix misheard words, optionally with Grok 4.6 first; corrections
              are remapped onto the original timings — review_subs.py
  Subtitles   open the .ass and add / edit / delete / retime events directly
  Burn        render the subtitles into the video, trimmed to the spoken
              range — burn_subs.py
  Pipeline    all of the above in order, pausing on the review tab

The command-line scripts stay the source of truth: each tab shells out to them
and streams their output into the log at the bottom (Stop sends Ctrl-C, which
is how a recording is finished and composited). Only the transcript review
runs in-process, reusing review_subs.py's own functions.
"""

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import pysubs2
from PySide6.QtCore import QObject, Qt, QThread, Signal
from PySide6.QtGui import (
    QAction, QColor, QFont, QKeySequence, QShortcut, QTextCharFormat,
    QTextCursor, QTextFormat,
)
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDoubleSpinBox,
    QFileDialog, QFormLayout, QFrame, QGroupBox, QHBoxLayout, QHeaderView,
    QLabel, QLineEdit, QMainWindow, QMessageBox, QPlainTextEdit, QPushButton,
    QProgressBar, QSpinBox, QSplitter, QTableWidget, QTableWidgetItem, QTabWidget,
    QTextEdit, QVBoxLayout, QWidget,
)

# review_subs owns the transcript<->timings logic; reuse it rather than
# reimplementing the remapping (and the Grok prompt) here.
from review_subs import (
    find_credentials_file, grok_correct, group_words, load_api_key,
    parse_edited_text, remap, transcript_text,
)

VIDEO_FILTER = ("Video (*.mov *.mp4 *.m4v *.mkv *.avi *.webm);;"
                "All files (*)")
ASS_FILTER = "Subtitles (*.ass);;All files (*)"
JSON_FILTER = "Word timings (*.words.json *.json);;All files (*)"


def find_uv():
    """uv is how every script gets its dependencies; it lives in Homebrew."""
    for cand in (shutil.which("uv"), "/opt/homebrew/bin/uv",
                 "/usr/local/bin/uv", os.path.expanduser("~/.local/bin/uv")):
        if cand and os.path.exists(cand):
            return cand
    return "uv"


UV = find_uv()


def script_cmd(name):
    return [UV, "run", os.path.join(HERE, name)]


def child_env():
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"   # so the log updates while a step runs
    env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:" + env.get("PATH", "")
    return env


def swap_ext(path, suffix):
    return os.path.splitext(path)[0] + suffix if path else ""


def ms_to_str(ms):
    """Milliseconds -> H:MM:SS.mmm (the .ass-ish form used in the table)."""
    ms = max(int(round(ms)), 0)
    h, rest = divmod(ms, 3_600_000)
    m, rest = divmod(rest, 60_000)
    s, milli = divmod(rest, 1000)
    return f"{h}:{m:02d}:{s:02d}.{milli:03d}"


TIME_RE = re.compile(r"^\s*(?:(?:(\d+):)?(\d+):)?(\d+(?:[.,]\d+)?)\s*$")


def str_to_ms(text):
    """'1:02:03.45', '2:03.45' or '3.45' -> milliseconds."""
    m = TIME_RE.match(text or "")
    if not m:
        raise ValueError(f"not a timestamp: {text!r}")
    h = int(m.group(1) or 0)
    mins = int(m.group(2) or 0)
    secs = float(m.group(3).replace(",", "."))
    return int(round((h * 3600 + mins * 60 + secs) * 1000))


def strip_tags(text):
    """The plain words behind the karaoke override tags."""
    return re.sub(r"\{[^}]*\}", "", text or "").replace(r"\N", " ").strip()


# ---------------------------------------------------------------- processes
class _Reader(QThread):
    """Streams a child's merged output, splitting on \\n *and* \\r so ffmpeg's
    progress line updates live instead of arriving in one lump at the end."""

    chunk = Signal(str, bool)   # text, is_progress_update
    ended = Signal(int)

    def __init__(self, proc, parent=None):
        super().__init__(parent)
        self.proc = proc

    def run(self):
        fd = self.proc.stdout.fileno()
        buf = ""
        while True:
            try:
                data = os.read(fd, 8192)
            except OSError:
                break
            if not data:
                break
            buf += data.decode("utf-8", "replace")
            while True:
                m = re.search(r"[\r\n]", buf)
                if not m:
                    break
                line, sep = buf[:m.start()], buf[m.start()]
                buf = buf[m.start() + 1:]
                if sep == "\r" and buf.startswith("\n"):
                    buf, sep = buf[1:], "\n"
                self.chunk.emit(line, sep == "\r")
        if buf:
            self.chunk.emit(buf, False)
        self.ended.emit(self.proc.wait())


class Runner(QObject):
    """Runs one child process at a time and streams its output."""

    chunk = Signal(str, bool)
    done = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.proc = None
        self.reader = None

    @property
    def running(self):
        return self.proc is not None

    def start(self, argv, cwd=HERE):
        # start_new_session gives the child its own process group, so Stop can
        # deliver SIGINT to it *and* to the ffmpeg processes it spawned — what
        # Ctrl-C does in a terminal, and what record.py needs to see in order
        # to finalize and composite a recording.
        self.proc = subprocess.Popen(
            argv, cwd=cwd, env=child_env(), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            start_new_session=True, bufsize=0)
        self.reader = _Reader(self.proc, self)
        self.reader.chunk.connect(self.chunk)
        self.reader.ended.connect(self._ended)
        self.reader.start()

    def _ended(self, rc):
        self.proc = None
        self.done.emit(rc)

    def send(self, sig):
        if self.proc is None:
            return
        try:
            os.killpg(os.getpgid(self.proc.pid), sig)
        except (ProcessLookupError, PermissionError, OSError):
            pass


class LogPane(QPlainTextEdit):
    def __init__(self):
        super().__init__()
        self.setReadOnly(True)
        self.setMaximumBlockCount(8000)
        font = QFont("Menlo")
        if not font.exactMatch():
            font = QFont("Monaco")
        font.setPointSize(11)
        self.setFont(font)
        self._last_transient = False

    def append_line(self, text, transient=False):
        bar = self.verticalScrollBar()
        at_bottom = bar.value() >= bar.maximum() - 4
        cur = self.textCursor()
        cur.movePosition(QTextCursor.MoveOperation.End)
        if self._last_transient:
            # Overwrite the previous \r-terminated line in place.
            cur.movePosition(QTextCursor.MoveOperation.StartOfBlock,
                             QTextCursor.MoveMode.KeepAnchor)
            cur.removeSelectedText()
            cur.insertText(text)
        else:
            if not self.document().isEmpty():
                cur.insertBlock()
            cur.insertText(text)
        self._last_transient = transient
        if at_bottom:
            bar.setValue(bar.maximum())


# -------------------------------------------------------------------- tabs
class Tab(QWidget):
    """Base tab: knows the main window and disables its run buttons while a
    job is running."""

    def __init__(self, app):
        super().__init__()
        self.app = app
        self.run_buttons = []
        app.busy_changed.connect(self.on_busy)

    def on_busy(self, busy):
        for b in self.run_buttons:
            b.setEnabled(not busy)

    def browse_into(self, edit, caption, filt, save=False, directory=False):
        start = edit.text().strip() or self.app.video() or HERE
        start = os.path.dirname(start) if os.path.isfile(start) else start
        if directory:
            path = QFileDialog.getExistingDirectory(self, caption, start)
        elif save:
            path, _ = QFileDialog.getSaveFileName(self, caption, edit.text() or start, filt)
        else:
            path, _ = QFileDialog.getOpenFileName(self, caption, start, filt)
        if path:
            edit.setText(path)
        return path


def path_row(edit, button):
    box = QWidget()
    lay = QHBoxLayout(box)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(6)
    lay.addWidget(edit, 1)
    lay.addWidget(button)
    return box


def make_form(parent):
    """A form layout whose fields fill the width (the default centers them)."""
    form = QFormLayout(parent)
    form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
    form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
    form.setFormAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
    return form


def hint(text):
    label = QLabel(text)
    label.setWordWrap(True)
    label.setStyleSheet("color: #666; font-size: 11px;")
    return label


# ------------------------------------------------------------------ record
class RecordTab(Tab):
    """record.py / recordprompt.py — capture a window or the entire screen."""

    SIZES = ["1280x720", "1920x1080", "1440x900", "1600x900", "1024x768"]

    def __init__(self, app):
        super().__init__(app)
        layout = QVBoxLayout(self)

        picker = QGroupBox("What to record")
        pv = QVBoxLayout(picker)
        self.screen_cb = QCheckBox("entire screen (main display) instead of one window")
        self.screen_cb.toggled.connect(self._update_source)
        pv.addWidget(self.screen_cb)
        top = QHBoxLayout()
        self.filter_edit = QLineEdit()
        self.filter_edit.setPlaceholderText("filter by app or title (e.g. safari)")
        self.filter_edit.returnPressed.connect(self.refresh)
        self.refresh_btn = QPushButton("Refresh")
        self.refresh_btn.clicked.connect(self.refresh)
        top.addWidget(QLabel("Filter:"))
        top.addWidget(self.filter_edit, 1)
        top.addWidget(self.refresh_btn)
        pv.addLayout(top)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["App", "Window", "Size", "Space"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.table.setMinimumHeight(130)
        self.table.itemSelectionChanged.connect(self._selection_changed)
        pv.addWidget(self.table, 1)
        pv.addWidget(hint("Windows on other Spaces, in the Stage Manager strip or "
                          "minimized to the Dock (“stashed”) are listed too — the "
                          "chosen one is brought to the front before recording starts."))
        layout.addWidget(picker, 1)

        opts = QGroupBox("Recording")
        form = make_form(opts)
        self.size_combo = QComboBox()
        self.size_combo.setEditable(True)
        self.size_combo.addItems(self.SIZES)
        self.keep_size = QCheckBox("keep the window's current size")
        self.keep_size.toggled.connect(self._update_source)
        size_box = QWidget()
        sl = QHBoxLayout(size_box)
        sl.setContentsMargins(0, 0, 0, 0)
        sl.addWidget(self.size_combo)
        sl.addWidget(self.keep_size)
        sl.addStretch(1)
        form.addRow("Window size:", size_box)

        self.zoom_cb = QCheckBox("2× zoom that follows the mouse")
        self.zoom_cb.setChecked(True)
        form.addRow("Effects:", self.zoom_cb)

        self.prompter_cb = QCheckBox("teleprompter overlay (recordprompt.py)")
        self.prompter_cb.toggled.connect(self._prompter_toggled)
        form.addRow("", self.prompter_cb)

        self.script_edit = QLineEdit()
        self.script_edit.setPlaceholderText("talk.txt — blank line between chunks")
        self.script_btn = QPushButton("Browse…")
        self.script_btn.clicked.connect(
            lambda: self.browse_into(self.script_edit, "Teleprompter script",
                                     "Text (*.txt *.md);;All files (*)"))
        self.script_row = path_row(self.script_edit, self.script_btn)
        form.addRow("Script:", self.script_row)
        self.by_line_cb = QCheckBox("advance one line at a time (--lines)")
        form.addRow("", self.by_line_cb)

        self.out_edit = QLineEdit("window_recording.mp4")
        out_btn = QPushButton("Browse…")
        out_btn.clicked.connect(
            lambda: self.browse_into(self.out_edit, "Save recording as",
                                     VIDEO_FILTER, save=True))
        form.addRow("Output:", path_row(self.out_edit, out_btn))
        layout.addWidget(opts)

        buttons = QHBoxLayout()
        self.start_btn = QPushButton("Start recording")
        self.start_btn.clicked.connect(self.start)
        self.stop_btn = QPushButton("Stop and composite")
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self.app.stop_job)
        self.app.stop_sent.connect(lambda sent: self.stop_btn.setText(
            "Compositing… (click again to kill)" if sent else "Stop and composite"))
        buttons.addWidget(self.start_btn)
        buttons.addWidget(self.stop_btn)
        buttons.addStretch(1)
        layout.addLayout(buttons)
        layout.addWidget(hint(
            "Stop sends Ctrl-C: the captures are finalized and composited into the "
            "output file, which then becomes the project video. Screen Recording, "
            "Microphone and Camera permission belong to whichever app launched this "
            "GUI (your terminal), not to the scripts."))

        self.run_buttons = [self.start_btn, self.refresh_btn]
        self._prompter_toggled(False)
        self.refresh()

    def on_busy(self, busy):
        super().on_busy(busy)
        self.stop_btn.setEnabled(busy)

    def _update_source(self):
        """The window list and size only matter when recording one window."""
        one_window = not self.screen_cb.isChecked()
        self.filter_edit.setEnabled(one_window)
        self.table.setEnabled(one_window)
        self.keep_size.setEnabled(one_window)
        self.size_combo.setEnabled(one_window and not self.keep_size.isChecked())

    def _prompter_toggled(self, on):
        self.script_row.setEnabled(on)
        self.by_line_cb.setEnabled(on)

    def _selection_changed(self):
        win = self.selected_window()
        if win and self.keep_size.isChecked():
            self.size_combo.setEditText(f"{win['bounds'][2]}x{win['bounds'][3]}")

    def selected_window(self):
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return None
        item = self.table.item(rows[0].row(), 0)
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def refresh(self):
        argv = script_cmd("record.py") + ["--list-json"]
        filt = self.filter_edit.text().strip()
        if filt:
            argv.append(filt)
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            r = subprocess.run(argv, cwd=HERE, env=child_env(),
                               capture_output=True, text=True, timeout=600)
        except Exception as e:                       # uv missing, timeout, ...
            self.app.log.append_line(f"window list failed: {e}")
            return
        finally:
            QApplication.restoreOverrideCursor()
        payload = next((ln for ln in reversed(r.stdout.splitlines())
                        if ln.startswith("[")), None)
        if r.returncode != 0 or payload is None:
            self.app.log.append_line("could not list windows:")
            self.app.log.append_line((r.stdout + r.stderr).strip())
            return
        try:
            windows = json.loads(payload)
        except json.JSONDecodeError as e:
            self.app.log.append_line(f"window list: bad JSON ({e})")
            return
        self.table.setRowCount(0)
        for win in windows:
            row = self.table.rowCount()
            self.table.insertRow(row)
            w, h = win["bounds"][2], win["bounds"][3]
            if win.get("stashed"):       # Stage Manager strip / Dock: size unknown
                size, where = "—", "stashed"
            else:
                size = f"{w}×{h}"
                where = "current" if win["onscreen"] else "other space"
            cells = [win["owner"], win["name"] or "—", size, where]
            for col, text in enumerate(cells):
                item = QTableWidgetItem(text)
                if col == 0:
                    item.setData(Qt.ItemDataRole.UserRole, win)
                self.table.setItem(row, col, item)
        self.table.resizeColumnsToContents()
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        if windows:
            self.table.selectRow(0)
        self.app.status.showMessage(f"{len(windows)} window(s)", 4000)

    def start(self):
        whole_screen = self.screen_cb.isChecked()
        win = None if whole_screen else self.selected_window()
        if whole_screen:
            what = "entire screen"
        else:
            what = f"{win['owner']} — {win['name']}" if win else "no window selected"
        self.app.log.append_line(f"[Start clicked: {what}]")
        if not whole_screen and not win:
            QMessageBox.warning(self, "No window", "Pick a window to record.")
            return
        prompter = self.prompter_cb.isChecked()
        script_path = self.script_edit.text().strip()
        if prompter and not os.path.isfile(script_path):
            QMessageBox.warning(self, "No script",
                                "The teleprompter needs a script file.")
            return
        out = self.out_edit.text().strip() or "window_recording.mp4"

        argv = script_cmd("recordprompt.py" if prompter else "record.py")
        if prompter:
            argv += ["--script", script_path]
            if self.by_line_cb.isChecked():
                argv.append("--lines")
        if whole_screen:
            argv.append("--screen")
        else:
            argv += ["--window-id", str(win["id"])]
            if self.keep_size.isChecked():
                argv.append("--keep-size")
            else:
                size = self.size_combo.currentText().strip()
                if re.fullmatch(r"\d+x\d+", size):
                    argv.append(size)
        if not self.zoom_cb.isChecked():
            argv.append("--no-zoom")
        argv += ["--output", out]

        self._pending_output = out if os.path.isabs(out) else os.path.join(HERE, out)
        self.app.run(argv, on_done=self._finished, label="recording — Stop to finish")

    def _finished(self, rc):
        if rc == 0 and os.path.exists(self._pending_output):
            self.app.set_video(self._pending_output)
            self.app.log.append_line(f"project video is now {self._pending_output}")


# -------------------------------------------------------------- transcribe
class TranscribeTab(Tab):
    """generate_subs.py — whisper-timestamped, then a styled .ass."""

    def __init__(self, app):
        super().__init__(app)
        layout = QVBoxLayout(self)

        whisper = QGroupBox("Transcription")
        wf = make_form(whisper)
        self.model = QComboBox()
        self.model.setEditable(True)
        self.model.addItems(["tiny", "base", "small", "medium", "large-v3"])
        self.model.setCurrentText("medium")
        wf.addRow("Model:", self.model)
        self.lang = QComboBox()
        self.lang.setEditable(True)
        self.lang.addItems(["auto", "en", "fr", "es", "de", "it", "pt", "nl", "ja"])
        wf.addRow("Language:", self.lang)
        self.device = QComboBox()
        self.device.addItems(["cpu", "mps", "cuda"])
        wf.addRow("Device:", self.device)
        self.vad = QComboBox()
        self.vad.addItems(["off", "auditok", "silero"])
        wf.addRow("Voice activity:", self.vad)
        wf.addRow("", hint("VAD segments on detected speech — fixes smeared timings "
                           "around long pauses and dropped trailing speech."))
        layout.addWidget(whisper)

        style = QGroupBox("Karaoke style")
        sf = make_form(style)
        self.mode = QComboBox()
        self.mode.addItems(["word", "sweep"])
        sf.addRow("Highlight mode:", self.mode)
        self.preset = QComboBox()
        self.preset.addItems(["yellow", "cyan", "green", "pink", "orange"])
        sf.addRow("Color preset:", self.preset)
        self.font = QLineEdit("Helvetica Neue")
        sf.addRow("Font:", self.font)
        self.fontsize = QSpinBox()
        self.fontsize.setRange(8, 300)
        self.fontsize.setValue(64)
        self.outline = QDoubleSpinBox()
        self.outline.setRange(0, 20)
        self.outline.setSingleStep(0.5)
        self.outline.setValue(3.0)
        self.shadow = QDoubleSpinBox()
        self.shadow.setRange(0, 20)
        self.shadow.setSingleStep(0.5)
        self.shadow.setValue(1.5)
        self.margin_v = QSpinBox()
        self.margin_v.setRange(0, 800)
        self.margin_v.setValue(70)
        sizes = QWidget()
        sl = QHBoxLayout(sizes)
        sl.setContentsMargins(0, 0, 0, 0)
        for label, w in (("size", self.fontsize), ("outline", self.outline),
                         ("shadow", self.shadow), ("bottom margin", self.margin_v)):
            sl.addWidget(QLabel(label))
            sl.addWidget(w)
        sl.addStretch(1)
        sf.addRow("Metrics:", sizes)

        self.max_chars = QSpinBox()
        self.max_chars.setRange(8, 200)
        self.max_chars.setValue(38)
        self.max_words = QSpinBox()
        self.max_words.setRange(1, 40)
        self.max_words.setValue(9)
        self.max_gap = QDoubleSpinBox()
        self.max_gap.setRange(0.05, 10.0)
        self.max_gap.setSingleStep(0.1)
        self.max_gap.setValue(0.7)
        breaks = QWidget()
        bl = QHBoxLayout(breaks)
        bl.setContentsMargins(0, 0, 0, 0)
        for label, w in (("max chars", self.max_chars), ("max words", self.max_words),
                         ("pause (s) forcing a break", self.max_gap)):
            bl.addWidget(QLabel(label))
            bl.addWidget(w)
        bl.addStretch(1)
        sf.addRow("Line breaks:", breaks)
        layout.addWidget(style)

        buttons = QHBoxLayout()
        self.run_btn = QPushButton("Transcribe → .ass")
        self.run_btn.clicked.connect(self.transcribe)
        self.rebuild_btn = QPushButton("Rebuild .ass from words.json")
        self.rebuild_btn.clicked.connect(self.rebuild)
        buttons.addWidget(self.run_btn)
        buttons.addWidget(self.rebuild_btn)
        buttons.addStretch(1)
        layout.addLayout(buttons)
        layout.addWidget(hint(
            "Transcribing writes both the .ass and the flat <video>.words.json used "
            "by the Review tab. Rebuilding re-renders the .ass from those (corrected) "
            "words without transcribing again — restyle a finished video in seconds."))
        layout.addStretch(1)
        self.run_buttons = [self.run_btn, self.rebuild_btn]

    def build_argv(self, video, ass, from_words=None):
        argv = script_cmd("generate_subs.py") + [video]
        if ass:
            argv += ["-o", ass]
        if from_words:
            argv += ["--from-words", from_words]
        else:
            argv += ["--model", self.model.currentText().strip(),
                     "--device", self.device.currentText()]
            lang = self.lang.currentText().strip()
            if lang and lang != "auto":
                argv += ["--lang", lang]
            if self.vad.currentText() != "off":
                argv += ["--vad", self.vad.currentText()]
        argv += [
            "--mode", self.mode.currentText(),
            "--preset", self.preset.currentText(),
            "--font", self.font.text().strip() or "Helvetica Neue",
            "--fontsize", str(self.fontsize.value()),
            "--outline", str(self.outline.value()),
            "--shadow", str(self.shadow.value()),
            "--margin-v", str(self.margin_v.value()),
            "--max-chars", str(self.max_chars.value()),
            "--max-words", str(self.max_words.value()),
            "--max-gap", str(self.max_gap.value()),
        ]
        return argv

    def transcribe(self):
        video = self.app.require_video()
        if not video:
            return
        self.app.run(self.build_argv(video, self.app.ass()),
                     on_done=self._done, label="transcribing…")

    def rebuild(self):
        video = self.app.require_video()
        if not video:
            return
        words = self.app.words()
        if not os.path.exists(words):
            QMessageBox.warning(self, "No word timings",
                                f"{words} does not exist — transcribe first.")
            return
        self.app.run(self.build_argv(video, self.app.ass(), from_words=words),
                     on_done=self._done, label="rebuilding subtitles…")

    def _done(self, rc):
        if rc == 0:
            self.app.subtitles_tab.load(self.app.ass(), quiet=True)
            self.app.review_tab.load(self.app.words(), quiet=True)


# ------------------------------------------------------------------ review
class GrokThread(QThread):
    finished_with = Signal(object, str, str)   # lines, note, error

    def __init__(self, lines, key, parent=None):
        super().__init__(parent)
        self.lines, self.key = lines, key

    def run(self):
        try:
            lines, note = grok_correct(self.lines, self.key)
            self.finished_with.emit(lines, note or "", "")
        except Exception as e:                    # network, auth, quota, ...
            self.finished_with.emit(None, "", str(e))


class ReviewTab(Tab):
    """review_subs.py, in-process: fix misheard words, keep the timings."""

    def __init__(self, app):
        super().__init__(app)
        self.words, self.groups, self.original_body = [], [], ""
        self.path = ""
        self.grok_thread = None
        layout = QVBoxLayout(self)

        self.banner = QFrame()
        self.banner.setStyleSheet(
            "QFrame { background: #FFF3BF; border: 1px solid #E5C77B; "
            "border-radius: 6px; }")
        bl = QHBoxLayout(self.banner)
        self.banner_label = QLabel("Pipeline paused for review.")
        self.banner_label.setStyleSheet("border: none; color: #6B4E00;")
        bl.addWidget(self.banner_label, 1)
        self.continue_btn = QPushButton("Save and continue")
        self.continue_btn.clicked.connect(lambda: self.app.pipeline_tab.resume(True))
        self.skip_btn = QPushButton("Skip review")
        self.skip_btn.clicked.connect(lambda: self.app.pipeline_tab.resume(False))
        self.cancel_btn = QPushButton("Cancel pipeline")
        self.cancel_btn.clicked.connect(lambda: self.app.pipeline_tab.cancel())
        for b in (self.continue_btn, self.skip_btn, self.cancel_btn):
            b.setStyleSheet("border: none;")
            bl.addWidget(b)
        self.banner.hide()
        layout.addWidget(self.banner)

        top = QHBoxLayout()
        self.path_edit = QLineEdit()
        self.path_edit.setPlaceholderText("<video>.words.json")
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._browse)
        reload_btn = QPushButton("Reload")
        reload_btn.clicked.connect(lambda: self.load(self.path_edit.text().strip()))
        top.addWidget(QLabel("Word timings:"))
        top.addWidget(self.path_edit, 1)
        top.addWidget(browse)
        top.addWidget(reload_btn)
        layout.addLayout(top)

        self.note = QLabel("Fix any misheard words. Keep one subtitle per line — "
                           "a line whose word count you keep stays exactly in sync.")
        self.note.setWordWrap(True)
        self.note.setStyleSheet("color: #444; font-size: 12px;")
        layout.addWidget(self.note)

        self.editor = QPlainTextEdit()
        font = QFont("Menlo")
        if not font.exactMatch():
            font = QFont("Monaco")
        font.setPointSize(13)
        self.editor.setFont(font)
        self.editor.setTabChangesFocus(True)
        self.editor.textChanged.connect(self.refresh_highlight)
        layout.addWidget(self.editor, 1)

        self.status_label = QLabel()
        self.status_label.setStyleSheet("color: #555; font-size: 11px;")
        layout.addWidget(self.status_label)

        buttons = QHBoxLayout()
        self.grok_btn = QPushButton("Ask Grok 4.6")
        self.grok_btn.clicked.connect(self.ask_grok)
        self.revert_btn = QPushButton("Revert to Whisper")
        self.revert_btn.clicked.connect(self.revert)
        self.save_btn = QPushButton("Save word timings")
        self.save_btn.clicked.connect(lambda: self.save_words())
        self.save_rebuild_btn = QPushButton("Save and rebuild .ass")
        self.save_rebuild_btn.clicked.connect(self.save_and_rebuild)
        buttons.addWidget(self.grok_btn)
        buttons.addWidget(self.revert_btn)
        buttons.addStretch(1)
        buttons.addWidget(self.save_btn)
        buttons.addWidget(self.save_rebuild_btn)
        layout.addLayout(buttons)

        creds = find_credentials_file()
        layout.addWidget(hint(
            f"Grok 4.6 corrects the automated transcript while preserving the lines "
            f"(key: {creds})" if creds else
            "Add an xAI key to credentials.txt to enable the Grok 4.6 correction pass."))
        self.grok_btn.setEnabled(bool(creds))
        self.run_buttons = [self.save_rebuild_btn]

    # -- loading -----------------------------------------------------------
    def _browse(self):
        path = self.browse_into(self.path_edit, "Open word timings", JSON_FILTER)
        if path:
            self.load(path)

    def load(self, path, quiet=False):
        if not path or not os.path.exists(path):
            if not quiet:
                QMessageBox.warning(self, "No word timings",
                                    f"{path or '(nothing)'} does not exist.")
            return False
        try:
            with open(path, encoding="utf-8") as f:
                words = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            if not quiet:
                QMessageBox.critical(self, "Could not read", str(e))
            return False
        if not words:
            return False
        self.path = path
        self.path_edit.setText(path)
        self.words = words
        self.groups = group_words(words)
        self.original_body = transcript_text(self.groups)
        self.editor.setPlainText(self.original_body)
        self.note.setText(f"{len(self.groups)} subtitle line(s) from {len(words)} "
                          "words. Keep one subtitle per line — a line whose word "
                          "count you keep stays exactly in sync.")
        return True

    def revert(self):
        self.editor.setPlainText(self.original_body)

    # -- highlighting ------------------------------------------------------
    def refresh_highlight(self):
        original = self.original_body.split("\n") if self.original_body else []
        current = parse_edited_text(self.editor.toPlainText())
        changed = sum(1 for a, b in zip(original, current) if a != b)
        changed += abs(len(current) - len(original))
        bits = [f"{len(current)} line(s)"]
        if len(current) != len(original):
            bits.append(f"transcript had {len(original)}")
        bits.append(f"{changed} differ from Whisper" if changed else "matches Whisper")
        self.status_label.setText(" · ".join(bits))

        fmt = QTextCharFormat()
        fmt.setBackground(QColor("#FFF3BF"))
        fmt.setProperty(QTextFormat.Property.FullWidthSelection, True)
        extras = []
        block = self.editor.document().firstBlock()
        i = 0
        while block.isValid():
            text = block.text().strip()
            orig = original[i] if i < len(original) else None
            if text and text != orig:
                sel = QTextEdit.ExtraSelection()
                sel.format = fmt
                sel.cursor = QTextCursor(block)
                sel.cursor.select(QTextCursor.SelectionType.LineUnderCursor)
                extras.append(sel)
            i += 1
            block = block.next()
        self.editor.setExtraSelections(extras)

    # -- Grok --------------------------------------------------------------
    def ask_grok(self):
        if not self.groups:
            QMessageBox.warning(self, "Nothing to correct", "Load word timings first.")
            return
        creds = find_credentials_file(words_path=self.path or None)
        key = load_api_key(creds) if creds else None
        if not key:
            QMessageBox.warning(self, "No API key",
                                "credentials.txt has no xAI key.")
            return
        self.grok_btn.setEnabled(False)
        self.note.setText("Asking Grok 4.6 to correct the transcript…")
        self.app.log.append_line("[grok] correcting the transcript…")
        self.grok_thread = GrokThread(self.original_body.split("\n"), key, self)
        self.grok_thread.finished_with.connect(self._grok_done)
        self.grok_thread.start()

    def _grok_done(self, lines, note, error):
        self.grok_btn.setEnabled(True)
        if error:
            self.note.setText(f"Grok 4.6 failed ({error}) — keeping the Whisper text.")
            self.app.log.append_line(f"[grok] failed: {error}")
        elif lines:
            self.editor.setPlainText("\n".join(lines))
            self.note.setText(note + "  Highlighted lines differ from Whisper.")
            self.app.log.append_line(f"[grok] {note}")
        else:
            self.note.setText(note or "Grok returned nothing — keeping Whisper.")
        if self.app.pipeline_tab.waiting:
            self.banner_label.setText(
                "Pipeline paused: review the transcript, then continue. " + (note or ""))

    # -- saving ------------------------------------------------------------
    def save_words(self):
        if not self.groups:
            QMessageBox.warning(self, "Nothing to save", "Load word timings first.")
            return False
        lines = parse_edited_text(self.editor.toPlainText())
        if not lines:
            QMessageBox.warning(self, "Empty transcript",
                                "Nothing left to save — keeping the original.")
            return False
        if "\n".join(lines) == self.original_body:
            self.app.log.append_line("transcript unchanged — word timings kept as-is")
            return True
        new_words, how = remap(self.groups, lines)
        try:
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump(new_words, f, ensure_ascii=False, indent=1)
        except OSError as e:
            QMessageBox.critical(self, "Could not write", str(e))
            return False
        self.app.log.append_line(
            f"✓ applied edits ({how}) → {self.path} "
            f"({len(self.words)} → {len(new_words)} words)")
        self.load(self.path, quiet=True)
        return True

    def save_and_rebuild(self):
        if not self.save_words():
            return
        video = self.app.require_video()
        if not video:
            return
        argv = self.app.transcribe_tab.build_argv(video, self.app.ass(),
                                                  from_words=self.path)
        self.app.run(argv, on_done=lambda rc: rc == 0 and
                     self.app.subtitles_tab.load(self.app.ass(), quiet=True),
                     label="rebuilding subtitles…")


# --------------------------------------------------------------- subtitles
class SubtitlesTab(Tab):
    """Direct .ass editing: add, retime, restyle or delete events."""

    COLS = ["Start", "End", "Style", "Text (with tags)", "Spoken words"]

    def __init__(self, app):
        super().__init__(app)
        self.subs = None
        self.events = []
        self.path = ""
        self._loading = False
        layout = QVBoxLayout(self)

        top = QHBoxLayout()
        self.path_edit = QLineEdit()
        self.path_edit.setPlaceholderText("<video>.ass")
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._browse)
        load_btn = QPushButton("Load")
        load_btn.clicked.connect(lambda: self.load(self.path_edit.text().strip()))
        top.addWidget(QLabel("Subtitles:"))
        top.addWidget(self.path_edit, 1)
        top.addWidget(browse)
        top.addWidget(load_btn)
        layout.addLayout(top)

        self.info = QLabel("No subtitle file loaded.")
        self.info.setStyleSheet("color: #555; font-size: 11px;")
        layout.addWidget(self.info)

        self.table = QTableWidget(0, len(self.COLS))
        self.table.setHorizontalHeaderLabels(self.COLS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.table.itemChanged.connect(self._item_changed)
        layout.addWidget(self.table, 1)

        row = QHBoxLayout()
        for label, slot in (("Add event", self.add_event),
                            ("Duplicate", self.duplicate_event),
                            ("Delete", self.delete_events)):
            b = QPushButton(label)
            b.clicked.connect(slot)
            row.addWidget(b)
        row.addSpacing(20)
        row.addWidget(QLabel("Shift by"))
        self.shift_ms = QSpinBox()
        self.shift_ms.setRange(-600000, 600000)
        self.shift_ms.setSingleStep(50)
        self.shift_ms.setValue(100)
        self.shift_ms.setSuffix(" ms")
        row.addWidget(self.shift_ms)
        shift_sel = QPushButton("selected")
        shift_sel.clicked.connect(lambda: self.shift(False))
        shift_all = QPushButton("all")
        shift_all.clicked.connect(lambda: self.shift(True))
        row.addWidget(shift_sel)
        row.addWidget(shift_all)
        row.addStretch(1)
        self.save_btn = QPushButton("Save")
        self.save_btn.clicked.connect(lambda: self.save())
        save_as = QPushButton("Save as…")
        save_as.clicked.connect(self.save_as)
        row.addWidget(self.save_btn)
        row.addWidget(save_as)
        layout.addLayout(row)
        layout.addWidget(hint(
            "Times are H:MM:SS.mmm (2:03.5 and 3.25 work too). Karaoke override tags "
            "live inside the text — in 'word' mode each event repeats the whole line "
            "with one word colored, so edit the same word in the neighbouring events "
            "too, or fix the text in the Review tab and rebuild instead."))

    def _browse(self):
        path = self.browse_into(self.path_edit, "Open subtitles", ASS_FILTER)
        if path:
            self.load(path)

    def load(self, path, quiet=False):
        if not path or not os.path.exists(path):
            if not quiet:
                QMessageBox.warning(self, "No subtitles",
                                    f"{path or '(nothing)'} does not exist.")
            return False
        try:
            subs = pysubs2.load(path)
        except Exception as e:
            if not quiet:
                QMessageBox.critical(self, "Could not read", str(e))
            return False
        self.subs, self.path = subs, path
        self.events = list(subs.events)
        self.path_edit.setText(path)
        self._fill_table()
        styles = ", ".join(subs.styles) or "—"
        res = f"{subs.info.get('PlayResX', '?')}×{subs.info.get('PlayResY', '?')}"
        self.info.setText(f"{len(self.events)} event(s) · styles: {styles} · "
                          f"PlayRes {res} · {path}")
        return True

    def _fill_table(self):
        self._loading = True
        self.table.setRowCount(0)
        for ev in self.events:
            self._append_row(ev)
        self._loading = False
        self.table.resizeColumnsToContents()
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)

    def _append_row(self, ev, at=None):
        row = self.table.rowCount() if at is None else at
        self.table.insertRow(row)
        values = [ms_to_str(ev.start), ms_to_str(ev.end), ev.style, ev.text,
                  strip_tags(ev.text)]
        for col, text in enumerate(values):
            item = QTableWidgetItem(text)
            if col == 4:
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                item.setForeground(QColor("#666"))
            self.table.setItem(row, col, item)

    def _item_changed(self, item):
        if self._loading or item.column() != 3:
            return
        self._loading = True
        preview = self.table.item(item.row(), 4)
        if preview:
            preview.setText(strip_tags(item.text()))
        self._loading = False

    def _selected_rows(self):
        return sorted({i.row() for i in self.table.selectedIndexes()})

    def add_event(self):
        if self.subs is None:
            QMessageBox.warning(self, "No subtitles", "Load an .ass file first.")
            return
        rows = self._selected_rows()
        at = rows[-1] + 1 if rows else self.table.rowCount()
        prev = self.events[at - 1] if at > 0 else None
        start = prev.end if prev else 0
        style = prev.style if prev else (next(iter(self.subs.styles), "Default"))
        ev = pysubs2.SSAEvent(start=start, end=start + 2000, style=style, text="")
        self.events.insert(at, ev)
        self._loading = True
        self._append_row(ev, at)
        self._loading = False
        self.table.selectRow(at)
        self.table.editItem(self.table.item(at, 3))

    def duplicate_event(self):
        rows = self._selected_rows()
        if not rows:
            return
        for offset, row in enumerate(rows):
            src = self.events[row + offset]
            ev = pysubs2.SSAEvent(start=src.start, end=src.end, style=src.style,
                                  text=src.text)
            self.events.insert(row + offset + 1, ev)
            self._loading = True
            self._append_row(ev, row + offset + 1)
            self._loading = False

    def delete_events(self):
        rows = self._selected_rows()
        for row in reversed(rows):
            self.table.removeRow(row)
            del self.events[row]

    def shift(self, everything):
        rows = range(self.table.rowCount()) if everything else self._selected_rows()
        delta = self.shift_ms.value()
        self._loading = True
        for row in rows:
            for col in (0, 1):
                item = self.table.item(row, col)
                try:
                    item.setText(ms_to_str(max(0, str_to_ms(item.text()) + delta)))
                except ValueError:
                    pass
        self._loading = False

    def _collect(self):
        """Table -> events; returns False (and complains) on a bad timestamp."""
        for row in range(self.table.rowCount()):
            ev = self.events[row]
            try:
                start = str_to_ms(self.table.item(row, 0).text())
                end = str_to_ms(self.table.item(row, 1).text())
            except ValueError as e:
                QMessageBox.warning(self, "Bad timestamp", f"Row {row + 1}: {e}")
                return False
            ev.start, ev.end = start, end
            ev.style = self.table.item(row, 2).text().strip() or ev.style
            ev.text = self.table.item(row, 3).text()
        return True

    def save(self, path=None):
        if self.subs is None:
            QMessageBox.warning(self, "No subtitles", "Load an .ass file first.")
            return False
        if not self._collect():
            return False
        path = path or self.path
        self.subs.events = list(self.events)
        self.subs.sort()
        try:
            self.subs.save(path)
        except Exception as e:
            QMessageBox.critical(self, "Could not write", str(e))
            return False
        self.app.log.append_line(f"✓ wrote {path} ({len(self.subs.events)} events)")
        self.load(path, quiet=True)
        return True

    def save_as(self):
        path, _ = QFileDialog.getSaveFileName(self, "Save subtitles as",
                                              self.path or self.app.ass(), ASS_FILTER)
        if path and self.save(path):
            self.app.set_ass(path)


# -------------------------------------------------------------------- burn
class BurnTab(Tab):
    """burn_subs.py — libass render, trimmed to the spoken range."""

    def __init__(self, app):
        super().__init__(app)
        layout = QVBoxLayout(self)

        out_box = QGroupBox("Output")
        of = make_form(out_box)
        self.out_edit = QLineEdit()
        self.out_edit.setPlaceholderText("<video>_subbed.mp4")
        out_btn = QPushButton("Browse…")
        out_btn.clicked.connect(
            lambda: self.browse_into(self.out_edit, "Save video as",
                                     VIDEO_FILTER, save=True))
        of.addRow("File:", path_row(self.out_edit, out_btn))
        self.crf = QSpinBox()
        self.crf.setRange(0, 51)
        self.crf.setValue(18)
        self.x264 = QComboBox()
        self.x264.addItems(["ultrafast", "superfast", "veryfast", "faster", "fast",
                            "medium", "slow", "slower", "veryslow"])
        self.x264.setCurrentText("medium")
        quality = QWidget()
        ql = QHBoxLayout(quality)
        ql.setContentsMargins(0, 0, 0, 0)
        ql.addWidget(QLabel("CRF (lower = better)"))
        ql.addWidget(self.crf)
        ql.addWidget(QLabel("x264 preset"))
        ql.addWidget(self.x264)
        ql.addStretch(1)
        of.addRow("Quality:", quality)
        self.overwrite = QCheckBox("overwrite an existing file (-y)")
        self.overwrite.setChecked(True)
        of.addRow("", self.overwrite)
        layout.addWidget(out_box)

        trim_box = QGroupBox("Trimming")
        tf = make_form(trim_box)
        self.trim = QCheckBox("trim to the spoken range")
        self.trim.setChecked(True)
        self.trim.toggled.connect(self._trim_toggled)
        tf.addRow("", self.trim)
        self.exact_start = QCheckBox("start exactly at the first word "
                                     "(don't snap to where the audio begins)")
        self.exact_end = QCheckBox("cut exactly at the last word "
                                   "(don't extend to the next silence)")
        tf.addRow("", self.exact_start)
        tf.addRow("", self.exact_end)
        self.pad = QDoubleSpinBox()
        self.pad.setRange(0, 10)
        self.pad.setSingleStep(0.05)
        self.pad.setValue(0.1)
        self.pad.setSuffix(" s")
        self.noise = QLineEdit()
        self.noise.setPlaceholderText("auto (from the file's peak level), e.g. -30dB")
        edges = QWidget()
        el = QHBoxLayout(edges)
        el.setContentsMargins(0, 0, 0, 0)
        el.addWidget(QLabel("pad"))
        el.addWidget(self.pad)
        el.addWidget(QLabel("silence threshold"))
        el.addWidget(self.noise, 1)
        tf.addRow("Edges:", edges)
        layout.addWidget(trim_box)

        adv = QGroupBox("Rendering")
        af = make_form(adv)
        self.fonts_dir = QLineEdit()
        self.fonts_dir.setPlaceholderText("extra font directory for libass (optional)")
        fonts_btn = QPushButton("Browse…")
        fonts_btn.clicked.connect(
            lambda: self.browse_into(self.fonts_dir, "Font directory", "",
                                     directory=True))
        af.addRow("Fonts:", path_row(self.fonts_dir, fonts_btn))
        self.ffmpeg = QLineEdit()
        self.ffmpeg.setPlaceholderText("auto — /opt/homebrew/opt/ffmpeg-full/bin/ffmpeg")
        ff_btn = QPushButton("Browse…")
        ff_btn.clicked.connect(
            lambda: self.browse_into(self.ffmpeg, "ffmpeg binary", "All files (*)"))
        af.addRow("ffmpeg:", path_row(self.ffmpeg, ff_btn))
        af.addRow("", hint("The regular Homebrew ffmpeg has no libass and cannot burn "
                           "subtitles — install ffmpeg-full."))
        layout.addWidget(adv)

        buttons = QHBoxLayout()
        self.run_btn = QPushButton("Burn subtitles into the video")
        self.run_btn.clicked.connect(self.burn)
        self.open_btn = QPushButton("Open result")
        self.open_btn.setEnabled(False)
        self.open_btn.clicked.connect(self._open_result)
        buttons.addWidget(self.run_btn)
        buttons.addWidget(self.open_btn)
        buttons.addStretch(1)
        layout.addLayout(buttons)
        layout.addStretch(1)
        self.run_buttons = [self.run_btn]
        self._last_output = ""

    def _trim_toggled(self, on):
        for w in (self.exact_start, self.exact_end, self.pad, self.noise):
            w.setEnabled(on)

    def output_for(self, video):
        return self.out_edit.text().strip() or swap_ext(video, "_subbed.mp4")

    def build_argv(self, video, ass, out=None):
        argv = script_cmd("burn_subs.py") + [video, ass,
                                             "-o", out or self.output_for(video),
                                             "--crf", str(self.crf.value()),
                                             "--preset", self.x264.currentText()]
        if not self.trim.isChecked():
            argv.append("--no-trim")
        else:
            if self.exact_start.isChecked():
                argv.append("--exact-start")
            if self.exact_end.isChecked():
                argv.append("--exact-end")
            argv += ["--pad", str(self.pad.value())]
            if self.noise.text().strip():
                argv += ["--noise", self.noise.text().strip()]
        if self.fonts_dir.text().strip():
            argv += ["--fonts-dir", self.fonts_dir.text().strip()]
        if self.ffmpeg.text().strip():
            argv += ["--ffmpeg", self.ffmpeg.text().strip()]
        if self.overwrite.isChecked():
            argv.append("-y")
        return argv

    def burn(self):
        video = self.app.require_video()
        if not video:
            return
        ass = self.app.ass()
        if not os.path.exists(ass):
            QMessageBox.warning(self, "No subtitles",
                                f"{ass} does not exist — transcribe first.")
            return
        self._last_output = self.output_for(video)
        self.app.run(self.build_argv(video, ass, self._last_output),
                     on_done=self._done, label="burning subtitles…")

    def _done(self, rc):
        self.open_btn.setEnabled(rc == 0 and os.path.exists(self._last_output))

    def _open_result(self):
        if self._last_output and os.path.exists(self._last_output):
            subprocess.run(["open", self._last_output], check=False)


# ---------------------------------------------------------------- pipeline
class PipelineTab(Tab):
    """karaoke.sh, with the review pause landing on the Review tab."""

    def __init__(self, app):
        super().__init__(app)
        self.waiting = False
        self._active = False
        layout = QVBoxLayout(self)

        box = QGroupBox("Run the whole pipeline")
        form = make_form(box)
        self.grok_cb = QCheckBox("let Grok 4.6 correct the transcript first")
        self.grok_cb.setChecked(bool(find_credentials_file()))
        self.grok_cb.setEnabled(bool(find_credentials_file()))
        self.review_cb = QCheckBox("pause on the Review tab before burning")
        self.review_cb.setChecked(True)
        form.addRow("Review:", self.grok_cb)
        form.addRow("", self.review_cb)
        form.addRow("", hint("Transcription options come from the Transcribe tab, "
                             "render options from the Burn tab."))
        layout.addWidget(box)

        self.steps_label = QLabel(self._steps_text("idle"))
        self.steps_label.setStyleSheet("font-size: 13px;")
        layout.addWidget(self.steps_label)

        buttons = QHBoxLayout()
        self.run_btn = QPushButton("Run pipeline")
        self.run_btn.clicked.connect(self.start)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self.cancel)
        buttons.addWidget(self.run_btn)
        buttons.addWidget(self.cancel_btn)
        buttons.addStretch(1)
        layout.addLayout(buttons)
        layout.addStretch(1)
        self.run_buttons = [self.run_btn]

    def _steps_text(self, current):
        steps = [("transcribe", "1. transcribe the video"),
                 ("review", "2. review the transcript"),
                 ("rebuild", "3. rebuild the subtitles"),
                 ("burn", "4. burn them into the video")]
        out = []
        seen_current = False
        for key, label in steps:
            if key == current:
                seen_current = True
                out.append(f"▶ {label}")
            elif seen_current or current == "idle":
                out.append(f"   {label}")
            else:
                out.append(f"✓ {label}")
        if current == "done":
            out = [f"✓ {label}" for _, label in steps]
        return "\n".join(out)

    def _step(self, name):
        self.steps_label.setText(self._steps_text(name))

    def start(self):
        video = self.app.require_video()
        if not video:
            return
        self._active = True
        self.cancel_btn.setEnabled(True)
        self._step("transcribe")
        argv = self.app.transcribe_tab.build_argv(video, self.app.ass())
        self.app.run(argv, on_done=self._after_transcribe, label="pipeline: transcribing…")

    def _after_transcribe(self, rc):
        if not self._active:
            return
        if rc != 0:
            return self._fail("transcription failed")
        self.app.subtitles_tab.load(self.app.ass(), quiet=True)
        if not self.review_cb.isChecked():
            return self._burn()
        if not self.app.review_tab.load(self.app.words(), quiet=True):
            self.app.log.append_line("no word timings to review — burning as-is")
            return self._burn()
        self._step("review")
        self.waiting = True
        review = self.app.review_tab
        review.banner_label.setText(
            "Pipeline paused: fix any misheard words, then continue.")
        review.banner.show()
        self.app.tabs.setCurrentWidget(review)
        self.app.status.showMessage("pipeline paused — review the transcript")
        if self.grok_cb.isChecked():
            review.ask_grok()

    def resume(self, save):
        """Called from the Review tab banner: continue (save) or skip."""
        if not self.waiting:
            return
        review = self.app.review_tab
        if save:
            if not review.save_words():
                return
        self.waiting = False
        review.banner.hide()
        self._step("rebuild")
        video = self.app.video()
        argv = self.app.transcribe_tab.build_argv(video, self.app.ass(),
                                                  from_words=self.app.words())
        self.app.run(argv, on_done=self._after_rebuild, label="pipeline: rebuilding…")

    def _after_rebuild(self, rc):
        if not self._active:
            return
        if rc != 0:
            return self._fail("rebuilding the subtitles failed")
        self.app.subtitles_tab.load(self.app.ass(), quiet=True)
        self._burn()

    def _burn(self):
        self._step("burn")
        video = self.app.video()
        burn = self.app.burn_tab
        burn._last_output = burn.output_for(video)
        argv = burn.build_argv(video, self.app.ass(), burn._last_output)
        self.app.tabs.setCurrentWidget(burn)
        self.app.run(argv, on_done=self._after_burn, label="pipeline: burning…")

    def _after_burn(self, rc):
        if not self._active:
            return
        if rc != 0:
            return self._fail("burning failed")
        self._active = False
        self.cancel_btn.setEnabled(False)
        self._step("done")
        self.app.burn_tab._done(rc)
        self.app.status.showMessage(
            f"pipeline done → {self.app.burn_tab._last_output}", 10000)

    def _fail(self, why):
        self._active = False
        self.waiting = False
        self.app.review_tab.banner.hide()
        self.cancel_btn.setEnabled(False)
        self.steps_label.setText(f"pipeline stopped: {why}")
        self.app.status.showMessage(f"pipeline stopped: {why}", 10000)

    def cancel(self):
        if self.app.runner.running:
            self.app.stop_job()
        self._fail("cancelled")


# ----------------------------------------------------------------- window
class Studio(QMainWindow):
    busy_changed = Signal(bool)
    stop_sent = Signal(bool)     # True once Ctrl-C went out, False when idle again

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Karaoke Studio")
        self.resize(1080, 860)
        self._on_done = None
        self._stop_sent = False
        self._ass_auto = True
        self._words_auto = True

        self.runner = Runner(self)
        self.runner.chunk.connect(self._on_chunk)
        self.runner.done.connect(self._job_done)

        self.log = LogPane()
        self.status = self.statusBar()
        # Progress bar fed by the scripts' "\r"-updated lines ("burning  1:02 /
        # 3:40   28%  1.4x", "compositing ..."): shown while a job reports a %.
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setFixedWidth(220)
        self.progress.setTextVisible(True)
        self.progress.hide()
        self.status.addPermanentWidget(self.progress)

        root = QWidget()
        outer = QVBoxLayout(root)
        outer.addWidget(self._project_bar())

        split = QSplitter(Qt.Orientation.Vertical)
        self.tabs = QTabWidget()
        self.record_tab = RecordTab(self)
        self.transcribe_tab = TranscribeTab(self)
        self.review_tab = ReviewTab(self)
        self.subtitles_tab = SubtitlesTab(self)
        self.burn_tab = BurnTab(self)
        self.pipeline_tab = PipelineTab(self)
        for tab, name in ((self.record_tab, "Record"),
                          (self.transcribe_tab, "Transcribe"),
                          (self.review_tab, "Review"),
                          (self.subtitles_tab, "Subtitles"),
                          (self.burn_tab, "Burn"),
                          (self.pipeline_tab, "Pipeline")):
            self.tabs.addTab(tab, name)
        split.addWidget(self.tabs)

        log_box = QGroupBox("Log")
        lv = QVBoxLayout(log_box)
        lv.addWidget(self.log, 1)
        bar = QHBoxLayout()
        self.stop_btn = QPushButton("Stop (Ctrl-C)")
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self.stop_job)
        clear = QPushButton("Clear")
        clear.clicked.connect(self.log.clear)
        bar.addWidget(self.stop_btn)
        bar.addWidget(clear)
        bar.addStretch(1)
        lv.addLayout(bar)
        split.addWidget(log_box)
        split.setSizes([580, 260])
        outer.addWidget(split, 1)
        self.setCentralWidget(root)

        quit_action = QAction("Quit", self)
        quit_action.setShortcut(QKeySequence.StandardKey.Quit)
        quit_action.triggered.connect(self.close)
        self.addAction(quit_action)
        QShortcut(QKeySequence("Ctrl+."), self, self.stop_job)

        self.log.append_line(f"Karaoke Studio — scripts in {HERE}")
        self.log.append_line(f"uv: {UV}")

    # -- project bar -------------------------------------------------------
    def _project_bar(self):
        box = QGroupBox("Project")
        form = make_form(box)
        self.video_edit = QLineEdit()
        self.video_edit.setPlaceholderText("the video everything works on")
        self.video_edit.textChanged.connect(self._video_changed)
        vb = QPushButton("Browse…")
        vb.clicked.connect(self._browse_video)
        form.addRow("Video:", path_row(self.video_edit, vb))

        self.ass_edit = QLineEdit()
        self.ass_edit.textEdited.connect(lambda: setattr(self, "_ass_auto", False))
        ab = QPushButton("Browse…")
        ab.clicked.connect(self._browse_ass)
        form.addRow("Subtitles (.ass):", path_row(self.ass_edit, ab))

        self.words_edit = QLineEdit()
        self.words_edit.textEdited.connect(lambda: setattr(self, "_words_auto", False))
        wb = QPushButton("Browse…")
        wb.clicked.connect(self._browse_words)
        form.addRow("Word timings:", path_row(self.words_edit, wb))
        return box

    def _video_changed(self, text):
        if self._ass_auto:
            self.ass_edit.setText(swap_ext(text, ".ass"))
        if self._words_auto:
            self.words_edit.setText(swap_ext(text, ".words.json"))

    def _browse_video(self):
        start = os.path.dirname(self.video()) if self.video() else HERE
        path, _ = QFileDialog.getOpenFileName(self, "Choose video", start, VIDEO_FILTER)
        if path:
            self.set_video(path)

    def _browse_ass(self):
        start = self.ass() or HERE
        path, _ = QFileDialog.getOpenFileName(self, "Choose subtitles", start, ASS_FILTER)
        if path:
            self.set_ass(path)
            self.subtitles_tab.load(path, quiet=True)

    def _browse_words(self):
        start = self.words() or HERE
        path, _ = QFileDialog.getOpenFileName(self, "Choose word timings", start,
                                              JSON_FILTER)
        if path:
            self._words_auto = False
            self.words_edit.setText(path)
            self.review_tab.load(path, quiet=True)

    def video(self):
        return self.video_edit.text().strip()

    def ass(self):
        return self.ass_edit.text().strip() or swap_ext(self.video(), ".ass")

    def words(self):
        return self.words_edit.text().strip() or swap_ext(self.video(), ".words.json")

    def set_video(self, path):
        self._ass_auto = self._words_auto = True
        self.video_edit.setText(path)
        self.subtitles_tab.load(self.ass(), quiet=True)
        self.review_tab.load(self.words(), quiet=True)

    def set_ass(self, path):
        self._ass_auto = False
        self.ass_edit.setText(path)

    def require_video(self):
        video = self.video()
        if not video or not os.path.exists(video):
            QMessageBox.warning(self, "No video",
                                "Choose the project video first (top of the window).")
            return None
        return video

    # -- job plumbing ------------------------------------------------------
    def run(self, argv, on_done=None, label=None):
        if self.runner.running:
            QMessageBox.warning(self, "Busy",
                                "Another step is still running — stop it first.")
            return False
        self._on_done = on_done
        self.log.append_line("")
        self.log.append_line("$ " + " ".join(shlex.quote(a) for a in argv))
        self.runner.start(argv)
        self._set_busy(True)
        self.status.showMessage(label or "running…")
        return True

    def stop_job(self):
        if not self.runner.running:
            return
        if self._stop_sent:
            # A recording is finalizing/compositing after the first Ctrl-C;
            # another one would only cut that short.
            answer = QMessageBox.question(
                self, "Still finishing",
                "Ctrl-C was already sent and the step is still finishing "
                "(a recording is being composited).\n\nKill it anyway? "
                "The output file would be lost.")
            if answer == QMessageBox.StandardButton.Yes:
                self.log.append_line("[killing]")
                self.runner.send(signal.SIGTERM)
            return
        self._stop_sent = True
        self.stop_btn.setText("Finishing… (click again to kill)")
        self.stop_sent.emit(True)
        self.log.append_line("[sending Ctrl-C]")
        self.runner.send(signal.SIGINT)

    PROGRESS_RE = re.compile(r"(\d{1,3})%")

    def _on_chunk(self, text, transient):
        self.log.append_line(text, transient)
        if transient and text.strip():   # progress lines (compositing, burning)
            self.status.showMessage(text.strip())
            m = self.PROGRESS_RE.search(text)
            if m:
                self.progress.setValue(min(int(m.group(1)), 100))
                self.progress.show()

    def _job_done(self, rc):
        self.progress.hide()
        self.progress.reset()
        self.log.append_line(f"[exit {rc}]" if rc else "[done]")
        self._set_busy(False)
        self.status.showMessage("done" if rc == 0 else f"failed (exit {rc})", 8000)
        callback, self._on_done = self._on_done, None
        if callback:
            callback(rc)

    def _set_busy(self, busy):
        self._stop_sent = False
        self.stop_btn.setText("Stop (Ctrl-C)")
        self.stop_btn.setEnabled(busy)
        self.stop_sent.emit(False)
        self.busy_changed.emit(busy)

    def closeEvent(self, event):
        if self.runner.running:
            answer = QMessageBox.question(
                self, "Still running",
                "A step is still running. Stop it and quit?")
            if answer != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            self.runner.send(signal.SIGINT)
        event.accept()


def main():
    app = QApplication(sys.argv)
    def excepthook(kind, value, tb):  # show slot errors in the log, not just stderr
        text = "".join(traceback.format_exception(kind, value, tb))
        sys.stderr.write(text)
        for w in app.topLevelWidgets():
            if isinstance(w, Studio):
                w.log.append_line(text.rstrip())
    sys.excepthook = excepthook
    app.setApplicationName("Karaoke Studio")
    win = Studio()
    win.show()
    win.raise_()
    win.activateWindow()
    if sys.platform == "darwin":
        # Qt windows open behind the terminal that launched them.
        subprocess.run(
            ["osascript", "-e",
             f'tell application "System Events" to set frontmost of every process '
             f'whose unix id is {os.getpid()} to true'],
            check=False, capture_output=True)
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
