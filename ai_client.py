"""Запросы к ИИ с потоковым ответом: Claude, Gemini, OpenAI-совместимые, локальный Qwen."""
from __future__ import annotations

import base64
import importlib
import json
import logging
import re
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field

from PyQt6.QtCore import QThread, pyqtSignal

from config import KEYLESS_PROVIDERS

log = logging.getLogger(__name__)

TIMEOUT = 120.0
MAX_TOKENS = 16000  # потолок ответа вместе с «размышлением» модели
CLAUDE_URL = "https://api.anthropic.com"
OLLAMA_URL = "http://127.0.0.1:11434"
OLLAMA_TIMEOUT = 300.0      # первая загрузка модели в память бывает долгой
OLLAMA_CONTEXT = 16384      # стандартных 4096 мало для снимка, размышления и диалога
OLLAMA_MAX_TOKENS = 8192
# Модели, для которых API сам повторяет отклонённый фильтром запрос на другой модели
CLAUDE_FALLBACK_MODELS = {
    "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5",
    "claude-fable-5-2", "claude-fable-5-1",
}
_TRUNCATED = "\n\n*Ответ обрезан: достигнут лимит длины.*"


class AIError(Exception):
    """Ошибка с текстом, который можно показать пользователю."""


@dataclass
class Turn:
    role: str  # "user" | "assistant"
    text: str
    image: tuple[bytes, str] | None = None  # (байты, mime)


@dataclass
class Request:
    provider: str
    model: str
    api_key: str
    system: str
    turns: list[Turn] = field(default_factory=list)
    effort: str = "medium"
    base_url: str = ""


def only_last_image(turns: list[Turn]) -> list[Turn]:
    """Оставить картинку только в последнем сообщении, где она есть: экономит токены."""
    last = max((i for i, t in enumerate(turns) if t.image), default=-1)
    return [t if i == last or not t.image else Turn(t.role, t.text) for i, t in enumerate(turns)]


def stream_answer(req: Request) -> Iterator[str]:
    """Куски текста ответа. Любая ошибка провайдера превращается в AIError."""
    if not req.model:
        raise AIError("Не выбрана модель. Открой настройки.")
    if not req.api_key and req.provider not in KEYLESS_PROVIDERS | {"claude"}:
        raise AIError("Нет API-ключа. Открой настройки и вставь ключ.")
    try:
        yield from _STREAMS[req.provider](req)
    except AIError:
        raise
    except Exception as e:
        log.warning("Запрос к %s не удался: %s", req.provider, type(e).__name__, exc_info=True)
        raise AIError(explain(e, req.provider)) from e


def preload(provider: str) -> None:
    """Загрузить SDK заранее: первый импорт занимает до нескольких секунд."""
    module = {"claude": "anthropic", "gemini": "google.genai", "openai": "openai",
              "qwen": "httpx2"}[provider]
    threading.Thread(target=importlib.import_module, args=(module,), daemon=True).start()


# --- Claude ---
def _claude_client(api_key: str, base_url: str = ""):
    import anthropic
    # Адрес задаём явно, чтобы ключ не ушёл на сервер из чужой переменной ANTHROPIC_BASE_URL.
    # Без ключа SDK сам возьмёт вход, сделанный через `ant auth login`.
    return anthropic.Anthropic(api_key=api_key or None, base_url=base_url or CLAUDE_URL,
                               timeout=TIMEOUT)


def _stream_claude(req: Request) -> Iterator[str]:
    messages = []
    for t in req.turns:
        content: list[dict] = []
        if t.image:
            data, mime = t.image
            content.append({"type": "image", "source": {
                "type": "base64", "media_type": mime,
                "data": base64.standard_b64encode(data).decode("ascii")}})
        content.append({"type": "text", "text": t.text})
        messages.append({"role": t.role, "content": content})
    params: dict = {"model": req.model, "max_tokens": MAX_TOKENS,
                    "system": req.system, "messages": messages}
    if not re.search(r"(haiku|sonnet)-4-5", req.model):  # там effort не поддерживается
        params["output_config"] = {"effort": req.effort}
    if req.model in CLAUDE_FALLBACK_MODELS:
        params["betas"] = ["server-side-fallback-2026-07-01"]
        params["fallbacks"] = "default"
    with _claude_client(req.api_key, req.base_url) as client:
        with client.beta.messages.stream(**params) as stream:
            yield from stream.text_stream
            final = stream.get_final_message()
    if final.stop_reason == "refusal":
        raise AIError("Claude отказался отвечать на этот запрос (сработал фильтр безопасности).")
    if final.stop_reason == "max_tokens":
        yield _TRUNCATED


# --- Gemini ---
def _gemini_client(api_key: str, base_url: str = ""):
    from google import genai
    from google.genai import types
    return genai.Client(api_key=api_key, http_options=types.HttpOptions(
        timeout=int(TIMEOUT * 1000), base_url=base_url or None))


def _stream_gemini(req: Request) -> Iterator[str]:
    from google.genai import types
    contents = []
    for t in req.turns:
        parts = []
        if t.image:
            parts.append(types.Part.from_bytes(data=t.image[0], mime_type=t.image[1]))
        parts.append(types.Part.from_text(text=t.text))
        contents.append(types.Content(role="user" if t.role == "user" else "model", parts=parts))
    config = types.GenerateContentConfig(system_instruction=req.system,
                                         max_output_tokens=MAX_TOKENS)
    if re.search(r"gemini-([3-9]|\d\d)", req.model):  # у 2.5 другой параметр
        config.thinking_config = types.ThinkingConfig(
            thinking_level=types.ThinkingLevel(req.effort.upper()))
    client = _gemini_client(req.api_key, req.base_url)
    reason, got_text = None, False
    try:
        for chunk in client.models.generate_content_stream(
                model=req.model, contents=contents, config=config):
            if chunk.prompt_feedback and chunk.prompt_feedback.block_reason:
                raise AIError("Gemini заблокировал запрос (фильтр безопасности).")
            for cand in (chunk.candidates or [])[:1]:
                reason = cand.finish_reason or reason
                for part in (cand.content.parts if cand.content else None) or []:
                    if part.text and not part.thought:
                        got_text = True
                        yield part.text
    finally:
        client.close()
    name = getattr(reason, "name", "")
    if name == "MAX_TOKENS":
        yield _TRUNCATED
    elif name not in ("", "STOP"):
        raise AIError(f"Gemini остановил ответ, причина: {name}.")
    elif not got_text:
        raise AIError("Gemini вернул пустой ответ. Попробуй ещё раз.")


# --- OpenAI и совместимые ---
def _openai_client(api_key: str, base_url: str = ""):
    import openai
    return openai.OpenAI(api_key=api_key, timeout=TIMEOUT,
                         base_url=base_url or "https://api.openai.com/v1")


def _stream_openai(req: Request) -> Iterator[str]:
    messages: list[dict] = [{"role": "system", "content": req.system}]
    for t in req.turns:
        if t.image:
            data, mime = t.image
            url = f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
            messages.append({"role": t.role, "content": [
                {"type": "image_url", "image_url": {"url": url}},
                {"type": "text", "text": t.text}]})
        else:
            messages.append({"role": t.role, "content": t.text})
    reason = None
    with _openai_client(req.api_key, req.base_url) as client:
        with client.chat.completions.create(
                model=req.model, messages=messages, stream=True) as stream:
            for chunk in stream:
                if not chunk.choices:
                    continue
                choice = chunk.choices[0]
                reason = choice.finish_reason or reason
                if choice.delta and choice.delta.content:
                    yield choice.delta.content
    if reason == "length":
        yield _TRUNCATED


# --- Qwen на этом ПК через Ollama ---
def _ollama_client(base_url: str = ""):
    import httpx2
    # trust_env=False: запрос к своему ПК не должен уходить в системный прокси
    return httpx2.Client(base_url=base_url or OLLAMA_URL, timeout=OLLAMA_TIMEOUT, trust_env=False)


def _ollama_error(status: int, body: bytes, model: str = "") -> AIError:
    try:
        detail = str(json.loads(body)["error"])
    except (ValueError, KeyError, TypeError):
        detail = body.decode("utf-8", "replace")
    if status == 404 and model:
        return AIError(f"Модель {model} не скачана. Выполни в терминале: ollama pull {model}")
    return AIError(f"Ошибка Ollama ({status}): {detail[:300]}")


def _stream_ollama(req: Request) -> Iterator[str]:
    messages: list[dict] = [{"role": "system", "content": req.system}]
    for t in req.turns:
        message: dict = {"role": t.role, "content": t.text}
        if t.image:
            message["images"] = [base64.b64encode(t.image[0]).decode("ascii")]
        messages.append(message)
    body = {"model": req.model, "messages": messages, "stream": True,
            # без размышления модель пишет ответ раньше, чем решит задачу, и ошибается
            "think": req.effort != "low",
            "keep_alive": "10m",
            "options": {"num_ctx": OLLAMA_CONTEXT, "num_predict": OLLAMA_MAX_TOKENS}}
    reason, got_text, thoughts = None, False, ""
    with _ollama_client(req.base_url) as client:
        with client.stream("POST", "/api/chat", json=body) as response:
            if response.status_code != 200:
                raise _ollama_error(response.status_code, response.read(), req.model)
            for line in response.iter_lines():
                if not line.strip():
                    continue
                event = json.loads(line)
                if event.get("error"):
                    raise AIError(f"Ошибка Ollama: {str(event['error'])[:300]}")
                message = event.get("message") or {}
                text = message.get("content") or ""
                thoughts += message.get("thinking") or ""
                got_text = got_text or bool(text)
                yield text  # пустой кусок во время размышления даёт проверить отмену
                reason = event.get("done_reason") or reason
    if not got_text and (reason == "length" or not thoughts.strip()):
        raise AIError("Qwen не смог дать ответ. Попробуй ещё раз.")
    if not got_text:
        yield thoughts.strip()  # маленькая модель иногда пишет весь ответ в поле размышления
    elif reason == "length":
        yield _TRUNCATED


_STREAMS = {"claude": _stream_claude, "gemini": _stream_gemini, "openai": _stream_openai,
            "qwen": _stream_ollama}


def list_models(provider: str, api_key: str, base_url: str = "") -> list[str]:
    """Доступные модели. Текст не генерируется, поэтому этим же запросом проверяем ключ."""
    if not api_key and provider not in KEYLESS_PROVIDERS | {"claude"}:
        raise AIError("Сначала вставь ключ.")
    try:
        if provider == "qwen":
            with _ollama_client(base_url) as client:
                response = client.get("/api/tags")
                if response.status_code != 200:
                    raise _ollama_error(response.status_code, response.content)
                return sorted(m["name"] for m in response.json().get("models") or [])
        if provider == "claude":
            with _claude_client(api_key, base_url) as client:
                return [m.id for m in client.models.list()]
        if provider == "gemini":
            client = _gemini_client(api_key, base_url)
            try:
                return [m.name.removeprefix("models/") for m in client.models.list()
                        if m.name and "gemini" in m.name
                        and "generateContent" in (m.supported_actions or ["generateContent"])]
            finally:
                client.close()
        with _openai_client(api_key, base_url) as client:
            return sorted(m.id for m in client.models.list())
    except AIError:
        raise
    except Exception as e:
        log.warning("Список моделей %s: %s", provider, type(e).__name__, exc_info=True)
        raise AIError(explain(e, provider)) from e


def explain(e: Exception, provider: str = "") -> str:
    """Понятный текст ошибки. У anthropic и openai код в status_code, у google-genai в code."""
    code = getattr(e, "status_code", None) or getattr(e, "code", None)
    detail = str(getattr(e, "message", "") or e).strip()[:300]
    low = detail.lower()
    if code == 401 or "api key not valid" in low or "api_key_invalid" in low:
        return "Ключ не подошёл. Проверь его в настройках."
    if "credit balance" in low or "insufficient_quota" in low or code == 402:
        return "На счёте API закончились деньги. Пополни баланс у провайдера."
    if code == 403:
        return f"Нет доступа: {detail}"
    if code == 404:
        return "Такая модель не найдена. Нажми «Проверить ключ» в настройках и выбери из списка."
    if code == 413:
        return "Снимок слишком большой. Выдели область поменьше."
    if code == 429 and re.search(r"limit: 0\b", str(e)):
        return "Эта модель недоступна на бесплатном тарифе. Выбери в настройках другую."
    if code == 429:
        return "Превышен лимит запросов. Подожди немного или проверь тариф у провайдера."
    if isinstance(code, int) and code >= 500:
        return f"Сервер ИИ временно недоступен ({code}). Попробуй позже."
    if code:
        return f"Ошибка запроса ({code}): {detail}"
    name = type(e).__name__
    if provider == "qwen" and "Connect" in name:
        return ("Ollama не запущена или не установлена. Запусти её из меню «Пуск» "
                "или поставь с ollama.com.")
    if "Timeout" in name:
        return "Сервер ИИ не ответил вовремя. Попробуй ещё раз."
    if "Connect" in name or "Network" in name:
        return "Нет связи с сервером ИИ. Проверь интернет или VPN."
    if "authentication" in low or "credentials" in name.lower():
        return "Нет API-ключа. Открой настройки и вставь ключ."
    return f"{name}: {detail}"


class AIWorker(QThread):
    """Один запрос в фоне. После cancel() новых сигналов не будет."""
    chunk = pyqtSignal(str)
    failed = pyqtSignal(str)
    done = pyqtSignal()

    def __init__(self, request: Request, parent=None):
        super().__init__(parent)
        self._request = request
        self._cancelled = threading.Event()

    def cancel(self) -> None:
        self._cancelled.set()

    def run(self) -> None:
        stream = stream_answer(self._request)
        try:
            for text in stream:
                if self._cancelled.is_set():
                    return
                if text:
                    self.chunk.emit(text)
        except AIError as e:
            if not self._cancelled.is_set():
                self.failed.emit(str(e))
        else:
            if not self._cancelled.is_set():
                self.done.emit()
        finally:
            stream.close()


class ModelsWorker(QThread):
    loaded = pyqtSignal(list)
    failed = pyqtSignal(str)

    def __init__(self, provider: str, api_key: str, base_url: str):
        super().__init__()
        self._args = (provider, api_key, base_url)

    def run(self) -> None:
        try:
            self.loaded.emit(list_models(*self._args))
        except AIError as e:
            self.failed.emit(str(e))
