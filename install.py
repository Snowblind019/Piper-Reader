#!/usr/bin/env python3
"""
Piper Reader installer. Installs it for your user only, no admin rights needed.

  Windows:  double-click install.py, or run:  py install.py
  Linux:    python3 install.py     (Fedora, Ubuntu, WSL and others)

Afterwards Piper Reader is in the Start Menu (Windows) or the app menu
(Linux), and it starts. Run it again to update: your settings and voice stay.

Options:
  --uninstall          remove Piper Reader
  --no-launch          don't start Piper Reader at the end
  --windows-shortcut   WSL only: also add it to the Windows Start Menu
"""

from __future__ import annotations

import base64
import getpass
import os
import platform
import re
import shutil
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path

APP_NAME = "Piper Reader"
DESKTOP_ID = "io.github.Snowblind019.PiperReader"
VERSION = "1.1.0"
HERE = Path(__file__).resolve().parent
APP_FILES = ["piper_reader.py", "global_keys.py", "piper_reader.ico", "requirements.txt",
             "README.md", "install.py", "uninstall.ps1"]
LAUNCHER_MARK = "# Piper Reader launcher, written by install.py"
WINDOWS = sys.platform == "win32"
WSL = sys.platform.startswith("linux") and (bool(os.environ.get("WSL_DISTRO_NAME"))
                                            or "microsoft" in platform.release().lower())


class InstallError(Exception):
    pass


def say(msg=""):
    print(msg, flush=True)


def run(cmd, **kw):
    say("  > " + " ".join(str(c) for c in cmd))
    result = subprocess.run([str(c) for c in cmd], **kw)
    if result.returncode != 0:
        raise InstallError(f"This step failed (exit code {result.returncode}): {' '.join(map(str, cmd))}")
    return result


def works(cmd) -> bool:
    try:
        return subprocess.run([str(c) for c in cmd], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL).returncode == 0
    except OSError:
        return False


def ask(question: str) -> bool:
    try:
        return input(f"{question} (y/N) ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def powershell():
    if WINDOWS:
        return "powershell.exe"
    found = shutil.which("powershell.exe")
    if found:
        return found
    p = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
    return p if os.path.exists(p) else None


def run_powershell(script: str, capture=False) -> str:
    exe = powershell()
    if not exe:
        raise InstallError("PowerShell isn't available.")
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    cwd = "/mnt/c" if WSL and os.path.isdir("/mnt/c") else None
    result = subprocess.run([exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                             "-EncodedCommand", encoded], cwd=cwd, capture_output=True, text=True)
    if result.returncode != 0:
        raise InstallError("PowerShell step failed:\n" + (result.stderr or result.stdout).strip())
    return result.stdout.strip() if capture else ""


def ps_quote(value) -> str:
    return "'" + str(value).replace("'", "''") + "'"


# --------------------------------------------------------------------------
# Talking to a running Piper Reader
# --------------------------------------------------------------------------

def instance_name() -> str:
    try:
        user = getpass.getuser()
    except Exception:
        user = "user"
    return "PiperReader-" + re.sub(r"[^A-Za-z0-9_.-]", "_", user)


def send_command(command: str) -> bool:
    name = instance_name()
    try:
        if WINDOWS:
            with open(r"\\.\pipe" + "\\" + name, "wb", buffering=0) as pipe:
                pipe.write(command.encode() + b"\n")
        else:
            path = os.path.join(os.environ.get("TMPDIR") or "/tmp", name)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(1.0)
                s.connect(path)
                s.sendall(command.encode() + b"\n")
        return True
    except OSError:
        return False


def close_running_app():
    if not send_command("quit"):
        return
    say("Closing the Piper Reader that's open...")
    for _ in range(60):
        time.sleep(0.1)
        if not send_command("ping"):
            break
    time.sleep(0.5)


def windows_app_running(target: Path) -> bool:
    script = (f"$dir = {ps_quote(str(target) + chr(92))}\n"
              "@(Get-Process -Name python, pythonw -ErrorAction SilentlyContinue | Where-Object { "
              f"$_.Id -ne {os.getpid()} -and $_.Path -and "
              "$_.Path.StartsWith($dir, [StringComparison]::OrdinalIgnoreCase) }).Count")
    try:
        return run_powershell(script, capture=True).strip() not in ("", "0")
    except InstallError:
        return False


# --------------------------------------------------------------------------
# Shared steps
# --------------------------------------------------------------------------

def check_python():
    if sys.version_info < (3, 10):
        raise InstallError(f"Piper Reader needs Python 3.10 or newer. This is {platform.python_version()}.")


def base_python() -> str:
    return getattr(sys, "_base_executable", None) or sys.executable


def copy_files(target: Path):
    say(f"Copying the app to {target}")
    target.mkdir(parents=True, exist_ok=True)
    for name in APP_FILES:
        src = HERE / name
        if not src.is_file():
            if name in ("piper_reader.py", "global_keys.py", "requirements.txt"):
                raise InstallError(f"{name} is missing. Keep all the files from the download together.")
            continue
        dest = target / name
        if src.resolve() != dest.resolve():
            shutil.copy2(src, dest)


def ensure_venv(venv: Path, py: Path) -> Path:
    if py.exists() and works([py, "-c", "import sys"]):
        return py
    if venv.exists():
        say("The app's Python environment is broken, so it's being made again.")
        shutil.rmtree(venv)
    say("Making the app's own Python environment...")
    try:
        run([base_python(), "-m", "venv", venv])
    except InstallError:
        hint = ""
        if not WINDOWS and shutil.which("apt"):
            hint = "\n\nOn Ubuntu or Debian install it with:  sudo apt install python3-venv"
        raise InstallError("Python couldn't make a virtual environment." + hint) from None
    return py


def pip_install(py: Path, requirements: Path):
    say("Installing the packages it needs (a few minutes the first time)...")
    run([py, "-m", "pip", "install", "--disable-pip-version-check", "--upgrade", "-r", requirements])


def ico_frames(ico: Path):
    """PNG images inside the .ico, as {size: bytes}."""
    data = ico.read_bytes()
    _, _, count = struct.unpack("<HHH", data[:6])
    frames = {}
    for i in range(count):
        w, _h, _c, _r, _p, _bpp, size, offset = struct.unpack("<BBBBHHII", data[6 + 16 * i:22 + 16 * i])
        chunk = data[offset:offset + size]
        if chunk.startswith(b"\x89PNG"):
            frames[w or 256] = chunk
    return frames


# --------------------------------------------------------------------------
# Windows
# --------------------------------------------------------------------------

def windows_target() -> Path:
    return Path(os.environ["LOCALAPPDATA"]) / "Programs" / APP_NAME


def install_windows(args):
    import winreg

    target = windows_target()
    close_running_app()
    while windows_app_running(target):
        input("Piper Reader is still open. Close it, then press Enter ")
    copy_files(target)
    py = ensure_venv(target / ".venv", target / ".venv" / "Scripts" / "python.exe")
    pip_install(py, target / "requirements.txt")
    pyw = target / ".venv" / "Scripts" / "pythonw.exe"
    script = target / "piper_reader.py"
    icon = target / "piper_reader.ico"

    say("Adding it to the Start Menu...")
    run_powershell(f"""
$path = Join-Path ([Environment]::GetFolderPath('Programs')) {ps_quote(APP_NAME + '.lnk')}
$s = (New-Object -ComObject WScript.Shell).CreateShortcut($path)
$s.TargetPath = {ps_quote(pyw)}
$s.Arguments = {ps_quote('"' + str(script) + '"')}
$s.WorkingDirectory = {ps_quote(target)}
$s.IconLocation = {ps_quote(str(icon) + ',0')}
$s.Description = 'Read text out loud'
$s.Save()
""")

    say("Adding it to Settings > Apps...")
    size_kb = sum(f.stat().st_size for f in target.rglob("*") if f.is_file()) // 1024
    uninstall = (f'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "{target / "uninstall.ps1"}"')
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER,
                          r"Software\Microsoft\Windows\CurrentVersion\Uninstall\PiperReader") as key:
        for name, value in (("DisplayName", APP_NAME), ("DisplayVersion", VERSION),
                            ("DisplayIcon", str(icon)), ("InstallLocation", str(target)),
                            ("UninstallString", uninstall)):
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
        for name, value in (("NoModify", 1), ("NoRepair", 1), ("EstimatedSize", min(size_kb, 0xFFFFFFFF))):
            winreg.SetValueEx(key, name, 0, winreg.REG_DWORD, value)

    say()
    say(f"Done. {APP_NAME} is in the Start Menu.")
    if not args.no_launch:
        flags = 0x00000008 | 0x00000200   # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        subprocess.Popen([str(pyw), str(script)], cwd=str(target), creationflags=flags, close_fds=True)


def uninstall_windows():
    script = windows_target() / "uninstall.ps1"
    if not script.is_file():
        script = HERE / "uninstall.ps1"
    if not script.is_file():
        raise InstallError("uninstall.ps1 is missing. Use Settings > Apps > Installed apps instead.")
    # Run it in its own window and get out of the way, since it deletes the folder this may run from.
    subprocess.Popen(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
                     creationflags=0x00000010)   # CREATE_NEW_CONSOLE
    say("The uninstaller opened in its own window.")


def started_by_double_click() -> bool:
    try:
        import ctypes
        procs = (ctypes.c_uint * 8)()
        return ctypes.windll.kernel32.GetConsoleProcessList(procs, 8) <= 2
    except Exception:
        return False


# --------------------------------------------------------------------------
# Linux (Fedora, Ubuntu, WSL ...)
# --------------------------------------------------------------------------

def xdg_data() -> Path:
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")


def linux_paths():
    data = xdg_data()
    return {
        "target": data / "PiperReader" / "app",
        "launcher": Path.home() / ".local" / "bin" / "piper-reader",
        "desktop": data / "applications" / f"{DESKTOP_ID}.desktop",
        "icons": data / "icons" / "hicolor",
    }


def distro_family() -> str:
    try:
        info = Path("/etc/os-release").read_text()
    except OSError:
        return ""
    ids = " ".join(re.findall(r'^(?:ID|ID_LIKE)="?([^"\n]*)"?', info, re.M)).lower()
    if any(x in ids for x in ("fedora", "rhel", "centos")):
        return "fedora"
    if any(x in ids for x in ("debian", "ubuntu")):
        return "debian"
    return ""


def check_linux_libs():
    import ctypes.util

    family = distro_family()
    missing = []
    if not ctypes.util.find_library("pulse-simple"):
        missing.append(("sound output (libpulse-simple)", "pulseaudio-libs", "libpulse0"))
    if not ctypes.util.find_library("xcb-cursor"):
        missing.append(("the window system (libxcb-cursor)", "xcb-util-cursor", "libxcb-cursor0"))
    if not missing:
        return
    say("Some system libraries Piper Reader uses aren't installed:")
    for what, fedora, debian in missing:
        say(f"  - {what}")
    fedora_pkgs = " ".join(m[1] for m in missing)
    debian_pkgs = " ".join(m[2] for m in missing)
    if family == "fedora":
        say(f"Install them with:  sudo dnf install {fedora_pkgs}")
    elif family == "debian":
        say(f"Install them with:  sudo apt install {debian_pkgs}")
    else:
        say(f"Fedora: sudo dnf install {fedora_pkgs}    Ubuntu/Debian: sudo apt install {debian_pkgs}")
    say("The install carries on; Piper Reader tells you if something is still missing when it starts.")
    say()


def desktop_quote(path) -> str:
    text = str(path)
    for ch in ("\\", '"', "`", "$"):
        text = text.replace(ch, "\\" + ch)
    return '"' + text.replace("%", "%%") + '"'


def write_launcher(launcher: Path, py: Path, target: Path):
    shebang = f"#!{py}" if " " not in str(py) else f'#!/usr/bin/env -S "{py}"'
    launcher.parent.mkdir(parents=True, exist_ok=True)
    launcher.write_text(f"""{shebang}
{LAUNCHER_MARK}
import sys
sys.path.insert(0, {str(target)!r})
from piper_reader import main
sys.exit(main())
""", encoding="utf-8")
    launcher.chmod(0o755)


def write_desktop_entry(path: Path, launcher: Path):
    exe = desktop_quote(launcher)
    actions = [("play-pause", "Play / Pause", "--play-pause"), ("rewind", "Rewind line", "--rewind"),
               ("next", "Next line", "--next"), ("stop", "Stop", "--stop")]
    lines = [
        "[Desktop Entry]",
        "Type=Application",
        "Version=1.5",
        f"Name={APP_NAME}",
        "GenericName=Text to Speech",
        "Comment=Read text and Markdown out loud with a Piper voice",
        f"Exec={exe}",
        f"Icon={DESKTOP_ID}",
        "Terminal=false",
        "Categories=Utility;Accessibility;",
        "Keywords=tts;speech;speak;read;aloud;voice;piper;markdown;",
        "StartupNotify=true",
        "StartupWMClass=PiperReader",
        "SingleMainWindow=true",
        "Actions=" + "".join(a[0] + ";" for a in actions),
    ]
    for action_id, name, flag in actions:
        lines += ["", f"[Desktop Action {action_id}]", f"Name={name}", f"Exec={exe} {flag}"]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def install_icons(icons: Path, ico: Path):
    for size, png in ico_frames(ico).items():
        if size in (16, 24, 32, 48, 64, 128, 256):
            dest = icons / f"{size}x{size}" / "apps" / f"{DESKTOP_ID}.png"
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(png)


def refresh_menus(paths):
    if shutil.which("update-desktop-database"):
        works(["update-desktop-database", paths["desktop"].parent])
    if shutil.which("gtk-update-icon-cache") and (paths["icons"] / "index.theme").exists():
        works(["gtk-update-icon-cache", "-q", "-t", paths["icons"]])


def check_imports(py: Path):
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    result = subprocess.run([str(py), "-c", "import numpy, piper, PySide6.QtWidgets, PySide6.QtNetwork"],
                            env=env, capture_output=True, text=True)
    if result.returncode != 0:
        tail = "\n".join((result.stderr or "").strip().splitlines()[-4:])
        say("Warning: the packages installed, but they don't load yet:")
        say("  " + tail.replace("\n", "\n  "))
        if "lib" in tail and ".so" in tail:
            if distro_family() == "fedora":
                say("A system library is missing. On Fedora this usually fixes it:\n"
                    "  sudo dnf install mesa-libEGL mesa-libGL libxkbcommon fontconfig xcb-util-cursor")
            else:
                say("A system library is missing. On Ubuntu this usually fixes it:\n"
                    "  sudo apt install libegl1 libgl1 libxkbcommon0 libfontconfig1 libxcb-cursor0")
        say()


def wsl_windows_dir() -> Path:
    out = run_powershell("$d = Join-Path $env:LOCALAPPDATA 'PiperReader\\wsl'; "
                         "New-Item -ItemType Directory -Force -Path $d | Out-Null; $d", capture=True)
    win_dir = out.splitlines()[-1].strip()
    linux = subprocess.run(["wslpath", "-u", win_dir], capture_output=True, text=True).stdout.strip()
    return Path(linux), win_dir


def wsl_windows_shortcut(launcher: Path, ico: Path):
    distro = os.environ.get("WSL_DISTRO_NAME", "")
    folder, win_folder = wsl_windows_dir()
    shutil.copy2(ico, folder / "piper_reader.ico")
    args = f'--headless wsl.exe {"-d " + distro + " " if distro else ""}--cd ~ -e "{launcher}"'
    run_powershell(f"""
$path = Join-Path ([Environment]::GetFolderPath('Programs')) {ps_quote(APP_NAME + ' (WSL).lnk')}
$s = (New-Object -ComObject WScript.Shell).CreateShortcut($path)
$s.TargetPath = Join-Path $env:WINDIR 'System32\\conhost.exe'
$s.Arguments = {ps_quote(args)}
$s.WorkingDirectory = $env:USERPROFILE
$s.IconLocation = {ps_quote(win_folder + chr(92) + 'piper_reader.ico,0')}
$s.Description = 'Read text out loud (runs in WSL)'
$s.Save()
""")


def remove_wsl_windows_shortcut():
    run_powershell(f"""
Remove-Item -LiteralPath (Join-Path ([Environment]::GetFolderPath('Programs')) {ps_quote(APP_NAME + ' (WSL).lnk')}) -Force -ErrorAction SilentlyContinue
Remove-Item -LiteralPath (Join-Path $env:LOCALAPPDATA 'PiperReader\\wsl') -Recurse -Force -ErrorAction SilentlyContinue
""")


def install_linux(args):
    paths = linux_paths()
    target = paths["target"]
    if WSL and not os.path.isdir("/mnt/wslg"):
        say("Note: this WSL has no WSLg, so Linux windows and sound won't work. WSLg comes with "
            "Windows 11 and the Microsoft Store version of WSL (run: wsl --update).")
        say()
    check_linux_libs()
    close_running_app()
    copy_files(target)
    py = ensure_venv(target / ".venv", target / ".venv" / "bin" / "python")
    pip_install(py, target / "requirements.txt")
    check_imports(py)

    say("Adding it to the app menu...")
    write_launcher(paths["launcher"], py, target)
    install_icons(paths["icons"], target / "piper_reader.ico")
    write_desktop_entry(paths["desktop"], paths["launcher"])
    refresh_menus(paths)
    if WSL and args.windows_shortcut:
        say("Adding it to the Windows Start Menu...")
        wsl_windows_shortcut(paths["launcher"], target / "piper_reader.ico")

    say()
    say(f"Done. {APP_NAME} is in your app menu.")
    say(f"You can also start it with:  {paths['launcher']}")
    if WSL and not args.windows_shortcut:
        say("To put the WSL copy in the Windows Start Menu too, run:  python3 install.py --windows-shortcut")
    if not args.no_launch:
        subprocess.Popen([str(paths["launcher"])], start_new_session=True, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def uninstall_linux():
    paths = linux_paths()
    close_running_app()
    removed = []
    launcher = paths["launcher"]
    try:
        if LAUNCHER_MARK in launcher.read_text(encoding="utf-8", errors="replace"):
            launcher.unlink()
            removed.append(str(launcher))
    except OSError:
        pass
    for p in [paths["desktop"]] + list(paths["icons"].glob(f"*/apps/{DESKTOP_ID}.png")):
        if p.exists():
            p.unlink()
            removed.append(str(p))
    if paths["target"].exists():
        shutil.rmtree(paths["target"], ignore_errors=True)
        removed.append(str(paths["target"]))
    if WSL and powershell():
        try:
            remove_wsl_windows_shortcut()
        except InstallError:
            pass
    refresh_menus(paths)
    for r in removed:
        say(f"Removed {r}")
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "PiperReader"
    data = xdg_data() / "PiperReader"
    if (config.exists() or data.exists()) and ask("Also delete your settings, saved text and the downloaded voice?"):
        shutil.rmtree(config, ignore_errors=True)
        shutil.rmtree(data, ignore_errors=True)
        say("Settings and voice deleted.")
    say(f"{APP_NAME} has been removed.")


# --------------------------------------------------------------------------

def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    known = {"--uninstall", "--no-launch", "--windows-shortcut", "--no-pause"}
    unknown = [a for a in argv if a not in known]
    if unknown or "-h" in argv or "--help" in argv:
        print(__doc__)
        return 0 if not unknown else 2

    class Args:
        uninstall = "--uninstall" in argv
        no_launch = "--no-launch" in argv
        windows_shortcut = "--windows-shortcut" in argv

    pause = WINDOWS and "--no-pause" not in argv and started_by_double_click()
    code = 0
    try:
        check_python()
        if Args.windows_shortcut and not WSL:
            raise InstallError("--windows-shortcut is only for WSL.")
        if WINDOWS:
            uninstall_windows() if Args.uninstall else install_windows(Args)
        elif sys.platform.startswith("linux"):
            uninstall_linux() if Args.uninstall else install_linux(Args)
        else:
            raise InstallError(f"This installer handles Windows and Linux, not {sys.platform}.")
    except InstallError as exc:
        say()
        say(f"Error: {exc}")
        code = 1
    except KeyboardInterrupt:
        say("\nCancelled.")
        code = 1
    if pause:
        try:
            input("\nPress Enter to close ")
        except EOFError:
            pass
    return code


if __name__ == "__main__":
    sys.exit(main())
