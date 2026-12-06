#!/usr/bin/env python3
"""
Piper Reader

A small desktop app that reads text out loud with the Piper
en_GB-cori-medium voice. Type or paste text (plain or Markdown) in the
Edit view, then switch to the Read view, where every word can be clicked
to start reading from it. The sentence and word being spoken are
highlighted as it goes.

Works on Windows, Linux (Fedora and others) and WSL. See README.md.
"""

from __future__ import annotations

import base64
import bisect
import ctypes
import ctypes.util
import getpass
import json
import logging
import re
import sys
import threading
import time
import urllib.request
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from PySide6.QtCore import QByteArray, QEvent, QObject, QPointF, QStandardPaths, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QGuiApplication,
    QIcon,
    QKeySequence,
    QPalette,
    QPixmap,
    QShortcut,
    QTextBlockFormat,
    QTextCharFormat,
    QTextCursor,
)
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QKeySequenceEdit,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressDialog,
    QPushButton,
    QSlider,
    QSpinBox,
    QStackedWidget,
    QStyle,
    QTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

sys.path.insert(0, str(Path(__file__).resolve().parent))
from global_keys import DESKTOP_ID, GlobalKeys, needs_modifier  # noqa: E402

APP_NAME = "Piper Reader"
APP_ID = "PiperReader"
APP_VERSION = "1.1.0"
VOICE_NAME = "en_GB-cori-medium"
VOICE_URL = "https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_GB/cori/medium/"

LINE_GAP_SEC = 0.25        # short pause after each line (at 1.00x speed)
PREFETCH = 2               # lines rendered ahead of the one playing
CACHE_MAX = 40             # rendered lines kept in memory (makes rewinding instant)
MAX_SENTENCE = 320         # longer sentences get split at a comma or a space
REWIND_RESTART_SEC = 1.5   # Rewind restarts the line when you're past this point
DEBOUNCE_SEC = 0.08        # the same action arriving twice this fast (two key paths) runs once

# action id: (label, default key, global by default)
ACTIONS = {
    "play_pause": ("Play / Pause", "F8", True),
    "rewind_line": ("Rewind line", "F7", True),
    "next_line": ("Next line", "F9", True),
    "stop": ("Stop", "Esc", False),
}

# Commands another copy of the app (or a desktop shortcut) can send to the running one.
CLI_COMMANDS = {
    "--play-pause": "play_pause",
    "--rewind": "rewind_line",
    "--next": "next_line",
    "--stop": "stop",
    "--show": "show",
    "--quit": "quit",
}
REMOTE_COMMANDS = set(CLI_COMMANDS.values()) | {"play", "pause"}

HIGHLIGHT_MODES = ["Line + word", "Line", "Word", "Off"]
STEP_MODES = ["Sentence", "Line"]

# None means "use whatever the OS gives Qt"
THEMES = {
    "System": None,
    "Light": {
        "window": "#f2f2f2", "base": "#ffffff", "alt": "#f6f6f6", "text": "#1d1d1f",
        "button": "#e6e6e6", "accent": "#2f6fdf", "disabled": "#9a9a9a",
    },
    "Dark": {
        "window": "#1f2023", "base": "#16171a", "alt": "#25272b", "text": "#e4e4e6",
        "button": "#2c2e33", "accent": "#5b9bf8", "disabled": "#76787d",
    },
    "Midnight": {
        "window": "#131a2b", "base": "#0d1322", "alt": "#172038", "text": "#d9e1f2",
        "button": "#1c2640", "accent": "#7aa2f7", "disabled": "#67728f",
    },
    "Sepia": {
        "window": "#ece0c8", "base": "#f7efdc", "alt": "#efe4cd", "text": "#3a2e21",
        "button": "#e1d1b2", "accent": "#9a5a24", "disabled": "#9a8a70",
    },
}

DEFAULT_SETTINGS = {
    "theme": "Dark",
    "highlight_color": "#ffd54f",
    "highlight_mode": "Line + word",
    "font_size": 14,
    "step_mode": "Sentence",
    "speed": 100,     # percent
    "pitch": 0,       # half semitones
    "volume": 100,    # percent
    "keybinds": {action: key for action, (_label, key, _g) in ACTIONS.items()},
    "global_keys": {action: g for action, (_label, _key, g) in ACTIONS.items()},
    "media_keys": True,
    "view": "edit",
    "markdown": False,
    "model_path": "",
    "geometry": "",
}


# --------------------------------------------------------------------------
# Splitting text into lines/sentences and words
# --------------------------------------------------------------------------

ABBREVIATIONS = {"mr", "mrs", "ms", "dr", "prof", "sr", "jr", "st", "mt", "vs",
                 "e.g", "i.e", "fig", "approx", "dept"}
SENTENCE_END = re.compile(r"[.!?…]+[\"'”’»)\]]*(?=\s|$)")
WORD_RE = re.compile(r"[\w'’]+(?:[.,\-][\w'’]+)*")
ASTRAL_RE = re.compile("[\U00010000-\U0010FFFF]")
OBJECT_CHAR = "￼"     # where an image sits in a rendered document


@dataclass
class Segment:
    start: int          # index into the full text
    end: int
    text: str
    words: list = field(default_factory=list)   # [(start, end)] relative to segment start


def _make_segment(text: str, start: int, end: int):
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    if start >= end:
        return None
    chunk = text[start:end]
    if not any(ch.isalnum() for ch in chunk):   # skip lines like "***" or "-----"
        return None
    words = [(m.start(), m.end()) for m in WORD_RE.finditer(chunk)]
    return Segment(start, end, chunk, words)


def _sentence_spans(line: str, offset: int):
    spans = []
    begin = 0
    for m in SENTENCE_END.finditer(line):
        if m.group().rstrip("\"'”’»)]") == ".":
            before = line[begin:m.start()].split()
            token = before[-1] if before else ""
            # "Dr. Smith", "e.g. this", "J. R. R. Tolkien" are not sentence ends
            if token.lower() in ABBREVIATIONS or (len(token) == 1 and token.isupper()):
                continue
        spans.append((offset + begin, offset + m.end()))
        begin = m.end()
    if begin < len(line):
        spans.append((offset + begin, offset + len(line)))
    return spans


def _split_long(text: str, start: int, end: int, limit: int = MAX_SENTENCE):
    pieces = []
    while end - start > limit:
        window = text[start:start + limit]
        cut = max(window.rfind(", "), window.rfind("; "), window.rfind(": "), window.rfind(" - "))
        if cut < limit // 4:
            cut = window.rfind(" ")
        cut = limit if cut <= 0 else cut + 1
        pieces.append((start, start + cut))
        start += cut
    pieces.append((start, end))
    return pieces


def segment_text(text: str, mode: str = "Sentence"):
    """Split text into the pieces that get read (and skipped) one at a time."""
    segments = []
    pos = 0
    for line in text.split("\n"):
        line_start = pos
        pos += len(line) + 1
        if not line.strip():
            continue
        if mode == "Line":
            spans = [(line_start, line_start + len(line))]
        else:
            spans = []
            for s, e in _sentence_spans(line, line_start):
                spans.extend(_split_long(text, s, e))
        for s, e in spans:
            seg = _make_segment(text, s, e)
            if seg is not None:
                segments.append(seg)
    return segments


class TextMap:
    """Python string index <-> Qt document position (Qt counts emoji and other astral characters as two)."""

    def __init__(self, text: str):
        self._astral = [m.start() for m in ASTRAL_RE.finditer(text)]
        self._q = [a + n for n, a in enumerate(self._astral)]

    def to_q(self, index: int) -> int:
        return index + bisect.bisect_left(self._astral, index)

    def to_py(self, qpos: int) -> int:
        return qpos - bisect.bisect_left(self._q, qpos)


def _is_word_char(ch: str) -> bool:
    return ch.isalnum() or ch in "_'’"


def _find_word(text: str, word: str, start: int, end=None) -> int:
    i = text.find(word, start, end)
    while i >= 0:
        before = text[i - 1] if i > 0 else " "
        after = text[i + len(word)] if i + len(word) < len(text) else " "
        if not _is_word_char(before) and not _is_word_char(after):
            return i
        i = text.find(word, i + 1, end)
    return -1


class SourceMap:
    """Maps positions between the Edit text and the text shown in the Read view.

    For plain text the two are the same. For Markdown the shown text has the
    syntax stripped, so words are matched up in order."""

    WINDOW = 4000

    def __init__(self, source: str, shown: str, markdown: bool):
        self.identity = not markdown
        self.src_len, self.shown_len = len(source), len(shown)
        self.shown_starts, self.src_starts, self.lengths = [], [], []
        if self.identity:
            return
        pos, misses = 0, 0
        for m in WORD_RE.finditer(shown):
            word = m.group()
            i = _find_word(source, word, pos, pos + self.WINDOW + len(word))
            if i < 0 and misses >= 8:      # a long stretch that isn't shown (an HTML comment, say)
                i = _find_word(source, word, pos)
            if i < 0:
                misses += 1
                continue
            misses = 0
            self.shown_starts.append(m.start())
            self.src_starts.append(i)
            self.lengths.append(len(word))
            pos = i + len(word)

    def to_shown(self, s: int) -> int:
        if self.identity:
            return min(s, self.shown_len)
        i = bisect.bisect_right(self.src_starts, s) - 1
        if i >= 0 and s < self.src_starts[i] + self.lengths[i]:
            return self.shown_starts[i] + (s - self.src_starts[i])
        if i + 1 < len(self.shown_starts):
            return self.shown_starts[i + 1]
        return self.shown_len

    def to_source(self, r: int) -> int:
        if self.identity:
            return min(r, self.src_len)
        i = bisect.bisect_right(self.shown_starts, r) - 1
        if i < 0:
            return self.src_starts[0] if self.src_starts and r >= self.shown_starts[0] else 0
        return self.src_starts[i] + min(r - self.shown_starts[i], self.lengths[i])


# --------------------------------------------------------------------------
# Word timing
# --------------------------------------------------------------------------

PUNCTUATION = set(",.;:!?¡¿—–-…\"'«»“”„()[]")
MARKERS = {"^", "$", "_"}


def count_word_groups(sentences) -> int:
    """Count spoken word groups in Piper phoneme output (words are split by ' ')."""
    count = 0
    for phonemes in sentences:
        in_group = False
        for ph in phonemes:
            if ph == " ":
                in_group = False
            elif ph in PUNCTUATION or ph in MARKERS:
                continue
            elif not in_group:
                in_group = True
                count += 1
    return count


def groups_from_alignments(chunk_alignments, chunk_offsets):
    """Turn Piper phoneme alignments into [start, end] sample spans per word group."""
    groups = []
    for alignments, pos in zip(chunk_alignments, chunk_offsets):
        current = None
        for al in alignments:
            start, pos = pos, pos + int(al.num_samples)
            ph = al.phoneme
            if ph == " ":
                current = None
            elif ph in MARKERS:
                continue
            elif ph in PUNCTUATION:
                if current is not None:
                    current[1] = pos
            elif current is None:
                current = [start, pos]
                groups.append(current)
            else:
                current[1] = pos
    return groups


def word_starts_from_groups(groups, counts):
    starts = []
    g = 0
    for c in counts:
        if c > 0:
            starts.append(groups[g][0])
            g += c
        else:
            starts.append(groups[g - 1][1] if g > 0 else groups[0][0])
    return starts


def proportional_word_starts(audio: np.ndarray, words):
    """Fallback: spread words over the spoken part of the audio by their length."""
    if not words:
        return []
    n = audio.size
    if n == 0:
        return [0] * len(words)
    env = np.abs(audio)
    loud = np.nonzero(env > max(1e-4, float(env.max()) * 0.05))[0]
    a, b = (int(loud[0]), int(loud[-1])) if loud.size else (0, n)
    weights = np.array([len(w) + 1 for w in words], dtype=np.float64)
    fractions = np.concatenate([[0.0], np.cumsum(weights)[:-1]]) / weights.sum()
    return [int(a + f * (b - a)) for f in fractions]


def resample(x: np.ndarray, ratio: float) -> np.ndarray:
    """Linear resample. ratio = output length / input length."""
    if x.size == 0 or abs(ratio - 1.0) < 1e-6:
        return x.astype(np.float32, copy=False)
    n_out = max(1, int(round(x.size * ratio)))
    t = np.arange(n_out, dtype=np.float64) / ratio
    return np.interp(t, np.arange(x.size, dtype=np.float64), x).astype(np.float32)


@dataclass
class LineAudio:
    samples: np.ndarray     # float32 mono at the output sample rate
    word_starts: list       # sample index where each word of the segment starts
    exact_timing: bool


# --------------------------------------------------------------------------
# Piper synthesis on a background thread
# --------------------------------------------------------------------------

class SynthWorker(QObject):
    voice_ready = Signal(str, bool)   # model path, exact word timing available
    voice_failed = Signal(str)
    line_ready = Signal()
    line_failed = Signal(str)

    def __init__(self):
        super().__init__()
        self._cond = threading.Condition()
        self._wanted = []                     # [(key, Segment, params)] in priority order
        self._cache: OrderedDict = OrderedDict()
        self._pending_load = None
        self._running = True
        self._voice = None
        self._aligned = False
        self._group_cache = {}
        self.sample_rate = 22050
        self.base_length_scale = 1.0
        self._thread = threading.Thread(target=self._run, name="piper-synth", daemon=True)
        self._thread.start()

    @property
    def ready(self) -> bool:
        return self._voice is not None

    def load_voice(self, path):
        with self._cond:
            self._pending_load = str(path)
            self._cond.notify()

    def set_wanted(self, items):
        with self._cond:
            self._wanted = list(items)
            self._cond.notify()

    def get(self, key):
        with self._cond:
            item = self._cache.get(key)
            if item is not None:
                self._cache.move_to_end(key)
            return item

    def shutdown(self):
        with self._cond:
            self._running = False
            self._cond.notify()

    # -- thread side --

    def _next_job(self):
        if self._voice is None:
            return None
        for item in self._wanted:
            if item[0] not in self._cache:
                return item
        return None

    def _run(self):
        while True:
            with self._cond:
                while self._running and self._pending_load is None and self._next_job() is None:
                    self._cond.wait()
                if not self._running:
                    return
                path, self._pending_load = self._pending_load, None
                job = None if path else self._next_job()
            if path:
                self._load(path)
                continue
            key, seg, params = job
            try:
                audio = self._render(seg, params)
            except Exception as exc:
                logging.exception("Synthesis failed")
                silence = np.zeros(int(params["out_sr"] * 0.3), np.float32)
                audio = LineAudio(silence, [0] * len(seg.words), False)
                self.line_failed.emit(f"Could not read a line: {exc}")
            with self._cond:
                self._cache[key] = audio
                self._trim_cache()
            self.line_ready.emit()

    def _trim_cache(self):
        if len(self._cache) <= CACHE_MAX:
            return
        wanted = {item[0] for item in self._wanted}
        for k in list(self._cache):
            if len(self._cache) <= CACHE_MAX:
                break
            if k not in wanted:
                del self._cache[k]

    def _load(self, path):
        try:
            from piper import PiperVoice
        except Exception as exc:
            self.voice_failed.emit(f"Piper is not installed ({exc}).\n\nRun: pip install -r requirements.txt")
            return
        try:
            try:
                import onnx  # noqa: F401  (lets Piper report exact word timing)
                want_align = True
            except ImportError:
                want_align = False
            try:
                voice = PiperVoice.load(path, include_alignments=want_align)
            except TypeError:   # older piper-tts without alignment support
                voice, want_align = PiperVoice.load(path), False
            aligned = want_align and len(voice.session.get_outputs()) > 1
            self._synthesize(voice, "Ready.", None, aligned)   # warm-up run
        except Exception as exc:
            logging.exception("Voice load failed")
            self.voice_failed.emit(f"Could not load the voice:\n{path}\n\n{exc}")
            return
        with self._cond:
            self._voice = voice
            self._aligned = aligned
            self._cache.clear()
            self._group_cache.clear()
            self.sample_rate = int(voice.config.sample_rate)
            self.base_length_scale = float(getattr(voice.config, "length_scale", 1.0) or 1.0)
        self.voice_ready.emit(path, aligned)

    @staticmethod
    def _synthesize(voice, text, length_scale, aligned):
        from piper import SynthesisConfig

        cfg = SynthesisConfig(length_scale=length_scale)
        if aligned:
            return list(voice.synthesize(text, syn_config=cfg, include_alignments=True))
        return list(voice.synthesize(text, syn_config=cfg))

    def _groups_in_word(self, voice, word):
        n = self._group_cache.get(word)
        if n is None:
            n = count_word_groups(voice.phonemize(word))
            self._group_cache[word] = n
        return n

    def _render(self, seg: Segment, params) -> LineAudio:
        voice, aligned = self._voice, self._aligned
        chunks = self._synthesize(voice, seg.text, params["length_scale"], aligned)

        parts, offsets, aligns = [], [], []
        total = 0
        for ch in chunks:
            a = np.asarray(ch.audio_float_array, dtype=np.float32).reshape(-1)
            offsets.append(total)
            parts.append(a)
            aligns.append(getattr(ch, "phoneme_alignments", None))
            total += a.size
        raw = np.concatenate(parts) if parts else np.zeros(0, np.float32)

        words = [seg.text[s:e] for s, e in seg.words]
        starts, exact = None, False
        if words and raw.size and aligns and all(aligns):
            groups = groups_from_alignments(aligns, offsets)
            counts = [self._groups_in_word(voice, w) for w in words]
            if groups and sum(counts) == len(groups):
                starts, exact = word_starts_from_groups(groups, counts), True
        if starts is None:
            starts = proportional_word_starts(raw, words)

        # Pitch: resample, which also changes length. The length_scale given to
        # Piper already includes the pitch factor, so the speed comes out right.
        ratio = params["out_sr"] / (self.sample_rate * params["pitch"])
        out = resample(raw, ratio)
        gap = np.zeros(int(params["out_sr"] * LINE_GAP_SEC / params["speed"]), np.float32)
        out = np.concatenate([out, gap])
        return LineAudio(out, [int(s * ratio) for s in starts], exact)


# --------------------------------------------------------------------------
# Audio output
# --------------------------------------------------------------------------

class _PaSampleSpec(ctypes.Structure):
    _fields_ = [("format", ctypes.c_int), ("rate", ctypes.c_uint32), ("channels", ctypes.c_uint8)]


class _PaBufferAttr(ctypes.Structure):
    _fields_ = [("maxlength", ctypes.c_uint32), ("tlength", ctypes.c_uint32), ("prebuf", ctypes.c_uint32),
                ("minreq", ctypes.c_uint32), ("fragsize", ctypes.c_uint32)]


_PULSE = None


def _pulse_lib():
    """libpulse-simple, which talks to PulseAudio or PipeWire (Fedora) and to WSLg's sound server."""
    global _PULSE
    if _PULSE is None:
        try:
            lib = ctypes.CDLL("libpulse-simple.so.0")
        except OSError:
            name = ctypes.util.find_library("pulse-simple")
            if not name:
                raise OSError("libpulse-simple is not installed")
            lib = ctypes.CDLL(name)
        vp, ip = ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)
        lib.pa_simple_new.restype = vp
        lib.pa_simple_new.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p,
                                      ctypes.c_char_p, ctypes.POINTER(_PaSampleSpec), vp,
                                      ctypes.POINTER(_PaBufferAttr), ip]
        lib.pa_simple_write.argtypes = [vp, vp, ctypes.c_size_t, ip]
        lib.pa_simple_write.restype = ctypes.c_int
        lib.pa_simple_get_latency.argtypes = [vp, ip]
        lib.pa_simple_get_latency.restype = ctypes.c_uint64
        lib.pa_simple_flush.argtypes = [vp, ip]
        lib.pa_simple_flush.restype = ctypes.c_int
        lib.pa_simple_free.argtypes = [vp]
        lib.pa_simple_free.restype = None
        lib.strerror = lambda code: f"error {code}"
        try:
            core = ctypes.CDLL("libpulse.so.0")
            core.pa_strerror.restype = ctypes.c_char_p
            core.pa_strerror.argtypes = [ctypes.c_int]
            lib.strerror = lambda code: (core.pa_strerror(code) or b"").decode(errors="replace")
        except OSError:
            pass
        _PULSE = lib
    return _PULSE


class _PulseOut:
    """Blocking writes to the sound server from a thread. Linux only."""

    name = "PulseAudio"
    BLOCK_SEC = 0.03
    BUFFER_SEC = 0.12

    def __init__(self, rate: int, fill):
        lib = _pulse_lib()
        self._lib, self._fill = lib, fill
        spec = _PaSampleSpec(5, rate, 1)    # 5 = PA_SAMPLE_FLOAT32LE
        none = 0xFFFFFFFF
        attr = _PaBufferAttr(none, int(rate * self.BUFFER_SEC) * 4, none, none, none)
        err = ctypes.c_int(0)
        handle = lib.pa_simple_new(None, APP_NAME.encode(), 1, None, b"Speech",   # 1 = PA_STREAM_PLAYBACK
                                   ctypes.byref(spec), None, ctypes.byref(attr), ctypes.byref(err))
        if not handle:
            raise OSError(f"can't connect to the sound server ({lib.strerror(err.value)})")
        self._h = handle
        self.rate = rate
        self.latency = self.BUFFER_SEC
        self._running = True
        self._thread = threading.Thread(target=self._run, name="audio-out", daemon=True)
        self._thread.start()

    def _run(self):
        lib, h = self._lib, self._h
        block = np.zeros(max(256, int(self.rate * self.BLOCK_SEC)), np.float32)
        err = ctypes.c_int(0)
        while self._running:
            if self._fill(block):
                lib.pa_simple_flush(h, ctypes.byref(err))
            if lib.pa_simple_write(h, block.ctypes.data, block.nbytes, ctypes.byref(err)) < 0:
                logging.warning("Audio write failed: %s", lib.strerror(err.value))
                break
            lat = lib.pa_simple_get_latency(h, ctypes.byref(err))
            if lat != 0xFFFFFFFFFFFFFFFF:
                self.latency = lat / 1e6

    def close(self):
        self._running = False
        self._thread.join(1.0)
        if not self._thread.is_alive():
            self._lib.pa_simple_free(self._h)


class _SoundDeviceOut:
    """PortAudio through the sounddevice package. Used on Windows (and on Linux as a fallback)."""

    name = "PortAudio"

    def __init__(self, rate: int, fill):
        try:
            import sounddevice as sd
        except Exception as exc:   # OSError when the PortAudio library is missing
            raise OSError(f"sounddevice isn't usable ({exc})") from None
        self._fill = fill
        rates = [rate]
        errors = []
        try:
            device_rate = int(sd.query_devices(kind="output")["default_samplerate"])
            if device_rate not in rates:
                rates.append(device_rate)
        except Exception as exc:
            errors.append(str(exc))
        for r in rates:
            try:
                stream = sd.OutputStream(samplerate=r, channels=1, dtype="float32",
                                         latency=0.1, callback=self._callback)
                stream.start()
            except Exception as exc:
                errors.append(f"{r} Hz: {exc}")
                continue
            self.stream, self.rate = stream, r
            return
        raise OSError("; ".join(errors) or "no output device")

    def _callback(self, outdata, frames, time_info, status):
        self._fill(outdata[:, 0])

    @property
    def latency(self) -> float:
        try:
            return float(self.stream.latency)
        except Exception:
            return 0.0

    def close(self):
        try:
            self.stream.abort()
            self.stream.close()
        except Exception:
            pass


class AudioOut:
    """Plays one line's samples at a time and keeps track of what has been heard."""

    def __init__(self):
        self._lock = threading.Lock()
        self._buf = None
        self._pos = 0          # next sample handed to the device
        self._floor = 0        # what's heard can't be before this (after a seek or load)
        self._flush = False    # drop what the device has buffered before the next block
        self.finished = False
        self.paused = False
        self.volume = 1.0
        self.samplerate = None
        self._out = None

    def open(self, preferred_rate: int):
        if self._out is not None:
            return
        kinds = [_PulseOut, _SoundDeviceOut] if sys.platform.startswith("linux") else [_SoundDeviceOut]
        errors = []
        for kind in kinds:
            try:
                out = kind(int(preferred_rate), self._fill)
            except Exception as exc:
                errors.append(f"{kind.name}: {exc}")
                continue
            self._out, self.samplerate = out, out.rate
            return
        hint = ""
        if sys.platform.startswith("linux"):
            hint = ("\n\nPiper Reader plays sound through PulseAudio or PipeWire.\n"
                    "Fedora: sudo dnf install pulseaudio-libs\n"
                    "Ubuntu/Debian: sudo apt install libpulse0")
        raise RuntimeError("Could not open the audio output.\n\n" + "\n".join(errors) + hint)

    def close(self):
        out, self._out = self._out, None
        if out is not None:
            out.close()
        self.clear()

    def load(self, samples: np.ndarray, start: int = 0, flush: bool = False):
        with self._lock:
            self._buf, self._pos, self._floor = samples, max(0, start), max(0, start)
            self.finished = False
            self._flush |= flush

    def clear(self, flush: bool = False):
        with self._lock:
            self._buf, self._pos, self._floor, self.finished = None, 0, 0, False
            self._flush |= flush

    def seek(self, pos: int, flush: bool = True):
        with self._lock:
            self._pos = self._floor = max(0, pos)
            self.finished = False
            self._flush |= flush

    def set_paused(self, paused: bool):
        with self._lock:
            if paused and not self.paused and self._buf is not None:
                # Back up to what has actually been heard, so nothing gets skipped on resume.
                self._pos = self._floor = self._heard()
                self.finished = self._pos >= len(self._buf)
                self._flush = True
            self.paused = paused

    def audible_position(self) -> int:
        with self._lock:
            return self._heard()

    def _heard(self) -> int:
        out = self._out
        latency = int(out.latency * (self.samplerate or 0)) if out is not None else 0
        return max(self._floor, self._pos - latency)

    def _fill(self, out: np.ndarray) -> bool:
        """Called from the audio thread. Returns True if the device buffer should be dropped first."""
        with self._lock:
            flush, self._flush = self._flush, False
            buf = self._buf
            if buf is None or self.paused or self._pos >= len(buf):
                out.fill(0)
                if buf is not None and self._pos >= len(buf):
                    self.finished = True
                return flush
            n = min(len(out), len(buf) - self._pos)
            np.multiply(buf[self._pos:self._pos + n], self.volume, out=out[:n])
            out[n:] = 0
            self._pos += n
            if self._pos >= len(buf):
                self.finished = True
            return flush


# --------------------------------------------------------------------------
# Playback control
# --------------------------------------------------------------------------

class Reader(QObject):
    STOPPED, PLAYING, PAUSED = "stopped", "playing", "paused"

    state_changed = Signal(str)
    position_changed = Signal()
    finished = Signal()
    message = Signal(str)

    def __init__(self, worker: SynthWorker, audio: AudioOut, parent=None):
        super().__init__(parent)
        self.worker = worker
        self.audio = audio
        self.state = self.STOPPED
        self.segments = []
        self.cur = -1
        self.word = -1
        self.speed = 1.0
        self.pitch_st = 0.0
        self._loaded = -1
        self._info = None
        self._start_word = 0
        self._timer = QTimer(self)
        self._timer.setInterval(30)
        self._timer.timeout.connect(self._tick)

    def current_segment(self):
        if self.state != self.STOPPED and 0 <= self.cur < len(self.segments):
            return self.segments[self.cur]
        return None

    def current_word_start(self):
        """Text index of the word being spoken (or the line start), None when stopped."""
        seg = self.current_segment()
        if seg is None:
            return None
        if 0 <= self.word < len(seg.words):
            return seg.start + seg.words[self.word][0]
        return seg.start

    def _params(self):
        pitch = 2.0 ** (self.pitch_st / 12.0)
        length_scale = self.worker.base_length_scale * pitch / self.speed
        return {"length_scale": round(length_scale, 4), "pitch": round(pitch, 5),
                "speed": self.speed, "out_sr": self.audio.samplerate}

    def _key(self, i, params):
        return (self.segments[i].text, params["length_scale"], params["pitch"], params["out_sr"])

    def set_voice_params(self, speed: float, pitch_semitones: float):
        self.speed, self.pitch_st = speed, pitch_semitones
        if self.state != self.STOPPED:
            self._update_wanted()   # applies from the next line

    def start(self, segments, index=0, word=0):
        self.audio.open(self.worker.sample_rate)   # raises RuntimeError if no audio
        self.segments = segments
        self.state = self.PLAYING
        self.audio.set_paused(False)
        self._timer.start()
        self.state_changed.emit(self.state)
        self._goto(index, word)

    def pause(self):
        if self.state == self.PLAYING:
            self.audio.set_paused(True)
            self.state = self.PAUSED
            self.state_changed.emit(self.state)

    def resume(self):
        if self.state == self.PAUSED:
            self.audio.set_paused(False)
            self.state = self.PLAYING
            self.state_changed.emit(self.state)
            self._tick()

    def stop(self):
        was = self.state
        self._timer.stop()
        self.audio.close()
        self.worker.set_wanted([])
        self.state = self.STOPPED
        self.segments = []
        self.cur = self.word = self._loaded = -1
        self._info = None
        if was != self.STOPPED:
            self.state_changed.emit(self.state)
            self.position_changed.emit()

    def next_line(self):
        if self.state != self.STOPPED:
            self._goto(self.cur + 1)

    def rewind_line(self):
        """Restart the current line, or go back one if we're near its start."""
        if self.state == self.STOPPED:
            return
        sr = self.audio.samplerate or 1
        near_start = self.audio.audible_position() < REWIND_RESTART_SEC * sr
        if self.cur > 0 and (self._loaded != self.cur or near_start):
            self._goto(self.cur - 1)
        else:
            self.audio.seek(0)
            self.word = -1
            self.position_changed.emit()

    def jump(self, index, word=0):
        """Read from a given word, right away. Seeks inside the line when it's already loaded."""
        if self.state == self.STOPPED:
            return
        if self.state == self.PAUSED:
            self.audio.set_paused(False)
            self.state = self.PLAYING
            self.state_changed.emit(self.state)
        if index == self.cur and self._loaded == index and self._info is not None:
            starts = self._info.word_starts
            self.audio.seek(starts[word] if 0 < word < len(starts) else 0)
            self.word = word if word > 0 else -1
            self.position_changed.emit()
        else:
            self._goto(index, word)

    def poke(self):
        if self.state != self.STOPPED:
            self._tick()

    def _goto(self, index, word=0, flush=True):
        if index >= len(self.segments):
            self.stop()
            self.message.emit("Finished reading.")
            self.finished.emit()
            return
        self.cur = max(0, index)
        self.word = -1
        self._start_word = word
        self._loaded = -1
        self._info = None
        self.audio.clear(flush)
        self._update_wanted()
        self.position_changed.emit()
        self._tick()

    def _update_wanted(self):
        params = self._params()
        end = min(len(self.segments), self.cur + PREFETCH + 1)
        self.worker.set_wanted([(self._key(i, params), self.segments[i], params)
                                for i in range(self.cur, end)])

    def _tick(self):
        if self.state == self.STOPPED:
            return
        if self._loaded != self.cur:
            info = self.worker.get(self._key(self.cur, self._params()))
            if info is None:
                return          # still being generated
            w = self._start_word
            start = info.word_starts[w] if 0 < w < len(info.word_starts) else 0
            self.audio.load(info.samples, start)
            self._loaded, self._info = self.cur, info
            self.word = w if start else -1
            self._start_word = 0
            self.position_changed.emit()
            return
        if self.state == self.PLAYING and self.audio.finished:
            self._goto(self.cur + 1, flush=False)
            return
        if self._info is not None and self._info.word_starts:
            w = bisect.bisect_right(self._info.word_starts, self.audio.audible_position()) - 1
            if w != self.word:
                self.word = w
                self.position_changed.emit()


# --------------------------------------------------------------------------
# Voice download
# --------------------------------------------------------------------------

class VoiceDownloader(QObject):
    progress = Signal(int, int)    # bytes done, bytes total (0 if unknown)
    done = Signal(str)
    failed = Signal(str)

    def __init__(self, dest_dir: Path):
        super().__init__()
        self.dest_dir = dest_dir
        self._cancel = False

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def cancel(self):
        self._cancel = True

    def _run(self):
        try:
            self.dest_dir.mkdir(parents=True, exist_ok=True)
            for name in (f"{VOICE_NAME}.onnx.json", f"{VOICE_NAME}.onnx"):
                self._fetch(VOICE_URL + name + "?download=true", self.dest_dir / name)
        except Exception as exc:
            self.failed.emit(str(exc))
            return
        self.done.emit(str(self.dest_dir / f"{VOICE_NAME}.onnx"))

    def _fetch(self, url: str, dest: Path):
        tmp = dest.with_name(dest.name + ".part")
        req = urllib.request.Request(url, headers={"User-Agent": "PiperReader/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp, open(tmp, "wb") as f:
                total = int(resp.headers.get("Content-Length") or 0)
                got = 0
                while True:
                    if self._cancel:
                        raise RuntimeError("Download cancelled.")
                    block = resp.read(1 << 16)
                    if not block:
                        break
                    f.write(block)
                    got += len(block)
                    self.progress.emit(got, total)
            tmp.replace(dest)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise


# --------------------------------------------------------------------------
# One running copy: later launches pass their command to it
# --------------------------------------------------------------------------

def instance_name() -> str:
    try:
        user = getpass.getuser()
    except Exception:
        user = "user"
    return "PiperReader-" + re.sub(r"[^A-Za-z0-9_.-]", "_", user)


def send_to_running(command: str, timeout_ms: int = 500) -> bool:
    sock = QLocalSocket()
    sock.connectToServer(instance_name())
    if not sock.waitForConnected(timeout_ms):
        return False
    if sys.platform == "win32" and command == "show":
        try:
            ctypes.windll.user32.AllowSetForegroundWindow(-1)   # let it bring itself to the front
        except Exception:
            pass
    sock.write((command + "\n").encode())
    sock.flush()
    sock.waitForBytesWritten(timeout_ms)
    sock.disconnectFromServer()
    return True


class InstanceServer(QObject):
    command = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._server = QLocalServer(self)
        self._server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        name = instance_name()
        if not self._server.listen(name):
            QLocalServer.removeServer(name)   # left over from a crash
            if not self._server.listen(name):
                logging.warning("Could not listen for commands: %s", self._server.errorString())
        self._server.newConnection.connect(self._accept)

    def _accept(self):
        while self._server.hasPendingConnections():
            sock = self._server.nextPendingConnection()
            sock.readyRead.connect(lambda s=sock: self._read(s))
            sock.disconnected.connect(lambda s=sock: (self._read(s), s.deleteLater()))
            self._read(sock)

    def _read(self, sock):
        while sock.canReadLine():
            line = bytes(sock.readLine()).decode("utf-8", "replace").strip()
            if line in REMOTE_COMMANDS:
                self.command.emit(line)


# --------------------------------------------------------------------------
# UI helpers
# --------------------------------------------------------------------------

def build_palette(c: dict) -> QPalette:
    R = QPalette.ColorRole
    window, base, text = QColor(c["window"]), QColor(c["base"]), QColor(c["text"])
    button, accent, disabled = QColor(c["button"]), QColor(c["accent"]), QColor(c["disabled"])
    p = QPalette(button, window)   # fills in the bevel shades from these two
    p.setColor(R.Window, window)
    p.setColor(R.WindowText, text)
    p.setColor(R.Base, base)
    p.setColor(R.AlternateBase, QColor(c["alt"]))
    p.setColor(R.Text, text)
    p.setColor(R.Button, button)
    p.setColor(R.ButtonText, text)
    p.setColor(R.BrightText, QColor("#ff5555"))
    p.setColor(R.Highlight, accent)
    p.setColor(R.HighlightedText, contrast_text(accent))
    p.setColor(R.ToolTipBase, base)
    p.setColor(R.ToolTipText, text)
    p.setColor(R.PlaceholderText, disabled)
    p.setColor(R.Link, accent)
    for role in (R.WindowText, R.Text, R.ButtonText):
        p.setColor(QPalette.ColorGroup.Disabled, role, disabled)
    return p


def contrast_text(c: QColor) -> QColor:
    lum = (0.299 * c.red() + 0.587 * c.green() + 0.114 * c.blue()) / 255
    return QColor("#111111") if lum > 0.55 else QColor("#ffffff")


def blend(a: QColor, b: QColor, t: float) -> QColor:
    """t parts of a, (1 - t) parts of b."""
    return QColor(int(a.red() * t + b.red() * (1 - t)),
                  int(a.green() * t + b.green() * (1 - t)),
                  int(a.blue() * t + b.blue() * (1 - t)))


def app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def load_settings(config_dir: Path) -> dict:
    settings = json.loads(json.dumps(DEFAULT_SETTINGS))   # deep copy
    try:
        saved = json.loads((config_dir / "settings.json").read_text(encoding="utf-8"))
    except Exception:
        return settings
    nested = {k: saved.pop(k, {}) for k in ("keybinds", "global_keys")}
    settings.update({k: v for k, v in saved.items() if k in settings})
    for k, values in nested.items():
        if isinstance(values, dict):
            settings[k].update({a: v for a, v in values.items() if a in ACTIONS})
    return settings


class ReadView(QTextEdit):
    """The Read view: read-only, and a click on any word starts reading from there."""

    word_clicked = Signal(int)     # document position
    hover_moved = Signal(int)      # document position under the mouse, -1 when not over text
    space_pressed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setReadOnly(True)
        self.setUndoRedoEnabled(False)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.viewport().setMouseTracking(True)
        self._press = None

    def position_at(self, pos) -> int:
        point = QPointF(pos.x() + self.horizontalScrollBar().value(), pos.y() + self.verticalScrollBar().value())
        return self.document().documentLayout().hitTest(point, Qt.HitTestAccuracy.ExactHit)

    def mousePressEvent(self, e):
        self._press = e.position().toPoint() if e.button() == Qt.MouseButton.LeftButton else None
        super().mousePressEvent(e)

    def mouseReleaseEvent(self, e):
        super().mouseReleaseEvent(e)
        press, self._press = self._press, None
        if press is None or e.button() != Qt.MouseButton.LeftButton:
            return
        pos = e.position().toPoint()
        if (pos - press).manhattanLength() > QApplication.startDragDistance():
            return   # that was a drag to select text
        anchor = self.anchorAt(pos)
        if anchor and e.modifiers() & Qt.KeyboardModifier.ControlModifier:
            QDesktopServices.openUrl(QUrl(anchor))
            return
        p = self.position_at(pos)
        if p >= 0:
            self.word_clicked.emit(p)

    def mouseMoveEvent(self, e):
        super().mouseMoveEvent(e)
        if e.buttons() == Qt.MouseButton.NoButton:
            pos = e.position().toPoint()
            self.hover_moved.emit(self.position_at(pos))
            self.viewport().setToolTip("Ctrl+click to open the link" if self.anchorAt(pos) else "")

    def viewportEvent(self, e):
        if e.type() == QEvent.Type.Leave:
            self.hover_moved.emit(-1)
        return super().viewportEvent(e)

    def keyPressEvent(self, e):
        if e.key() == Qt.Key.Key_Space and e.modifiers() == Qt.KeyboardModifier.NoModifier:
            self.space_pressed.emit()
            return
        super().keyPressEvent(e)


class KeybindDialog(QDialog):
    def __init__(self, binds: dict, global_flags: dict, media_keys: bool, note: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Keybinds")
        layout = QVBoxLayout(self)
        hint = QLabel("Click a box, then press the key (or key combo) you want. Use the clear button in a "
                      "box to leave that action unassigned.\nTick Global to make that key work while "
                      "you're in other programs too.")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.addWidget(QLabel("<b>Action</b>"), 0, 0)
        grid.addWidget(QLabel("<b>Key</b>"), 0, 1)
        grid.addWidget(QLabel("<b>Global</b>"), 0, 2, alignment=Qt.AlignmentFlag.AlignCenter)
        self.edits, self.checks = {}, {}
        for row, (action, (label, default, gdefault)) in enumerate(ACTIONS.items(), 1):
            edit = QKeySequenceEdit(QKeySequence(binds.get(action, default)), self)
            if hasattr(edit, "setMaximumSequenceLength"):
                edit.setMaximumSequenceLength(1)
            if hasattr(edit, "setClearButtonEnabled"):
                edit.setClearButtonEnabled(True)
            check = QCheckBox(self)
            check.setChecked(bool(global_flags.get(action, gdefault)))
            check.setToolTip(f"{label} works while other programs are focused too")
            grid.addWidget(QLabel(label), row, 0)
            grid.addWidget(edit, row, 1)
            grid.addWidget(check, row, 2, alignment=Qt.AlignmentFlag.AlignCenter)
            self.edits[action], self.checks[action] = edit, check
        grid.setColumnStretch(1, 1)
        layout.addLayout(grid)

        self.media_check = QCheckBox("Keyboard media keys (Play/Pause, Next, Previous, Stop) control Piper Reader")
        self.media_check.setChecked(media_keys)
        layout.addWidget(self.media_check)

        info = QLabel(note)
        info.setWordWrap(True)
        info.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        info.setForegroundRole(QPalette.ColorRole.PlaceholderText)
        layout.addWidget(info)

        B = QDialogButtonBox.StandardButton
        buttons = QDialogButtonBox(B.Ok | B.Cancel | B.RestoreDefaults)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        buttons.button(B.RestoreDefaults).clicked.connect(self._restore_defaults)
        layout.addWidget(buttons)
        self.setMinimumWidth(520)

    def _restore_defaults(self):
        for action, (_label, default, gdefault) in ACTIONS.items():
            self.edits[action].setKeySequence(QKeySequence(default))
            self.checks[action].setChecked(gdefault)
        self.media_check.setChecked(True)

    def values(self):
        fmt = QKeySequence.SequenceFormat.PortableText
        binds = {a: e.keySequence().toString(fmt) for a, e in self.edits.items()}
        flags = {a: c.isChecked() for a, c in self.checks.items()}
        return binds, flags, self.media_check.isChecked()

    def accept(self):
        binds, flags, _media = self.values()
        seen = {}
        for action, seq in binds.items():
            if not seq:
                continue
            if seq in seen:
                QMessageBox.warning(
                    self, "Keybinds",
                    f"{ACTIONS[seen[seq]][0]} and {ACTIONS[action][0]} both use {seq}.\n"
                    "Pick a different key for one of them.")
                return
            seen[seq] = action
            if flags[action] and needs_modifier(seq):
                QMessageBox.warning(
                    self, "Keybinds",
                    f"{seq} can't be a global key for {ACTIONS[action][0]}, because other programs "
                    "would stop getting that key.\n\nAdd Ctrl or Alt to it, use an F-key, or untick "
                    "Global for it.")
                return
        super().accept()


# --------------------------------------------------------------------------
# Main window
# --------------------------------------------------------------------------

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        loc = QStandardPaths.StandardLocation
        self.config_dir = Path(QStandardPaths.writableLocation(loc.AppConfigLocation))
        self.data_dir = Path(QStandardPaths.writableLocation(loc.AppDataLocation))
        self.settings = load_settings(self.config_dir)
        self.system_palette = QPalette(QApplication.palette())
        self.highlight_color = QColor(self.settings["highlight_color"])

        self.worker = SynthWorker()
        self.audio = AudioOut()
        self.reader = Reader(self.worker, self.audio, self)
        self.global_keys = GlobalKeys({a: v[0] for a, v in ACTIONS.items()}, self)

        self._shortcuts = {}
        self._last_line = -1
        self._last_action = {}
        self._downloader = None
        self._progress = None
        self._view = None

        # What the Read view is showing, and the pieces it's read in.
        self._render_key = None
        self._segment_key = None
        self._shown = ""
        self._shown_map = TextMap("")
        self._source_map = SourceMap("", "", False)
        self._segments = []
        self._word_starts, self._word_ends, self._word_refs = [], [], []
        self._resume_at = 0       # where Play starts in the Read view when stopped
        self._hover = None        # (start, end) of the word under the mouse

        self._param_timer = QTimer(self)
        self._param_timer.setSingleShot(True)
        self._param_timer.setInterval(250)
        self._param_timer.timeout.connect(self._push_voice_params)

        self._build_ui()
        self._load_ui_state()
        self._connect()
        self._apply_keybinds()
        self._push_voice_params()
        self._set_view(self.settings.get("view", "edit"))
        QTimer.singleShot(0, self._init_voice)

    # ---- layout ----

    def _build_ui(self):
        central = QWidget()
        root = QVBoxLayout(central)
        root.setContentsMargins(10, 10, 10, 6)
        root.setSpacing(8)

        top = QHBoxLayout()
        top.setSpacing(6)
        self.theme_box = QComboBox()
        self.theme_box.addItems(list(THEMES))
        self.color_btn = QPushButton("Highlight color")
        self.mode_box = QComboBox()
        self.mode_box.addItems(HIGHLIGHT_MODES)
        self.mode_box.setToolTip("What gets highlighted while reading")
        self.font_spin = QSpinBox()
        self.font_spin.setRange(8, 48)
        self.font_spin.setSuffix(" pt")
        self.step_box = QComboBox()
        self.step_box.addItems(STEP_MODES)
        self.step_box.setToolTip("Read and skip by sentence, or by whole line/paragraph")
        self.keys_btn = QPushButton("Keybinds...")
        self.voice_btn = QPushButton("Voice")
        menu = QMenu(self.voice_btn)
        menu.addAction(f"Download {VOICE_NAME}", self._download_voice)
        menu.addAction("Choose voice file...", self._choose_voice)
        menu.addAction("Open voices folder", self._open_voices_folder)
        self.voice_btn.setMenu(menu)

        top.addWidget(QLabel("Theme"))
        top.addWidget(self.theme_box)
        top.addSpacing(10)
        top.addWidget(self.color_btn)
        top.addWidget(self.mode_box)
        top.addSpacing(10)
        top.addWidget(QLabel("Font"))
        top.addWidget(self.font_spin)
        top.addSpacing(10)
        top.addWidget(QLabel("Step by"))
        top.addWidget(self.step_box)
        top.addStretch(1)
        top.addWidget(self.keys_btn)
        top.addWidget(self.voice_btn)
        root.addLayout(top)

        # Edit / Read switch
        views = QHBoxLayout()
        views.setSpacing(0)
        self.edit_btn = QPushButton("Edit")
        self.read_btn = QPushButton("Read")
        self.view_group = QButtonGroup(self)
        self.view_group.setExclusive(True)
        for b in (self.edit_btn, self.read_btn):
            b.setCheckable(True)
            b.setMinimumWidth(84)
            self.view_group.addButton(b)
            views.addWidget(b)
        self.edit_btn.setToolTip("Edit the text (Ctrl+E switches views)")
        self.read_btn.setToolTip("Read view: click any word to start reading from it (Ctrl+E switches views)")
        views.addSpacing(14)
        self.md_check = QCheckBox("Markdown")
        self.md_check.setToolTip("Show the text as formatted Markdown in the Read view, and read that")
        views.addWidget(self.md_check)
        views.addSpacing(14)
        self.view_hint = QLabel("")
        self.view_hint.setForegroundRole(QPalette.ColorRole.PlaceholderText)
        views.addWidget(self.view_hint)
        views.addStretch(1)
        root.addLayout(views)

        self.editor = QTextEdit()
        self.editor.setAcceptRichText(False)
        self.editor.setPlaceholderText("Paste or type text here (plain text or Markdown), then press Play "
                                       "or switch to Read.")
        self.editor.document().setDocumentMargin(12)

        self.read_view = ReadView()
        self.read_view.setPlaceholderText("Nothing to read yet. Switch to Edit and type or paste some text.")
        self.read_view.document().setDocumentMargin(12)

        self.stack = QStackedWidget()
        self.stack.addWidget(self.editor)
        self.stack.addWidget(self.read_view)
        root.addWidget(self.stack, 1)

        sliders = QHBoxLayout()
        sliders.setSpacing(6)
        self.speed_slider, self.speed_value = self._slider(sliders, "Speed", 50, 250, 5, 25)
        sliders.addSpacing(16)
        self.pitch_slider, self.pitch_value = self._slider(sliders, "Pitch", -16, 16, 1, 2)
        sliders.addSpacing(16)
        self.volume_slider, self.volume_value = self._slider(sliders, "Volume", 0, 100, 5, 10)
        root.addLayout(sliders)

        S = QStyle.StandardPixmap
        icon = self.style().standardIcon
        self.rewind_btn = QPushButton(icon(S.SP_MediaSkipBackward), " Rewind")
        self.play_btn = QPushButton(icon(S.SP_MediaPlay), " Play")
        self.next_btn = QPushButton(icon(S.SP_MediaSkipForward), " Next")
        self.stop_btn = QPushButton(icon(S.SP_MediaStop), " Stop")
        self.play_btn.setMinimumWidth(110)
        transport = QHBoxLayout()
        transport.addStretch(1)
        for b in (self.rewind_btn, self.play_btn, self.next_btn, self.stop_btn):
            b.setMinimumHeight(34)
            transport.addWidget(b)
        transport.addStretch(1)
        root.addLayout(transport)

        self.setCentralWidget(central)
        self.line_label = QLabel("")
        self.statusBar().addPermanentWidget(self.line_label)
        self._set_transport(Reader.STOPPED)

    def _slider(self, layout, name, lo, hi, step, page):
        slider = QSlider(Qt.Orientation.Horizontal)
        slider.setRange(lo, hi)
        slider.setSingleStep(step)
        slider.setPageStep(page)
        slider.setMinimumWidth(120)
        value = QToolButton()
        value.setAutoRaise(True)
        value.setMinimumWidth(64)
        value.setToolTip("Click to reset")
        layout.addWidget(QLabel(name))
        layout.addWidget(slider, 1)
        layout.addWidget(value)
        return slider, value

    def _load_ui_state(self):
        s = self.settings
        self.theme_box.setCurrentText(s["theme"] if s["theme"] in THEMES else "Dark")
        self.mode_box.setCurrentText(s["highlight_mode"] if s["highlight_mode"] in HIGHLIGHT_MODES else HIGHLIGHT_MODES[0])
        self.step_box.setCurrentText(s["step_mode"] if s["step_mode"] in STEP_MODES else STEP_MODES[0])
        self.font_spin.setValue(int(s["font_size"]))
        self.speed_slider.setValue(int(s["speed"]))
        self.pitch_slider.setValue(int(s["pitch"]))
        self.volume_slider.setValue(int(s["volume"]))
        self.md_check.setChecked(bool(s.get("markdown")))
        self._apply_theme(self.theme_box.currentText())
        self._apply_font(self.font_spin.value())
        self._update_color_button()
        self._on_speed(self.speed_slider.value())
        self._on_pitch(self.pitch_slider.value())
        self._on_volume(self.volume_slider.value())
        try:
            if s.get("geometry"):
                self.restoreGeometry(QByteArray(base64.b64decode(s["geometry"])))
            else:
                self.resize(960, 640)
        except Exception:
            self.resize(960, 640)
        try:
            self.editor.setPlainText((self.config_dir / "last_text.txt").read_text(encoding="utf-8"))
        except Exception:
            pass

    def _connect(self):
        self.theme_box.currentTextChanged.connect(self._apply_theme)
        self.color_btn.clicked.connect(self._pick_color)
        self.mode_box.currentTextChanged.connect(lambda _t: self._refresh_highlight())
        self.font_spin.valueChanged.connect(self._apply_font)
        self.step_box.currentTextChanged.connect(self._step_mode_changed)
        self.keys_btn.clicked.connect(self._edit_keybinds)

        self.edit_btn.clicked.connect(lambda: self._set_view("edit"))
        self.read_btn.clicked.connect(lambda: self._set_view("read"))
        self.md_check.toggled.connect(self._markdown_toggled)
        toggle = QShortcut(QKeySequence("Ctrl+E"), self)
        toggle.activated.connect(lambda: self._set_view("edit" if self._view == "read" else "read"))

        self.read_view.word_clicked.connect(self._on_word_clicked)
        self.read_view.hover_moved.connect(self._on_hover)
        self.read_view.space_pressed.connect(lambda: self._run_action("play_pause"))

        self.speed_slider.valueChanged.connect(self._on_speed)
        self.pitch_slider.valueChanged.connect(self._on_pitch)
        self.volume_slider.valueChanged.connect(self._on_volume)
        self.speed_value.clicked.connect(lambda: self.speed_slider.setValue(100))
        self.pitch_value.clicked.connect(lambda: self.pitch_slider.setValue(0))
        self.volume_value.clicked.connect(lambda: self.volume_slider.setValue(100))

        self.play_btn.clicked.connect(self._play_pause)
        self.rewind_btn.clicked.connect(self.reader.rewind_line)
        self.next_btn.clicked.connect(self.reader.next_line)
        self.stop_btn.clicked.connect(self._stop)

        self.reader.state_changed.connect(self._set_transport)
        self.reader.position_changed.connect(self._refresh_highlight)
        self.reader.finished.connect(self._on_finished)
        self.reader.message.connect(lambda m: self.statusBar().showMessage(m, 5000))

        self.worker.voice_ready.connect(self._on_voice_ready)
        self.worker.voice_failed.connect(self._on_voice_failed)
        self.worker.line_ready.connect(self.reader.poke)
        self.worker.line_failed.connect(lambda m: self.statusBar().showMessage(m, 8000))

        self.global_keys.triggered.connect(self._run_action)
        self.global_keys.message.connect(lambda m: self.statusBar().showMessage(m, 10000))

    # ---- theme, font, highlight ----

    def _apply_theme(self, name):
        colors = THEMES.get(name)
        app = QApplication.instance()
        app.setPalette(self.system_palette if colors is None else build_palette(colors))
        self._style_view_switch()
        self._refresh_highlight()

    def _style_view_switch(self):
        """Edit | Read as one segmented control, with the active side in the accent color.
        Set again on every theme change so the palette() colors follow the theme."""
        style = ("QPushButton {{ border: 1px solid palette(mid); padding: 4px 16px; {corners}"
                 " background: palette(button); color: palette(button-text); }}"
                 " QPushButton:hover:!checked {{ background: palette(midlight); }}"
                 " QPushButton:checked {{ background: palette(highlight); color: palette(highlighted-text);"
                 " border-color: palette(highlight); }}")
        self.edit_btn.setStyleSheet(style.format(
            corners="border-top-left-radius: 4px; border-bottom-left-radius: 4px;"))
        self.read_btn.setStyleSheet(style.format(
            corners="border-top-right-radius: 4px; border-bottom-right-radius: 4px; border-left: none;"))

    def _apply_font(self, size):
        for widget in (self.editor, self.read_view):
            f = widget.font()
            f.setPointSize(int(size))
            widget.setFont(f)

    def _update_color_button(self):
        pm = QPixmap(16, 16)
        pm.fill(self.highlight_color)
        self.color_btn.setIcon(QIcon(pm))

    def _pick_color(self):
        c = QColorDialog.getColor(self.highlight_color, self, "Highlight color")
        if c.isValid():
            self.highlight_color = c
            self._update_color_button()
            self._refresh_highlight()

    def _selection(self, start, end, fmt):
        sel = QTextEdit.ExtraSelection()
        cur = QTextCursor(self.read_view.document())
        cur.setPosition(self._shown_map.to_q(start))
        cur.setPosition(self._shown_map.to_q(end), QTextCursor.MoveMode.KeepAnchor)
        sel.cursor = cur
        sel.format = fmt
        return sel

    @staticmethod
    def _colors(bg, fg=None):
        fmt = QTextCharFormat()
        fmt.setBackground(bg)
        if fg is not None:
            fmt.setForeground(fg)
        return fmt

    def _refresh_highlight(self):
        r = self.reader
        seg = r.current_segment()
        mode = self.mode_box.currentText()
        sels = []
        if seg is not None and mode != "Off":
            color = self.highlight_color
            if mode == "Line":
                sels.append(self._selection(seg.start, seg.end, self._colors(color, contrast_text(color))))
            elif mode == "Line + word":
                base = self.read_view.palette().color(QPalette.ColorRole.Base)
                sels.append(self._selection(seg.start, seg.end, self._colors(blend(color, base, 0.35))))
            if mode in ("Line + word", "Word") and 0 <= r.word < len(seg.words):
                ws, we = seg.words[r.word]
                sels.append(self._selection(seg.start + ws, seg.start + we, self._colors(color, contrast_text(color))))
        if self._hover is not None:
            fmt = QTextCharFormat()
            fmt.setFontUnderline(True)
            fmt.setUnderlineColor(self.read_view.palette().color(QPalette.ColorRole.Highlight))
            sels.append(self._selection(*self._hover, fmt))
        self.read_view.setExtraSelections(sels)

        if seg is None:
            self._last_line = -1
            self.line_label.setText("")
        elif r.cur != self._last_line:
            self._last_line = r.cur
            self._scroll_to(seg.start)
            self.line_label.setText(f"Line {r.cur + 1} of {len(r.segments)}")
            self.global_keys.update_player(r.state, seg.text, True)

    def _scroll_to(self, index, force=False):
        view = self.read_view
        cur = QTextCursor(view.document())
        cur.setPosition(self._shown_map.to_q(index))
        rect = view.cursorRect(cur)
        height = view.viewport().height()
        if force or rect.top() < 0 or rect.bottom() > height:
            sb = view.verticalScrollBar()
            sb.setValue(sb.value() + rect.top() - height // 4)

    # ---- Edit and Read views ----

    def _render(self):
        """Bring the Read view up to date with the Edit text. Returns True if the text changed."""
        source = self.editor.toPlainText()
        markdown = self.md_check.isChecked()
        key = (source, markdown)
        changed = key != self._render_key
        if changed:
            doc = self.read_view.document()
            if markdown:
                doc.setMarkdown(source)
                self._style_markdown(doc)
            else:
                doc.setPlainText(source)
            doc.setDocumentMargin(12)
            self._shown = doc.toPlainText().replace(OBJECT_CHAR, " ")
            self._shown_map = TextMap(self._shown)
            self._source_map = SourceMap(source, self._shown, markdown)
            self._render_key = key
            self._hover = None
        seg_key = (key, self.step_box.currentText())
        if seg_key != self._segment_key:
            self._segments = segment_text(self._shown, self.step_box.currentText())
            self._segment_key = seg_key
            starts, ends, refs = [], [], []
            for si, seg in enumerate(self._segments):
                for wi, (ws, we) in enumerate(seg.words):
                    starts.append(seg.start + ws)
                    ends.append(seg.start + we)
                    refs.append((si, wi))
            self._word_starts, self._word_ends, self._word_refs = starts, ends, refs
        return changed

    @staticmethod
    def _style_markdown(doc):
        """Give code a light background so it stands out, in any theme."""
        shade = QColor(128, 128, 128, 40)
        code_blocks, code_spans = [], []
        block = doc.begin()
        while block.isValid():   # collect first: changing formats while walking fragments isn't safe
            if block.blockFormat().nonBreakableLines():   # fenced or indented code block
                code_blocks.append(block.position())
            else:
                it = block.begin()
                while not it.atEnd():
                    frag = it.fragment()
                    if frag.isValid() and frag.charFormat().fontFixedPitch():
                        code_spans.append((frag.position(), frag.length()))
                    it += 1
            block = block.next()
        block_fmt = QTextBlockFormat()
        block_fmt.setBackground(shade)
        for pos in code_blocks:
            QTextCursor(doc.findBlock(pos)).mergeBlockFormat(block_fmt)
        char_fmt = QTextCharFormat()
        char_fmt.setBackground(shade)
        for pos, length in code_spans:
            cur = QTextCursor(doc)
            cur.setPosition(pos)
            cur.setPosition(pos + length, QTextCursor.MoveMode.KeepAnchor)
            cur.mergeCharFormat(char_fmt)

    def _editor_index(self) -> int:
        cur = self.editor.textCursor()
        qpos = cur.selectionStart() if cur.hasSelection() else cur.position()
        return TextMap(self.editor.toPlainText()).to_py(qpos)

    def _set_view(self, view):
        if view not in ("edit", "read"):
            view = "edit"
        if view == self._view:
            if view == "read" and self.reader.state == Reader.STOPPED and self._render():
                self._refresh_highlight()
            self._sync_view_buttons()
            return
        if view == "read":
            source = self.editor.toPlainText()
            src_pos = self._editor_index()
            self._render()
            if src_pos >= len(source.rstrip()):
                src_pos = 0           # cursor at the very end: start from the top
            self._resume_at = self._source_map.to_shown(src_pos)
            self.stack.setCurrentWidget(self.read_view)
            self.read_view.setFocus()
            self._refresh_highlight()
            QTimer.singleShot(0, lambda: self._scroll_to(self._resume_at, force=self._resume_at > 0))
        else:
            # Leaving the Read view stops reading, and puts the text cursor where it was.
            pos = self.reader.current_word_start()
            self._stop()
            if pos is None:
                pos = self._resume_at
            if self._view is not None:
                src = self._source_map.to_source(pos)
                cur = self.editor.textCursor()
                cur.setPosition(TextMap(self.editor.toPlainText()).to_q(src))
                self.editor.setTextCursor(cur)
                self.editor.ensureCursorVisible()
            self.stack.setCurrentWidget(self.editor)
            self.editor.setFocus()
        self._view = view
        self._sync_view_buttons()

    def _sync_view_buttons(self):
        reading = self._view == "read"
        self.read_btn.setChecked(reading)
        self.edit_btn.setChecked(not reading)
        self.view_hint.setText("Click any word to read from there." if reading else "")

    def _markdown_toggled(self, _on):
        if self._view != "read":
            return
        r = self.reader
        pos = r.current_word_start()
        was = r.state
        src = self._source_map.to_source(pos if pos is not None else self._resume_at)
        if was != Reader.STOPPED:
            r.stop()
        self._render()
        self._resume_at = self._source_map.to_shown(src)
        self._refresh_highlight()
        if was != Reader.STOPPED:
            self._start_reading(from_index=self._resume_at, paused=was == Reader.PAUSED)
        else:
            self._scroll_to(self._resume_at)

    def _word_index_at(self, py: int, nearest: bool):
        i = bisect.bisect_right(self._word_starts, py) - 1
        if i >= 0 and py <= self._word_ends[i]:
            return i
        if nearest and i + 1 < len(self._word_starts):
            return i + 1
        return None

    def _on_word_clicked(self, qpos):
        i = self._word_index_at(self._shown_map.to_py(qpos), nearest=True)
        if i is not None:
            self._play_from(*self._word_refs[i])

    def _on_hover(self, qpos):
        span = None
        if qpos >= 0:
            i = self._word_index_at(self._shown_map.to_py(qpos), nearest=False)
            if i is not None:
                span = (self._word_starts[i], self._word_ends[i])
        if span != self._hover:
            self._hover = span
            shape = Qt.CursorShape.PointingHandCursor if span else Qt.CursorShape.IBeamCursor
            self.read_view.viewport().setCursor(shape)
            self._refresh_highlight()

    def _play_from(self, seg_index, word_index):
        r = self.reader
        if r.state != Reader.STOPPED and r.segments is self._segments:
            r.jump(seg_index, word_index)
            return
        if not self.worker.ready:
            self.statusBar().showMessage("The voice isn't loaded yet.", 5000)
            return
        r.stop()
        try:
            r.start(self._segments, seg_index, word_index)
        except RuntimeError as exc:
            QMessageBox.warning(self, APP_NAME, str(exc))

    # ---- sliders ----

    def _on_speed(self, v):
        self.speed_value.setText(f"{v / 100:.2f}x")
        self._param_timer.start()

    def _on_pitch(self, v):
        st = v / 2
        self.pitch_value.setText("0 st" if st == 0 else f"{st:+g} st")
        self._param_timer.start()

    def _on_volume(self, v):
        self.volume_value.setText(f"{v}%")
        self.audio.volume = v / 100.0

    def _push_voice_params(self):
        self.reader.set_voice_params(self.speed_slider.value() / 100.0, self.pitch_slider.value() / 2.0)

    # ---- keybinds ----

    def _run_action(self, action):
        now = time.monotonic()
        if now - self._last_action.get(action, 0.0) < DEBOUNCE_SEC:
            return     # the same key press arriving through two routes
        self._last_action[action] = now
        handlers = {
            "play_pause": self._play_pause,
            "play": self._play,
            "pause": self.reader.pause,
            "rewind_line": self.reader.rewind_line,
            "next_line": self.reader.next_line,
            "stop": self._stop,
            "show": self._bring_to_front,
            "quit": self.close,
        }
        handler = handlers.get(action)
        if handler is not None:
            handler()

    def _apply_keybinds(self, announce=False):
        for sc in self._shortcuts.values():
            sc.setEnabled(False)
            sc.setKey(QKeySequence())
            sc.deleteLater()
        self._shortcuts = {}
        buttons = {
            "play_pause": self.play_btn,
            "rewind_line": self.rewind_btn,
            "next_line": self.next_btn,
            "stop": self.stop_btn,
        }
        binds, flags = self.settings["keybinds"], self.settings["global_keys"]
        for action, (label, _default, _g) in ACTIONS.items():
            seq = binds.get(action, "")
            tip = label
            if seq:
                ks = QKeySequence(seq)
                sc = QShortcut(ks, self)
                sc.setContext(Qt.ShortcutContext.WindowShortcut)
                sc.setAutoRepeat(False)
                sc.activated.connect(lambda a=action: self._run_action(a))
                self._shortcuts[action] = sc
                tip = f"{label} ({ks.toString(QKeySequence.SequenceFormat.NativeText)})"
                if flags.get(action):
                    tip += ", works in other programs too"
            if action == "rewind_line":
                tip += "\nRestarts the line, or goes back one line if pressed near the start"
            buttons[action].setToolTip(tip)
        self.global_keys.configure(binds, flags, self.settings["media_keys"], announce=announce)

    def _edit_keybinds(self):
        s = self.settings
        dlg = KeybindDialog(s["keybinds"], s["global_keys"], s["media_keys"], self.global_keys.note(), self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            s["keybinds"], s["global_keys"], s["media_keys"] = dlg.values()
            self._apply_keybinds(announce=True)
            self._save_settings()

    def _bring_to_front(self):
        if self.isMinimized():
            self.showNormal()
        self.show()
        self.raise_()
        self.activateWindow()

    # ---- playback ----

    def _set_transport(self, state):
        running = state != Reader.STOPPED
        S = QStyle.StandardPixmap
        if state == Reader.PLAYING:
            self.play_btn.setIcon(self.style().standardIcon(S.SP_MediaPause))
            self.play_btn.setText(" Pause")
        else:
            self.play_btn.setIcon(self.style().standardIcon(S.SP_MediaPlay))
            self.play_btn.setText(" Resume" if state == Reader.PAUSED else " Play")
        for b in (self.rewind_btn, self.next_btn, self.stop_btn):
            b.setEnabled(running)
        if running:
            self.statusBar().showMessage("Reading. Click any word to jump to it." if state == Reader.PLAYING
                                         else "Paused.")
        else:
            self.statusBar().clearMessage()
        self.global_keys.set_active(running)
        seg = self.reader.current_segment()
        self.global_keys.update_player(state, seg.text if seg else "", running)

    def _play_pause(self):
        state = self.reader.state
        if state == Reader.PLAYING:
            self.reader.pause()
        elif state == Reader.PAUSED:
            self.reader.resume()
        else:
            self._start_reading()

    def _play(self):
        if self.reader.state == Reader.PAUSED:
            self.reader.resume()
        elif self.reader.state == Reader.STOPPED:
            self._start_reading()

    def _start_reading(self, from_index=None, paused=False):
        if not self.worker.ready:
            self.statusBar().showMessage("The voice isn't loaded yet.", 5000)
            return
        if self._view != "read":
            self._set_view("read")
        else:
            self._render()
        if not self._segments:
            self.statusBar().showMessage("Type or paste some text first.", 5000)
            return
        pos = self._resume_at if from_index is None else from_index
        if pos >= len(self._shown.rstrip()):
            pos = 0
        index = next((i for i, s in enumerate(self._segments) if s.end > pos), 0)
        seg = self._segments[index]
        word = next((i for i, (_s, e) in enumerate(seg.words) if seg.start + e > pos), 0)
        try:
            self.reader.start(self._segments, index, word)
        except RuntimeError as exc:
            QMessageBox.warning(self, APP_NAME, str(exc))
            return
        if paused:
            self.reader.pause()

    def _stop(self):
        seg = self.reader.current_segment()
        self.reader.stop()
        if seg is not None:
            self._resume_at = seg.start   # Play picks up from the line it stopped on

    def _on_finished(self):
        self._resume_at = 0

    def _step_mode_changed(self, _mode):
        pos = self.reader.current_word_start()
        if pos is None:
            if self._view == "read":
                self._render()
            return
        paused = self.reader.state == Reader.PAUSED
        self.reader.stop()
        self._start_reading(from_index=pos, paused=paused)

    # ---- voice ----

    def _voice_dirs(self):
        return [self.data_dir / "voices", app_dir() / "voices"]

    def _init_voice(self):
        candidates = []
        if self.settings.get("model_path"):
            candidates.append(Path(self.settings["model_path"]))
        candidates += [d / f"{VOICE_NAME}.onnx" for d in self._voice_dirs()]
        for p in candidates:
            if p.is_file() and Path(f"{p}.json").is_file():
                self._load_voice(p)
                return
        box = QMessageBox(self)
        box.setWindowTitle(APP_NAME)
        box.setIcon(QMessageBox.Icon.Question)
        box.setText(f"The {VOICE_NAME} voice isn't on this computer yet.\n\n"
                    "Download it from Hugging Face now? It's about 64 MB.")
        download = box.addButton("Download", QMessageBox.ButtonRole.AcceptRole)
        choose = box.addButton("Choose file...", QMessageBox.ButtonRole.ActionRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.exec()
        if box.clickedButton() is download:
            self._download_voice()
        elif box.clickedButton() is choose:
            self._choose_voice()
        else:
            self.statusBar().showMessage("No voice loaded. Use the Voice menu to download or pick one.")

    def _load_voice(self, path: Path):
        if self.reader.state != Reader.STOPPED:
            self.reader.stop()
        self.settings["model_path"] = str(path)
        self.worker.load_voice(path)
        self.statusBar().showMessage(f"Loading voice {Path(path).name}...")

    def _on_voice_ready(self, path, exact):
        msg = f"Voice ready: {Path(path).stem}"
        if not exact:
            msg += "  (word highlight timing is estimated)"
        self.statusBar().showMessage(msg, 8000)

    def _on_voice_failed(self, msg):
        self.statusBar().showMessage("No voice loaded.")
        QMessageBox.warning(self, APP_NAME, msg)

    def _choose_voice(self):
        start = self.settings.get("model_path") or str(self._voice_dirs()[0])
        path, _ = QFileDialog.getOpenFileName(self, "Choose a Piper voice", start, "Piper voice (*.onnx)")
        if not path:
            return
        if not Path(f"{path}.json").is_file():
            QMessageBox.warning(self, APP_NAME, f"{Path(path).name}.json needs to be in the same folder as the .onnx file.")
            return
        self._load_voice(Path(path))

    def _open_voices_folder(self):
        folder = self._voice_dirs()[0]
        folder.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def _download_voice(self):
        if self._downloader is not None:
            return
        self._progress = QProgressDialog(f"Downloading {VOICE_NAME}...", "Cancel", 0, 100, self)
        self._progress.setWindowTitle(APP_NAME)
        self._progress.setWindowModality(Qt.WindowModality.WindowModal)
        self._progress.setMinimumDuration(0)
        self._progress.setAutoClose(False)
        self._progress.setAutoReset(False)
        self._progress.setValue(0)
        self._downloader = VoiceDownloader(self._voice_dirs()[0])
        self._downloader.progress.connect(self._on_download_progress)
        self._downloader.done.connect(self._on_download_done)
        self._downloader.failed.connect(self._on_download_failed)
        self._progress.canceled.connect(self._downloader.cancel)
        self._downloader.start()

    def _on_download_progress(self, got, total):
        if self._progress is None:
            return
        if total > 0:
            self._progress.setValue(int(got * 100 / total))
            self._progress.setLabelText(f"Downloading {VOICE_NAME}...  {got / 1e6:.1f} of {total / 1e6:.1f} MB")

    def _end_download(self):
        if self._progress is not None:
            self._progress.close()
            self._progress = None
        self._downloader = None

    def _on_download_done(self, path):
        self._end_download()
        self._load_voice(Path(path))

    def _on_download_failed(self, msg):
        self._end_download()
        QMessageBox.warning(self, APP_NAME, f"The voice download didn't finish.\n\n{msg}\n\n"
                                            "You can try again from the Voice menu, or download the "
                                            ".onnx and .onnx.json files yourself and use Choose voice file.")

    # ---- saving ----

    def _save_settings(self):
        s = self.settings
        s.update(
            theme=self.theme_box.currentText(),
            highlight_color=self.highlight_color.name(),
            highlight_mode=self.mode_box.currentText(),
            font_size=self.font_spin.value(),
            step_mode=self.step_box.currentText(),
            speed=self.speed_slider.value(),
            pitch=self.pitch_slider.value(),
            volume=self.volume_slider.value(),
            view=self._view or "edit",
            markdown=self.md_check.isChecked(),
            geometry=base64.b64encode(bytes(self.saveGeometry())).decode("ascii"),
        )
        try:
            self.config_dir.mkdir(parents=True, exist_ok=True)
            (self.config_dir / "settings.json").write_text(json.dumps(s, indent=2), encoding="utf-8")
        except OSError as exc:
            logging.warning("Could not save settings: %s", exc)

    def closeEvent(self, event):
        self.reader.stop()
        if self._downloader is not None:
            self._downloader.cancel()
        self._save_settings()
        try:
            (self.config_dir / "last_text.txt").write_text(self.editor.toPlainText(), encoding="utf-8")
        except OSError:
            pass
        self.global_keys.shutdown()
        self.worker.shutdown()
        super().closeEvent(event)


def setup_logging():
    fmt = "%(asctime)s %(levelname)s: %(message)s"
    if sys.stderr is not None:
        logging.basicConfig(level=logging.WARNING, format=fmt)
        return
    # Started from the Start Menu (pythonw): no console, so log to a file instead.
    log_dir = Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppConfigLocation))
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        logging.basicConfig(level=logging.WARNING, format=fmt,
                            filename=str(log_dir / "piper-reader.log"), encoding="utf-8")
    except OSError:
        return
    sys.excepthook = lambda *exc: logging.critical("Unhandled error", exc_info=exc)


def main(argv=None) -> int:
    argv = list(sys.argv if argv is None else argv)
    command = next((CLI_COMMANDS[a] for a in argv[1:] if a in CLI_COMMANDS), None)
    if any(a in ("-h", "--help") for a in argv[1:]):
        print(f"{APP_NAME} {APP_VERSION}\n\nOptions (sent to the running window):\n  "
              + "\n  ".join(CLI_COMMANDS))
        return 0
    QApplication.setApplicationName(APP_ID)
    QGuiApplication.setDesktopFileName(DESKTOP_ID)   # lets Linux desktops match the window to its menu entry
    setup_logging()
    if sys.platform == "win32":
        # Own taskbar identity, so Windows shows this app's icon instead of Python's.
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("PiperReader.App")
        except Exception:
            pass
    app = QApplication(argv[:1] + [a for a in argv[1:] if a not in CLI_COMMANDS])
    if send_to_running(command or "show"):
        return 0                # it's already open; it got the command
    if command not in (None, "play_pause", "show"):
        return 0                # e.g. --stop with nothing running: nothing to do
    app.setStyle("Fusion")
    icon = app_dir() / "piper_reader.ico"
    if icon.is_file():
        app.setWindowIcon(QIcon(str(icon)))
    win = MainWindow()
    server = InstanceServer(win)
    server.command.connect(win._run_action)
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
