"""Окно настроек."""
from __future__ import annotations

import copy

import keyring.errors
from PyQt6.QtGui import QKeySequence
from PyQt6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFormLayout, QHBoxLayout,
    QKeySequenceEdit, QLabel, QLineEdit, QMessageBox, QPlainTextEdit, QPushButton,
    QSpinBox, QTabWidget, QVBoxLayout, QWidget,
)

from ai_client import ModelsWorker
from config import (
    DEFAULT_HOTKEYS, DEFAULT_PRESETS, EFFORTS, HOTKEY_LABELS, KEYLESS_PROVIDERS, LANGUAGES, MODEL_SUGGESTIONS, PROVIDERS,
    Settings, get_api_key, set_api_key,
)
from hotkeys import normalize

KEY_HELP = {
    "qwen": 'Работает на твоём ПК через <a href="https://ollama.com/download/windows">Ollama</a>: '
            "без ключа и оплаты, снимки никуда не отправляются. Другую модель сначала скачай "
            "командой <b>ollama pull имя</b>. В режиме «Быстро» не размышляет и чаще ошибается.",
    "gemini": '<a href="https://aistudio.google.com/apikey">Получить ключ Gemini</a>. '
              "На бесплатном тарифе Google может использовать твои запросы "
              "для улучшения своих продуктов.",
    "claude": '<a href="https://platform.claude.com/settings/keys">Получить ключ Claude</a>. '
              "Платно, отдельно от подписки Claude. Поле можно оставить пустым, "
              "если выполнен вход командой <b>ant auth login</b>.",
    "openai": '<a href="https://platform.openai.com/api-keys">Получить ключ OpenAI</a>. '
              "Платно, отдельно от подписки ChatGPT.",
}

# Проверка ключа может закончиться после закрытия окна: держим ссылки на потоки
_running: set[ModelsWorker] = set()


def _combo(items: dict[str, str], current: str) -> QComboBox:
    c = QComboBox()
    for key, label in items.items():
        c.addItem(label, key)
    c.setCurrentIndex(c.findData(current))
    return c


def _spin(value: float, lo: float, hi: float, step: float, suffix: str,
          decimals: int = 1) -> QDoubleSpinBox:
    s = QDoubleSpinBox()
    s.setDecimals(decimals)
    s.setRange(lo, hi)
    s.setSingleStep(step)
    s.setSuffix(suffix)
    s.setValue(value)
    return s


def _int_spin(value: int, lo: int, hi: int, suffix: str = "") -> QSpinBox:
    s = QSpinBox()
    s.setRange(lo, hi)
    s.setSuffix(suffix)
    s.setValue(value)
    return s


def _note(text: str = "") -> QLabel:
    label = QLabel(text)
    label.setWordWrap(True)
    label.setOpenExternalLinks(True)
    return label


class SettingsDialog(QDialog):
    def __init__(self, settings: Settings, parent: QWidget | None = None):
        super().__init__(parent)
        self.setWindowTitle("Настройки ассистента")
        self.setMinimumWidth(500)
        self.result_settings = copy.deepcopy(settings)
        self._saved_keys = {p: get_api_key(p) for p in PROVIDERS}
        self._keys = dict(self._saved_keys)
        self._provider = settings.provider
        self._worker: ModelsWorker | None = None

        tabs = QTabWidget()
        tabs.addTab(self._ai_tab(), "ИИ")
        tabs.addTab(self._watch_tab(), "Слежение")
        tabs.addTab(self._hotkey_tab(), "Хоткеи")
        tabs.addTab(self._prompt_tab(), "Промпты")
        buttons = QDialogButtonBox()
        buttons.addButton("Сохранить", QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton("Отмена", QDialogButtonBox.ButtonRole.RejectRole)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        box = QVBoxLayout(self)
        box.addWidget(tabs)
        box.addWidget(buttons)
        self._load_provider()

    # --- вкладки ---
    def _ai_tab(self) -> QWidget:
        s, page = self.result_settings, QWidget()
        form = self.ai_form = QFormLayout(page)
        self.provider = _combo(PROVIDERS, s.provider)
        self.provider.currentIndexChanged.connect(self._switch_provider)
        self.model = QComboBox()
        self.model.setEditable(True)
        self.key = QLineEdit()
        self.key.setEchoMode(QLineEdit.EchoMode.Password)
        show = QPushButton("Показать")
        show.setCheckable(True)
        show.setAutoDefault(False)
        show.toggled.connect(lambda on: self.key.setEchoMode(
            QLineEdit.EchoMode.Normal if on else QLineEdit.EchoMode.Password))
        key_row = self.key_row = QHBoxLayout()
        key_row.addWidget(self.key, 1)
        key_row.addWidget(show)
        self.key_help = _note()
        self.base_url = QLineEdit(s.openai_base_url)
        self.base_url.setPlaceholderText("https://api.openai.com/v1")
        self.check_btn = QPushButton("Проверить ключ и загрузить модели")
        self.check_btn.setAutoDefault(False)
        self.check_btn.clicked.connect(self._check_key)
        self.check_result = _note()
        self.effort = _combo(EFFORTS, s.effort)
        self.language = _combo(LANGUAGES, s.language)
        self.opacity = _int_spin(s.opacity, 40, 100, " %")
        form.addRow("Провайдер", self.provider)
        form.addRow("API-ключ", key_row)
        form.addRow("", self.key_help)
        form.addRow("Адрес API", self.base_url)
        form.addRow("", self.check_btn)
        form.addRow("", self.check_result)
        form.addRow("Модель", self.model)
        form.addRow("Глубина анализа", self.effort)
        form.addRow("Язык ответа", self.language)
        form.addRow("Непрозрачность окна", self.opacity)
        return page

    def _watch_tab(self) -> QWidget:
        s, page = self.result_settings, QWidget()
        form = QFormLayout(page)
        self.interval = _spin(s.watch_interval, 1, 60, 0.5, " с")
        self.threshold = _spin(s.watch_threshold, 0.1, 100, 0.5, " % площади")
        self.cooldown = _spin(s.watch_cooldown, 1, 3600, 5, " с", decimals=0)
        self.limit = _int_spin(s.watch_hourly_limit, 1, 1000)
        form.addRow("Интервал снимков", self.interval)
        form.addRow("Порог изменений", self.threshold)
        form.addRow("Пауза между запросами", self.cooldown)
        form.addRow("Максимум запросов в час", self.limit)
        form.addRow(_note("Чем ниже порог, тем чаще уходят запросы к ИИ и тем больше расход."))
        return page

    def _hotkey_tab(self) -> QWidget:
        page = QWidget()
        form = QFormLayout(page)
        self.hotkeys: dict[str, QKeySequenceEdit] = {}
        for action, label in HOTKEY_LABELS.items():
            edit = QKeySequenceEdit(QKeySequence(self.result_settings.hotkeys[action]))
            edit.setMaximumSequenceLength(1)
            edit.setClearButtonEnabled(True)
            self.hotkeys[action] = edit
            form.addRow(label, edit)
        form.addRow(_note("Щёлкни по полю и нажми новое сочетание. Нужен Ctrl, Alt или Win, "
                          "клавиши F1–F24 работают и без них. Крестик убирает бинд."))
        reset = QPushButton("Вернуть стандартные")
        reset.setAutoDefault(False)
        reset.clicked.connect(self._reset_hotkeys)
        form.addRow(reset)
        return page

    def _prompt_tab(self) -> QWidget:
        s, page = self.result_settings, QWidget()
        box = QVBoxLayout(page)
        labels = {k: v[0] for k, v in DEFAULT_PRESETS.items()}
        self.default_preset = _combo(labels, s.default_preset)
        self.prompt_pick = _combo(labels, s.default_preset)
        self.prompt_text = QPlainTextEdit(s.prompts[s.default_preset])
        self.prompt_text.textChanged.connect(self._store_prompt)
        self.prompt_pick.currentIndexChanged.connect(
            lambda: self.prompt_text.setPlainText(s.prompts[self.prompt_pick.currentData()]))
        reset = QPushButton("Вернуть стандартный текст")
        reset.setAutoDefault(False)
        reset.clicked.connect(lambda: self.prompt_text.setPlainText(
            DEFAULT_PRESETS[self.prompt_pick.currentData()][1]))
        box.addWidget(QLabel("Быстрый ответ и слежение используют:"))
        box.addWidget(self.default_preset)
        box.addWidget(QLabel("Изменить промпт кнопки:"))
        box.addWidget(self.prompt_pick)
        box.addWidget(self.prompt_text, 1)
        box.addWidget(reset)
        return page

    # --- логика ---
    def _reset_hotkeys(self) -> None:
        for action, edit in self.hotkeys.items():
            edit.setKeySequence(QKeySequence(DEFAULT_HOTKEYS[action]))

    def _store_prompt(self) -> None:
        self.result_settings.prompts[self.prompt_pick.currentData()] = \
            self.prompt_text.toPlainText()

    def _store_provider(self) -> None:
        self._keys[self._provider] = self.key.text().strip()
        self.result_settings.models[self._provider] = self.model.currentText().strip()

    def _switch_provider(self) -> None:
        self._store_provider()
        self._provider = self.provider.currentData()
        self._load_provider()

    def _load_provider(self) -> None:
        p = self._provider
        self.key.setText(self._keys[p])
        self.key_help.setText(KEY_HELP[p])
        self._set_models(MODEL_SUGGESTIONS[p])
        self.check_result.clear()
        local = p in KEYLESS_PROVIDERS
        self.ai_form.setRowVisible(self.key_row, not local)
        self.check_btn.setText(
            "Проверить Ollama и загрузить модели" if local else "Проверить ключ и загрузить модели")
        self.ai_form.setRowVisible(self.base_url, p == "openai")

    def _set_models(self, models: list[str]) -> None:
        current = self.result_settings.models[self._provider]
        self.model.clear()
        self.model.addItems(models if current in models or not current else [current, *models])
        self.model.setCurrentText(current)

    def _check_key(self) -> None:
        self._store_provider()
        self.check_btn.setEnabled(False)
        self.provider.setEnabled(False)
        self.check_result.setText("Проверяю…")
        url = self.base_url.text().strip() if self._provider == "openai" else ""
        worker = ModelsWorker(self._provider, self._keys[self._provider], url)
        worker.loaded.connect(self._models_loaded)
        worker.failed.connect(self._check_done)
        worker.finished.connect(lambda: (worker.wait(), _running.discard(worker)))
        _running.add(worker)
        self._worker = worker
        worker.start()

    def _models_loaded(self, models: list[str]) -> None:
        self._store_provider()
        current = self.result_settings.models[self._provider]
        local = self._provider in KEYLESS_PROVIDERS
        ok = "Ollama работает" if local else "Ключ работает"
        self._check_done(f"{ok}, моделей доступно: {len(models)}.")
        if local and current not in models:
            self.check_result.setText(
                f"{ok}, но модель {current} не скачана. Выполни: ollama pull {current}")
            return
        self._set_models(models)
        if models and current not in models:
            self.check_result.setText(
                f"{ok}, но модели {current} в списке нет. Выбери другую.")

    def _check_done(self, text: str) -> None:
        self._worker = None
        self.check_btn.setEnabled(True)
        self.provider.setEnabled(True)
        self.check_result.setText(text)

    def _save(self) -> None:
        self._store_provider()
        s = self.result_settings
        hotkeys = {}
        try:
            for action, edit in self.hotkeys.items():
                combo = edit.keySequence().toString(QKeySequence.SequenceFormat.PortableText)
                hotkeys[action] = normalize(combo) if combo else ""
        except ValueError as e:
            QMessageBox.warning(self, "Хоткеи", str(e))
            return
        used = [combo for combo in hotkeys.values() if combo]
        if len(set(used)) < len(used):
            QMessageBox.warning(self, "Хоткеи", "Одно сочетание назначено на два действия.")
            return
        url = self.base_url.text().strip()
        if url and not url.startswith(("https://", "http://localhost", "http://127.0.0.1")):
            QMessageBox.warning(self, "Адрес API", "Адрес должен начинаться с https://")
            return
        s.hotkeys = hotkeys
        s.provider = self._provider
        s.openai_base_url = url
        s.effort = self.effort.currentData()
        s.language = self.language.currentData()
        s.opacity = self.opacity.value()
        s.watch_interval = self.interval.value()
        s.watch_threshold = self.threshold.value()
        s.watch_cooldown = self.cooldown.value()
        s.watch_hourly_limit = self.limit.value()
        s.default_preset = self.default_preset.currentData()
        for pid, text in s.prompts.items():
            if not text.strip():
                s.prompts[pid] = DEFAULT_PRESETS[pid][1]
        try:
            for p, key in self._keys.items():
                if key != self._saved_keys[p]:
                    set_api_key(p, key)
        except keyring.errors.KeyringError as e:
            QMessageBox.critical(self, "Ключ", f"Не удалось сохранить ключ: {e}")
            return
        self.accept()

    def done(self, code: int) -> None:
        if self._worker:
            self._worker.loaded.disconnect()
            self._worker.failed.disconnect()
            self._worker = None
        super().done(code)
