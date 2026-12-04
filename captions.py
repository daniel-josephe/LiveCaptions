# -*- coding: utf-8 -*-
"""
LiveCaptions + Interview Assistant

Зависимости:
    pip install customtkinter numpy soundcard scipy faster-whisper google-genai mss pillow

Для анализа изображения экрана:
    - Gemini API: модель выбирается пользователем из списка доступных моделей API
    - Ollama: ollama pull qwen3-vl:4b

Для субтитров Gemini используется специализированная Live-модель
gemini-3.5-transcribe-live через API v1beta.

Для Gemini изображения экрана отправляются в Google API.
Для Ollama изображения остаются на локальном сервере.

Переменные среды:
    GEMINI_API_KEY       ключ Google Gemini
    GEMINI_MODEL_NAME    модель распознавания Live
    GEMINI_VISION_MODEL  начальная модель Gemini для анализа экрана
    OLLAMA_BASE_URL      адрес Ollama (по умолчанию localhost:11434)
    AUDIO_DEVICE_NAME    часть имени устройства записи (необязательно)
"""

import time
import random
import os
import sys
import base64
import re
import json
import queue
import tkinter as tk
import threading
import ctypes.util
import inspect
import asyncio
import sqlite3
import urllib.request
import urllib.error
import mimetypes
import io

from datetime import datetime
from pathlib import Path
from tkinter import filedialog

from update_manager import check_for_updates_async, current_version, start_update

# ============================================================
# SOUND CARD FIX
# ============================================================

_old_find_library = ctypes.util.find_library


def find_library(name):
    if name == "ole32":
        return "ole32.dll"
    return _old_find_library(name)


ctypes.util.find_library = find_library

# ============================================================
# CUDA DLL PATHS
# ============================================================

_DLL_HANDLES = []
_SITE = Path(sys.prefix) / "Lib" / "site-packages"

for relative_path in (
    "nvidia/cublas/bin",
    "nvidia/cudnn/bin",
    "ctranslate2",
):
    dll_path = _SITE / relative_path

    if dll_path.is_dir():
        try:
            _DLL_HANDLES.append(os.add_dll_directory(str(dll_path)))
            os.environ["PATH"] = (
                str(dll_path) + os.pathsep + os.environ.get("PATH", "")
            )
        except (AttributeError, OSError):
            pass

# ============================================================
# IMPORTS
# ============================================================

import customtkinter as ctk
import numpy as np
import soundcard as sc

from scipy.signal import resample_poly
from faster_whisper import WhisperModel

# Google GenAI импортируется лениво в worker-потоках.

# ============================================================
# APPEARANCE
# ============================================================

ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")

BG = "#0f1115"
PANEL = "#171a21"
TEXT = "#e8eaed"
MUTED = "#8b93a1"
ACCENT = "#4f8cff"
DANGER = "#e5484d"
NEUTRAL = "#2a2f3a"
SUCCESS = "#30a46c"

# ============================================================
# AUDIO AND MODEL SETTINGS
# ============================================================

MODEL_NAME = "large-v3-turbo"

# Gemini Live API у Gemini Developer API доступен через v1beta.
# Начиная с google-genai 3.0 SDK по умолчанию использует v1,
# где Live API отсутствует. Версию фиксируем в клиенте Live ниже.
GEMINI_LIVE_API_VERSION = "v1beta"

# Специализированная модель для потоковой транскрибации речи.
GEMINI_MODEL_NAME = os.environ.get(
    "GEMINI_MODEL_NAME",
    "gemini-3.5-transcribe-live"
)

# Vision-модели для чтения текста и заданий с экрана.
# 3.7 не используем: запросы этой модели маршрутизируются на 3.8,
# поэтому она не является независимым резервом.
# Модель Vision выбирается в интерфейсе из списка, который возвращает Gemini API.
# Переменная окружения задаёт только первоначальный выбор.
GEMINI_VISION_MODEL = os.environ.get(
    "GEMINI_VISION_MODEL",
    "gemini-3.5-flash-lite"
)
# Делаем только одну повторную попытку к той же модели при временной ошибке API.
# Автоматического переключения на другую модель нет.
GEMINI_RETRY_ATTEMPTS = 2
GEMINI_RETRY_BASE_SECONDS = 1.5
GEMINI_MAX_OUTPUT_TOKENS = 8192
SCREEN_ERROR_RETRY_SECONDS = 8.0

# ============================================================
# OLLAMA SETTINGS
# ============================================================

OLLAMA_BASE_URL = os.environ.get(
    "OLLAMA_BASE_URL",
    "http://localhost:11434"
)

OLLAMA_TIMEOUT = 180
OLLAMA_NUM_CTX = 8192
OLLAMA_TEMPERATURE = 0.25
OLLAMA_MAX_TOKENS = 4096
OLLAMA_VISION_TIMEOUT = 90

DEFAULT_OLLAMA_MODEL = "qwen3:4b"
DEFAULT_VISION_MODEL = "qwen3-vl:4b"
DEFAULT_SCREEN_VISION_PROVIDER = "Gemini"

# Захват экрана: сканируем изменения, а не отправляем один и тот же кадр
# в модель каждую секунду. Изображения не сохраняются на диск.
SCREEN_POLL_SECONDS = 1.0
SCREEN_QUIET_SECONDS = 1.25
SCREEN_MIN_REQUEST_INTERVAL = 3.5
SCREEN_MAX_IMAGE_SIDE = 3072
SCREEN_CHANGE_THRESHOLD = 0.001
SCREEN_DIFF_THRESHOLD = 22

# ============================================================
# AUDIO SETTINGS
# ============================================================

SAMPLE_RATE = 48000
RECORD_FRAMES = 4800
BUFFER_SIZE = 64000

GLOSSARY_PATH = Path(__file__).with_name("glossary.txt")
DATABASE_PATH = Path(__file__).with_name("captions.db")

MAX_GLOSSARY_TERMS = 40
MAX_GLOSSARY_CHARS = 600
MAX_VISIBLE_LINES = 500
MAX_CONTEXT_FRAGMENTS = 14
QUESTION_DEBOUNCE_MS = 1400
MIN_QUESTION_CHARS = 12  # Минимум для аудио-детектора
MIN_SCREEN_TASK_CHARS = 3  # Экран может содержать короткие задания: 5+5, 2*8 и т. п.

# Шпаргалка хранится в app_settings базы captions.db.
# Отдельный файл для неё не требуется.

audio_queue = queue.Queue(maxsize=200)
ui_queue = queue.Queue()

stop_event = threading.Event()
worker_error = threading.Event()

# ============================================================
# QUESTION DETECTION
# ============================================================

QUESTION_STARTS = (
    "что", "как", "почему", "зачем", "когда", "где", "куда", "откуда",
    "какой", "какая", "какие", "какое", "чем", "кого", "кому", "сколько",
    "расскажите", "объясните", "опишите", "можете", "умеете", "знаете",
    "в чем", "в чём", "для чего", "приходилось ли",
    "работали ли", "использовали ли", "есть ли", "бывает ли",
    "what", "how", "why", "when", "where", "which", "who", "whom",
    "whose", "can you", "could you", "would you", "do you", "did you",
    "have you", "is there", "are there", "explain", "describe",
)


def looks_like_question(text):
    """Консервативный локальный фильтр перед AI-запросом."""

    value = re.sub(r"\s+", " ", (text or "")).strip()

    if len(value) < MIN_QUESTION_CHARS:
        return False

    lowered = value.casefold()

    if "?" in value:
        return True

    normalized = re.sub(r"^[\W_]+", "", lowered)

    for start in QUESTION_STARTS:
        if normalized.startswith(start + " ") or normalized == start:
            return True

    patterns = (
        r"\bрасскажите\s+о\s+себе\b",
        r"\bв\s+чём\s+разница\b",
        r"\bв\s+чем\s+разница\b",
        r"\bчто\s+такое\b",
        r"\bкак\s+работает\b",
        r"\bкакие\s+есть\b",
        r"\bприведите\s+пример\b",
        r"\bобъясни(?:те)?\s+разницу\b",
        r"\bопишите\s+процесс\b",
    )

    return any(re.search(pattern, lowered) for pattern in patterns)


# ============================================================
# APPLICATION
# ============================================================

class LiveCaptionsApp(ctk.CTk):

    def __init__(self):
        super().__init__()

        self.title("LiveCaptions — субтитры и AI-помощник")
        self.geometry("1180x720")
        self.minsize(720, 440)
        self.configure(fg_color=BG)

        self.running = False
        self.closing = False
        self.capture_thread = None

        self.glossary_terms = self.load_glossary()
        self.glossary_window = None
        self.glossary_editor = None
        self.glossary_text_widget = None

        # AI assistant state

        self.assistant_enabled = tk.BooleanVar(value=True)
        self.assistant_window = None
        self.assistant_question_label = None
        self.assistant_answer_box = None
        self.assistant_status_label = None
        self.assistant_history_selector = None
        self.assistant_history_items = []
        self.assistant_history_lookup = {}
        self.screen_batch_items = []
        self.screen_batch_index = 0
        self.screen_batch_nav_label = None
        self.ai_chat_window = None
        self.ai_chat_box = None
        self.ai_chat_input = None
        self.ai_chat_history = []
        self.ai_chat_pending_attachments = []
        self.ai_chat_attachment_label = None
        self.ai_chat_context_menu = None
        self.ai_chat_context_target = None
        self.ai_chat_streaming = False
        self.ai_chat_stream_index = None

        self.ollama_model_selector = None
        self.ollama_models = []

        self.assistant_context = []
        self.pending_question_parts = []
        self.pending_question_after = None

        self.last_question_text = ""
        self.last_question_time = 0.0

        self.assistant_busy = False
        self.assistant_lock = threading.Lock()
        # Не теряем вопросы, пока AI формирует предыдущий ответ.
        self.assistant_request_queue = queue.Queue()

        # Захват экрана и визуальное обнаружение вопросов.
        self.screen_enabled = tk.BooleanVar(value=False)
        self.screen_stop_event = threading.Event()
        self.force_screen_scan = threading.Event()
        self.screen_thread = None
        self.screen_thread_once = False
        self.screen_toggle = None
        self.vision_model_selector = None
        self.vision_provider_selector = None
        self.vision_provider_var = None
        self.vision_models = []
        self.gemini_models = []
        self.screen_vision_provider = DEFAULT_SCREEN_VISION_PROVIDER
        self.last_screen_question = ""
        self.last_screen_question_time = 0.0
        self.last_screen_batch_answer = ""
        self.screen_scan_restore_windows = False
        self.screen_restore_assistant_window = False
        self.screen_restore_main_window = False

        # Окно редактора шпаргалки
        self.cheatsheet_window = None
        self.cheatsheet_editor = None

        # Database

        self.current_session_id = None
        self.db = sqlite3.connect(DATABASE_PATH)

        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("PRAGMA foreign_keys=ON")

        self.db.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                started_at TEXT NOT NULL
            )
        """)

        self.db.execute("""
            CREATE TABLE IF NOT EXISTS transcripts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                text TEXT NOT NULL,
                FOREIGN KEY (session_id) REFERENCES sessions(id)
            )
        """)

        self.db.execute("""
            CREATE INDEX IF NOT EXISTS idx_transcripts_session
            ON transcripts(session_id, id)
        """)

        self.db.execute("""
            CREATE TABLE IF NOT EXISTS assistant_answers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                question TEXT NOT NULL,
                answer TEXT NOT NULL,
                FOREIGN KEY (session_id) REFERENCES sessions(id)
            )
        """)

        self.db.execute("""
            CREATE INDEX IF NOT EXISTS idx_assistant_session
            ON assistant_answers(session_id, id)
        """)

        self.db.execute("""
            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)

        self.db.commit()

        row = self.db.execute(
            "SELECT value FROM app_settings WHERE key = ?",
            ("ollama_model",)
        ).fetchone()

        self.selected_ollama_model = (
            row[0] if row else DEFAULT_OLLAMA_MODEL
        )

        row = self.db.execute(
            "SELECT value FROM app_settings WHERE key = ?",
            ("screen_vision_provider",)
        ).fetchone()
        self.screen_vision_provider = (
            row[0] if row and row[0] in ("Gemini", "Ollama")
            else DEFAULT_SCREEN_VISION_PROVIDER
        )

        row = self.db.execute(
            "SELECT value FROM app_settings WHERE key = ?",
            ("vision_model",)
        ).fetchone()
        default_screen_model = (
            GEMINI_VISION_MODEL
            if self.screen_vision_provider == "Gemini"
            else DEFAULT_VISION_MODEL
        )
        # Сохраняем выбранную пользователем модель.
        # Gemini 3.5 Flash-Lite используется только как значение по умолчанию,
        # если пользователь ещё не выбирал модель.
        self.selected_vision_model = row[0] if row else default_screen_model

        # Загружаем шпаргалку из SQLite. При первом запуске она пустая.
        row = self.db.execute(
            "SELECT value FROM app_settings WHERE key = ?",
            ("assistant_cheatsheet",)
        ).fetchone()

        self.assistant_cheatsheet = row[0] if row else ""

        row = self.db.execute(
            "SELECT value FROM app_settings WHERE key = ?",
            ("audio_device_name",)
        ).fetchone()
        self.selected_audio_device = (
            row[0] if row else "Автоматически (системный звук)"
        )
        self.audio_device_var = ctk.StringVar(value=self.selected_audio_device)
        self.audio_device_selector = None

        self.ollama_model_var = ctk.StringVar(
            value=self.selected_ollama_model
        )
        self.vision_model_var = ctk.StringVar(
            value=self.selected_vision_model
        )
        self.vision_provider_var = ctk.StringVar(
            value=self.screen_vision_provider
        )

        self.grid_rowconfigure(1, weight=1)
        self.grid_columnconfigure(0, weight=1)

        # ----------------------------------------------------
        # STATUS BAR
        # ----------------------------------------------------

        status = ctk.CTkFrame(self, fg_color="transparent")
        status.grid(row=0, column=0, sticky="ew", padx=24, pady=(18, 8))

        self.dot = ctk.CTkLabel(
            status,
            text="●",
            text_color="#f5a524",
            font=("Segoe UI", 14)
        )
        self.dot.pack(side="left")

        self.status_label = ctk.CTkLabel(
            status,
            text="Готово к запуску",
            text_color=MUTED,
            font=("Segoe UI", 14)
        )
        self.status_label.pack(side="left", padx=(8, 0))

        self.ai_chat_btn = ctk.CTkButton(
            status,
            text="AI чат",
            width=78,
            height=30,
            fg_color=NEUTRAL,
            hover_color="#363c4a",
            text_color=TEXT,
            command=self.open_ai_chat
        )
        self.ai_chat_btn.pack(side="left", padx=(14, 8))

        self.update_check_btn = ctk.CTkButton(
            status,
            text="Проверить обновления",
            width=142,
            height=30,
            fg_color=NEUTRAL,
            hover_color="#363c4a",
            text_color=TEXT,
            command=lambda: self.check_for_updates(manual=True)
        )
        self.update_check_btn.pack(side="left", padx=(0, 8))

        ctk.CTkLabel(
            status,
            text="Источник звука:",
            text_color=MUTED,
            font=("Segoe UI", 11)
        ).pack(side="left", padx=(2, 5))

        self.audio_device_selector = ctk.CTkOptionMenu(
            status,
            values=["Автоматически (системный звук)"],
            variable=self.audio_device_var,
            width=180,
            height=30,
            command=self.on_audio_device_changed
        )
        self.audio_device_selector.pack(side="left")

        opacity_controls = ctk.CTkFrame(
            status,
            fg_color="transparent"
        )
        opacity_controls.pack(side="right")

        ctk.CTkLabel(
            opacity_controls,
            text="Прозрачность",
            text_color=MUTED,
            font=("Segoe UI", 12)
        ).pack(side="left", padx=(0, 8))

        self.opacity_slider = ctk.CTkSlider(
            opacity_controls,
            from_=0.30,
            to=1.0,
            number_of_steps=70,
            width=140,
            height=16,
            command=self.change_opacity
        )
        self.opacity_slider.set(1.0)
        self.opacity_slider.pack(side="left", padx=(0, 8))

        self.opacity_label = ctk.CTkLabel(
            opacity_controls,
            text="100%",
            text_color=MUTED,
            font=("Segoe UI", 12),
            width=42
        )
        self.opacity_label.pack(side="left")

        self.attributes("-alpha", 1.0)

        # ----------------------------------------------------
        # SUBTITLES
        # ----------------------------------------------------

        self.textbox = ctk.CTkTextbox(
            self,
            fg_color=PANEL,
            text_color=TEXT,
            font=("Segoe UI", 24),
            corner_radius=16,
            wrap="word",
            border_width=1,
            border_color="#232733",
            spacing3=10
        )

        self.textbox.grid(
            row=1,
            column=0,
            sticky="nsew",
            padx=24,
            pady=8
        )

        self.text_widget = self.textbox._textbox
        self.text_widget.configure(
            state="normal",
            exportselection=False
        )

        self.text_widget.tag_configure(
            "gemini_interim",
            foreground="#8b93a1"
        )

        self.text_widget.mark_set("gemini_interim_start", "end-1c")
        self.text_widget.mark_gravity("gemini_interim_start", "left")

        self.text_widget.bind(
            "<Control-KeyPress>",
            self._handle_ctrl_key,
            add="+"
        )

        self.text_widget.bind(
            "<Control-Insert>",
            self._copy_selection_shortcut,
            add="+"
        )

        self.text_widget.bind(
            "<Shift-Insert>",
            self._paste_shortcut,
            add="+"
        )

        self.text_widget.bind(
            "<Button-3>",
            self._show_text_context_menu,
            add="+"
        )

        self.text_context_menu = tk.Menu(self, tearoff=0)

        self.text_context_menu.add_command(
            label="Копировать",
            command=self._copy_selection_shortcut
        )

        self.text_context_menu.add_command(
            label="Вставить",
            command=self._paste_shortcut
        )

        self.text_context_menu.add_command(
            label="Вырезать",
            command=self._cut_selection
        )

        self.text_context_menu.add_separator()

        self.text_context_menu.add_command(
            label="Выделить всё",
            command=self._select_all
        )

        # ----------------------------------------------------
        # BUTTON BAR
        # ----------------------------------------------------

        bar = ctk.CTkFrame(self, fg_color="transparent")
        bar.grid(
            row=2,
            column=0,
            sticky="ew",
            padx=24,
            pady=(8, 20)
        )

        common = {
            "height": 42,
            "corner_radius": 10,
            "font": ("Segoe UI Semibold", 13)
        }

        self.model_choice = ctk.StringVar(value="Whisper")

        self.model_selector = ctk.CTkOptionMenu(
            bar,
            values=["Whisper", "Gemini"],
            variable=self.model_choice,
            width=115,
            height=42,
            fg_color=NEUTRAL,
            button_color=ACCENT,
            button_hover_color="#3a74e0",
            dropdown_fg_color=PANEL,
            font=("Segoe UI", 13)
        )

        self.model_selector.pack(side="left", padx=(0, 8))

        self.start_btn = ctk.CTkButton(
            bar,
            text="▶ Начать",
            width=115,
            fg_color=ACCENT,
            hover_color="#3a74e0",
            command=self.on_start,
            **common
        )

        self.stop_btn = ctk.CTkButton(
            bar,
            text="■ Остановить",
            width=125,
            fg_color=DANGER,
            hover_color="#c93a3f",
            command=self.on_stop,
            **common
        )

        self.clear_btn = ctk.CTkButton(
            bar,
            text="Очистить",
            width=95,
            fg_color=NEUTRAL,
            hover_color="#363c4a",
            text_color=TEXT,
            command=self.clear,
            **common
        )

        self.start_btn.pack(side="left")
        self.stop_btn.pack(side="left", padx=8)
        self.clear_btn.pack(side="left")

        self.glossary_btn = ctk.CTkButton(
            bar,
            text=self.glossary_button_text(),
            width=120,
            fg_color=NEUTRAL,
            hover_color="#363c4a",
            text_color=TEXT,
            command=self.open_glossary,
            **common
        )

        self.glossary_btn.pack(side="left", padx=(8, 0))

        self.copy_btn = ctk.CTkButton(
            bar,
            text="Копировать",
            width=105,
            fg_color=NEUTRAL,
            hover_color="#363c4a",
            text_color=TEXT,
            command=self.copy_text,
            **common
        )

        self.copy_btn.pack(side="left", padx=(8, 0))

        self.export_btn = ctk.CTkButton(
            bar,
            text="Экспорт TXT",
            width=105,
            fg_color=NEUTRAL,
            hover_color="#363c4a",
            text_color=TEXT,
            command=self.export_transcript,
            **common
        )

        self.export_btn.pack(side="left", padx=(8, 0))

        self.assistant_btn = ctk.CTkButton(
            bar,
            text="AI-помощник",
            width=125,
            fg_color="#245b48",
            hover_color="#1d493a",
            text_color=TEXT,
            command=self.open_assistant,
            **common
        )

        self.assistant_btn.pack(side="left", padx=(8, 0))

        self.assistant_toggle = ctk.CTkCheckBox(
            bar,
            text="Автоответы",
            variable=self.assistant_enabled,
            onvalue=True,
            offvalue=False,
            text_color=MUTED,
            font=("Segoe UI", 12),
            checkbox_width=18,
            checkbox_height=18
        )

        self.assistant_toggle.pack(side="left", padx=(12, 0))

        self.stop_btn.configure(state="disabled")

        self.protocol("WM_DELETE_WINDOW", self.close)

        self.after(100, self.update_ui)
        self.after(250, self.process_assistant_queue)
        self.after(900, self.refresh_audio_devices)
        # Проверяем GitHub Releases в фоне, не задерживая запуск интерфейса.
        self.after(1800, self.check_for_updates)

    # ========================================================
    # APPLICATION UPDATES
    # ========================================================

    def check_for_updates(self, manual=False):
        if manual:
            self.set_status("Проверяю обновления...", TEXT, ACCENT)
        check_for_updates_async(
            self,
            self.handle_update_available,
            notify_if_current=manual
        )

    def handle_update_available(self, release):
        if self.closing:
            return

        from tkinter import messagebox

        if release is None:
            messagebox.showinfo(
                "Обновление LiveCaptions",
                f"Установлена последняя версия: {current_version()}",
                parent=self
            )
            self.set_status("Установлена последняя версия", TEXT, SUCCESS)
            return

        version = release.get("version", "неизвестно")
        accepted = messagebox.askyesno(
            "Обновление LiveCaptions",
            f"Доступна новая версия: {version}\n"
            f"Текущая версия: {current_version()}\n\n"
            "Обновить программу сейчас?\n"
            "API-ключ, настройки и история будут сохранены.",
            parent=self
        )

        if accepted:
            self.set_status(
                "Скачивание обновления...",
                TEXT,
                ACCENT
            )
            start_update(self, release)

    # ========================================================
    # DATABASE
    # ========================================================

    def create_session(self):
        cursor = self.db.execute(
            "INSERT INTO sessions (started_at) VALUES (?)",
            (datetime.now().isoformat(timespec="seconds"),)
        )

        self.db.commit()
        self.current_session_id = cursor.lastrowid

    def save_transcript(self, text):
        if not text or not text.strip():
            return

        if self.current_session_id is None:
            return

        self.db.execute(
            """
            INSERT INTO transcripts (session_id, created_at, text)
            VALUES (?, ?, ?)
            """,
            (
                self.current_session_id,
                datetime.now().isoformat(timespec="milliseconds"),
                text.strip()
            )
        )

        self.db.commit()

    def save_assistant_answer(self, question, answer):
        if self.current_session_id is None:
            return

        self.db.execute(
            """
            INSERT INTO assistant_answers
            (session_id, created_at, question, answer)
            VALUES (?, ?, ?, ?)
            """,
            (
                self.current_session_id,
                datetime.now().isoformat(timespec="milliseconds"),
                question,
                answer
            )
        )

        self.db.commit()

    def trim_visible_text(self):
        widget = self.text_widget

        line_count = int(
            widget.index("end-1c").split(".")[0]
        )

        if line_count > MAX_VISIBLE_LINES:
            excess = line_count - MAX_VISIBLE_LINES
            widget.delete("1.0", f"{excess + 1}.0")

    def export_transcript(self):
        if self.current_session_id is None:
            self.set_status("Нет активной сессии", MUTED, MUTED)
            return

        filepath = filedialog.asksaveasfilename(
            defaultextension=".txt",
            filetypes=[("Текстовые файлы", "*.txt")],
            initialfile="interview_transcript.txt"
        )

        if not filepath:
            return

        cursor = self.db.execute(
            """
            SELECT created_at, text
            FROM transcripts
            WHERE session_id = ?
            ORDER BY id
            """,
            (self.current_session_id,)
        )

        try:
            count = 0

            with open(filepath, "w", encoding="utf-8") as file:
                for created_at, text in cursor:
                    file.write(f"[{created_at}] {text}\n")
                    count += 1

            self.set_status(
                f"Экспортировано фрагментов: {count}",
                TEXT,
                SUCCESS
            )

        except Exception as error:
            print("[EXPORT ERROR]", repr(error))
            self.set_status(
                f"Ошибка экспорта: {error}",
                DANGER,
                DANGER
            )

    # ========================================================
    # REAL-TIME INTERVIEW ASSISTANT
    # ========================================================

    def open_ai_chat(self):
        if self.ai_chat_window is not None:
            try:
                if self.ai_chat_window.winfo_exists():
                    self.ai_chat_window.deiconify()
                    self.ai_chat_window.lift()
                    return
            except Exception:
                self.ai_chat_window = None

        win = ctk.CTkToplevel(self)
        self.ai_chat_window = win
        win.title("LiveCaptions — AI Chat")
        win.geometry("680x720")
        win.minsize(480, 360)
        win.configure(fg_color=BG)

        header = ctk.CTkFrame(win, fg_color="transparent")
        header.pack(fill="x", padx=18, pady=(16, 8))
        ctk.CTkLabel(
            header, text="AI Chat по субтитрам",
            font=("Segoe UI Semibold", 20), text_color=TEXT
        ).pack(side="left")
        ctk.CTkLabel(
            header, text="Автоответы синхронизированы с главным окном",
            text_color=MUTED, font=("Segoe UI", 11)
        ).pack(side="right")

        self.ai_chat_box = ctk.CTkTextbox(
            win, fg_color=PANEL, text_color=TEXT,
            font=("Segoe UI", 14), wrap="word", corner_radius=10
        )
        self.ai_chat_box.pack(fill="both", expand=True, padx=18, pady=(0, 8))

        attachment_bar = ctk.CTkFrame(win, fg_color="transparent")
        attachment_bar.pack(fill="x", padx=18, pady=(0, 6))
        ctk.CTkButton(
            attachment_bar, text="Прикрепить файлы", width=145, height=32,
            fg_color=NEUTRAL, hover_color="#363c4a",
            command=self.attach_ai_chat_files
        ).pack(side="left")
        self.ai_chat_attachment_label = ctk.CTkLabel(
            attachment_bar, text="Поддерживаются изображения, PDF, DOCX, TXT и MD",
            text_color=MUTED, font=("Segoe UI", 11), anchor="w"
        )
        self.ai_chat_attachment_label.pack(side="left", padx=10, fill="x", expand=True)
        ctk.CTkButton(
            attachment_bar, text="Очистить", width=78, height=32,
            fg_color=NEUTRAL, hover_color="#363c4a",
            command=self.clear_ai_chat_attachments
        ).pack(side="right")

        composer = ctk.CTkFrame(win, fg_color="transparent")
        composer.pack(fill="x", padx=18, pady=(0, 16))
        self.ai_chat_input = ctk.CTkEntry(
            composer, placeholder_text="Напиши сообщение AI...",
            height=42, font=("Segoe UI", 14)
        )
        self.ai_chat_input.pack(side="left", fill="x", expand=True, padx=(0, 8))
        self.ai_chat_input.bind("<Return>", self.send_ai_chat_message)
        ctk.CTkButton(
            composer, text="Отправить", width=105, height=42,
            command=self.send_ai_chat_message
        ).pack(side="right")

        self.ai_chat_context_menu = tk.Menu(win, tearoff=0)
        self.ai_chat_context_menu.add_command(
            label="Копировать", command=lambda: self._ai_chat_clipboard_action(None, "copy")
        )
        self.ai_chat_context_menu.add_command(
            label="Вставить", command=lambda: self._ai_chat_clipboard_action(None, "paste")
        )
        self.ai_chat_context_menu.add_command(
            label="Вырезать", command=lambda: self._ai_chat_clipboard_action(None, "cut")
        )
        self.ai_chat_context_menu.add_separator()
        self.ai_chat_context_menu.add_command(
            label="Выделить всё", command=lambda: self._ai_chat_clipboard_action(None, "select_all")
        )
        self._bind_ai_chat_shortcuts(self.ai_chat_input._entry)
        self._bind_ai_chat_shortcuts(self.ai_chat_box._textbox)

        self.render_ai_chat()
        win.protocol("WM_DELETE_WINDOW", win.withdraw)

    def _bind_ai_chat_shortcuts(self, widget):
        widget.bind(
            "<Control-KeyPress>",
            lambda event, target=widget: self._handle_ai_chat_ctrl_key(event, target),
            add="+"
        )
        widget.bind(
            "<Button-3>",
            lambda event, target=widget: self._show_ai_chat_context_menu(event, target),
            add="+"
        )

    def _handle_ai_chat_ctrl_key(self, event, widget):
        keycode = getattr(event, "keycode", None)
        actions = {67: "copy", 86: "paste", 88: "cut", 65: "select_all"}
        action = actions.get(keycode)
        if action:
            return self._ai_chat_clipboard_action(event, action, widget)
        return None

    def _show_ai_chat_context_menu(self, event, widget):
        self.ai_chat_context_target = widget
        try:
            self.ai_chat_context_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.ai_chat_context_menu.grab_release()
        return "break"

    def _ai_chat_clipboard_action(self, event=None, action="copy", widget=None):
        widget = widget or self.ai_chat_context_target
        if widget is None:
            return "break"
        try:
            is_textbox = hasattr(widget, "tag_ranges")
            ranges = widget.tag_ranges("sel") if is_textbox else None
            if action == "select_all":
                if is_textbox:
                    widget.tag_add("sel", "1.0", "end-1c")
                    widget.mark_set("insert", "end-1c")
                else:
                    widget.select_range(0, "end")
                    widget.icursor("end")
                widget.focus_set()
                return "break"

            if action in ("copy", "cut"):
                if is_textbox:
                    if len(ranges) < 2:
                        return "break"
                    selected = widget.get(ranges[0], ranges[1])
                else:
                    if not widget.selection_present():
                        return "break"
                    selected = widget.selection_get()
                if selected:
                    self.clipboard_clear()
                    self.clipboard_append(selected)
                    self.update_idletasks()
                if action == "copy":
                    return "break"

            if action in ("paste", "cut"):
                if str(widget.cget("state")) == "disabled":
                    return "break"
                if action == "cut":
                    if is_textbox:
                        widget.delete(ranges[0], ranges[1])
                    else:
                        widget.delete("sel.first", "sel.last")
                else:
                    pasted = self.clipboard_get()
                    if is_textbox:
                        current = widget.tag_ranges("sel")
                        if len(current) >= 2:
                            widget.delete(current[0], current[1])
                        widget.insert("insert", pasted)
                        widget.see("insert")
                    else:
                        if widget.selection_present():
                            widget.delete("sel.first", "sel.last")
                        widget.insert("insert", pasted)
                widget.focus_set()
        except Exception as error:
            print("[AI CHAT CLIPBOARD ERROR]", repr(error))
        return "break"

    def attach_ai_chat_files(self):
        paths = filedialog.askopenfilenames(
            title="Выбрать файлы для AI",
            filetypes=[
                ("Поддерживаемые файлы", "*.png *.jpg *.jpeg *.webp *.gif *.bmp *.pdf *.docx *.txt *.md *.csv *.json"),
                ("Изображения", "*.png *.jpg *.jpeg *.webp *.gif *.bmp"),
                ("Документы", "*.pdf *.docx *.txt *.md *.csv *.json"),
                ("Все файлы", "*.*")
            ]
        )
        if not paths:
            return

        added = []
        errors = []
        text_extensions = {".txt", ".md", ".csv", ".json", ".log"}
        image_extensions = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}

        for filepath in paths:
            path = Path(filepath)
            try:
                raw = path.read_bytes()
                if len(raw) > 20 * 1024 * 1024:
                    raise ValueError("файл больше 20 МБ")
                suffix = path.suffix.casefold()
                item = {"name": path.name, "mime_type": "", "data": "", "text": ""}

                if suffix in image_extensions:
                    if suffix in (".gif", ".bmp"):
                        from PIL import Image
                        converted = io.BytesIO()
                        with Image.open(io.BytesIO(raw)) as image_file:
                            image_file.convert("RGB").save(
                                converted, format="JPEG", quality=95
                            )
                        raw = converted.getvalue()
                        item["mime_type"] = "image/jpeg"
                    else:
                        item["mime_type"] = mimetypes.guess_type(path.name)[0] or "image/jpeg"
                    item["data"] = base64.b64encode(raw).decode("ascii")
                elif suffix in text_extensions:
                    try:
                        content = raw.decode("utf-8-sig")
                    except UnicodeDecodeError:
                        content = raw.decode("cp1251")
                    item["text"] = content[:100000]
                elif suffix == ".pdf":
                    try:
                        from pypdf import PdfReader
                    except ImportError as error:
                        raise RuntimeError("для PDF установи pypdf") from error
                    reader = PdfReader(filepath)
                    item["text"] = "\n".join(
                        page.extract_text() or "" for page in reader.pages[:100]
                    )[:100000]
                    if not item["text"].strip():
                        item["text"] = "[В PDF не найден текст. Возможно, это скан без OCR.]"
                elif suffix == ".docx":
                    try:
                        from docx import Document
                    except ImportError as error:
                        raise RuntimeError("для DOCX установи python-docx") from error
                    document = Document(filepath)
                    paragraphs = [p.text for p in document.paragraphs if p.text.strip()]
                    for table in document.tables:
                        for row in table.rows:
                            paragraphs.append(" | ".join(cell.text for cell in row.cells))
                    item["text"] = "\n".join(paragraphs)[:100000]
                else:
                    raise ValueError("формат не поддерживается")
                added.append(item)
            except Exception as error:
                errors.append(f"{path.name}: {error}")

        self.ai_chat_pending_attachments.extend(added)
        if self.ai_chat_attachment_label is not None:
            names = ", ".join(item["name"] for item in self.ai_chat_pending_attachments)
            self.ai_chat_attachment_label.configure(
                text=f"Вложений: {len(self.ai_chat_pending_attachments)} · {names[:180]}",
                text_color=TEXT if added else MUTED
            )
        if errors:
            self.set_status("Не удалось добавить: " + "; ".join(errors), DANGER, DANGER)
        elif added:
            self.set_status(f"Добавлено файлов: {len(added)}", TEXT, SUCCESS)

    def clear_ai_chat_attachments(self):
        self.ai_chat_pending_attachments.clear()
        if self.ai_chat_attachment_label is not None:
            self.ai_chat_attachment_label.configure(
                text="Поддерживаются изображения, PDF, DOCX, TXT и MD",
                text_color=MUTED
            )

    def send_ai_chat_message(self, event=None):
        if self.ai_chat_input is None:
            return "break" if event is not None else None
        message = self.ai_chat_input.get().strip()
        attachments = list(self.ai_chat_pending_attachments)
        if not message and not attachments:
            return "break" if event is not None else None
        if not message:
            message = "Проанализируй прикреплённые файлы и объясни их содержимое."
        self.ai_chat_input.delete(0, "end")
        self.clear_ai_chat_attachments()
        attachment_names = ", ".join(item["name"] for item in attachments)
        display_message = message
        if attachment_names:
            display_message += f"\n[Вложения: {attachment_names}]"
        self.append_ai_chat_message("Вы", display_message)
        self.submit_assistant_question(
            message, list(self.assistant_context), chat_mode=True,
            attachments=attachments
        )
        return "break" if event is not None else None

    def render_ai_chat(self):
        if self.ai_chat_box is None:
            return
        try:
            if not self.ai_chat_box.winfo_exists():
                return
            self.ai_chat_box.configure(state="normal")
            self.ai_chat_box.delete("1.0", "end")
            for role, message in self.ai_chat_history[-300:]:
                if role == "AI":
                    message = self._remove_ai_asterisks(message)
                self.ai_chat_box.insert("end", f"{role}: {message}\n\n")
            self.ai_chat_box.see("end")
            self.ai_chat_box.configure(state="disabled")
        except Exception as error:
            print("[AI CHAT UI ERROR]", repr(error))

    def append_ai_chat_message(self, role, message):
        message = re.sub(r"\s+", " ", (message or "")).strip()
        if not message:
            return
        self.ai_chat_history.append((role, message))
        overflow = max(0, len(self.ai_chat_history) - 300)
        if overflow:
            self.ai_chat_history = self.ai_chat_history[overflow:]
            if self.ai_chat_stream_index is not None:
                self.ai_chat_stream_index -= overflow
                if self.ai_chat_stream_index < 0:
                    self.ai_chat_stream_index = None
                    self.ai_chat_streaming = False
        self.render_ai_chat()

    def begin_ai_chat_reply(self):
        self.ai_chat_history.append(("AI", ""))
        if len(self.ai_chat_history) > 300:
            self.ai_chat_history = self.ai_chat_history[-300:]
        self.ai_chat_stream_index = len(self.ai_chat_history) - 1
        self.ai_chat_streaming = True
        self.render_ai_chat()

    def append_ai_chat_stream(self, fragment):
        fragment = self._remove_ai_asterisks(fragment)
        if not fragment:
            return
        index = self.ai_chat_stream_index
        if (
            index is None
            or index < 0
            or index >= len(self.ai_chat_history)
            or self.ai_chat_history[index][0] != "AI"
        ):
            self.begin_ai_chat_reply()
            index = self.ai_chat_stream_index
        role, previous = self.ai_chat_history[index]
        self.ai_chat_history[index] = (role, previous + fragment)
        self.render_ai_chat()

    def open_assistant(self):
        if self.assistant_window is not None:
            try:
                if self.assistant_window.winfo_exists():
                    self.assistant_window.deiconify()
                    self.assistant_window.lift()
                    self.assistant_window.focus_force()
                    return
            except Exception:
                self.assistant_window = None

        win = ctk.CTkToplevel(self)
        self.assistant_window = win

        win.title("LiveCaptions — AI-помощник")
        win.geometry("720x660")
        win.minsize(520, 440)
        win.configure(fg_color=BG)

        header = ctk.CTkFrame(win, fg_color="transparent")
        header.pack(fill="x", padx=20, pady=(18, 8))

        ctk.CTkLabel(
            header,
            text="AI-помощник на собеседовании",
            font=("Segoe UI Semibold", 20),
            text_color=TEXT
        ).pack(anchor="w")

        self.assistant_status_label = ctk.CTkLabel(
            header,
            text=(
                "Ожидаю вопрос. Автоответы включены."
                if self.assistant_enabled.get()
                else "Автоответы выключены."
            ),
            text_color=MUTED,
            font=("Segoe UI", 12)
        )

        self.assistant_status_label.pack(
            anchor="w",
            pady=(5, 0)
        )

        # ----------------------------------------------------
        # OLLAMA MODEL SELECTOR
        # ----------------------------------------------------

        model_frame = ctk.CTkFrame(
            win,
            fg_color="transparent"
        )

        model_frame.pack(
            fill="x",
            padx=20,
            pady=(10, 4)
        )

        ctk.CTkLabel(
            model_frame,
            text="Модель Ollama (локальный режим):",
            text_color=MUTED,
            font=("Segoe UI", 12)
        ).pack(side="left", padx=(0, 10))

        self.ollama_model_selector = ctk.CTkOptionMenu(
            model_frame,
            values=[self.selected_ollama_model],
            variable=self.ollama_model_var,
            width=230,
            command=self.on_ollama_model_changed
        )

        self.ollama_model_selector.pack(side="left")

        ctk.CTkButton(
            model_frame,
            text="Обновить",
            width=90,
            fg_color=NEUTRAL,
            hover_color="#363c4a",
            command=self.refresh_ollama_models
        ).pack(side="left", padx=8)

        # Кнопка открытия редактора контекста
        ctk.CTkButton(
            model_frame,
            text="Шпаргалка",
            width=110,
            fg_color=NEUTRAL,
            hover_color="#363c4a",
            command=self.open_cheatsheet
        ).pack(side="left", padx=8)

        # Ollama не проверяем автоматически: пользователь может работать
        # только через Gemini. Список Ollama обновляется вручную кнопкой выше.

        # Переключатель управляет всем AI-конвейером: чтением экрана и ответами.
        # В режиме Gemini обе задачи выполняются через Gemini API.
        # В режиме Ollama используются локальные модели Ollama.
        screen_frame = ctk.CTkFrame(
            win,
            fg_color=PANEL,
            corner_radius=10
        )
        screen_frame.pack(fill="x", padx=20, pady=(8, 2))

        self.screen_toggle = ctk.CTkCheckBox(
            screen_frame,
            text="Анализировать экран",
            variable=self.screen_enabled,
            command=self.toggle_screen_capture,
            text_color=TEXT,
            font=("Segoe UI", 12),
            checkbox_width=18,
            checkbox_height=18
        )
        self.screen_toggle.pack(side="left", padx=(12, 10), pady=10)

        ctk.CTkLabel(
            screen_frame,
            text="Движок:",
            text_color=MUTED,
            font=("Segoe UI", 12)
        ).pack(side="left", padx=(4, 6))

        self.vision_provider_selector = ctk.CTkOptionMenu(
            screen_frame,
            values=["Gemini", "Ollama"],
            variable=self.vision_provider_var,
            width=105,
            command=self.on_screen_vision_provider_changed
        )
        self.vision_provider_selector.pack(side="left", padx=(0, 8), pady=7)

        self.vision_model_selector = ctk.CTkOptionMenu(
            screen_frame,
            values=[self.selected_vision_model],
            variable=self.vision_model_var,
            width=170,
            command=self.on_vision_model_changed
        )
        self.vision_model_selector.pack(side="left", padx=(0, 6), pady=7)

        self.gemini_models_refresh_button = ctk.CTkButton(
            screen_frame, text="Обновить", width=76,
            command=self.refresh_gemini_models
        )
        self.gemini_models_refresh_button.pack(side="left", padx=(0, 6), pady=7)
        self.on_screen_vision_provider_changed(self.screen_vision_provider)

        ctk.CTkButton(
            screen_frame,
            text="Сканировать",
            width=105,
            fg_color=NEUTRAL,
            hover_color="#363c4a",
            command=self.scan_screen_now
        ).pack(side="right", padx=10, pady=7)

        ctk.CTkLabel(
            win,
            text=(
                "Анализ экрана: выбранная в списке модель Gemini или Ollama. "
                "Субтитры: Gemini 3.5 Transcribe Live. "
                "Для Gemini нужен GEMINI_API_KEY. В режиме Ollama анализ экрана "
                "выполняется локально (нужна vision-модель). Снимки не сохраняются."
            ),
            text_color=MUTED,
            font=("Segoe UI", 10),
            justify="left",
            anchor="w",
            wraplength=680
        ).pack(fill="x", padx=22, pady=(2, 4))

        ctk.CTkLabel(
            win,
            text="ПОСЛЕДНИЙ ВОПРОС",
            text_color=MUTED,
            font=("Segoe UI Semibold", 11)
        ).pack(anchor="w", padx=20, pady=(12, 5))

        self.assistant_question_label = ctk.CTkLabel(
            win,
            text="Пока вопросов нет",
            fg_color=PANEL,
            corner_radius=12,
            text_color=TEXT,
            font=("Segoe UI", 16),
            justify="left",
            anchor="w",
            wraplength=660
        )

        self.assistant_question_label.pack(
            fill="x",
            padx=20,
            ipady=14,
            ipadx=12
        )

        screen_nav = ctk.CTkFrame(win, fg_color="transparent")
        screen_nav.pack(fill="x", padx=20, pady=(6, 0))
        ctk.CTkButton(
            screen_nav, text="← Предыдущий", width=125,
            fg_color=NEUTRAL, hover_color="#363c4a",
            command=self.show_previous_screen_question
        ).pack(side="left")
        self.screen_batch_nav_label = ctk.CTkLabel(
            screen_nav, text="Нет списка вопросов",
            text_color=MUTED, font=("Segoe UI", 11)
        )
        self.screen_batch_nav_label.pack(side="left", padx=12)
        ctk.CTkButton(
            screen_nav, text="Следующий →", width=125,
            fg_color=NEUTRAL, hover_color="#363c4a",
            command=self.show_next_screen_question
        ).pack(side="right")

        ctk.CTkLabel(
            win,
            text="ПРЕДЛОЖЕННЫЙ ОТВЕТ",
            text_color=MUTED,
            font=("Segoe UI Semibold", 11)
        ).pack(anchor="w", padx=20, pady=(18, 5))

        self.assistant_answer_box = ctk.CTkTextbox(
            win,
            fg_color=PANEL,
            text_color=TEXT,
            font=("Segoe UI", 16),
            corner_radius=12,
            wrap="word",
            border_width=1,
            border_color="#232733"
        )

        self.assistant_answer_box.pack(
            fill="both",
            expand=True,
            padx=20,
            pady=(0, 12)
        )

        self.assistant_answer_box.insert(
            "1.0",
            "Ответы будут появляться здесь автоматически после обнаружения вопроса."
        )

        self.assistant_answer_box.configure(state="disabled")

        controls = ctk.CTkFrame(win, fg_color="transparent")
        controls.pack(fill="x", padx=20, pady=(0, 18))

        ctk.CTkButton(
            controls,
            text="Скопировать ответ",
            width=160,
            command=self.copy_assistant_answer
        ).pack(side="left")

        ctk.CTkButton(
            controls,
            text="Повторить последний вопрос",
            width=205,
            fg_color=NEUTRAL,
            hover_color="#363c4a",
            command=self.retry_last_question
        ).pack(side="left", padx=8)

        ctk.CTkButton(
            controls,
            text="Очистить",
            width=100,
            fg_color=NEUTRAL,
            hover_color="#363c4a",
            command=self.clear_assistant_view
        ).pack(side="right")

        self.assistant_history_selector = ctk.CTkOptionMenu(
            controls,
            values=["История вопросов"],
            width=220,
            command=self.show_assistant_history_entry,
            fg_color=NEUTRAL,
            button_color=NEUTRAL,
            button_hover_color="#363c4a",
            dropdown_fg_color=PANEL
        )
        self.assistant_history_selector.pack(side="right", padx=8)
        self.refresh_assistant_history()

        win.protocol("WM_DELETE_WINDOW", win.withdraw)

    def set_assistant_status(self, text, color=MUTED):
        if self.assistant_status_label is not None:
            try:
                if self.assistant_status_label.winfo_exists():
                    self.assistant_status_label.configure(
                        text=text,
                        text_color=color
                    )
            except Exception:
                pass

    @staticmethod
    def _remove_ai_asterisks(text):
        """Убирает Markdown-звёздочки из ответов AI перед отображением."""
        return (text or "").replace("*", "")

    def set_assistant_answer(self, text, append=False):
        """Обновляет ответ или дописывает очередной фрагмент потока."""
        text = self._remove_ai_asterisks(text)
        if self.assistant_answer_box is None:
            return

        try:
            if not self.assistant_answer_box.winfo_exists():
                return

            self.assistant_answer_box.configure(state="normal")
            if not append:
                self.assistant_answer_box.delete("1.0", "end")
            self.assistant_answer_box.insert("end" if append else "1.0", text)
            self.assistant_answer_box.see("end")
            self.assistant_answer_box.configure(state="disabled")

        except Exception as error:
            print("[ASSISTANT UI ERROR]", repr(error))

    def refresh_assistant_history(self):
        """Загружает вопросы и ответы текущей сессии в список выбора."""
        if self.assistant_history_selector is None:
            return

        self.assistant_history_items = []
        self.assistant_history_lookup = {}

        if self.current_session_id is not None:
            try:
                rows = self.db.execute(
                    """
                    SELECT question, answer, created_at
                    FROM assistant_answers
                    WHERE session_id = ?
                    ORDER BY id DESC
                    LIMIT 100
                    """,
                    (self.current_session_id,)
                ).fetchall()
                self.assistant_history_items = list(reversed(rows))
            except Exception as error:
                print("[ASSISTANT HISTORY ERROR]", repr(error))

        values = []
        for index, (question, answer, created_at) in enumerate(
            self.assistant_history_items, start=1
        ):
            stamp = (created_at or "")[11:16]
            label = f"{index}. {stamp} {question[:48]}"
            values.append(label)
            self.assistant_history_lookup[label] = (question, answer)

        if not values:
            values = ["История вопросов"]

        self.assistant_history_selector.configure(values=values)
        self.assistant_history_selector.set(values[-1])

    def show_assistant_history_entry(self, label):
        """Показывает сохранённый ответ выбранного вопроса."""
        item = self.assistant_history_lookup.get(label)
        if not item:
            return

        question, answer = item
        try:
            saved_items = json.loads(answer)
        except (json.JSONDecodeError, TypeError):
            saved_items = None
        if isinstance(saved_items, list) and saved_items:
            self.screen_batch_items = [
                {
                    "id": entry.get("id", index),
                    "author": str(entry.get("author") or "Unknown"),
                    "question": str(entry.get("question") or ""),
                    "answer": str(entry.get("answer") or "")
                }
                for index, entry in enumerate(saved_items, start=1)
                if isinstance(entry, dict) and entry.get("question") and entry.get("answer")
            ]
            self.show_screen_batch_item(0)
        else:
            self.screen_batch_items = []
            if self.assistant_question_label is not None:
                self.assistant_question_label.configure(text=question)
            self.set_assistant_answer(answer)
            if self.screen_batch_nav_label is not None:
                self.screen_batch_nav_label.configure(text="Обычный ответ")
        self.set_assistant_status("Просмотр сохранённого ответа", MUTED)

    def copy_assistant_answer(self):
        if self.assistant_answer_box is None:
            return

        try:
            answer = self.assistant_answer_box.get(
                "1.0",
                "end-1c"
            ).strip()

            if answer:
                self.clipboard_clear()
                self.clipboard_append(answer)
                self.set_assistant_status(
                    "Ответ скопирован",
                    SUCCESS
                )

        except Exception as error:
            print("[ASSISTANT COPY ERROR]", repr(error))

    def clear_assistant_view(self):
        if self.assistant_question_label is not None:
            self.assistant_question_label.configure(
                text="Пока вопросов нет"
            )

        self.screen_batch_items = []
        self.screen_batch_index = 0
        if self.screen_batch_nav_label is not None:
            self.screen_batch_nav_label.configure(text="Нет списка вопросов")
        self.set_assistant_answer("Ожидаю следующий вопрос.")
        self.set_assistant_status("Ожидаю вопрос", MUTED)

    def retry_last_question(self):
        if not self.last_question_text:
            self.set_assistant_status(
                "Нет вопроса для повтора",
                MUTED
            )
            return

        self.submit_assistant_question(
            self.last_question_text,
            list(self.assistant_context)
        )

    def feed_assistant_text(self, text):
        """Вызывается UI-потоком после финального ASR-фрагмента."""

        clean = re.sub(r"\s+", " ", (text or "")).strip()

        if not clean:
            return

        self.append_ai_chat_message("Субтитры", clean)

        self.assistant_context.append(clean)
        self.assistant_context = (
            self.assistant_context[-MAX_CONTEXT_FRAGMENTS:]
        )

        if not self.assistant_enabled.get():
            return

        self.pending_question_parts.append(clean)
        self.pending_question_parts = self.pending_question_parts[-4:]

        candidate = " ".join(
            self.pending_question_parts
        ).strip()

        if looks_like_question(candidate):

            if self.pending_question_after is not None:
                try:
                    self.after_cancel(
                        self.pending_question_after
                    )
                except Exception:
                    pass

            self.pending_question_after = self.after(
                QUESTION_DEBOUNCE_MS,
                self.dispatch_pending_question
            )

        elif len(candidate) > 700:
            self.pending_question_parts = (
                self.pending_question_parts[-2:]
            )

    def dispatch_pending_question(self):
        self.pending_question_after = None

        question = " ".join(
            self.pending_question_parts
        ).strip()

        self.pending_question_parts.clear()

        if not looks_like_question(question):
            return

        now = datetime.now().timestamp()

        normalized = re.sub(
            r"\W+",
            "",
            question.casefold()
        )

        previous = re.sub(
            r"\W+",
            "",
            self.last_question_text.casefold()
        )

        if (
            normalized
            and normalized == previous
            and now - self.last_question_time < 25
        ):
            return

        self.last_question_text = question
        self.last_question_time = now

        self.submit_assistant_question(
            question,
            list(self.assistant_context)
        )

    def submit_assistant_question(self, question, context, chat_mode=False, attachments=None):
        if not question.strip() and not attachments:
            return
        attachments = attachments or []

        with self.assistant_lock:

            if self.assistant_busy:
                self.assistant_request_queue.put(
                    (question, context, chat_mode, attachments)
                )
                self.set_assistant_status(
                    "Формирую ответ; следующий вопрос добавлен в очередь",
                    ACCENT
                )
                return

            self.assistant_busy = True

        if not chat_mode:
            self.screen_batch_items = []
            if self.screen_batch_nav_label is not None:
                self.screen_batch_nav_label.configure(text="Обычный вопрос")
        if self.assistant_question_label is not None and not chat_mode:
            try:
                self.assistant_question_label.configure(
                    text=question
                )
            except Exception:
                pass

        if not chat_mode:
            self.set_assistant_answer("")
        if chat_mode:
            self.begin_ai_chat_reply()

        engine_name = (
            f"Gemini ({self.selected_vision_model})"
            if self.screen_vision_provider == "Gemini"
            else f"Ollama ({self.selected_ollama_model})"
        )
        self.set_assistant_status(
            f"Отправляю вопрос в {engine_name}...",
            ACCENT
        )

        threading.Thread(
            target=self.assistant_worker,
            args=(question, context, chat_mode, attachments),
            daemon=True
        ).start()

    # ========================================================
    # CHEATSHEET EDITOR
    # ========================================================

    def open_cheatsheet(self):
        """Открывает редактор постоянного контекста для Ollama."""

        if self.cheatsheet_window is not None:
            try:
                if self.cheatsheet_window.winfo_exists():
                    self.cheatsheet_window.deiconify()
                    self.cheatsheet_window.lift()
                    self.cheatsheet_window.focus_force()
                    return
            except Exception:
                self.cheatsheet_window = None

        win = ctk.CTkToplevel(self)
        self.cheatsheet_window = win

        win.title("Шпаргалка для AI-помощника")
        win.geometry("760x650")
        win.minsize(520, 400)
        win.configure(fg_color=BG)
        win.transient(self)

        ctk.CTkLabel(
            win,
            text="Контекст для ответов",
            font=("Segoe UI Semibold", 20),
            text_color=TEXT
        ).pack(anchor="w", padx=20, pady=(18, 5))

        ctk.CTkLabel(
            win,
            text=(
                "Добавь сюда знания, проекты, технические заметки "
                "и информацию о своём опыте. Ollama будет учитывать "
                "этот текст при формировании ответов."
            ),
            text_color=MUTED,
            justify="left",
            anchor="w",
            wraplength=700
        ).pack(fill="x", padx=20, pady=(0, 12))

        self.cheatsheet_editor = ctk.CTkTextbox(
            win,
            fg_color=PANEL,
            text_color=TEXT,
            font=("Segoe UI", 14),
            corner_radius=12,
            wrap="word",
            border_width=1,
            border_color="#232733"
        )

        self.cheatsheet_editor.pack(
            fill="both",
            expand=True,
            padx=20,
            pady=(0, 12)
        )

        self.cheatsheet_editor.insert(
            "1.0",
            self.assistant_cheatsheet
        )

        buttons = ctk.CTkFrame(
            win,
            fg_color="transparent"
        )

        buttons.pack(
            fill="x",
            padx=20,
            pady=(0, 18)
        )

        ctk.CTkButton(
            buttons,
            text="Загрузить TXT / MD",
            width=150,
            fg_color=NEUTRAL,
            hover_color="#363c4a",
            command=self.import_cheatsheet
        ).pack(side="left")

        ctk.CTkButton(
            buttons,
            text="Очистить",
            width=100,
            fg_color=NEUTRAL,
            hover_color="#363c4a",
            command=self.clear_cheatsheet_editor
        ).pack(side="left", padx=8)

        ctk.CTkButton(
            buttons,
            text="Сохранить",
            width=130,
            fg_color=ACCENT,
            hover_color="#3a74e0",
            command=self.save_cheatsheet
        ).pack(side="right")

        win.protocol("WM_DELETE_WINDOW", self.close_cheatsheet_editor)

    def clear_cheatsheet_editor(self):
        if self.cheatsheet_editor is not None:
            self.cheatsheet_editor.delete("1.0", "end")

    def import_cheatsheet(self):
        if self.cheatsheet_editor is None:
            return

        filepath = filedialog.askopenfilename(
            title="Выбери файл со шпаргалкой",
            filetypes=[
                ("Текстовые файлы", "*.txt"),
                ("Markdown", "*.md"),
                ("Все файлы", "*.*")
            ]
        )

        if not filepath:
            return

        try:
            content = Path(filepath).read_text(
                encoding="utf-8-sig"
            )

            self.cheatsheet_editor.delete("1.0", "end")
            self.cheatsheet_editor.insert("1.0", content)

            self.set_assistant_status(
                "Файл загружен. Нажми «Сохранить».",
                SUCCESS
            )

        except UnicodeDecodeError:
            self.set_assistant_status(
                "Не удалось прочитать файл как UTF-8. "
                "Сохрани его в UTF-8 и повтори импорт.",
                DANGER
            )

        except Exception as error:
            print("[CHEATSHEET IMPORT ERROR]", repr(error))
            self.set_assistant_status(
                f"Ошибка загрузки шпаргалки: {error}",
                DANGER
            )

    def save_cheatsheet(self):
        if self.cheatsheet_editor is None:
            return

        content = self.cheatsheet_editor.get(
            "1.0",
            "end-1c"
        ).strip()

        try:
            self.db.execute(
                """
                INSERT INTO app_settings (key, value)
                VALUES (?, ?)
                ON CONFLICT(key)
                DO UPDATE SET value = excluded.value
                """,
                ("assistant_cheatsheet", content)
            )

            self.db.commit()
            self.assistant_cheatsheet = content

            self.set_assistant_status(
                f"Шпаргалка сохранена: {len(content)} символов",
                SUCCESS
            )

            self.close_cheatsheet_editor()

        except Exception as error:
            print("[CHEATSHEET SAVE ERROR]", repr(error))
            self.set_assistant_status(
                f"Ошибка сохранения шпаргалки: {error}",
                DANGER
            )

    def close_cheatsheet_editor(self):
        if self.cheatsheet_window is not None:
            try:
                if self.cheatsheet_window.winfo_exists():
                    self.cheatsheet_window.destroy()
            except Exception:
                pass

        self.cheatsheet_window = None
        self.cheatsheet_editor = None

    # ========================================================
    # OLLAMA MODEL MANAGEMENT
    # ========================================================

    def on_ollama_model_changed(self, model_name):
        self.selected_ollama_model = model_name

        try:
            self.db.execute(
                """
                INSERT INTO app_settings (key, value)
                VALUES (?, ?)
                ON CONFLICT(key)
                DO UPDATE SET value = excluded.value
                """,
                ("ollama_model", model_name)
            )

            self.db.commit()

            self.set_assistant_status(
                f"Выбрана модель: {model_name}",
                SUCCESS
            )

        except Exception as error:
            print("[OLLAMA SETTINGS ERROR]", repr(error))

    def on_vision_model_changed(self, model_name):
        model_name = (model_name or "").strip()
        if not model_name:
            return
        self.selected_vision_model = model_name

        try:
            self.db.execute(
                """
                INSERT INTO app_settings (key, value)
                VALUES (?, ?)
                ON CONFLICT(key)
                DO UPDATE SET value = excluded.value
                """,
                ("vision_model", model_name)
            )
            self.db.commit()
            self.set_assistant_status(
                f"Выбрана Vision-модель: {model_name}", SUCCESS
            )
        except Exception as error:
            print("[VISION SETTINGS ERROR]", repr(error))

    def on_screen_vision_provider_changed(self, provider):
        """Переключает анализ экрана между Gemini API и локальной Ollama."""
        if provider not in ("Gemini", "Ollama"):
            return

        self.screen_vision_provider = provider
        if provider == "Ollama":
            model_values = self.vision_models or [DEFAULT_VISION_MODEL]
            if self.selected_vision_model not in model_values:
                self.selected_vision_model = model_values[0]
            status_text = (
                f"Ollama выбрана для анализа экрана: {self.selected_vision_model}; "
                f"ответы: {self.selected_ollama_model}"
            )
            status_color = SUCCESS
        else:
            model_values = self.gemini_models or [self.selected_vision_model]
            if self.selected_vision_model not in model_values:
                self.selected_vision_model = GEMINI_VISION_MODEL
            status_text = (
                f"Gemini выбрана. Текущая модель: {self.selected_vision_model}. "
                "Загружаю доступные модели..."
            )
            status_color = ACCENT

        self.vision_model_var.set(self.selected_vision_model)
        try:
            self.db.execute(
                """INSERT INTO app_settings (key, value) VALUES (?, ?)
                   ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
                ("screen_vision_provider", provider)
            )
            self.db.execute(
                """INSERT INTO app_settings (key, value) VALUES (?, ?)
                   ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
                ("vision_model", self.selected_vision_model)
            )
            self.db.commit()
        except Exception as error:
            print("[VISION PROVIDER SETTINGS ERROR]", repr(error))

        if self.vision_model_selector is not None:
            self.vision_model_selector.configure(values=model_values)
            self.vision_model_selector.set(self.selected_vision_model)
        self.set_assistant_status(status_text, status_color)

        if provider == "Gemini":
            self.refresh_gemini_models()

    def refresh_gemini_models(self):
        """Запрашивает модели, доступные текущему Gemini API-ключу."""
        if self.closing or self.screen_vision_provider != "Gemini":
            return
        api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
        if not api_key:
            self.set_assistant_status(
                "Для списка моделей нужен GEMINI_API_KEY или GOOGLE_API_KEY.", MUTED
            )
            return
        self.set_assistant_status("Запрашиваю доступные модели Gemini...", ACCENT)
        threading.Thread(
            target=self.gemini_models_worker, args=(api_key,), daemon=True
        ).start()

    def gemini_models_worker(self, api_key):
        client = None
        try:
            from google import genai
            client = genai.Client(api_key=api_key)
            available = []
            for model in client.models.list():
                name = (getattr(model, "name", None) or "").strip()
                actions = getattr(model, "supported_actions", None) or []
                short_name = name.rsplit("/", 1)[-1]
                lowered = short_name.casefold()
                if not short_name.startswith("gemini-"):
                    continue
                if "generateContent" not in actions:
                    continue
                # Gemini 2.5 больше не является надёжным вариантом для новых
                # проектов: API может показывать модель в списке, но отклонять
                # generateContent с 404. Используем актуальные поколения.
                if lowered.startswith("gemini-2.5-"):
                    continue
                # Исключаем модели для генерации изображений, аудио и embeddings:
                # они не предназначены для анализа скриншотов.
                if any(token in lowered for token in (
                    "-image", "-tts", "transcribe", "embedding", "-live"
                )):
                    continue
                available.append(short_name)
            available = sorted(set(available))
            if not available:
                raise RuntimeError(
                    "API не вернуло Gemini-модели с поддержкой generateContent."
                )
            ui_queue.put(("gemini_models", available))
        except Exception as error:
            print("[GEMINI MODELS ERROR]", repr(error))
            ui_queue.put(("gemini_models_error", str(error)))
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass

    def update_gemini_model_list(self, models):
        self.gemini_models = list(models or [])
        if not self.gemini_models:
            return
        if self.selected_vision_model not in self.gemini_models:
            # Сохраняем стандартную модель, если ключу она доступна;
            # иначе выбираем первую модель из фактического списка API.
            selected = (
                GEMINI_VISION_MODEL
                if GEMINI_VISION_MODEL in self.gemini_models
                else self.gemini_models[0]
            )
            self.selected_vision_model = selected
            self.vision_model_var.set(selected)
            self.on_vision_model_changed(selected)
        if self.vision_model_selector is not None and self.screen_vision_provider == "Gemini":
            self.vision_model_selector.configure(values=self.gemini_models)
            self.vision_model_selector.set(self.selected_vision_model)
        self.set_assistant_status(
            f"Доступно Gemini-моделей: {len(self.gemini_models)}. "
            f"Выбрана: {self.selected_vision_model}", SUCCESS
        )

    def refresh_ollama_models(self):
        if self.closing:
            return

        self.set_assistant_status(
            "Загружаю список моделей Ollama...",
            ACCENT
        )

        threading.Thread(
            target=self.ollama_models_worker,
            daemon=True
        ).start()

    def ollama_models_worker(self):
        try:
            url = OLLAMA_BASE_URL.rstrip("/") + "/api/tags"

            request = urllib.request.Request(
                url,
                headers={"Content-Type": "application/json"}
            )

            with urllib.request.urlopen(
                request,
                timeout=10
            ) as response:
                data = json.loads(
                    response.read().decode("utf-8")
                )

            models = [
                item.get("name")
                for item in data.get("models", [])
                if item.get("name")
            ]

            if not models:
                raise RuntimeError(
                    "В Ollama нет установленных моделей."
                )

            ui_queue.put(
                ("ollama_models", models)
            )

        except Exception as error:
            print("[OLLAMA MODELS ERROR]", repr(error))
            ui_queue.put(
                ("ollama_models_error", str(error))
            )

    def update_ollama_model_list(self, models):
        self.ollama_models = models

        if self.selected_ollama_model not in models:
            self.selected_ollama_model = models[0]
            self.ollama_model_var.set(models[0])
            self.on_ollama_model_changed(models[0])

        if self.ollama_model_selector is not None:
            try:
                self.ollama_model_selector.configure(values=models)
            except Exception:
                pass

        vision_hints = (
            "qwen3-vl", "qwen2.5vl", "llava", "llava-llama3",
            "llama3.2-vision", "gemma3", "gemma4", "minicpm-v",
            "moondream", "bakllava"
        )
        self.vision_models = [
            name for name in models
            if any(hint in name.casefold() for hint in vision_hints)
        ]

        if self.screen_vision_provider == "Ollama":
            if self.selected_vision_model not in self.vision_models:
                self.selected_vision_model = (
                    self.vision_models[0] if self.vision_models
                    else DEFAULT_VISION_MODEL
                )
                self.vision_model_var.set(self.selected_vision_model)
                self.on_vision_model_changed(self.selected_vision_model)

            if self.vision_model_selector is not None:
                values = self.vision_models or [DEFAULT_VISION_MODEL]
                self.vision_model_selector.configure(values=values)
                self.vision_model_selector.set(self.selected_vision_model)

        if self.screen_vision_provider == "Gemini":
            status_text = (
                f"Ollama подключена. Моделей: {len(models)}. "
                f"Экран анализирует Gemini API: {self.selected_vision_model}."
            )
            status_color = SUCCESS
        elif self.vision_models:
            status_text = (
                f"Ollama подключена. Моделей: {len(models)}; "
                f"Vision: {self.selected_vision_model}"
            )
            status_color = SUCCESS
        else:
            status_text = (
                f"Ollama подключена. Моделей: {len(models)}. "
                "Для локального анализа экрана выполни: ollama pull qwen3-vl:4b"
            )
            status_color = MUTED

        self.set_assistant_status(status_text, status_color)

    # ========================================================
    # SCREEN CAPTURE + VISION QUESTION DETECTION
    # ========================================================

    def toggle_screen_capture(self):
        """Включает/выключает независимый от аудио захват экрана."""

        if self.screen_enabled.get():
            if self.screen_thread and self.screen_thread.is_alive():
                if self.screen_thread_once:
                    self.screen_enabled.set(False)
                    self.set_assistant_status(
                        "Разовый снимок ещё выполняется. Включи непрерывный анализ после его завершения.",
                        MUTED
                    )
                    return
                # Если пользователь быстро выключил и снова включил захват,
                # возобновляем текущий непрерывный worker вместо второго.
                self.screen_stop_event.clear()
                self.force_screen_scan.set()
                self.set_assistant_status(
                    "Захват экрана включён",
                    ACCENT
                )
                return

            if self.current_session_id is None:
                try:
                    self.create_session()
                except Exception as error:
                    self.screen_enabled.set(False)
                    self.set_assistant_status(
                        f"Не удалось создать сессию: {error}",
                        DANGER
                    )
                    return

            self.screen_stop_event.clear()
            self.force_screen_scan.set()
            self.screen_thread_once = False
            self.screen_thread = threading.Thread(
                target=self.screen_capture_worker,
                daemon=True,
                name="screen-capture"
            )
            self.screen_thread.start()
            self.set_assistant_status(
                "Захват экрана включён. Проверяю изображение...",
                ACCENT
            )
        else:
            self.screen_stop_event.set()
            self.set_assistant_status(
                "Захват экрана остановлен",
                MUTED
            )

    def _write_screen_debug(self, message):
        """Пишет диагностику Vision в отдельный файл рядом с программой."""
        try:
            debug_path = Path(__file__).with_name("screen_debug.log")
            timestamp = datetime.now().isoformat(timespec="seconds")
            with debug_path.open("a", encoding="utf-8") as file:
                file.write(f"[{timestamp}] {message}\n")
        except Exception as error:
            print("[SCREEN DEBUG LOG ERROR]", repr(error))

    def _restore_screen_windows(self):
        """Возвращает окна LiveCaptions после ручного снимка рабочего стола."""
        if not self.screen_scan_restore_windows:
            return

        self.screen_scan_restore_windows = False
        try:
            if self.screen_restore_main_window:
                self.deiconify()
                self.lift()
        except Exception as error:
            print("[SCREEN RESTORE MAIN ERROR]", repr(error))

        try:
            if (
                self.screen_restore_assistant_window
                and self.assistant_window is not None
                and self.assistant_window.winfo_exists()
            ):
                self.assistant_window.deiconify()
                self.assistant_window.lift()
        except Exception as error:
            print("[SCREEN RESTORE ASSISTANT ERROR]", repr(error))

        self.screen_restore_main_window = False
        self.screen_restore_assistant_window = False

    def _trigger_forced_screen_scan(self):
        if self.closing:
            return
        self.force_screen_scan.set()
        self.set_assistant_status(
            "Снимок рабочего стола получен. Передаю Vision-модели...",
            ACCENT
        )

    def scan_screen_now(self):
        """Выполняет один снимок; непрерывный режим включается отдельным флажком."""
        continuous_enabled = bool(self.screen_enabled.get())

        if self.screen_thread and self.screen_thread.is_alive():
            if continuous_enabled:
                self.force_screen_scan.set()
                self.set_assistant_status(
                    "Запрошен дополнительный снимок экрана...", ACCENT
                )
            else:
                self.set_assistant_status(
                    "Сканирование уже выполняется. Дождись его завершения.", MUTED
                )
            return

        if self.current_session_id is None:
            try:
                self.create_session()
            except Exception as error:
                self.set_assistant_status(
                    f"Не удалось создать сессию: {error}", DANGER
                )
                return

        self.screen_stop_event.clear()
        self.force_screen_scan.set()

        # Не скрываем и не сворачиваем окна приложения.
        self.screen_restore_main_window = False
        self.screen_restore_assistant_window = False
        self.screen_scan_restore_windows = False

        self.screen_thread_once = not continuous_enabled
        self.screen_thread = threading.Thread(
            target=self.screen_capture_worker,
            kwargs={"once": self.screen_thread_once},
            daemon=True,
            name="screen-capture"
        )
        self.screen_thread.start()
        self.set_assistant_status(
            "Готовлю снимок экрана..." if not continuous_enabled
            else "Непрерывный анализ: запрашиваю снимок...",
            ACCENT
        )

    @staticmethod
    def _screen_signature(image):
        """Возвращает компактную серую матрицу для оценки изменений экрана."""
        sample = image.copy()
        sample.thumbnail((320, 180))
        sample = sample.convert("L")
        return np.asarray(sample, dtype=np.int16)

    @staticmethod
    def _is_gemini_daily_quota_error(error):
        """True только для исчерпанной дневной квоты, а не временного RPM-лимита."""
        message = str(error).casefold()
        return (
            "generate_content_free_tier_requests" in message
            or "generaterequestsperdaypermodelfreetier" in message
            or ("per day limit exceeded" in message and "quota" in message)
        )

    @staticmethod
    def _is_retryable_gemini_error(error):
        """Определяет временные ошибки Gemini, для которых безопасен повтор."""
        if LiveCaptionsApp._is_gemini_daily_quota_error(error):
            return False
        code = getattr(error, "code", None)
        try:
            if int(code) in (408, 429, 500, 502, 503, 504):
                return True
        except (TypeError, ValueError):
            pass

        message = str(error).casefold()
        return any(token in message for token in (
            "429", "resource_exhausted", "too many requests", "rate limit",
            "quota exceeded", "503", "unavailable", "high demand",
            "temporarily overloaded", "502", "bad gateway",
            "504", "deadline_exceeded", "500", "internal server error",
            "408", "request timeout"
        ))

    @staticmethod
    def _gemini_response_text(response):
        """Безопасно извлекает текст и сообщает причину пустого ответа Gemini."""
        text_parts = []
        candidates = getattr(response, "candidates", None) or []

        for candidate in candidates:
            content = getattr(candidate, "content", None)
            parts = getattr(content, "parts", None) or []
            for part in parts:
                part_text = getattr(part, "text", None)
                if part_text:
                    text_parts.append(str(part_text))

        if text_parts:
            return "\n".join(text_parts).strip()

        # Совместимость с версиями SDK/типами ответа, где текст доступен
        # только через shortcut response.text.
        try:
            shortcut_text = getattr(response, "text", None)
        except Exception:
            shortcut_text = None
        if shortcut_text:
            return str(shortcut_text).strip()

        details = []
        prompt_feedback = getattr(response, "prompt_feedback", None)
        block_reason = getattr(prompt_feedback, "block_reason", None)
        if block_reason:
            details.append(f"блокировка запроса: {block_reason}")

        for index, candidate in enumerate(candidates, start=1):
            finish_reason = getattr(candidate, "finish_reason", None)
            if finish_reason:
                details.append(f"кандидат {index}: finish_reason={finish_reason}")

        usage = getattr(response, "usage_metadata", None)
        thoughts = getattr(usage, "thoughts_token_count", None)
        output_tokens = getattr(usage, "candidates_token_count", None)
        if thoughts is not None:
            details.append(f"токены рассуждения={thoughts}")
        if output_tokens is not None:
            details.append(f"токены ответа={output_tokens}")

        reason = "; ".join(details) if details else "API не вернул кандидатов с текстом"
        raise RuntimeError(
            "Gemini приняла запрос, но не вернула текстовый ответ. "
            f"Диагностика: {reason}. Попробуй другую модель или повтори запрос."
        )

    @staticmethod
    def _gemini_generation_config(types, model_name, max_output_tokens=None):
        """Создаёт совместимую конфигурацию для поколения Gemini."""
        token_limit = max_output_tokens or GEMINI_MAX_OUTPUT_TOKENS
        options = {"max_output_tokens": token_limit}
        model_id = (model_name or "").casefold().strip()

        # API использует разные параметры рассуждения для разных поколений:
        # Gemini 3+ принимает thinking_level, а Gemini 2.5 и старше —
        # thinking_budget. Передача thinking_level в Gemini 2.5 приводит
        # к ошибке API, поэтому разделяем конфигурацию по версии модели.
        version_match = re.match(r"^gemini-(\d+)(?:\.(\d+))?", model_id)
        if version_match:
            major = int(version_match.group(1))
            minor = int(version_match.group(2) or 0)

            if major >= 3:
                options["thinking_config"] = types.ThinkingConfig(
                    thinking_level=types.ThinkingLevel.LOW
                )
            elif major == 2 and minor >= 5:
                # 512 токенов совместимы с Flash, Flash-Lite и Pro 2.5.
                options["thinking_config"] = types.ThinkingConfig(
                    thinking_budget=512
                )

        # Не задаём temperature принудительно: модели используют рекомендованные
        # Google значения по умолчанию.
        return types.GenerateContentConfig(**options)

    def _generate_gemini_with_retry(
        self, client, contents, config, purpose="screen", model_name=None
    ):
        """Повторяет запрос только к выбранной пользователем модели Gemini."""
        model_name = (model_name or self.selected_vision_model or "").strip()
        if not model_name:
            raise RuntimeError("Не выбрана Gemini-модель в списке моделей.")

        last_error = None
        for attempt in range(1, GEMINI_RETRY_ATTEMPTS + 1):
            try:
                self._write_screen_debug(
                    f"GEMINI REQUEST START purpose={purpose}; model={model_name}; "
                    f"attempt={attempt}/{GEMINI_RETRY_ATTEMPTS}"
                )
                response = client.models.generate_content(
                    model=model_name, contents=contents, config=config
                )
                candidates = getattr(response, "candidates", None) or []
                finish_reasons = [
                    str(getattr(candidate, "finish_reason", None))
                    for candidate in candidates
                ]
                usage = getattr(response, "usage_metadata", None)
                self._write_screen_debug(
                    f"GEMINI REQUEST END purpose={purpose}; model={model_name}; "
                    f"finish_reasons={finish_reasons}; "
                    f"thoughts={getattr(usage, 'thoughts_token_count', None)}; "
                    f"candidate_tokens={getattr(usage, 'candidates_token_count', None)}"
                )
                return model_name, response
            except Exception as error:
                last_error = error
                if not self._is_retryable_gemini_error(error) or attempt >= GEMINI_RETRY_ATTEMPTS:
                    break
                delay = GEMINI_RETRY_BASE_SECONDS * (2 ** (attempt - 1))
                queue_kind = "screen_status" if purpose == "screen" else "assistant_status"
                ui_queue.put((
                    queue_kind,
                    (f"Модель {model_name} временно не ответила. "
                     f"Повторяю запрос к ней же ({attempt}/{GEMINI_RETRY_ATTEMPTS - 1}) "
                     f"через {delay:.1f} с...", ACCENT)
                ))
                time.sleep(delay)

        self._write_screen_debug(
            f"Selected Gemini model failed: {model_name}; error={last_error!r}"
        )
        if last_error and self._is_gemini_daily_quota_error(last_error):
            raise RuntimeError(
                f"Для Gemini-модели {model_name} исчерпан дневной лимит Free Tier. "
                "Повторять запрос бессмысленно: Google отклоняет новые обращения "
                "до сброса квоты. Выбери модель с отдельной доступной квотой, "
                "подожди сброса лимита или подключи платный тариф. "
                f"Подробности API: {last_error}"
            ) from last_error
        raise RuntimeError(
            f"Выбранная Gemini-модель {model_name} не ответила. "
            "Автоматического переключения на другую модель нет. "
            "При 503 сервер Google перегружен; попробуй позже или выбери другую модель. "
            f"Ошибка API: {last_error}"
        ) from last_error

    def _analyze_screen_image(self, image):
        """Передаёт снимок выбранной Vision-модели и возвращает (задание, ответ)."""
        from io import BytesIO
        from PIL import Image

        provider = self.screen_vision_provider
        model_name = self.selected_vision_model
        if not model_name:
            raise RuntimeError("Не выбрана vision-модель.")

        prepared = image.copy().convert("RGB")
        original_size = prepared.size
        prepared.thumbnail(
            (SCREEN_MAX_IMAGE_SIDE, SCREEN_MAX_IMAGE_SIDE),
            Image.Resampling.LANCZOS
        )

        buffer = BytesIO()
        prepared.save(buffer, format="JPEG", quality=95, optimize=True)
        image_bytes = buffer.getvalue()
        image_base64 = base64.b64encode(image_bytes).decode("ascii")

        prompt = """
You are a visual question extraction and answering system. Carefully inspect the ENTIRE screenshot from top-left to bottom-right before writing the result. Examine every visible panel, column, card, chat message, post, test block, list, and screen edge.

FIRST identify all distinct questions and tasks. THEN answer each identified item independently. You must do the separation yourself from the visual content. Never merge multiple independent questions into one item or one combined answer.

SEGMENTATION RULES:
- Create one JSON object for each independently answerable question or task.
- If one message, post, card, or text block contains several numbered, bulleted, or separately phrased questions, split them into separate objects.
- If a question has several subparts that all belong to one coherent task and require one combined solution, keep them together. If subparts can be answered independently, split them.
- Questions from different messages, authors, cards, or UI blocks must always be separate objects.
- Do not merge nearby questions merely because they share a topic or author.
- Do not split answer choices into separate questions. Keep the question and its options together.
- Preserve the exact meaning and wording of each question. You may fix obvious OCR spacing errors, but do not paraphrase away important details.
- Assign consecutive IDs in visual reading order, top-to-bottom and left-to-right.
- Identify the author only when the screenshot explicitly identifies who asked or posted the item. Otherwise use "Unknown". Never infer identity from an avatar or assumed role.
- Answer every extracted item separately and directly. For multiple-choice questions, include the correct option letter and its text.
- If part of an item is unreadable, mark only that part as "[unreadable]" and answer only what can be established. Never invent missing text.
- Ignore only the LiveCaptions application window and its own controls. Do not ignore other visible application windows.

OUTPUT CONTRACT:
Return ONLY a valid JSON array. Each array element represents exactly ONE distinct question or task and has this schema:
[
  {
    "id": 1,
    "author": "Name or Unknown",
    "question": "One independently answerable question or task",
    "answer": "Answer to this item only"
  }
]
If there are four independent questions, return four objects, not one object containing all four. Before finalizing, silently verify that every visible question has its own object and that no object combines unrelated questions. Do not include markdown fences, commentary, summaries, or previous conversation history. If no question or task is visible, return [].
""".strip()

        if provider == "Gemini":
            api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
            if not api_key:
                raise RuntimeError(
                    "Для Gemini не найден GEMINI_API_KEY. В PowerShell выполни "
                    '$env:GEMINI_API_KEY="ТВОЙ_API_КЛЮЧ"'
                )

            try:
                from google import genai
                from google.genai import types
            except ImportError as error:
                raise RuntimeError(
                    "Не установлен пакет google-genai. Выполни: "
                    "python -m pip install --upgrade google-genai"
                ) from error

            client = genai.Client(api_key=api_key)
            try:
                used_model, response = self._generate_gemini_with_retry(
                    client,
                    contents=[
                        prompt,
                        types.Part.from_bytes(
                            data=image_bytes,
                            mime_type="image/jpeg"
                        )
                    ],
                    config=self._gemini_generation_config(
                        types, model_name, max_output_tokens=GEMINI_MAX_OUTPUT_TOKENS
                    ),
                    purpose="screen",
                    model_name=model_name
                )
                content = self._gemini_response_text(response)
                model_name = used_model
            finally:
                client.close()

        elif provider == "Ollama":
            payload = {
                "model": model_name,
                "messages": [{
                    "role": "user",
                    "content": prompt,
                    "images": [image_base64]
                }],
                "stream": False,
                "options": {
                    "temperature": 0.0,
                    "num_ctx": OLLAMA_NUM_CTX,
                    "num_predict": 4096
                }
            }

            request = urllib.request.Request(
                OLLAMA_BASE_URL.rstrip("/") + "/api/chat",
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST"
            )

            with urllib.request.urlopen(
                request,
                timeout=OLLAMA_VISION_TIMEOUT
            ) as response:
                result = json.loads(response.read().decode("utf-8"))

            content = (
                result.get("message", {}).get("content", "") or ""
            ).strip()
        else:
            raise RuntimeError(f"Неизвестный движок Vision: {provider}")

        self._write_screen_debug(
            f"VISION provider={provider}; model={model_name}; original={original_size}; "
            f"sent={prepared.size}; raw={content!r}"
        )

        if not content:
            return None, "Пустой ответ Vision-модели."

        normalized_content = content.strip().casefold()
        if normalized_content in ("no_question", "[]", "нет вопроса", "вопросов нет", "заданий нет"):
            return None, content

        # JSON-массив сохраняется целиком одной записью истории.
        json_candidate = re.sub(
            r"^\s*```(?:json)?\s*|\s*```\s*$",
            "",
            content.strip(),
            flags=re.IGNORECASE
        )
        try:
            parsed_items = json.loads(json_candidate)
        except json.JSONDecodeError:
            if len(content.strip()) < MIN_SCREEN_TASK_CHARS:
                return None, content
            return "Вопросы с экрана", content.strip()

        if not isinstance(parsed_items, list) or not parsed_items:
            return None, content

        valid_items = []
        for index, item in enumerate(parsed_items, start=1):
            if not isinstance(item, dict):
                continue
            question_text = str(item.get("question", "")).strip()
            answer_text = str(item.get("answer", "")).strip()
            if not question_text or not answer_text:
                continue
            valid_items.append({
                "id": index,
                "author": str(item.get("author") or "Unknown").strip() or "Unknown",
                "question": question_text,
                "answer": answer_text
            })

        if not valid_items:
            return None, content
        return f"Вопросы с экрана ({len(valid_items)})", json.dumps(
            valid_items, ensure_ascii=False
        )

    def screen_capture_worker(self, once=False):
        """Сканирует мониторы; once=True выполняет только один снимок."""
        try:
            import mss
            from PIL import Image
        except ImportError as error:
            ui_queue.put((
                "screen_error",
                "Не найдены зависимости захвата экрана. Выполни: "
                "python -m pip install mss Pillow. "
                f"Подробности: {error}"
            ))
            return

        previous_signatures = {}
        pending_images = {}
        pending_since = {}
        last_request_time = 0.0

        try:
            with mss.MSS() as screen:
                # monitor[0] — объединённый виртуальный рабочий стол.
                # Берём физические мониторы отдельно, чтобы не сжимать текст.
                monitors = screen.monitors[1:] or [screen.monitors[0]]
                self._write_screen_debug(
                    f"SCREEN START mode={'once' if once else 'continuous'}; monitors=" + repr([
                        (m.get("left"), m.get("top"), m.get("width"), m.get("height"))
                        for m in monitors
                    ])
                )

                while not self.screen_stop_event.is_set():
                    now = time.monotonic()
                    force_scan = self.force_screen_scan.is_set()
                    if force_scan:
                        self.force_screen_scan.clear()

                    current_images = {}
                    changed_ids = set()

                    for monitor_index, monitor in enumerate(monitors, start=1):
                        screenshot = screen.grab(monitor)
                        image = Image.frombytes(
                            "RGB", screenshot.size, screenshot.rgb
                        )
                        current_images[monitor_index] = image
                        signature = self._screen_signature(image)
                        previous = previous_signatures.get(monitor_index)

                        changed = previous is None or signature.shape != previous.shape
                        if previous is not None and signature.shape == previous.shape:
                            difference = np.abs(signature - previous)
                            changed_fraction = float(
                                np.mean(difference > SCREEN_DIFF_THRESHOLD)
                            )
                            changed = changed_fraction >= SCREEN_CHANGE_THRESHOLD

                        if changed:
                            changed_ids.add(monitor_index)
                            pending_images[monitor_index] = image.copy()
                            pending_since[monitor_index] = now

                        previous_signatures[monitor_index] = signature

                    if force_scan:
                        for monitor_index, image in current_images.items():
                            pending_images[monitor_index] = image.copy()
                            pending_since[monitor_index] = now - SCREEN_QUIET_SECONDS
                        self._write_screen_debug("FORCED SCAN captured")
                        # Снимок уже в памяти. Возвращаем интерфейс, не дожидаясь API.
                        ui_queue.put(("screen_restore_windows", None))

                    quiet_ids = [
                        monitor_index
                        for monitor_index in pending_images
                        if now - pending_since.get(monitor_index, now) >= SCREEN_QUIET_SECONDS
                    ]
                    interval_elapsed = (
                        now - last_request_time >= SCREEN_MIN_REQUEST_INTERVAL
                    )

                    if quiet_ids and (force_scan or interval_elapsed):
                        # Берём текущие кадры ВСЕХ мониторов, а не только изменившихся:
                        # иначе вопрос на статичном втором мониторе будет пропущен.
                        images_to_analyze = [
                            current_images[index]
                            for index in sorted(current_images)
                        ]
                        monitor_labels = [str(index) for index in sorted(current_images)]
                        pending_images.clear()
                        pending_since.clear()

                        if images_to_analyze and not self.screen_stop_event.is_set():
                            # Объединяем кадры всех мониторов в один снимок:
                            # вся видимая информация обрабатывается одним API-запросом.
                            if len(images_to_analyze) == 1:
                                combined_image = images_to_analyze[0]
                            else:
                                combined_width = max(img.width for img in images_to_analyze)
                                combined_height = sum(img.height for img in images_to_analyze)
                                combined_image = Image.new(
                                    "RGB", (combined_width, combined_height), "white"
                                )
                                y_offset = 0
                                for img in images_to_analyze:
                                    combined_image.paste(img.convert("RGB"), (0, y_offset))
                                    y_offset += img.height

                            last_request_time = time.monotonic()
                            ui_queue.put((
                                "screen_status",
                                (
                                    f"Анализирую весь экран ({len(images_to_analyze)} мониторов)...",
                                    ACCENT
                                )
                            ))

                            try:
                                question, raw = self._analyze_screen_image(combined_image)
                            except Exception as analysis_error:
                                self._write_screen_debug(
                                    f"SCREEN BATCH ANALYSIS ERROR monitors={monitor_labels!r}: "
                                    f"{type(analysis_error).__name__}: {analysis_error!r}"
                                )
                                # Не запускаем бесконечные повторные вызовы после 429/503.
                                self.screen_stop_event.set()
                                ui_queue.put((
                                    "screen_error",
                                    "Анализ экрана остановлен, чтобы не расходовать API-квоту. "
                                    f"{str(analysis_error)[:700]}"
                                ))
                                question, raw = None, ""

                            self._write_screen_debug(
                                f"SCREEN BATCH monitors={monitor_labels!r}; "
                                f"question={question!r}; raw={raw!r}"
                            )

                            if not self.screen_stop_event.is_set():
                                if question:
                                    # Один объединённый снимок = один ответ и одна запись истории.
                                    ui_queue.put(("screen_batch_answer", (question, raw)))
                                else:
                                    ui_queue.put((
                                        "screen_status",
                                        (
                                            "На экране не найдено вопросов или заданий. "
                                            f"Ответ модели: {raw[:160]}",
                                            MUTED
                                        )
                                    ))

                    # Кнопка «Сканировать» выполняет ровно один анализ и не включает
                    # постоянное наблюдение за экраном.
                    if once:
                        break
                    self.screen_stop_event.wait(SCREEN_POLL_SECONDS)

        except Exception as error:
            self._write_screen_debug(f"SCREEN ERROR {type(error).__name__}: {error!r}")
            print("[SCREEN CAPTURE ERROR]", repr(error))
            if not self.screen_stop_event.is_set() and not self.closing:
                if self.screen_vision_provider == "Gemini":
                    help_text = (
                        "Не удалось анализировать экран через Gemini. Проверь "
                        "GEMINI_API_KEY, интернет, квоту API и установку google-genai. "
                    )
                else:
                    help_text = (
                        "Не удалось анализировать экран через Ollama. Проверь, что "
                        "Ollama запущена и vision-модель установлена. "
                    )
                ui_queue.put((
                    "screen_error",
                    help_text + f"Подробности: {error}"
                ))
        finally:
            # Даже если mss/захват/обработка упали, UI получает сигнал
            # завершения сканирования и не остаётся в промежуточном состоянии.
            if once:
                self._write_screen_debug("SCREEN ONCE FINISHED")
            ui_queue.put(("screen_restore_windows", None))

    def handle_screen_question(self, question):
        """Фильтрует повторные распознавания и отправляет вопрос в AI-помощник."""

        question = re.sub(r"\s+", " ", (question or "")).strip()
        if len(question) < MIN_SCREEN_TASK_CHARS:
            return

        normalized = re.sub(r"\W+", "", question.casefold())
        previous = re.sub(
            r"\W+",
            "",
            self.last_screen_question.casefold()
        )
        previous_any_source = re.sub(
            r"\W+",
            "",
            self.last_question_text.casefold()
        )
        now = time.monotonic()
        wall_now = datetime.now().timestamp()

        if (
            normalized
            and normalized == previous
            and now - self.last_screen_question_time < 90
        ):
            return

        # Аудиораспознавание и анализ экрана могут обнаружить один и тот же
        # вопрос почти одновременно. Не отправляем его в модель дважды.
        if (
            normalized
            and normalized == previous_any_source
            and wall_now - self.last_question_time < 25
        ):
            self.last_screen_question = question
            self.last_screen_question_time = now
            return

        self.last_screen_question = question
        self.last_screen_question_time = now
        self.last_question_text = question
        self.last_question_time = datetime.now().timestamp()

        context_item = "Вопрос/задание, обнаруженное на экране: " + question
        self.assistant_context.append(context_item)
        self.assistant_context = (
            self.assistant_context[-MAX_CONTEXT_FRAGMENTS:]
        )

        if self.current_session_id is not None:
            try:
                self.save_transcript("[ЭКРАН] " + question)
            except Exception as error:
                print("[SCREEN TRANSCRIPT SAVE ERROR]", repr(error))

        self.submit_assistant_question(
            question,
            list(self.assistant_context)
        )

    def handle_screen_batch_answer(self, question, answer):
        """Показывает и сохраняет полный набор Q&A одной записью истории."""
        question = (question or "Вопросы с экрана").strip()
        answer = (answer or "").strip()
        if not answer or self.closing:
            return

        normalized_answer = re.sub(r"\s+", " ", answer).strip().casefold()
        if normalized_answer == self.last_screen_batch_answer:
            self.set_assistant_status("Этот набор заданий уже сохранён в истории", MUTED)
            return
        self.last_screen_batch_answer = normalized_answer

        try:
            items = json.loads(answer)
            if not isinstance(items, list):
                items = []
        except (json.JSONDecodeError, TypeError):
            items = []

        self.screen_batch_items = [
            {
                "id": item.get("id", index),
                "author": str(item.get("author") or "Unknown"),
                "question": str(item.get("question") or ""),
                "answer": str(item.get("answer") or "")
            }
            for index, item in enumerate(items, start=1)
            if isinstance(item, dict) and item.get("question") and item.get("answer")
        ]
        self.screen_batch_index = 0

        if self.screen_batch_items:
            self.show_screen_batch_item(0)
            self.set_assistant_status(
                f"Обработано заданий: {len(self.screen_batch_items)}",
                SUCCESS
            )
        else:
            if self.assistant_question_label is not None:
                self.assistant_question_label.configure(text=question)
            self.set_assistant_answer(answer)
            self.set_assistant_status("Ответ получен; формат JSON не распознан", MUTED)
            if self.screen_batch_nav_label is not None:
                self.screen_batch_nav_label.configure(text="Навигация недоступна")

        if self.current_session_id is not None:
            try:
                self.save_assistant_answer(question, answer)
                self.refresh_assistant_history()
            except Exception as error:
                print("[SCREEN BATCH HISTORY ERROR]", repr(error))

    def show_screen_batch_item(self, index):
        if not self.screen_batch_items:
            return
        index = max(0, min(index, len(self.screen_batch_items) - 1))
        self.screen_batch_index = index
        item = self.screen_batch_items[index]
        author = item["author"] or "Unknown"
        if self.assistant_question_label is not None:
            self.assistant_question_label.configure(
                text=f"Кто спросил: {author}\n\n{item['question']}"
            )
        self.set_assistant_answer(item["answer"])
        if self.screen_batch_nav_label is not None:
            self.screen_batch_nav_label.configure(
                text=f"Вопрос {index + 1} из {len(self.screen_batch_items)}"
            )

    def show_previous_screen_question(self):
        if self.screen_batch_items:
            self.show_screen_batch_item(self.screen_batch_index - 1)

    def show_next_screen_question(self):
        if self.screen_batch_items:
            self.show_screen_batch_item(self.screen_batch_index + 1)

    # ========================================================
    # AI ASSISTANT WORKER (GEMINI OR OLLAMA)
    # ========================================================

    def assistant_worker(self, question, context, chat_mode=False, attachments=None):
        attachments = attachments or []
        history_question = question
        provider = self.screen_vision_provider
        model_name = self.selected_ollama_model

        try:
            if self.closing:
                return

            cheatsheet = self.assistant_cheatsheet.strip()

            if provider == "Ollama" and not model_name:
                raise RuntimeError("Не выбрана текстовая модель Ollama.")

            context_text = "\n".join(
                f"- {item}"
                for item in context[-MAX_CONTEXT_FRAGMENTS:]
            )
            chat_history_text = "\n".join(
                f"{role}: {message}"
                for role, message in self.ai_chat_history[-20:]
                if message.strip()
            )
            if not context_text:
                context_text = "Реплики собеседования пока отсутствуют."
            if not cheatsheet:
                cheatsheet = "Шпаргалка не предоставлена."

            document_parts = []
            image_attachments = []
            for attachment in attachments:
                if attachment.get("text"):
                    document_parts.append(
                        f"\n\n--- ДОКУМЕНТ: {attachment['name']} ---\n"
                        f"{attachment['text']}\n--- КОНЕЦ ДОКУМЕНТА ---"
                    )
                elif attachment.get("data") and attachment.get("mime_type", "").startswith("image/"):
                    image_attachments.append(attachment)

            attachment_text = "".join(document_parts)
            if attachments:
                attachment_names = ", ".join(item.get("name", "файл") for item in attachments)
                attachment_text += f"\n\nПРИКРЕПЛЁННЫЕ ИЗОБРАЖЕНИЯ: {attachment_names}"
            if attachment_text:
                question = (
                    f"{question}\n\nСОДЕРЖИМОЕ ПРИКРЕПЛЁННЫХ ДОКУМЕНТОВ:"
                    f"{attachment_text}"
                )

            if chat_mode:
                prompt = f"""
Ты — универсальный AI-ассистент в отдельном чате приложения LiveCaptions.
Отвечай на прямые сообщения пользователя, а не только на вопросы собеседования.
Учитывай историю субтитров и контекст диалога, когда они помогают ответить.
Используй шпаргалку как справочную информацию, но не выдумывай факты о пользователе.
Если пользователь просит код, объяснение или анализ, выполни задачу в соответствующем формате.
Отвечай на языке сообщения пользователя.

СПРАВОЧНЫЙ КОНТЕКСТ:
{cheatsheet}

ПОСЛЕДНИЕ СУБТИТРЫ:
{context_text}

ПРЕДЫДУЩИЙ ДИАЛОГ В ЭТОМ AI-ЧАТЕ:
{chat_history_text}

СООБЩЕНИЕ ПОЛЬЗОВАТЕЛЯ:
{question}

Отвечай прямо и по существу. Используй обычный текст без Markdown-разметки.
Не используй символ звёздочки (*) для выделения текста или списков.
""".strip()
            else:
                prompt = f"""
Ты — технический AI-помощник кандидата во время собеседования.
Твоя задача — предложить точный, короткий и естественный ответ,
который кандидат может произнести вслух.

ШПАРГАЛКА КАНДИДАТА:
{cheatsheet}

ПОСЛЕДНИЕ РЕПЛИКИ СОБЕСЕДОВАНИЯ:
{context_text}

ТЕКУЩИЙ ВОПРОС:
{question}

Используй шпаргалку как основной источник фактов о кандидате.
Не выдумывай навыки, опыт и проекты. Учитывай контекст разговора.
Отвечай на языке вопроса, кратко и без вводных фраз. Используй обычный текст без Markdown-разметки.
Не используй символ звёздочки (*) для выделения текста или списков.
""".strip()

            if provider == "Gemini":
                api_key = (
                    os.environ.get("GEMINI_API_KEY")
                    or os.environ.get("GOOGLE_API_KEY")
                )
                if not api_key:
                    raise RuntimeError(
                        "Для Gemini не найден GEMINI_API_KEY. В PowerShell выполни "
                        '$env:GEMINI_API_KEY="ТВОЙ_API_КЛЮЧ"'
                    )

                try:
                    from google import genai
                    from google.genai import types
                except ImportError as error:
                    raise RuntimeError(
                        "Не установлен пакет google-genai. Выполни: "
                        "python -m pip install --upgrade google-genai"
                    ) from error

                ui_queue.put((
                    "assistant_status",
                    (f"Gemini формирует ответ через {self.selected_vision_model}...", ACCENT)
                ))

                client = genai.Client(api_key=api_key)
                try:
                    gemini_model_name = (self.selected_vision_model or "").strip()
                    if not gemini_model_name:
                        raise RuntimeError("Не выбрана Gemini-модель для ответа.")

                    self._write_screen_debug(
                        f"ASSISTANT STREAM START provider=Gemini; model={gemini_model_name}; "
                        f"question={question[:300]!r}"
                    )
                    gemini_contents = [prompt]
                    for attachment in image_attachments:
                        gemini_contents.append(
                            types.Part.from_bytes(
                                data=base64.b64decode(attachment["data"]),
                                mime_type=attachment["mime_type"]
                            )
                        )
                    stream = client.models.generate_content_stream(
                        model=gemini_model_name,
                        contents=gemini_contents,
                        config=self._gemini_generation_config(
                            types, gemini_model_name,
                            max_output_tokens=GEMINI_MAX_OUTPUT_TOKENS
                        )
                    )
                    answer_parts = []
                    for chunk in stream:
                        if self.closing:
                            break
                        fragment = getattr(chunk, "text", None) or ""
                        if fragment:
                            answer_parts.append(fragment)
                            ui_queue.put(("assistant_stream", fragment))
                    answer = "".join(answer_parts).strip()
                    self._write_screen_debug(
                        f"ASSISTANT STREAM END provider=Gemini; model={gemini_model_name}; "
                        f"question={question[:300]!r}; answer_chars={len(answer)}"
                    )
                finally:
                    client.close()

                if not answer:
                    raise RuntimeError("Gemini вернула пустой ответ.")

            elif provider == "Ollama":
                payload = {
                    "model": model_name,
                    "messages": [{
                        "role": "user",
                        "content": prompt,
                        "images": [
                            attachment["data"] for attachment in image_attachments
                        ]
                    }],
                    "stream": True,
                    "options": {
                        "temperature": OLLAMA_TEMPERATURE,
                        "num_ctx": OLLAMA_NUM_CTX,
                        "num_predict": OLLAMA_MAX_TOKENS
                    }
                }

                request = urllib.request.Request(
                    OLLAMA_BASE_URL.rstrip("/") + "/api/chat",
                    data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST"
                )

                if not self.closing:
                    ui_queue.put((
                        "assistant_status",
                        (f"Генерирую ответ через {model_name}...", ACCENT)
                    ))

                answer_parts = []
                with urllib.request.urlopen(request, timeout=OLLAMA_TIMEOUT) as response:
                    for raw_line in response:
                        if self.closing:
                            break
                        line = raw_line.decode("utf-8").strip()
                        if not line:
                            continue
                        chunk = json.loads(line)
                        fragment = (
                            chunk.get("message", {}).get("content", "") or ""
                        )
                        if fragment:
                            answer_parts.append(fragment)
                            ui_queue.put(("assistant_stream", fragment))
                        if chunk.get("done"):
                            break

                answer = "".join(answer_parts).strip()
                if not answer:
                    raise RuntimeError("Ollama вернула пустой ответ.")
            else:
                raise RuntimeError(f"Неизвестный AI-движок: {provider}")

            if not self.closing:
                ui_queue.put(("assistant_answer", (history_question, answer)))

        except urllib.error.URLError as error:
            self._write_screen_debug(
                f"ASSISTANT CONNECTION ERROR provider={provider}; "
                f"model={self.selected_vision_model if provider == 'Gemini' else model_name}; "
                f"question={question[:300]!r}; error={error!r}"
            )
            reason = getattr(error, "reason", error)
            if provider == "Gemini":
                message = f"Ошибка подключения к Gemini API: {reason}"
            else:
                message = (
                    "Не удалось подключиться к Ollama.\n\n"
                    "Проверь, что Ollama запущена и доступна по адресу:\n"
                    f"{OLLAMA_BASE_URL}\n\nПодробности: {reason}"
                )
            print(f"[{provider.upper()} CONNECTION ERROR]", repr(error))
            if not self.closing:
                ui_queue.put(("assistant_error", message))

        except Exception as error:
            print(f"[{provider.upper()} ASSISTANT ERROR]", repr(error))
            self._write_screen_debug(
                f"ASSISTANT ERROR provider={provider}; "
                f"model={self.selected_vision_model if provider == 'Gemini' else model_name}; "
                f"question={question[:300]!r}; error={type(error).__name__}: {error!r}"
            )
            if not self.closing:
                ui_queue.put(("assistant_error", str(error)))

        finally:
            with self.assistant_lock:
                self.assistant_busy = False

    def process_assistant_queue(self):
        if self.closing:
            return

        try:
            next_request = self.assistant_request_queue.get_nowait()
        except queue.Empty:
            next_request = None

        if next_request:
            if len(next_request) == 4:
                question, context, chat_mode, attachments = next_request
            elif len(next_request) == 3:
                question, context, chat_mode = next_request
                attachments = []
            else:
                question, context = next_request
                chat_mode = False
                attachments = []
            self.submit_assistant_question(
                question, context, chat_mode=chat_mode, attachments=attachments
            )

        try:
            self.after(
                250,
                self.process_assistant_queue
            )
        except Exception:
            pass

    # ========================================================
    # GLOSSARY
    # ========================================================

    def load_glossary(self):
        try:
            if not GLOSSARY_PATH.exists():
                return []

            raw = GLOSSARY_PATH.read_text(
                encoding="utf-8-sig"
            )

            return self.parse_glossary(raw)

        except Exception as error:
            print("[GLOSSARY LOAD ERROR]", repr(error))
            return []

    @staticmethod
    def parse_glossary(raw_text):
        terms = []
        seen = set()
        total_chars = 0

        for raw_line in raw_text.splitlines():
            term = raw_line.strip()

            if not term or term.startswith("#"):
                continue

            if term.startswith(("- ", "• ", "* ")):
                term = term[2:].strip()

            if not term:
                continue

            key = term.casefold()

            if key in seen:
                continue

            if len(term) > 100:
                term = term[:100].strip()
                key = term.casefold()

            if key in seen:
                continue

            if len(terms) >= MAX_GLOSSARY_TERMS:
                break

            if total_chars + len(term) > MAX_GLOSSARY_CHARS:
                break

            terms.append(term)
            seen.add(key)
            total_chars += len(term)

        return terms

    def glossary_button_text(self):
        return f"Словарь ({len(self.glossary_terms)})"

    def open_glossary(self):
        if self.glossary_window is not None:
            try:
                if self.glossary_window.winfo_exists():
                    self.glossary_window.focus_force()
                    self.glossary_window.lift()
                    return
            except Exception:
                self.glossary_window = None

        win = ctk.CTkToplevel(self)
        self.glossary_window = win

        win.title("Словарь терминов")
        win.geometry("620x520")
        win.minsize(460, 360)
        win.configure(fg_color=BG)
        win.transient(self)

        ctk.CTkLabel(
            win,
            text="Словарь терминов",
            font=("Segoe UI Semibold", 20),
            text_color=TEXT
        ).pack(anchor="w", padx=22, pady=(20, 6))

        ctk.CTkLabel(
            win,
            text=(
                "Добавляй имена, названия компаний и технические слова. "
                "Один термин или короткая фраза на строку."
            ),
            justify="left",
            anchor="w",
            wraplength=560,
            text_color=MUTED,
            font=("Segoe UI", 12)
        ).pack(fill="x", padx=22, pady=(0, 12))

        self.glossary_editor = ctk.CTkTextbox(
            win,
            fg_color=PANEL,
            text_color=TEXT,
            font=("Segoe UI", 15),
            corner_radius=12,
            wrap="word",
            border_width=1,
            border_color="#232733"
        )

        self.glossary_editor.pack(
            fill="both",
            expand=True,
            padx=22,
            pady=(0, 12)
        )

        self.glossary_editor.insert(
            "1.0",
            "\n".join(self.glossary_terms)
        )

        self.glossary_text_widget = (
            self.glossary_editor._textbox
        )

        self.glossary_text_widget.configure(
            exportselection=False
        )

        self.glossary_text_widget.bind(
            "<Control-KeyPress>",
            lambda event: self._handle_editor_ctrl_key(
                event,
                self.glossary_text_widget
            ),
            add="+"
        )

        self.glossary_text_widget.bind(
            "<Button-3>",
            lambda event: self._show_editor_context_menu(
                event,
                self.glossary_text_widget,
                self.glossary_context_menu
            ),
            add="+"
        )

        self.glossary_context_menu = tk.Menu(
            win,
            tearoff=0
        )

        self.glossary_context_menu.add_command(
            label="Копировать",
            command=lambda: self._copy_widget_selection(
                None,
                self.glossary_text_widget
            )
        )

        self.glossary_context_menu.add_command(
            label="Вставить",
            command=lambda: self._paste_into_widget(
                None,
                self.glossary_text_widget
            )
        )

        self.glossary_context_menu.add_command(
            label="Вырезать",
            command=lambda: self._cut_widget_selection(
                None,
                self.glossary_text_widget
            )
        )

        self.glossary_context_menu.add_separator()

        self.glossary_context_menu.add_command(
            label="Выделить всё",
            command=lambda: self._select_all_in_widget(
                None,
                self.glossary_text_widget
            )
        )

        ctk.CTkLabel(
            win,
            text=(
                f"До {MAX_GLOSSARY_TERMS} терминов, "
                f"максимум {MAX_GLOSSARY_CHARS} символов"
            ),
            text_color=MUTED,
            font=("Segoe UI", 11)
        ).pack(anchor="w", padx=22, pady=(0, 8))

        buttons = ctk.CTkFrame(
            win,
            fg_color="transparent"
        )

        buttons.pack(
            fill="x",
            padx=22,
            pady=(0, 20)
        )

        ctk.CTkButton(
            buttons,
            text="Сохранить",
            width=130,
            fg_color=ACCENT,
            hover_color="#3a74e0",
            command=self.save_glossary
        ).pack(side="right")

        ctk.CTkButton(
            buttons,
            text="Отмена",
            width=110,
            fg_color=NEUTRAL,
            hover_color="#363c4a",
            command=self._close_glossary
        ).pack(side="right", padx=(0, 10))

        win.protocol(
            "WM_DELETE_WINDOW",
            self._close_glossary
        )

    def _close_glossary(self):
        if self.glossary_window is not None:
            try:
                self.glossary_window.destroy()
            except Exception:
                pass

        self.glossary_window = None
        self.glossary_editor = None
        self.glossary_text_widget = None

    def _handle_editor_ctrl_key(self, event, widget):
        keycode = getattr(event, "keycode", None)

        if keycode == 67:
            return self._copy_widget_selection(event, widget)

        if keycode == 86:
            return self._paste_into_widget(event, widget)

        if keycode == 88:
            return self._cut_widget_selection(event, widget)

        if keycode == 65:
            return self._select_all_in_widget(event, widget)

        return None

    def _copy_widget_selection(self, event, widget):
        try:
            ranges = widget.tag_ranges("sel")

            if len(ranges) < 2:
                self.set_status(
                    "Сначала выдели текст мышью",
                    MUTED,
                    MUTED
                )
                return "break"

            selected = widget.get(
                ranges[0],
                ranges[1]
            )

            if selected:
                self.clipboard_clear()
                self.clipboard_append(selected)
                self.update_idletasks()

                self.set_status(
                    "Текст скопирован",
                    TEXT,
                    SUCCESS
                )

        except Exception as error:
            print("[EDITOR COPY ERROR]", repr(error))

        return "break"

    def _paste_into_widget(self, event, widget):
        try:
            pasted = self.clipboard_get()
            ranges = widget.tag_ranges("sel")

            if len(ranges) >= 2:
                widget.delete(ranges[0], ranges[1])

            widget.insert("insert", pasted)
            widget.see("insert")
            widget.focus_set()

        except Exception as error:
            print("[EDITOR PASTE ERROR]", repr(error))

            self.set_status(
                "Не удалось вставить текст",
                DANGER,
                DANGER
            )

        return "break"

    def _cut_widget_selection(self, event, widget):
        ranges = widget.tag_ranges("sel")

        if len(ranges) < 2:
            return "break"

        self._copy_widget_selection(event, widget)

        ranges = widget.tag_ranges("sel")

        if len(ranges) >= 2:
            widget.delete(ranges[0], ranges[1])

        return "break"

    def _select_all_in_widget(self, event, widget):
        widget.tag_add("sel", "1.0", "end-1c")
        widget.mark_set("insert", "end-1c")
        widget.see("insert")
        widget.focus_set()

        return "break"

    def _show_editor_context_menu(self, event, widget, menu):
        widget.focus_set()

        try:
            menu.tk_popup(
                event.x_root,
                event.y_root
            )
        finally:
            menu.grab_release()

        return "break"

    def save_glossary(self):
        if self.glossary_editor is None:
            return

        raw = self.glossary_editor.get(
            "1.0",
            "end-1c"
        )

        terms = self.parse_glossary(raw)

        try:
            GLOSSARY_PATH.write_text(
                "\n".join(terms) + ("\n" if terms else ""),
                encoding="utf-8"
            )

        except Exception as error:
            self.set_status(
                f"Не удалось сохранить словарь: {error}",
                DANGER,
                DANGER
            )
            return

        self.glossary_terms = terms

        self.glossary_btn.configure(
            text=self.glossary_button_text()
        )

        self.set_status(
            f"Словарь сохранён: {len(terms)} терминов",
            TEXT,
            SUCCESS
        )

        self._close_glossary()

    def build_glossary_kwargs(self, model):
        terms = list(self.glossary_terms)

        if not terms:
            return {}

        hint_text = ", ".join(terms)

        try:
            parameters = inspect.signature(
                model.transcribe
            ).parameters

        except (TypeError, ValueError):
            parameters = {}

        if "hotwords" in parameters:
            return {
                "hotwords": hint_text
            }

        if "initial_prompt" in parameters:
            return {
                "initial_prompt": (
                    "Имена, названия и специальные термины: "
                    + hint_text
                )
            }

        print(
            "[GLOSSARY] Версия faster-whisper не поддерживает "
            "hotwords/initial_prompt."
        )

        return {}

    # ========================================================
    # GENERAL UI METHODS
    # ========================================================

    def change_opacity(self, value):
        try:
            opacity = max(
                0.30,
                min(1.0, float(value))
            )

            self.attributes("-alpha", opacity)

            self.opacity_label.configure(
                text=f"{round(opacity * 100)}%"
            )

        except Exception as error:
            print("[OPACITY ERROR]", error)

    def set_status(self, text, color=MUTED, dot="#f5a524"):
        self.status_label.configure(
            text=text,
            text_color=color
        )

        self.dot.configure(
            text_color=dot
        )

    def append_text(self, text):
        if not text or not text.strip():
            return

        self.textbox.insert(
            "end",
            text.strip() + "\n"
        )

        self.trim_visible_text()
        self.textbox.see("end")

    def show_interim(self, text):
        if not text or not text.strip():
            return

        widget = self.text_widget

        widget.delete(
            "gemini_interim_start",
            "end-1c"
        )

        widget.insert(
            "gemini_interim_start",
            text.strip(),
            "gemini_interim"
        )

        widget.see("end")

    def commit_interim(self, text):
        widget = self.text_widget

        widget.delete(
            "gemini_interim_start",
            "end-1c"
        )

        if text and text.strip():
            self.save_transcript(text)

            widget.insert(
                "gemini_interim_start",
                text.strip() + "\n"
            )

            self.feed_assistant_text(text)

        self.trim_visible_text()

        widget.mark_set(
            "gemini_interim_start",
            "end-1c"
        )

        widget.see("end")

    def _handle_ctrl_key(self, event):
        keycode = getattr(event, "keycode", None)

        if keycode == 67:
            return self._copy_selection_shortcut(event)

        if keycode == 86:
            return self._paste_shortcut(event)

        if keycode == 88:
            return self._cut_selection(event)

        if keycode == 65:
            return self._select_all(event)

        return None

    def _copy_selection_shortcut(self, event=None):
        widget = self.text_widget

        try:
            ranges = widget.tag_ranges("sel")

            if len(ranges) < 2:
                self.set_status(
                    "Сначала выдели текст мышью",
                    MUTED,
                    MUTED
                )
                return "break"

            selected = widget.get(
                ranges[0],
                ranges[1]
            )

            if selected:
                self.clipboard_clear()
                self.clipboard_append(selected)
                self.update_idletasks()

                self.set_status(
                    "Выделенный текст скопирован",
                    TEXT,
                    SUCCESS
                )

        except Exception as error:
            print("[CLIPBOARD COPY ERROR]", repr(error))

        return "break"

    def _paste_shortcut(self, event=None):
        widget = self.text_widget

        try:
            pasted = self.clipboard_get()

            if str(widget.cget("state")) == "disabled":
                return "break"

            ranges = widget.tag_ranges("sel")

            if len(ranges) >= 2:
                widget.delete(
                    ranges[0],
                    ranges[1]
                )

            widget.insert("insert", pasted)
            widget.see("insert")
            widget.focus_set()

        except Exception as error:
            print("[CLIPBOARD PASTE ERROR]", repr(error))

            self.set_status(
                "Не удалось вставить текст",
                DANGER,
                DANGER
            )

        return "break"

    def _cut_selection(self, event=None):
        self._copy_selection_shortcut(event)

        ranges = self.text_widget.tag_ranges("sel")

        if len(ranges) >= 2:
            self.text_widget.delete(
                ranges[0],
                ranges[1]
            )

        return "break"

    def _select_all(self, event=None):
        widget = self.text_widget

        widget.tag_add(
            "sel",
            "1.0",
            "end-1c"
        )

        widget.mark_set(
            "insert",
            "end-1c"
        )

        widget.see("insert")
        widget.focus_set()

        return "break"

    def _show_text_context_menu(self, event):
        self.text_widget.focus_set()

        try:
            self.text_context_menu.tk_popup(
                event.x_root,
                event.y_root
            )
        finally:
            self.text_context_menu.grab_release()

        return "break"

    def copy_text(self, all_text=False):
        widget = self.text_widget
        ranges = widget.tag_ranges("sel")

        if all_text or len(ranges) < 2:
            text = widget.get(
                "1.0",
                "end-1c"
            )

            message = "Весь отображаемый текст скопирован"

        else:
            text = widget.get(
                ranges[0],
                ranges[1]
            )

            message = "Выделенный текст скопирован"

        if not text:
            self.set_status(
                "Нет текста для копирования",
                MUTED,
                MUTED
            )
            return

        try:
            self.clipboard_clear()
            self.clipboard_append(text)
            self.update_idletasks()

            self.set_status(
                message,
                TEXT,
                SUCCESS
            )

        except Exception as error:
            print("[CLIPBOARD ERROR]", repr(error))
            self.set_status(
                "Не удалось скопировать текст",
                DANGER,
                DANGER
            )

    def clear(self):
        self.textbox.delete(
            "1.0",
            "end"
        )

        self.text_widget.mark_set(
            "gemini_interim_start",
            "end-1c"
        )

    # ========================================================
    # START / STOP
    # ========================================================

    def on_start(self):
        if self.running:
            return

        try:
            self.create_session()

        except Exception as error:
            self.set_status(
                f"Не удалось создать сессию: {error}",
                DANGER,
                DANGER
            )
            return

        self.running = True
        self.refresh_assistant_history()

        stop_event.clear()
        worker_error.clear()

        self.assistant_context.clear()
        self.pending_question_parts.clear()

        self.last_question_text = ""
        self.last_question_time = 0.0
        self.last_screen_question = ""
        self.last_screen_question_time = 0.0
        self.last_screen_batch_answer = ""
        self.screen_batch_items = []
        self.screen_batch_index = 0

        while True:
            try:
                audio_queue.get_nowait()
            except queue.Empty:
                break

        while True:
            try:
                ui_queue.get_nowait()
            except queue.Empty:
                break

        selected_model = self.model_choice.get()

        self.start_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.model_selector.configure(state="disabled")

        status = (
            "Подключаю Gemini..."
            if selected_model == "Gemini"
            else f"Загружаю Whisper {MODEL_NAME}..."
        )

        self.set_status(
            status,
            TEXT,
            ACCENT
        )

        target = (
            self.gemini_recognition
            if selected_model == "Gemini"
            else self.whisper_recognition
        )

        threading.Thread(
            target=target,
            daemon=True
        ).start()

    def on_stop(self):
        if not self.running:
            return

        stop_event.set()

        self.stop_btn.configure(
            state="disabled"
        )

        self.set_status(
            "Останавливаю...",
            TEXT,
            MUTED
        )

    def refresh_audio_devices(self):
        """Обновляет список устройств записи и loopback для выбора источника."""
        if self.closing or self.audio_device_selector is None:
            return
        try:
            devices = sc.all_microphones(include_loopback=True)
            try:
                speakers = sc.all_speakers()
                default_speaker = sc.default_speaker()
                default_name = default_speaker.name
                cable_input = next(
                    (speaker.name for speaker in speakers
                     if "cable input" in speaker.name.casefold()),
                    None
                )
                cable_output = next(
                    (device.name for device in devices
                     if "cable output" in device.name.casefold()),
                    None
                )
                print(
                    "[AUDIO DEVICES] Default playback:", default_name,
                    "| VB-CABLE playback:", cable_input,
                    "| VB-CABLE capture:", cable_output
                )
            except Exception as detection_error:
                print("[AUDIO PLAYBACK ENUMERATION]", repr(detection_error))
            names = []
            for device in devices:
                suffix = " (loopback)" if getattr(device, "isloopback", False) else ""
                label = f"{device.name}{suffix}"
                if label not in names:
                    names.append(label)
            values = ["Автоматически (системный звук)"] + names
            self.audio_device_selector.configure(values=values)
            selected = self.selected_audio_device
            if selected not in values:
                selected = "Автоматически (системный звук)"
                self.selected_audio_device = selected
                self.audio_device_var.set(selected)
            else:
                self.audio_device_var.set(selected)
        except Exception as error:
            print("[AUDIO DEVICE ENUMERATION ERROR]", repr(error))

    def on_audio_device_changed(self, value):
        self.selected_audio_device = value
        self.db.execute(
            """
            INSERT INTO app_settings(key, value)
            VALUES('audio_device_name', ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value
            """,
            (value,)
        )
        self.db.commit()
        message = f"Источник звука: {value}"
        if self.running:
            message += " (применится при следующем запуске записи)"
        self.set_status(message, TEXT, ACCENT)

    # ========================================================
    # AUDIO CAPTURE
    # ========================================================

    def capture(self):
        try:
            devices = sc.all_microphones(include_loopback=True)
            env_override = os.environ.get("AUDIO_DEVICE_NAME", "").strip()
            selected_override = env_override or (
                self.selected_audio_device
                if self.selected_audio_device != "Автоматически (системный звук)"
                else ""
            )
            requested_device = selected_override.casefold()
            mic = None

            if requested_device:
                requested_device = requested_device.replace(" (loopback)", "")
                mic = next(
                    (device for device in devices
                     if requested_device in device.name.casefold()),
                    None
                )
                if mic is None:
                    available = "; ".join(device.name for device in devices)
                    raise RuntimeError(
                        f"Выбранное устройство '{selected_override}' не найдено. "
                        f"Доступные устройства: {available or 'нет'}"
                    )
            else:
                # 1. Loopback активного системного устройства воспроизведения.
                try:
                    default_speaker = sc.default_speaker()
                    speaker_name = default_speaker.name.casefold()

                    # Если системный вывод уже направлен в VB-CABLE Input,
                    # записываем соответствующий capture endpoint CABLE Output.
                    if "cable input" in speaker_name:
                        mic = next(
                            (device for device in devices
                             if "cable output" in device.name.casefold()),
                            None
                        )

                    # Иначе используем WASAPI loopback активного устройства вывода.
                    if mic is None:
                        mic = next(
                            (
                                device for device in devices
                                if getattr(device, "isloopback", False)
                                and (
                                    device.name.casefold() == speaker_name
                                    or speaker_name in device.name.casefold()
                                    or device.name.casefold() in speaker_name
                                )
                            ),
                            None
                        )
                except Exception as speaker_error:
                    print("[AUDIO DEFAULT SPEAKER DETECTION]", repr(speaker_error))

                # VB-CABLE capture endpoint как резервный источник.
                if mic is None:
                    mic = next(
                        (
                            device for device in devices
                            if "cable output" in device.name.casefold()
                        ),
                        None
                    )

                # 3. Слуховые устройства/микрофон как резервный источник.
                if mic is None:
                    mic = next(
                        (device for device in devices if "phonak" in device.name.casefold()),
                        None
                    )

                if mic is None:
                    try:
                        mic = sc.default_microphone()
                    except Exception:
                        mic = None

            if mic is None:
                available = "; ".join(device.name for device in devices)
                raise RuntimeError(
                    "Не найдено устройство записи звука. Подключи микрофон или "
                    "задай AUDIO_DEVICE_NAME. Доступные устройства: "
                    f"{available or 'нет'}"
                )

            ui_queue.put(("status", "Захват звука: " + mic.name))
            print("[AUDIO] Selected input:", mic.name)

            # 1 канал достаточен для субтитров и совместим с большинством микрофонов.
            with mic.recorder(samplerate=SAMPLE_RATE, channels=1) as recorder:

                while not stop_event.is_set():
                    data = recorder.record(
                        numframes=RECORD_FRAMES
                    )

                    if getattr(data, "ndim", 1) > 1:
                        mono = np.mean(data, axis=1)
                    else:
                        mono = data

                    audio = resample_poly(
                        mono,
                        1,
                        3
                    ).astype(np.float32)

                    try:
                        audio_queue.put(
                            audio,
                            timeout=0.5
                        )

                    except queue.Full:
                        ui_queue.put(
                            ("status", "Переполнение аудиобуфера")
                        )

        except Exception as error:
            worker_error.set()
            print("[AUDIO CAPTURE ERROR]", repr(error))
            ui_queue.put(
                (
                    "error",
                    "Ошибка аудиозахвата: " + str(error)
                )
            )
            stop_event.set()

    # ========================================================
    # WHISPER RECOGNITION
    # ========================================================

    def whisper_recognition(self):
        capture_thread = None

        try:
            print(f"[WHISPER] Loading {MODEL_NAME}...")

            try:
                model = WhisperModel(
                    MODEL_NAME,
                    device="cuda",
                    compute_type="float16"
                )
                print("[WHISPER] Model loaded on GPU.")
                loaded_device = "GPU"
            except Exception as cuda_error:
                print("[WHISPER] CUDA unavailable, switching to CPU:", repr(cuda_error))
                ui_queue.put(("status", "CUDA недоступна. Загружаю Whisper на CPU..."))
                model = WhisperModel(
                    MODEL_NAME,
                    device="cpu",
                    compute_type="int8"
                )
                loaded_device = "CPU (int8)"

            ui_queue.put(
                (
                    "status",
                    f"Whisper {MODEL_NAME} загружен: {loaded_device}"
                )
            )

            capture_thread = threading.Thread(
                target=self.capture,
                daemon=True
            )

            self.capture_thread = capture_thread
            capture_thread.start()

            buffer = []
            samples = 0

            while not stop_event.is_set():

                try:
                    part = audio_queue.get(
                        timeout=0.3
                    )

                except queue.Empty:
                    continue

                buffer.append(part)
                samples += len(part)

                if samples < BUFFER_SIZE:
                    continue

                audio = np.concatenate(buffer)

                buffer = []
                samples = 0

                options = {
                    "language": None,
                    "beam_size": 5,
                    "vad_filter": True,
                    "condition_on_previous_text": False
                }

                options.update(
                    self.build_glossary_kwargs(model)
                )

                segments, _info = model.transcribe(
                    audio,
                    **options
                )

                recognized = " ".join(
                    segment.text.strip()
                    for segment in segments
                    if segment.text.strip()
                )

                if recognized:
                    ui_queue.put(
                        ("text", recognized)
                    )

        except Exception as error:
            worker_error.set()
            print("[WHISPER ERROR]", repr(error))
            ui_queue.put(
                ("error", str(error))
            )

        finally:
            stop_event.set()

            if capture_thread is not None:
                capture_thread.join(timeout=2)

            if not worker_error.is_set():
                ui_queue.put(
                    ("status", "Остановлено")
                )

            ui_queue.put(
                ("finished", "")
            )

    # ========================================================
    # GEMINI LIVE TRANSCRIPTION
    # ========================================================

    def gemini_recognition(self):
        capture_thread = None

        try:
            api_key = (
                os.environ.get("GEMINI_API_KEY")
                or os.environ.get("GOOGLE_API_KEY")
            )

            if not api_key:
                raise RuntimeError(
                    "Не найдена GEMINI_API_KEY (или GOOGLE_API_KEY)."
                )

            from google import genai
            from google.genai import types

            ui_queue.put(
                ("status", "Подключение к Gemini Live...")
            )

            async def run_live_session():
                client = genai.Client(
                    api_key=api_key,
                    http_options=types.HttpOptions(
                        api_version=GEMINI_LIVE_API_VERSION
                    )
                )
                print(
                    f"[GEMINI LIVE] model={GEMINI_MODEL_NAME}; "
                    f"api_version={GEMINI_LIVE_API_VERSION}"
                )

                transcription_config = (
                    types.AudioTranscriptionConfig()
                )

                if self.glossary_terms:
                    transcription_config = (
                        types.AudioTranscriptionConfig(
                            custom_vocabulary=list(
                                self.glossary_terms
                            )
                        )
                    )

                live_config = types.LiveConnectConfig(
                    response_modalities=["TEXT"],
                    input_audio_transcription=transcription_config
                )

                async with client.aio.live.connect(
                    model=GEMINI_MODEL_NAME,
                    config=live_config
                ) as session:

                    ui_queue.put(
                        ("status", "Gemini подключён")
                    )

                    nonlocal capture_thread

                    capture_thread = threading.Thread(
                        target=self.capture,
                        daemon=True
                    )

                    self.capture_thread = capture_thread
                    capture_thread.start()

                    async def send_audio():
                        while not stop_event.is_set():

                            try:
                                chunk = await asyncio.to_thread(
                                    audio_queue.get,
                                    True,
                                    0.1
                                )

                            except queue.Empty:
                                continue

                            pcm16 = (
                                np.clip(
                                    chunk,
                                    -1.0,
                                    1.0
                                ) * 32767.0
                            ).astype("<i2").tobytes()

                            await session.send_realtime_input(
                                audio=types.Blob(
                                    data=pcm16,
                                    mime_type="audio/pcm;rate=16000"
                                )
                            )

                    async def receive_transcripts():
                        async for response in session.receive():

                            content = getattr(
                                response,
                                "server_content",
                                None
                            )

                            if content is None:
                                continue

                            interim = getattr(
                                content,
                                "interim_input_transcription",
                                None
                            )

                            final = getattr(
                                content,
                                "input_transcription",
                                None
                            )

                            if (
                                interim is not None
                                and interim.text
                            ):
                                ui_queue.put(
                                    ("interim", interim.text)
                                )

                            if (
                                final is not None
                                and final.text
                            ):
                                ui_queue.put(
                                    ("text", final.text)
                                )

                    sender = asyncio.create_task(
                        send_audio()
                    )

                    receiver = asyncio.create_task(
                        receive_transcripts()
                    )

                    try:
                        done, _pending = await asyncio.wait(
                            (sender, receiver),
                            return_when=asyncio.FIRST_COMPLETED
                        )

                        if receiver in done and not stop_event.is_set():
                            receiver_error = receiver.exception()
                            if receiver_error is not None:
                                raise receiver_error
                            raise RuntimeError(
                                "Gemini Live завершила поток при активном захвате звука."
                            )

                        await sender

                    finally:
                        try:
                            await session.send_realtime_input(
                                audio_stream_end=True
                            )

                        except Exception as end_error:
                            print(
                                "[GEMINI AUDIO END]",
                                repr(end_error)
                            )

                        if not receiver.done():
                            receiver.cancel()
                        await asyncio.gather(
                            receiver,
                            return_exceptions=True
                        )

            asyncio.run(
                run_live_session()
            )

        except Exception as error:
            worker_error.set()
            print("[GEMINI ERROR]", repr(error))
            error_message = str(error)
            status_code = getattr(error, "code", None)
            is_404 = str(status_code) == "404" or "404" in error_message
            if is_404:
                error_message = (
                    "Gemini Live вернул HTTP 404. В этой версии программы "
                    f"для Live закреплён API {GEMINI_LIVE_API_VERSION}; "
                    "проверь обновление google-genai, доступность модели "
                    f"{GEMINI_MODEL_NAME} для ключа и повтори запуск. "
                    f"Ответ сервера: {error_message}"
                )
            ui_queue.put(
                (
                    "error",
                    f"Gemini: {error_message}"
                )
            )

        finally:
            stop_event.set()

            if capture_thread is not None:
                capture_thread.join(timeout=2)

            if not worker_error.is_set():
                ui_queue.put(
                    ("status", "Остановлено")
                )

            ui_queue.put(
                ("finished", "")
            )

    # ========================================================
    # UI QUEUE
    # ========================================================

    def update_ui(self):
        if self.closing:
            return

        try:
            while True:
                kind, value = ui_queue.get_nowait()

                if kind == "text":
                    self.commit_interim(value)

                elif kind == "interim":
                    self.show_interim(value)
                    self.set_status(
                        "Gemini распознаёт речь...",
                        TEXT,
                        ACCENT
                    )

                elif kind == "status":
                    if (
                        "Захват звука" in value
                        or "загружен на GPU" in value
                        or "Gemini подключён" in value
                    ):
                        self.set_status(
                            value,
                            TEXT,
                            SUCCESS
                        )
                    else:
                        self.set_status(
                            value,
                            MUTED,
                            ACCENT
                        )

                elif kind == "error":
                    self.set_status(
                        "Ошибка: " + value,
                        DANGER,
                        DANGER
                    )

                elif kind == "assistant_status":
                    message, color = value
                    self.set_assistant_status(
                        message,
                        color
                    )

                elif kind == "assistant_stream":
                    self.set_assistant_answer(value, append=True)
                    self.append_ai_chat_stream(value)

                elif kind == "assistant_answer":
                    question, answer = value
                    self.ai_chat_streaming = False
                    self.ai_chat_stream_index = None
                    self.set_assistant_status(
                        "Ответ готов",
                        SUCCESS
                    )

                    try:
                        self.save_assistant_answer(question, answer)
                        self.refresh_assistant_history()
                    except Exception as db_error:
                        print("[ASSISTANT DB ERROR]", repr(db_error))

                elif kind == "assistant_error":
                    self.ai_chat_streaming = False
                    self.ai_chat_stream_index = None
                    self.set_assistant_answer(
                        "\n\nНе удалось завершить ответ:\n" + value,
                        append=True
                    )
                    self.append_ai_chat_message("Ошибка AI", value)
                    self.set_assistant_status(
                        "Ошибка AI-запроса",
                        DANGER
                    )

                elif kind == "screen_status":
                    message, color = value
                    self.set_assistant_status(message, color)

                elif kind == "screen_restore_windows":
                    self._restore_screen_windows()

                elif kind == "screen_question":
                    self._restore_screen_windows()
                    self.handle_screen_question(value)

                elif kind == "screen_batch_answer":
                    self._restore_screen_windows()
                    question, answer = value
                    self.handle_screen_batch_answer(question, answer)

                elif kind == "screen_error":
                    self.screen_stop_event.set()
                    self.screen_enabled.set(False)
                    self.set_assistant_status(value, DANGER)
                    self._restore_screen_windows()

                elif kind == "assistant_next":
                    question, context = value
                    self.submit_assistant_question(
                        question,
                        context
                    )

                elif kind == "ollama_models":
                    self.update_ollama_model_list(value)

                elif kind == "gemini_models":
                    self.update_gemini_model_list(value)

                elif kind == "gemini_models_error":
                    self.set_assistant_status(
                        "Не удалось загрузить список Gemini: " + value, DANGER
                    )

                elif kind == "ollama_models_error":
                    self.set_assistant_status(
                        "Ошибка подключения к Ollama: " + value,
                        DANGER
                    )

                elif kind == "finished":
                    self.running = False
                    self.start_btn.configure(
                        state="normal"
                    )
                    self.stop_btn.configure(
                        state="disabled"
                    )
                    self.model_selector.configure(
                        state="normal"
                    )

        except queue.Empty:
            pass

        try:
            self.after(
                100,
                self.update_ui
            )
        except Exception:
            pass

    # ========================================================
    # CLOSE
    # ========================================================

    def close(self):
        if self.closing:
            return

        self.closing = True
        stop_event.set()
        self.screen_stop_event.set()

        if self.pending_question_after is not None:
            try:
                self.after_cancel(
                    self.pending_question_after
                )
            except Exception:
                pass

        try:
            self.db.commit()
            self.db.close()
        except Exception as error:
            print(
                "[DATABASE CLOSE ERROR]",
                repr(error)
            )

        self.destroy()


# ============================================================
# MAIN
# ============================================================

if __name__ == "__main__":
    app = LiveCaptionsApp()
    app.mainloop()
