#!/usr/bin/env python3
"""Yoruba Logic Keyboard

A lightweight system-tray keyboard helper for typing Yoruba characters.

Shortcuts (the original project's layout):
  Q / q : Ẹ / ẹ       C / c : Ṣ / ṣ       V / v : Ọ / ọ
  Z then a vowel : acute/high tone (e.g. z + a -> á)
  X then a vowel : grave/low tone (e.g. x + a -> à)

Autocorrection is dictionary-based. The optional word_frequency.json file maps
Yoruba words to positive frequency scores. Corrections are deliberately
conservative because Yoruba tone and under-dotted letters can change meaning.
"""

from __future__ import annotations

import json
import hashlib
import os
import platform
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from typing import Dict, Optional

import pystray
from PIL import Image, ImageDraw
from packaging import version as packaging_version
from pynput import keyboard
import tkinter as tk
from tkinter import messagebox, ttk

APP_NAME = "YorubaKeyboard"
APP_VERSION = "1.0.2"
UPDATE_URL = "https://raw.githubusercontent.com/pfrosh/DP-key4GeniusTechNg/main/version.json"
RELEASES_URL = "https://github.com/pfrosh/DP-key4GeniusTechNg/releases"


def app_data_dir() -> Path:
    """Return and create the per-user configuration directory."""
    if sys.platform == "win32":
        root = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    elif sys.platform == "darwin":
        root = Path.home() / "Library" / "Application Support"
    else:
        root = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    folder = root / APP_NAME
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def resource_path(filename: str) -> Path:
    """Find a bundled resource in source mode or a PyInstaller one-file build."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / filename


def getSettingsPath() -> str:  # retained name for compatibility with the old script
    return str(app_data_dir() / "settings.json")


def normalize_word(word: str) -> str:
    return unicodedata.normalize("NFC", word)


def re_full_sha256(value: str) -> bool:
    """Return True only for a 64-character hexadecimal SHA-256 digest."""
    return len(value) == 64 and all(char in "0123456789abcdefABCDEF" for char in value)


def _grapheme_count(text: str) -> int:
    """Count base characters, treating following combining marks as one unit."""
    return sum(1 for char in text if not unicodedata.combining(char))


def levenshtein(a: str, b: str, limit: Optional[int] = None) -> int:
    """Levenshtein distance with an optional early-exit limit."""
    if a == b:
        return 0
    if len(a) > len(b):
        a, b = b, a
    if len(b) - len(a) > (limit if limit is not None else len(b)):
        return (limit + 1) if limit is not None else len(b)
    previous = list(range(len(a) + 1))
    for row, char_b in enumerate(b, 1):
        current = [row]
        row_min = row
        for col, char_a in enumerate(a, 1):
            value = min(
                current[col - 1] + 1,
                previous[col] + 1,
                previous[col - 1] + (char_a != char_b),
            )
            current.append(value)
            row_min = min(row_min, value)
        if limit is not None and row_min > limit:
            return limit + 1
        previous = current
    return previous[-1]


class yorubaKeyboard:
    """Keyboard engine and tray application (legacy class name retained)."""

    def __init__(self):
        self.controller = keyboard.Controller()
        self.listener = None
        self.tray_icon = None
        self.modifierKey = None
        self.last_esc_time = 0.0
        self.currentVersion = APP_VERSION
        self.updateUrl = UPDATE_URL
        self.settings = self.loadSettings()
        self.active = bool(self.settings.get("activeOnStartup", True))
        self.run = bool(self.settings.get("runOnStartup", False))
        self.skippedVersion = str(self.settings.get("skipped_version", ""))
        self.currentWord = ""
        self.wordFreq = self.loadWordFrequency()
        self._pressed_modifiers = set()

        self.highTone = "\u0301"
        self.lowTone = "\u0300"
        self.mappingKeys = {
            "Q": "Ẹ", "Q" + self.highTone: "Ẹ́", "Q" + self.lowTone: "Ẹ̀",
            "q": "ẹ", "q" + self.highTone: "ẹ́", "q" + self.lowTone: "ẹ̀",
            "E" + self.highTone: "É", "E" + self.lowTone: "È",
            "e" + self.highTone: "é", "e" + self.lowTone: "è",
            "C": "Ṣ", "c": "ṣ",
            "V": "Ọ", "V" + self.highTone: "Ọ́", "V" + self.lowTone: "Ọ̀",
            "v": "ọ", "v" + self.highTone: "ọ́", "v" + self.lowTone: "ọ̀",
            "O" + self.highTone: "Ó", "O" + self.lowTone: "Ò",
            "o" + self.highTone: "ó", "o" + self.lowTone: "ò",
            "N" + self.highTone: "Ń", "N" + self.lowTone: "Ǹ",
            "n" + self.highTone: "ń", "n" + self.lowTone: "ǹ",
            "U" + self.highTone: "Ú", "U" + self.lowTone: "Ù",
            "u" + self.highTone: "ú", "u" + self.lowTone: "ù",
            "A" + self.highTone: "Á", "A" + self.lowTone: "À",
            "a" + self.highTone: "á", "a" + self.lowTone: "à",
            "I" + self.highTone: "Í", "I" + self.lowTone: "Ì",
            "i" + self.highTone: "í", "i" + self.lowTone: "ì",
        }
        self.vowels = "aeqiovunAEQIOVUN"

        # The background check only fetches metadata; Tk dialogs are opened by
        # the tray action on demand, avoiding Tk calls from a worker thread.
        threading.Thread(target=self._background_update_check, daemon=True).start()

    # ----- Dictionary and autocorrection ---------------------------------
    def loadWordFrequency(self) -> Dict[str, int]:
        """Load the user's editable dictionary, seeding it from the app bundle."""
        user_file = app_data_dir() / "word_frequency.json"
        bundled_file = resource_path("word_frequency.json")
        if not user_file.exists() and bundled_file.exists():
            try:
                user_file.write_text(bundled_file.read_text(encoding="utf-8"), encoding="utf-8")
            except OSError as exc:
                print(f"Could not copy starter Yoruba dictionary: {exc}")
        source = user_file if user_file.exists() else bundled_file
        try:
            raw = json.loads(source.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("word_frequency.json must contain a JSON object")
            words: Dict[str, int] = {}
            for word, score in raw.items():
                if isinstance(word, str) and word.strip() and isinstance(score, (int, float)) and not isinstance(score, bool) and score > 0:
                    words[normalize_word(word.strip())] = int(score)
            return words
        except FileNotFoundError:
            return {}
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            print(f"Could not load word_frequency.json: {exc}")
            return {}

    def autocorrectWord(self, word: str) -> str:
        """Correct only a close, unambiguous dictionary match."""
        original = normalize_word(word)
        if (not original or not self.wordFreq or
                not all(char.isalpha() or unicodedata.combining(char) for char in original)):
            return original
        folded = original.casefold()
        exact = {candidate.casefold(): candidate for candidate in self.wordFreq}
        if folded in exact:
            return self._match_case(original, exact[folded])
        if len(original) < 3:
            return original

        max_distance = 1 if len(original) <= 6 else 2
        search_distance = max_distance + 1
        ranked = []
        for candidate, frequency in self.wordFreq.items():
            if abs(len(candidate) - len(original)) > search_distance:
                continue
            distance = levenshtein(folded, candidate.casefold(), search_distance)
            if distance <= search_distance:
                ranked.append((distance, -frequency, candidate))
        if not ranked:
            return original
        ranked.sort()
        best_distance, best_negative_frequency, best_word = ranked[0]
        if best_distance > max_distance:
            return original
        # Require a clear winner at the same edit distance. Frequency breaks
        # ties only when the leading entry is at least 2x the runner-up.
        same_distance = [item for item in ranked if item[0] == best_distance]
        if len(same_distance) > 1:
            top_frequency = -same_distance[0][1]
            second_frequency = -same_distance[1][1]
            if top_frequency < max(2, second_frequency * 2):
                return original
        # Also reject a seemingly unique one-edit match when a much more
        # frequent word is only one edit farther away (e.g. "omo" could be
        # confused with both "omi" and "ọmọ").
        top_frequency = -best_negative_frequency
        nearby_competitors = [item for item in ranked[1:]
                              if item[0] <= best_distance + 1]
        if nearby_competitors:
            strongest_nearby = max(-item[1] for item in nearby_competitors)
            if strongest_nearby >= top_frequency * 2:
                return original
        # A frequency dictionary cannot reliably infer omitted Yoruba tones.
        # Only make a change when edit distance is small and the winner is clear.
        return self._match_case(original, best_word)

    @staticmethod
    def _match_case(original: str, corrected: str) -> str:
        if original.isupper():
            return corrected.upper()
        if original[:1].isupper():
            return corrected[:1].upper() + corrected[1:]
        return corrected

    def applyCorrection(self, original: str, corrected: str) -> str:
        """Compatibility method; correction is now decided by the dictionary."""
        return self.autocorrectWord(original) if corrected != original else original

    def processWord(self):
        if not self.currentWord:
            return
        original = self.currentWord
        corrected = self.autocorrectWord(original) if self.settings.get("autocorrect", True) else original
        if corrected != original:
            self._replace_typed_text(_grapheme_count(original), corrected)
        self.currentWord = ""

    def _replace_typed_text(self, count: int, replacement: str):
        for _ in range(count):
            self.controller.press(keyboard.Key.backspace)
            self.controller.release(keyboard.Key.backspace)
        self.controller.type(replacement)

    # ----- Key handling ---------------------------------------------------
    def processKey(self, key: str):
        """Return replacement text, or None when a tone shortcut is consumed."""
        if key.lower() == "z":
            self.modifierKey = "high"
            return None
        if key.lower() == "x":
            self.modifierKey = "low"
            return None
        if self.modifierKey and key in self.vowels:
            mark = self.highTone if self.modifierKey == "high" else self.lowTone
            self.modifierKey = None
            return self.mappingKeys.get(key + mark, normalize_word(key + mark))
        if self.modifierKey:
            self.modifierKey = None
        return self.mappingKeys.get(key, key)

    def on_press(self, key):
        if not self.active:
            return
        try:
            if key in (keyboard.Key.ctrl, keyboard.Key.ctrl_l, keyboard.Key.ctrl_r,
                       keyboard.Key.alt, keyboard.Key.alt_l, keyboard.Key.alt_r,
                       keyboard.Key.cmd, keyboard.Key.cmd_l, keyboard.Key.cmd_r):
                self._pressed_modifiers.add(key)
                self.modifierKey = None
                self.currentWord = ""
                return
            if key == keyboard.Key.esc:
                now = time.time()
                if now - self.last_esc_time <= 2:
                    if self.listener:
                        self.listener.stop()
                self.last_esc_time = now
                self.modifierKey = None
                return
            if key == keyboard.Key.backspace:
                if self.currentWord:
                    while self.currentWord and unicodedata.combining(self.currentWord[-1]):
                        self.currentWord = self.currentWord[:-1]
                    self.currentWord = self.currentWord[:-1]
                self.modifierKey = None
                return
            if key == keyboard.Key.space:
                self.processWord()
                self.modifierKey = None
                return  # let the user's original space pass through once
            if key in (keyboard.Key.enter, keyboardboard_key("tab")):
                self.processWord()
                self.modifierKey = None
                return
            if key in (keyboard.Key.left, keyboard.Key.right, keyboard.Key.up,
                       keyboard.Key.down, keyboard.Key.home, keyboard.Key.end,
                       keyboard.Key.delete, keyboard.Key.page_up, keyboard.Key.page_down):
                self.currentWord = ""
                self.modifierKey = None
                return
            if not hasattr(key, "char") or key.char is None:
                return
            typed = key.char
            # If a shortcut key was pressed, remove the literal z/x generated
            # by the OS before waiting for the vowel.
            result = self.processKey(typed)
            if result is None:
                self._replace_typed_text(1, "")
                return
            if result != typed:
                self._replace_typed_text(1, result)
            if result.isalpha() or unicodedata.combining(result[-1:]) if result else False:
                self.currentWord += result
            else:
                self.processWord()
                self.currentWord = ""
        except Exception as exc:
            print(f"Keyboard input error: {exc}")

    # ----- Settings -------------------------------------------------------
    def loadSettings(self):
        path = Path(getSettingsPath())
        defaults = {"activeOnStartup": True, "runOnStartup": False,
                    "skipped_version": "", "version": 1,
                    "autocorrect": True}
        try:
            if path.exists():
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    defaults.update(loaded)
        except (OSError, json.JSONDecodeError) as exc:
            print(f"Could not read settings; using defaults: {exc}")
        self.saveSettings(defaults)
        return defaults

    def createDefaultSettings(self):
        return {"activeOnStartup": True, "runOnStartup": False,
                "skipped_version": "", "version": 1, "autocorrect": True}

    def saveSettings(self, settings):
        path = Path(getSettingsPath())
        settings["skipped_version"] = getattr(self, "skippedVersion", settings.get("skipped_version", ""))
        try:
            path.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError as exc:
            print(f"Could not save settings: {exc}")

    def saveSkippedVersion(self, skipped):
        self.skippedVersion = skipped
        self.settings["skipped_version"] = skipped
        self.saveSettings(self.settings)

    # ----- Updates --------------------------------------------------------
    def _background_update_check(self):
        time.sleep(5)
        self.checkForUpdates(silent=True)

    def _platform_asset_key(self):
        return {"win32": "windows", "darwin": "macos"}.get(sys.platform, "linux")

    def checkForUpdates(self, silent=False):
        """Check the latest published GitHub Release manifest.

        New manifests contain an exact URL and SHA-256 for each platform.
        Legacy manifests with only download_url are supported for browser
        downloads, but are never silently installed without a checksum.
        """
        try:
            request = urllib.request.Request(
                self.updateUrl,
                headers={"User-Agent": "YorubaLogicKeyboard-Updater"}
            )
            with urllib.request.urlopen(request, timeout=12) as response:
                data = json.loads(response.read().decode("utf-8"))

            latest = str(data.get("version", "")).strip()
            if not latest:
                raise ValueError("Release metadata is missing its version.")
            try:
                is_newer = packaging_version.parse(latest) > packaging_version.parse(self.currentVersion)
            except packaging_version.InvalidVersion as exc:
                raise ValueError(f"Invalid version in release metadata: {latest}") from exc

            if not is_newer:
                if not silent:
                    messagebox.showinfo("Yoruba Keyboard", "You have the latest version.")
                return False
            if latest == self.skippedVersion:
                return False

            asset_key = self._platform_asset_key()
            assets = data.get("assets", {})
            asset = assets.get(asset_key, {}) if isinstance(assets, dict) else {}
            if isinstance(asset, str):
                asset = {"url": asset}

            download_url = str(asset.get("url", "")).strip()
            sha256 = str(asset.get("sha256", "")).strip().lower()
            notes = str(data.get("release_notes", "No release notes provided."))

            # Backward compatibility with the old `.../Keyboard` URL stem.
            # It is browser-only because that older format has no checksum.
            if not download_url:
                legacy_base = str(data.get("download_url", "")).strip()
                if legacy_base:
                    extension = {"windows": ".exe", "macos": ".dmg", "linux": ".deb"}[asset_key]
                    download_url = legacy_base if legacy_base.lower().endswith(extension) else legacy_base + extension

            if not download_url.startswith("https://github.com/"):
                raise ValueError("The release manifest contains an invalid download URL.")
            if sha256 and not re_full_sha256(sha256):
                raise ValueError("The release manifest contains an invalid SHA-256 checksum.")

            self.latestUpdate = {
                "version": latest,
                "url": download_url,
                "sha256": sha256,
                "notes": notes,
            }

            if silent:
                print(f"Yoruba Keyboard {latest} is available.")
                if self.tray_icon and hasattr(self.tray_icon, "notify"):
                    try:
                        self.tray_icon.notify(
                            f"Version {latest} is available. Open the tray menu to update.",
                            "Yoruba Keyboard"
                        )
                    except Exception:
                        pass
            else:
                self.showUpdateDialog(latest, download_url, notes, sha256)
            return True

        except Exception as exc:
            if not silent:
                messagebox.showerror("Update Check Failed", str(exc))
            else:
                print(f"Update check failed: {exc}")
            return False

    def showUpdateDialog(self, newVersion, downloadUrl, releaseNotes, sha256=""):
        dialog = tk.Tk()
        dialog.title("Yoruba Keyboard Update")
        dialog.geometry("440x310")
        dialog.resizable(False, False)
        dialog.attributes("-topmost", True)
        ttk.Label(
            dialog,
            text=f"Yoruba Keyboard {newVersion} is available",
            font=("Arial", 12, "bold")
        ).pack(pady=10)
        notes = tk.Text(dialog, height=8, wrap="word")
        notes.insert("1.0", releaseNotes)
        notes.configure(state="disabled")
        notes.pack(fill="both", expand=True, padx=12, pady=6)
        buttons = ttk.Frame(dialog)
        buttons.pack(pady=10)

        def update_now():
            dialog.destroy()
            self.downloadAndUpdate(downloadUrl, sha256)

        ttk.Button(buttons, text="Update now", command=update_now).pack(side="left", padx=5)
        ttk.Button(buttons, text="Open release page",
                   command=lambda: (webbrowser.open(RELEASES_URL), dialog.destroy())).pack(side="left", padx=5)
        ttk.Button(
            buttons,
            text="Skip this version",
            command=lambda: (self.saveSkippedVersion(newVersion), dialog.destroy())
        ).pack(side="left", padx=5)
        dialog.mainloop()

    # ----- Startup integration -------------------------------------------
    def setStartup(self, enabled: bool):
        if enabled:
            if sys.platform == "win32":
                try:
                    import winshell
                    from win32com.client import Dispatch
                    startup = winshell.startup()
                    target = sys.executable
                    shortcut = Dispatch("WScript.Shell").CreateShortCut(str(Path(startup) / "YorubaKeyboard.lnk"))
                    shortcut.Targetpath = target
                    shortcut.WorkingDirectory = str(Path(__file__).resolve().parent)
                    if not getattr(sys, "frozen", False):
                        shortcut.Arguments = f'"{Path(__file__).resolve()}"'
                    shortcut.save()
                except Exception as exc:
                    raise RuntimeError(f"Could not configure Windows startup: {exc}") from exc
            elif sys.platform == "darwin":
                launch_agents = Path.home() / "Library" / "LaunchAgents"
                launch_agents.mkdir(parents=True, exist_ok=True)
                target = sys.executable if getattr(sys, "frozen", False) else sys.executable
                args = [target] if getattr(sys, "frozen", False) else [target, str(Path(__file__).resolve())]
                import plistlib
                plist = {"Label": "com.yorubakeyboard", "ProgramArguments": args, "RunAtLoad": True}
                with (launch_agents / "com.yorubakeyboard.plist").open("wb") as stream:
                    plistlib.dump(plist, stream)
            else:
                autostart = Path.home() / ".config" / "autostart"
                autostart.mkdir(parents=True, exist_ok=True)
                import shlex
                target = shlex.quote(sys.executable)
                if not getattr(sys, "frozen", False):
                    target += " " + shlex.quote(str(Path(__file__).resolve()))
                (autostart / "yorubakeyboard.desktop").write_text(
                    "[Desktop Entry]\nType=Application\nName=Yoruba Keyboard\n"
                    f"Exec={target}\nX-GNOME-Autostart-enabled=true\n", encoding="utf-8")
        else:
            if sys.platform == "win32":
                try:
                    import winshell
                    candidate = Path(winshell.startup()) / "YorubaKeyboard.lnk"
                    candidate.unlink(missing_ok=True)
                except Exception as exc:
                    print(f"Could not remove Windows startup shortcut: {exc}")
            elif sys.platform == "darwin":
                (Path.home() / "Library" / "LaunchAgents" / "com.yorubakeyboard.plist").unlink(missing_ok=True)
            else:
                (Path.home() / ".config" / "autostart" / "yorubakeyboard.desktop").unlink(missing_ok=True)

    # ----- Safe Windows portable-EXE updater -----------------------------
    def createUpdateScript(self, currentFile, newFile):
        """Launch a detached PowerShell helper to replace a running Windows EXE."""
        if sys.platform != "win32":
            raise NotImplementedError(
                "Automatic replacement is currently supported only for the Windows portable EXE. "
                "Use the platform release package on Linux/macOS."
            )

        target = str(Path(currentFile).resolve())
        downloaded = str(Path(newFile).resolve())
        script_path = Path(tempfile.gettempdir()) / "yoruba_keyboard_update.ps1"
        backup = target + ".previous"

        # PowerShell single-quoted strings escape apostrophes by doubling them.
        def ps_quote(value):
            return "'" + value.replace("'", "''") + "'"

        pid = os.getpid()
        script = f"""
$ErrorActionPreference = 'Stop'
$target = {ps_quote(target)}
$newFile = {ps_quote(downloaded)}
$backup = {ps_quote(backup)}
$processId = {pid}

try {{
    # Wait for the current application process to exit before replacing its EXE.
    while (Get-Process -Id $processId -ErrorAction SilentlyContinue) {{
        Start-Sleep -Milliseconds 400
    }}

    if (-not (Test-Path -LiteralPath $newFile)) {{
        throw 'The downloaded update file is missing.'
    }}

    $staged = $target + '.new'
    Copy-Item -LiteralPath $newFile -Destination $staged -Force
    if (Test-Path -LiteralPath $backup) {{ Remove-Item -LiteralPath $backup -Force }}
    Move-Item -LiteralPath $target -Destination $backup -Force

    try {{
        Move-Item -LiteralPath $staged -Destination $target -Force
        Start-Process -FilePath $target
        Remove-Item -LiteralPath $backup -Force
        Remove-Item -LiteralPath $newFile -Force -ErrorAction SilentlyContinue
    }} catch {{
        if (Test-Path -LiteralPath $target) {{ Remove-Item -LiteralPath $target -Force }}
        if (Test-Path -LiteralPath $backup) {{ Move-Item -LiteralPath $backup -Destination $target -Force }}
        throw
    }}
}} catch {{
    Add-Content -Path (Join-Path $env:TEMP 'yoruba_keyboard_update_error.log') -Value $_
}}
Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue
"""
        script_path.write_text(script, encoding="utf-8")
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.Popen(
            [
                "powershell.exe", "-NoProfile", "-NonInteractive",
                "-ExecutionPolicy", "Bypass", "-File", str(script_path)
            ],
            creationflags=creation_flags,
            close_fds=True
        )

    def downloadAndUpdate(self, downloadUrl, expectedSha256=""):
        """Download a verified Windows update; other platforms open release assets."""
        is_portable_windows = sys.platform == "win32" and getattr(sys, "frozen", False)
        if not is_portable_windows:
            webbrowser.open(downloadUrl)
            return

        if not expectedSha256 or not re_full_sha256(expectedSha256):
            messagebox.showwarning(
                "Update not installed automatically",
                "This release does not include a valid SHA-256 checksum. "
                "Open the Releases page and download the update manually."
            )
            webbrowser.open(RELEASES_URL)
            return

        current_exe = Path(sys.executable).resolve()
        if not os.access(str(current_exe.parent), os.W_OK):
            messagebox.showerror(
                "Update Failed",
                "Yoruba Keyboard cannot write to its installation folder. "
                "Move the portable EXE to a folder your account can modify, "
                "then try again."
            )
            return

        temp_file = Path(tempfile.gettempdir()) / "YorubaKeyboardNew.exe"
        try:
            request = urllib.request.Request(
                downloadUrl,
                headers={"User-Agent": "YorubaLogicKeyboard-Updater"}
            )
            digest = hashlib.sha256()
            with urllib.request.urlopen(request, timeout=60) as response, temp_file.open("wb") as output:
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    output.write(chunk)
                    digest.update(chunk)

            actual = digest.hexdigest().lower()
            if actual != expectedSha256.lower():
                temp_file.unlink(missing_ok=True)
                raise ValueError(
                    "The downloaded file failed its SHA-256 verification. "
                    "The installed application has not been changed."
                )

            self.createUpdateScript(str(current_exe), str(temp_file))
            if self.listener:
                self.listener.stop()
            if self.tray_icon:
                self.tray_icon.stop()
            # The detached helper waits for this process to exit, then replaces
            # the executable and starts the updated copy.
            os._exit(0)

        except Exception as exc:
            temp_file.unlink(missing_ok=True)
            messagebox.showerror("Update Failed", f"Could not download/apply update: {exc}")


def keyboardboard_key(name):
    """Resolve a pynput Key by name without failing on older pynput builds."""
    return getattr(keyboard.Key, name)


def openSettingsWindow(app):
    window = tk.Tk()
    window.title("Yoruba Keyboard Settings")
    window.geometry("330x260")
    active_var = tk.BooleanVar(value=app.active)
    startup_var = tk.BooleanVar(value=app.settings.get("runOnStartup", False))
    autocorrect_var = tk.BooleanVar(value=app.settings.get("autocorrect", True))
    ttk.Checkbutton(window, text="Enable keyboard", variable=active_var).pack(anchor="w", padx=14, pady=8)
    startup_label = {"win32": "Run when Windows starts", "darwin": "Run when macOS starts"}.get(sys.platform, "Run when Linux starts")
    ttk.Checkbutton(window, text=startup_label, variable=startup_var).pack(anchor="w", padx=14, pady=8)
    ttk.Checkbutton(window, text="Enable dictionary autocorrect", variable=autocorrect_var).pack(anchor="w", padx=14, pady=8)
    ttk.Button(window, text="Support development", command=lambda: webbrowser.open("https://ko-fi.com/geniustechng")).pack(pady=8)

    def save():
        app.active = active_var.get()
        app.settings["activeOnStartup"] = app.active
        app.settings["autocorrect"] = autocorrect_var.get()
        enabled = startup_var.get()
        try:
            if enabled != bool(app.settings.get("runOnStartup", False)):
                app.setStartup(enabled)
            app.settings["runOnStartup"] = enabled
            app.saveSettings(app.settings)
            window.destroy()
        except Exception as exc:
            messagebox.showerror("Settings", str(exc), parent=window)

    ttk.Button(window, text="Save", command=save).pack(pady=10)
    window.mainloop()


def createIcon(app):
    image = Image.new("RGB", (64, 64), "#187a45")
    ImageDraw.Draw(image).text((22, 18), "Y", fill="white")

    def toggle(_icon=None, _item=None):
        app.active = not app.active
        app.settings["activeOnStartup"] = app.active
        app.saveSettings(app.settings)

    def quit_app(_icon=None, _item=None):
        if app.listener:
            app.listener.stop()
        if app.tray_icon:
            app.tray_icon.stop()

    menu = pystray.Menu(
        pystray.MenuItem(lambda item: f"Enabled: {'Yes' if app.active else 'No'}", lambda: None, enabled=False),
        pystray.MenuItem("Toggle On/Off", toggle),
        pystray.MenuItem("Check for Updates", lambda: app.checkForUpdates(silent=False)),
        pystray.MenuItem("Settings", lambda: openSettingsWindow(app)),
        pystray.MenuItem("Quit", quit_app),
    )
    app.tray_icon = pystray.Icon("yoruba_keyboard", image, "Yoruba Keyboard", menu)
    app.tray_icon.run()


def main():
    app = yorubaKeyboard()
    listener = keyboard.Listener(on_press=app.on_press)
    app.listener = listener
    listener.start()
    createIcon(app)
    listener.stop()


if __name__ == "__main__":
    main()
