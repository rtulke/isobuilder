#!/usr/bin/env python3
"""
iso_builder.py — Automated Debian-based ISO builder

Dependencies:
    pip install -r requirements.txt
    apt install xorriso cpio

Usage:
    python3 iso_builder.py                             # interactive TUI
    python3 iso_builder.py --list                      # show ISO and profile IDs
    python3 iso_builder.py --iso 1005 --profile 1002   # build to output/<profile>-<arch>.iso
    python3 iso_builder.py --iso 1005 --profile 1002 --output /tmp/out.iso --method file
    python3 iso_builder.py --lang en --list            # one-off language override

User-visible texts live in lang/<code>.json, settings in ~/.config/iso-builder/settings.json.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlparse, urljoin

# ─── Paths & Constants ────────────────────────────────────────────────────────

BASE_DIR      = Path(__file__).resolve().parent
ISO_YAML      = BASE_DIR / "iso.yaml"
PROFILES_DIR  = BASE_DIR / "profiles"
TEMPLATES_DIR = BASE_DIR / "templates"
LANG_DIR      = BASE_DIR / "lang"
# Defaults; replaced by apply_settings() if the user configured other directories
DOWNLOADS_DIR = BASE_DIR / "downloads"
OUTPUT_DIR    = BASE_DIR / "output"

APP_NAME         = "iso-builder"
FALLBACK_LANG    = "en"
LOCAL_SCHEMES    = ("path", "file")
DOWNLOAD_SCHEMES = ("http", "https", "ftp")
BUILD_METHODS    = ("initrd", "file")
VERSION          = "1.2.0"       # shown in the right-hand frame and by --version
DEFAULT_THEME    = "rose-pine"   # used until the user picks another one in the settings
# Debian installer | Anaconda (Rocky, AlmaLinux, Fedora) | Subiquity (Ubuntu Server)
INSTALLERS       = ("preseed", "kickstart", "autoinstall")

# Architecture → boot mode. Only the x86 family gets a BIOS+UEFI hybrid image.
ARCH_CONFIG: dict[str, dict] = {
    "amd64":     {"efi_only": False},
    "i386":      {"efi_only": False},
    "hurd-i386": {"efi_only": False},
    "arm64":     {"efi_only": True},
    "armhf":     {"efi_only": True},
    "ppc64el":   {"efi_only": True},
    "riscv64":   {"efi_only": True},
    "s390x":     {"efi_only": True},
    "mips64el":  {"efi_only": True},
}

LogFn      = Callable[[str], None]
ProgressFn = Callable[[int], None]


class ConfigError(Exception):
    """Invalid or unusable configuration (iso.yaml, profiles, user input)."""


def _atomic_write(path: Path, text: str) -> None:
    """Write via a temp file so an interrupted write never truncates `path`."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def user_path(value: str) -> Path:
    """Turn user input into an absolute path (expands ~, relative to cwd)."""
    return Path(value).expanduser().absolute()


def fmt_size(num_bytes: int) -> str:
    if num_bytes >= 1024 ** 3:
        return f"{num_bytes / (1024 ** 3):.1f} GB"
    return f"{num_bytes / (1024 ** 2):.0f} MB"


# ─── Translations ────────────────────────────────────────────────────────────
#
# lang/<code>.json holds nested sections of strings; "{name}" are placeholders:
#   { "meta": {"name": "Deutsch", "inherits": null}, "common": {"back": "Zurück"} }
# Lookup chain: chosen file → meta.inherits (or, for a dialect like "de_ch",
# its base "de") → English → the key itself. A dialect file therefore only
# needs the strings that differ from its base language.

def _read_lang_file(code: str) -> dict:
    try:
        data = json.loads((LANG_DIR / f"{code}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _flatten(data: dict, prefix: str = "") -> dict[str, str]:
    flat: dict[str, str] = {}
    for key, value in data.items():
        if isinstance(value, dict):
            flat.update(_flatten(value, f"{prefix}{key}."))
        elif isinstance(value, str):
            flat[f"{prefix}{key}"] = value
    return flat


def _lang_chain(code: str) -> list[str]:
    """[code, parent, …, fallback] — most specific first."""
    chain: list[str] = []
    current: Optional[str] = code
    while current and current not in chain:
        chain.append(current)
        meta = _read_lang_file(current).get("meta")
        parent = meta.get("inherits") if isinstance(meta, dict) else None
        if not parent and "_" in current:
            parent = current.split("_", 1)[0]
        current = parent if isinstance(parent, str) else None
    if FALLBACK_LANG not in chain:
        chain.append(FALLBACK_LANG)
    return chain


def available_languages() -> dict[str, str]:
    """{code: native name} of every lang/*.json, sorted by code."""
    languages: dict[str, str] = {}
    try:
        files = sorted(LANG_DIR.glob("*.json"))
    except OSError:
        return languages
    for f in files:
        meta = _read_lang_file(f.stem).get("meta")
        name = meta.get("name") if isinstance(meta, dict) else None
        languages[f.stem] = name if isinstance(name, str) and name else f.stem
    return languages


def system_language() -> str:
    """Best matching language file for the system locale (de_CH.UTF-8 → de_ch → de)."""
    languages = available_languages()
    for var in ("LC_ALL", "LC_MESSAGES", "LANG"):
        locale = os.environ.get(var, "").split(".")[0].split("@")[0].lower()
        if not locale or locale in ("c", "posix"):
            continue
        for candidate in (locale, locale.split("_")[0]):
            if candidate in languages:
                return candidate
        break
    return FALLBACK_LANG


class Translator:
    def __init__(self) -> None:
        self.code = FALLBACK_LANG
        self._strings: dict[str, str] = {}

    def load(self, code: str) -> None:
        strings: dict[str, str] = {}
        for lang in reversed(_lang_chain(code)):
            data = _read_lang_file(lang)
            data.pop("meta", None)
            strings.update(_flatten(data))
        self.code = code
        self._strings = strings

    def __call__(self, key: str, **values: object) -> str:
        text = self._strings.get(key, key)
        if values:
            try:
                return text.format(**values)
            except (KeyError, IndexError, ValueError):
                return text
        return text


t = Translator()


# ─── Settings ────────────────────────────────────────────────────────────────

def _sudo_user() -> Optional[tuple[str, int, int]]:
    """(home, uid, gid) of the invoking user when running through sudo."""
    if os.geteuid() != 0 or not os.environ.get("SUDO_USER"):
        return None
    try:
        import pwd
        entry = pwd.getpwnam(os.environ["SUDO_USER"])
        return entry.pw_dir, entry.pw_uid, entry.pw_gid
    except (ImportError, KeyError):
        return None


def config_dir() -> Path:
    """~/.config/iso-builder — under sudo still the invoking user's directory."""
    sudo = _sudo_user()
    if sudo:
        return Path(sudo[0]) / ".config" / APP_NAME
    xdg = os.environ.get("XDG_CONFIG_HOME", "")
    base = Path(xdg) if xdg and Path(xdg).is_absolute() else Path.home() / ".config"
    return base / APP_NAME


SETTINGS_FILE = config_dir() / "settings.json"


@dataclass
class Settings:
    language:      str = ""        # "" = follow the system locale
    method:        str = "initrd"  # default build method
    output_dir:    str = ""        # "" = <project>/output
    downloads_dir: str = ""        # "" = <project>/downloads
    theme:         str = ""        # "" = DEFAULT_THEME
    last_iso:      Optional[int] = None   # selection restored at next start
    last_profile:  Optional[int] = None
    setup_step:    int = 0         # 0 = first start: ask for the language once

    def effective_language(self) -> str:
        if self.language and self.language in available_languages():
            return self.language
        return system_language()


def load_settings() -> Settings:
    """Read the settings file; missing or broken values fall back to defaults."""
    settings = Settings()
    try:
        raw = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    if isinstance(raw, dict):
        for name in ("language", "method", "output_dir", "downloads_dir", "theme"):
            if isinstance(raw.get(name), str):
                setattr(settings, name, raw[name].strip())
        for name in ("last_iso", "last_profile", "setup_step"):
            value = raw.get(name)
            if isinstance(value, int) and not isinstance(value, bool):
                setattr(settings, name, value)
    if settings.method not in BUILD_METHODS:
        settings.method = "initrd"
    return settings


def save_settings(settings: Settings) -> None:
    """Write the settings file, creating ~/.config/iso-builder if needed.
    Raises OSError if that is not possible."""
    directory = SETTINGS_FILE.parent
    directory.mkdir(parents=True, exist_ok=True)
    _atomic_write(SETTINGS_FILE, json.dumps(asdict(settings), indent=2, ensure_ascii=False) + "\n")
    sudo = _sudo_user()
    if sudo:
        # Keep the files owned by the user, not by root
        for path in (directory, SETTINGS_FILE):
            try:
                os.chown(path, sudo[1], sudo[2])
            except OSError:
                pass


def apply_settings(settings: Settings, language: Optional[str] = None) -> None:
    """Make the settings effective for this process."""
    global DOWNLOADS_DIR, OUTPUT_DIR
    DOWNLOADS_DIR = user_path(settings.downloads_dir) if settings.downloads_dir else BASE_DIR / "downloads"
    OUTPUT_DIR    = user_path(settings.output_dir) if settings.output_dir else BASE_DIR / "output"
    t.load(language or settings.effective_language())


def _cli_language() -> Optional[str]:
    """--lang must be known before the UI classes are defined, i.e. before argparse runs."""
    for pos, arg in enumerate(sys.argv[1:], 1):
        value = None
        if arg in ("--lang", "-L") and pos + 1 < len(sys.argv):
            value = sys.argv[pos + 1]
        elif arg.startswith("--lang="):
            value = arg.split("=", 1)[1]
        elif arg.startswith("-L") and len(arg) > 2:
            value = arg[2:]
        if value:
            value = value.strip().lower().replace("-", "_")
            if value in available_languages():
                return value
    return None


SETTINGS = load_settings()
apply_settings(SETTINGS, _cli_language())
if not SETTINGS_FILE.exists():
    try:
        save_settings(SETTINGS)   # create the file with defaults on first start
    except OSError:
        pass

# The project's virtual environment wins over packages of the system Python: the
# distribution's Textual may be too old. The marker prevents a restart loop.
_VENV_DIR = BASE_DIR / ".venv"
if (
    os.access(_VENV_DIR / "bin" / "python", os.X_OK)
    and Path(sys.prefix).resolve() != _VENV_DIR.resolve()
    and not os.environ.get("ISO_BUILDER_VENV")
):
    os.environ["ISO_BUILDER_VENV"] = "1"
    os.execv(
        str(_VENV_DIR / "bin" / "python"),
        [str(_VENV_DIR / "bin" / "python"), str(Path(__file__).resolve()), *sys.argv[1:]],
    )

MIN_TEXTUAL = (8, 0)   # developed and tested with 8.2

try:
    import yaml
    from rich.cells import cell_len
    from rich.table import Table
    from rich.text import Text
    from textual import events, on, work
    from textual.app import App, ComposeResult
    from textual.binding import Binding
    from textual.containers import Horizontal, Vertical, VerticalScroll
    from textual.screen import ModalScreen, Screen
    from textual.widgets import (
        ContentSwitcher, Footer, Header, Label, ProgressBar,
        RichLog, Rule, Static, TextArea,
    )
    from textual.widgets import (
        DataTable as _DataTable, Input as _Input, OptionList as _OptionList, Select as _Select,
    )
    from textual.widgets.option_list import Option
    from textual.widgets.text_area import Selection
    from textual import __version__ as _textual_version
except ImportError as _exc:
    sys.stderr.write(t("err.missing_package", name=_exc.name) + "\n")
    sys.exit(1)

if tuple(int(x) for x in re.findall(r"\d+", _textual_version)[:2]) < MIN_TEXTUAL:
    sys.stderr.write(t(
        "err.old_package", name="textual", found=_textual_version,
        needed=".".join(str(x) for x in MIN_TEXTUAL),
    ) + "\n")
    sys.exit(1)


class Input(_Input):
    """Single-line input without the three-row frame."""

    def __init__(self, *args, **kwargs) -> None:
        kwargs.setdefault("compact", True)
        super().__init__(*args, **kwargs)


class Select(_Select):
    """Drop-down without the three-row frame."""

    def __init__(self, *args, **kwargs) -> None:
        kwargs.setdefault("compact", True)
        super().__init__(*args, **kwargs)


class DataTable(_DataTable):
    """Table that shows its Enter key in the key bar."""

    BINDINGS = [Binding("enter", "select_cursor", t("common.select"))]


class DownloadTable(DataTable):
    """Source list: Enter downloads the entry."""

    BINDINGS = [Binding("enter", "select_cursor", t("dlscr.download"))]


class PlainTable(DataTable):
    """Table where Enter has no meaning of its own, so it is not advertised."""

    BINDINGS = [Binding("enter", "select_cursor", show=False)]


class OptionList(_OptionList):
    """List that shows its Enter key in the key bar."""

    BINDINGS = [Binding("enter", "select", t("common.select"))]


class VimArea(TextArea):
    """Text editor with a small subset of vi: the modes normal, insert, visual (v), visual
    line (V) and a ":" command line. Keys are handled in `_normal_key`; everything else is
    the stock TextArea. `on_status` is called whenever mode or position changes."""

    MOTIONS = {     # character or key name → motion understood by _target()
        "h": "left", "left": "left", "l": "right", "right": "right",
        "k": "up", "up": "up", "j": "down", "down": "down",
        "0": "line_start", "home": "line_start", "^": "line_start",
        "$": "line_end", "end": "line_end",
        "w": "word_next", "e": "word_end", "b": "word_left",
    }

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.mode = "normal"
        self.command = ""               # text typed after ":" or "/"
        self.prefix = ":"               # ... and which of the two
        self._before_command = "normal" # mode to return to after the command line
        self._pattern = ""              # last search text
        self._forward = True            # ... and its direction ("/" or "?")
        self._range: Optional[tuple[int, int]] = None   # lines selected when ":" was typed
        self._count = ""                # digits typed before a command
        self.on_status: Callable[[], None] = lambda: None
        self.on_command: Callable[[str], None] = lambda command: None
        self._pending = ""              # first key of dd, yy, gg
        self._register = ""             # what y/d/x copied
        self._linewise = False          # ... and whether it was whole lines
        self._anchor = (0, 0)           # where v/V started

    # ── modes ────────────────────────────────────────────────────────────────

    def set_mode(self, mode: str) -> None:
        if mode in ("visual", "vline"):
            if self.mode != "command":              # coming back from a search keeps the selection
                self._anchor = self.cursor_location
        elif self.mode in ("visual", "vline"):
            self.move_cursor(self.cursor_location)      # drop the selection
        self.mode, self.command, self._pending, self._count = mode, "", "", ""
        if mode == "vline":
            self._select_lines(self.cursor_location[0])
        self.on_status()

    def leave_mode(self) -> bool:
        """Escape: back to normal mode. False if the editor already was in it."""
        if self.mode == "normal" and not self.typed:
            return False
        self.set_mode("normal")
        return True

    def _last_row(self) -> int:
        """The last line of text. A file ending in a line break has one more, empty line
        in the document; as in vi that one does not count."""
        last = self.document.line_count - 1
        return last - 1 if last > 0 and not self.document.get_line(last) else last

    def _line_len(self, row: int) -> int:
        return len(self.document.get_line(row))

    def _select_lines(self, row: int) -> None:
        """Visual line mode: select whole lines from the anchor to `row` (the cursor stays on `row`)."""
        first = self._anchor[0]
        if row >= first:
            self.selection = Selection((first, 0), (row, self._line_len(row)))
        else:
            self.selection = Selection((first, self._line_len(first)), (row, 0))
        self.scroll_cursor_visible()

    def _goto(self, location: tuple[int, int]) -> None:
        row = max(0, min(location[0], self._last_row()))
        location = (row, max(0, min(location[1], self._line_len(row))))
        if self.mode == "vline":
            self._select_lines(row)
        else:
            self.move_cursor(location, select=self.mode == "visual")

    # ── register ─────────────────────────────────────────────────────────────

    def _yank(self, text: str, linewise: bool) -> None:
        self._register, self._linewise = text, linewise
        try:
            self.app.copy_to_clipboard(text)    # also offered to the terminal's clipboard
        except Exception:
            pass

    def _line_range(self, first: int, last: int) -> tuple[tuple[int, int], tuple[int, int]]:
        """The range that removes the lines first..last completely, including one line break."""
        if last < self._last_row():
            return (first, 0), (last + 1, 0)
        if first > 0:
            return (first - 1, self._line_len(first - 1)), (last, self._line_len(last))
        return (0, 0), (last, self._line_len(last))

    def _lines_text(self, first: int, last: int) -> str:
        return "".join(self.document.get_line(row) + "\n" for row in range(first, last + 1))

    def _delete_lines(self, first: int, last: int) -> None:
        self._yank(self._lines_text(first, last), True)
        self.delete(*self._line_range(first, last))
        self.move_cursor((min(first, self._last_row()), 0))

    def _paste(self, before: bool) -> None:
        if not self._register:
            return
        row, col = self.cursor_location
        if self._linewise:
            if before:
                self.insert(self._register, (row, 0))
                self.move_cursor((row, 0))
            elif row < self._last_row():
                self.insert(self._register, (row + 1, 0))
                self.move_cursor((row + 1, 0))
            else:
                self.insert("\n" + self._register.removesuffix("\n"), (row, self._line_len(row)))
                self.move_cursor((row + 1, 0))
        else:
            at = (row, col) if before else (row, min(col + 1, self._line_len(row)))
            self.insert(self._register, at)

    # ── motions ──────────────────────────────────────────────────────────────

    @staticmethod
    def _char_class(char: str) -> int:
        return 0 if char.isspace() else 1 if char.isalnum() or char == "_" else 2

    def _word_forward(self, location: tuple[int, int], to_end: bool) -> tuple[int, int]:
        """vi's "w" (start of the next word) or, with to_end, "e" (just behind the end of the word)."""
        row, col = location
        line = self.document.get_line(row)
        if to_end:
            while col < len(line) and line[col].isspace():
                col += 1
        if col < len(line):
            kind = self._char_class(line[col])
            while col < len(line) and self._char_class(line[col]) == kind:
                col += 1
        if not to_end:
            while col < len(line) and line[col].isspace():
                col += 1
        if col >= len(line) and row < self._last_row() and (not to_end or location[1] >= len(line)):
            row += 1
            line = self.document.get_line(row)
            col = len(line) - len(line.lstrip())
            if to_end:
                return self._word_forward((row, col), True)
        return row, col

    def _word_back(self, location: tuple[int, int]) -> tuple[int, int]:
        row, col = location
        line = self.document.get_line(row)
        while col > 0 and line[col - 1].isspace():
            col -= 1
        if col == 0:
            return (row - 1, self._line_len(row - 1)) if row > 0 else (0, 0)
        kind = self._char_class(line[col - 1])
        while col > 0 and self._char_class(line[col - 1]) == kind:
            col -= 1
        return row, col

    def _target(self, motion: str, count: int) -> tuple[int, int]:
        """Where `motion`, repeated `count` times, leads from the cursor."""
        row, col = self.cursor_location
        if motion in ("up", "down"):
            row = max(0, min(row + (count if motion == "down" else -count), self._last_row()))
            return row, min(col, self._line_len(row))
        if motion in ("left", "right"):
            return row, max(0, min(col + (count if motion == "right" else -count), self._line_len(row)))
        if motion == "line_start":
            return row, 0
        if motion == "line_end":
            return row, self._line_len(row)
        location = (row, col)
        for _ in range(count):
            if motion == "word_left":
                location = self._word_back(location)
            else:
                location = self._word_forward(location, to_end=motion == "word_end")
        return location

    @staticmethod
    def _regex(pattern: str, ignore_case: bool = False) -> "re.Pattern[str]":
        """The search text as a regular expression; if it is not a valid one, taken literally."""
        flags = re.IGNORECASE if ignore_case else 0
        try:
            return re.compile(pattern, flags)
        except re.error:
            return re.compile(re.escape(pattern), flags)

    def _search(self, forward: bool) -> None:
        """Jump to the next (previous) match of the search text, wrapping around."""
        if not self._pattern:
            return
        regex = self._regex(self._pattern)
        row, col = self.cursor_location
        rows = self.document.line_count
        for step in range(rows + 1):
            current = (row + (step if forward else -step)) % rows
            starts = [m.start() for m in regex.finditer(self.document.get_line(current))]
            if step == 0:
                starts = [x for x in starts if (x > col if forward else x < col)]
            elif step == rows:      # back on the starting line: the other side of the cursor
                starts = [x for x in starts if (x <= col if forward else x >= col)]
            if starts:
                self._goto((current, starts[0] if forward else starts[-1]))
                return
        self.notify(t("fileedit.not_found", text=self._pattern), severity="warning")

    def _substitute(self, command: str, first: int, last: int) -> bool:
        """":s/old/new/flags" on the lines first..last. False if `command` is not a substitution."""
        if len(command) < 2 or command[0] != "s" or command[1].isalnum() or command[1].isspace():
            return False
        delimiter, parts, current, escaped = command[1], [], "", False
        for char in command[2:]:
            if escaped:
                current += char if char == delimiter else "\\" + char
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == delimiter and len(parts) < 2:
                parts.append(current)
                current = ""
            else:
                current += char
        parts.append(current + ("\\" if escaped else ""))
        old, new, flags = (parts + ["", ""])[:3]
        if not old or set(flags) - set("gi"):
            self.notify(t("fileedit.bad_substitute"), severity="warning")
            return True
        if self.read_only:
            return True
        regex = self._regex(old, "i" in flags)
        # vi writes the whole match as "&"; Python wants \g<0>
        new = re.sub(r"(?<!\\)&", r"\\g<0>", new).replace("\\&", "&")
        lines, total = [], 0
        try:
            for row in range(first, last + 1):
                line, count = regex.subn(new, self.document.get_line(row), count=0 if "g" in flags else 1)
                lines.append(line)
                total += count
        except (re.error, IndexError):
            self.notify(t("fileedit.bad_substitute"), severity="warning")
            return True
        if not total:
            self.notify(t("fileedit.not_found", text=old), severity="warning")
            return True
        self.replace("\n".join(lines), (first, 0), (last, self._line_len(last)))   # one undo step
        self.move_cursor((last, 0))
        self.notify(t("fileedit.replaced", count=total))
        return True

    def _run(self, command: str) -> None:
        """A line typed after ":"."""
        row = self.cursor_location[0]
        first, last = self._range or (row, row)
        match = re.match(r"(%|'<,'>|\d+,\d+|\d+)(.*)$", command)
        if match and match.group(2):
            where, command = match.groups()
            if where == "%":
                first, last = 0, self._last_row()
            elif where != "'<,'>":
                numbers = [int(n) - 1 for n in where.split(",")]
                first, last = numbers[0], numbers[-1]
            first, last = max(0, min(first, last)), min(max(first, last), self._last_row())
        if command.isdigit():
            self._goto((int(command) - 1, 0))
        elif command == "$":
            self._goto((self._last_row(), 0))
        elif not self._substitute(command, first, last):
            self.on_command(command)

    # ── changes ──────────────────────────────────────────────────────────────

    def _join(self, count: int) -> None:
        for _ in range(max(1, count - 1)):
            row = self.cursor_location[0]
            if row >= self._last_row():
                return
            head = self.document.get_line(row).rstrip()
            tail = self.document.get_line(row + 1).lstrip()
            joined = head + (" " if head and tail else "") + tail
            self.replace(joined, (row, 0), (row + 1, self._line_len(row + 1)))
            self.move_cursor((row, len(head)))

    def _indent(self, first: int, last: int, deeper: bool) -> None:
        width = self.indent_width
        for row in range(first, last + 1):
            line = self.document.get_line(row)
            if deeper:
                if line.strip():
                    self.insert(" " * width, (row, 0))
            elif line.startswith("\t"):
                self.delete((row, 0), (row, 1))
            else:
                self.delete((row, 0), (row, min(width, len(line) - len(line.lstrip(" ")))))
        line = self.document.get_line(first)
        self.move_cursor((first, len(line) - len(line.lstrip())))

    def _operate(self, operator: str, start: tuple[int, int], end: tuple[int, int]) -> None:
        """d, c or y over a range inside the text."""
        start, end = sorted((start, end))
        self._yank(self.get_text_range(start, end), False)
        if operator != "y":
            self.delete(start, end)
        self.move_cursor(start)
        if operator == "c":
            self.set_mode("insert")

    # ── keys ─────────────────────────────────────────────────────────────────

    @property
    def typed(self) -> str:
        """The part of a command typed so far, e.g. "3d"."""
        return self._count + self._pending

    async def _on_key(self, event: events.Key) -> None:
        if self.mode == "insert":
            await super()._on_key(event)
            self.on_status()
            return
        handled = self._command_key(event) if self.mode == "command" else self._normal_key(event)
        if handled or event.is_printable or event.key in ("enter", "tab", "backspace", "delete"):
            event.stop()                # in these modes a letter is a command, never text
            event.prevent_default()
        self.on_status()

    def _command_key(self, event: events.Key) -> bool:
        if event.key == "enter":
            command, prefix = self.command, self.prefix
            self.set_mode(self._before_command)
            if prefix in ("/", "?"):
                self._pattern, self._forward = command or self._pattern, prefix == "/"
                self._search(self._forward)
            elif command:
                self._run(command)
            self._range = None
        elif event.key == "backspace":
            if not self.command:
                self.set_mode(self._before_command)
            self.command = self.command[:-1]
        elif event.is_printable and event.character:
            self.command += event.character
        return True

    def _normal_key(self, event: events.Key) -> bool:
        key, char = event.key, event.character or ""
        visual = self.mode in ("visual", "vline")
        row, col = self.cursor_location

        if self._pending == "r":                    # r<character>: replace one character
            self._pending = self._count = ""
            if event.is_printable and char and col < self._line_len(row):
                self.replace(char, (row, col), (row, col + 1))
                self.move_cursor((row, col))
            return True
        if char.isdigit() and (char != "0" or self._count):
            self._count += char
            return True
        counted = bool(self._count)
        count = max(1, int(self._count or 1))
        pending, self._pending, self._count = self._pending, "", ""
        motion = self.MOTIONS.get(char) or self.MOTIONS.get(key)

        if pending in ("d", "c", "y"):              # operator + motion, or doubled for whole lines
            last = min(row + count - 1, self._last_row())
            if char == pending:
                if pending == "y":
                    self._yank(self._lines_text(row, last), True)
                elif pending == "d":
                    self._delete_lines(row, last)
                else:                               # cc: empty the lines, keep one to type into
                    self._yank(self._lines_text(row, last), True)
                    self.delete((row, 0), (last, self._line_len(last)))
                    self.set_mode("insert")
            elif motion and motion not in ("up", "down"):
                # cw changes up to the end of the word, as in vi
                target = self._target("word_end" if (pending, motion) == ("c", "word_next") else motion, count)
                if motion == "word_next" and target[0] > row:
                    target = (row, self._line_len(row))     # dw on the last word stays in the line
                self._operate(pending, (row, col), target)
            return True
        if pending in (">", "<"):
            if char == pending:
                self._indent(row, min(row + count - 1, self._last_row()), deeper=char == ">")
            return True

        if motion:
            self._goto(self._target(motion, count))
        elif char == "G":
            self._goto((count - 1 if counted else self._last_row(), 0))
        elif char == "g":
            if pending == "g":
                self._goto((count - 1 if counted else 0, 0))
            else:
                self._pending, self._count = "g", str(count) if counted else ""
        elif char in (":", "/", "?"):
            # A search may extend a selection; ":" works on the selected lines and ends it
            self._before_command = self.mode if visual and char != ":" else "normal"
            self._range = None
            if visual and char == ":":
                start, end = sorted((self.selection.start, self.selection.end))
                self._range = (start[0], end[0])
            self.mode, self.prefix, self.command = "command", char, ""
        elif char in ("n", "N"):
            for _ in range(count):
                self._search(self._forward if char == "n" else not self._forward)
        elif visual:
            start, end = sorted((self.selection.start, self.selection.end))
            if char == "y" or (char in ("d", "x", ">", "<") and not self.read_only):
                lines = self.mode == "vline"
                self.set_mode("normal")
                if char in (">", "<"):
                    self._indent(start[0], end[0], deeper=char == ">")
                elif lines and char == "y":
                    self._yank(self._lines_text(start[0], end[0]), True)
                    self.move_cursor((start[0], 0))
                elif lines:
                    self._delete_lines(start[0], end[0])
                else:
                    self._operate("y" if char == "y" else "d", start, end)
            elif char == "v":
                self.set_mode("normal" if self.mode == "visual" else "visual")
            elif char == "V":
                self.set_mode("normal" if self.mode == "vline" else "vline")
            else:
                return False
        elif char == "v":
            self.set_mode("visual")
        elif char == "V":
            self.set_mode("vline")
        elif char == "y":
            self._pending, self._count = "y", str(count) if counted else ""
        elif self.read_only:
            return False
        elif char in ("d", "c", ">", "<", "r"):
            self._pending, self._count = char, str(count) if counted else ""
        elif char in ("D", "C"):
            self._operate("d" if char == "D" else "c", (row, col), (row, self._line_len(row)))
        elif char == "x":
            self._operate("d", (row, col), (row, min(col + count, self._line_len(row))))
        elif char in ("p", "P"):
            for _ in range(count):
                self._paste(before=char == "P")
        elif char == "J":
            self._join(count)
        elif char == "u":
            self.undo()
        elif key == "ctrl+r":
            self.redo()
        elif char in ("i", "a", "I", "A", "o", "O"):
            if char == "a":
                self.move_cursor((row, min(col + 1, self._line_len(row))))
            elif char == "I":
                self.move_cursor((row, 0))
            elif char == "A":
                self.move_cursor((row, self._line_len(row)))
            elif char == "o":
                self.insert("\n", (row, self._line_len(row)))
                self.move_cursor((row + 1, 0))
            elif char == "O":
                self.insert("\n", (row, 0))
                self.move_cursor((row, 0))
            self.set_mode("insert")
        else:
            return False
        return True


class Log(RichLog):
    """Protocol area: plain text, long lines wrap instead of being cut off."""

    def __init__(self, **kwargs) -> None:
        kwargs.pop("auto_scroll", None)
        # min_width: RichLog would otherwise lay lines out 78 cells wide and cut them off
        super().__init__(wrap=True, markup=False, highlight=False, auto_scroll=True, min_width=20, **kwargs)

    def write_line(self, text: str) -> None:
        for line in str(text).split("\n"):
            self.write(Text(line))

    def text_lines(self) -> list[str]:
        return [strip.text for strip in self.lines]


def pad(text: str, width: int) -> str:
    """Left-align to a terminal width (wide characters count double)."""
    return text + " " * max(0, width - cell_len(text))


# ─── Data Models ─────────────────────────────────────────────────────────────

@dataclass
class ISOSource:
    id: int
    name: str
    url: str
    arch: str
    sha256: str = ""

    @property
    def scheme(self) -> str:
        return urlparse(self.url).scheme.lower()

    def is_local(self) -> bool:
        return self.scheme in LOCAL_SCHEMES

    def resolved_path(self) -> Optional[Path]:
        """Returns local Path for path:// or file:// URLs, else None."""
        for prefix in ("path://", "file://"):
            if self.url.startswith(prefix):
                p = Path(self.url[len(prefix):]).expanduser()
                return p if p.is_absolute() else BASE_DIR / p
        return None

    def cached_path(self) -> Path:
        filename = Path(urlparse(self.url).path).name or f"iso_{self.id}.iso"
        return DOWNLOADS_DIR / f"{self.id}_{filename}"

    def is_available(self) -> bool:
        return self.get_iso_path() is not None

    def get_iso_path(self) -> Optional[Path]:
        local = self.resolved_path()
        if local is not None:
            return local if local.is_file() else None
        cached = self.cached_path()
        return cached if cached.is_file() else None


@dataclass
class Profile:
    id: int
    description: str
    preseed: str                 # path of the answer file: preseed.cfg or kickstart
    postinstall: str = ""
    installer: str = "preseed"   # one of INSTALLERS
    boot_params: str = ""        # extra kernel parameters for the installer boot entries
    boot_timeout: Optional[int] = None   # seconds until the boot menu starts by itself; None = as shipped
    source_file: Optional[Path] = field(default=None, repr=False)

    def preseed_path(self) -> Path:
        p = Path(self.preseed).expanduser()
        return p if p.is_absolute() else BASE_DIR / p

    def postinstall_path(self) -> Optional[Path]:
        if not self.postinstall:
            return None
        p = Path(self.postinstall).expanduser()
        return p if p.is_absolute() else BASE_DIR / p

    def problems(self) -> list[str]:
        """Human-readable reasons why this profile cannot be built (empty = OK)."""
        found: list[str] = []
        if self.installer not in INSTALLERS:
            found.append(t("profile.bad_installer", value=self.installer, allowed=", ".join(INSTALLERS)))
        if "\n" in self.boot_params or "---" in self.boot_params.split():
            found.append(t("profile.bad_boot_params"))
        if self.boot_timeout is not None and not 0 <= self.boot_timeout <= 3600:
            found.append(t("profile.bad_timeout"))
        if not self.preseed:
            found.append(t("profile.no_preseed"))
        elif not self.preseed_path().is_file():
            found.append(t("profile.preseed_missing", path=self.preseed_path()))
        post = self.postinstall_path()
        if post is not None and not post.is_file():
            found.append(t("profile.postinstall_missing", path=post))
        return found


def default_output_path(iso: ISOSource, profile: Profile) -> Path:
    """<output dir>/<profile file name>-<arch>.iso"""
    stem = profile.source_file.stem if profile.source_file else f"profile_{profile.id}"
    return OUTPUT_DIR / f"{stem}-{iso.arch}.iso"


# ─── Persistence ─────────────────────────────────────────────────────────────

def load_iso_sources() -> list[ISOSource]:
    """Load iso.yaml. Raises ConfigError if the file is unusable."""
    if not ISO_YAML.exists():
        return []
    try:
        raw = yaml.safe_load(ISO_YAML.read_text(encoding="utf-8")) or []
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ConfigError(t("config.iso_yaml_unreadable", error=exc)) from exc
    if not isinstance(raw, list):
        raise ConfigError(t("config.iso_yaml_not_list"))

    sources: list[ISOSource] = []
    seen: set[int] = set()
    for pos, entry in enumerate(raw, 1):
        where = t("config.entry", pos=pos)
        if not isinstance(entry, dict):
            raise ConfigError(t("config.entry_invalid", where=where))
        missing = [k for k in ("id", "name", "url", "arch") if entry.get(k) in (None, "")]
        if missing:
            raise ConfigError(t("config.entry_missing", where=where, fields=", ".join(missing)))
        iso_id = entry["id"]
        if isinstance(iso_id, bool) or not isinstance(iso_id, int):
            raise ConfigError(t("config.entry_id_int", where=where, value=repr(iso_id)))
        if iso_id in seen:
            raise ConfigError(t("config.entry_id_dup", where=where, id=iso_id))
        seen.add(iso_id)
        sources.append(ISOSource(
            id=iso_id,
            name=str(entry["name"]),
            url=str(entry["url"]).strip(),
            arch=str(entry["arch"]).strip(),
            sha256=str(entry.get("sha256") or "").strip(),
        ))
    return sources


def _iso_yaml_header() -> str:
    """Leading comment block of the current iso.yaml (kept across rewrites)."""
    try:
        lines = ISO_YAML.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return ""
    header: list[str] = []
    for line in lines:
        if not line.startswith("#"):
            break
        header.append(line)
    return "\n".join(header) + "\n\n" if header else ""


def save_iso_sources(sources: list[ISOSource]) -> None:
    data = []
    for s in sources:
        entry: dict = {"id": s.id, "name": s.name, "url": s.url, "arch": s.arch}
        if s.sha256:
            entry["sha256"] = s.sha256
        data.append(entry)
    body = yaml.dump(data, default_flow_style=False, allow_unicode=True, sort_keys=False)
    _atomic_write(ISO_YAML, _iso_yaml_header() + body)


def _persist_url_change(old_url: str, new_url: str) -> bool:
    """Replace one URL in iso.yaml textually, keeping comments and layout."""
    try:
        text = ISO_YAML.read_text(encoding="utf-8")
        if text.count(old_url) != 1:
            return False
        _atomic_write(ISO_YAML, text.replace(old_url, new_url))
        return True
    except OSError:
        return False


def load_profiles(warn: Optional[LogFn] = None) -> list[Profile]:
    """Load all profiles. Broken files are skipped and reported through `warn`."""
    def report(msg: str) -> None:
        if warn:
            warn(msg)

    try:
        PROFILES_DIR.mkdir(parents=True, exist_ok=True)
        files = sorted(PROFILES_DIR.glob("*.yaml")) + sorted(PROFILES_DIR.glob("*.yml"))
    except OSError as exc:
        report(t("config.profiles_dir_unreadable", error=exc))
        return []

    profiles: list[Profile] = []
    for f in files:
        try:
            d = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            report(t("config.profile_unreadable", file=f.name, error=exc))
            continue
        if not isinstance(d, dict):
            report(t("config.profile_invalid", file=f.name))
            continue
        prof_id = d.get("id")
        if isinstance(prof_id, bool) or not isinstance(prof_id, int):
            report(t("config.profile_id_int", file=f.name))
            continue
        # The key names the installer: "preseed:", "kickstart:" or "autoinstall:"
        installer = next((k for k in INSTALLERS if str(d.get(k) or "").strip()), "preseed")
        timeout = d.get("boot_timeout")
        if timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, int)):
            timeout = -1   # reported by Profile.problems()
        profiles.append(Profile(
            id=prof_id,
            description=str(d.get("description") or ""),
            preseed=str(d.get(installer) or "").strip(),
            postinstall=str(d.get("postinstall") or "").strip(),
            installer=str(d.get("installer") or installer).strip().lower(),
            boot_params=str(d.get("boot_params") or "").strip(),
            boot_timeout=timeout,
            source_file=f,
        ))
    return sorted(profiles, key=lambda p: p.id)


def save_profile(p: Profile) -> None:
    PROFILES_DIR.mkdir(parents=True, exist_ok=True)
    data = {
        "id": p.id,
        "description": p.description,
        (p.installer if p.installer in INSTALLERS else "preseed"): p.preseed,
        "postinstall": p.postinstall,
    }
    if p.boot_params:
        data["boot_params"] = p.boot_params
    if p.boot_timeout is not None:
        data["boot_timeout"] = p.boot_timeout
    path = p.source_file
    if path is None:
        # Never overwrite an unrelated existing file
        path = PROFILES_DIR / f"profile_{p.id}.yaml"
        counter = 2
        while path.exists():
            path = PROFILES_DIR / f"profile_{p.id}_{counter}.yaml"
            counter += 1
    _atomic_write(path, yaml.dump(data, default_flow_style=False, allow_unicode=True, sort_keys=False))
    p.source_file = path


def template_files() -> tuple[list[str], list[str]]:
    """The files in templates/, as paths relative to the project: (answer files, scripts)."""
    try:
        names = sorted(f.name for f in TEMPLATES_DIR.iterdir() if f.is_file() and not f.name.startswith("."))
    except OSError:
        names = []
    rel = TEMPLATES_DIR.name
    return (
        [f"{rel}/{n}" for n in names if not n.endswith(".sh")],
        [f"{rel}/{n}" for n in names if n.endswith(".sh")],
    )


def template_users(name: str, profiles: list[Profile]) -> list[Profile]:
    """The profiles that use the file templates/<name>."""
    target = TEMPLATES_DIR / name
    return [
        p for p in profiles
        if (p.preseed and p.preseed_path() == target) or p.postinstall_path() == target
    ]


def id_ranges(ids: list[int]) -> str:
    """Compact list of IDs: [1002, 1003, 1004, 1007] → '1002–1004, 1007'."""
    parts: list[str] = []
    ids = sorted(set(ids))
    start = 0
    for i in range(1, len(ids) + 1):
        if i == len(ids) or ids[i] != ids[i - 1] + 1:
            parts.append(str(ids[start]) if i - start == 1 else f"{ids[start]}–{ids[i - 1]}")
            start = i
    return ", ".join(parts)


def check_template_name(name: str) -> None:
    """Raise ConfigError unless `name` is usable for a new file in templates/."""
    if not name or name in (".", "..") or name.startswith(".") or "/" in name or "\0" in name:
        raise ConfigError(t("tpl.bad_name"))
    if (TEMPLATES_DIR / name).exists():
        raise ConfigError(t("tpl.exists", name=name))


def rename_template(old: str, new: str) -> list[Profile]:
    """Rename templates/<old> and point the profiles that use it at the new name."""
    check_template_name(new)
    users = template_users(old, load_profiles())
    (TEMPLATES_DIR / old).rename(TEMPLATES_DIR / new)
    for p in users:
        if p.preseed and p.preseed_path() == TEMPLATES_DIR / old:
            p.preseed = f"{TEMPLATES_DIR.name}/{new}"
        if p.postinstall_path() == TEMPLATES_DIR / old:
            p.postinstall = f"{TEMPLATES_DIR.name}/{new}"
        save_profile(p)
    return users


def delete_profile(p: Profile) -> None:
    if p.source_file and p.source_file.exists():
        p.source_file.unlink()


# ─── Dependency Check ─────────────────────────────────────────────────────────

@dataclass
class DepResult:
    name:        str
    description: str
    package:     str
    required:    bool
    found:       bool
    path:        str = ""


def check_dependencies() -> list[DepResult]:
    results: list[DepResult] = []
    for cmd, desc, pkg in (
        ("xorriso", t("deps.use_xorriso"), "xorriso"),
        ("cpio",    t("deps.use_cpio"),    "cpio"),
    ):
        found_path = shutil.which(cmd) or ""
        results.append(DepResult(
            name=cmd, description=desc, package=pkg,
            required=True, found=bool(found_path), path=found_path,
        ))
    return results


def missing_dependencies() -> list[DepResult]:
    return [r for r in check_dependencies() if r.required and not r.found]


# ─── USB Devices ─────────────────────────────────────────────────────────────

# A disk carrying one of these mount points is never offered as a write target
SYSTEM_MOUNTPOINTS = ("/", "/boot", "/boot/efi", "/home", "/usr", "/var")


@dataclass
class BlockDevice:
    name:       str    # kernel name, e.g. "sdb" or "sr0"
    size_bytes: int    # optical drive: free space on the medium, 0 if unknown
    model:      str
    kind:       str = "usb"   # "usb" | "optical"
    medium:     str = ""      # optical: type of the inserted medium, e.g. "DVD+RW"
    state:      str = ""      # optical: "none" | "blank" | "written" | "closed" | "unknown"

    @property
    def rewritable(self) -> bool:
        return any(tag in self.medium.upper() for tag in ("RW", "RAM", "BD-RE"))

    def status_text(self) -> str:
        """Optical drive: what is in the tray."""
        if self.state == "none":
            return t("usb.medium_none")
        label = {"blank": t("usb.medium_blank"), "written": t("usb.medium_written"),
                 "closed": t("usb.medium_written")}.get(self.state, "")
        return ", ".join(x for x in (self.medium, label) if x) or "?"

    @property
    def path(self) -> str:
        return f"/dev/{self.name}"

    @property
    def size_gb(self) -> float:
        return self.size_bytes / (1024 ** 3)


def device_mounts(name: str) -> list[tuple[str, str]]:
    """(partition, mountpoint) pairs of everything mounted from /dev/<name>."""
    pattern = re.compile(rf"^/dev/{re.escape(name)}(p?\d+)?$")
    mounts: list[tuple[str, str]] = []
    try:
        lines = Path("/proc/mounts").read_text().splitlines()
    except OSError:
        return mounts
    for line in lines:
        parts = line.split()
        if len(parts) >= 2 and pattern.match(parts[0]):
            mountpoint = parts[1].replace("\\040", " ").replace("\\011", "\t")
            mounts.append((parts[0], mountpoint))
    return mounts


def _read_block_device(dev_dir: Path) -> Optional[BlockDevice]:
    """Return the device if it is a usable USB/removable disk, else None."""
    name = dev_dir.name
    if name.startswith(("loop", "ram", "dm-", "zram", "sr", "md", "nbd")):
        return None
    try:
        removable = (dev_dir / "removable").read_text().strip() == "1"
    except OSError:
        removable = False
    # USB SSDs/enclosures report removable=0 — recognise them by their bus
    try:
        on_usb = "/usb" in os.path.realpath(dev_dir)
    except OSError:
        on_usb = False
    if not (removable or on_usb):
        return None

    try:
        size_bytes = int((dev_dir / "size").read_text().strip()) * 512
    except (OSError, ValueError):
        return None
    if size_bytes <= 0:
        return None  # e.g. empty card reader slot

    if any(mp in SYSTEM_MOUNTPOINTS for _, mp in device_mounts(name)):
        return None

    model = "—"
    try:
        vendor = (dev_dir / "device" / "vendor").read_text().strip()
    except OSError:
        vendor = ""
    try:
        model = " ".join(x for x in (vendor, (dev_dir / "device" / "model").read_text().strip()) if x) or "—"
    except OSError:
        pass
    return BlockDevice(name=name, size_bytes=size_bytes, model=model)


def _device_model(dev_dir: Path) -> str:
    parts = []
    for attr in ("vendor", "model"):
        try:
            parts.append((dev_dir / "device" / attr).read_text().strip())
        except OSError:
            pass
    return " ".join(x for x in parts if x) or "—"


def parse_media_report(report: str) -> tuple[str, str, int]:
    """(medium, state, free bytes) from the output of `xorriso -outdev DEV -toc -tell_media_space`."""
    def field(name: str) -> str:
        m = re.search(rf"^{name}\s*:\s*(.*)$", report, re.MULTILINE)
        return m.group(1).strip() if m else ""

    medium, status = field("Media current"), field("Media status")
    if not medium and not status:
        return "", "unknown", 0
    if "not recognizable" in medium or "not recognizable" in status or "is not present" in status:
        return "", "none", 0
    medium = re.sub(r"\s+", " ", medium.split(" , ")[0])
    if "blank" in status:
        state = "blank"
    elif "closed" in status:
        state = "closed"
    else:
        state = "written"
    space = re.search(r"^Media space\s*:\s*(\d+)s", report, re.MULTILINE)
    return medium, state, int(space.group(1)) * 2048 if space else 0


def _read_optical_drive(dev_dir: Path) -> BlockDevice:
    """A CD/DVD/BD drive and what xorriso says about the inserted medium."""
    device = BlockDevice(name=dev_dir.name, size_bytes=0, model=_device_model(dev_dir),
                         kind="optical", state="unknown")
    try:
        r = subprocess.run(
            ["xorriso", "-outdev", device.path, "-toc", "-tell_media_space"],
            capture_output=True, text=True, errors="replace", timeout=40,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return device
    device.medium, device.state, device.size_bytes = parse_media_report(r.stdout + "\n" + r.stderr)
    return device


def list_block_devices() -> list[BlockDevice]:
    """USB/removable disks and optical drives found in /sys/block/."""
    sys_block = Path("/sys/block")
    try:
        entries = sorted(sys_block.iterdir())
    except OSError:
        return []
    devices = [d for d in (_read_block_device(e) for e in entries) if d is not None]
    devices += [_read_optical_drive(e) for e in entries if re.fullmatch(r"sr\d+", e.name)]
    return devices


def block_device_signature() -> tuple:
    """Cheap fingerprint of the attached drives, media and mounts. It only reads small
    kernel files (no xorriso, the drive does not spin up), so it can be polled."""
    def read(path: Path) -> str:
        try:
            return path.read_text(errors="replace")
        except OSError:
            return ""

    drives = []
    try:
        entries = sorted(Path("/sys/block").iterdir())
    except OSError:
        entries = []
    for entry in entries:
        if re.match(r"(loop|ram|zram|dm-)", entry.name):
            continue
        item = [entry.name, read(entry / "size").strip(), read(entry / "removable").strip()]
        if entry.name.startswith("sr"):
            # udev rewrites this record when a disc is inserted or removed
            item.append(read(Path("/run/udev/data") / f"b{read(entry / 'dev').strip()}"))
        drives.append(tuple(item))
    return tuple(drives), read(Path("/proc/mounts"))


def find_block_device(path: str) -> Optional[BlockDevice]:
    """Re-read one device right before writing (it may have been unplugged)."""
    return next((d for d in list_block_devices() if d.path == path), None)

def write_blocker(iso_path: Optional[Path], device: Optional[BlockDevice]) -> str:
    """Why this image cannot be written to this device ('' = nothing in the way)."""
    optical = device is not None and device.kind == "optical"
    # A burner only needs write access to the drive (group "cdrom"), a stick needs root
    if os.geteuid() != 0 and not (optical and os.access(device.path, os.W_OK)):
        return t("usb.block_root")
    if iso_path is None or not iso_path.is_file():
        return t("usb.block_iso")
    if device is None:
        return t("usb.block_device")
    if optical and shutil.which("xorriso") is None:   # burning and reading the medium need it
        return t("build.missing_programs", names="xorriso", packages="xorriso")
    if optical and device.state == "none":
        return t("usb.block_no_medium", device=device.path)
    if optical and device.state != "blank" and not device.rewritable:
        return t("usb.block_not_blank", device=device.path)
    # Free space is only known for sticks and blank media; a rewritable one is erased first
    if (not optical or device.state == "blank") and 0 < device.size_bytes < iso_path.stat().st_size:
        return t(
            "usb.block_size", iso_size=fmt_size(iso_path.stat().st_size),
            device=device.path, device_size=fmt_size(device.size_bytes),
        )
    return ""


def write_image(iso_path: Path, device: BlockDevice, log: LogFn, progress: Callable[[int], None]) -> None:
    """Write the ISO to a USB stick (dd) or burn it (xorriso). `progress` gets percent.
    Raises RuntimeError with a readable message when anything goes wrong."""
    # The stick may have been swapped since the list was read
    current = find_block_device(device.path)
    if current is None or (current.size_bytes, current.medium, current.state) != (
        device.size_bytes, device.medium, device.state
    ):
        raise RuntimeError(t("usb.changed", device=device.path))
    iso_size = iso_path.stat().st_size
    optical = device.kind == "optical"

    for partition, mountpoint in device_mounts(device.name):
        log(t("usb.unmounting", partition=partition, mountpoint=mountpoint))
        r = subprocess.run(["umount", partition], capture_output=True, text=True, errors="replace")
        if r.returncode != 0:
            raise RuntimeError(t("usb.unmount_failed", partition=partition, error=r.stderr.strip()))

    if optical:
        # blank=as_needed erases a used rewritable medium first
        cmd = ["xorriso", "-as", "cdrecord", "-v", f"dev={device.path}",
               "blank=as_needed", "-eject", str(iso_path)]
    else:
        cmd = [
            "dd",
            f"if={iso_path}",
            f"of={device.path}",
            "bs=4M",
            "conv=fdatasync",
            "status=progress",
        ]
    log(t("usb.writing", iso=iso_path.name, device=device.path))

    # LC_ALL=C: the progress parser below relies on the English output
    process = subprocess.Popen(
        cmd,
        stderr=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        text=True,
        errors="replace",
        env={**os.environ, "LC_ALL": "C"},
    )
    assert process.stderr is not None

    line_buf = ""
    last_pct = -1
    errors: list[str] = []
    for char in iter(lambda: process.stderr.read(1), ""):
        if char not in ("\r", "\n"):
            line_buf += char
            continue
        line, line_buf = line_buf.strip(), ""
        if not line:
            continue
        if optical:
            m = re.search(r"(\d+) of (\d+) MB written", line)
            done_bytes = int(m.group(1)) * iso_size // max(1, int(m.group(2))) if m else 0
            if not m and re.search(r"FAILURE|FATAL|SORRY", line):
                errors.append(line)
        else:
            m = re.match(r"(\d+) bytes", line)
            done_bytes = int(m.group(1)) if m else 0
        if m and iso_size > 0:
            pct = min(100, done_bytes * 100 // iso_size)
            if pct != last_pct:
                last_pct = pct
                progress(pct)
                if pct % 10 == 0:
                    log(f"  {pct}%")
        elif not optical and not re.match(r"\d+\+\d+ records", line):
            errors.append(line)

    process.wait()
    if process.returncode != 0:
        raise RuntimeError(t(
            "usb.burn_failed" if optical else "usb.dd_failed",
            error="; ".join(errors[-5:]) or f"exit {process.returncode}",
        ))
    progress(100)
    log("\n" + t("usb.done_disc" if optical else "usb.done", iso=iso_path.name, device=device.path))

# ─── Checksums ───────────────────────────────────────────────────────────────

def _hash_file(path: Path, algo: str = "sha256") -> str:
    """Hash a file in streaming chunks."""
    h = hashlib.new(algo)
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _url_dir(url: str) -> str:
    return url.rsplit("/", 1)[0] + "/"


def _fetch_remote_checksums(iso_url: str, log: LogFn) -> dict[str, str]:
    """Fetch {filename: sha256} from the checksum list next to the ISO URL.

    Tries the file names used by Debian, Ubuntu, Kali, Mint. Empty dict if none found.
    """
    for checksums_name in ("SHA256SUMS", "sha256sum.txt", "SHA256SUMS.txt", "CHECKSUM"):
        url = urljoin(_url_dir(iso_url), checksums_name)
        try:
            with urllib.request.urlopen(url, timeout=20) as resp:
                content = resp.read(4 << 20).decode("utf-8", errors="replace")
        except Exception:
            continue  # try next filename
        sums: dict[str, str] = {}
        for line in content.splitlines():
            bsd = re.fullmatch(r"SHA256 \((.+)\) = ([0-9a-fA-F]{64})", line.strip())
            if bsd:
                sums[bsd.group(1).rsplit("/", 1)[-1]] = bsd.group(2).lower()
                continue
            parts = line.split()
            if len(parts) >= 2 and re.fullmatch(r"[0-9a-fA-F]{64}", parts[0]):
                fname = parts[-1].lstrip("*")
                sums[fname.rsplit("/", 1)[-1]] = parts[0].lower()
        if sums:
            log(t("verify.list_loaded", url=url))
            return sums
    return {}


def _sidecar(path: Path) -> Path:
    return path.with_name(path.name + ".sha256")


def verify_iso(iso: ISOSource, iso_path: Path, log: LogFn, fresh: bool) -> None:
    """Verify the source ISO. Raises RuntimeError on a checksum mismatch.

    Order of trust:
    1. `sha256` pinned in iso.yaml
    2. checksum remembered from an earlier successful verification (sidecar file)
    3. SHA256SUMS published next to the download URL
    Local path:// / file:// ISOs without a pinned checksum have no reference.
    """
    if iso.is_local() and not iso.sha256:
        log(t("verify.local_unpinned"))
        return

    log(t("verify.checking"))
    actual = _hash_file(iso_path)
    sidecar = _sidecar(iso_path)

    def mismatch(expected: str, source: str) -> RuntimeError:
        hint = ""
        if not iso.is_local():
            iso_path.unlink(missing_ok=True)
            sidecar.unlink(missing_ok=True)
            hint = "\n" + t("verify.deleted_hint")
        return RuntimeError(
            t("verify.mismatch", source=source, expected=expected, actual=actual) + hint
        )

    if iso.sha256:
        if actual != iso.sha256.lower():
            raise mismatch(iso.sha256.lower(), t("verify.src_pinned"))
        log(t("verify.ok_pinned", digest=actual[:16]))
        return

    if not fresh and sidecar.is_file():
        try:
            expected = sidecar.read_text().split()[0].lower()
        except (OSError, IndexError):
            expected = ""
        if expected:
            if actual != expected:
                raise mismatch(expected, t("verify.src_cache"))
            log(t("verify.ok_cached", digest=actual[:16]))
            return

    expected = _fetch_remote_checksums(iso.url, log).get(Path(urlparse(iso.url).path).name, "")
    if not expected:
        log(t("verify.no_list"))
        return
    if actual != expected:
        raise mismatch(expected, t("verify.src_vendor"))
    log(t("verify.ok_vendor", digest=actual[:16]))
    try:
        sidecar.write_text(f"{actual}  {iso_path.name}\n")
    except OSError:
        pass  # only an optimisation for later offline builds


# ─── Download ────────────────────────────────────────────────────────────────

def _version_pattern(filename: str) -> Optional[re.Pattern]:
    """Regex matching `filename` with any other dotted version number, e.g.
    debian-13.4.0-amd64-netinst.iso → debian-<x.y.z>-amd64-netinst.iso."""
    version = r"\d+(?:\.\d+)+"
    pieces = re.split(version, filename)
    if len(pieces) < 2:
        return None
    return re.compile(version.join(re.escape(p) for p in pieces))


def _find_successor_url(url: str, log: LogFn) -> Optional[str]:
    """If a release was replaced by a newer point release in the same
    directory, return the URL of the newest matching successor."""
    filename = Path(urlparse(url).path).name
    pattern = _version_pattern(filename)
    if pattern is None:
        return None
    matches = [n for n in _fetch_remote_checksums(url, log) if pattern.fullmatch(n) and n != filename]
    if not matches:
        return None

    def version_key(name: str) -> list[int]:
        return [int(part) for part in re.findall(r"\d+", name)]

    # Several point releases may be listed (Ubuntu keeps older ones) — take the newest
    return urljoin(_url_dir(url), max(matches, key=version_key))


def _fetch_url(url: str, dest: Path, progress: Optional[ProgressFn]) -> None:
    """Download to `<dest>.part` and rename on success — never leaves a
    truncated file under the final name."""
    part = dest.with_name(dest.name + ".part")
    request = urllib.request.Request(url, headers={"User-Agent": "iso-builder"})
    try:
        with urllib.request.urlopen(request, timeout=60) as resp:
            total = int(resp.headers.get("Content-Length") or 0)
            free = shutil.disk_usage(dest.parent).free
            if total and free < total:
                raise RuntimeError(t(
                    "dl.no_space", dir=dest.parent, needed=fmt_size(total), free=fmt_size(free),
                ))
            done, last_pct = 0, -1
            with open(part, "wb") as out:
                while True:
                    chunk = resp.read(1 << 20)
                    if not chunk:
                        break
                    out.write(chunk)
                    done += len(chunk)
                    if total and progress:
                        pct = min(100, done * 100 // total)
                        if pct != last_pct:
                            last_pct = pct
                            progress(pct)
        if total and done != total:
            raise RuntimeError(t("dl.incomplete", done=fmt_size(done), total=fmt_size(total)))
        os.replace(part, dest)
    except BaseException:
        part.unlink(missing_ok=True)
        raise


def download_iso(
    iso: ISOSource,
    log: LogFn,
    progress: Optional[ProgressFn] = None,
    force: bool = False,
) -> Path:
    """Resolve or download the ISO, verify its checksum, return the local file.

    `force` re-downloads even if a cached copy exists.
    """
    if iso.scheme in LOCAL_SCHEMES:
        local = iso.resolved_path()
        assert local is not None
        if local.is_dir():
            raise ConfigError(t("dl.is_dir", path=local, name=local.name))
        if not local.is_file():
            raise ConfigError(t("dl.local_missing", path=local))
        log(t("dl.using_local", path=local))
        verify_iso(iso, local, log, fresh=False)
        return local

    if iso.scheme not in DOWNLOAD_SCHEMES:
        raise ConfigError(t("dl.bad_scheme", scheme=iso.scheme or "?", url=iso.url))

    cached = iso.cached_path()
    if cached.is_file() and not force:
        log(t("dl.using_cache", path=cached))
        verify_iso(iso, cached, log, fresh=False)
        return cached

    try:
        DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(t("dl.mkdir_failed", error=exc)) from exc

    def report(pct: int) -> None:
        if progress:
            progress(pct)
        elif pct % 10 == 0:
            log(f"  {pct}%")

    def fetch(url: str, dest: Path) -> None:
        log(t("dl.downloading", url=url))
        _sidecar(dest).unlink(missing_ok=True)
        _fetch_url(url, dest, report)
        log(t("dl.done", name=dest.name, size=fmt_size(dest.stat().st_size)))

    try:
        try:
            fetch(iso.url, cached)
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise
            # Point releases replace each other in Debian's "current" directory
            successor = _find_successor_url(iso.url, log)
            if successor is None:
                raise
            old_url = iso.url
            log(t("dl.successor_found"))
            log(f"  {Path(urlparse(successor).path).name}")
            iso.url = successor
            if _persist_url_change(old_url, successor):
                log(t("dl.yaml_updated"))
            cached = iso.cached_path()
            if cached.is_file() and not force:
                log(t("dl.using_cache", path=cached))
                verify_iso(iso, cached, log, fresh=False)
                return cached
            fetch(iso.url, cached)
    except urllib.error.HTTPError as exc:
        hint = t("dl.stale_hint") if exc.code == 404 else ""
        raise RuntimeError(
            t("dl.http_error", code=exc.code, reason=exc.reason, hint=hint, url=iso.url)
        ) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(t("dl.network_error", reason=exc.reason, url=iso.url)) from exc
    except (TimeoutError, ConnectionError) as exc:
        raise RuntimeError(t("dl.connection_error", error=exc, url=iso.url)) from exc

    verify_iso(iso, cached, log, fresh=True)
    return cached


def delete_cached_iso(iso: ISOSource) -> bool:
    """Remove the cached download (and its checksum sidecar). True if deleted."""
    cached = iso.cached_path()
    _sidecar(cached).unlink(missing_ok=True)
    if cached.exists():
        cached.unlink()
        return True
    return False


# ─── Build Engine ─────────────────────────────────────────────────────────────

class BuildEngine:

    PRESEED_PARAMS = "auto=true priority=critical preseed/file=/cdrom/preseed.cfg"

    def __init__(
        self,
        iso: ISOSource,
        profile: Profile,
        output: Path,
        method: str,
        log: LogFn,
        progress: Optional[ProgressFn] = None,
    ) -> None:
        self.iso = iso
        self.profile = profile
        self.output = output.expanduser().absolute()
        self.method = method   # "initrd" | "file"
        self.log = log
        self.progress = progress

    def run(self) -> None:
        self._preflight()
        iso_path = download_iso(self.iso, self.log, self.progress)
        if iso_path.resolve() == self.output.resolve():
            raise ConfigError(t("build.same_file"))
        kind = self._installer_kind(iso_path)
        if kind and kind != self.profile.installer:
            raise ConfigError(t(
                "build.wrong_installer", name=iso_path.name,
                needed=t(f"installer.{kind}"), given=t(f"installer.{self.profile.installer}"),
            ))
        devuan = self.profile.installer == "preseed" and self._is_devuan(iso_path)
        if devuan or self.profile.installer in ("kickstart", "autoinstall"):
            if devuan:
                self._build_devuan(iso_path)
            elif self.profile.installer == "kickstart":
                self._build_kickstart(iso_path)
            else:
                self._build_autoinstall(iso_path)
            self._write_sha256()
            self.log("\n" + t("build.finished", path=self.output, size=fmt_size(self.output.stat().st_size)))
            return

        work_root = self._pick_work_root(iso_path)

        try:
            with tempfile.TemporaryDirectory(prefix="iso_build_", dir=work_root) as tmp:
                work_dir = Path(tmp) / "iso"
                self._extract(iso_path, work_dir)

                params = self.profile.boot_params
                if self.method == "initrd":
                    self._patch_initrd(work_dir)
                else:
                    self._copy_preseed_to_root(work_dir)
                    params = f"{self.PRESEED_PARAMS} {params}".strip()
                if params or self.profile.boot_timeout is not None:
                    self._patch_boot_cmdlines(work_dir, params)

                self._recalculate_md5(work_dir)
                self._build_xorriso(work_dir, iso_path, Path(tmp))
        except FileNotFoundError as exc:
            if exc.filename and shutil.which(str(exc.filename)) is None and "/" not in str(exc.filename):
                raise RuntimeError(t("build.program_missing", name=exc.filename)) from exc
            raise

        self._write_sha256()
        self.log("\n" + t("build.finished", path=self.output, size=fmt_size(self.output.stat().st_size)))

    # ── private helpers ───────────────────────────────────────────────────────

    def _preflight(self) -> None:
        """Fail early, before downloading or extracting anything."""
        if self.method not in BUILD_METHODS:
            raise ConfigError(t("build.bad_method", method=self.method))
        if self.iso.arch not in ARCH_CONFIG:
            raise ConfigError(t(
                "build.bad_arch", arch=self.iso.arch, id=self.iso.id,
                allowed=", ".join(sorted(ARCH_CONFIG)),
            ))
        problems = self.profile.problems()
        if problems:
            raise ConfigError("\n".join(problems))
        missing = missing_dependencies()
        if missing:
            raise RuntimeError(t(
                "build.missing_programs",
                names=", ".join(m.name for m in missing),
                packages=" ".join(sorted({m.package for m in missing})),
            ))
        if self.output.is_dir():
            raise ConfigError(t("build.output_is_dir", path=self.output))
        try:
            self.output.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ConfigError(t("build.output_mkdir", error=exc)) from exc
        if not os.access(self.output.parent, os.W_OK):
            raise ConfigError(t("build.output_not_writable", path=self.output.parent))

    # ── which installer is on the ISO? ─────────────────────────────────────────

    @staticmethod
    def _xorriso_list(iso_path: Path, *command: str) -> list[str]:
        """Run a listing command on the ISO and return the reported paths."""
        r = subprocess.run(
            ["xorriso", "-indev", str(iso_path), *command],
            capture_output=True, text=True, errors="replace",
        )
        return [line.strip().strip("'") for line in r.stdout.splitlines() if line.strip().startswith("'")]

    def _installer_kind(self, iso_path: Path) -> Optional[str]:
        """'preseed' (Debian installer), 'kickstart' (Anaconda) or None if unknown."""
        root = set(self._xorriso_list(iso_path, "-ls", "/"))
        if "casper" in root:
            return "autoinstall"
        if ".disk" in root:
            return "preseed"
        if "images" in root and root & {".discinfo", ".treeinfo"}:
            return "kickstart"
        return None

    # ── kickstart: Rocky, AlmaLinux, Fedora ────────────────────────────────────

    POST_MARKER = "ISO_BUILDER_POSTINSTALL_EOF"

    def _kickstart_text(self) -> str:
        """The profile's kickstart; the first-boot script is added as a %post section."""
        text = self.profile.preseed_path().read_text(encoding="utf-8", errors="replace").rstrip("\n") + "\n"
        pi = self.profile.postinstall_path()
        if not pi:
            return text
        script = pi.read_text(encoding="utf-8", errors="replace").rstrip("\n")
        if self.POST_MARKER in script:
            raise ConfigError(t("build.ks_marker", marker=self.POST_MARKER))
        self.log(t("build.ks_postinstall"))
        # /usr/local/sbin, not /root: SELinux lets systemd run scripts from there
        return text + f"""
# ── added by iso_builder: run the postinstall script once on first boot ──
%post --erroronfail
cat > /usr/local/sbin/postinstall.sh <<'{self.POST_MARKER}'
{script}
{self.POST_MARKER}
chmod 755 /usr/local/sbin/postinstall.sh
cat > /etc/systemd/system/postinstall.service <<'ISO_BUILDER_UNIT_EOF'
[Unit]
Description=First boot post-install script
After=network-online.target
Wants=network-online.target
ConditionPathExists=/usr/local/sbin/postinstall.sh

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/postinstall.sh

[Install]
WantedBy=multi-user.target
ISO_BUILDER_UNIT_EOF
systemctl enable postinstall.service
%end
"""

    def _patch_anaconda_cfg(self, text: str) -> str:
        """Point every installer boot entry at /ks.cfg on the medium."""
        extra = f" {self.profile.boot_params}" if self.profile.boot_params else ""

        def fix(m: re.Match) -> str:
            line = m.group(0)
            if "inst.ks=" in line or "inst.rescue" in line:
                return line
            # The media check would fail: the image no longer matches its embedded checksum
            line = re.sub(r"[ \t]+rd\.live\.check\b", "", line)
            return re.sub(
                r"inst\.stage2=(\S+)",
                lambda m: f"inst.stage2={m.group(1)} inst.ks={m.group(1)}:/ks.cfg{extra}", line, count=1,
            )

        text = re.sub(r"^.*inst\.stage2=.*$", fix, text, flags=re.MULTILINE)
        if self.profile.boot_timeout is not None:
            seconds = self.profile.boot_timeout
            text = re.sub(r"(?m)^(set timeout=)\d+[ \t]*$", rf"\g<1>{seconds}", text)                    # GRUB
            text = re.sub(r"(?m)^(timeout)\s+\d+[ \t]*$", rf"\1 {max(1, seconds * 10)}", text)   # isolinux
        # Default entry: plain "Install" instead of "Test this media & install"
        return re.sub(r'^(set default=)"1"[ \t]*$', r'\1"0"', text, flags=re.MULTILINE)

    def _build_kickstart(self, iso_path: Path) -> None:
        """Add ks.cfg and patched boot configs to a copy of the ISO.

        Nothing is unpacked: xorriso copies the image and replays its boot
        setup, so label and boot layout stay exactly as the vendor made them.
        """
        self._check_copy_space(iso_path)
        with tempfile.TemporaryDirectory(prefix="iso_build_", dir=self.output.parent) as tmp_name:
            tmp = Path(tmp_name)

            def extract(iso_file: str, local: Path) -> bytes:
                return self._iso_read(iso_path, iso_file, local)

            # 1. boot configurations on the ISO itself (BIOS and UEFI)
            self.log(t("build.patch_boot"))
            maps: list[tuple[Path, str]] = []
            originals: dict[str, bytes] = {}
            for n, iso_cfg in enumerate(self._xorriso_list(iso_path, "-find", "/", "-name", "*.cfg")):
                local = tmp / f"boot{n}.cfg"
                raw = extract(iso_cfg, local)
                text = raw.decode("utf-8", errors="surrogateescape")
                patched = self._patch_anaconda_cfg(text)
                if patched == text:
                    continue
                local.write_text(patched, encoding="utf-8", errors="surrogateescape")
                maps.append((local, iso_cfg))
                originals[iso_cfg] = raw
                self.log(f"  → {iso_cfg.lstrip('/')}")
            if not maps:
                raise RuntimeError(t("build.not_anaconda", name=iso_path.name))

            # 2. the kickstart itself
            ks = tmp / "ks.cfg"
            ks.write_text(self._kickstart_text(), encoding="utf-8")
            maps.append((ks, "/ks.cfg"))
            self.log(t("build.ks_embed", file=self.profile.preseed_path().name))

            # 3. UEFI firmware starts GRUB from a FAT image that carries its own copy
            #    of grub.cfg. Overwrite that copy in place with a same-sized stub that
            #    hands over to the patched file on the ISO — no FAT tools needed.
            report = self._boot_report(iso_path)
            def redirect_grub(data: bytearray) -> bool:
                """Replace the grub.cfg copy inside a FAT image by a same-sized stub
                that loads the patched file from the ISO. False if nothing matched."""
                # Fedora keeps the same text under two names (grub.cfg, BOOT.conf) and
                # uses one text for BIOS and UEFI: replace every copy, prefer the EFI file
                for iso_cfg, raw in sorted(originals.items(), key=lambda item: "/EFI/" not in item[0].upper()):
                    if raw not in data:
                        continue
                    label = re.search(rb"^search .*-l '([^']+)'", raw, re.MULTILINE)
                    volume = label.group(1).decode("ascii", "replace") if label else self._volume_label(iso_path)
                    stub = f"search --no-floppy --set=root -l '{volume}'\nconfigfile {iso_cfg}\n".encode("ascii")
                    if len(stub) > len(raw):
                        continue
                    data[:] = data.replace(raw, stub + b"\n" * (len(raw) - len(stub)))
                return b"inst.stage2=" not in data

            extra: list[str] = []
            # a) the image as a file on the ISO (Rocky)
            for n, efi_img in enumerate(dict.fromkeys(re.findall(r"^-e '(/[^']+)'", report, re.MULTILINE))):
                local = tmp / f"efi{n}.img"
                data = bytearray(extract(efi_img, local))
                if b"inst.stage2=" not in data:
                    continue
                if not redirect_grub(data):
                    raise RuntimeError(t("build.ks_efi_failed", file=efi_img))
                local.write_bytes(data)
                maps.append((local, efi_img))
                self.log(f"  → {efi_img.lstrip('/')}")
            # b) the image as a partition appended to the ISO (Rocky, AlmaLinux, Fedora)
            for number, part_type, first, last in re.findall(
                r"^-append_partition (\d+) (\S+) --interval:local_fs:(\d+)d-(\d+)d:", report, re.MULTILINE
            ):
                with open(iso_path, "rb") as f:
                    f.seek(int(first) * 512)
                    data = bytearray(f.read((int(last) - int(first) + 1) * 512))
                if b"inst.stage2=" in data:
                    if not redirect_grub(data):
                        raise RuntimeError(t("build.ks_efi_failed", file=f"partition {number}"))
                    self.log("  → " + t("build.ks_efi_partition", number=number))
                local = tmp / f"part{number}.img"
                local.write_bytes(data)
                extra += ["-append_partition", number, part_type, str(local)]

            # 4. write the new image
            self._write_copy(iso_path, maps, extra, report)

    # ── shared by the builds that copy the image instead of unpacking it ───────

    def _check_copy_space(self, iso_path: Path) -> None:
        out_free = shutil.disk_usage(self.output.parent).free
        iso_size = iso_path.stat().st_size
        if out_free < iso_size + (64 << 20):
            raise RuntimeError(t(
                "build.no_space_output", dir=self.output.parent, needed=fmt_size(iso_size), free=fmt_size(out_free),
            ))

    @staticmethod
    def _iso_read(iso_path: Path, iso_file: str, local: Path) -> bytes:
        """Copy one file out of the ISO to `local` and return its content."""
        r = subprocess.run(
            ["xorriso", "-osirrox", "on", "-indev", str(iso_path), "-extract", iso_file, str(local)],
            capture_output=True, text=True, errors="replace",
        )
        if r.returncode != 0 or not local.is_file():
            raise RuntimeError(t("build.extract_failed", name=iso_path.name, detail=r.stderr.strip()[-800:]))
        os.chmod(local, 0o644)
        return local.read_bytes()

    @staticmethod
    def _boot_report(iso_path: Path) -> str:
        """The boot setup of the ISO in mkisofs notation."""
        return subprocess.run(
            ["xorriso", "-indev", str(iso_path), "-report_el_torito", "as_mkisofs"],
            capture_output=True, text=True, errors="replace",
        ).stdout

    def _write_copy(self, iso_path: Path, maps: list[tuple[Path, str]], extra: list[str], report: str) -> None:
        """Write a copy of the ISO with the files in `maps` added or replaced,
        keeping volume label and boot layout as the vendor made them."""
        part = self.output.with_name(self.output.name + ".part")
        part.unlink(missing_ok=True)
        cmd = [
            "xorriso", "-abort_on", "FAILURE",
            "-indev", str(iso_path), "-outdev", str(part),
            "-boot_image", "any", "replay",
        ]
        for local, iso_file in maps:
            cmd += ["-map", str(local), iso_file]
        cmd += extra
        self.log(t("build.xorriso_run", mode="BIOS + UEFI" if re.search(r"^-b ", report, re.MULTILINE) else "UEFI"))
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, errors="replace")
            if r.returncode != 0 or not part.is_file():
                raise RuntimeError(t("build.xorriso_failed", error=r.stderr.strip()[-2000:]))
            os.replace(part, self.output)
        finally:
            part.unlink(missing_ok=True)
        self.log(t("build.iso_created", path=self.output))

    # ── autoinstall: Ubuntu Server ─────────────────────────────────────────────

    AUTOINSTALL_PARAMS = r"autoinstall ds=nocloud\;s=/cdrom/nocloud/"
    POSTINSTALL_UNIT = """[Unit]
Description=First boot post-install script
After=network-online.target
Wants=network-online.target
ConditionPathExists=/usr/local/sbin/postinstall.sh

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/postinstall.sh

[Install]
WantedBy=multi-user.target
"""

    def _autoinstall_text(self) -> str:
        """The profile's user-data; with a postinstall script the commands that
        install it for the first boot are added to `late-commands`."""
        source = self.profile.preseed_path()
        text = source.read_text(encoding="utf-8", errors="replace")
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise ConfigError(t("build.ai_invalid", file=source.name, error=str(exc).splitlines()[0])) from exc
        if not isinstance(data, dict) or not isinstance(data.get("autoinstall"), dict):
            raise ConfigError(t("build.ai_no_section", file=source.name))
        if not self.profile.postinstall_path():
            return text if text.lstrip().startswith("#cloud-config") else "#cloud-config\n" + text
        late = data["autoinstall"].setdefault("late-commands", [])
        if not isinstance(late, list):
            raise ConfigError(t("build.ai_no_section", file=source.name))
        late += [
            "install -D -m 755 /cdrom/nocloud/postinstall.sh /target/usr/local/sbin/postinstall.sh",
            "install -D -m 644 /cdrom/nocloud/postinstall.service /target/etc/systemd/system/postinstall.service",
            "curtin in-target --target=/target -- systemctl enable postinstall.service",
        ]
        self.log(t("build.ai_postinstall"))
        return "#cloud-config\n" + yaml.dump(data, default_flow_style=False, allow_unicode=True, sort_keys=False)

    def _patch_casper_cfg(self, text: str) -> str:
        """Start the installer of every boot entry with the answers on the medium."""
        params = f"{self.AUTOINSTALL_PARAMS} {self.profile.boot_params}".strip()

        def fix(m: re.Match) -> str:
            if "autoinstall" in m.group(0):
                return m.group(0)
            tail = m.group("tail") or ""
            return f"{m.group('head')}{m.group('args').rstrip()} {params}{' ' + tail.strip() if tail else ''}"

        text = re.sub(
            r"^(?P<head>[ \t]*linux[ \t]+/casper/\S+)(?P<args>[^\n]*?)(?P<tail>[ \t]*---[^\n]*)?$",
            fix, text, flags=re.MULTILINE,
        )
        if self.profile.boot_timeout is not None:
            text = re.sub(r"(?m)^(set timeout=)\d+[ \t]*$", rf"\g<1>{self.profile.boot_timeout}", text)
        return text

    def _build_autoinstall(self, iso_path: Path) -> None:
        """Add the autoinstall answers (cloud-init "nocloud" source) and patched
        boot entries to a copy of an Ubuntu Server ISO."""
        self._check_copy_space(iso_path)
        user_data = self._autoinstall_text()
        with tempfile.TemporaryDirectory(prefix="iso_build_", dir=self.output.parent) as tmp_name:
            tmp = Path(tmp_name)

            # 1. boot entries (one GRUB configuration serves BIOS and UEFI)
            self.log(t("build.patch_boot"))
            maps: list[tuple[Path, str]] = []
            for n, iso_cfg in enumerate(self._xorriso_list(iso_path, "-find", "/boot", "-name", "*.cfg")):
                local = tmp / f"boot{n}.cfg"
                text = self._iso_read(iso_path, iso_cfg, local).decode("utf-8", errors="surrogateescape")
                patched = self._patch_casper_cfg(text)
                if patched == text:
                    continue
                local.write_text(patched, encoding="utf-8", errors="surrogateescape")
                maps.append((local, iso_cfg))
                self.log(f"  → {iso_cfg.lstrip('/')}")
            if not maps:
                raise RuntimeError(t("build.not_casper", name=iso_path.name))

            # 2. the answers, where cloud-init looks for them
            nocloud = tmp / "nocloud"
            nocloud.mkdir()
            (nocloud / "user-data").write_text(user_data, encoding="utf-8")
            (nocloud / "meta-data").write_text("", encoding="utf-8")
            pi = self.profile.postinstall_path()
            if pi:
                shutil.copyfile(pi, nocloud / "postinstall.sh")
                (nocloud / "postinstall.service").write_text(self.POSTINSTALL_UNIT, encoding="utf-8")
            for f in sorted(nocloud.iterdir()):
                maps.append((f, f"/nocloud/{f.name}"))
            self.log(t("build.ai_embed", file=self.profile.preseed_path().name))

            # 3. keep the medium check of the live system happy: new checksums
            self._update_md5sums(iso_path, tmp, maps)
            self._write_copy(iso_path, maps, [], self._boot_report(iso_path))

    def _update_md5sums(self, iso_path: Path, tmp: Path, maps: list[tuple[Path, str]]) -> None:
        """Bring md5sum.txt of the ISO in line with the files in `maps`."""
        sums = tmp / "md5sum.txt"
        try:
            lines = self._iso_read(iso_path, "/md5sum.txt", sums).decode("utf-8", errors="replace").splitlines()
        except RuntimeError:
            return   # the ISO has none
        changed = {f".{iso_file}": _hash_file(local, "md5") for local, iso_file in maps}
        lines = [line for line in lines if line.split(None, 1)[-1].strip() not in changed]
        lines += [f"{digest}  {name}" for name, digest in changed.items()]
        sums.write_text("\n".join(lines) + "\n", encoding="utf-8")
        maps.append((sums, "/md5sum.txt"))

    # ── Devuan: Debian installer in a layout of its own ────────────────────────

    def _is_devuan(self, iso_path: Path) -> bool:
        """Devuan has one installer initrd under boot/isolinux and no install*/ folder."""
        initrds = self._xorriso_list(iso_path, "-find", "/", "-name", "initrd.gz")
        return "/boot/isolinux/initrd.gz" in initrds and not any(i.startswith("/install") for i in initrds)

    def _build_devuan(self, iso_path: Path) -> None:
        """Embed the preseed in Devuan's installer initrd, in a copy of the ISO.

        A small "preamble" initrd (BIOS: on the ISO, UEFI: in the EFI partition)
        mounts the medium by its label and unpacks boot/isolinux/initrd.gz from
        there, so that one file serves both ways of booting.
        """
        self._check_copy_space(iso_path)
        if self.method != "initrd":
            self.log(t("build.devuan_initrd_only"))
        with tempfile.TemporaryDirectory(prefix="iso_build_", dir=self.output.parent) as tmp_name:
            tmp = Path(tmp_name)
            tree = tmp / "tree"
            folder = tree / "boot" / "isolinux"
            folder.mkdir(parents=True)
            self.log(t("build.extracting", name=iso_path.name))
            self._iso_read(iso_path, "/boot/isolinux/initrd.gz", folder / "initrd.gz")
            self._patch_initrd(tree)
            maps = [(folder / "initrd.gz", "/boot/isolinux/initrd.gz")]

            if self.profile.boot_params or self.profile.boot_timeout is not None:
                cfgs = [c for c in self._xorriso_list(iso_path, "-find", "/boot/isolinux", "-name", "*.cfg")]
                before = {c: self._iso_read(iso_path, c, folder / Path(c).name) for c in cfgs}
                self._patch_boot_cmdlines(tree, self.profile.boot_params)
                maps += [(folder / Path(c).name, c) for c in cfgs if (folder / Path(c).name).read_bytes() != before[c]]
                # The UEFI menu is a second copy inside the EFI partition
                self.log(t("build.devuan_uefi_menu"))

            self._update_md5sums(iso_path, tmp, maps)
            self._write_copy(iso_path, maps, [], self._boot_report(iso_path))

    def _pick_work_root(self, iso_path: Path) -> Path:
        """Choose a directory with enough room for the extracted tree.

        Prefers the system temp dir, falls back to the output directory and
        the project directory (/tmp is often a small tmpfs).
        """
        iso_size = iso_path.stat().st_size
        out_dir  = self.output.parent
        tmp_dir  = Path(tempfile.gettempdir())
        out_free = shutil.disk_usage(out_dir).free

        def same_fs(a: Path, b: Path) -> bool:
            try:
                return a.stat().st_dev == b.stat().st_dev
            except OSError:
                return False

        if out_free < iso_size:
            raise RuntimeError(t(
                "build.no_space_output", dir=out_dir, needed=fmt_size(iso_size), free=fmt_size(out_free),
            ))

        checked: list[str] = []
        for candidate in dict.fromkeys((tmp_dir, out_dir, BASE_DIR)):
            # Extracted tree + patched initrd ≈ 2× ISO; plus the new ISO if on the same disk
            needed = iso_size * (3 if same_fs(candidate, out_dir) else 2)
            try:
                free = shutil.disk_usage(candidate).free
            except OSError:
                continue
            checked.append("  " + t(
                "build.space_line", dir=candidate, needed=fmt_size(needed), free=fmt_size(free),
            ))
            if free >= needed and os.access(candidate, os.W_OK):
                if candidate != tmp_dir:
                    self.log(t("build.tmp_small", tmp=tmp_dir, dir=candidate))
                self.log(t("build.space_ok", free=fmt_size(free), dir=candidate))
                return candidate

        raise RuntimeError(t("build.no_space_extract", details="\n".join(checked)))

    def _extract(self, iso_path: Path, work_dir: Path) -> None:
        self.log(t("build.extracting", name=iso_path.name))
        # xorriso (unlike 7z) keeps the symlinks and hard links of the original
        # image, so the rebuilt ISO has the same layout and size.
        r = subprocess.run(
            [
                "xorriso", "-abort_on", "FAILURE", "-hardlinks", "on",
                "-osirrox", "on:auto_chmod_on",
                "-indev", str(iso_path), "-extract", "/", str(work_dir),
            ],
            capture_output=True, text=True, errors="replace",
        )
        if r.returncode != 0 or not work_dir.is_dir():
            detail = "\n".join(
                line for line in r.stderr.splitlines() if "FAILURE" in line or "SORRY" in line
            )[-1500:]
            raise RuntimeError(t("build.extract_failed", name=iso_path.name, detail=detail))

        # ISO contents are read-only; make everything writable for patching
        os.chmod(work_dir, os.stat(work_dir).st_mode | 0o700)
        for root, dirs, files in os.walk(work_dir):
            for name in dirs + files:
                p = os.path.join(root, name)
                if not os.path.islink(p):
                    os.chmod(p, os.stat(p).st_mode | 0o200)

        if not (work_dir / ".disk").is_dir() or not self._find_initrds(work_dir):
            raise RuntimeError(t("build.not_di", name=iso_path.name))
        self.log(t("build.extracted"))

    @staticmethod
    def _find_initrds(work_dir: Path) -> list[Path]:
        """All installer initrds: text installer plus gtk/xen variants."""
        found = sorted(work_dir.glob("install*/**/initrd.gz"))
        devuan = work_dir / "boot" / "isolinux" / "initrd.gz"   # Devuan keeps its only one here
        return found + ([devuan] if devuan.is_file() else [])

    def _patch_initrd(self, work_dir: Path) -> None:
        with tempfile.TemporaryDirectory(prefix="cpio_", dir=work_dir.parent) as cpio_tmp:
            cpio_dir = Path(cpio_tmp)
            shutil.copyfile(self.profile.preseed_path(), cpio_dir / "preseed.cfg")
            files = ["preseed.cfg"]
            pi = self.profile.postinstall_path()
            if pi:
                shutil.copyfile(pi, cpio_dir / "postinstall.sh")
                os.chmod(cpio_dir / "postinstall.sh", 0o755)
                files.append("postinstall.sh")

            for initrd_gz in self._find_initrds(work_dir):
                rel = initrd_gz.relative_to(work_dir)
                self.log(t("build.embedding", files=", ".join(files), target=rel))
                initrd_raw = initrd_gz.with_suffix("")
                try:
                    with gzip.open(initrd_gz, "rb") as f_in, open(initrd_raw, "wb") as f_out:
                        shutil.copyfileobj(f_in, f_out, 1 << 20)
                except (OSError, EOFError) as exc:
                    raise RuntimeError(t("build.initrd_gunzip", file=rel, error=exc)) from exc

                r = subprocess.run(
                    ["cpio", "-H", "newc", "-o", "-A", "-F", str(initrd_raw)],
                    input="\n".join(files) + "\n",
                    capture_output=True, text=True, errors="replace",
                    cwd=str(cpio_dir),
                )
                if r.returncode != 0:
                    raise RuntimeError(t("build.cpio_failed", error=r.stderr.strip()))

                with open(initrd_raw, "rb") as f_in, gzip.open(initrd_gz, "wb") as f_out:
                    shutil.copyfileobj(f_in, f_out, 1 << 20)
                initrd_raw.unlink()
        self.log(t("build.initrd_done"))

    def _copy_preseed_to_root(self, work_dir: Path) -> None:
        self.log(t("build.copy_preseed"))
        shutil.copyfile(self.profile.preseed_path(), work_dir / "preseed.cfg")
        pi = self.profile.postinstall_path()
        if pi:
            shutil.copyfile(pi, work_dir / "postinstall.sh")
            os.chmod(work_dir / "postinstall.sh", 0o755)
            self.log(t("build.copy_postinstall"))

    def _patch_boot_cmdlines(self, work_dir: Path, param: str) -> None:
        """Add kernel parameters to every installer boot entry and set the
        menu timeout of the profile (GRUB for UEFI, isolinux for BIOS)."""
        timeout = self.profile.boot_timeout
        # kernel line: optional args, then optional "--- <target args>"
        line_re = re.compile(
            r"^(?P<head>[ \t]*(?:linux(?:efi)?[ \t]+\S+|append(?=[ \t])))(?P<args>[^\n]*?)(?P<tail>[ \t]*---[^\n]*)?$",
            re.MULTILINE,
        )

        def patch(m: re.Match) -> str:
            if not param or param in m.group(0):
                return m.group(0)
            tail = m.group("tail") or ""
            return f"{m.group('head')}{m.group('args').rstrip()} {param}{' ' + tail.strip() if tail else ''}"

        configs = (
            sorted(work_dir.rglob("grub.cfg"))
            + sorted((work_dir / "isolinux").glob("*.cfg"))
            + sorted((work_dir / "boot" / "isolinux").glob("*.cfg"))   # Devuan
        )
        patched_files = 0
        self.log(t("build.patch_boot"))
        for cfg in configs:
            try:
                content = cfg.read_text(encoding="utf-8", errors="surrogateescape")
            except OSError:
                continue
            patched = line_re.sub(patch, content)
            if timeout is not None and cfg.name == "grub.cfg":
                # Debian's grub.cfg has no timeout at all: the menu waits for a key
                patched = re.sub(r"(?m)^set timeout=.*\n", "", patched)
                patched = f"set timeout={timeout}\n" + patched
            elif timeout is not None:
                # isolinux counts in 1/10 s and takes 0 as "wait forever"; without the
                # ontimeout line the default menu entry is started …
                patched = re.sub(r"(?m)^(\s*timeout)\s+\d+[ \t]*$", rf"\1 {max(1, timeout * 10)}", patched)
                # … and without Debian's "speech synthesis will be started" countdown text
                patched = re.sub(r"(?m)^\s*(ontimeout\b|menu autoboot\b).*\n", "", patched)
            if patched != content:
                cfg.write_text(patched, encoding="utf-8", errors="surrogateescape")
                patched_files += 1
                self.log(f"  → {cfg.relative_to(work_dir)}")
        if not patched_files and param:
            raise RuntimeError(t("build.no_boot_entries"))

    def _recalculate_md5(self, work_dir: Path) -> None:
        """Rewrite md5sum.txt. Identical large files (Debian ships firmware
        packages and kernels under several paths) are hard-linked on the way,
        so xorriso stores them only once — as in the original image."""
        self.log(t("build.md5"))
        lines: list[str] = []
        first_seen: dict[tuple[int, str], Path] = {}
        for root, dirs, files in os.walk(work_dir):
            dirs.sort()
            for name in sorted(files):
                path = Path(root) / name
                rel = path.relative_to(work_dir).as_posix()
                if rel == "md5sum.txt" or path.is_symlink():
                    continue
                digest = _hash_file(path, "md5")
                lines.append(f"{digest}  ./{rel}")

                size = path.stat().st_size
                if size >= 1 << 20:
                    original = first_seen.setdefault((size, digest), path)
                    if original is not path and not path.samefile(original):
                        path.unlink()
                        os.link(original, path)
        (work_dir / "md5sum.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _build_xorriso(self, work_dir: Path, iso_path: Path, tmp: Path) -> None:
        efi_img  = work_dir / "boot" / "grub" / "efi.img"
        isolinux = work_dir / "isolinux" / "isolinux.bin"
        bios     = not ARCH_CONFIG[self.iso.arch]["efi_only"] and isolinux.is_file()
        label    = self._volume_label(iso_path)

        if not bios and not efi_img.is_file():
            raise RuntimeError(t("build.no_bootimage"))

        cmd = ["xorriso", "-as", "mkisofs", "-r", "-V", label, "-J", "-joliet-long", "-cache-inodes"]

        if bios:
            # Reuse the hybrid MBR of the original image (first 432 bytes)
            mbr = tmp / "isohdpfx.bin"
            with open(iso_path, "rb") as f:
                mbr.write_bytes(f.read(432))
            cmd += [
                "-isohybrid-mbr", str(mbr),
                "-b", "isolinux/isolinux.bin",
                "-c", "isolinux/boot.cat",
                "-boot-load-size", "4", "-boot-info-table", "-no-emul-boot",
            ]
            if efi_img.is_file():
                cmd += [
                    "-eltorito-alt-boot",
                    "-e", "boot/grub/efi.img", "-no-emul-boot",
                    "-isohybrid-gpt-basdat",
                ]
        else:
            cmd += [
                "-e", "boot/grub/efi.img", "-no-emul-boot",
                "-append_partition", "2", "0xef", str(efi_img),
                "-partition_cyl_align", "all",
            ]

        # Build next to the target and rename, so a failed run never leaves a broken ISO
        part = self.output.with_name(self.output.name + ".part")
        part.unlink(missing_ok=True)
        cmd += ["-o", str(part), str(work_dir)]

        boot_mode = "BIOS + UEFI" if bios and efi_img.is_file() else ("BIOS" if bios else "UEFI")
        self.log(t("build.xorriso_run", mode=boot_mode))
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, errors="replace")
            if r.returncode != 0 or not part.is_file():
                raise RuntimeError(t("build.xorriso_failed", error=r.stderr.strip()[-2000:]))
            os.replace(part, self.output)
        finally:
            part.unlink(missing_ok=True)
        self.log(t("build.iso_created", path=self.output))

    def _volume_label(self, iso_path: Path) -> str:
        """Volume ID of the source image (ISO 9660 primary volume descriptor),
        falling back to a sanitised form of the entry name."""
        try:
            with open(iso_path, "rb") as f:
                f.seek(16 * 2048)
                pvd = f.read(2048)
            if pvd[0:6] == b"\x01CD001":
                label = pvd[40:72].decode("ascii", errors="ignore").strip()
                if label:
                    return label
        except OSError:
            pass
        return re.sub(r"[^A-Za-z0-9 ._-]", "", self.iso.name)[:32].strip() or "CUSTOM_ISO"

    def _write_sha256(self) -> None:
        self.log(t("build.sha_calc"))
        digest = _hash_file(self.output)
        sha_file = self.output.with_suffix(".sha256")
        sha_file.write_text(f"{digest}  {self.output.name}\n")
        self.log(t("build.sha_done", digest=digest[:16], file=sha_file.name))


# ─── TUI: Screens ─────────────────────────────────────────────────────────────

class ConfirmModal(ModalScreen[bool]):
    """Yes/no question. Enter confirms, Escape declines."""

    BINDINGS = [
        Binding("enter", "yes", t("common.yes")),
        Binding("escape", "no", t("common.no")),
    ]

    def __init__(self, message: str) -> None:
        super().__init__()
        self.message = message

    def compose(self) -> ComposeResult:
        with Vertical(id="confirm-box"):
            yield Label(self.message, id="confirm-msg")
            yield Label(f"Enter = {t('common.yes')}      Esc = {t('common.no')}", id="confirm-keys")

    def action_yes(self) -> None:
        self.dismiss(True)

    def action_no(self) -> None:
        self.dismiss(False)


class NameModal(ModalScreen[str]):
    """Ask for one line of text. Enter confirms, Escape cancels (result "")."""

    BINDINGS = [Binding("escape", "cancel", t("common.cancel"))]

    def __init__(self, message: str, value: str = "") -> None:
        super().__init__()
        self.message = message
        self.value = value

    def compose(self) -> ComposeResult:
        with Vertical(id="name-box"):
            yield Label(self.message, id="name-msg")
            yield Input(value=self.value, id="name-input")
            yield Label(f"Enter = {t('common.ok')}      Esc = {t('common.cancel')}", id="name-keys")

    def on_mount(self) -> None:
        self.query_one(Input).focus()

    @on(Input.Submitted)
    def _submit(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip())

    def action_cancel(self) -> None:
        self.dismiss("")


SETUP_DONE = 1   # Settings.setup_step once the first-start language question is answered


class UIHelpers:
    """What screens and panels share: busy flag, loading with error messages, table refill."""

    _busy: bool = False

    def set_busy(self, busy: bool) -> None:
        self._busy = busy
        for bar in self.query(ProgressBar):  # type: ignore[attr-defined]
            bar.set_class(busy, "running")   # the bar is only visible while something runs

    def load_sources(self) -> Optional[list[ISOSource]]:
        """iso.yaml entries, or None (with an error notification) if unusable."""
        try:
            return load_iso_sources()
        except ConfigError as exc:
            self.notify(str(exc), title=t("ui.iso_yaml_broken"), severity="error", timeout=15)  # type: ignore[attr-defined]
            return None

    def load_profile_list(self) -> list[Profile]:
        return load_profiles(lambda msg: self.notify(msg, severity="warning", timeout=10))  # type: ignore[attr-defined]

    @staticmethod
    def refill(table: DataTable, rows: list[tuple]) -> None:
        """Replace all rows but keep the cursor where it was."""
        row = table.cursor_row
        table.clear()
        for cells in rows:
            table.add_row(*cells)
        if rows:
            table.move_cursor(row=min(row, len(rows) - 1))


class BaseScreen(UIHelpers, Screen):
    """A screen above the workbench: Escape goes one level back, but not while a worker runs."""

    BINDINGS = [Binding("escape", "back", t("common.back"))]

    def compose(self) -> ComposeResult:
        yield Header(show_clock=False, icon="")
        self._box = Vertical(classes="box")
        with self._box:
            yield from self.body()
        yield Footer()

    def body(self) -> ComposeResult:
        """The content of the framed box."""
        raise NotImplementedError

    def box_title(self, title: str) -> None:
        self._box.border_title = title
        self._box.border_subtitle = f"v{VERSION}"

    def action_back(self) -> None:
        if self._busy:
            self.notify(t("common.busy"), severity="warning")
            return
        self.app.pop_screen()


class Panel(UIHelpers, Vertical):
    """The right-hand content of one workbench step."""

    def box_title(self, title: str) -> None:
        self.border_title = title
        self.border_subtitle = f"v{VERSION}"   # bottom right of the right-hand frame

    def show_panel(self) -> None:
        """Called whenever the panel becomes visible or a dialog above it closes."""

    def focus_panel(self) -> None:
        for widget in self.query("DataTable, OptionList, Select, Input"):
            widget.focus()
            return

    def bench(self) -> "Workbench":
        return self.screen  # type: ignore[return-value]


class ISOEditScreen(BaseScreen):
    """Add or edit an ISO source entry in iso.yaml."""

    BINDINGS = [
        Binding("escape", "back", t("common.cancel")),
        Binding("ctrl+s", "save", t("common.save")),
    ]

    def action_save(self) -> None:
        self.on_save()

    def __init__(self, source: Optional[ISOSource] = None, next_id: int = 1) -> None:
        super().__init__()
        self._source  = source
        self._next_id = next_id

    def body(self) -> ComposeResult:
        s     = self._source
        title = t("isoedit.title_new") if s is None else t("isoedit.title_edit", name=s.name)
        self.box_title(title)
        with Vertical(id="edit-form"):
            yield Label(t("isoedit.id"))
            yield Input(
                value=str(s.id) if s else str(self._next_id),
                placeholder=t("isoedit.ph_id"), id="f-id",
            )
            yield Label(t("isoedit.name"))
            yield Input(
                value=s.name if s else "",
                placeholder=t("isoedit.ph_name"), id="f-name",
            )
            yield Label(t("isoedit.url"))
            yield Input(
                value=s.url if s else "",
                placeholder=t("isoedit.ph_url"), id="f-url",
            )
            yield Label(t("isoedit.arch"))
            yield Select(
                options=[(a, a) for a in sorted(ARCH_CONFIG.keys())],
                value=s.arch if s and s.arch in ARCH_CONFIG else "amd64",
                allow_blank=False,
                id="f-arch",
            )
            yield Static(t("isoedit.hint"), classes="hint")

    def on_save(self) -> None:
        id_val = self.query_one("#f-id",   Input).value.strip()
        name   = self.query_one("#f-name", Input).value.strip()
        url    = self.query_one("#f-url",  Input).value.strip()
        arch   = str(self.query_one("#f-arch", Select).value)

        if not id_val.isdigit():
            self.notify(t("common.id_number"), severity="error")
            return
        if not name:
            self.notify(t("isoedit.name_empty"), severity="error")
            return
        scheme = urlparse(url).scheme.lower()
        if scheme not in LOCAL_SCHEMES + DOWNLOAD_SCHEMES or len(url) <= len(scheme) + 3:
            self.notify(t("isoedit.url_invalid"), severity="error")
            return

        new_id  = int(id_val)
        sources = self.load_sources()
        if sources is None:
            return

        old_id = self._source.id if self._source else None
        if any(s.id == new_id and s.id != old_id for s in sources):
            self.notify(t("common.id_taken", id=new_id), severity="error")
            return

        if old_id is None:
            sources.append(ISOSource(id=new_id, name=name, url=url, arch=arch))
        else:
            target = next((s for s in sources if s.id == old_id), None)
            if target is None:
                self.notify(t("isoedit.entry_gone"), severity="error")
                return
            if target.url != url:
                target.sha256 = ""  # pinned checksum belongs to the old file
            target.id, target.name, target.url, target.arch = new_id, name, url, arch
            selected = self.app.selected_iso  # type: ignore[attr-defined]
            if selected and selected.id == old_id:
                self.app.selected_iso = target  # type: ignore[attr-defined]

        try:
            save_iso_sources(sources)
        except OSError as exc:
            self.notify(t("isoedit.yaml_write_failed", error=exc), severity="error")
            return
        self.notify(t("common.saved"))
        self.app.pop_screen()


class IsoPanel(Panel):
    """Step 1: pick the ISO to build from.

    Lists only ISOs that are already on disk. While there is none yet, it lists
    every source and downloads the chosen one. Managing sources (add, edit,
    download, delete) lives in Settings → ISO sources.
    """


    def compose(self) -> ComposeResult:
        self.box_title(t("isolist.pick_title"))
        table = DataTable(id="iso-table", cursor_type="row")
        table.add_columns(t("col.id"), t("col.arch"), t("col.available"), t("col.name"))
        yield table
        yield Static("", id="iso-hint", classes="hint")

    def on_mount(self) -> None:
        self._sources: list[ISOSource] = []

    def show_panel(self) -> None:
        everything = self.load_sources() or []
        self.app.sync_sources(everything)  # type: ignore[attr-defined]
        loaded = [src for src in everything if src.is_available()]
        self._sources = loaded or everything
        self.query_one("#iso-hint", Static).update(t("isolist.hint_loaded" if loaded else "isolist.hint_none"))
        table = self.query_one(DataTable)
        self.refill(table, [
            (str(src.id), src.arch, _availability(src), src.name) for src in self._sources
        ])
        selected = self.app.selected_iso  # type: ignore[attr-defined]
        index = next((i for i, src in enumerate(self._sources) if selected and src.id == selected.id), None)
        if index is not None:
            table.move_cursor(row=index)

    @on(DataTable.RowSelected)
    def on_select(self) -> None:
        table = self.query_one(DataTable)
        if not self._sources or not 0 <= table.cursor_row < len(self._sources):
            self.notify(t("common.none_selected"), severity="warning")
            return
        source = self._sources[table.cursor_row]
        self.app.selected_iso = source  # type: ignore[attr-defined]
        self.bench().advance()
        if not source.is_local() and not source.is_available():
            self.app.push_screen(DownloadScreen(auto=source))   # not on disk yet: fetch it right away


def _availability_key(s: ISOSource) -> tuple[str, str]:
    """(translation key, style) describing whether the ISO file is at hand."""
    if s.is_local():
        if s.is_available():
            return "avail.local", "bold green"
        return "avail.file_missing", "bold red"
    if s.scheme not in DOWNLOAD_SCHEMES:
        return "avail.url_invalid", "bold red"
    if s.is_available():
        return "avail.loaded", "bold green"
    return "avail.needed", "dim"


def _availability(s: ISOSource) -> Text:
    key, style = _availability_key(s)
    return Text(t(key), style=style)


class ProfileEditScreen(BaseScreen):

    BINDINGS = [
        Binding("escape", "back", t("common.cancel")),
        Binding("ctrl+s", "save", t("common.save")),
    ]

    def action_save(self) -> None:
        self.on_save()

    def __init__(self, profile: Optional[Profile] = None, next_id: int = 1) -> None:
        super().__init__()
        self._profile = profile
        self._next_id = next_id

    def body(self) -> ComposeResult:
        p = self._profile
        title = t("profedit.title_new") if p is None else t("profedit.title_edit", name=p.description)
        self.box_title(title)
        with Vertical(id="edit-form"):
            yield Label(t("isoedit.id"))
            yield Input(value=str(p.id) if p else str(self._next_id), placeholder=t("isoedit.ph_id"), id="f-id")
            yield Label(t("profedit.desc"))
            yield Input(value=p.description if p else "", placeholder=t("profedit.ph_desc"), id="f-desc")
            yield Label(t("profedit.installer"))
            yield Select(
                options=[(t(f"installer.{name}"), name) for name in INSTALLERS],
                value=p.installer if p and p.installer in INSTALLERS else "preseed",
                allow_blank=False, id="f-installer",
            )
            answers, scripts = template_files()
            yield Label(t("profedit.preseed"))
            yield from self._file_choice("preseed", answers, p.preseed if p else (answers[0] if answers else ""), False)
            yield Label(t("profedit.postinstall"))
            yield from self._file_choice("post", scripts, p.postinstall if p else "", True)
            yield Label(t("profedit.boot_params"))
            yield Input(value=p.boot_params if p else "", placeholder="console=ttyS0", id="f-params")
            yield Label(t("profedit.boot_timeout"))
            yield Input(
                value=str(p.boot_timeout) if p and p.boot_timeout is not None else "",
                placeholder=t("profedit.ph_timeout"), id="f-timeout",
            )

    OTHER = "\0other"   # list entry that reveals the free path field

    def _file_choice(self, name: str, files: list[str], current: str, optional: bool) -> ComposeResult:
        """A list of the files in templates/, plus a field for any other path."""
        options = [(f, f) for f in files]
        if optional:
            options.insert(0, (t("profedit.no_script"), ""))
        options.append((t("profedit.other_path"), self.OTHER))
        listed = current in [value for _, value in options]
        yield Select(options=options, value=current if listed else self.OTHER, allow_blank=False, id=f"f-{name}-pick")
        field = Input(value="" if listed else current, placeholder=t("profedit.ph_path"), id=f"f-{name}")
        field.display = not listed
        yield field

    @on(Select.Changed, "#f-preseed-pick, #f-post-pick")
    def _on_file_picked(self, event: Select.Changed) -> None:
        field = self.query_one("#" + (event.select.id or "").removesuffix("-pick"), Input)
        field.display = event.value == self.OTHER
        if field.display and self.is_mounted and event.select.has_focus:
            field.focus()

    def _file_value(self, name: str) -> str:
        picked = self.query_one(f"#f-{name}-pick", Select).value
        if picked == self.OTHER:
            return self.query_one(f"#f-{name}", Input).value.strip()
        return str(picked)

    def on_save(self) -> None:
        id_val   = self.query_one("#f-id",      Input).value.strip()
        desc     = self.query_one("#f-desc",    Input).value.strip()
        preseed  = self._file_value("preseed")
        post     = self._file_value("post")

        if not id_val.isdigit():
            self.notify(t("common.id_number"), severity="error")
            return
        if not desc:
            self.notify(t("profedit.desc_empty"), severity="error")
            return

        installer = str(self.query_one("#f-installer", Select).value)
        params    = self.query_one("#f-params", Input).value.strip()
        wait      = self.query_one("#f-timeout", Input).value.strip()
        if wait and not wait.isdigit():
            self.notify(t("profile.bad_timeout"), severity="error")
            return
        candidate = Profile(
            id=int(id_val), description=desc, preseed=preseed, postinstall=post, installer=installer,
            boot_params=params, boot_timeout=int(wait) if wait else None,
        )
        problems = candidate.problems()
        if problems:
            self.notify("\n".join(problems), severity="error", timeout=10)
            return

        own_file = self._profile.source_file if self._profile else None
        if any(o.id == candidate.id and o.source_file != own_file for o in load_profiles()):
            self.notify(t("common.id_taken", id=candidate.id), severity="error")
            return

        p = self._profile or candidate
        p.id, p.description, p.preseed, p.postinstall = candidate.id, desc, preseed, post
        p.installer, p.boot_params, p.boot_timeout = installer, candidate.boot_params, candidate.boot_timeout
        try:
            save_profile(p)
        except OSError as exc:
            self.notify(t("profedit.save_failed", error=exc), severity="error")
            return
        self.notify(t("profedit.saved", file=p.source_file.name if p.source_file else ""))
        self.app.pop_screen()


class ProfilePanel(Panel):
    """Step 2: pick (or manage) the profile."""

    BINDINGS = [
        Binding("n", "new", t("common.new")),
        Binding("e", "edit", t("common.edit")),
        Binding("delete", "delete", t("common.delete"), key_display="Del"),
    ]

    def action_new(self) -> None:
        self.on_new()

    def action_edit(self) -> None:
        """Edit what the cursor is on: the profile, or one of its files in the lower list."""
        files = self.query_one("#profile-files", DataTable)
        if files.has_focus:
            self.action_edit_file("preseed" if files.cursor_row == 0 else "postinstall")
        else:
            self.on_edit()

    def action_delete(self) -> None:
        self.on_delete()

    def action_edit_file(self, which: str) -> None:
        """Open the preseed or the first-boot script of the profile under the cursor."""
        profile = self._current()
        if not profile:
            return
        if which == "preseed":
            path = profile.preseed_path() if profile.preseed else None
        else:
            path = profile.postinstall_path()
        if path is None:
            self.notify(t("profile.no_postinstall" if which == "postinstall" else "profile.no_preseed"), severity="warning")
            return
        self.app.push_screen(FileEditScreen(path))

    def compose(self) -> ComposeResult:
        self.box_title(t("proflist.title"))
        table = DataTable(id="profile-table", cursor_type="row")
        table.add_columns(t("col.id"), t("col.description"))
        yield table
        yield Label(t("proflist.files"), classes="section-label")
        files = PlainTable(id="profile-files", cursor_type="row", show_header=False)
        files.add_columns("kind", "file")
        yield files

    def on_mount(self) -> None:
        self._profiles: list[Profile] = []

    @on(DataTable.RowHighlighted, "#profile-table")
    def _show_detail(self) -> None:
        """List the files of the profile under the cursor."""
        table = self.query_one("#profile-table", DataTable)
        files = self.query_one("#profile-files", DataTable)
        if not self._profiles or not 0 <= table.cursor_row < len(self._profiles):
            files.clear()
            return
        prof = self._profiles[table.cursor_row]

        def cell(value: str, path: Optional[Path]) -> Text:
            if not value:
                return Text("—", style="dim")
            if path is None or not path.is_file():
                return Text(t("proflist.missing", value=value), style="bold red")
            return Text(value)

        installer = prof.installer if prof.installer in INSTALLERS else "preseed"
        self.refill(files, [
            (Text(installer.capitalize(), style="bold"), cell(prof.preseed, prof.preseed_path() if prof.preseed else None)),
            (Text("Postinstall", style="bold"), cell(prof.postinstall, prof.postinstall_path())),
        ])

    @on(DataTable.RowSelected, "#profile-files")
    def _open_file(self, event: DataTable.RowSelected) -> None:
        self.action_edit_file("preseed" if event.cursor_row == 0 else "postinstall")

    def show_panel(self) -> None:
        self._refresh()

    def _refresh(self) -> None:
        self._profiles = self.load_profile_list()

        selected = self.app.selected_profile  # type: ignore[attr-defined]
        if selected:
            self.app.selected_profile = next(  # type: ignore[attr-defined]
                (p for p in self._profiles if p.source_file == selected.source_file), None
            )

        self.refill(self.query_one("#profile-table", DataTable), [(str(p.id), p.description) for p in self._profiles])
        self._show_detail()

    def _current(self) -> Optional[Profile]:
        table = self.query_one("#profile-table", DataTable)
        if not self._profiles or not 0 <= table.cursor_row < len(self._profiles):
            self.notify(t("common.none_selected"), severity="warning")
            return None
        return self._profiles[table.cursor_row]

    @on(DataTable.RowSelected, "#profile-table")
    def on_select(self) -> None:
        profile = self._current()
        if profile:
            self.app.selected_profile = profile  # type: ignore[attr-defined]
            self.bench().advance()

    def on_new(self) -> None:
        next_id = max((p.id for p in self._profiles), default=1000) + 1
        self.app.push_screen(ProfileEditScreen(next_id=next_id))

    def on_edit(self) -> None:
        profile = self._current()
        if profile:
            self.app.push_screen(ProfileEditScreen(profile))

    def on_delete(self) -> None:
        p = self._current()
        if p:
            self.app.push_screen(
                ConfirmModal(t("proflist.confirm_delete", name=p.description)),
                callback=lambda confirmed: self._do_delete(p, bool(confirmed)),
            )

    def _do_delete(self, p: Profile, confirmed: bool) -> None:
        if not confirmed:
            return
        try:
            delete_profile(p)
        except OSError as exc:
            self.notify(t("proflist.delete_failed", error=exc), severity="error")
            return
        self.notify(t("proflist.deleted"))
        self._refresh()


class EditorHelp(ModalScreen[None]):
    """All keys of the editor. The text is one translated block: "keys | what they do" per line."""

    BINDINGS = [
        Binding("escape", "close", t("common.back")),
        Binding("q,f1,enter", "close", show=False),
    ]

    def compose(self) -> ComposeResult:
        grid = Table.grid(padding=(0, 2))       # a long description wraps inside its own column
        grid.add_column(style="bold", no_wrap=True)
        grid.add_column()
        for line in t("fileedit.help_text").splitlines():
            keys, _, text = line.partition("|")
            grid.add_row(keys.strip(), text.strip())
        with VerticalScroll(id="help-box") as box:
            box.border_title = t("fileedit.help_title")
            box.border_subtitle = f"Esc = {t('common.back')}"
            yield Static(grid)

    def on_mount(self) -> None:
        self.query_one("#help-box").focus()

    def action_close(self) -> None:
        self.dismiss(None)


class FileEditScreen(BaseScreen):
    """Editor for an answer file or a first-boot script, with vi-style keys (see VimArea)."""

    BINDINGS = [
        Binding("escape", "back", t("common.back"), priority=True),
        Binding("ctrl+s", "save", t("common.save"), priority=True),
        Binding("f1", "help", t("fileedit.help"), priority=True),
    ]

    def __init__(self, path: Path) -> None:
        super().__init__()
        self._path = path
        self._saved_text = ""

    def action_help(self) -> None:
        self.app.push_screen(EditorHelp())

    def body(self) -> ComposeResult:
        self.box_title(str(self._path))
        yield VimArea(id="editor", show_line_numbers=True, tab_behavior="indent")
        yield Static("", id="editor-status")

    def _show_status(self) -> None:
        """Mode, position and the keys that matter in this mode."""
        editor = self.query_one(VimArea)
        if editor.mode == "command":
            help_key = "fileedit.help_command" if editor.prefix == ":" else "fileedit.help_search"
            line = Text.assemble((editor.prefix + editor.command, "bold"), ("▏   " + t(help_key), "dim"))
        else:
            row, col = editor.cursor_location
            line = Text.assemble(
                (f" {t('fileedit.mode_' + editor.mode)} ", "bold reverse"),
                (f"  {row + 1}:{col + 1}  {editor.typed:<3} ", "bold"),
                (t("fileedit.help_" + ("visual" if editor.mode == "vline" else editor.mode)), "dim"),
            )
        self.query_one("#editor-status", Static).update(line)

    def _run_command(self, command: str) -> None:
        """What was typed after ":" (line numbers are handled by the editor itself)."""
        if command in ("h", "help"):
            self.action_help()
        elif command in ("w", "wq", "x"):
            if not self.action_save():
                return
            if command != "w":
                self.app.pop_screen()
        elif command == "q":
            self.action_back()
        elif command == "q!":
            self.app.pop_screen()
        else:
            self.notify(t("fileedit.bad_command", command=command), severity="warning")

    def on_mount(self) -> None:
        editor = self.query_one(VimArea)
        editor.on_status = self._show_status
        editor.on_command = self._run_command
        try:
            self._saved_text = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            self._saved_text = ""           # a new file is created on save
            self.notify(t("fileedit.new_file"))
        except (OSError, UnicodeDecodeError) as exc:
            self.notify(t("fileedit.read_failed", error=exc), severity="error", timeout=10)
            editor.read_only = True
        editor.load_text(self._saved_text)
        editor.focus()
        self._show_status()

    @on(TextArea.SelectionChanged)
    def _moved(self) -> None:
        self._show_status()         # also follows the mouse

    def action_save(self) -> bool:
        editor = self.query_one(TextArea)
        if editor.read_only:
            return False
        text = editor.text
        if text and not text.endswith("\n"):
            text += "\n"
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write(self._path, text)
        except OSError as exc:
            self.notify(t("fileedit.save_failed", error=exc), severity="error", timeout=10)
            return False
        self._saved_text = editor.text
        self.notify(t("common.saved"))
        return True

    def action_back(self) -> None:
        if self.query_one(VimArea).leave_mode():
            return                  # Escape first leaves insert/visual/command mode
        if self.query_one(TextArea).text == self._saved_text:
            self.app.pop_screen()
            return
        self.app.push_screen(
            ConfirmModal(t("fileedit.discard")),
            callback=lambda ok: self.app.pop_screen() if ok else None,
        )


def _method_options() -> list[tuple[str, str]]:
    return [(t("method.initrd"), "initrd"), (t("method.file"), "file")]


class BuildPanel(Panel):
    """Step 3: build the ISO."""

    BINDINGS = [Binding("b", "start", t("buildscr.start"))]

    def action_start(self) -> None:
        self.on_build()

    def compose(self) -> ComposeResult:
        self.box_title(t("buildscr.title"))
        with Vertical(id="build-config"):
            yield Static("", id="build-iso")
            yield Static("", id="build-profile")
            yield Label(t("buildscr.method"))
            yield Select(
                options=_method_options(),
                value=SETTINGS.method,
                allow_blank=False,
                id="method-select",
            )
            # Shown instead of the choice: a kickstart has only one way in
            yield Static("", id="method-fixed")
            yield Label(t("buildscr.output"))
            yield Input(id="output-path")
        yield Rule()
        yield Log(id="build-log", auto_scroll=True)

    def on_mount(self) -> None:
        self._default_out = ""
        self._default_method = SETTINGS.method

    def show_panel(self) -> None:
        if self._busy:
            return
        iso  = self.app.selected_iso      # type: ignore[attr-defined]
        prof = self.app.selected_profile  # type: ignore[attr-defined]
        width = max(cell_len(t("main.iso")), cell_len(t("main.profile"))) + 2
        self.query_one("#build-iso", Static).update(Text.assemble(
            (pad(t("main.iso"), width), "bold"), iso.name if iso else t("common.not_chosen"),
        ))
        self.query_one("#build-profile", Static).update(Text.assemble(
            (pad(t("main.profile"), width), "bold"), prof.description if prof else t("common.not_chosen"),
        ))
        # Follow the selection and the settings, unless the user typed something else
        field = self.query_one("#output-path", Input)
        default_out = str(default_output_path(iso, prof)) if iso and prof else ""
        if field.value.strip() in ("", self._default_out):
            field.value = default_out
        self._default_out = default_out
        select = self.query_one("#method-select", Select)
        fixed = prof is not None and prof.installer in ("kickstart", "autoinstall")
        select.display = not fixed
        note = self.query_one("#method-fixed", Static)
        note.display = fixed
        if fixed:
            note.update(t(f"method.{prof.installer}"))
        if select.value == self._default_method:
            select.value = SETTINGS.method
        self._default_method = SETTINGS.method

    @on(Input.Submitted, "#output-path")
    def on_build(self) -> None:
        if self._busy:
            self.notify(t("common.busy"), severity="warning")
            return
        iso  = self.app.selected_iso      # type: ignore[attr-defined]
        prof = self.app.selected_profile  # type: ignore[attr-defined]
        if not iso or not prof:
            self.notify(t("buildscr.need_both"), severity="error")
            return
        problems = prof.problems()
        if problems:
            self.notify("\n".join(problems), severity="error", timeout=10)
            return

        raw_output = self.query_one("#output-path", Input).value.strip()
        if not raw_output:
            self.notify(t("buildscr.output_empty"), severity="error")
            return
        output = user_path(raw_output)
        if output.is_dir():
            self.notify(t("buildscr.output_is_dir"), severity="error")
            return
        method = str(self.query_one("#method-select", Select).value)

        def start(confirmed: Optional[bool] = True) -> None:
            if confirmed:
                self.set_busy(True)
                self.query_one("#build-log", Log).clear()
                self.query_one("#build-log", Log).focus()
                self._run_build(iso, prof, output, method)

        if output.exists():
            self.app.push_screen(
                ConfirmModal(t("buildscr.overwrite", name=output.name)),
                callback=start,
            )
        else:
            start()

    @work(thread=True, exclusive=True)
    def _run_build(
        self, iso: ISOSource, prof: Profile, output: Path, method: str
    ) -> None:
        log_widget = self.query_one("#build-log", Log)

        def log(msg: str) -> None:
            self.app.call_from_thread(log_widget.write_line, msg)

        try:
            BuildEngine(iso=iso, profile=prof, output=output, method=method, log=log).run()
            self.app.last_output = output  # type: ignore[attr-defined]
            log(t("buildscr.next_step", step=f"4 {t('main.usb')}"))
            self.app.call_from_thread(self.bench().refresh_nav)
        except Exception as exc:
            log("\n" + t("common.error_line", error=exc))
        finally:
            self.app.call_from_thread(self.set_busy, False)


class DependencyScreen(BaseScreen):
    """Shown at startup only if a required system tool is missing."""

    BINDINGS = [
        Binding("escape", "back", t("depscr.continue")),
        Binding("r", "recheck", t("depscr.recheck")),
    ]

    def action_recheck(self) -> None:
        self._check()

    def body(self) -> ComposeResult:
        self.box_title(t("depscr.title"))
        table = PlainTable(id="dep-table", cursor_type="none")
        table.add_columns(t("depscr.col_tool"), t("col.status"), t("depscr.col_package"), t("depscr.col_use"))
        yield table
        yield Static("", id="dep-summary")

    def on_mount(self) -> None:
        self._check()

    def _check(self) -> None:
        results = check_dependencies()
        missing = sorted({r.package for r in results if r.required and not r.found})

        self.refill(self.query_one(DataTable), [
            (
                r.name,
                Text(t("depscr.ok"), style="bold green") if r.found
                else Text(t("depscr.missing"), style="bold red"),
                r.package,
                r.description,
            )
            for r in results
        ])

        if missing:
            summary = "[bold red]" + t("depscr.summary_missing") + "[/]\n" + \
                t("depscr.install", packages=" ".join(missing))
        else:
            summary = "[bold green]" + t("depscr.summary_ok") + "[/]"
        self.query_one("#dep-summary", Static).update(summary)


class DownloadScreen(BaseScreen):
    """Manage the ISO sources in iso.yaml and their downloaded files."""

    BINDINGS = [
        Binding("x", "delete_cache", t("dlscr.delete_cache")),
        Binding("n", "new", t("common.new")),
        Binding("e", "edit", t("common.edit")),
        Binding("delete", "delete", t("common.delete"), key_display="Del"),
    ]

    def action_new(self) -> None:
        if not self._busy:
            self.on_new()

    def action_edit(self) -> None:
        if not self._busy:
            self.on_edit()

    def action_delete(self) -> None:
        if not self._busy:
            self.on_delete()

    def on_new(self) -> None:
        next_id = max((s.id for s in self._sources), default=1000) + 1
        self.app.push_screen(ISOEditScreen(next_id=next_id))

    def on_edit(self) -> None:
        source = self._current()
        if source:
            self.app.push_screen(ISOEditScreen(source))

    def on_delete(self) -> None:
        s = self._current()
        if s:
            self.app.push_screen(
                ConfirmModal(t("isolist.confirm_delete", name=s.name)),
                callback=lambda confirmed: self._do_delete_source(s, bool(confirmed)),
            )

    def _do_delete_source(self, source: ISOSource, confirmed: bool) -> None:
        if not confirmed:
            return
        sources = self.load_sources()
        if sources is None:
            return
        try:
            save_iso_sources([s for s in sources if s.id != source.id])
        except OSError as exc:
            self.notify(t("isoedit.yaml_write_failed", error=exc), severity="error")
            return
        self.notify(t("isolist.deleted", name=source.name))
        self._reload()

    def __init__(self, auto: Optional[ISOSource] = None) -> None:
        super().__init__()
        self._auto = auto   # wizard: start downloading this entry right away

    def action_delete_cache(self) -> None:
        if not self._busy:
            self.on_delete_cache()

    def body(self) -> ComposeResult:
        self.box_title(t("isolist.title"))
        table = DownloadTable(id="dl-table", cursor_type="row")
        table.add_columns(t("col.id"), t("col.arch"), t("col.status"), t("col.name"))
        yield table
        yield Rule()
        yield ProgressBar(total=100, show_eta=False, id="dl-progress")
        yield Log(id="dl-log", auto_scroll=True)

    def on_mount(self) -> None:
        self._sources: list[ISOSource] = []
        self._reload()
        # After the first layout, so the log knows its width and wraps the line
        self.call_after_refresh(self.query_one("#dl-log", Log).write_line, t("dlscr.hint"))
        table = self.query_one(DataTable)
        table.focus()
        if self._auto is not None:
            index = next((i for i, src in enumerate(self._sources) if src.id == self._auto.id), None)
            if index is not None:
                table.move_cursor(row=index)
                self.call_after_refresh(self.on_download)

    def on_screen_resume(self) -> None:
        if not self._busy:
            self._reload()   # an entry may have been added or edited

    def _reload(self) -> None:
        self._sources = self.load_sources() or []
        self.app.sync_sources(self._sources)  # type: ignore[attr-defined]
        self._refresh_table()

    def _refresh_table(self) -> None:
        self.refill(self.query_one(DataTable), [
            (str(s.id), s.arch, _availability(s), s.name) for s in self._sources
        ])

    def _current(self) -> Optional[ISOSource]:
        table = self.query_one(DataTable)
        if not self._sources or not 0 <= table.cursor_row < len(self._sources):
            self.notify(t("common.none_selected"), severity="warning")
            return None
        return self._sources[table.cursor_row]

    @on(DataTable.RowSelected)
    def on_download(self) -> None:
        if self._busy:
            return
        iso = self._current()
        if not iso:
            return
        if iso.is_local():
            self.notify(t("dlscr.local_no_download"), severity="information")
            return

        if iso.cached_path().exists():
            self.app.push_screen(
                ConfirmModal(t("dlscr.confirm_redownload", name=iso.name)),
                callback=lambda confirmed: self._start_download(iso) if confirmed else None,
            )
            return

        self._start_download(iso)

    def _start_download(self, iso: ISOSource) -> None:
        self.set_busy(True)
        self.query_one(ProgressBar).update(progress=0)
        self._download_worker(iso)

    @work(thread=True, exclusive=True)
    def _download_worker(self, iso: ISOSource) -> None:
        log_widget = self.query_one("#dl-log", Log)

        def log(msg: str) -> None:
            self.app.call_from_thread(log_widget.write_line, msg)

        def progress(pct: int) -> None:
            self.app.call_from_thread(self._update_progress, pct)

        try:
            download_iso(iso, log, progress, force=True)
            log("\n" + t("dlscr.finished", name=iso.name))
        except Exception as exc:
            log("\n" + t("common.error_line", error=exc))
        finally:
            self.app.call_from_thread(self._refresh_table)
            self.app.call_from_thread(self.set_busy, False)

    def _update_progress(self, pct: int) -> None:
        self.query_one(ProgressBar).update(progress=pct)

    def on_delete_cache(self) -> None:
        iso = self._current()
        if not iso:
            return
        if iso.is_local() or not iso.cached_path().exists():
            self.notify(t("dlscr.no_cache"), severity="warning")
            return
        self.app.push_screen(
            ConfirmModal(t("dlscr.confirm_delete", name=iso.name)),
            callback=lambda confirmed: self._do_delete(iso, bool(confirmed)),
        )

    def _do_delete(self, iso: ISOSource, confirmed: bool) -> None:
        if not confirmed:
            return
        try:
            if delete_cached_iso(iso):
                self.notify(t("dlscr.cache_deleted", file=iso.cached_path().name))
        except OSError as exc:
            self.notify(t("dlscr.cache_delete_failed", error=exc), severity="error")
        self._refresh_table()


class UsbPanel(Panel):
    """Step 4: write a built ISO to a USB stick (dd) or burn it to CD/DVD/BD (xorriso)."""

    BINDINGS = [
        Binding("r", "refresh", t("usb.refresh")),
        Binding("w", "write", t("usb.write")),
    ]

    def action_refresh(self) -> None:
        self.on_refresh()

    def action_write(self) -> None:
        self.on_write()

    def compose(self) -> ComposeResult:
        self.box_title(t("usb.title"))
        yield Static(t("usb.warning"), id="usb-warning")
        with Vertical(id="usb-config"):
            yield Label(t("usb.iso_path"))
            yield Input(placeholder=str(OUTPUT_DIR / "custom.iso"), id="usb-iso-path")
        yield Label(t("usb.devices"), classes="section-label")
        table = PlainTable(id="usb-table", cursor_type="row")
        table.add_columns(
            t("usb.col_device"), t("usb.col_kind"), t("usb.col_size"), t("usb.col_status"), t("usb.col_model"),
        )
        yield table
        with Vertical(id="usb-confirm-box"):
            yield Label("", id="confirm-label", classes="section-label")
            yield Input(placeholder="/dev/sdX", id="confirm-dev")
            yield Static("", id="usb-status")
        yield Rule()
        yield ProgressBar(total=100, show_eta=False, id="usb-progress")
        yield Log(id="usb-log", auto_scroll=True)

    def _default_iso(self) -> Optional[Path]:
        """The ISO built in this session, else the newest one in the output directory."""
        last = self.app.last_output  # type: ignore[attr-defined]
        if last and last.is_file():
            return last
        try:
            isos = [p for p in OUTPUT_DIR.glob("*.iso") if p.is_file()]
            return max(isos, key=lambda p: p.stat().st_mtime, default=None)
        except OSError:
            return None

    def on_mount(self) -> None:
        self._devices: list[BlockDevice] = []
        self._selected: Optional[BlockDevice] = None
        self._is_root = os.geteuid() == 0
        if not self._is_root:
            self.query_one("#usb-log", Log).write_line(
                t("usb.need_root_log", command=f"sudo {sys.executable} {Path(__file__).resolve()}")
            )
        self._last_default: Optional[Path] = None
        self._signature: tuple = ()
        self.set_interval(2.0, self._watch_devices)

    def show_panel(self) -> None:
        if self._busy:
            return
        # Offer the newest build, unless the user typed another path
        field = self.query_one("#usb-iso-path", Input)
        default = self._default_iso()
        if default and field.value.strip() in ("", str(self._last_default or "")):
            field.value = str(default)
        self._last_default = default
        self._refresh_devices()

    def focus_panel(self) -> None:
        self.query_one(DataTable).focus()   # so the shortcuts work right away

    def _watch_devices(self) -> None:
        """Re-read the list by itself when a stick or a disc comes or goes."""
        shown = self.display and self.screen.is_current
        if self._busy or not shown or block_device_signature() == self._signature:
            return
        before = [(d.path, d.status_text()) for d in self._devices]
        self._refresh_devices()
        if [(d.path, d.status_text()) for d in self._devices] != before:
            self.notify(t("usb.list_changed"))

    def _refresh_devices(self) -> None:
        keep = self._selected.path if self._selected else None
        self._signature = block_device_signature()
        self._devices = list_block_devices()
        table = self.query_one(DataTable)
        self.refill(table, [
            (
                d.path,
                t(f"usb.kind_{d.kind}"),
                f"{d.size_gb:.1f} GB" if d.size_bytes else "—",
                d.status_text() if d.kind == "optical"
                else ", ".join(mp for _, mp in device_mounts(d.name)) or "—",
                d.model,
            )
            for d in self._devices
        ])
        if self._devices:
            # Stay on the device that was selected, wherever it is in the new list
            row = next(
                (i for i, d in enumerate(self._devices) if d.path == keep),
                min(table.cursor_row, len(self._devices) - 1),
            )
            table.move_cursor(row=row)
            self._selected = self._devices[row]
        else:
            self._selected = None
        self._validate()

    # ── selection & validation ────────────────────────────────────────────────

    @on(DataTable.RowHighlighted)
    @on(DataTable.RowSelected)
    def on_row_chosen(self, event: DataTable.RowHighlighted | DataTable.RowSelected) -> None:
        if 0 <= event.cursor_row < len(self._devices):
            self._selected = self._devices[event.cursor_row]
            self._validate()

    @on(Input.Changed)
    def on_input_changed(self) -> None:
        self._validate()

    def _iso_path(self) -> Optional[Path]:
        raw = self.query_one("#usb-iso-path", Input).value.strip()
        return user_path(raw) if raw else None

    def _blocker(self) -> str:
        """Why writing is not possible right now ('' = ready)."""
        blocker = write_blocker(self._iso_path(), self._selected)
        if blocker:
            return blocker
        if self.query_one("#confirm-dev", Input).value.strip() != self._selected.path:
            return t("usb.block_confirm", device=self._selected.path)
        return ""

    def _validate(self) -> None:
        target = self._selected.path if self._selected else "/dev/sdX"
        self.query_one("#confirm-label", Label).update(t("usb.confirm_label", device=target))
        blocker = self._blocker()
        self.query_one("#usb-status", Static).update(
            f"[yellow]{blocker}[/]" if blocker else "[bold green]" + t("usb.ready") + "[/]"
        )

    # ── actions ───────────────────────────────────────────────────────────────

    def on_refresh(self) -> None:
        if self._busy:
            return
        self._refresh_devices()
        self.notify(t("usb.refreshed"))

    @on(Input.Submitted, "#confirm-dev")
    def on_write(self) -> None:
        if self._busy:
            self.notify(t("common.busy"), severity="warning")
            return
        iso_path = self._iso_path()
        device   = self._selected
        blocker  = self._blocker()
        if blocker or iso_path is None or device is None:
            self._validate()
            self.notify(blocker, severity="warning")
            return
        self.app.push_screen(
            ConfirmModal(t(
                "usb.confirm_write", iso=iso_path.name, size=fmt_size(iso_path.stat().st_size),
                device=device.path, model=device.model,
                device_size=device.status_text() if device.kind == "optical" else f"{device.size_gb:.1f} GB",
            )),
            callback=lambda ok: self._start_write(iso_path, device) if ok else None,
        )

    def _start_write(self, iso_path: Path, device: BlockDevice) -> None:
        self.set_busy(True)
        self.query_one(ProgressBar).update(progress=0)
        self._write_worker(iso_path, device)

    @work(thread=True, exclusive=True)
    def _write_worker(self, iso_path: Path, device: BlockDevice) -> None:
        log_widget = self.query_one("#usb-log", Log)

        def log(msg: str) -> None:
            self.app.call_from_thread(log_widget.write_line, msg)

        try:
            write_image(
                iso_path, device, log,
                lambda pct: self.app.call_from_thread(self._update_usb_progress, pct),
            )
        except Exception as exc:
            log("\n" + t("common.error_line", error=exc))
        finally:
            self.app.call_from_thread(self._after_write)

    def _after_write(self) -> None:
        self.set_busy(False)
        self.query_one("#confirm-dev", Input).value = ""  # require a fresh confirmation
        self._refresh_devices()

    def _update_usb_progress(self, pct: int) -> None:
        self.query_one(ProgressBar).update(progress=pct)


class TemplatesPanel(Panel):
    """All answer files and first-boot scripts in templates/: edit, new, duplicate, rename, delete."""

    BINDINGS = [
        Binding("e", "edit", t("common.edit")),
        Binding("n", "new", t("common.new")),
        Binding("d", "duplicate", t("tpl.duplicate")),
        Binding("r", "rename", t("tpl.rename")),
        Binding("delete", "delete", t("common.delete"), key_display="Del"),
    ]

    def compose(self) -> ComposeResult:
        self.box_title(t("tpl.title"))
        table = PlainTable(id="tpl-table", cursor_type="row")
        table.add_columns(t("tpl.col_file"), t("tpl.col_used"))
        yield table
        yield Label(t("tpl.used_by"), classes="section-label")
        yield Static("", id="tpl-users")

    def on_mount(self) -> None:
        self._names: list[str] = []
        self._profiles: list[Profile] = []

    @on(DataTable.RowHighlighted)
    def _show_users(self) -> None:
        """ID and description of the profiles that use the file under the cursor."""
        table = self.query_one(DataTable)
        lines: list[Text] = []
        if self._names and 0 <= table.cursor_row < len(self._names):
            lines = [
                Text.assemble((f"{p.id}  ", "bold"), p.description)
                for p in template_users(self._names[table.cursor_row], self._profiles)
            ]
        self.query_one("#tpl-users", Static).update(
            Text("\n").join(lines) if lines else Text(t("tpl.unused"), style="dim")
        )

    def show_panel(self) -> None:
        self._refresh()

    def _refresh(self, select: str = "") -> None:
        answers, scripts = template_files()
        profiles = self._profiles = load_profiles()
        self._names = [Path(f).name for f in answers + scripts]
        table = self.query_one(DataTable)
        self.refill(table, [
            (
                name,
                id_ranges([p.id for p in template_users(name, profiles)]) or "—",
            )
            for name in self._names
        ])
        if select in self._names:
            table.move_cursor(row=self._names.index(select))
        self._show_users()

    def _current(self) -> Optional[str]:
        table = self.query_one(DataTable)
        if not self._names or not 0 <= table.cursor_row < len(self._names):
            self.notify(t("common.none_selected"), severity="warning")
            return None
        return self._names[table.cursor_row]

    def _ask_name(self, message: str, value: str, then: Callable[[str], None]) -> None:
        """Ask for a file name and run `then` with it; problems become a readable message."""
        def answered(name: Optional[str]) -> None:
            if not name:
                return
            try:
                then(name)
            except (ConfigError, OSError) as exc:
                self.notify(str(exc), severity="error", timeout=10)
        self.app.push_screen(NameModal(message, value), callback=answered)

    @on(DataTable.RowSelected)
    def action_edit(self) -> None:
        name = self._current()
        if name:
            self.app.push_screen(FileEditScreen(TEMPLATES_DIR / name))

    def action_new(self) -> None:
        def create(name: str) -> None:
            check_template_name(name)
            TEMPLATES_DIR.mkdir(parents=True, exist_ok=True)
            _atomic_write(TEMPLATES_DIR / name, "#!/bin/bash\n" if name.endswith(".sh") else "")
            self._refresh(select=name)
            self.app.push_screen(FileEditScreen(TEMPLATES_DIR / name))
        self._ask_name(t("tpl.ask_new"), "", create)

    def action_duplicate(self) -> None:
        source = self._current()
        if not source:
            return
        def copy(name: str) -> None:
            check_template_name(name)
            shutil.copy2(TEMPLATES_DIR / source, TEMPLATES_DIR / name)
            self._refresh(select=name)
            self.notify(t("tpl.duplicated", name=name))
        stem, suffix = Path(source).stem, Path(source).suffix
        self._ask_name(t("tpl.ask_duplicate", name=source), f"{stem}_copy{suffix}", copy)

    def action_rename(self) -> None:
        source = self._current()
        if not source:
            return
        def rename(name: str) -> None:
            if name == source:
                return
            users = rename_template(source, name)
            self._refresh(select=name)
            if users:
                self.notify(t("tpl.renamed_profiles", name=name, profiles=", ".join(str(p.id) for p in users)))
            else:
                self.notify(t("tpl.renamed", name=name))
        self._ask_name(t("tpl.ask_rename", name=source), source, rename)

    def action_delete(self) -> None:
        name = self._current()
        if not name:
            return
        users = template_users(name, load_profiles())
        if users:
            self.notify(
                t("tpl.in_use", name=name, profiles=", ".join(str(p.id) for p in users)),
                severity="error", timeout=10,
            )
            return
        self.app.push_screen(
            ConfirmModal(t("tpl.confirm_delete", name=name)),
            callback=lambda ok: self._do_delete(name) if ok else None,
        )

    def _do_delete(self, name: str) -> None:
        try:
            (TEMPLATES_DIR / name).unlink()
        except OSError as exc:
            self.notify(t("tpl.delete_failed", error=exc), severity="error", timeout=10)
            return
        self.notify(t("tpl.deleted", name=name))
        self._refresh()


class SettingsPanel(Panel):
    """Everything that is not a work step."""


    def _options(self) -> list[Option]:
        languages = available_languages()
        language = languages.get(SETTINGS.language) or languages.get(t.code, t.code)
        rows = [
            ("language", t("langscr.title"),         language),
            ("theme",    t("settings.item_theme"),    self.app.theme),
            ("defaults", t("settings.item_defaults"), SETTINGS.method),
            ("sources",  t("isolist.title"),          ""),
        ]
        width = max(cell_len(label) for _, label, _ in rows)
        return [
            Option(Text.assemble((pad(label, width), "bold"), "   ", (value, "dim")), id=key)
            for key, label, value in rows
        ]

    def compose(self) -> ComposeResult:
        self.box_title(t("settings.title"))
        yield OptionList(id="settings-list")
        yield Static(t("settings.file", path=SETTINGS_FILE), classes="hint")

    def show_panel(self) -> None:
        menu = self.query_one(OptionList)
        index = menu.highlighted
        menu.clear_options()
        menu.add_options(self._options())
        menu.highlighted = index if index is not None else 0

    @on(OptionList.OptionSelected, "#settings-list")
    def on_choose(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        screens = {"language": LanguageScreen, "theme": ThemeScreen, "defaults": DefaultsScreen, "sources": DownloadScreen}
        self.app.push_screen(screens[str(event.option.id)]())


class ThemeScreen(BaseScreen):
    """Pick the colour theme; moving the cursor previews it."""


    def body(self) -> ComposeResult:
        self.box_title(t("settings.item_theme"))
        yield DataTable(id="theme-table", cursor_type="row", show_header=False)

    def on_mount(self) -> None:
        self._original = self.app.theme
        self._keep = False
        self._names = sorted(self.app.available_themes)
        table = self.query_one(DataTable)
        table.add_column("theme")
        for name in self._names:
            table.add_row(name)
        if self._original in self._names:
            table.move_cursor(row=self._names.index(self._original))
        table.focus()

    @on(DataTable.RowHighlighted)
    def on_preview(self, event: DataTable.RowHighlighted) -> None:
        if 0 <= event.cursor_row < len(self._names):
            self.app.theme = self._names[event.cursor_row]

    @on(DataTable.RowSelected)
    def on_select(self) -> None:
        self._keep = True
        SETTINGS.theme = self.app.theme
        if self.app.store_settings():  # type: ignore[attr-defined]
            self.app.pop_screen()

    def on_unmount(self) -> None:
        if not self._keep:
            self.app.theme = self._original


class DefaultsScreen(BaseScreen):
    """Build defaults stored in ~/.config/iso-builder/settings.json."""

    BINDINGS = [
        Binding("escape", "back", t("common.cancel")),
        Binding("ctrl+s", "save", t("common.save")),
    ]

    def action_save(self) -> None:
        self.on_save()

    def body(self) -> ComposeResult:
        self.box_title(t("settings.item_defaults"))
        with Vertical(id="edit-form"):
            yield Label(t("settings.method"))
            yield Select(options=_method_options(), value=SETTINGS.method, allow_blank=False, id="s-method")
            yield Label(t("settings.output_dir", default=BASE_DIR / "output"))
            yield Input(value=SETTINGS.output_dir, placeholder=str(BASE_DIR / "output"), id="s-output")
            yield Label(t("settings.downloads_dir", default=BASE_DIR / "downloads"))
            yield Input(value=SETTINGS.downloads_dir, placeholder=str(BASE_DIR / "downloads"), id="s-downloads")

    def on_save(self) -> None:
        output_dir    = self.query_one("#s-output",    Input).value.strip()
        downloads_dir = self.query_one("#s-downloads", Input).value.strip()

        for raw in (output_dir, downloads_dir):
            if raw and user_path(raw).exists() and not user_path(raw).is_dir():
                self.notify(t("settings.dir_invalid", path=raw), severity="error")
                return

        SETTINGS.method        = str(self.query_one("#s-method", Select).value)
        SETTINGS.output_dir    = output_dir
        SETTINGS.downloads_dir = downloads_dir
        if not self.app.store_settings():  # type: ignore[attr-defined]
            return
        apply_settings(SETTINGS, t.code)   # directories take effect immediately
        self.notify(t("common.saved"))
        self.app.pop_screen()


class LanguageScreen(BaseScreen):
    """Pick the interface language; every lang/<code>.json shows up here."""

    AUTO = "auto"

    def on_unmount(self) -> None:
        self.app.first_start_done()  # type: ignore[attr-defined]

    def body(self) -> ComposeResult:
        self.box_title(t("langscr.title"))
        yield DataTable(id="lang-table", cursor_type="row", zebra_stripes=True)
        yield Static(t("langscr.hint"), classes="hint")

    def on_mount(self) -> None:
        languages = available_languages()
        current = SETTINGS.language if SETTINGS.language in languages else self.AUTO
        table = self.query_one(DataTable)
        table.add_columns(t("langscr.col_language"), t("langscr.col_code"), "")
        self._codes = [self.AUTO, *languages]
        table.add_row(t("langscr.auto"), system_language(), t("langscr.active") if current == self.AUTO else "")
        for code, name in languages.items():
            table.add_row(name, code, t("langscr.active") if current == code else "")
        table.move_cursor(row=self._codes.index(current))
        table.focus()

    def _choose(self) -> None:
        row = self.query_one(DataTable).cursor_row
        if 0 <= row < len(self._codes):
            code = self._codes[row]
            self.app.set_language("" if code == self.AUTO else code)  # type: ignore[attr-defined]

    @on(DataTable.RowSelected)
    def on_row_selected(self) -> None:
        self._choose()


class Workbench(Screen):
    """The one main screen: the steps on the left, the chosen step on the right."""

    STEPS = ("iso", "profile", "build", "usb", "templates", "settings")

    BINDINGS = [
        Binding("escape", "to_nav", t("main.steps")),
        Binding("q", "app.quit", t("common.quit")),
        Binding("1", "go('iso')",      show=False),
        Binding("2", "go('profile')",  show=False),
        Binding("3", "go('build')",    show=False),
        Binding("4", "go('usb')",      show=False),
        Binding("5", "go('templates')", show=False),
        Binding("6", "go('settings')", show=False),
    ]

    @property
    def _busy(self) -> bool:
        return any(panel._busy for panel in self.query(Panel))

    def _nav_prompt(self, step: str) -> Text:
        app = self.app
        number, label, done = {
            "iso":      ("1", t("main.iso"),      app.selected_iso is not None),      # type: ignore[attr-defined]
            "profile":  ("2", t("main.profile"),  app.selected_profile is not None),  # type: ignore[attr-defined]
            "build":    ("3", t("main.build"),    app.last_output is not None),       # type: ignore[attr-defined]
            "usb":      ("4", t("main.usb"),      False),
            "templates": ("5", t("tpl.title"), False),
            "settings": ("6", t("settings.title"), False),
        }[step]
        width = max(cell_len(t(key)) for key in (
            "main.iso", "main.profile", "main.build", "main.usb", "tpl.title", "settings.title",
        ))
        return Text.assemble((f"{number}  ", "bold"), pad(label, width), ("  ✓", "bold green") if done else "")

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True, icon="")
        with Horizontal(id="bench"):
            options: list = [Option(self._nav_prompt(step), id=step) for step in self.STEPS]
            options.insert(4, None)   # separator line between the work steps and the rest
            yield OptionList(*options, id="nav")
            with ContentSwitcher(initial="iso", id="content"):
                yield IsoPanel(id="iso")
                yield ProfilePanel(id="profile")
                yield BuildPanel(id="build")
                yield UsbPanel(id="usb")
                yield TemplatesPanel(id="templates")
                yield SettingsPanel(id="settings")
        yield Footer()

    def on_mount(self) -> None:
        nav = self.query_one("#nav", OptionList)
        nav.border_title = t("main.steps")
        self.call_after_refresh(self.advance)

    def on_screen_resume(self) -> None:
        self.current_panel().show_panel()
        self.refresh_nav()
        self.app.remember_selection()  # type: ignore[attr-defined]

    def current_panel(self) -> Panel:
        return self.query_one(f"#{self.query_one(ContentSwitcher).current}", Panel)

    def refresh_nav(self) -> None:
        nav = self.query_one("#nav", OptionList)
        for step in self.STEPS:
            nav.replace_option_prompt(step, self._nav_prompt(step))

    def action_go(self, step: str, focus: bool = True) -> None:
        """Show a step on the right; with focus=True also move the cursor into it."""
        current = self.current_panel()
        if current._busy and current.id != step:
            self.notify(t("common.busy"), severity="warning")
            self._highlight(str(current.id))
            return
        self.query_one(ContentSwitcher).current = step
        self._highlight(step)
        panel = self.current_panel()
        panel.show_panel()
        self.refresh_nav()
        if focus:
            panel.focus_panel()

    def _highlight(self, step: str) -> None:
        nav = self.query_one("#nav", OptionList)
        index = nav.get_option_index(step)
        if nav.highlighted != index:
            nav.highlighted = index

    def advance(self) -> None:
        """Go to the first step that still needs an answer."""
        app = self.app
        self.app.remember_selection()  # type: ignore[attr-defined]
        if app.selected_iso is None:          # type: ignore[attr-defined]
            self.action_go("iso")
        elif app.selected_profile is None:    # type: ignore[attr-defined]
            self.action_go("profile")
        else:
            self.action_go("build")

    def action_to_nav(self) -> None:
        self.query_one("#nav", OptionList).focus()

    @on(OptionList.OptionHighlighted, "#nav")
    def on_nav_moved(self, event: OptionList.OptionHighlighted) -> None:
        step = str(event.option.id)
        if step != self.query_one(ContentSwitcher).current:
            self.action_go(step, focus=False)

    @on(OptionList.OptionSelected, "#nav")
    def on_nav_chosen(self, event: OptionList.OptionSelected) -> None:
        self.action_go(str(event.option.id))


# ─── App ─────────────────────────────────────────────────────────────────────

class ISOBuilderApp(App):

    TITLE   = t("main.title")
    # "q" is not a priority binding: while typing in an input field it is just a letter
    ENABLE_COMMAND_PALETTE = False   # everything lives in the menus: one way to each function
    HORIZONTAL_BREAKPOINTS = [(0, "-narrow"), (100, "-wide")]   # classes on the screen, see CSS
    BINDINGS = [
        Binding("q", "quit", t("common.quit"), show=False),
        Binding("ctrl+q", "quit", t("common.quit"), show=False),
    ]

    CSS = """
    Screen { background: $surface; }

    /* One look for every view: a round frame with its title, same padding inside. */
    #nav, Panel, .box {
        height: 1fr;
        border: round $primary;
        border-title-style: bold;
        border-title-color: $text;
        padding: 1 2;
        background: transparent;
    }

    #nav:focus, Panel:focus-within, .box:focus-within {
        border: round $accent;
        border-title-color: $accent;
    }

    #bench   { height: 1fr; }
    #nav     { width: 28; }
    Panel, .box { border-subtitle-align: right; border-subtitle-color: $text-muted; }

    /* Sub-views open over the right-hand column only; the step list stays visible. */
    BaseScreen { background: transparent; }
    BaseScreen > .box { margin-left: 28; background: $surface; }
    #content { width: 1fr; height: 1fr; }

    Label, Static { height: auto; }

    /* Fields: bold label, one blank line above each group. */
    #build-config, #usb-config, #usb-confirm-box { height: auto; }
    /* Forms scroll when the terminal is too small for all fields. */
    #edit-form { height: 1fr; overflow-y: auto; scrollbar-gutter: stable; }
    #edit-form Label, #build-config Label, #usb-config Label,
    #usb-confirm-box Label, .section-label {
        margin-top: 1;
        text-style: bold;
    }
    #edit-form Label:first-child { margin-top: 0; }
    #build-config Static { text-wrap: nowrap; text-overflow: ellipsis; }
    Input, Select { width: 1fr; }
    Input { background: $boost; }
    Input:focus { background: $primary 25%; }

    DataTable { height: 1fr; background: transparent; overflow-x: hidden; }
    #usb-table { height: auto; max-height: 8; }
    #dep-table { height: auto; max-height: 12; }

    OptionList { background: transparent; }
    #settings-list { height: auto; border: none; padding: 0; }

    Rule { margin: 1 0 0 0; color: $primary; }
    Log  { height: 1fr; background: transparent; overflow-x: hidden; margin-top: 1; }

    /* Scrollbars: thin, and without the black track */
    DataTable, Log, OptionList, TextArea, #edit-form {
        scrollbar-size-vertical: 1;
        scrollbar-background: $surface;
        scrollbar-background-hover: $surface;
        scrollbar-background-active: $surface;
        scrollbar-color: $primary;
        scrollbar-corner-color: $surface;
    }
    #profile-table { height: 1fr; }
    #profile-files { height: 2; }
    ProgressBar { height: auto; width: 1fr; margin-top: 1; display: none; }
    ProgressBar.running { display: block; }
    ProgressBar Bar { width: 1fr; }

    #editor { height: 1fr; border: none; padding: 0; }
    #editor-status { height: 1; text-wrap: nowrap; text-overflow: ellipsis; }

    #usb-warning { color: $error; text-style: bold; }
    #dep-summary { margin-top: 1; }
    .hint { margin-top: 1; color: $text-muted; }

    ConfirmModal, NameModal, EditorHelp { align: center middle; }
    #help-box {
        width: 76;
        max-width: 100%;
        height: auto;
        max-height: 100%;
        border: round $primary;
        padding: 1 2;
        background: $surface;
        scrollbar-size-vertical: 1;
    }
    #name-box {
        width: 64;
        height: auto;
        border: round $primary;
        padding: 1 2;
        background: $surface;
    }
    #name-msg  { width: 100%; margin-bottom: 1; }
    #name-keys { width: 100%; text-align: center; text-style: bold; margin-top: 1; }
    #tpl-table { height: 1fr; }
    #tpl-users { height: auto; max-height: 5; text-wrap: nowrap; text-overflow: ellipsis; }
    #confirm-box {
        width: 64;
        height: auto;
        border: round $error;
        padding: 1 2;
        background: $surface;
    }
    #confirm-msg  { width: 100%; text-align: center; margin-bottom: 1; }
    #confirm-keys { width: 100%; text-align: center; text-style: bold; }

    #usb-confirm-box Label, #usb-status { width: 1fr; }

    /* Extra room between the keys only where the terminal is wide enough for all of them */
    .-wide FooterKey { margin-right: 1; }
    .-narrow FooterKey .footer-key--key { padding: 0 1 0 0; }
    """

    RESTART = "restart"

    def __init__(self) -> None:
        super().__init__()
        self.selected_iso:     Optional[ISOSource] = None
        self.selected_profile: Optional[Profile]   = None
        self.iso_sources:      list[ISOSource]     = []
        self.last_output:      Optional[Path]      = None   # ISO built in this session

    def on_mount(self) -> None:
        for name in (SETTINGS.theme, DEFAULT_THEME):
            if name in self.available_themes:
                self.theme = name
                break
        self.push_screen(Workbench())
        try:
            self.iso_sources = load_iso_sources()
        except ConfigError as exc:
            self.notify(str(exc), title=t("ui.iso_yaml_broken"), severity="error", timeout=15)

        # Restore the selection of the previous session
        self.selected_iso = next((s for s in self.iso_sources if s.id == SETTINGS.last_iso), None)
        self.sync_sources(self.iso_sources)
        self.selected_profile = next((p for p in load_profiles() if p.id == SETTINGS.last_profile), None)

        if missing_dependencies():
            self.push_screen(DependencyScreen())
        if SETTINGS.setup_step < SETUP_DONE:
            self.push_screen(LanguageScreen())   # first start: ask for the language once

    _leaving = False

    def first_start_done(self) -> None:
        """The language question was answered or skipped; do not ask again."""
        if SETTINGS.setup_step < SETUP_DONE and not self._leaving:
            SETTINGS.setup_step = SETUP_DONE
            try:
                save_settings(SETTINGS)
            except OSError:
                pass

    def sync_sources(self, sources: list[ISOSource]) -> None:
        """Take over a freshly loaded source list; keep the selection pointing at
        current data, and pick the ISO automatically if only one is on disk."""
        self.iso_sources = sources
        if self.selected_iso:
            self.selected_iso = next((src for src in sources if src.id == self.selected_iso.id), None)
        if self.selected_iso is None:
            loaded = [src for src in sources if src.is_available()]
            if len(loaded) == 1:
                self.selected_iso = loaded[0]

    # ── settings ──────────────────────────────────────────────────────────────

    def store_settings(self) -> bool:
        """Persist SETTINGS; on failure tell the user and return False."""
        try:
            save_settings(SETTINGS)
            return True
        except OSError as exc:
            self.notify(t("settings.save_failed", error=exc), severity="error", timeout=10)
            return False

    def remember_selection(self) -> None:
        iso_id  = self.selected_iso.id if self.selected_iso else None
        prof_id = self.selected_profile.id if self.selected_profile else None
        if (iso_id, prof_id) != (SETTINGS.last_iso, SETTINGS.last_profile):
            SETTINGS.last_iso, SETTINGS.last_profile = iso_id, prof_id
            try:
                save_settings(SETTINGS)
            except OSError:
                pass  # convenience only

    def is_busy(self) -> bool:
        return any(getattr(screen, "_busy", False) for screen in self.screen_stack)

    def restart(self) -> None:
        """Leave the UI; main() starts the program again (new language)."""
        self._leaving = True
        self.remember_selection()
        self.exit(self.RESTART)

    def set_language(self, code: str) -> None:
        if self.is_busy():
            self.notify(t("common.busy"), severity="warning")
            return
        SETTINGS.language = code   # "" = follow the system language
        SETTINGS.setup_step = SETUP_DONE   # also holds across the restart
        if not self.store_settings():
            return
        if SETTINGS.effective_language() != t.code:
            self.restart()
            return
        self.notify(t("common.saved"))
        if isinstance(self.screen, LanguageScreen):
            self.pop_screen()

    async def action_quit(self) -> None:
        if self.is_busy():
            self.notify(t("common.busy"), severity="warning")
            return
        self._leaving = True
        self.remember_selection()
        SETTINGS.theme = self.theme
        try:
            save_settings(SETTINGS)
        except OSError:
            pass
        self.exit()


# ─── CLI ─────────────────────────────────────────────────────────────────────

def _warn(msg: str) -> None:
    print(t("cli.warning", msg=msg), file=sys.stderr)


def cli_list() -> None:
    sources  = load_iso_sources()
    profiles = load_profiles(_warn)

    print(t("cli.list_isos"))
    for s in sources:
        state = t(_availability_key(s)[0]).lstrip("✓✗ ")
        print(f"  {s.id:>5}  {s.arch:<9}  {s.name}  [{state}]")
    if not sources:
        print("  " + t("common.none"))

    print("\n" + t("cli.list_profiles"))
    for p in profiles:
        note = "  " + t("cli.error_tag", problems="; ".join(p.problems())) if p.problems() else ""
        print(f"  {p.id:>5}  {p.description}{note}")
    if not profiles:
        print("  " + t("common.none"))

    print("\n" + t("cli.example", prog=Path(sys.argv[0]).name))


def cli_devices() -> None:
    devices = list_block_devices()
    print(t("cli.devices_title"))
    if not devices:
        print("  " + t("cli.no_devices"))
    for d in devices:
        status = d.status_text() if d.kind == "optical" else (
            ", ".join(mp for _, mp in device_mounts(d.name)) or "—"
        )
        size = f"{d.size_gb:.1f} GB" if d.size_bytes else "—"
        print(f"  {d.path:<12} {t(f'usb.kind_{d.kind}'):<7} {size:>9}  {status}  {d.model}")


def cli_write(image: Path, device_path: str, force: bool) -> None:
    """Write an image to a USB stick or burn it, after the same checks as in the interface."""
    device = find_block_device(device_path)
    if device is None:
        raise ConfigError(t("cli.device_unknown", device=device_path))
    blocker = write_blocker(image, device)
    if blocker:
        raise ConfigError(blocker)
    if not force:
        if not sys.stdin.isatty():
            raise ConfigError(t("cli.write_force", device=device.path))
        print(t(
            "usb.confirm_write", iso=image.name, size=fmt_size(image.stat().st_size),
            device=device.path, model=device.model,
            device_size=device.status_text() if device.kind == "optical" else f"{device.size_gb:.1f} GB",
        ))
        try:
            answer = input(t("cli.write_confirm") + " ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            answer = ""
        if answer[:1] not in t("cli.yes_keys"):
            raise ConfigError(t("cli.not_written"))
    shown = -10

    def progress(pct: int) -> None:
        nonlocal shown
        if pct >= shown + 10:
            shown = pct - pct % 10
            print(f"  {shown}%", flush=True)

    write_image(image, device, print, progress)


def cli_build(args: argparse.Namespace) -> Path:
    sources  = load_iso_sources()
    profiles = load_profiles(_warn)

    iso = next((s for s in sources if s.id == args.iso), None)
    if not iso:
        raise ConfigError(t("cli.iso_not_found", id=args.iso))

    matching = [p for p in profiles if p.id == args.profile]
    if not matching:
        raise ConfigError(t("cli.profile_not_found", id=args.profile))
    if len(matching) > 1:
        files = ", ".join(p.source_file.name for p in matching if p.source_file)
        raise ConfigError(t("cli.profile_dup", id=args.profile, files=files))
    profile = matching[0]

    output = user_path(args.output) if args.output else default_output_path(iso, profile)
    rows = [
        (t("main.iso") + ":", iso.name),
        (t("main.profile") + ":", profile.description),
        (t("cli.method"), args.method if profile.installer == "preseed" else t(f"method.{profile.installer}")),
        (t("cli.output"), str(output)),
    ]
    width = max(len(label) for label, _ in rows)
    for label, value in rows:
        print(f"{label:<{width}} {value}")
    print("─" * 60)

    # Never replace an existing image silently: ask, or demand --force in scripts
    if output.is_file() and not args.force:
        if not sys.stdin.isatty():
            raise ConfigError(t("cli.exists_force", path=output))
        try:
            answer = input(t("cli.overwrite", path=output) + " ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            answer = ""
        if answer[:1] not in t("cli.yes_keys"):
            raise ConfigError(t("cli.not_overwritten"))

    BuildEngine(
        iso=iso, profile=profile, output=output,
        method=args.method, log=print,
    ).run()
    return output


def run_tui() -> None:
    result = ISOBuilderApp().run()
    if result == ISOBuilderApp.RESTART:
        # Texts are bound when the classes are defined, so a language change
        # needs a fresh process. Drop a one-off --lang override on the way.
        argv, skip = [], False
        for arg in sys.argv:
            if skip:
                skip = False
            elif arg == "--lang":
                skip = True
            elif not arg.startswith("--lang="):
                argv.append(arg)
        os.execv(sys.executable, [sys.executable, *argv])


def main() -> None:
    parser = argparse.ArgumentParser(description=t("cli.description"), add_help=False)
    parser.add_argument("-h", "--help", action="help", help=t("cli.help_help"))
    parser.add_argument(
        "-V", "--version", action="version",
        version=f"{t('main.title')} {VERSION}", help=t("cli.help_version"),
    )
    parser.add_argument("-l", "--list", action="store_true", help=t("cli.help_list"))
    parser.add_argument("-i", "--iso",     type=int, metavar="ID", help=t("cli.help_iso"))
    parser.add_argument("-p", "--profile", type=int, metavar="ID", help=t("cli.help_profile"))
    parser.add_argument("-o", "--output", metavar=t("cli.metavar_path"), help=t("cli.help_output"))
    parser.add_argument("-m", "--method", choices=BUILD_METHODS, default=None, help=t("cli.help_method"))
    parser.add_argument("-f", "--force", action="store_true", help=t("cli.help_force"))
    parser.add_argument("-d", "--devices", action="store_true", help=t("cli.help_devices"))
    parser.add_argument("-w", "--write", metavar=t("cli.metavar_device"), help=t("cli.help_write"))
    parser.add_argument(
        "-L", "--lang", metavar="CODE",
        help=t("cli.help_lang", codes=", ".join(available_languages())),
    )
    args = parser.parse_args()

    if args.lang and args.lang.strip().lower().replace("-", "_") not in available_languages():
        parser.error(t("cli.bad_lang", code=args.lang, codes=", ".join(available_languages())))

    # "--write DEVICE --output FILE" alone writes an existing image
    write_only = args.write is not None and args.iso is None and args.profile is None
    wants_build = not write_only and any(
        v is not None for v in (args.iso, args.profile, args.output, args.method)
    )
    if wants_build and (args.iso is None or args.profile is None):
        parser.error(t("cli.need_both"))
    if write_only and not args.output:
        parser.error(t("cli.write_needs_image"))
    if args.method is None:
        args.method = SETTINGS.method

    if not (args.list or args.devices or wants_build or write_only):
        run_tui()
        return

    try:
        if args.list:
            cli_list()
        if args.devices:
            cli_devices()
        image = user_path(args.output) if write_only else None
        if wants_build:
            image = cli_build(args)
        if args.write and image is not None:
            cli_write(image, args.write, args.force)
    except KeyboardInterrupt:
        print("\n" + t("cli.aborted"), file=sys.stderr)
        sys.exit(130)
    except (ConfigError, RuntimeError, OSError) as exc:
        print("\n" + t("cli.error", error=exc), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
