"""Looks for karaoke_gui.py: colors, stylesheet and icons, light and dark."""
import os

from PySide6.QtCore import QByteArray, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPalette, QPixmap
from PySide6.QtSvg import QSvgRenderer

ASSETS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app")

LIGHT = dict(
    window="#F5F6F8", side="#E9EBF0", card="#FFFFFF", field="#FFFFFF",
    line="#DFE2E8", edge="#C9CDD6", text="#1D2130", dim="#646B7B",
    accent="#3B5BDB", accent_hover="#3450C4", on_accent="#FFFFFF", pick="#DCE3FC",
    button="#FFFFFF", button_hover="#F0F2F6", off="#A4A9B5",
    danger="#C92A2A", ok="#2B8A3E",
    note="#FFF6D6", note_line="#EBD48A", note_text="#6B4E00",
    changed="#FFF3BF", match="#FFD59E", match_now="#FF9632")
DARK = dict(
    window="#1B1D24", side="#15171C", card="#242730", field="#1B1D24",
    line="#333743", edge="#454A58", text="#E8EAF0", dim="#9BA1B0",
    accent="#5C7CFA", accent_hover="#748FFC", on_accent="#FFFFFF", pick="#33406F",
    button="#2E323D", button_hover="#393E4B", off="#666C7A",
    danger="#FF8787", ok="#69DB7C",
    note="#3A3320", note_line="#6B5B2A", note_text="#FFE08A",
    changed="#4A4220", match="#7A5420", match_now="#FF9632")

colors = dict(LIGHT)      # the theme in use; apply_theme() replaces its values

# 24×24 outlines, drawn in the theme's colors
ICONS = {
    "record": "M12 3a9 9 0 1 0 0 18a9 9 0 1 0 0-18z M12 9a3 3 0 1 0 0 6a3 3 0 1 0 0-6z",
    "pipeline": "M5 4v16l14-8z",
    "transcribe": "M12 3a3 3 0 0 0-3 3v5a3 3 0 0 0 6 0V6a3 3 0 0 0-3-3z "
                  "M6 11a6 6 0 0 0 12 0 M12 17v4",
    "review": "M4 20h4L19 9l-4-4L4 16z M13 7l4 4",
    "subtitles": "M3 5h18v14H3z M7 15h4 M14 15h3 M7 11h2 M12 11h5",
    "burn": "M3 5h18v14H3z M3 9h18 M3 15h18 M8 5v4 M16 5v4 M8 15v4 M16 15v4",
}

CSS = """
QMainWindow, QDialog, QMessageBox { background: $window; }
QWidget { color: $text; font-size: 13px; }
QWidget:disabled { color: $off; }
QToolTip { background: $card; color: $text; border: 1px solid $line; }

#side { background: $side; border-right: 1px solid $line; }
#brand { font-size: 15px; font-weight: 600; }
#nav { background: transparent; border: none; outline: none; font-size: 14px; }
#nav::item { height: 36px; padding-left: 10px; border-radius: 8px; margin: 1px 0; color: $text; }
#nav::item:hover { background: $line; }
#nav::item:selected { background: $accent; color: $on_accent; }

QLabel { background: transparent; }
QLabel[role="title"] { font-size: 22px; font-weight: 600; }
QLabel[role="dim"] { color: $dim; font-size: 12px; }
QLabel[role="step"] { font-size: 14px; color: $dim; }
QLabel[role="step"][state="now"] { color: $text; font-weight: 600; }
QLabel[role="step"][state="done"] { color: $text; }
QLabel[role="badge"] { background: $line; color: $dim; border-radius: 12px; font-weight: 600; }
QLabel[role="badge"][state="now"] { background: $accent; color: $on_accent; }
QLabel[role="badge"][state="done"] { background: $ok; color: $card; }
QLabel[role="badge"][state="failed"] { background: $danger; color: $card; }
QLabel[role="step"][state="failed"] { color: $danger; }

QGroupBox { background: $card; border: 1px solid $line; border-radius: 10px;
            margin-top: 26px; padding: 8px 6px; }
QGroupBox::title { subcontrol-origin: margin; left: 2px; top: 4px;
                   color: $text; font-weight: 600; }
#project { background: $card; border: 1px solid $line; border-radius: 10px; }
#banner { background: $note; border: 1px solid $note_line; border-radius: 8px; }
#banner QLabel { color: $note_text; }

QPushButton { background: $button; border: 1px solid $edge; border-radius: 7px;
              padding: 5px 14px; min-height: 18px; }
QPushButton:hover { background: $button_hover; }
QPushButton:pressed { background: $line; }
QPushButton:disabled { color: $off; border-color: $line; background: transparent; }
QPushButton:focus { border-color: $accent; }
QPushButton[kind="primary"] { background: $accent; border-color: $accent;
                              color: $on_accent; font-weight: 600; padding: 7px 18px; }
QPushButton[kind="primary"]:hover { background: $accent_hover; }
QPushButton[kind="primary"]:disabled { background: $line; border-color: $line; color: $off; }
QPushButton[kind="danger"]:enabled { color: $danger; border-color: $danger; }
QPushButton[kind="flat"] { background: transparent; border: none; color: $dim; padding: 4px 8px; }
QPushButton[kind="flat"]:hover { color: $text; }
QPushButton[kind="flat"]:checked { color: $accent; }

QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox { background: $field; border: 1px solid $edge;
    border-radius: 6px; padding: 4px 8px; min-height: 18px;
    selection-background-color: $accent; selection-color: $on_accent; }
QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus { border-color: $accent; }
QLineEdit:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled, QComboBox:disabled {
    background: transparent; border-color: $line; }
QComboBox { padding-right: 22px; }
QComboBox::drop-down { border: none; width: 22px; }
QComboBox::down-arrow { image: url("$assets/chevron-down.svg"); width: 11px; height: 11px; }
QComboBox QLineEdit { border: none; padding: 0; background: transparent; }
QComboBox QAbstractItemView { background: $card; border: 1px solid $line; outline: none;
    selection-background-color: $pick; selection-color: $text; }
QSpinBox, QDoubleSpinBox { padding-right: 20px; }
QSpinBox::up-button, QDoubleSpinBox::up-button { subcontrol-position: top right; border: none; width: 18px; }
QSpinBox::down-button, QDoubleSpinBox::down-button { subcontrol-position: bottom right; border: none; width: 18px; }
QSpinBox::up-arrow, QDoubleSpinBox::up-arrow { image: url("$assets/chevron-up.svg"); width: 10px; height: 10px; }
QSpinBox::down-arrow, QDoubleSpinBox::down-arrow { image: url("$assets/chevron-down.svg"); width: 10px; height: 10px; }

QCheckBox { spacing: 8px; background: transparent; }
QCheckBox::indicator { width: 16px; height: 16px; border: 1px solid $edge; border-radius: 5px; background: $field; }
QCheckBox::indicator:checked { background: $accent; border-color: $accent; image: url("$assets/check.svg"); }
QCheckBox::indicator:disabled { background: $line; border-color: $line; }

QPlainTextEdit, QTableWidget { background: $card; border: 1px solid $line; border-radius: 8px;
    selection-background-color: $pick; selection-color: $text; }
QPlainTextEdit { padding: 6px; }
QPlainTextEdit:focus { border-color: $accent; }
QTableWidget { gridline-color: transparent; alternate-background-color: $window; outline: none; }
QTableWidget::item { padding: 4px 8px; border: none; }
QTableWidget::item:selected { background: $pick; color: $text; }
QTableWidget QLineEdit { border-radius: 0; padding: 0 4px; }
QHeaderView, QTableCornerButton::section { background: $card; border: none; }
QHeaderView::section { background: $card; color: $dim; border: none;
    border-bottom: 1px solid $line; padding: 5px 8px; font-weight: 600; }

QScrollBar:vertical { background: transparent; width: 10px; margin: 2px; }
QScrollBar:horizontal { background: transparent; height: 10px; margin: 2px; }
QScrollBar::handle { background: $edge; border-radius: 3px; min-height: 28px; min-width: 28px; }
QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }
QTabWidget::pane { border: none; }
QSplitter::handle { background: transparent; }
QStatusBar { background: $side; border-top: 1px solid $line; color: $dim; }
QStatusBar::item { border: none; }
QProgressBar { background: $line; border: none; border-radius: 4px; max-height: 16px; text-align: center; font-size: 11px; }
QProgressBar::chunk { background: $accent; border-radius: 4px; }
"""


def system_is_dark(app):
    return app.styleHints().colorScheme() == Qt.ColorScheme.Dark


def apply_theme(app, dark=None):
    """Style the whole application; dark=None follows the system."""
    colors.update(DARK if (system_is_dark(app) if dark is None else dark) else LIGHT)
    app.setStyle("Fusion")     # the native Mac style ignores most of a stylesheet
    pal, role = QPalette(), QPalette.ColorRole
    for r, c in ((role.Window, "window"), (role.Base, "field"), (role.Button, "button"),
                 (role.AlternateBase, "window"), (role.Highlight, "accent"),
                 (role.HighlightedText, "on_accent"), (role.Text, "text"),
                 (role.WindowText, "text"), (role.ButtonText, "text"),
                 (role.PlaceholderText, "off"), (role.ToolTipBase, "card"),
                 (role.ToolTipText, "text")):
        pal.setColor(r, QColor(colors[c]))
    app.setPalette(pal)
    css = CSS.replace("$assets", ASSETS.replace("\\", "/"))
    for name in sorted(colors, key=len, reverse=True):   # $accent_hover before $accent
        css = css.replace("$" + name, colors[name])
    app.setStyleSheet(css)


def _pixmap(path, color, size=20, ratio=2):
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><path d="{path}" '
           f'fill="none" stroke="{color}" stroke-width="1.8" stroke-linecap="round" '
           f'stroke-linejoin="round"/></svg>')
    pm = QPixmap(size * ratio, size * ratio)
    pm.setDevicePixelRatio(ratio)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    QSvgRenderer(QByteArray(svg.encode())).render(painter, QRectF(0, 0, size, size))
    painter.end()
    return pm


def nav_icon(name):
    icon = QIcon(_pixmap(ICONS[name], colors["dim"]))
    icon.addPixmap(_pixmap(ICONS[name], colors["on_accent"]), QIcon.Mode.Selected)
    return icon


def restyle(widget, **props):
    """Set the properties the stylesheet looks at, and redraw."""
    for k, v in props.items():
        widget.setProperty(k, v)
    widget.style().unpolish(widget)
    widget.style().polish(widget)
