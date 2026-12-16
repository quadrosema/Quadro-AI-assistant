"""Presentation tokens, independent of the conversation and runtime layers."""
import json
from pathlib import Path
from PySide6.QtGui import QFontDatabase
from PySide6.QtCore import QStandardPaths

THEME_PATH = Path(__file__).resolve().parents[1] / "config" / "gui_theme.json"
_registered_fonts = set()


def register_font(path):
    path = str(path)
    if path in _registered_fonts:
        return True
    if QFontDatabase.addApplicationFont(path) < 0:
        return False
    _registered_fonts.add(path)
    return True


def load_theme():
    theme = json.loads(THEME_PATH.read_text(encoding="utf-8"))
    path = THEME_PATH.parent / theme['fonts']['file']
    if not register_font(path):
        raise RuntimeError(f'Cannot load bundled pixel font: {path}')
    # The pixel font has no Arabic/emoji glyphs. Native Windows Qt normally finds
    # these fonts itself; explicit registration also covers offscreen rendering.
    for directory in QStandardPaths.standardLocations(QStandardPaths.StandardLocation.FontsLocation):
        for filename in ('segoeui.ttf', 'arial.ttf', 'seguiemj.ttf'):
            fallback = Path(directory) / filename
            if fallback.is_file():
                register_font(fallback)
    return theme


def dialog_theme(parent):
    """Use the owning shell's text preferences in nested dialogs too."""
    while parent is not None:
        theme = getattr(parent, 'theme', None)
        if theme is not None:
            return theme
        parent = parent.parentWidget()
    return load_theme()


def stylesheet(theme):
    c, f, s = theme["colors"], theme["fonts"], theme["sizes"]
    scale = s.get('text_scale', 1)
    detail, section, small, search = (round(size * scale) for size in (15, 14, 12, 16))
    borders = (THEME_PATH.parent.parent / 'assets' / 'ui').as_posix()
    return f"""
    QWidget {{ color: {c['text']}; font-family: '{f['body']}'; font-size: {s['body']}px; }}
    QMainWindow, QWidget#Shell {{ background: {c['background']}; }}
    QWidget#Sidebar {{ background: {c['sidebar']}; border-right: 1px solid {c['border']}; }}
    QWidget#Header {{ border-bottom: 1px solid {c['border']}; }}
    QLabel {{ background: transparent; border: none; }}
    QLabel#Muted {{ color: {c['muted']}; font-family: '{f['detail']}'; font-size: {detail}px; }}
    QLabel#Status {{ color: {c['cyan']}; font-family: '{f['detail']}'; font-weight: bold; }}
    QLabel#Section {{ color: {c['muted']}; font-family: '{f['detail']}'; font-size: {section}px; letter-spacing: 1px; }}
    QPushButton, QToolButton {{ background: transparent; border: 1px solid {c['border']};
        padding: 8px 12px; font-family: '{f['detail']}'; }}
    QPushButton:hover, QToolButton:hover {{ background: {c['panel']}; border-color: {c['gold']}; }}
    QPushButton:pressed, QToolButton:pressed {{ background: {c['border']}; padding-top: 10px; padding-bottom: 6px; }}
    QPushButton:focus, QToolButton:focus {{ border: 2px solid {c['cyan']}; }}
    QPushButton#Primary {{ background: {c['gold']}; color: {c['sidebar']}; font-weight: bold; }}
    QPushButton#Primary:hover {{ background: {c['text']}; }}
    QPushButton:disabled {{ color: {c['muted']}; border-color: {c['border']}; }}
    QPushButton#Quiet {{ border: none; color: {c['muted']}; padding: 4px 8px; font-size: {small}px; }}
    QLineEdit, QPlainTextEdit {{ background: transparent; border: none; padding: 8px; selection-background-color: {c['border']}; }}
    QLineEdit#Search {{ border: 1px solid {c['border']}; font-family: '{f['detail']}'; font-size: {search}px; }}
    QComboBox {{ background: {c['panel']}; border: 1px solid {c['border']}; padding: 6px; }}
    QComboBox QAbstractItemView {{ background: {c['panel']}; selection-background-color: {c['border']}; }}
    QListWidget {{ background: transparent; border: none; outline: none; }}
    QListWidget::item {{ padding: 14px 10px; border-left: 3px solid transparent; margin: 3px 0; }}
    QListWidget::item:selected {{ background: {c['panel']}; border-left-color: {c['gold']}; color: {c['text']}; }}
    QListWidget::item:hover {{ background: {c['panel']}; }}
    QScrollArea {{ background: transparent; border: none; }}
    QScrollBar:vertical {{ background: transparent; width: 8px; margin: 0; }}
    QScrollBar::handle:vertical {{ background: {c['border']}; min-height: 28px; }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
    QDialog {{ background: {c['background']}; }}
    QToolTip {{ background: {c['panel']}; color: {c['text']}; border: 1px solid {c['gold']}; }}
    QPushButton {{ border: 8px solid transparent; padding: 3px 7px;
        border-image: url("{borders}/border.svg") 8 8 8 8 stretch stretch; }}
    QPushButton:hover, QPushButton:focus {{ border: 8px solid transparent;
        border-image: url("{borders}/gold.svg") 8 8 8 8 stretch stretch; }}
    QPushButton:pressed {{ padding: 5px 7px 1px 7px; }}
    QPushButton#Primary {{ background: transparent; color: {c['sidebar']};
        border-image: url("{borders}/primary.svg") 8 8 8 8 stretch stretch; }}
    QPushButton#Quiet {{ border: 8px solid transparent; border-image: none; font-size: {detail}px; }}
    QLineEdit#Search {{ border: 8px solid transparent; padding: 3px; font-size: {search}px;
        border-image: url("{borders}/border.svg") 8 8 8 8 stretch stretch; }}
    QListWidget::item:selected {{ border-left: 4px solid {c['gold']}; }}
    QPushButton#WindowClose:hover {{ background: #743b42; }}
    """
