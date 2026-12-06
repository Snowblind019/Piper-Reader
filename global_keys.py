"""
System-wide controls for Piper Reader.

Qt keybinds only fire while the app's window is focused. This module makes
them work from anywhere:

  Windows  RegisterHotKey on a background thread.
  WSL      The same, done by a small PowerShell helper on the Windows side.
           Windows only passes keys to a WSL app while one of its windows is
           focused, so the keys have to be caught by Windows itself.
  Linux    MPRIS on D-Bus, so the keyboard's media keys and the desktop's media
           controls drive it, plus the XDG GlobalShortcuts portal for the
           keybinds themselves (GNOME 48 or newer, KDE Plasma).

All of it is best effort. When something isn't available the app still works,
the keys just only work while the window is focused.
"""

from __future__ import annotations

import base64
import logging
import os
import platform
import secrets
import selectors
import shutil
import subprocess
import sys
import threading
from pathlib import Path

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QKeySequence

APP_NAME = "Piper Reader"
DESKTOP_ID = "io.github.Snowblind019.PiperReader"
ACTION_IDS = ["play_pause", "rewind_line", "next_line", "stop"]


def is_wsl() -> bool:
    if not sys.platform.startswith("linux"):
        return False
    return bool(os.environ.get("WSL_DISTRO_NAME")) or "microsoft" in platform.release().lower()


# --------------------------------------------------------------------------
# Key names
# --------------------------------------------------------------------------

K = Qt.Key
M = Qt.KeyboardModifier

MEDIA_KEYS = {K.Key_MediaPlay, K.Key_MediaPause, K.Key_MediaTogglePlayPause,
              K.Key_MediaStop, K.Key_MediaNext, K.Key_MediaPrevious}
# Keys that are fine on their own as a global key, since they don't type anything.
BARE_OK = MEDIA_KEYS | {K.Key_Pause, K.Key_Print, K.Key_ScrollLock}

WIN_MOD = {M.AltModifier: 0x1, M.ControlModifier: 0x2, M.ShiftModifier: 0x4, M.MetaModifier: 0x8}
MOD_NOREPEAT = 0x4000

VK_MEDIA = {  # Windows virtual key -> action, used for the keyboard's media keys
    0xB3: "play_pause",   # VK_MEDIA_PLAY_PAUSE
    0xB0: "next_line",    # VK_MEDIA_NEXT_TRACK
    0xB1: "rewind_line",  # VK_MEDIA_PREV_TRACK
    0xB2: "stop",         # VK_MEDIA_STOP
}


def _key_parts(seq: str):
    ks = QKeySequence(seq or "")
    if ks.isEmpty():
        return None
    combo = ks[0]
    return combo.key(), combo.keyboardModifiers()


def _is_f_key(key) -> bool:
    return K.Key_F1.value <= key.value <= K.Key_F35.value


def needs_modifier(seq: str) -> bool:
    """True when a key would get in the way of typing in other programs if made global."""
    parts = _key_parts(seq)
    if parts is None:
        return False
    key, mods = parts
    if mods & (M.ControlModifier | M.AltModifier | M.MetaModifier):
        return False
    return not (_is_f_key(key) or key in BARE_OK)


def _vk_table():
    t = {}
    for i in range(24):
        t[K.Key_F1.value + i] = 0x70 + i
    for i in range(26):
        t[K.Key_A.value + i] = 0x41 + i
    for i in range(10):
        t[K.Key_0.value + i] = 0x30 + i
    t.update({
        K.Key_Space.value: 0x20, K.Key_Escape.value: 0x1B, K.Key_Tab.value: 0x09,
        K.Key_Backspace.value: 0x08, K.Key_Return.value: 0x0D, K.Key_Enter.value: 0x0D,
        K.Key_Insert.value: 0x2D, K.Key_Delete.value: 0x2E, K.Key_Home.value: 0x24,
        K.Key_End.value: 0x23, K.Key_PageUp.value: 0x21, K.Key_PageDown.value: 0x22,
        K.Key_Left.value: 0x25, K.Key_Up.value: 0x26, K.Key_Right.value: 0x27,
        K.Key_Down.value: 0x28, K.Key_Pause.value: 0x13, K.Key_Print.value: 0x2C,
        K.Key_ScrollLock.value: 0x91,
        K.Key_MediaPlay.value: 0xB3, K.Key_MediaPause.value: 0xB3,
        K.Key_MediaTogglePlayPause.value: 0xB3, K.Key_MediaStop.value: 0xB2,
        K.Key_MediaNext.value: 0xB0, K.Key_MediaPrevious.value: 0xB1,
        K.Key_Semicolon.value: 0xBA, K.Key_Equal.value: 0xBB, K.Key_Plus.value: 0xBB,
        K.Key_Comma.value: 0xBC, K.Key_Minus.value: 0xBD, K.Key_Period.value: 0xBE,
        K.Key_Slash.value: 0xBF, K.Key_QuoteLeft.value: 0xC0, K.Key_BracketLeft.value: 0xDB,
        K.Key_Backslash.value: 0xDC, K.Key_BracketRight.value: 0xDD, K.Key_Apostrophe.value: 0xDE,
    })
    return t


def _keysym_table():
    t = {}
    for i in range(35):
        t[K.Key_F1.value + i] = f"F{i + 1}"
    for i in range(26):
        t[K.Key_A.value + i] = chr(ord("a") + i)
    for i in range(10):
        t[K.Key_0.value + i] = str(i)
    t.update({
        K.Key_Space.value: "space", K.Key_Escape.value: "Escape", K.Key_Tab.value: "Tab",
        K.Key_Backspace.value: "BackSpace", K.Key_Return.value: "Return", K.Key_Enter.value: "KP_Enter",
        K.Key_Insert.value: "Insert", K.Key_Delete.value: "Delete", K.Key_Home.value: "Home",
        K.Key_End.value: "End", K.Key_PageUp.value: "Page_Up", K.Key_PageDown.value: "Page_Down",
        K.Key_Left.value: "Left", K.Key_Up.value: "Up", K.Key_Right.value: "Right", K.Key_Down.value: "Down",
        K.Key_Pause.value: "Pause", K.Key_Print.value: "Print", K.Key_ScrollLock.value: "Scroll_Lock",
        K.Key_MediaPlay.value: "XF86AudioPlay", K.Key_MediaTogglePlayPause.value: "XF86AudioPlay",
        K.Key_MediaPause.value: "XF86AudioPause", K.Key_MediaStop.value: "XF86AudioStop",
        K.Key_MediaNext.value: "XF86AudioNext", K.Key_MediaPrevious.value: "XF86AudioPrev",
        K.Key_Semicolon.value: "semicolon", K.Key_Equal.value: "equal", K.Key_Plus.value: "plus",
        K.Key_Comma.value: "comma", K.Key_Minus.value: "minus", K.Key_Period.value: "period",
        K.Key_Slash.value: "slash", K.Key_QuoteLeft.value: "grave", K.Key_BracketLeft.value: "bracketleft",
        K.Key_Backslash.value: "backslash", K.Key_BracketRight.value: "bracketright",
        K.Key_Apostrophe.value: "apostrophe",
    })
    return t


_VK = None
_KEYSYM = None


def windows_hotkey(seq: str):
    """Qt key sequence -> (RegisterHotKey modifiers, virtual key), or None if it can't be mapped."""
    global _VK
    parts = _key_parts(seq)
    if parts is None:
        return None
    if _VK is None:
        _VK = _vk_table()
    key, mods = parts
    vk = _VK.get(key.value)
    if vk is None:
        return None
    flags = 0
    for qt_mod, win_mod in WIN_MOD.items():
        if mods & qt_mod:
            flags |= win_mod
    return flags, vk


def portal_trigger(seq: str):
    """Qt key sequence -> XDG shortcut trigger such as 'CTRL+ALT+p', or None."""
    global _KEYSYM
    parts = _key_parts(seq)
    if parts is None:
        return None
    if _KEYSYM is None:
        _KEYSYM = _keysym_table()
    key, mods = parts
    sym = _KEYSYM.get(key.value)
    if sym is None:
        return None
    names = [name for qt_mod, name in ((M.ControlModifier, "CTRL"), (M.AltModifier, "ALT"),
                                       (M.ShiftModifier, "SHIFT"), (M.MetaModifier, "LOGO"))
             if mods & qt_mod]
    return "+".join(names + [sym])


def _native(seq: str) -> str:
    return QKeySequence(seq).toString(QKeySequence.SequenceFormat.NativeText) or seq


# --------------------------------------------------------------------------
# Front end used by the app
# --------------------------------------------------------------------------

class GlobalKeys(QObject):
    """Picks the right backend for this system and keeps it in sync with the settings."""

    triggered = Signal(str)   # action id (also "play", "pause", "show", "quit" from MPRIS)
    message = Signal(str)     # something worth showing in the status bar

    def __init__(self, labels: dict, parent=None):
        super().__init__(parent)
        self.labels = labels
        self.binds, self.flags = {}, {}
        self.media = False
        self.active = False
        self.announce = False
        self.status = ""
        self._backend = None
        try:
            if sys.platform == "win32":
                self._backend = _WinHotkeys(self)
            elif is_wsl():
                exe = _find_powershell()
                if exe:
                    self._backend = _WslHotkeys(self, exe)
                else:
                    self.status = ("Windows interop isn't available in this WSL setup, so global keys "
                                   "can't be registered.")
            elif sys.platform.startswith("linux"):
                self._backend = _LinuxDBus(self)
        except Exception as exc:
            logging.warning("Global keys unavailable: %s", exc)
            self.status = f"Global keys aren't available: {exc}"
            self._backend = None

    @property
    def kind(self) -> str:
        if self._backend is None:
            return "none"
        return self._backend.kind

    def configure(self, binds: dict, flags: dict, media: bool, announce: bool = False):
        self.binds, self.flags, self.media = dict(binds), dict(flags), bool(media)
        self.announce = announce
        if self._backend is not None:
            self._backend.update()

    def set_active(self, active: bool):
        """Reading or paused. Windows only takes the media keys while this is true."""
        if active != self.active:
            self.active = active
            if self._backend is not None:
                self._backend.update()

    def update_player(self, state: str, title: str, can_skip: bool):
        if self._backend is not None:
            self._backend.update_player(state, title, can_skip)

    def shutdown(self):
        if self._backend is not None:
            try:
                self._backend.shutdown()
            except Exception:
                logging.exception("Shutting down global keys")
            self._backend = None

    def wanted(self):
        """[(action, key sequence)] for the keybinds marked global."""
        return [(a, self.binds[a]) for a in ACTION_IDS if self.flags.get(a) and self.binds.get(a)]

    def note(self) -> str:
        """Explanation for the Keybinds dialog."""
        kind = self.kind
        if kind == "windows":
            text = ("Global keys work in every program while Piper Reader is open, and other programs "
                    "can't use those keys meanwhile. The media keys are only taken while it's reading "
                    "or paused.")
        elif kind == "wsl":
            text = ("Global keys are registered with Windows, so they work in Windows programs too. "
                    "While Piper Reader is open other programs can't use those keys. The media keys "
                    "are only taken while it's reading or paused.")
        elif kind == "linux":
            text = ("Global keys go through your desktop's global shortcuts (GNOME 48 or newer, KDE "
                    "Plasma). It may ask you to allow them, and you can change them later in its "
                    "keyboard settings. Media keys work through the desktop's media controls.\n"
                    "If your desktop can't do this, add a custom shortcut in its keyboard settings "
                    "that runs:  piper-reader --play-pause  (or --rewind, --next, --stop).")
        else:
            text = "Global keys aren't available here, so keys only work while Piper Reader is focused."
        if self.status:
            text += "\n\n" + self.status
        return text

    def _say(self, text: str, always: bool = False):
        self.status = text
        if always or self.announce:
            self.message.emit(text)


# --------------------------------------------------------------------------
# Windows and WSL: RegisterHotKey
# --------------------------------------------------------------------------

class _HotkeyBackend:
    """Shared logic for the two RegisterHotKey based backends."""

    MEDIA_BASE = 100

    def __init__(self, owner: GlobalKeys):
        self.owner = owner
        self._actions = {}      # hotkey id -> (action, key sequence or None for media keys)
        self._reported = set()

    def update(self):
        o = self.owner
        want, actions = {}, {}
        for action, seq in o.wanted():
            parts = windows_hotkey(seq)
            if parts is None:
                o._say(f"{_native(seq)} can't be used as a global key, so {o.labels[action]} only "
                       "works while Piper Reader is focused.", always=o.announce)
                continue
            n = ACTION_IDS.index(action) + 1
            want[n], actions[n] = parts, (action, seq)
        if o.media and o.active:
            taken = set(want.values())
            for i, (vk, action) in enumerate(VK_MEDIA.items()):
                if (0, vk) not in taken:
                    want[self.MEDIA_BASE + i] = (0, vk)
                    actions[self.MEDIA_BASE + i] = (action, None)
        self._actions = actions
        self._apply(want)

    def update_player(self, state, title, can_skip):
        pass

    def _hotkey(self, hk_id: int):
        entry = self._actions.get(hk_id)
        if entry is not None:
            self.owner.triggered.emit(entry[0])

    def _failed(self, hk_id: int, error: int):
        entry = self._actions.get(hk_id)
        if entry is None:
            return
        action, seq = entry
        if seq is None:
            logging.info("Media key %s is taken by another program (error %s)", hk_id, error)
            return
        key = (hk_id, seq)
        if key in self._reported:
            return
        self._reported.add(key)
        self.owner._say(f"{_native(seq)} is already used by another program, so {self.owner.labels[action]} "
                        "only works while Piper Reader is focused.", always=True)

    def _apply(self, want: dict):
        raise NotImplementedError


class _WinHotkeys(_HotkeyBackend):
    kind = "windows"
    WM_HOTKEY = 0x0312
    WM_APP = 0x8000
    WM_QUIT = 0x0012

    def __init__(self, owner):
        super().__init__(owner)
        import ctypes
        from ctypes import wintypes

        class MSG(ctypes.Structure):
            _fields_ = [("hwnd", wintypes.HWND), ("message", wintypes.UINT), ("wParam", wintypes.WPARAM),
                        ("lParam", wintypes.LPARAM), ("time", wintypes.DWORD), ("pt", wintypes.POINT),
                        ("lPrivate", wintypes.DWORD)]

        self._ct, self._MSG = ctypes, MSG
        u = ctypes.WinDLL("user32", use_last_error=True)
        u.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
        u.RegisterHotKey.restype = wintypes.BOOL
        u.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
        u.UnregisterHotKey.restype = wintypes.BOOL
        u.GetMessageW.argtypes = [ctypes.POINTER(MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        u.GetMessageW.restype = wintypes.BOOL
        u.PeekMessageW.argtypes = [ctypes.POINTER(MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT]
        u.PeekMessageW.restype = wintypes.BOOL
        u.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        u.PostThreadMessageW.restype = wintypes.BOOL
        self._u = u
        self._k = ctypes.WinDLL("kernel32")
        self._lock = threading.Lock()
        self._want = {}
        self._tid = None
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, name="global-keys", daemon=True)
        self._thread.start()
        self._ready.wait(2.0)

    def _apply(self, want):
        with self._lock:
            self._want = dict(want)
        if self._tid:
            self._u.PostThreadMessageW(self._tid, self.WM_APP, 0, 0)

    def _run(self):
        msg = self._MSG()
        ref = self._ct.byref(msg)
        self._u.PeekMessageW(ref, None, 0, 0, 0)    # makes sure this thread has a message queue
        self._tid = self._k.GetCurrentThreadId()
        self._ready.set()
        current = self._sync({})
        try:
            while True:
                r = self._u.GetMessageW(ref, None, 0, 0)
                if r == 0 or r == -1:
                    break
                if msg.message == self.WM_HOTKEY:
                    self._hotkey(int(msg.wParam))
                elif msg.message == self.WM_APP:
                    current = self._sync(current)
        finally:
            for hk_id in current:
                self._u.UnregisterHotKey(None, hk_id)

    def _sync(self, current):
        with self._lock:
            want = dict(self._want)
        for hk_id, parts in list(current.items()):
            if want.get(hk_id) != parts:
                self._u.UnregisterHotKey(None, hk_id)
                del current[hk_id]
        for hk_id, (mods, vk) in want.items():
            if hk_id in current:
                continue
            if self._u.RegisterHotKey(None, hk_id, mods | MOD_NOREPEAT, vk):
                current[hk_id] = (mods, vk)
            else:
                self._failed(hk_id, self._ct.get_last_error())
        return current

    def shutdown(self):
        if self._tid:
            self._u.PostThreadMessageW(self._tid, self.WM_QUIT, 0, 0)
        self._thread.join(1.0)


WSL_HELPER = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class PiperReaderKeys {
    [StructLayout(LayoutKind.Sequential)]
    public struct MSG { public IntPtr hwnd; public uint message; public UIntPtr wParam; public IntPtr lParam; public uint time; public int x; public int y; }
    [DllImport("user32.dll", SetLastError = true)] public static extern bool RegisterHotKey(IntPtr hWnd, int id, uint mods, uint vk);
    [DllImport("user32.dll")] public static extern bool UnregisterHotKey(IntPtr hWnd, int id);
    [DllImport("user32.dll")] public static extern int GetMessageW(out MSG msg, IntPtr hWnd, uint min, uint max);
    [DllImport("user32.dll")] public static extern UIntPtr SetTimer(IntPtr hWnd, UIntPtr id, uint ms, IntPtr fn);
}
'@
$reader = New-Object System.IO.StreamReader([Console]::OpenStandardInput())
$out = [Console]::Out
$pending = $reader.ReadLineAsync()
[void][PiperReaderKeys]::SetTimer([IntPtr]::Zero, [UIntPtr]::Zero, 100, [IntPtr]::Zero)
$out.WriteLine('ready'); $out.Flush()
$msg = New-Object PiperReaderKeys+MSG
while ([PiperReaderKeys]::GetMessageW([ref]$msg, [IntPtr]::Zero, 0, 0) -gt 0) {
    if ($msg.message -eq 0x0312) {
        $out.WriteLine('hk ' + $msg.wParam); $out.Flush()
    } elseif ($msg.message -eq 0x0113) {
        while ($pending.IsCompleted) {
            $line = $pending.Result
            if ($null -eq $line) { exit 0 }
            $p = $line.Split(' ')
            if ($p[0] -eq 'add') {
                $ok = [PiperReaderKeys]::RegisterHotKey([IntPtr]::Zero, [int]$p[1], [uint32]$p[2], [uint32]$p[3])
                if (-not $ok) {
                    $err = [Runtime.InteropServices.Marshal]::GetLastWin32Error()
                    $out.WriteLine("fail $($p[1]) $err"); $out.Flush()
                }
            } elseif ($p[0] -eq 'del') {
                [void][PiperReaderKeys]::UnregisterHotKey([IntPtr]::Zero, [int]$p[1])
            } elseif ($p[0] -eq 'quit') {
                exit 0
            }
            $pending = $reader.ReadLineAsync()
        }
    }
}
"""


def _find_powershell():
    found = shutil.which("powershell.exe")
    if found:
        return found
    for p in ("/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe",):
        if os.path.exists(p):
            return p
    return None


class _WslHotkeys(_HotkeyBackend):
    """RegisterHotKey done by powershell.exe on the Windows side; talks over stdin/stdout."""

    kind = "wsl"

    def __init__(self, owner, exe):
        super().__init__(owner)
        self._lock = threading.Lock()
        self._current = {}
        encoded = base64.b64encode(WSL_HELPER.encode("utf-16-le")).decode("ascii")
        cwd = "/mnt/c" if os.path.isdir("/mnt/c") else None   # Windows tools dislike \\wsl$ folders
        self._proc = subprocess.Popen(
            [exe, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-EncodedCommand", encoded],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=cwd,
            text=True, encoding="utf-8", errors="replace", bufsize=1)
        threading.Thread(target=self._read_out, name="global-keys", daemon=True).start()
        threading.Thread(target=self._read_err, name="global-keys-err", daemon=True).start()

    def _send(self, lines):
        if not lines or self._proc.poll() is not None:
            return
        try:
            self._proc.stdin.write("".join(line + "\n" for line in lines))
            self._proc.stdin.flush()
        except OSError as exc:
            logging.warning("Global key helper stopped: %s", exc)

    def _apply(self, want):
        lines = []
        with self._lock:
            for hk_id, parts in list(self._current.items()):
                if want.get(hk_id) != parts:
                    lines.append(f"del {hk_id}")
                    del self._current[hk_id]
            for hk_id, (mods, vk) in want.items():
                if hk_id not in self._current:
                    lines.append(f"add {hk_id} {mods | MOD_NOREPEAT} {vk}")
                    self._current[hk_id] = (mods, vk)
        self._send(lines)

    def _read_out(self):
        for line in self._proc.stdout:
            parts = line.split()
            try:
                if parts[:1] == ["hk"]:
                    self._hotkey(int(parts[1]))
                elif parts[:1] == ["fail"]:
                    hk_id = int(parts[1])
                    with self._lock:
                        self._current.pop(hk_id, None)
                    self._failed(hk_id, int(parts[2]))
            except (IndexError, ValueError):
                pass
        code = self._proc.wait()
        if code not in (0, None) and not getattr(self, "_closing", False):
            self.owner._say(f"The Windows helper for global keys stopped (exit code {code}), so keys "
                            "only work while Piper Reader is focused.", always=True)

    def _read_err(self):
        for line in self._proc.stderr:
            line = line.strip()
            if line and not line.startswith(("#< CLIXML", "<Objs")):
                logging.warning("Global key helper: %s", line)

    def shutdown(self):
        self._closing = True
        self._send(["quit"])
        try:
            self._proc.stdin.close()
        except OSError:
            pass
        try:
            self._proc.wait(1.5)
        except subprocess.TimeoutExpired:
            self._proc.kill()


# --------------------------------------------------------------------------
# Linux: MPRIS and the GlobalShortcuts portal, over D-Bus
# --------------------------------------------------------------------------

MPRIS_NAME = "org.mpris.MediaPlayer2.PiperReader"
MPRIS_PATH = "/org/mpris/MediaPlayer2"
ROOT_IFACE = "org.mpris.MediaPlayer2"
PLAYER_IFACE = "org.mpris.MediaPlayer2.Player"
PROPS_IFACE = "org.freedesktop.DBus.Properties"
PORTAL_BUS = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
GS_IFACE = "org.freedesktop.portal.GlobalShortcuts"
TRACK_BASE = "/io/github/Snowblind019/PiperReader/line"

PLAYER_METHODS = {"PlayPause": "play_pause", "Play": "play", "Pause": "pause", "Stop": "stop",
                  "Next": "next_line", "Previous": "rewind_line"}
ROOT_METHODS = {"Raise": "show", "Quit": "quit"}

INTROSPECT = """<!DOCTYPE node PUBLIC "-//freedesktop//DTD D-BUS Object Introspection 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/introspect.dtd">
<node>
  <interface name="org.freedesktop.DBus.Introspectable">
    <method name="Introspect"><arg name="xml" type="s" direction="out"/></method>
  </interface>
  <interface name="org.freedesktop.DBus.Properties">
    <method name="Get"><arg type="s" direction="in"/><arg type="s" direction="in"/><arg type="v" direction="out"/></method>
    <method name="GetAll"><arg type="s" direction="in"/><arg type="a{sv}" direction="out"/></method>
    <method name="Set"><arg type="s" direction="in"/><arg type="s" direction="in"/><arg type="v" direction="in"/></method>
    <signal name="PropertiesChanged"><arg type="s"/><arg type="a{sv}"/><arg type="as"/></signal>
  </interface>
  <interface name="org.mpris.MediaPlayer2">
    <method name="Raise"/><method name="Quit"/>
    <property name="CanQuit" type="b" access="read"/>
    <property name="CanRaise" type="b" access="read"/>
    <property name="HasTrackList" type="b" access="read"/>
    <property name="Identity" type="s" access="read"/>
    <property name="DesktopEntry" type="s" access="read"/>
    <property name="SupportedUriSchemes" type="as" access="read"/>
    <property name="SupportedMimeTypes" type="as" access="read"/>
  </interface>
  <interface name="org.mpris.MediaPlayer2.Player">
    <method name="Next"/><method name="Previous"/><method name="Pause"/><method name="PlayPause"/>
    <method name="Stop"/><method name="Play"/>
    <method name="Seek"><arg type="x" direction="in"/></method>
    <method name="SetPosition"><arg type="o" direction="in"/><arg type="x" direction="in"/></method>
    <method name="OpenUri"><arg type="s" direction="in"/></method>
    <signal name="Seeked"><arg type="x"/></signal>
    <property name="PlaybackStatus" type="s" access="read"/>
    <property name="Rate" type="d" access="readwrite"/>
    <property name="Metadata" type="a{sv}" access="read"/>
    <property name="Volume" type="d" access="readwrite"/>
    <property name="Position" type="x" access="read"/>
    <property name="MinimumRate" type="d" access="read"/>
    <property name="MaximumRate" type="d" access="read"/>
    <property name="CanGoNext" type="b" access="read"/>
    <property name="CanGoPrevious" type="b" access="read"/>
    <property name="CanPlay" type="b" access="read"/>
    <property name="CanPause" type="b" access="read"/>
    <property name="CanSeek" type="b" access="read"/>
    <property name="CanControl" type="b" access="read"/>
  </interface>
</node>
"""


class _LinuxDBus:
    """One background thread owning a D-Bus connection: serves MPRIS, drives the portal."""

    kind = "linux"

    def __init__(self, owner: GlobalKeys):
        import jeepney  # noqa: F401  (ImportError tells the caller it's not installed)
        from jeepney.io.blocking import open_dbus_connection

        self.owner = owner
        self.conn = open_dbus_connection(bus="SESSION")
        self._lock = threading.Lock()
        self._wake_r, self._wake_w = os.pipe()
        os.set_blocking(self._wake_r, False)
        self._running = True
        self._pending = {}           # reply serial -> (on_reply, on_error)
        self._responses = {}         # request object path -> callback(code, results)
        self._root = {
            "CanQuit": ("b", True), "CanRaise": ("b", True), "HasTrackList": ("b", False),
            "Identity": ("s", APP_NAME), "DesktopEntry": ("s", DESKTOP_ID),
            "SupportedUriSchemes": ("as", []), "SupportedMimeTypes": ("as", []),
        }
        self._player = {
            "PlaybackStatus": ("s", "Stopped"), "Rate": ("d", 1.0), "Volume": ("d", 1.0),
            "Metadata": ("a{sv}", self._metadata(0, APP_NAME)), "Position": ("x", 0),
            "MinimumRate": ("d", 1.0), "MaximumRate": ("d", 1.0),
            "CanGoNext": ("b", False), "CanGoPrevious": ("b", False), "CanPlay": ("b", True),
            "CanPause": ("b", True), "CanSeek": ("b", False), "CanControl": ("b", True),
        }
        self._changed = set()
        self._want_mpris = False
        self._own_mpris = False      # True, False or "pending"
        self._track = 0
        self._last_title = None
        # portal state
        self._portal = "unknown"     # unknown, starting, ready, missing
        self._session = None
        self._bound = None           # [(action, trigger)] currently bound
        self._binding = False
        self._sender = self.conn.unique_name.lstrip(":").replace(".", "_")
        self._thread = threading.Thread(target=self._run, name="dbus", daemon=True)
        self._thread.start()

    # ---- called from the Qt thread ----

    def update(self):
        self._wake()

    def update_player(self, state, title, can_skip):
        status = {"playing": "Playing", "paused": "Paused"}.get(state, "Stopped")
        title = title or APP_NAME
        with self._lock:
            if title != self._last_title:
                self._last_title = title
                self._track += 1
                self._set("Metadata", ("a{sv}", self._metadata(self._track, title)))
            self._set("PlaybackStatus", ("s", status))
            self._set("CanGoNext", ("b", bool(can_skip)))
            self._set("CanGoPrevious", ("b", bool(can_skip)))
        self._wake()

    def shutdown(self):
        self._running = False
        self._wake()
        self._thread.join(1.0)
        try:
            self.conn.close()
        except Exception:
            pass

    # ---- helpers ----

    @staticmethod
    def _metadata(track, title):
        return {
            "mpris:trackid": ("o", f"{TRACK_BASE}/{track}"),
            "xesam:title": ("s", title[:200]),
            "xesam:artist": ("as", [APP_NAME]),
        }

    def _set(self, name, value):
        if self._player.get(name) != value:
            self._player[name] = value
            self._changed.add(name)

    def _wake(self):
        try:
            os.write(self._wake_w, b"x")
        except OSError:
            pass

    def _call(self, msg, on_reply=None, on_error=None):
        serial = next(self.conn.outgoing_serial)
        self._pending[serial] = (on_reply, on_error)
        self.conn.send(msg, serial=serial)

    def _await_response(self, token, callback):
        path = f"{PORTAL_PATH}/request/{self._sender}/{token}"
        self._responses[path] = callback

    # ---- thread ----

    def _run(self):
        sel = selectors.DefaultSelector()
        sel.register(self.conn.sock, selectors.EVENT_READ)
        sel.register(self._wake_r, selectors.EVENT_READ)
        while self._running:
            try:
                try:
                    msg = self.conn.receive(timeout=0)
                except TimeoutError:
                    msg = None
                if msg is not None:
                    self._dispatch(msg)
                    continue
                self._housekeeping()
                sel.select()
                try:
                    os.read(self._wake_r, 4096)
                except BlockingIOError:
                    pass
            except (ConnectionError, OSError) as exc:
                if self._running:
                    logging.warning("D-Bus connection lost: %s", exc)
                return
            except Exception:
                logging.exception("D-Bus handler error")

    def _housekeeping(self):
        from jeepney import DBusAddress, new_signal

        o = self.owner
        # MPRIS name, following the media keys setting
        want = bool(o.media)
        if want != self._want_mpris or (want and self._own_mpris is False):
            self._want_mpris = want
            self._mpris_name(want)
        # property changes
        with self._lock:
            changed = {n: self._player[n] for n in self._changed}
            self._changed.clear()
        if changed and self._own_mpris is True:
            emitter = DBusAddress(MPRIS_PATH, interface=PROPS_IFACE)
            self.conn.send(new_signal(emitter, "PropertiesChanged", "sa{sv}as", (PLAYER_IFACE, changed, [])))
        # global shortcuts
        self._portal_sync()

    def _mpris_name(self, want):
        from jeepney import message_bus

        if want and self._own_mpris is False:
            self._own_mpris = "pending"

            def got(msg):
                # 1 primary owner, 4 already owner. Otherwise someone else has it: don't retry.
                self._own_mpris = True if msg.body[0] in (1, 4) else None
                if self._own_mpris is None:
                    logging.info("Another program owns %s", MPRIS_NAME)

            def failed(msg):
                self._own_mpris = None   # don't retry
            self._call(message_bus.RequestName(MPRIS_NAME, 4), got, failed)   # 4 = do not queue
        elif not want and self._own_mpris is True:
            self._own_mpris = False
            self._call(message_bus.ReleaseName(MPRIS_NAME))

    def _dispatch(self, msg):
        from jeepney import HeaderFields, MessageType

        h = msg.header
        if h.message_type in (MessageType.method_return, MessageType.error):
            cbs = self._pending.pop(h.fields.get(HeaderFields.reply_serial), None)
            if cbs is not None:
                cb = cbs[0] if h.message_type == MessageType.method_return else cbs[1]
                if cb is not None:
                    cb(msg)
                elif h.message_type == MessageType.error:
                    logging.info("D-Bus error: %s %s", h.fields.get(HeaderFields.error_name), msg.body)
        elif h.message_type == MessageType.method_call:
            self._handle_call(msg)
        elif h.message_type == MessageType.signal:
            self._handle_signal(msg)

    def _reply(self, msg, signature=None, body=()):
        from jeepney import new_method_return

        if not (msg.header.flags & 1):   # NO_REPLY_EXPECTED
            self.conn.send(new_method_return(msg, signature, body))

    def _error(self, msg, name, text):
        from jeepney import new_error

        if not (msg.header.flags & 1):
            self.conn.send(new_error(msg, name, "s", (text,)))

    def _handle_call(self, msg):
        from jeepney import HeaderFields

        f = msg.header.fields
        path, iface, member = f.get(HeaderFields.path), f.get(HeaderFields.interface), f.get(HeaderFields.member)
        if iface == "org.freedesktop.DBus.Peer":
            if member == "Ping":
                return self._reply(msg)
            if member == "GetMachineId":
                try:
                    mid = Path("/etc/machine-id").read_text().strip()
                except OSError:
                    mid = ""
                return self._reply(msg, "s", (mid,))
        if path != MPRIS_PATH:
            children = {"/": "org", "/org": "mpris", "/org/mpris": "MediaPlayer2"}
            if member == "Introspect" and path in children:
                return self._reply(msg, "s", (f'<node><node name="{children[path]}"/></node>',))
            return self._error(msg, "org.freedesktop.DBus.Error.UnknownObject", f"No object at {path}")
        if member == "Introspect" and iface in (None, "org.freedesktop.DBus.Introspectable"):
            return self._reply(msg, "s", (INTROSPECT,))
        if iface == PROPS_IFACE or (iface is None and member in ("Get", "GetAll", "Set")):
            return self._properties(msg, member)
        if member in PLAYER_METHODS and iface in (None, PLAYER_IFACE):
            self._reply(msg)
            return self.owner.triggered.emit(PLAYER_METHODS[member])
        if member in ROOT_METHODS and iface in (None, ROOT_IFACE):
            self._reply(msg)
            return self.owner.triggered.emit(ROOT_METHODS[member])
        if member in ("Seek", "SetPosition", "OpenUri") and iface in (None, PLAYER_IFACE):
            return self._reply(msg)
        self._error(msg, "org.freedesktop.DBus.Error.UnknownMethod", f"Unknown method {member}")

    def _properties(self, msg, member):
        with self._lock:
            tables = {ROOT_IFACE: dict(self._root), PLAYER_IFACE: dict(self._player)}
        if member == "Get":
            iface, name = msg.body[0], msg.body[1]
            value = tables.get(iface, {}).get(name)
            if value is None:
                return self._error(msg, "org.freedesktop.DBus.Error.UnknownProperty", f"No property {name}")
            return self._reply(msg, "v", (value,))
        if member == "GetAll":
            return self._reply(msg, "a{sv}", (tables.get(msg.body[0], {}),))
        if member == "Set":
            return self._reply(msg)   # Rate and Volume are fixed here
        self._error(msg, "org.freedesktop.DBus.Error.UnknownMethod", f"Unknown method {member}")

    def _handle_signal(self, msg):
        from jeepney import HeaderFields

        f = msg.header.fields
        iface, member, path = f.get(HeaderFields.interface), f.get(HeaderFields.member), f.get(HeaderFields.path)
        if iface == "org.freedesktop.portal.Request" and member == "Response":
            cb = self._responses.pop(path, None)
            if cb is not None:
                code, results = msg.body
                cb(code, results)
        elif iface == GS_IFACE and member == "Activated":
            session, shortcut = msg.body[0], msg.body[1]
            if session == self._session and shortcut in ACTION_IDS:
                self.owner.triggered.emit(shortcut)

    # ---- GlobalShortcuts portal ----

    def _wanted_triggers(self):
        out = []
        for action, seq in self.owner.wanted():
            trig = portal_trigger(seq)
            if trig:
                out.append((action, trig))
        return out

    def _portal_sync(self):
        # States: unknown (not tried yet), starting, ready (session open), idle (no session
        # needed right now), missing (the desktop doesn't offer the portal).
        if self._portal in ("starting", "missing") or self._binding:
            return
        wanted = self._wanted_triggers()
        if self._portal == "unknown":
            if wanted:
                self._portal_start()
        elif self._portal == "idle":
            if wanted:
                self._portal = "starting"
                self._create_session()
        elif self._bound is None:
            if wanted:
                self._portal_bind(wanted)
        elif wanted != self._bound:
            # A session binds its shortcuts once, so start over with a fresh one.
            self._close_session()
            if wanted:
                self._portal = "starting"
                self._create_session()
            else:
                self._portal = "idle"

    def _close_session(self):
        from jeepney import DBusAddress, new_method_call

        if self._session:
            session = DBusAddress(self._session, bus_name=PORTAL_BUS, interface="org.freedesktop.portal.Session")
            self._call(new_method_call(session, "Close"))
        self._session, self._bound = None, None

    def _portal_start(self):
        from jeepney import DBusAddress, MatchRule, Properties, message_bus, new_method_call

        self._portal = "starting"
        portal = DBusAddress(PORTAL_PATH, bus_name=PORTAL_BUS, interface=GS_IFACE)
        registry = DBusAddress(PORTAL_PATH, bus_name=PORTAL_BUS, interface="org.freedesktop.host.portal.Registry")

        def missing(msg):
            self._portal = "missing"
            self.owner._say("Your desktop doesn't offer global shortcuts, so the keybinds only work while "
                            "Piper Reader is focused. Media keys still work. To use other keys, add a "
                            "custom shortcut in your desktop's keyboard settings that runs "
                            "piper-reader --play-pause (or --rewind, --next, --stop).")

        def have_version(msg):
            self._call(message_bus.AddMatch(MatchRule(
                type="signal", interface="org.freedesktop.portal.Request", member="Response",
                path_namespace=f"{PORTAL_PATH}/request/{self._sender}")))
            self._call(message_bus.AddMatch(MatchRule(type="signal", interface=GS_IFACE, path=PORTAL_PATH)))
            self._create_session()

        def registered(_msg):
            self._call(Properties(portal).get("version"), have_version, missing)

        # Tell the portal which app this is, so its settings show Piper Reader by name. This has to
        # come before any other portal call. It fails harmlessly when the desktop already knows.
        self._call(new_method_call(registry, "Register", "sa{sv}", (DESKTOP_ID, {})), registered, registered)

    def _create_session(self):
        from jeepney import DBusAddress, new_method_call

        portal = DBusAddress(PORTAL_PATH, bus_name=PORTAL_BUS, interface=GS_IFACE)
        token = "piper_" + secrets.token_hex(6)

        def created(code, results):
            if code != 0 or "session_handle" not in results:
                self._portal = "missing"
                self.owner._say("The desktop didn't start a global shortcuts session, so the keybinds "
                                "only work while Piper Reader is focused.")
                return
            self._session = results["session_handle"][1]
            self._portal = "ready"
            self._wake()

        def failed(msg):
            self._portal = "missing"
            logging.info("CreateSession failed: %s", msg.body)

        self._await_response(token, created)
        self._call(new_method_call(portal, "CreateSession", "a{sv}", (
            {"handle_token": ("s", token), "session_handle_token": ("s", "piper_session_" + secrets.token_hex(4))},
        )), None, failed)

    def _portal_bind(self, wanted):
        from jeepney import DBusAddress, new_method_call

        portal = DBusAddress(PORTAL_PATH, bus_name=PORTAL_BUS, interface=GS_IFACE)
        self._binding = True
        token = "piper_" + secrets.token_hex(6)
        labels = self.owner.labels

        def bound(code, results):
            self._binding = False
            self._bound = wanted
            if code == 0:
                got = results.get("shortcuts", ("a(sa{sv})", []))[1]
                parts = []
                for sid, info in got:
                    desc = info.get("trigger_description", ("s", ""))[1]
                    if sid in labels:
                        parts.append(f"{labels[sid]}: {desc or 'not assigned'}")
                text = "Global keys are set up"
                if parts:
                    text += " (" + ", ".join(parts) + ")"
                self.owner._say(text + ".")
            elif code == 1:
                self.owner._say("Global shortcuts weren't allowed, so the keybinds only work while "
                                "Piper Reader is focused.", always=True)
            else:
                self.owner._say("The desktop couldn't set up the global shortcuts.", always=True)
            self._wake()

        def failed(msg):
            self._binding = False
            self._bound = wanted
            logging.info("BindShortcuts failed: %s", msg.body)
            self.owner._say("The desktop couldn't set up the global shortcuts.")

        shortcuts = [(action, {"description": ("s", labels[action]), "preferred_trigger": ("s", trig)})
                     for action, trig in wanted]
        self._await_response(token, bound)
        self._call(new_method_call(portal, "BindShortcuts", "oa(sa{sv})sa{sv}", (
            self._session, shortcuts, "", {"handle_token": ("s", token)},
        )), None, failed)
