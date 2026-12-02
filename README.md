# subtitle-translation-helper

An ASS-Subtitle translation helper with QT-GUI.
The app is used for the review of a machine-/AI-pretranslated subtitle file.
It supports ASS-Subtitles in the following format:

    {original_text}pretranslation
    pretranslation{original_text}

The original text is shown read-only, the pretranslation is shown in an editable
field and corrected by the user. In both columns the previous line and the next two
lines are shown as well (read-only) for context. In the text fields the ASS line break "\\N" is
displayed as a real line break; internally (JSON, output file) "\\N" is always used.

An optional second audio file (the dub) can be loaded via the context menu (right click)
or the File menu. Two extra play buttons then play the current line with the dub sound
instead of the original sound, so both can be compared.

The output ASS file is only written at the end. In between, all progress is kept in
"translation_data.json" saved in the working directory (for all ASS files) and re-applied on
the next start.

## Requirements

- Python 3.12 or newer
- PySide6

## Installation

```bash
git clone https://github.com/jonasfocken/subtitle-translation-helper.git
cd subtitle-translation-helper

python -m venv .venv
.venv\Scripts\activate

pip install -e .
```

## Usage

```bash
python -m subtitle_translation_helper
```

## Further development

- Add localization to the GUI (currently only German is supported)
- Load ASS-Subtitles without pretranslated text
- Add SRT-Subtitles loading
- Add more settings to the menu
- Split Frond- and Backend