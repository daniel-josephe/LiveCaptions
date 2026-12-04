# -*- coding: utf-8 -*-
"""Проверка GitHub Releases и запуск безопасного обновления LiveCaptions."""

import json
import os
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path
from tkinter import messagebox

REPOSITORY = "daniel-josephe/LiveCaptions"
RELEASES_API = f"https://api.github.com/repos/{REPOSITORY}/releases/latest"
APP_DIR = Path(__file__).resolve().parent
VERSION_FILE = APP_DIR / "version.txt"
UPDATER_FILE = APP_DIR / "updater.py"
START_SCRIPT = APP_DIR / "start_captions.bat"


def current_version():
    try:
        return VERSION_FILE.read_text(encoding="utf-8").strip().lstrip("v")
    except OSError:
        return "0.0.0"


def version_key(value):
    """Преобразует обычную версию 1.2.3 в сравнимый кортеж."""
    parts = []
    for item in value.strip().lstrip("v").split("."):
        digits = "".join(char for char in item if char.isdigit())
        parts.append(int(digits or 0))
    return tuple((parts + [0, 0, 0])[:3])


def fetch_latest_release():
    request = urllib.request.Request(
        RELEASES_API,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "LiveCaptions-Updater",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )

    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            release = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise

    if release.get("draft") or release.get("prerelease"):
        return None

    tag = str(release.get("tag_name", "")).strip()
    archive_url = release.get("zipball_url")

    if not tag or not archive_url:
        return None

    latest = tag.lstrip("v")
    if version_key(latest) <= version_key(current_version()):
        return None

    return {
        "version": latest,
        "tag": tag,
        "url": archive_url,
        "name": release.get("name") or f"LiveCaptions {tag}",
        "html_url": release.get("html_url", ""),
        "notes": release.get("body", ""),
    }


def check_for_updates_async(root, callback, notify_if_current=False):
    """Проверяет релиз в фоне; при ручной проверке сообщает и об актуальной версии."""

    def worker():
        try:
            release = fetch_latest_release()
        except Exception as error:
            print("[UPDATE CHECK]", repr(error))
            if notify_if_current:
                try:
                    root.after(0, lambda: callback(None))
                except Exception:
                    pass
            return

        if release or notify_if_current:
            try:
                root.after(0, lambda: callback(release))
            except Exception:
                pass

    threading.Thread(target=worker, daemon=True).start()


def _download_archive(url):
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "LiveCaptions-Updater"},
    )
    fd, filename = tempfile.mkstemp(
        prefix="livecaptions-update-",
        suffix=".zip",
    )
    os.close(fd)

    try:
        with urllib.request.urlopen(request, timeout=90) as response:
            with open(filename, "wb") as target:
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    target.write(chunk)
        return Path(filename)
    except Exception:
        try:
            os.remove(filename)
        except OSError:
            pass
        raise


def start_update(root, release):
    """Скачивает архив и передаёт замену файлов отдельному процессу."""

    def worker():
        try:
            archive = _download_archive(release["url"])
        except Exception as error:
            error_text = str(error)

            def show_error():
                if not getattr(root, "closing", True):
                    messagebox.showerror(
                        "LiveCaptions",
                        f"Не удалось скачать обновление:\n{error_text}",
                        parent=root,
                    )
            try:
                root.after(0, show_error)
            except Exception:
                pass
            return

        def launch_updater():
            if getattr(root, "closing", True):
                try:
                    archive.unlink(missing_ok=True)
                except OSError:
                    pass
                return

            if not UPDATER_FILE.is_file():
                messagebox.showerror(
                    "LiveCaptions",
                    "Файл updater.py не найден. Переустановите программу "
                    "из актуального ZIP-архива.",
                    parent=root,
                )
                archive.unlink(missing_ok=True)
                return

            command = [
                sys.executable,
                str(UPDATER_FILE),
                "--archive", str(archive),
                "--app-dir", str(APP_DIR),
                "--pid", str(os.getpid()),
                "--restart", str(START_SCRIPT),
            ]

            try:
                creationflags = (
                    subprocess.CREATE_NEW_PROCESS_GROUP
                    if os.name == "nt" else 0
                )
                subprocess.Popen(
                    command,
                    cwd=str(APP_DIR),
                    creationflags=creationflags,
                    close_fds=True,
                )
                root.close()
            except Exception as error:
                messagebox.showerror(
                    "LiveCaptions",
                    f"Не удалось запустить обновлятор:\n{error}",
                    parent=root,
                )

        try:
            root.after(0, launch_updater)
        except Exception:
            try:
                archive.unlink(missing_ok=True)
            except OSError:
                pass

    threading.Thread(target=worker, daemon=True).start()
