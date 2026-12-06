# Piper Reader

A small desktop app that reads text out loud with the Piper `en_GB-cori-medium` voice. Type or paste text (plain or Markdown) in the **Edit** view, switch to the **Read** view, and click any word to start reading from it. The sentence being read is highlighted, with the current word highlighted on top of it.

Runs on Windows, Fedora (and other Linux desktops), and WSL. It's written in Python with PySide6 (Qt), and the voice runs locally, so nothing you read is sent anywhere.

## Requirements

- Python 3.10 or newer
- Windows 10 or 11, a Linux desktop with PipeWire or PulseAudio, or WSL with WSLg
- About 64 MB of disk space for the voice, which the app downloads the first time it runs

## Features

- **Edit** and **Read** views. Edit is a normal text box. In Read, every word is clickable and reading starts from the word you click, even while it's already reading.
- **Markdown**: tick Markdown and the Read view shows the text formatted (headings, bold, lists, tables, code, links), the way VS Code's preview does. It reads the formatted text, so it never says the `#` and `*` symbols.
- **Global keys**: Play/Pause, Rewind and Next work while you're in other programs, and so do the keyboard's media keys.
- Themes: System, Light, Dark, Midnight, Sepia
- Speed (0.50x to 2.50x), pitch (-8 to +8 semitones) and volume sliders. Click the value next to a slider to reset it.
- Highlighting with a color you pick, in one of four modes: Line + word, Line, Word, Off
- Step by Sentence or by Line (a whole line or paragraph at a time)
- Keybinds you can change for Play/Pause, Rewind line, Next line and Stop
- Font size
- Remembers your settings, keybinds, view and the last text you had in the box

## Install

The installer sets the app up for your user only (no admin rights or sudo). It gives the app its own Python environment, adds it to the Start Menu or app menu, and starts it. Run it again to update; your settings and voice stay.

First get the files, either with the green **Code** button on GitHub, then **Download ZIP** (extract it somewhere), or with git:

```
git clone https://github.com/Snowblind019/Piper-Reader.git
cd Piper-Reader
```

### Windows

1. Install Python 3.10 or newer from python.org (tick "Add python.exe to PATH").
2. Keep all the files together and double-click `install.py` (or run `py install.py`).

It installs to `%LOCALAPPDATA%\Programs\Piper Reader` and adds:

- **Piper Reader** in the Start Menu, with its own icon. To pin it, find it in the Start Menu's All apps list, right-click it and pick Pin to Start or Pin to taskbar.
- an entry in **Settings > Apps > Installed apps**, so you can uninstall it from there like any other program.

If Windows shows a security prompt because the files came from the internet, choose Run (or More info, then Run anyway).

### Fedora

```
python3 install.py
```

Piper Reader then shows up in the app menu (Activities in GNOME), with its own icon. Right-click it in the dash for Play/Pause, Rewind, Next and Stop. It installs to `~/.local/share/PiperReader/app`, with a `piper-reader` command in `~/.local/bin`.

Sound goes through PipeWire/PulseAudio, which Fedora already has. If the installer says a library is missing, it prints the `dnf` command that adds it. Ubuntu and other distros work the same way (it prints `apt` commands there).

### WSL

Same as Fedora: run `python3 install.py` inside WSL. It needs WSLg (Windows 11, or the Microsoft Store version of WSL on Windows 10), which handles both the window and the sound.

To also get a Start Menu entry on the Windows side that opens the WSL copy, run:

```
python3 install.py --windows-shortcut
```

That adds **Piper Reader (WSL)** to the Windows Start Menu.

### Running it without installing

```
python -m venv .venv
.venv\Scripts\activate            (Windows)
source .venv/bin/activate         (Linux)
pip install -r requirements.txt
python piper_reader.py
```

## Uninstalling

- **Windows:** Settings > Apps > Installed apps > Piper Reader > Uninstall.
- **Linux and WSL:** `python3 install.py --uninstall` (from the download folder, or from `~/.local/share/PiperReader/app`).

Both remove the program and its menu entries, then ask whether to also delete your settings and the downloaded voice.

## First run

The app looks for `en_GB-cori-medium.onnx` and `en_GB-cori-medium.onnx.json`. If it can't find them it offers to download them from Hugging Face (about 64 MB) into:

- Windows: `%APPDATA%\PiperReader\voices`
- Linux: `~/.local/share/PiperReader/voices`

If you already have the voice files, pick Choose file from the prompt (or from the Voice menu later), or drop both files into a `voices` folder next to `piper_reader.py`. The `.onnx.json` file has to sit next to the `.onnx` file.

## Edit and Read views

- Switch with the **Edit | Read** buttons above the text, or **Ctrl+E**.
- In **Read**, point at a word and it's underlined; click it and reading starts there. Clicking another word while it reads jumps straight to it (instantly if it's in the sentence already playing). Drag to select text instead. Ctrl+click a link to open it. **Space** plays and pauses.
- **Play** in the Edit view switches to Read and starts at the word the text cursor is on. If the cursor is at the very end, it starts from the top.
- Switching back to **Edit** stops reading and puts the text cursor on the word it had got to, so you can fix something and press Play to carry on.
- **Stop** remembers the sentence it stopped on, so Play picks up from there. When it reads to the end, Play starts from the top again.

## Markdown

Tick **Markdown** and the Read view shows the text formatted. It reads what you see: headings, list items and table cells are each read as their own line, link text is read but not the address, and images are skipped. Your choice is remembered. Leave it unticked for plain text, where every line break in the text is kept.

## Keybinds and global keys

| Action | Default key | Global by default |
|---|---|---|
| Play / Pause | F8 | yes |
| Rewind line | F7 | yes |
| Next line | F9 | yes |
| Stop | Esc | no |

Change them with the Keybinds button. Click a box, press the key or combo you want, and use the small clear button in a box to leave an action unassigned. The dialog won't let two actions share the same key.

Tick **Global** for an action to make its key work while other programs are focused. Plain letters, Space, Esc and arrow keys can't be global, since other programs would stop getting them; use an F-key or add Ctrl or Alt. The keyboard's **media keys** (Play/Pause, Next, Previous, Stop) also control Piper Reader; untick that option in the Keybinds dialog if you'd rather keep them for your music player.

How it works on each system:

- **Windows:** global keys are registered with Windows. While Piper Reader is open, other programs can't use those keys. The media keys are only taken while it's reading or paused, so your music player gets them back when you stop. If a key is already taken by another program, the status bar says so.
- **WSL:** the same. A small helper on the Windows side registers the keys, because Windows only passes keys to a WSL window while it's focused.
- **Fedora / Linux:** the media keys work through the desktop's media controls (MPRIS), which also shows what's being read in GNOME's notification area and lock screen. The other global keys go through the desktop's global shortcuts feature (GNOME 48 or newer, KDE Plasma), which may ask you to allow them, and lets you change them later in its keyboard settings. On a desktop without that, add a custom shortcut in its keyboard settings that runs one of:

  ```
  piper-reader --play-pause
  piper-reader --rewind
  piper-reader --next
  piper-reader --stop
  ```

  Starting Piper Reader when it's already open just brings up the open window, and these options go to it.

## How it behaves

- **Rewind** restarts the current line. If you press it within the first 1.5 seconds of a line, it goes back to the previous line instead, so tapping it twice goes back one line.
- **Next** skips to the next line. Pressing it on the last line ends the reading.
- **Volume** changes right away. **Speed** and **pitch** apply from the next line, since the current line was already generated.
- Lines are generated a couple ahead of the one playing, and recently read lines stay in memory, so Rewind, Next and clicking around are usually instant.

## Word highlighting

With the `onnx` package installed (it's in `requirements.txt`), Piper reports how long each sound in the sentence takes, so the word highlight follows the voice closely and clicking a word starts right on it. If that information isn't available the app falls back to an estimate based on word length, and the status bar says "word highlight timing is estimated" when the voice loads.

## Notes

- When it's started from the Start Menu there's no console window, so errors go to `%LOCALAPPDATA%\PiperReader\piper-reader.log`. On Linux, errors go to the system journal (`journalctl --user -e`), or to the terminal if you started it from one.
- Pitch is changed by resampling the audio, so large changes give the voice a deeper or squeakier tone. Speed still comes out right because Piper is told to speak slower or faster to make up for it.
- Settings are saved in `%LOCALAPPDATA%\PiperReader\settings.json` on Windows and `~/.config/PiperReader/settings.json` on Linux. Delete that file to reset everything.
- Any other Piper voice also works through Voice, Choose voice file.

## Files

| File | What it is |
|---|---|
| `piper_reader.py` | The app: window, Edit and Read views, speech, audio output and the command-line options |
| `global_keys.py` | Global keys and media keys for Windows, WSL and Linux |
| `install.py` | Per-user installer for Windows and Linux, and the Linux uninstaller |
| `uninstall.ps1` | The Windows uninstaller, run from Settings > Apps |
| `requirements.txt` | Python packages the app needs |
| `piper_reader.ico` | The app icon |

The voice isn't stored in the repo. The app downloads it on first run.

## Credits

- [Piper](https://github.com/OHF-Voice/piper1-gpl) does the speech, through the `piper-tts` package.
- The `en_GB-cori-medium` voice comes from [rhasspy/piper-voices](https://huggingface.co/rhasspy/piper-voices) on Hugging Face.
- The window is built with [PySide6](https://doc.qt.io/qtforpython-6/) (Qt for Python).
