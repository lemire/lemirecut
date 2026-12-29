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
Karaoke Studio — the app: record, transcribe, review and burn in one window.

    ./install_app.sh                # once: installs "Karaoke Studio.app"
    uv run scripts/karaoke_gui.py   # or straight from a terminal

Pages:
  Record      pick a window or the entire screen (with or without the teleprompter overlay) and
              record it — record.py / recordprompt.py
  Pipeline    all of the steps below in order, unattended; can pause for a review
  Transcribe  whisper-timestamped -> karaoke .ass (+ .words.json) with every
              styling flag exposed — generate_subs.py
  Review      fix misheard words, optionally with Grok 4.6 first; corrections
              are remapped onto the original timings — review_subs.py
  Subtitles   open the .ass and add / edit / delete / retime events directly
  Burn        render the subtitles into the video, trimmed to the spoken
              range — burn_subs.py

The command-line scripts stay the source of truth: each tab shells out to them
and streams their output into the log (Stop sends Ctrl-C, which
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
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))   # the scripts
ROOT = os.path.dirname(HERE)      # the project: recordings land here
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import pysubs2
from PySide6.QtCore import QObject, QSettings, QSize, Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QAction, QColor, QDesktopServices, QFont, QIcon, QKeySequence, QShortcut, QTextCharFormat,
    QTextCursor, QTextFormat,
)
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QDoubleSpinBox,
    QFileDialog, QFormLayout, QFrame, QGroupBox, QHBoxLayout, QHeaderView,
    QLabel, QLineEdit, QListWidget, QListWidgetItem, QMainWindow, QMessageBox, QPlainTextEdit, QPushButton,
    QProgressBar, QSpinBox, QSplitter, QTableWidget, QTableWidgetItem, QTabWidget,
    QTextEdit, QVBoxLayout, QWidget,
)

# review_subs owns the transcript<->timings logic; reuse it rather than
# reimplementing the remapping (and the Grok prompt) here.
import karaoke_theme as theme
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


def grok_key(words_path=None):
    """The xAI key as (key, None), or (None, why there isn't one)."""
    creds = find_credentials_file(words_path=words_path)
    if not creds:
        return None, "there is no credentials.txt"
    try:
        key = load_api_key(creds)
    except (OSError, UnicodeDecodeError) as e:
        return None, f"credentials.txt can't be read ({e})"
    return (key, None) if key else (None, "credentials.txt has no key in it")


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


def ask(parent, title, text, info, buttons):
    """Modal question; returns the label clicked, or None for Cancel/Escape.
    `buttons` is a list of (label, role); the first one is the default."""
    box = QMessageBox(QMessageBox.Icon.Warning, title, text, parent=parent)
    box.setInformativeText(info)
    made = {box.addButton(label, role): label for label, role in buttons}
    cancel = box.addButton(QMessageBox.StandardButton.Cancel)
    box.setDefaultButton(next(iter(made)))
    box.setEscapeButton(cancel)
    box.exec()
    return made.get(box.clickedButton())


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

    def start(self, argv, cwd=ROOT):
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


class WebcamWindow:
    """campreview.py on its own: the webcam, live, before a recording."""

    def __init__(self):
        self.proc = None

    def start(self, beside):
        if self.proc is not None and self.proc.poll() is None:
            return
        try:
            self.proc = subprocess.Popen(
                script_cmd("campreview.py")
                + ["--beside", ",".join(str(v) for v in beside.getRect()),
                   "--parent", str(os.getpid())],
                cwd=ROOT, env=child_env(), stdin=subprocess.DEVNULL,
                start_new_session=True)
        except OSError:                # no uv: the rest of the app says so
            self.proc = None

    def stop(self):
        """Returns once the camera is free for a recording."""
        proc, self.proc = self.proc, None
        if proc is None or proc.poll() is not None:
            return
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(proc.pid, sig)
                proc.wait(timeout=4)
                return
            except subprocess.TimeoutExpired:
                continue
            except (ProcessLookupError, PermissionError):
                return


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
        start = edit.text().strip() or self.app.video() or ROOT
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
    form.setHorizontalSpacing(12)
    form.setVerticalSpacing(9)
    return form


def button(text, slot, kind=None):
    """kind: "primary" (the page's main action), "danger" or "flat"."""
    b = QPushButton(text)
    b.clicked.connect(lambda: slot())
    if kind:
        b.setProperty("kind", kind)
    return b


def hint(text):
    label = QLabel(text)
    label.setWordWrap(True)
    label.setProperty("role", "dim")
    return label


# ------------------------------------------------------------------ record
class RecordTab(Tab):
    """record.py / recordprompt.py — capture a window or the entire screen."""

    SIZES = ["1280x720", "1920x1080", "1440x900", "1600x900", "1024x768"]

    def __init__(self, app):
        super().__init__(app)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        picker = QGroupBox("What to record")
        pv = QVBoxLayout(picker)
        self.screen_cb = QCheckBox("Entire screen (main display) instead of one window")
        self.screen_cb.toggled.connect(self._update_source)
        pv.addWidget(self.screen_cb)
        top = QHBoxLayout()
        self.filter_edit = QLineEdit()
        self.filter_edit.setPlaceholderText("filter by app or title (e.g. safari)")
        self.filter_edit.returnPressed.connect(self.refresh)
        self.refresh_btn = QPushButton("Refresh")
        self.refresh_btn.clicked.connect(self.refresh)
        top.addWidget(QLabel("Filter"))
        top.addWidget(self.filter_edit, 1)
        top.addWidget(self.refresh_btn)
        pv.addLayout(top)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["App", "Window", "Size", "Space"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.table.setMinimumHeight(150)
        self.table.itemSelectionChanged.connect(self._selection_changed)
        pv.addWidget(self.table, 1)
        pv.addWidget(hint("Windows on other Spaces or minimized are listed too. The one "
                          "you choose is brought to the front before recording."))
        layout.addWidget(picker, 1)

        opts = QGroupBox("Recording")
        form = make_form(opts)
        self.size_combo = QComboBox()
        self.size_combo.setEditable(True)
        self.size_combo.addItems(self.SIZES)
        self.keep_size = QCheckBox("Keep the window's current size")
        self.keep_size.toggled.connect(self._update_source)
        size_box = QWidget()
        sl = QHBoxLayout(size_box)
        sl.setContentsMargins(0, 0, 0, 0)
        sl.addWidget(self.size_combo)
        sl.addWidget(self.keep_size)
        sl.addStretch(1)
        form.addRow("Window size", size_box)

        self.zoom_cb = QCheckBox("Zoom that follows the mouse")
        self.zoom_cb.setChecked(True)
        self.zoom = QDoubleSpinBox()
        self.zoom.setRange(1.0, 10.0)
        self.zoom.setSingleStep(0.1)
        self.zoom.setValue(2.0)
        self.zoom.setSuffix("×")
        self.zoom_cb.toggled.connect(self.zoom.setEnabled)
        self.zoom_style = QComboBox()
        self.zoom_style.addItem("in a window, upper right", "inset")
        self.zoom_style.addItem("the whole picture", "full")
        # Each style remembers its own level.
        self._zoom_levels = {"inset": 2.0, "full": 1.5}
        self.zoom.valueChanged.connect(lambda v: self._zoom_levels.__setitem__(
            self.zoom_style.currentData(), v))
        self.zoom_style.currentIndexChanged.connect(lambda _: self.zoom.setValue(
            self._zoom_levels[self.zoom_style.currentData()]))
        self.zoom_cb.toggled.connect(self.zoom_style.setEnabled)
        zoom_box = QWidget()
        zl = QHBoxLayout(zoom_box)
        zl.setContentsMargins(0, 0, 0, 0)
        zl.addWidget(self.zoom_cb)
        zl.addWidget(self.zoom)
        zl.addWidget(self.zoom_style)
        zl.addStretch(1)
        form.addRow("Effects", zoom_box)

        self.preview_cb = QCheckBox("Show the webcam live, before and during the recording")
        self.preview_cb.setChecked(True)
        self.preview_cb.setToolTip(
            "A small window that is not in the video. You can drag it until the\n"
            "recording starts; it then moves next to the recorded area.\n"
            "Recording the entire screen leaves no room for it, unless you use\n"
            "the teleprompter or have a second display.")
        self.preview_cb.toggled.connect(lambda _: self.app.sync_webcam())
        form.addRow("Webcam", self.preview_cb)

        self.prompter_cb = QCheckBox("Teleprompter overlay")
        self.prompter_cb.toggled.connect(self._prompter_toggled)
        form.addRow("", self.prompter_cb)

        self.script_edit = QLineEdit()
        self.script_edit.setPlaceholderText("talk.txt — blank line between chunks")
        self.script_btn = QPushButton("Browse…")
        self.script_btn.clicked.connect(
            lambda: self.browse_into(self.script_edit, "Teleprompter script",
                                     "Text (*.txt *.md);;All files (*)"))
        self.script_row = path_row(self.script_edit, self.script_btn)
        form.addRow("Script", self.script_row)
        self.by_line_cb = QCheckBox("Advance one line at a time")
        form.addRow("", self.by_line_cb)

        self.out_edit = QLineEdit("window_recording.mp4")
        out_btn = QPushButton("Browse…")
        out_btn.clicked.connect(
            lambda: self.browse_into(self.out_edit, "Save recording as",
                                     VIDEO_FILTER, save=True))
        form.addRow("Output", path_row(self.out_edit, out_btn))
        layout.addWidget(opts)

        buttons = QHBoxLayout()
        self.start_btn = button("Start recording", self.start, "primary")
        self.stop_btn = button("Stop and composite", self.app.stop_job, "danger")
        self.stop_btn.setEnabled(False)
        self.app.stop_sent.connect(lambda sent: self.stop_btn.setText(
            "Compositing… (click again to kill)" if sent else "Stop and composite"))
        buttons.addWidget(self.start_btn)
        buttons.addWidget(self.stop_btn)
        buttons.addStretch(1)
        layout.addLayout(buttons)
        layout.addWidget(hint(
            "When you stop, the recording is assembled and becomes the project video. "
            "macOS asks once for Screen Recording, Microphone and Camera access."))

        self.run_buttons = [self.start_btn, self.refresh_btn]
        self._prompter_toggled(False)
        self.refresh()

    def on_busy(self, busy):
        super().on_busy(busy)
        self.stop_btn.setEnabled(busy and not self.app.pipeline_tab.active)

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
            r = subprocess.run(argv, cwd=ROOT, env=child_env(),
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
        if self.zoom_cb.isChecked():
            argv += ["--zoom", f"{self.zoom.value():g}",
                     "--zoom-style", self.zoom_style.currentData()]
        else:
            argv.append("--no-zoom")
        if not self.preview_cb.isChecked():
            argv.append("--no-preview")
        argv += ["--output", out]

        self._pending_output = out if os.path.isabs(out) else os.path.join(ROOT, out)
        self.app.webcam.stop()       # the recording shows its own
        self.app.run(argv, on_done=self._finished, label="recording — Stop to finish")

    def _finished(self, rc):
        if rc == 0 and os.path.exists(self._pending_output):
            if self.app.set_video(self._pending_output):
                self.app.log.append_line(
                    f"project video is now {self._pending_output}")


# -------------------------------------------------------------- transcribe
class TranscribeTab(Tab):
    """generate_subs.py — whisper-timestamped, then a styled .ass."""

    def __init__(self, app):
        super().__init__(app)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        whisper = QGroupBox("Transcription")
        wf = make_form(whisper)
        self.model = QComboBox()
        self.model.setEditable(True)
        self.model.addItems(["tiny", "base", "small", "medium", "large-v3", "turbo"])
        self.model.setCurrentText("turbo")
        wf.addRow("Model", self.model)
        self.lang = QComboBox()
        self.lang.setEditable(True)
        self.lang.addItems(["auto", "en", "fr", "es", "de", "it", "pt", "nl", "ja"])
        wf.addRow("Language", self.lang)
        self.device = QComboBox()
        self.device.addItems(["cpu", "mps", "cuda"])
        wf.addRow("Device", self.device)
        self.vad = QComboBox()
        self.vad.addItems(["off", "auditok", "silero"])
        wf.addRow("Voice activity", self.vad)
        wf.addRow("", hint("Voice activity detection helps when timings smear around "
                           "long pauses or the last words are missing."))
        self.beam = QCheckBox("Beam search (much slower, rarely better)")
        wf.addRow("", self.beam)
        layout.addWidget(whisper)

        style = QGroupBox("Karaoke style")
        sf = make_form(style)
        self.mode = QComboBox()
        self.mode.addItems(["word", "sweep"])
        sf.addRow("Highlight mode", self.mode)
        self.preset = QComboBox()
        self.preset.addItems(["yellow", "cyan", "green", "pink", "orange"])
        sf.addRow("Color preset", self.preset)
        self.font = QLineEdit("Helvetica Neue")
        sf.addRow("Font", self.font)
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
        sf.addRow("Metrics", sizes)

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
        sf.addRow("Line breaks", breaks)
        layout.addWidget(style)

        buttons = QHBoxLayout()
        self.run_btn = button("Transcribe", self.transcribe, "primary")
        self.rebuild_btn = button("Rebuild subtitles only", self.rebuild)
        buttons.addWidget(self.run_btn)
        buttons.addWidget(self.rebuild_btn)
        buttons.addStretch(1)
        layout.addLayout(buttons)
        layout.addWidget(hint(
            "Rebuilding applies a new style to the words you already have, corrections "
            "included, without transcribing again. It takes seconds."))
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
            argv += ["--beam-size", "5" if self.beam.isChecked() else "1"]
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
        review = self.app.review_tab
        if not review.confirm_replace():
            return
        if self.app.run(self.build_argv(video, self.app.ass()),
                        on_done=self._done, label="transcribing…"):
            review.set_locked(True)

    def rebuild(self):
        video = self.app.require_video()
        if not video:
            return
        words = self.app.words()
        if not os.path.exists(words):
            QMessageBox.warning(self, "No word timings",
                                f"{words} does not exist — transcribe first.")
            return
        if self.app.review_tab.settle(rebuild=False) is None:
            return
        self.app.run(self.build_argv(video, self.app.ass(), from_words=words),
                     on_done=self._done, label="rebuilding subtitles…")

    def _done(self, rc):
        review = self.app.review_tab
        review.set_locked(False)
        if rc == 0:
            self.app.subtitles_tab.load(self.app.ass(), quiet=True)
            if not review.dirty():
                review.load(self.app.words(), quiet=True)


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
    """review_subs.py, in-process: fix misheard words, keep the timings.

    The editor's text only reaches the video once it is saved to words.json
    and the .ass is rebuilt. settle() and before_burn() make sure corrections
    are never left behind silently."""

    def __init__(self, app):
        super().__init__(app)
        self.words, self.groups, self.original_body = [], [], ""
        self.path = ""
        self.grok_thread = None      # the pass we are waiting for, if any
        self.locked = False          # a transcription is replacing the text
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        self.banner = QFrame()
        self.banner.setObjectName("banner")
        bl = QHBoxLayout(self.banner)
        self.banner_label = QLabel("Pipeline paused for review.")
        self.banner_label.setWordWrap(True)
        bl.addWidget(self.banner_label, 1)
        self.continue_btn = button("Save and continue",
                                   lambda: self.app.pipeline_tab.resume(True), "primary")
        self.skip_btn = QPushButton("Skip review")
        self.skip_btn.clicked.connect(lambda: self.app.pipeline_tab.resume(False))
        self.cancel_btn = QPushButton("Cancel pipeline")
        self.cancel_btn.clicked.connect(lambda: self.app.pipeline_tab.cancel())
        for b in (self.continue_btn, self.skip_btn, self.cancel_btn):
            bl.addWidget(b)
        self.banner.hide()
        layout.addWidget(self.banner)

        top = QHBoxLayout()
        self.path_edit = QLineEdit()
        self.path_edit.setPlaceholderText("<video>.words.json")
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._browse)
        reload_btn = QPushButton("Reload")
        reload_btn.clicked.connect(self._reload)
        top.addWidget(QLabel("Word timings"))
        top.addWidget(self.path_edit, 1)
        top.addWidget(browse)
        top.addWidget(reload_btn)
        layout.addLayout(top)

        self.note = QLabel("Fix any misheard words. Keep one subtitle per line — "
                           "a line whose word count you keep stays exactly in sync.")
        self.note.setWordWrap(True)
        self.note.setProperty("role", "dim")
        layout.addWidget(self.note)

        self.editor = QPlainTextEdit()
        font = QFont("Menlo")
        if not font.exactMatch():
            font = QFont("Monaco")
        font.setPointSize(13)
        self.editor.setFont(font)
        self.editor.setTabChangesFocus(True)
        self.editor.textChanged.connect(self.refresh_highlight)
        layout.addWidget(self._find_bar())
        layout.addWidget(self.editor, 1)

        self.status_label = QLabel()
        self.status_label.setProperty("role", "dim")
        layout.addWidget(self.status_label)

        buttons = QHBoxLayout()
        self.grok_btn = QPushButton("Ask Grok 4.6")
        self.grok_btn.clicked.connect(self.ask_grok)
        self.revert_btn = QPushButton("Revert to Whisper")
        self.revert_btn.clicked.connect(self.revert)
        self.save_btn = QPushButton("Save word timings")
        self.save_btn.clicked.connect(lambda: self.save_words())
        self.save_rebuild_btn = button("Save and rebuild .ass", self.save_and_rebuild,
                                       "primary")
        buttons.addWidget(self.grok_btn)
        buttons.addWidget(self.revert_btn)
        buttons.addStretch(1)
        buttons.addWidget(self.save_btn)
        buttons.addWidget(self.save_rebuild_btn)
        layout.addLayout(buttons)

        self.grok_hint = hint("")
        layout.addWidget(self.grok_hint)
        self.run_buttons = [self.save_rebuild_btn]

    # -- loading -----------------------------------------------------------
    def _browse(self):
        if self.settle() is None:
            return
        path = self.browse_into(self.path_edit, "Open word timings", JSON_FILTER)
        if path:
            self.load(path)

    def _reload(self):
        path = self.path_edit.text().strip()
        if self.settle() is not None:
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

    # -- unsaved corrections -----------------------------------------------
    def dirty(self):
        text = self.editor.toPlainText()
        return (bool(self.groups) and text != self.original_body
                and "\n".join(parse_edited_text(text)) != self.original_body)

    def _is_project(self):
        """Is the loaded transcript the one the project's .ass comes from?"""
        return bool(self.path) and (os.path.abspath(self.path)
                                    == os.path.abspath(self.app.words()))

    def settle(self, rebuild=True):
        """Offer to save unsaved corrections. Returns "clean", "saved",
        "discarded", or None when the user cancelled (or saving failed).

        Saving also starts rebuilding the .ass unless rebuild=False, the
        pipeline is paused (it rebuilds on its own), or a job is running (then
        before_burn() notices that the .ass is out of date)."""
        if not self.dirty():
            return "clean"
        rebuild = (rebuild and self._is_project() and os.path.exists(self.app.video())
                   and not self.app.pipeline_tab.waiting
                   and not self.app.runner.running)
        save = "Save and rebuild .ass" if rebuild else "Save"
        answer = ask(self, "Unsaved corrections",
                     "The transcript has corrections that are not saved.",
                     "Unless you save them, they will not appear in the video."
                     + (" Rebuilding replaces any edits made in the Subtitles tab."
                        if rebuild else ""),
                     [(save, QMessageBox.ButtonRole.AcceptRole),
                      ("Discard corrections", QMessageBox.ButtonRole.DestructiveRole)])
        if answer is None:
            return None
        if answer != save:
            self.revert()
            return "discarded"
        if not self.save_words():
            return None
        if rebuild:
            self.rebuild_ass()
        return "saved"

    def confirm_replace(self):
        """Before transcribing again: the current text is about to go away."""
        if self.dirty() and not ask(
                self, "Unsaved corrections",
                "Transcribing again replaces the transcript.",
                "Its unsaved corrections will be lost.",
                [("Transcribe anyway", QMessageBox.ButtonRole.DestructiveRole)]):
            return False
        self.grok_thread = None      # a pending answer is about the old text
        if self.dirty():
            self.revert()
        self._update_lock()
        return True

    def abandon_grok(self):
        """True if no Grok pass is pending, or the user won't wait for it."""
        if self.grok_thread is None:
            return True
        if not ask(self, "Grok is still working",
                   "Grok 4.6 is still correcting the transcript.",
                   "If you continue now, its corrections will not be in the video. "
                   "Cancel to wait for them.",
                   [("Continue without Grok", QMessageBox.ButtonRole.DestructiveRole)]):
            return False
        # The answer may have arrived while the question was open.
        if self.grok_thread is not None:
            self.grok_thread = None
            self.note.setText("Grok's corrections were skipped.")
            self._update_lock()
        return True

    def before_burn(self, burn):
        """Call burn() once the .ass matches the reviewed transcript."""
        if not self.abandon_grok():
            return
        result = self.settle(rebuild=False)
        if result is None:
            return
        words, ass = self.app.words(), self.app.ass()
        if result == "saved" and self._is_project():
            return self.rebuild_ass(then=burn)
        if (os.path.exists(words) and os.path.exists(ass)
                and os.path.getmtime(words) > os.path.getmtime(ass)):
            rebuild = "Rebuild and burn"
            answer = ask(self, "Subtitles out of date",
                         "The transcript was saved after the .ass was built.",
                         "The .ass may lack your latest corrections. Rebuilding "
                         "replaces any edits made in the Subtitles tab.",
                         [(rebuild, QMessageBox.ButtonRole.AcceptRole),
                          ("Burn as is", QMessageBox.ButtonRole.DestructiveRole)])
            if answer is None:
                return
            if answer == rebuild:
                return self.rebuild_ass(then=burn)
        burn()

    def set_locked(self, locked):
        self.locked = locked
        self._update_lock()

    def grok_changed(self, ready):
        self.grok_hint.setText(
            "Grok 4.6 corrects the automated transcript while preserving the lines."
            if ready else
            "Corrections by Grok 4.6 are off: they need an xAI key. You can still "
            "fix the words yourself.")
        self._update_lock()

    def _update_lock(self):
        """No typing while Grok or a transcription is about to replace the text."""
        waiting = self.locked or self.grok_thread is not None
        self.editor.setReadOnly(waiting)
        self.revert_btn.setEnabled(not waiting)
        self.grok_btn.setEnabled(not waiting and self.app.grok_ready)

    # -- find --------------------------------------------------------------
    def _find_bar(self):
        self.find_bar = QWidget()
        row = QHBoxLayout(self.find_bar)
        row.setContentsMargins(0, 0, 0, 0)
        self.find_edit = QLineEdit()
        self.find_edit.setPlaceholderText("Find in transcript")
        self.find_edit.setClearButtonEnabled(True)
        self.find_edit.textChanged.connect(lambda: self.find_step(restart=True))
        self.find_edit.returnPressed.connect(self.find_step)
        self.find_count = QLabel()
        self.find_count.setMinimumWidth(60)
        self.find_count.setProperty("role", "dim")
        prev_btn, next_btn = QPushButton("Previous"), QPushButton("Next")
        prev_btn.clicked.connect(lambda: self.find_step(back=True))
        next_btn.clicked.connect(lambda: self.find_step())
        done_btn = QPushButton("Done")
        done_btn.clicked.connect(self.close_find)
        row.addWidget(self.find_edit, 1)
        for w in (self.find_count, prev_btn, next_btn, done_btn):
            row.addWidget(w)
        self.find_bar.hide()
        # Window shortcuts only fire while their parent is visible, so these
        # work anywhere in the window, but only on this tab.
        QShortcut(QKeySequence(QKeySequence.StandardKey.Find), self, self.open_find)
        QShortcut(QKeySequence("Ctrl+G"), self, self.find_step)
        QShortcut(QKeySequence("Ctrl+Shift+G"), self,
                  lambda: self.find_step(back=True))
        QShortcut(QKeySequence(Qt.Key.Key_Escape), self.find_bar, self.close_find)
        return self.find_bar

    def open_find(self):
        picked = self.editor.textCursor().selectedText()
        self.find_bar.show()
        if picked and "\u2029" not in picked:      # not across lines
            self.find_edit.setText(picked)
        self.find_edit.setFocus()
        self.find_edit.selectAll()
        self.refresh_highlight()

    def close_find(self):
        self.find_bar.hide()
        self.editor.setFocus()
        self.refresh_highlight()

    def _matches(self):
        """Cursors selecting every match of the find field (ignoring case)."""
        needle, doc, found = self.find_edit.text(), self.editor.document(), []
        if needle and not self.find_bar.isHidden():
            cur = doc.find(needle, 0)
            while not cur.isNull():
                found.append(cur)
                cur = doc.find(needle, cur)
        return found

    def find_step(self, back=False, restart=False):
        """Select the next/previous match, wrapping around. With restart
        (typing in the field), the current match may be kept."""
        if self.find_bar.isHidden():
            return self.open_find()
        matches = self._matches()
        if matches:
            here = self.editor.textCursor()
            if back:
                before = [m for m in matches
                          if m.selectionStart() < here.selectionStart()]
                target = before[-1] if before else matches[-1]
            else:
                at = here.selectionStart() if restart else here.selectionEnd()
                target = next((m for m in matches if m.selectionStart() >= at),
                              matches[0])
            self.editor.setTextCursor(target)
            self.editor.centerCursor()
        self.refresh_highlight()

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
        fmt.setBackground(QColor(theme.colors["changed"]))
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

        matches, here, current = self._matches(), self.editor.textCursor(), 0
        for n, cur in enumerate(matches, 1):
            sel = QTextEdit.ExtraSelection()
            is_current = (cur.selectionStart() == here.selectionStart()
                          and cur.selectionEnd() == here.selectionEnd())
            if is_current:
                current = n
            sel.format.setBackground(QColor(theme.colors["match_now" if is_current else "match"]))
            sel.format.setForeground(QColor("black" if is_current
                                            else theme.colors["text"]))
            sel.cursor = cur
            extras.append(sel)
        if not self.find_edit.text():
            self.find_count.setText("")
        elif not matches:
            self.find_count.setText("not found")
        else:
            self.find_count.setText(f"{current} of {len(matches)}" if current
                                    else f"{len(matches)} found")
        self.editor.setExtraSelections(extras)

    # -- Grok --------------------------------------------------------------
    def ask_grok(self):
        if not self.groups:
            QMessageBox.warning(self, "Nothing to correct", "Load word timings first.")
            return
        key, why = grok_key(self.path or None)
        if not key:              # it was there when the app last looked
            self.note.setText(f"Grok can't correct the transcript: {why}.")
            self.app.check_grok()
            return
        self.note.setText("Asking Grok 4.6 to correct the transcript…")
        self.app.log.append_line("[grok] correcting the transcript…")
        self.grok_thread = GrokThread(self.original_body.split("\n"), key, self)
        self.grok_thread.finished_with.connect(self._grok_done)
        self._update_lock()
        self.grok_thread.start()

    def _grok_done(self, lines, note, error):
        if self.sender() is not self.grok_thread:
            return                   # abandoned: nobody is waiting for it
        self.grok_thread = None
        self._update_lock()
        if error:
            self.note.setText(f"Grok 4.6 failed ({error}) — keeping the Whisper text.")
            self.app.log.append_line(f"[grok] failed: {error}")
        elif lines:
            self.editor.setPlainText("\n".join(lines))
            self.note.setText(note + "  Highlighted lines differ from Whisper.")
            self.app.log.append_line(f"[grok] {note}")
            if self.dirty() and not self.isVisible():
                self.app.status.showMessage(
                    "Grok's corrections are in the Review tab — not saved yet")
        else:
            self.note.setText(note or "Grok returned nothing — keeping Whisper.")
        self.app.pipeline_tab.grok_done(note, error)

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
        if self.save_words():
            self.rebuild_ass()

    def rebuild_ass(self, then=None):
        """Rebuild the .ass from the saved words, then call then() if it worked."""
        video = self.app.require_video()
        if not video:
            return
        words = self.app.words() if then else self.path

        def done(rc):
            if rc == 0:
                self.app.subtitles_tab.load(self.app.ass(), quiet=True)
                if then:
                    then()
        argv = self.app.transcribe_tab.build_argv(video, self.app.ass(),
                                                  from_words=words)
        self.app.run(argv, on_done=done, label="rebuilding subtitles…")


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
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        top = QHBoxLayout()
        self.path_edit = QLineEdit()
        self.path_edit.setPlaceholderText("<video>.ass")
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._browse)
        load_btn = QPushButton("Load")
        load_btn.clicked.connect(lambda: self.load(self.path_edit.text().strip()))
        top.addWidget(QLabel("Subtitles"))
        top.addWidget(self.path_edit, 1)
        top.addWidget(browse)
        top.addWidget(load_btn)
        layout.addLayout(top)

        self.info = QLabel("No subtitle file loaded.")
        self.info.setProperty("role", "dim")
        layout.addWidget(self.info)

        self.table = QTableWidget(0, len(self.COLS))
        self.table.setHorizontalHeaderLabels(self.COLS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.table.itemChanged.connect(self._item_changed)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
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
        shift_sel = QPushButton("Selected")
        shift_sel.clicked.connect(lambda: self.shift(False))
        shift_all = QPushButton("All")
        shift_all.clicked.connect(lambda: self.shift(True))
        row.addWidget(shift_sel)
        row.addWidget(shift_all)
        row.addStretch(1)
        self.save_btn = button("Save", self.save, "primary")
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
                item.setForeground(QColor(theme.colors["dim"]))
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

    def theme_changed(self):
        self._loading = True         # recoloring isn't an edit
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 4)
            if item:
                item.setForeground(QColor(theme.colors["dim"]))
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
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        out_box = QGroupBox("Output")
        of = make_form(out_box)
        self.out_edit = QLineEdit()
        self.out_edit.setPlaceholderText("<video>_subbed.mp4")
        out_btn = QPushButton("Browse…")
        out_btn.clicked.connect(
            lambda: self.browse_into(self.out_edit, "Save video as",
                                     VIDEO_FILTER, save=True))
        of.addRow("File", path_row(self.out_edit, out_btn))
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
        of.addRow("Quality", quality)
        self.overwrite = QCheckBox("Overwrite an existing file")
        self.overwrite.setChecked(True)
        of.addRow("", self.overwrite)
        layout.addWidget(out_box)

        trim_box = QGroupBox("Trimming")
        tf = make_form(trim_box)
        self.trim = QCheckBox("Trim to the spoken range")
        self.trim.setChecked(True)
        self.trim.toggled.connect(self._trim_toggled)
        tf.addRow("", self.trim)
        self.exact_start = QCheckBox("Start exactly at the first word "
                                     "(don't snap to where the audio begins)")
        self.exact_end = QCheckBox("Cut exactly at the last word "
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
        tf.addRow("Edges", edges)
        layout.addWidget(trim_box)

        adv = QGroupBox("Rendering")
        af = make_form(adv)
        self.fonts_dir = QLineEdit()
        self.fonts_dir.setPlaceholderText("extra font directory for libass (optional)")
        fonts_btn = QPushButton("Browse…")
        fonts_btn.clicked.connect(
            lambda: self.browse_into(self.fonts_dir, "Font directory", "",
                                     directory=True))
        af.addRow("Fonts", path_row(self.fonts_dir, fonts_btn))
        self.ffmpeg = QLineEdit()
        self.ffmpeg.setPlaceholderText("auto — /opt/homebrew/opt/ffmpeg-full/bin/ffmpeg")
        ff_btn = QPushButton("Browse…")
        ff_btn.clicked.connect(
            lambda: self.browse_into(self.ffmpeg, "ffmpeg binary", "All files (*)"))
        af.addRow("ffmpeg", path_row(self.ffmpeg, ff_btn))
        af.addRow("", hint("The regular Homebrew ffmpeg has no libass and cannot burn "
                           "subtitles — install ffmpeg-full."))
        layout.addWidget(adv)

        buttons = QHBoxLayout()
        self.run_btn = button("Burn subtitles into the video", self.burn, "primary")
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
        self.app.review_tab.before_burn(lambda: self._start(video, ass))

    def _start(self, video, ass):
        self._last_output = self.output_for(video)
        self.app.run(self.build_argv(video, ass, self._last_output),
                     on_done=self._done, label="burning subtitles…")

    def _done(self, rc):
        self.open_btn.setEnabled(rc == 0 and os.path.exists(self._last_output))

    def _open_result(self):
        if self._last_output and os.path.exists(self._last_output):
            subprocess.run(["open", self._last_output], check=False)


# ---------------------------------------------------------------- pipeline
def clock(seconds):
    m, sec = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02}:{sec:02}" if h else f"{m}:{sec:02}"


class StepRow(QWidget):
    """One pipeline step: badge, name, time taken, what it is doing, progress."""

    def __init__(self, n, name):
        super().__init__()
        self.n, self.began = n, None
        self.badge, self.name = QLabel(str(n)), QLabel(name)
        self.badge.setFixedSize(24, 24)
        self.badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.badge.setProperty("role", "badge")
        self.name.setProperty("role", "step")
        self.time, self.detail = hint(""), hint("")
        self.time.setWordWrap(False)
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(6)
        col = QVBoxLayout()
        col.setSpacing(4)
        head = QHBoxLayout()
        head.addWidget(self.name, 1)
        head.addWidget(self.time)
        col.addLayout(head)
        col.addWidget(self.detail)
        col.addWidget(self.bar)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(12)
        row.addWidget(self.badge, 0, Qt.AlignmentFlag.AlignTop)
        row.addLayout(col, 1)
        self.set_state("")

    def set_state(self, state, detail=""):
        """state: "" (to do), now, done, skipped or failed."""
        if state == "now":
            self.began = time.monotonic()
        elif state in ("", "skipped"):
            self.began = None
        self.tick()
        self.badge.setText({"done": "✓", "failed": "!", "skipped": "–"}.get(
            state, str(self.n)))
        theme.restyle(self.badge, state=state)
        theme.restyle(self.name, state=state)
        self.say(detail)
        self.bar.setVisible(state == "now")
        self.busy()

    def say(self, text):
        self.detail.setText(text)
        self.detail.setVisible(bool(text))

    def busy(self):
        self.bar.setRange(0, 0)      # moving, without a percentage

    def percent(self, value):
        self.bar.setRange(0, 100)
        self.bar.setValue(min(value, 100))

    def tick(self):
        self.time.setText(clock(time.monotonic() - self.began) if self.began else "")


class PipelineTab(Tab):
    """karaoke.sh in one page: every step runs by itself and reports here."""

    STEPS = [("transcribe", "Transcribe the video"),
             ("grok", "Correct the transcript with Grok"),
             ("review", "Review the transcript"),
             ("rebuild", "Rebuild the subtitles"),
             ("burn", "Burn them into the video")]

    def __init__(self, app):
        super().__init__(app)
        self.active = False          # from Run until done, failed or cancelled
        self.waiting = False         # paused for the review
        self.current = None          # key of the step under way
        self._stopped = False        # the user pressed Stop
        self._beam = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        self.options = QGroupBox("Options")
        form = make_form(self.options)
        self.grok_cb = QCheckBox("Let Grok 4.6 correct the transcript")
        self.review_cb = QCheckBox("Pause so I can review the transcript before burning")
        form.addRow("", self.grok_cb)
        form.addRow("", self.review_cb)
        form.addRow("", hint("Transcription options come from the Transcribe page, "
                             "render options from the Burn page."))
        layout.addWidget(self.options)

        progress = QGroupBox("Steps")
        rows = QVBoxLayout(progress)
        rows.setSpacing(12)
        self.steps = {}
        for n, (key, label) in enumerate(self.STEPS, 1):
            self.steps[key] = StepRow(n, label)
            rows.addWidget(self.steps[key])
        layout.addWidget(progress)
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        self.summary.hide()
        layout.addWidget(self.summary)

        buttons = QHBoxLayout()
        self.run_btn = button("Run pipeline", self.start, "primary")
        self.continue_btn = button("Continue", lambda: self.resume(True), "primary")
        self.review_btn = button("Open the transcript", self._open_review)
        self.cancel_btn = button("Cancel", self.cancel)
        self.open_btn = button("Open the video", app.burn_tab._open_result)
        for b in (self.run_btn, self.continue_btn, self.review_btn,
                  self.cancel_btn, self.open_btn):
            buttons.addWidget(b)
        buttons.addStretch(1)
        layout.addLayout(buttons)
        layout.addStretch(1)
        self.run_buttons = [self.run_btn]
        self.open_btn.hide()
        self._sync_buttons()

        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(lambda: self.steps[self.current].tick())
        app.runner.chunk.connect(self._on_output)
        app.stop_sent.connect(self._on_stop)

    # -- state -------------------------------------------------------------
    def _sync_buttons(self):
        self.options.setEnabled(not self.active)
        self.run_btn.setVisible(not self.active)
        self.cancel_btn.setVisible(self.active)
        self.continue_btn.setVisible(self.waiting)
        self.review_btn.setVisible(self.waiting)

    def _enter(self, key, detail):
        self.current = key
        self.steps[key].set_state("now", detail)

    def _leave(self, detail="", state="done"):
        self.steps[self.current].set_state(state, detail)

    def _launch(self, argv, on_done, label):
        """Run a script for the current step; failing to start ends the pipeline."""
        self._stopped = False
        if self.app.run(argv, on_done=on_done, label=label):
            return True
        self._fail("another job is running")
        return False

    def _on_stop(self, sent):
        if sent:
            self._stopped = True

    def _ok(self, rc, what):
        """Can the pipeline go on after a script ended?"""
        if not self.active:
            return False
        if rc != 0:
            self._fail("stopped" if self._stopped else
                       f"{what} failed (the log below has the details)")
            return False
        return self._same_project()

    def _same_project(self):
        if (self.app.video(), self.app.ass(), self.app.words()) == self.project:
            return True
        self._fail("the project files changed meanwhile")
        return False

    # -- what the scripts say ----------------------------------------------
    def _on_output(self, text, transient):
        text = text.strip()
        if not self.active or not text or self.current not in ("transcribe", "burn"):
            return
        row = self.steps[self.current]
        m = Studio.PROGRESS_RE.search(text) if transient else None
        if self.current == "burn":
            if m:
                row.percent(int(m.group(1)))
                row.say("Rendering: " + " ".join(
                    text.removeprefix("burning").split()))
            return
        if m and "B/s" in text:
            row.percent(int(m.group(1)))
            row.say(f"Downloading the speech model (first time only): {m.group(1)}%")
        elif m:
            done = int(m.group(1))
            left = re.search(r"<([\d:]+)", text)
            if done >= 100:
                row.busy()
                row.say("Timing each word. This takes about as long again, and reports "
                        "no progress…" if self._beam else "Finishing the transcript…")
            else:
                row.percent(done)
                row.say(f"Listening: {done}%"
                        + (f", about {left.group(1)} left" if left else ""))
        elif text.startswith("[1/3]"):
            row.say("Loading the speech model…")
        elif text.startswith("[2/3]"):
            row.busy()
            row.say("Reading the audio…")
        elif text.startswith("[3/3]"):
            row.busy()
            row.say("Building the subtitles…")

    # -- the steps ---------------------------------------------------------
    def start(self):
        video = self.app.require_video()
        if not video or self.active:
            return
        burn = self.app.burn_tab
        out = burn.output_for(video)
        if os.path.exists(out) and not burn.overwrite.isChecked():
            # Better now than after the whole transcription.
            QMessageBox.warning(self, "The result already exists",
                                f"{out} exists, and the Burn page is set not to "
                                "overwrite it.")
            return
        if not self.app.review_tab.confirm_replace():
            return
        self.project = (video, self.app.ass(), self.app.words())
        self.began = time.monotonic()
        self._beam = self.app.transcribe_tab.beam.isChecked()
        self._edited = False         # do the words differ from the .ass?
        self.active = True
        for row in self.steps.values():
            row.set_state("")
        self.summary.hide()
        self.open_btn.hide()
        self._sync_buttons()
        self._enter("transcribe", "Starting…")
        self.timer.start()
        self.app.review_tab.set_locked(True)
        argv = self.app.transcribe_tab.build_argv(video, self.app.ass())
        if not self._launch(argv, self._after_transcribe, "pipeline: transcribing…"):
            self.app.review_tab.set_locked(False)

    def _after_transcribe(self, rc):
        review = self.app.review_tab
        review.set_locked(False)
        if not self._ok(rc, "transcription"):
            return
        self.app.subtitles_tab.load(self.app.ass(), quiet=True)
        if not review.load(self.app.words(), quiet=True):
            return self._fail("the transcript could not be read")
        self._leave(f"{len(review.words):,} words in {len(review.groups):,} lines")
        if not self.grok_cb.isChecked():
            self.steps["grok"].set_state("skipped", "Turned off")
            return self._review()
        self._enter("grok", "Waiting for Grok's corrections…")
        review.ask_grok()
        if review.grok_thread is None:       # the key is gone
            self._leave("No xAI key: keeping Whisper's words", "skipped")
            self._review()

    def grok_done(self, note, error):
        """The Review page has Grok's answer in its editor."""
        if not self.active or self.current != "grok" or not self._same_project():
            return
        if error:                    # optional step: carry on without it
            self._leave(f"Grok failed ({error}): keeping Whisper's words", "failed")
            return self._review()
        if not self._save_words():
            return
        self._leave(note or "No corrections")
        self._review()

    def _save_words(self):
        review = self.app.review_tab
        if review.dirty():
            if not review.save_words():
                self._fail("the corrections could not be saved")
                return False
            self._edited = True
        return True

    def _review(self):
        if not self.review_cb.isChecked():
            self.steps["review"].set_state("skipped", "Turned off")
            return self._rebuild()
        self._enter("review", "Your turn: open the transcript to fix misheard words, "
                              "or continue.")
        self.steps["review"].bar.hide()
        self.waiting = True
        self._sync_buttons()
        review = self.app.review_tab
        review.banner_label.setText(
            "Pipeline paused: fix any misheard words, then continue.")
        review.banner.show()
        self.app.status.showMessage("pipeline paused: review the transcript")
        QApplication.alert(self.app)

    def _open_review(self):
        self.app.tabs.setCurrentWidget(self.app.review_tab)

    def resume(self, save):
        """Continue after the review, with the corrections or without them."""
        if not self.waiting:
            return
        review = self.app.review_tab
        if not review.abandon_grok() or not self._same_project():
            return
        if save:
            was_dirty = review.dirty()
            if not review.save_words():
                return               # it said why; still paused
            self._edited |= was_dirty
        else:
            review.revert()
        # The words may also have been saved from the Review page itself.
        words, ass = self.app.words(), self.app.ass()
        if os.path.getmtime(words) > os.path.getmtime(ass):
            self._edited = True
        self.waiting = False
        review.banner.hide()
        self._sync_buttons()
        self.app.tabs.setCurrentWidget(self)
        self._leave("Reviewed" if save else "Skipped", "done" if save else "skipped")
        self._rebuild()

    def _rebuild(self):
        if not self._edited:
            self.steps["rebuild"].set_state("skipped", "Not needed: no corrections")
            return self._burn()
        self._enter("rebuild", "Applying the corrections…")
        argv = self.app.transcribe_tab.build_argv(self.app.video(), self.app.ass(),
                                                  from_words=self.app.words())
        self._launch(argv, self._after_rebuild, "pipeline: rebuilding…")

    def _after_rebuild(self, rc):
        if not self._ok(rc, "rebuilding the subtitles"):
            return
        self.app.subtitles_tab.load(self.app.ass(), quiet=True)
        self._leave("Corrections applied")
        self._burn()

    def _burn(self):
        burn = self.app.burn_tab
        video = self.app.video()
        burn._last_output = burn.output_for(video)
        self._enter("burn", "Finding where the speech starts and ends…"
                    if burn.trim.isChecked() else "Starting…")
        self._launch(burn.build_argv(video, self.app.ass(), burn._last_output),
                     self._after_burn, "pipeline: burning…")

    def _after_burn(self, rc):
        if not self._ok(rc, "burning"):
            return
        burn = self.app.burn_tab
        self._leave("Finished")
        self._end(f"Done in {clock(time.monotonic() - self.began)}. "
                  f"The video is {burn._last_output}")
        burn._done(rc)
        self.open_btn.show()
        burn._open_result()

    # -- the end -----------------------------------------------------------
    def _end(self, message):
        self.active = self.waiting = False
        self.timer.stop()
        self.app.review_tab.banner.hide()
        self._sync_buttons()
        self.app.refresh_busy()
        self.summary.setText(message)
        self.summary.show()
        self.app.status.showMessage(message, 10000)
        QApplication.alert(self.app)

    def _fail(self, why):
        if not self.active:
            return
        self._leave(why[0].upper() + why[1:], "failed")
        self._end(f"Pipeline stopped: {why}.")

    def cancel(self):
        if not self.active:
            return
        review = self.app.review_tab
        if self.current == "grok" and review.grok_thread is not None:
            review.grok_thread = None        # nobody waits for the answer now
            review.note.setText("Grok's corrections were cancelled.")
            review._update_lock()
        running = self.app.runner.running
        self._fail("cancelled")
        if running:
            self.app.stop_job()

    def grok_changed(self, ready):
        self.grok_cb.setEnabled(ready)
        self.grok_cb.setChecked(ready)
        self.grok_cb.setToolTip("" if ready else "Needs an xAI key in credentials.txt")


# ----------------------------------------------------------------- window
class Studio(QMainWindow):
    busy_changed = Signal(bool)
    stop_sent = Signal(bool)     # True once Ctrl-C went out, False when idle again

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Karaoke Studio")
        self.resize(1120, 820)
        self._on_done = None
        self._stop_sent = False
        self._ass_auto = True
        self._words_auto = True

        self.runner = Runner(self)
        self.runner.chunk.connect(self._on_chunk)
        self.runner.done.connect(self._job_done)
        self.webcam = WebcamWindow()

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
        self.status.setSizeGripEnabled(False)
        self.stop_btn = button("Stop", self.stop_job, "danger")
        self.stop_btn.hide()
        self.log_btn = QPushButton("Log")
        self.log_btn.setCheckable(True)
        self.log_btn.setProperty("kind", "flat")
        self.status.addPermanentWidget(self.stop_btn)
        self.status.addPermanentWidget(self.log_btn)

        split = QSplitter(Qt.Orientation.Vertical)
        self.tabs = QTabWidget()
        self.record_tab = RecordTab(self)
        self.transcribe_tab = TranscribeTab(self)
        self.review_tab = ReviewTab(self)
        self.subtitles_tab = SubtitlesTab(self)
        self.burn_tab = BurnTab(self)
        self.pipeline_tab = PipelineTab(self)
        self.pages = [
            (self.record_tab, "Record", "Capture a window or the whole screen, "
             "with your voice and webcam."),
            (self.pipeline_tab, "Pipeline", "Turn the video into a subtitled one, "
             "start to finish."),
            (self.transcribe_tab, "Transcribe", "Turn speech into timed words, and "
             "choose how the subtitles look."),
            (self.review_tab, "Review", "Fix misheard words before they reach the "
             "video."),
            (self.subtitles_tab, "Subtitles", "Fine-tune individual subtitle "
             "events."),
            (self.burn_tab, "Burn", "Render the subtitles into the final video."),
        ]
        # The sidebar does the navigating; the tab widget only holds the pages.
        self.tabs.tabBar().hide()
        self.nav = QListWidget()
        self.nav.setObjectName("nav")
        self.nav.setIconSize(QSize(20, 20))
        self.nav.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        for i, (tab, name, _) in enumerate(self.pages):
            self.tabs.addTab(tab, name)
            self.nav.addItem(QListWidgetItem(name))
            self.nav.item(i).setToolTip(f"⌘{i + 1}")
            QShortcut(QKeySequence(f"Ctrl+{i + 1}"), self,
                      lambda i=i: self.tabs.setCurrentIndex(i))
        self._last_tab = self.tabs.currentWidget()
        self.tabs.currentChanged.connect(self._tab_changed)
        self.nav.currentRowChanged.connect(self.tabs.setCurrentIndex)

        self.title, self.subtitle = QLabel(), QLabel()
        self.title.setProperty("role", "title")
        self.subtitle.setProperty("role", "dim")
        page = QWidget()
        pl = QVBoxLayout(page)
        pl.setContentsMargins(22, 18, 22, 14)
        pl.setSpacing(4)
        pl.addWidget(self.title)
        pl.addWidget(self.subtitle)
        pl.addSpacing(8)
        pl.addWidget(self._grok_notice())
        pl.addWidget(self._project_bar())
        pl.addSpacing(4)
        pl.addWidget(self.tabs, 1)
        split.addWidget(page)

        self.log_box = QWidget()
        lv = QVBoxLayout(self.log_box)
        lv.setContentsMargins(22, 0, 22, 12)
        head = QHBoxLayout()
        head.addWidget(hint("Output of the scripts"), 1)
        head.addWidget(button("Clear", self.log.clear, "flat"))
        lv.addLayout(head)
        lv.addWidget(self.log, 1)
        self.log_btn.toggled.connect(self.log_box.setVisible)
        self.log_box.hide()
        split.addWidget(self.log_box)
        split.setStretchFactor(0, 1)
        split.setSizes([620, 200])
        split.setChildrenCollapsible(False)

        side = QWidget()
        side.setObjectName("side")
        side.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        side.setFixedWidth(190)
        sl = QVBoxLayout(side)
        sl.setContentsMargins(12, 18, 12, 12)
        sl.setSpacing(14)
        brand = QHBoxLayout()
        logo = QLabel()
        logo.setPixmap(QIcon(os.path.join(ROOT, "app", "icon.png")).pixmap(
            QSize(30, 30), 2.0))
        name = QLabel("Karaoke Studio")
        name.setObjectName("brand")
        brand.addWidget(logo)
        brand.addWidget(name, 1)
        sl.addLayout(brand)
        sl.addWidget(self.nav, 1)

        root = QWidget()
        outer = QHBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        outer.addWidget(side)
        outer.addWidget(split, 1)
        self.setCentralWidget(root)
        self._sync_nav()
        self.theme_changed()

        self._menus()
        QShortcut(QKeySequence("Ctrl+."), self, self.stop_job)

        self.log.append_line(f"Karaoke Studio — scripts in {HERE}")
        self.log.append_line(f"uv: {UV}")
        self.grok_ready = None       # not checked yet
        self.check_grok()

    # -- menus and guide ---------------------------------------------------
    def _menus(self):
        """The guide is in the application menu and, as usual on a Mac, in Help."""
        menu = self.menuBar().addMenu("Help")
        for role in (QAction.MenuRole.ApplicationSpecificRole, QAction.MenuRole.NoRole):
            action = QAction("How to Use Karaoke Studio", self)
            action.setMenuRole(role)
            action.triggered.connect(lambda: self.show_guide())
            menu.addAction(action)
        action.setShortcut(QKeySequence.StandardKey.HelpContents)
        quit_action = QAction("Quit Karaoke Studio", self)
        quit_action.setMenuRole(QAction.MenuRole.QuitRole)
        quit_action.setShortcut(QKeySequence.StandardKey.Quit)
        quit_action.triggered.connect(self.close)
        menu.addAction(quit_action)
        self.guide = None

    def show_guide(self):
        if self.guide:
            self.guide.close()
            self.guide.deleteLater()
        self.guide = Guide(self)     # anew: it says whether Grok is available
        self.guide.show()
        self.guide.raise_()
        self.guide.activateWindow()

    def show_guide_once(self):
        """The first time the app starts."""
        settings = QSettings("lemirecut", "Karaoke Studio")
        if not settings.value("guide_shown", False, type=bool):
            settings.setValue("guide_shown", True)
            self.show_guide()

    # -- Grok's key --------------------------------------------------------
    def _grok_notice(self):
        self.notice = QFrame()
        self.notice.setObjectName("banner")
        row = QHBoxLayout(self.notice)
        row.setContentsMargins(12, 8, 8, 8)
        self.notice_label = QLabel()
        self.notice_label.setWordWrap(True)
        row.addWidget(self.notice_label, 1)
        row.addWidget(button("Get a key", lambda: QDesktopServices.openUrl(
            QUrl("https://console.x.ai"))))
        row.addWidget(button("Check again", self.check_grok))
        row.addWidget(button("Dismiss", self.notice.hide))
        self.notice.hide()
        return self.notice

    def check_grok(self):
        """Look for the xAI key; without one, turn Grok off and say so."""
        key, why = grok_key()
        ready, before = bool(key), self.grok_ready
        self.grok_ready = ready
        self.notice_label.setText(
            f"Corrections by Grok are off: {why}. They are optional, but save time: "
            "Grok fixes most misheard words before you review them. To turn them on, "
            f"put an xAI API key in {os.path.join(ROOT, 'credentials.txt')}")
        self.notice.setHidden(ready)
        if ready != before:
            self.review_tab.grok_changed(ready)
            self.pipeline_tab.grok_changed(ready)
            self.log.append_line("[grok] key found, corrections are on" if ready else
                                 f"[grok] corrections are off: {why} (optional)")
        if ready and before is False:
            self.status.showMessage("Corrections by Grok are on", 8000)

    def _tab_changed(self, _index):
        """Leaving the Review tab with unsaved corrections: ask first."""
        target, last = self.tabs.currentWidget(), self._last_tab
        if last is self.review_tab and target is not last and last.dirty():
            self._show_tab(last)     # stay there while asking
            if last.settle() is None:
                return
            self._show_tab(target)
        self._last_tab = target
        self._sync_nav()

    def _show_tab(self, tab):
        self.tabs.blockSignals(True)
        self.tabs.setCurrentWidget(tab)
        self.tabs.blockSignals(False)
        self._sync_nav()

    def _sync_nav(self):
        """Make the sidebar and the page title match the page shown."""
        i = self.tabs.currentIndex()
        self.nav.blockSignals(True)
        self.nav.setCurrentRow(i)
        self.nav.blockSignals(False)
        self.title.setText(self.pages[i][1])
        self.subtitle.setText(self.pages[i][2])
        self.sync_webcam()

    def sync_webcam(self):
        """The webcam is on while getting ready to record, and only then."""
        if (self.isVisible() and self.tabs.currentWidget() is self.record_tab
                and self.record_tab.preview_cb.isChecked()
                and not self.runner.running and not self.pipeline_tab.active):
            self.webcam.start(self.frameGeometry())
        else:
            self.webcam.stop()

    def theme_changed(self):
        """Redraw what the stylesheet doesn't reach."""
        for i, (_, name, _) in enumerate(self.pages):
            self.nav.item(i).setIcon(theme.nav_icon(name.lower()))
        self.review_tab.refresh_highlight()
        self.subtitles_tab.theme_changed()

    # -- project bar -------------------------------------------------------
    def _project_bar(self):
        """The project video; the files derived from it are a click away."""
        box = QFrame()
        box.setObjectName("project")
        col = QVBoxLayout(box)
        col.setContentsMargins(14, 10, 14, 10)
        self.video_edit = QLineEdit()
        self.video_edit.setPlaceholderText("Choose a video, or record one")
        self.video_edit.textChanged.connect(self._video_changed)
        files_btn = QPushButton("Files")
        files_btn.setCheckable(True)
        files_btn.setProperty("kind", "flat")
        files_btn.setToolTip("Show the subtitle and word-timing files")
        row = QHBoxLayout()
        row.addWidget(QLabel("Video"))
        row.addWidget(self.video_edit, 1)
        row.addWidget(button("Browse…", self._browse_video))
        row.addWidget(files_btn)
        col.addLayout(row)

        files = QWidget()
        form = make_form(files)
        form.setContentsMargins(0, 4, 0, 0)
        self.ass_edit = QLineEdit()
        self.ass_edit.textEdited.connect(lambda: setattr(self, "_ass_auto", False))
        form.addRow("Subtitles (.ass)", path_row(
            self.ass_edit, button("Browse…", self._browse_ass)))
        self.words_edit = QLineEdit()
        self.words_edit.textEdited.connect(lambda: setattr(self, "_words_auto", False))
        form.addRow("Word timings", path_row(
            self.words_edit, button("Browse…", self._browse_words)))
        files.hide()
        files_btn.toggled.connect(files.setVisible)
        col.addWidget(files)
        return box

    def _video_changed(self, text):
        if self._ass_auto:
            self.ass_edit.setText(swap_ext(text, ".ass"))
        if self._words_auto:
            self.words_edit.setText(swap_ext(text, ".words.json"))

    def _browse_video(self):
        start = os.path.dirname(self.video()) if self.video() else ROOT
        path, _ = QFileDialog.getOpenFileName(self, "Choose video", start, VIDEO_FILTER)
        if path:
            self.set_video(path)

    def _browse_ass(self):
        start = self.ass() or ROOT
        path, _ = QFileDialog.getOpenFileName(self, "Choose subtitles", start, ASS_FILTER)
        if path:
            self.set_ass(path)
            self.subtitles_tab.load(path, quiet=True)

    def _browse_words(self):
        start = self.words() or ROOT
        path, _ = QFileDialog.getOpenFileName(self, "Choose word timings", start,
                                              JSON_FILTER)
        if path and self.review_tab.settle() is not None:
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
        if self.review_tab.settle() is None:
            self.log.append_line(f"kept the current project — not switched to {path}")
            return False
        self._ass_auto = self._words_auto = True
        self.video_edit.setText(path)
        self.subtitles_tab.load(self.ass(), quiet=True)
        self.review_tab.load(self.words(), quiet=True)
        return True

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
        elif text.strip():
            self.status.showMessage(text.strip())

    def _job_done(self, rc):
        self.progress.hide()
        self.progress.reset()
        if rc and not self._stop_sent:
            self.log_btn.setChecked(True)    # show what went wrong
        self.log.append_line(f"[exit {rc}]" if rc else "[done]")
        self._set_busy(False)
        self.status.showMessage("done" if rc == 0 else f"failed (exit {rc})", 8000)
        callback, self._on_done = self._on_done, None
        if callback:
            callback(rc)

    def _set_busy(self, busy):
        self._stop_sent = False
        self.stop_btn.setText("Stop")
        self.stop_btn.setVisible(busy)
        self.stop_sent.emit(False)
        self.refresh_busy()

    def refresh_busy(self):
        """No other job may start between two steps of the pipeline either."""
        self.busy_changed.emit(self.runner.running or self.pipeline_tab.active)
        self.sync_webcam()

    def closeEvent(self, event):
        # No time to rebuild when quitting; the next burn offers to.
        if self.review_tab.settle(rebuild=False) is None:
            event.ignore()
            return
        if self.runner.running:
            answer = QMessageBox.question(
                self, "Still running",
                "A step is still running. Stop it and quit?")
            if answer != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            self.runner.send(signal.SIGINT)
        self.webcam.stop()
        event.accept()


class Guide(QDialog):
    """How the app is meant to be used. Opens by itself the first time."""

    STEPS = [
        ("Record", "Pick a window or the entire screen, then press <b>Start recording</b>. "
         "Already have a video? Choose it at the top of the window instead."),
        ("Run the pipeline", "On the <b>Pipeline</b> page, press <b>Run pipeline</b>. It "
         "does everything by itself and shows what it is doing. You can leave it alone."),
        ("Review, if you like", "Tick the pause for review, and the pipeline waits while "
         "you fix misheard words."),
        ("Watch the result", "The subtitles are burned into a copy of the video, which "
         "opens when it is ready. Your original is not changed."),
    ]

    def __init__(self, app):
        super().__init__(app)
        self.setWindowTitle("How to Use Karaoke Studio")
        self.setFixedWidth(580)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(28, 24, 28, 22)
        layout.setSpacing(14)

        title = QLabel("From recording to subtitled video")
        title.setProperty("role", "title")
        layout.addWidget(title)
        layout.addWidget(self._text("Karaoke Studio records your screen and your voice, "
                                    "then adds subtitles that light up word by word."))
        for n, (name, text) in enumerate(self.STEPS, 1):
            self._row(layout, n, name, text)

        box = QGroupBox("Good to know")
        notes = QVBoxLayout(box)
        notes.setContentsMargins(12, 10, 12, 10)
        notes.setSpacing(10)
        notes.addWidget(self._text(
            "<b>Grok is on.</b> It corrects the transcript for you. The "
            "transcript is sent to xAI." if app.grok_ready else
            "<b>Grok is off.</b> With an xAI key in <b>credentials.txt</b>, it corrects "
            "the transcript for you. This is optional, but saves time."))
        notes.addWidget(self._text(
            "<b>The other pages are optional.</b> Transcribe sets how the subtitles look, "
            "Subtitles edits them one by one, and Burn sets the quality and the trimming."))
        notes.addWidget(self._text(
            "<b>macOS will ask for permission</b> to record the screen, the microphone "
            "and the camera the first time."))
        layout.addWidget(box)

        foot = QHBoxLayout()
        foot.addWidget(hint("This window is in the Help menu."), 1)
        done = button("Got it", self.close, "primary")
        done.setDefault(True)
        foot.addWidget(done)
        layout.addLayout(foot)

    @staticmethod
    def _text(text):
        label = QLabel(text)
        label.setWordWrap(True)
        return label

    def _row(self, layout, n, name, text):
        badge = QLabel(str(n))
        badge.setFixedSize(24, 24)
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        badge.setProperty("role", "badge")
        badge.setProperty("state", "now")
        row = QHBoxLayout()
        row.setSpacing(12)
        row.addWidget(badge, 0, Qt.AlignmentFlag.AlignTop)
        row.addWidget(self._text(f"<b>{name}</b><br>{text}"), 1)
        layout.addLayout(row)


def main():
    app = QApplication(sys.argv)
    def excepthook(kind, value, tb):  # show slot errors in the log, not just stderr
        text = "".join(traceback.format_exception(kind, value, tb))
        sys.stderr.write(text)
        for w in app.topLevelWidgets():
            if isinstance(w, Studio):
                w.log.append_line(text.rstrip())
                w.log_btn.setChecked(True)
    sys.excepthook = excepthook
    app.setApplicationName("Karaoke Studio")
    app.setWindowIcon(QIcon(os.path.join(ROOT, "app", "icon.png")))
    theme.apply_theme(app)
    win = Studio()

    def follow_system(_scheme):
        theme.apply_theme(app)
        win.theme_changed()
    app.styleHints().colorSchemeChanged.connect(follow_system)
    win.show()
    win.show_guide_once()
    win.sync_webcam()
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
