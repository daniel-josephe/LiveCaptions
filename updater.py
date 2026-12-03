# -*- coding: utf-8 -*-
"""Отдельный процесс установки обновлений LiveCaptions для Windows."""

import argparse
import ctypes
import os
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path


PRESERVE_DIRS = {
    ".venv", "venv", "env", ".git", "__pycache__", ".idea", ".vscode",
}
PRESERVE_FILES = {
    "captions.db", "captions.db-shm", "captions.db-wal",
    "glossary.txt", ".env",
}
PRESERVE_SUFFIXES = (".db", ".sqlite", ".sqlite3", ".log", ".bak")


def show_error(message):
    try:
        ctypes.windll.user32.MessageBoxW(
            0, str(message), "LiveCaptions: ошибка обновления", 0x10
        )
    except Exception:
        print(message, file=sys.stderr)


def wait_for_process(pid):
    """Ждёт завершения основного приложения, чтобы Windows разрешила замену."""
    if os.name == "nt":
        synchronize = 0x00100000
        handle = ctypes.windll.kernel32.OpenProcess(
            synchronize, False, int(pid)
        )
        if handle:
            try:
                ctypes.windll.kernel32.WaitForSingleObject(handle, 0xFFFFFFFF)
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
            return

    while True:
        try:
            os.kill(int(pid), 0)
        except OSError:
            return
        time.sleep(0.5)


def is_preserved(relative_path):
    parts = relative_path.parts
    if any(part.lower() in PRESERVE_DIRS for part in parts):
        return True

    name = relative_path.name.lower()
    if name in PRESERVE_FILES or name.startswith(".env."):
        return True

    if name.endswith(PRESERVE_SUFFIXES):
        return True

    return False


def find_source_root(extract_dir):
    candidates = [
        path for path in extract_dir.iterdir()
        if path.is_dir()
    ]
    for candidate in candidates:
        if (candidate / "captions.py").is_file():
            return candidate

    if (extract_dir / "captions.py").is_file():
        return extract_dir

    raise RuntimeError(
        "В архиве обновления не найден captions.py. "
        "Проверьте структуру GitHub Releases."
    )


def install_archive(archive_path, app_dir):
    app_dir = Path(app_dir).resolve()

    with tempfile.TemporaryDirectory(prefix="livecaptions-install-") as temp:
        temp_dir = Path(temp)
        extract_dir = temp_dir / "extracted"
        backup_dir = temp_dir / "backup"
        extract_dir.mkdir()
        backup_dir.mkdir()

        with zipfile.ZipFile(archive_path, "r") as archive:
            for member in archive.infolist():
                destination = (extract_dir / member.filename).resolve()
                if extract_dir.resolve() not in destination.parents and destination != extract_dir.resolve():
                    raise RuntimeError("Архив содержит небезопасный путь.")
            archive.extractall(extract_dir)

        source_root = find_source_root(extract_dir)
        replaced = []
        created = []

        try:
            for source in source_root.rglob("*"):
                if not source.is_file():
                    continue

                relative = source.relative_to(source_root)
                if is_preserved(relative):
                    continue

                destination = app_dir / relative
                destination.parent.mkdir(parents=True, exist_ok=True)

                if destination.exists():
                    backup = backup_dir / relative
                    backup.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(destination, backup)
                    replaced.append((destination, backup))
                else:
                    created.append(destination)

                shutil.copy2(source, destination)

        except Exception:
            for destination in reversed(created):
                try:
                    destination.unlink(missing_ok=True)
                except OSError:
                    pass

            for destination, backup in reversed(replaced):
                try:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(backup, destination)
                except OSError:
                    pass
            raise


def restart_application(restart_script, app_dir):
    script = Path(restart_script)
    if script.is_file():
        subprocess.Popen(
            ["cmd.exe", "/c", str(script)],
            cwd=str(app_dir),
            creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
        )
        return

    subprocess.Popen(
        [sys.executable, "-u", str(Path(app_dir) / "captions.py")],
        cwd=str(app_dir),
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--archive", required=True)
    parser.add_argument("--app-dir", required=True)
    parser.add_argument("--pid", required=True, type=int)
    parser.add_argument("--restart", required=True)
    args = parser.parse_args()

    archive = Path(args.archive)
    app_dir = Path(args.app_dir)

    try:
        wait_for_process(args.pid)
        install_archive(archive, app_dir)
        archive.unlink(missing_ok=True)
        restart_application(args.restart, app_dir)
    except Exception as error:
        show_error(
            "Обновление не установлено. Исходные файлы по возможности "
            "восстановлены.\n\n"
            f"Подробности: {error}\n\n"
            "Запустите программу вручную через start_captions.bat."
        )
        raise


if __name__ == "__main__":
    main()
