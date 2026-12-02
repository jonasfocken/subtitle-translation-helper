import codecs
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Optional
from urllib.parse import urlparse
from urllib.request import url2pathname

from PySide6.QtCore import Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QFont, QKeySequence, QShortcut, QTextCursor
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFileDialog,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSlider,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #
PAD_MS = 250                                    # lead-in / lead-out for the padded play button
DUB_PAD_MS = 2000                               # same for the dub (second audio file)
DATA_PATH = Path("translation_data.json")
ASS_BREAK = "\\N"                               # ASS hard line break (backslash + N)
AUDIO_FILE_FILTER = "Audio (*.mka *.mp3 *.wav *.flac *.ogg *.opus *.m4a *.aac *.wma);;Alle Dateien (*)"


def to_display(text: str) -> str:
    """ASS text -> text shown in the text fields (\\N becomes a real line break)."""
    return text.replace(ASS_BREAK, "\n")


def native_path(path: str) -> str:
    """Path with the separators of the operating system (Qt file dialogs return "/" on Windows)."""
    return os.path.normpath(path) if path else path


def from_display(text: str) -> str:
    """Text from the text fields -> ASS text (real line breaks become \\N)."""
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", ASS_BREAK)


# --------------------------------------------------------------------------- #
# Reading / writing ASS (standard library only)
# --------------------------------------------------------------------------- #
TIME_RE = re.compile(r"^\s*(\d+):(\d{1,2}):(\d{1,2})(?:[.,:](\d{1,3}))?\s*$")
BRACE_RE = re.compile(r"\{([^{}]*)\}")
MEDIA_KEYS = {
    "audio file": "audio",
    "audio uri": "audio",
    "video file": "video",
    "video uri": "video",
}


def is_override_tag(content: str) -> bool:
    """{\\an8}, {\\i1} ... are override tags. {\\NText} (a line break) is not one."""
    return bool(re.match(r"\\(?![Nnh])[A-Za-z]", content))


def split_dialogue_text(text: str):
    """
    Split the text field of a Dialogue line.
    Understands {original}pretranslation and pretranslation{original}; override tags
    in front of the text are kept as prefix.
    Returns (prefix, original, pretranslation, suffix, order) or None.
    """
    match = next((m for m in BRACE_RE.finditer(text) if not is_override_tag(m.group(1))), None)
    if not match:
        return None
    before, after = text[:match.start()], text[match.end():]
    original = match.group(1)

    pos = 0                                     # leading override tags
    while True:
        m = BRACE_RE.match(before, pos)
        if m and is_override_tag(m.group(1)):
            pos = m.end()
        else:
            break
    leading_tags, before_rest = before[:pos], before[pos:]

    def plain(part: str) -> str:
        return BRACE_RE.sub("", part).strip()

    if plain(after) or not plain(before_rest):
        return before, original, after, "", "original_first"           # {original}translation
    return leading_tags, original, before_rest, after, "translation_first"  # translation{original}


def parse_ass_time(value: str) -> int:
    m = TIME_RE.match(value)
    if not m:
        return 0
    hours, minutes, seconds, fraction = m.groups()
    millis = int((fraction or "0").ljust(3, "0")[:3])
    return ((int(hours) * 60 + int(minutes)) * 60 + int(seconds)) * 1000 + millis


def format_time(ms: int) -> str:
    ms = max(0, int(ms))
    hours, rest = divmod(ms, 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    seconds, millis = divmod(rest, 1000)
    return f"{hours}:{minutes:02d}:{seconds:02d}.{millis:03d}"


@dataclass
class Entry:
    line_no: int                    # index of the line in the file
    kind: str                       # "Dialogue"
    fields: list[str]               # all comma separated fields of the line
    start_ms: int
    end_ms: int
    prefix: str                     # override tags in front of the text
    original: str                   # text inside {}
    pretranslation: str             # machine-/AI-pretranslated text
    translation: Optional[str] = None   # confirmed translation (None = not confirmed yet)
    suffix: str = ""                # tags behind {original} (translation_first only)
    order: str = "original_first"   # or "translation_first"


@dataclass
class AssDocument:
    path: str
    lines: list[str]
    newline: str
    encoding: str
    text_index: int                 # column of the "Text" field
    entries: list[Entry] = field(default_factory=list)
    video_ref: Optional[str] = None
    audio_ref: Optional[str] = None


def decode_bytes(raw: bytes) -> tuple[str, str]:
    """Decode the file and return (text, encoding to use for writing it back)."""
    if raw.startswith(codecs.BOM_UTF16_LE) or raw.startswith(codecs.BOM_UTF16_BE):
        return raw.decode("utf-16"), "utf-16"
    if raw.startswith(codecs.BOM_UTF8):
        return raw.decode("utf-8-sig"), "utf-8-sig"
    try:
        return raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace"), "utf-8-sig"


def parse_ass(path: str) -> AssDocument:
    text, encoding = decode_bytes(Path(path).read_bytes())
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.replace("\r\n", "\n").split("\n")

    doc = AssDocument(path=path, lines=lines, newline=newline, encoding=encoding, text_index=-1)
    section = ""
    columns: Optional[list[str]] = None
    start_col = end_col = -1

    for line_no, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped.lower()
            continue

        if section == "[events]":
            lowered = stripped.lower()
            if lowered.startswith("format:"):
                columns = [c.strip().lower() for c in stripped.split(":", 1)[1].split(",")]
                try:
                    start_col, end_col = columns.index("start"), columns.index("end")
                    doc.text_index = columns.index("text")
                except ValueError:
                    columns = None
            elif lowered.startswith("dialogue:") and columns:
                kind, _, rest = line.partition(":")
                fields = rest.lstrip().split(",", len(columns) - 1)
                if len(fields) < len(columns):
                    continue
                result = split_dialogue_text(fields[doc.text_index])
                if not result:
                    continue
                prefix, original, pretranslation, suffix, order = result
                if not original.strip() and not pretranslation.strip():
                    continue
                doc.entries.append(
                    Entry(
                        line_no=line_no,
                        kind=kind,
                        fields=fields,
                        start_ms=parse_ass_time(fields[start_col]),
                        end_ms=parse_ass_time(fields[end_col]),
                        prefix=prefix,
                        original=original,
                        pretranslation=pretranslation,
                        suffix=suffix,
                        order=order,
                    )
                )
        else:
            key, separator, value = line.partition(":")
            key = key.strip().lower()
            if separator and key in MEDIA_KEYS and value.strip():
                setattr(doc, MEDIA_KEYS[key] + "_ref", value.strip())
    return doc


def build_output(doc: AssDocument) -> str:
    """Rebuild the file; the original is always written inside {} in its original position."""
    out = list(doc.lines)
    for entry in doc.entries:
        translation = entry.translation if entry.translation is not None else entry.pretranslation
        if entry.order == "translation_first":
            new_text = entry.prefix + translation + "{" + entry.original + "}" + entry.suffix
        else:
            new_text = entry.prefix + "{" + entry.original + "}" + translation
        fields = list(entry.fields)
        fields[doc.text_index] = new_text
        out[entry.line_no] = f"{entry.kind}: " + ",".join(fields)
    return doc.newline.join(out)


def write_output(doc: AssDocument, path: str) -> None:
    Path(path).write_bytes(build_output(doc).encode(doc.encoding))


def resolve_media(ass_path: str, ref: Optional[str]) -> Optional[str]:
    """Find the media file named in the ASS (absolute, relative, or just the file name)."""
    if not ref or ref.startswith("?"):          # ?dummy:... = Aegisub dummy video
        return None
    ref = ref.strip()
    if ref.lower().startswith("file:"):
        ref = url2pathname(urlparse(ref).path)
    base = Path(ass_path).resolve().parent
    path = Path(ref.replace("\\", "/") if os.sep == "/" else ref)
    candidates = [path if path.is_absolute() else base / path, base / PureWindowsPath(ref).name]
    for candidate in candidates:
        try:
            if candidate.is_file():
                return str(candidate)
        except OSError:
            pass
    return None


# --------------------------------------------------------------------------- #
# JSON data store
# --------------------------------------------------------------------------- #
class DataStore:
    """
    Persistent progress for all ASS files:

    {
      "version": 1,
      "files": {
        "<ass path>": {
          "last_index": 12,
          "video": "...", "audio": "...",
          "translations": {"<line number>": {"original": "...", "translation": "..."}},
          "drafts": {"<line number>": "..."}
        }
      }
    }
    """

    def __init__(self, path: Path):
        self.path = path
        self.data: dict = {"version": 1, "files": {}}
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("files"), dict):
                self.data = loaded
        except (OSError, ValueError):
            pass

    def for_file(self, ass_path: str) -> dict:
        key = os.path.normcase(os.path.abspath(ass_path))
        file_data = self.data["files"].setdefault(key, {})
        file_data.setdefault("last_index", 0)
        file_data.setdefault("translations", {})
        file_data.setdefault("drafts", {})
        return file_data

    def save(self) -> None:
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)


# --------------------------------------------------------------------------- #
# Widget helpers
# --------------------------------------------------------------------------- #
class TranslationEdit(QPlainTextEdit):
    """Enter = save and continue, Shift+Enter = insert a line break."""

    submit = Signal()

    def keyPressEvent(self, event) -> None:
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            if event.modifiers() & Qt.ShiftModifier:
                self.insertPlainText("\n")
            else:
                self.submit.emit()
            return
        super().keyPressEvent(event)


# --------------------------------------------------------------------------- #
# Main window
# --------------------------------------------------------------------------- #
class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Untertitel-Übersetzer")
        self.resize(1400, 860)

        self.store = DataStore(DATA_PATH)
        self.doc: Optional[AssDocument] = None
        self.file_data: dict = {}
        self.entries: list[Entry] = []
        self.index = 0
        self.translation_memory: dict[str, str] = {}    # original -> translation (current file)
        self.video_path: Optional[str] = None
        self.audio_path: Optional[str] = None
        self.dub_audio_path: Optional[str] = None       # optional second audio file (dub)

        self._video_source: Optional[str] = None
        self._audio_source: Optional[str] = None
        self._dub_source: Optional[str] = None
        self._ready_players: set = set()    # players whose media is loaded and set up
        self._load_pending = False
        self._last_sync_time = 0.0
        self._playing = False
        self._active_key: Optional[tuple[str, int]] = None   # (source, padding) being played
        self._playback_source = "original"                   # "original" or "dub"
        self._dragging = False
        self._seek_done = True
        self._play_started_at = 0.0
        self.segment_start_ms = 0
        self.segment_end_ms = 1

        self._build_ui()
        self._build_menu()
        self._build_players()
        self._set_enabled(False)
        self._update_dub_controls()

    # ------------------------------------------------------------------ UI --
    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        grid = QGridLayout(central)

        # video / audio-only placeholder
        self.video_widget = QVideoWidget()
        self.audio_only_placeholder = QLabel("🔊  Nur Audio")
        self.audio_only_placeholder.setAlignment(Qt.AlignCenter)
        self.audio_only_placeholder.setStyleSheet("background:black; color:#aaa; font-size:26px;")
        self.video_stack = QStackedWidget()
        self.video_stack.addWidget(self.video_widget)
        self.video_stack.addWidget(self.audio_only_placeholder)
        self.video_stack.setMinimumSize(560, 315)
        grid.addWidget(self.video_stack, 0, 0)

        # text fields on the right: previous line / current line / next line
        text_font = QFont()
        text_font.setPointSize(13)
        context_font = QFont()
        context_font.setPointSize(10)
        self._previous_captions: list[QLabel] = []
        self._next_captions: list[QLabel] = []
        self._after_next_captions: list[QLabel] = []

        self.original_previous_view = self._make_context_view(context_font)
        self.original_view = QPlainTextEdit()
        self.original_view.setReadOnly(True)
        self.original_view.setFont(text_font)
        self.original_next_view = self._make_context_view(context_font)
        self.original_after_next_view = self._make_context_view(context_font)
        original_box = self._make_text_box(
            "Originaltext (nicht editierbar)",
            self.original_previous_view, self.original_view,
            self.original_next_view, self.original_after_next_view)

        self.translation_previous_view = self._make_context_view(context_font)
        self.translation_edit = TranslationEdit()
        self.translation_edit.setFont(text_font)
        self.translation_edit.setToolTip("Enter: Speichern und weiter    Shift+Enter: Zeilenumbruch")
        self.translation_next_view = self._make_context_view(context_font)
        self.translation_after_next_view = self._make_context_view(context_font)
        translation_box = self._make_text_box(
            "Übersetzung  –  Enter: Speichern und weiter, Shift+Enter: Zeilenumbruch",
            self.translation_previous_view, self.translation_edit,
            self.translation_next_view, self.translation_after_next_view)

        self.break_warning_label = QLabel()
        self.hint_label = QLabel()
        self.hint_label.setStyleSheet("color:#2f7fd1;")

        right = QVBoxLayout()
        right.addWidget(original_box, 1)
        right.addWidget(translation_box, 1)
        right.addWidget(self.break_warning_label)
        right.addWidget(self.hint_label)
        grid.addLayout(right, 0, 1)

        # playback controls (bottom left)
        self.play_button = QPushButton("▶")
        self.play_button.setFixedSize(52, 52)
        self.play_button.setToolTip("Aktuelle Zeile mit dem Original-Ton abspielen (F5)")
        self.play_padded_button = QPushButton(f"▶\n±{PAD_MS} ms")
        self.play_padded_button.setFixedSize(72, 52)
        self.play_padded_button.setToolTip(
            f"Zeile mit dem Original-Ton und {PAD_MS} Millisekunden Vor- und Nachlauf abspielen (F6)")
        play_font = self.play_button.font()
        play_font.setPointSize(14)
        self.play_button.setFont(play_font)

        dub_hint = ("Nur aktiv, wenn eine zweite Audio-Datei (Dub) geladen ist "
                    "(Rechtsklick oder Menü Datei).")
        self.dub_play_button = QPushButton("▶\nDub")
        self.dub_play_button.setFixedSize(52, 52)
        self.dub_play_button.setToolTip(f"Aktuelle Zeile mit dem Dub-Ton abspielen (F7). {dub_hint}")
        self.dub_play_padded_button = QPushButton(f"▶ Dub\n±{DUB_PAD_MS} ms")
        self.dub_play_padded_button.setFixedSize(90, 52)
        self.dub_play_padded_button.setToolTip(
            f"Zeile mit dem Dub-Ton und {DUB_PAD_MS} Millisekunden Vor- und Nachlauf abspielen (F8). "
            f"{dub_hint}")

        self.progress_slider = QSlider(Qt.Horizontal)
        self.progress_slider.setRange(0, 1)
        self.time_label = QLabel("0.00 / 0.00 s")
        self.audio_only_checkbox = QCheckBox("Nur Audio abspielen")
        self.audio_only_checkbox.setChecked(False)

        info_row = QHBoxLayout()
        info_row.addWidget(self.audio_only_checkbox)
        info_row.addStretch(1)
        info_row.addWidget(self.time_label)
        slider_box = QVBoxLayout()
        slider_box.addWidget(self.progress_slider)
        slider_box.addLayout(info_row)

        controls = QHBoxLayout()
        controls.addWidget(self.play_button, 0, Qt.AlignTop)
        controls.addWidget(self.play_padded_button, 0, Qt.AlignTop)
        controls.addSpacing(10)
        controls.addWidget(self.dub_play_button, 0, Qt.AlignTop)
        controls.addWidget(self.dub_play_padded_button, 0, Qt.AlignTop)
        controls.addLayout(slider_box, 1)
        grid.addLayout(controls, 1, 0)

        # navigation buttons (bottom right)
        self.back_button = QPushButton("◀ Zurück")
        self.back_button.setToolTip("Vorherige Zeile (Alt+Links)")
        self.next_button = QPushButton("Speichern / Weiter ▶")
        self.next_button.setToolTip("Speichern und zur nächsten Zeile (Enter / Strg+Enter)")
        for button in (self.back_button, self.next_button):
            button.setMinimumHeight(48)
        buttons = QHBoxLayout()
        buttons.addWidget(self.back_button, 1)
        buttons.addWidget(self.next_button, 1)
        grid.addLayout(buttons, 1, 1)

        grid.setColumnStretch(0, 3)
        grid.setColumnStretch(1, 2)
        grid.setRowStretch(0, 1)

        self.position_label = QLabel()
        self.statusBar().addPermanentWidget(self.position_label)

        # signals
        self.play_button.clicked.connect(lambda: self.play_segment(0))
        self.play_padded_button.clicked.connect(lambda: self.play_segment(PAD_MS))
        self.dub_play_button.clicked.connect(lambda: self.play_segment(0, "dub"))
        self.dub_play_padded_button.clicked.connect(lambda: self.play_segment(DUB_PAD_MS, "dub"))
        self.back_button.clicked.connect(self.on_back_clicked)
        self.next_button.clicked.connect(self.on_next_clicked)
        self.translation_edit.submit.connect(self.on_next_clicked)
        self.translation_edit.textChanged.connect(self._update_break_warning)
        self.audio_only_checkbox.toggled.connect(self._on_mode_toggled)
        self.progress_slider.sliderPressed.connect(lambda: setattr(self, "_dragging", True))
        self.progress_slider.sliderReleased.connect(lambda: setattr(self, "_dragging", False))
        self.progress_slider.valueChanged.connect(self._on_slider_changed)

        QShortcut(QKeySequence("F5"), self, activated=lambda: self.play_segment(0))
        QShortcut(QKeySequence("F6"), self, activated=lambda: self.play_segment(PAD_MS))
        QShortcut(QKeySequence("F7"), self, activated=lambda: self.play_segment(0, "dub"))
        QShortcut(QKeySequence("F8"), self, activated=lambda: self.play_segment(DUB_PAD_MS, "dub"))
        QShortcut(QKeySequence("Alt+Left"), self, activated=self.on_back_clicked)
        QShortcut(QKeySequence("Ctrl+Return"), self, activated=self.on_next_clicked)

    @staticmethod
    def _make_context_view(font: QFont) -> QPlainTextEdit:
        """Small, dimmed, read-only field (two lines high) for a neighbouring line."""
        view = QPlainTextEdit()
        view.setReadOnly(True)
        view.setFont(font)
        view.setFocusPolicy(Qt.ClickFocus)      # not reachable with Tab, but selectable
        view.setStyleSheet("QPlainTextEdit { color: #808080; }")
        view.setFixedHeight(view.fontMetrics().lineSpacing() * 2 + 14)
        return view

    def _make_text_box(self, title: str, previous_view: QPlainTextEdit,
                       current_view: QPlainTextEdit, next_view: QPlainTextEdit,
                       after_next_view: QPlainTextEdit) -> QGroupBox:
        """Group box: previous line, current line, next line, line after the next."""
        box = QGroupBox(title)
        layout = QVBoxLayout(box)
        layout.setSpacing(2)
        previous_caption = QLabel("Vorherige Zeile")
        next_caption = QLabel("Nächste Zeile")
        after_next_caption = QLabel("Übernächste Zeile")
        for caption in (previous_caption, next_caption, after_next_caption):
            caption.setStyleSheet("color:#808080; font-size:9pt;")
        self._previous_captions.append(previous_caption)
        self._next_captions.append(next_caption)
        self._after_next_captions.append(after_next_caption)
        layout.addWidget(previous_caption)
        layout.addWidget(previous_view)
        layout.addWidget(current_view, 1)
        layout.addWidget(next_caption)
        layout.addWidget(next_view)
        layout.addWidget(after_next_caption)
        layout.addWidget(after_next_view)
        return box

    def _build_menu(self) -> None:
        menu = self.menuBar().addMenu("&Datei")
        open_action = QAction("ASS-Datei öffnen …", self, shortcut=QKeySequence.Open,
                              triggered=self.open_file_dialog)
        audio_action = QAction("Audio-Datei wählen …", self,
                               triggered=lambda: self.choose_media("audio"))
        video_action = QAction("Video-Datei wählen …", self,
                               triggered=lambda: self.choose_media("video"))
        self.dub_action = QAction("Zweite Audio-Datei (Dub) laden …", self,
                                  triggered=self.choose_dub_audio)
        self.remove_dub_action = QAction("Zweite Audio-Datei (Dub) entfernen", self,
                                         triggered=self.remove_dub_audio)
        goto_action = QAction("Springe zu Zeile …", self, shortcut=QKeySequence("Ctrl+G"),
                              triggered=self.go_to_entry)
        write_action = QAction("Ausgabedatei jetzt schreiben …", self,
                               triggered=self.write_output_dialog)
        quit_action = QAction("Beenden", self, shortcut=QKeySequence.Quit, triggered=self.close)
        for action in (open_action, audio_action, video_action, self.dub_action,
                       self.remove_dub_action, goto_action, write_action):
            menu.addAction(action)
        menu.addSeparator()
        menu.addAction(quit_action)

    def _build_players(self) -> None:
        # video_player shows the picture (silent if there is an audio file),
        # audio_player plays the sound from "Audio File:".
        self.video_player = QMediaPlayer(self)
        self.video_audio_output = QAudioOutput(self)
        self.video_player.setVideoOutput(self.video_widget)
        self.audio_player = QMediaPlayer(self)
        self.audio_output = QAudioOutput(self)
        self.audio_player.setAudioOutput(self.audio_output)
        self.dub_player = QMediaPlayer(self)            # second audio file (dub)
        self.dub_audio_output = QAudioOutput(self)
        self.dub_player.setAudioOutput(self.dub_audio_output)
        self.video_player.mediaStatusChanged.connect(
            lambda status: self._on_media_status(status, self.video_player))
        self.audio_player.mediaStatusChanged.connect(
            lambda status: self._on_media_status(status, self.audio_player))
        self.dub_player.mediaStatusChanged.connect(
            lambda status: self._on_media_status(status, self.dub_player))
        for name, player in (("Video", self.video_player), ("Audio", self.audio_player),
                             ("Dub", self.dub_player)):
            player.errorOccurred.connect(
                lambda _error, message, n=name:
                self.statusBar().showMessage(f"{n}-Fehler: {message}", 8000)
            )
        self.timer = QTimer(self)
        self.timer.setInterval(15)
        self.timer.timeout.connect(self._tick)

    def _set_enabled(self, enabled: bool) -> None:
        for widget in (self.play_button, self.play_padded_button, self.back_button,
                       self.next_button, self.translation_edit, self.progress_slider,
                       self.audio_only_checkbox):
            widget.setEnabled(enabled)

    def ask_yes_no(self, title: str, text: str, default_yes: bool = False,
                   icon=QMessageBox.Icon.Warning) -> bool:
        """Yes/no question with German button labels."""
        box = QMessageBox(icon, title, text, QMessageBox.NoButton, self)
        yes = box.addButton("Ja", QMessageBox.ButtonRole.YesRole)
        no = box.addButton("Nein", QMessageBox.ButtonRole.NoRole)
        box.setDefaultButton(yes if default_yes else no)
        box.exec()
        return box.clickedButton() is yes

    # ------------------------------------------------------- loading files --
    def open_file_dialog(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "ASS-Datei öffnen", "", "ASS-Untertitel (*.ass *.ssa);;Alle Dateien (*)"
        )
        if path:
            self.load_file(native_path(path))

    def load_file(self, path: str) -> None:
        if self.doc:
            self._persist_state()
        try:
            doc = parse_ass(path)
        except (OSError, UnicodeError) as error:
            QMessageBox.critical(self, "Fehler", f"Datei konnte nicht gelesen werden:\n{error}")
            return
        if not doc.entries:
            QMessageBox.warning(
                self, "Keine Zeilen",
                "Keine Dialogue-Zeilen im Format {Original}Übersetzung "
                "oder Übersetzung{Original} gefunden."
            )
            return

        self.stop_playback(reset=False)
        self.doc = doc
        self.entries = doc.entries
        self.file_data = self.store.for_file(path)

        # re-apply stored translations (only if the original text is still the same)
        for entry in self.entries:
            record = self.file_data["translations"].get(str(entry.line_no))
            if record and record.get("original") == entry.original:
                entry.translation = record.get("translation")
        # same original text again -> reuse the earlier translation
        self.translation_memory = {
            e.original: e.translation for e in self.entries if e.translation is not None}

        # media: stored choice > reference in the ASS
        saved_video = self.file_data.get("video")
        saved_audio = self.file_data.get("audio")
        self.video_path = (native_path(saved_video) if saved_video and os.path.isfile(saved_video)
                           else resolve_media(path, doc.video_ref))
        self.audio_path = (native_path(saved_audio) if saved_audio and os.path.isfile(saved_audio)
                           else resolve_media(path, doc.audio_ref))
        self._video_source = self._audio_source = self._dub_source = None
        saved_dub = self.file_data.get("dub_audio")
        self.dub_audio_path = (
            native_path(saved_dub) if saved_dub and os.path.isfile(saved_dub) else None)
        for kind, ref, current, label in (("audio", doc.audio_ref, self.audio_path, "Audio"),
                                          ("video", doc.video_ref, self.video_path, "Video")):
            if ref and not ref.startswith("?") and not current:
                QMessageBox.information(
                    self, f"{label}-Datei nicht gefunden",
                    f"„{ref}“ (aus der ASS-Datei) wurde nicht gefunden.\n"
                    f"Bitte die {label}-Datei jetzt auswählen."
                )
                self.choose_media(kind, reload_view=False)

        self.setWindowTitle(f"Untertitel-Übersetzer – {Path(path).name}")
        self._set_enabled(True)
        self._update_sources()
        self._update_dub_controls()
        self._apply_track_mode()

        index = self.file_data.get("last_index", 0)
        if not isinstance(index, int) or not 0 <= index < len(self.entries):
            index = next((i for i, e in enumerate(self.entries) if e.translation is None), 0)
        self.show_entry(index)
        done = sum(e.translation is not None for e in self.entries)
        note = "" if (self.audio_path or self.video_path) else \
            "  Keine Medien gefunden – Datei → Audio-Datei / Video-Datei wählen."
        self.statusBar().showMessage(
            f"{len(self.entries)} Zeilen geladen, {done} bereits übersetzt.{note}", 8000
        )

    def choose_media(self, kind: str = "video", reload_view: bool = True) -> None:
        if not self.doc:
            return
        if kind == "audio":
            title = "Audio-Datei wählen (Ton)"
            file_filter = AUDIO_FILE_FILTER
        else:
            title = "Video-Datei wählen"
            file_filter = "Video (*.mkv *.mp4 *.avi *.webm *.mov *.m4v *.wmv);;Alle Dateien (*)"
        path, _ = QFileDialog.getOpenFileName(
            self, title, str(Path(self.doc.path).parent), file_filter)
        if not path:
            return
        path = native_path(path)
        if kind == "audio":
            self.audio_path = path
        else:
            self.video_path = path
        self.file_data[kind] = path
        if reload_view:
            self._update_sources()
            self._apply_track_mode()
            self._show_frame()
            self._persist_state()

    def choose_dub_audio(self) -> None:
        """Load a second audio file (the dub) for the "Dub" play buttons."""
        if not self.doc:
            return
        start_dir = str(Path(self.dub_audio_path or self.audio_path or self.doc.path).parent)
        path, _ = QFileDialog.getOpenFileName(
            self, "Zweite Audio-Datei (Dub) wählen", start_dir, AUDIO_FILE_FILTER)
        if not path:
            return
        path = native_path(path)
        self.stop_playback(reset=False)
        self.dub_audio_path = path
        self.file_data["dub_audio"] = path
        self._update_sources()
        self._update_dub_controls()
        self._show_frame()
        self._persist_state()

    def remove_dub_audio(self) -> None:
        if not self.doc or not self.dub_audio_path:
            return
        self.stop_playback(reset=False)
        self.dub_audio_path = None
        self.file_data.pop("dub_audio", None)
        self._update_sources()
        self._update_dub_controls()
        self._show_frame()
        self._persist_state()

    def _update_dub_controls(self) -> None:
        """The dub buttons are only active while a second audio file is loaded."""
        has_doc = self.doc is not None
        has_dub = has_doc and self.dub_audio_path is not None
        self.dub_play_button.setEnabled(has_dub)
        self.dub_play_padded_button.setEnabled(has_dub)
        self.dub_action.setEnabled(has_doc)
        self.remove_dub_action.setEnabled(has_dub)

    def contextMenuEvent(self, event) -> None:
        """Right click (text fields keep their own copy/paste menu)."""
        menu = QMenu(self)
        menu.addAction(self.dub_action)
        menu.addAction(self.remove_dub_action)
        menu.exec(event.globalPos())

    # ------------------------------------------------------------- display --
    def _entry_key(self, index: Optional[int] = None) -> str:
        return str(self.entries[self.index if index is None else index].line_no)

    def _base_text(self, index: int) -> tuple[str, str]:
        """Text to start from (ASS form) and an optional hint for the user."""
        entry = self.entries[index]
        if entry.translation is not None:
            return entry.translation, ""
        if entry.original in self.translation_memory:
            return (self.translation_memory[entry.original],
                    "Übersetzung einer früheren identischen Zeile übernommen.")
        return entry.pretranslation, ""

    def _text_for(self, index: int) -> str:
        """Text of an entry in ASS form: unsaved draft, else saved/proposed text."""
        draft = self.file_data["drafts"].get(self._entry_key(index))
        return draft if draft is not None else self._base_text(index)[0]

    def _update_context(self) -> None:
        """Fill the read-only fields: previous line, next line, line after the next."""
        def entry_at(offset: int) -> Optional[Entry]:
            position = self.index + offset
            return self.entries[position] if 0 <= position < len(self.entries) else None

        slots = (
            # offset, original view, translation view, captions, caption text
            (-1, self.original_previous_view, self.translation_previous_view,
             self._previous_captions, "Vorherige Zeile"),
            (1, self.original_next_view, self.translation_next_view,
             self._next_captions, "Nächste Zeile"),
            (2, self.original_after_next_view, self.translation_after_next_view,
             self._after_next_captions, "Übernächste Zeile"),
        )
        for offset, original_view, translation_view, captions, label in slots:
            entry = entry_at(offset)
            if entry is None:
                original_view.setPlainText("")
                translation_view.setPlainText("")
                caption_text = f"{label} (keine)"
            else:
                position = self.index + offset
                original_view.setPlainText(to_display(entry.original))
                translation_view.setPlainText(to_display(self._text_for(position)))
                caption_text = f"{label} ({position + 1})"
            for caption in captions:
                caption.setText(caption_text)

    def show_entry(self, index: int) -> None:
        self.index = index
        entry = self.entries[index]
        base, hint = self._base_text(index)
        draft = self.file_data["drafts"].get(self._entry_key())
        text = draft if draft is not None else base
        if draft is not None:
            hint = "Ungespeicherter Entwurf wiederhergestellt."

        self.original_view.setPlainText(to_display(entry.original))
        self.translation_edit.setPlainText(to_display(text))
        self.translation_edit.moveCursor(QTextCursor.End)
        self.hint_label.setText(hint)
        self._update_break_warning()
        self._update_context()

        is_last = index == len(self.entries) - 1
        self.back_button.setEnabled(index > 0)
        self.next_button.setText("Speichern & Fertig ✔" if is_last else "Speichern / Weiter ▶")
        self.position_label.setText(
            f"Zeile {index + 1} / {len(self.entries)}   |   "
            f"{format_time(entry.start_ms)} – {format_time(entry.end_ms)}   |   "
            f"{'✔ gespeichert' if entry.translation is not None else 'offen'}"
        )
        self.stop_playback(reset=False)
        self._show_frame()
        self.translation_edit.setFocus()

    def _current_text(self) -> str:
        """Text of the translation field in ASS form (real line breaks -> \\N)."""
        return from_display(self.translation_edit.toPlainText())

    def _update_break_warning(self) -> None:
        if not self.entries:
            return
        original_breaks = self.entries[self.index].original.count(ASS_BREAK)
        translation_breaks = self._current_text().count(ASS_BREAK)
        if original_breaks == translation_breaks:
            self.break_warning_label.setStyleSheet("color:#2e9e4f;")
            self.break_warning_label.setText(
                f"✓ Zeilenumbrüche: Original {original_breaks}, Übersetzung {translation_breaks}")
        else:
            self.break_warning_label.setStyleSheet("color:#d93025; font-weight:bold;")
            self.break_warning_label.setText(
                f"⚠ Zeilenumbrüche weichen ab: Original {original_breaks}, "
                f"Übersetzung {translation_breaks}")

    # ---------------------------------------------------------- navigation --
    def _save_draft(self) -> None:
        """Remember unsaved changes of the current entry."""
        if not self.entries:
            return
        key = self._entry_key()
        base, _ = self._base_text(self.index)
        text = self._current_text()
        if text != base:
            self.file_data["drafts"][key] = text
        else:
            self.file_data["drafts"].pop(key, None)

    def _write_store(self) -> None:
        try:
            self.store.save()
        except OSError as error:
            self.statusBar().showMessage(
                f"Zwischenspeicher konnte nicht geschrieben werden: {error}", 8000)

    def _persist_state(self) -> None:
        """Save draft, position and media choice, then write the JSON file."""
        if not self.doc:
            return
        self._save_draft()
        self.file_data["last_index"] = self.index
        if self.video_path:
            self.file_data["video"] = self.video_path
        if self.audio_path:
            self.file_data["audio"] = self.audio_path
        if self.dub_audio_path:
            self.file_data["dub_audio"] = self.dub_audio_path
        self._write_store()

    def on_back_clicked(self) -> None:
        if not self.entries or self.index == 0:
            return
        self._save_draft()
        self.show_entry(self.index - 1)

    def on_next_clicked(self) -> None:
        if not self.entries:
            return
        entry = self.entries[self.index]
        text = self._current_text()
        original_breaks, translation_breaks = entry.original.count(ASS_BREAK), text.count(ASS_BREAK)
        if original_breaks != translation_breaks:
            confirmed = self.ask_yes_no(
                "Zeilenumbrüche weichen ab",
                f"Der Originaltext enthält {original_breaks} Zeilenumbruch/-umbrüche, "
                f"die Übersetzung {translation_breaks}.\n\nTrotzdem speichern?",
            )
            if not confirmed:
                self.translation_edit.setFocus()
                return

        entry.translation = text
        self.translation_memory[entry.original] = text
        self.file_data["translations"][str(entry.line_no)] = {
            "original": entry.original, "translation": text}
        self.file_data["drafts"].pop(str(entry.line_no), None)

        if self.index < len(self.entries) - 1:
            self.file_data["last_index"] = self.index + 1
            self._write_store()
            self.show_entry(self.index + 1)
        else:
            self.file_data["last_index"] = self.index
            self._write_store()
            self.position_label.setText(self.position_label.text().replace("offen", "✔ gespeichert"))
            self._finish()

    def go_to_entry(self) -> None:
        if not self.entries:
            return
        number, ok = QInputDialog.getInt(
            self, "Springe zu Zeile", "Zeile:", self.index + 1, 1, len(self.entries)
        )
        if ok:
            self._save_draft()
            self.show_entry(number - 1)

    # -------------------------------------------------------------- output --
    def _finish(self) -> None:
        open_count = sum(e.translation is None for e in self.entries)
        message = "Alle Zeilen wurden durchgearbeitet.\n"
        if open_count:
            message += (f"\nHinweis: {open_count} Zeile(n) wurden nicht bestätigt, "
                        "dort wird die Vorübersetzung übernommen.\n")
        message += "\nJetzt die Ausgabedatei schreiben?"
        if self.ask_yes_no("Fertig", message, default_yes=True, icon=QMessageBox.Icon.Question):
            self.write_output_dialog()

    def write_output_dialog(self) -> None:
        if not self.doc:
            return
        source = Path(self.doc.path)
        default = str(source.with_name(source.stem + ".translated.ass"))
        path, _ = QFileDialog.getSaveFileName(
            self, "Ausgabedatei speichern", default, "ASS-Untertitel (*.ass);;Alle Dateien (*)"
        )
        if not path:
            return
        try:
            write_output(self.doc, path)
        except OSError as error:
            QMessageBox.critical(self, "Fehler", f"Datei konnte nicht geschrieben werden:\n{error}")
            return
        self.statusBar().showMessage(f"Geschrieben: {path}", 10000)

    # -------------------------------------------------------------- player --
    # The original sound always comes from "Audio File:" (audio_player); the video
    # (video_player) runs silently next to it. Only if the ASS names no audio file,
    # the sound of the video is used. The optional second audio file (dub_player) is
    # played instead of the original sound by the "Dub" buttons.
    def _loaded_players(self) -> list:
        """All players that have a media file (used for seeking and pausing)."""
        players = []
        if self.video_path:
            players.append(self.video_player)
        if self.audio_path:
            players.append(self.audio_player)
        if self.dub_audio_path:
            players.append(self.dub_player)
        return players

    def _active_players(self, source: Optional[str] = None) -> list:
        """Players that run while playing `source` ("original" or "dub")."""
        source = source or self._playback_source
        audio_only = self.audio_only_checkbox.isChecked()
        if source == "dub":
            if not self.dub_audio_path:
                return []
            players = [self.dub_player]
            if self.video_path and not audio_only:
                players.insert(0, self.video_player)
            return players
        if self.audio_path and (audio_only or not self.video_path):
            return [self.audio_player]
        players = []
        if self.video_path:
            players.append(self.video_player)
        if self.audio_path:
            players.append(self.audio_player)
        return players

    def _clock_player(self, source: Optional[str] = None) -> QMediaPlayer:
        """Player whose position drives the progress bar."""
        if (source or self._playback_source) == "dub" and self.dub_audio_path:
            return self.dub_player
        return self.audio_player if self.audio_path else self.video_player

    def _set_video_sound(self, enabled: bool) -> None:
        self.video_player.setAudioOutput(self.video_audio_output if enabled else None)

    def _seek_all(self, ms: int) -> None:
        for player in self._loaded_players():
            player.setPosition(max(0, ms))

    def _update_sources(self) -> None:
        if self.video_path != self._video_source:
            self._video_source = self.video_path
            self._ready_players.discard(self.video_player)
            self.video_player.setSource(
                QUrl.fromLocalFile(self.video_path) if self.video_path else QUrl())
        if self.audio_path != self._audio_source:
            self._audio_source = self.audio_path
            self._ready_players.discard(self.audio_player)
            self.audio_player.setSource(
                QUrl.fromLocalFile(self.audio_path) if self.audio_path else QUrl())
        if self.dub_audio_path != self._dub_source:
            self._dub_source = self.dub_audio_path
            self._ready_players.discard(self.dub_player)
            self.dub_player.setSource(
                QUrl.fromLocalFile(self.dub_audio_path) if self.dub_audio_path else QUrl())
        # use the sound of the video only if there is no separate audio file
        self._set_video_sound(not self.audio_path)

    def _apply_track_mode(self) -> None:
        audio_only = self.audio_only_checkbox.isChecked()
        self.video_stack.setCurrentIndex(1 if audio_only else 0)
        if not self.audio_path and hasattr(self.video_player, "setActiveVideoTrack"):
            if audio_only:
                self.video_player.setActiveVideoTrack(-1)
            elif self.video_player.videoTracks():
                self.video_player.setActiveVideoTrack(0)

    def _on_mode_toggled(self, _checked: bool) -> None:
        self.stop_playback(reset=False)
        self._apply_track_mode()
        self._show_frame()

    def _on_media_status(self, status, player) -> None:
        media_status = QMediaPlayer.MediaStatus
        if status == media_status.LoadedMedia:
            # pause()/setPosition() make some backends report LoadedMedia again,
            # so react only once per loaded media (otherwise: endless recursion).
            if player in self._ready_players:
                return
            self._ready_players.add(player)
            if not self._load_pending:
                self._load_pending = True
                QTimer.singleShot(0, self._after_media_loaded)
        elif (status == media_status.EndOfMedia and self._playing
              and player is self._clock_player()):
            self.stop_playback()

    def _after_media_loaded(self) -> None:
        self._load_pending = False
        self._apply_track_mode()
        if not self._playing:
            self._show_frame()

    def _configure_slider(self, start_ms: int, end_ms: int) -> None:
        self.segment_start_ms, self.segment_end_ms = start_ms, max(end_ms, start_ms + 1)
        self.progress_slider.blockSignals(True)
        self.progress_slider.setRange(0, self.segment_end_ms - self.segment_start_ms)
        self.progress_slider.setValue(0)
        self.progress_slider.blockSignals(False)
        self._update_time_label(0)

    def _update_time_label(self, relative_ms: int) -> None:
        total = (self.segment_end_ms - self.segment_start_ms) / 1000
        self.time_label.setText(f"{max(0, relative_ms) / 1000:.2f} / {total:.2f} s")

    def _show_frame(self) -> None:
        """Jump to the start of the current line (still picture) and reset the progress bar."""
        if not self.entries:
            return
        entry = self.entries[self.index]
        self._configure_slider(entry.start_ms, entry.end_ms)
        for player in self._loaded_players():
            player.pause()
        self._seek_all(entry.start_ms)

    def play_segment(self, padding_ms: int, source: str = "original") -> None:
        """Play the current line with the original sound or with the dub sound."""
        if not self.entries or not self._active_players(source):
            return
        key = (source, padding_ms)
        if self._playing:                       # clicking the same button again = stop
            previous_key = self._active_key
            self.stop_playback()
            if previous_key == key:
                return
        entry = self.entries[self.index]
        self._playback_source = source
        self._apply_track_mode()
        self._configure_slider(max(0, entry.start_ms - padding_ms), entry.end_ms + padding_ms)
        self._playing = True
        self._active_key = key
        self._seek_done = False
        self._play_started_at = self._last_sync_time = time.monotonic()
        # the sound of the video is only used for the original sound and only if there is
        # no separate audio file; the dub is never mixed with it
        self._set_video_sound(source == "original" and not self.audio_path)
        self._seek_all(self.segment_start_ms)
        for player in self._active_players():
            player.play()
        self.timer.start()
        self._update_play_buttons()

    def stop_playback(self, reset: bool = True) -> None:
        self.timer.stop()
        was_playing = self._playing
        self._playing = False
        if was_playing or reset:
            for player in self._loaded_players():
                player.pause()
        if reset:
            self._show_frame()
        self._update_play_buttons()

    def _update_play_buttons(self) -> None:
        def symbol(source: str, padding_ms: int) -> str:
            return "■" if self._playing and self._active_key == (source, padding_ms) else "▶"

        self.play_button.setText(symbol("original", 0))
        self.play_padded_button.setText(f"{symbol('original', PAD_MS)}\n±{PAD_MS} ms")
        self.dub_play_button.setText(f"{symbol('dub', 0)}\nDub")
        self.dub_play_padded_button.setText(f"{symbol('dub', DUB_PAD_MS)} Dub\n±{DUB_PAD_MS} ms")

    def _tick(self) -> None:
        clock = self._clock_player()
        position = clock.position()
        now = time.monotonic()
        if not self._seek_done:         # wait until the seek has really happened
            if abs(position - self.segment_start_ms) <= 400 or now - self._play_started_at > 1.5:
                self._seek_done = True
            else:
                return
        if position >= self.segment_end_ms:
            self.stop_playback()
            return
        # keep the video in sync with the sound if it drifts
        if (self.video_player in self._active_players() and clock is not self.video_player
                and now - self._last_sync_time > 0.5):
            self._last_sync_time = now
            if abs(self.video_player.position() - position) > 120:
                self.video_player.setPosition(position)
        relative = max(0, min(position - self.segment_start_ms, self.progress_slider.maximum()))
        if not self._dragging:
            self.progress_slider.blockSignals(True)
            self.progress_slider.setValue(relative)
            self.progress_slider.blockSignals(False)
        self._update_time_label(relative)

    def _on_slider_changed(self, value: int) -> None:
        """The user drags/clicks the progress bar -> jump inside the line."""
        self._seek_all(self.segment_start_ms + value)
        self._update_time_label(value)

    # ----------------------------------------------------------------- end --
    def closeEvent(self, event) -> None:
        self.timer.stop()
        self.video_player.stop()
        self.audio_player.stop()
        self.dub_player.stop()
        self._persist_state()
        super().closeEvent(event)


def main() -> int:
    app = QApplication(sys.argv)
    window = MainWindow()
    window.show()
    if len(sys.argv) > 1:
        QTimer.singleShot(0, lambda: window.load_file(sys.argv[1]))
    else:
        QTimer.singleShot(0, window.open_file_dialog)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
