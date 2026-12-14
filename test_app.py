"""Проверки без реального ключа: .venv\\Scripts\\python -m unittest -v

Ответы ИИ отдаёт локальный поддельный сервер, но запросы делают настоящие SDK.
"""
import json
import re
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from ai_client import AIError, Request, Turn, list_models, only_last_image, stream_answer
from capture import changed_percent, encode_image, signature
from config import Settings
from hotkeys import _to_win, normalize
from latex import latex_to_text
from overlay import render_markdown
from watcher import ChangeGate


class FakeAI(BaseHTTPRequestHandler):
    last: dict = {}
    mode = "ok"

    def log_message(self, *_):
        pass

    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/api/tags":
            self._json(200, {"models": [{"name": "qwen-b"}, {"name": "qwen-a"}]})
        elif self.headers.get("x-goog-api-key"):
            self._json(200, {"models": [
                {"name": "models/gemini-x", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/gemini-embed", "supportedGenerationMethods": ["embedContent"]}]})
        else:
            self._json(200, {"object": "list", "has_more": False, "first_id": "m", "last_id": "m",
                             "data": [{"id": "m", "type": "model", "object": "model"}]})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        FakeAI.last = {"path": self.path, "body": body, "headers": dict(self.headers)}
        if FakeAI.mode == "bad_key":
            self._json(401, {"error": {"code": 401, "message": "bad", "type": "auth"},
                             "type": "error"})
            return
        if FakeAI.mode == "no_model":
            self._json(404, {"error": "model 'm' not found"})
            return
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        if self.path == "/api/chat":
            self._ollama()
        elif "messages" in self.path:
            self._claude()
        elif "streamGenerateContent" in self.path:
            self._gemini()
        else:
            self._openai()

    def _ev(self, obj, name=None):
        if name:
            self.wfile.write(f"event: {name}\n".encode())
        data = obj if isinstance(obj, str) else json.dumps(obj)
        self.wfile.write(f"data: {data}\n\n".encode())
        self.wfile.flush()

    def _ollama(self):
        stop = {"long": "length"}.get(FakeAI.mode, "stop")
        texts = () if FakeAI.mode.startswith("only_thoughts") else ("При", "вет")
        if FakeAI.mode == "only_thoughts_long":
            stop = "length"
        for event in (
            {"message": {"role": "assistant", "content": "", "thinking": "мысли"}, "done": False},
            *({"message": {"role": "assistant", "content": t}, "done": False} for t in texts),
            {"message": {"role": "assistant", "content": ""}, "done": True, "done_reason": stop}):
            self.wfile.write(json.dumps(event).encode() + b"\n")
            self.wfile.flush()

    def _claude(self):
        stop = {"refusal": "refusal", "long": "max_tokens"}.get(FakeAI.mode, "end_turn")
        self._ev({"type": "message_start", "message": {
            "id": "1", "type": "message", "role": "assistant", "model": "m", "content": [],
            "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1}}}, "message_start")
        self._ev({"type": "content_block_start", "index": 0,
                  "content_block": {"type": "text", "text": ""}}, "content_block_start")
        for t in ("При", "вет"):
            self._ev({"type": "content_block_delta", "index": 0,
                      "delta": {"type": "text_delta", "text": t}}, "content_block_delta")
        self._ev({"type": "content_block_stop", "index": 0}, "content_block_stop")
        self._ev({"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
                  "usage": {"output_tokens": 2}}, "message_delta")
        self._ev({"type": "message_stop"}, "message_stop")

    def _gemini(self):
        stop = {"refusal": "SAFETY", "long": "MAX_TOKENS"}.get(FakeAI.mode, "STOP")
        parts = [{"text": "мысли", "thought": True}, {"text": "При"}]
        self._ev({"candidates": [{"content": {"role": "model", "parts": parts}}]})
        self._ev({"candidates": [{"content": {"role": "model", "parts": [{"text": "вет"}]},
                                  "finishReason": stop}]})

    def _openai(self):
        stop = {"long": "length"}.get(FakeAI.mode, "stop")
        for t, r in (("При", None), ("вет", None), (None, stop)):
            self._ev({"id": "1", "object": "chat.completion.chunk", "created": 1, "model": "m",
                      "choices": [{"index": 0, "delta": {"content": t} if t else {},
                                   "finish_reason": r}]})
        self._ev("[DONE]")


class Streaming(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeAI)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        FakeAI.mode = "ok"

    def _ask(self, provider, model="m", key="k"):
        img = encode_image(Image.new("RGB", (40, 30), "white"), 1600)
        turns = [Turn("user", "Вопрос", img), Turn("assistant", "Ответ"), Turn("user", "Ещё")]
        url = self.url + "/v1" if provider == "openai" else self.url
        return "".join(stream_answer(Request(provider, model, key, "система", turns,
                                             "medium", url)))

    def test_text(self):
        for p in ("claude", "gemini", "openai", "qwen"):
            with self.subTest(p):
                self.assertEqual(self._ask(p), "Привет")
                self.assertIn("iVBOR", json.dumps(FakeAI.last["body"]))  # PNG ушёл

    def test_claude_params(self):
        self._ask("claude", "claude-opus-5-5")
        body = FakeAI.last["body"]
        self.assertEqual(body["fallbacks"], "default")
        self.assertEqual(body["output_config"], {"effort": "medium"})
        self._ask("claude", "claude-haiku-5-5")
        self.assertNotIn("fallbacks", FakeAI.last["body"])

    def test_gemini_params(self):
        self._ask("gemini", "gemini-3.8-flash")
        body = FakeAI.last["body"]
        self.assertIn("MEDIUM", body["generationConfig"]["thinkingConfig"].values())
        self.assertEqual([c["role"] for c in body["contents"]], ["user", "model", "user"])
        self.assertIn("систем", json.dumps(body, ensure_ascii=False))

    def test_truncated(self):
        FakeAI.mode = "long"
        for p in ("claude", "gemini", "openai", "qwen"):
            with self.subTest(p):
                self.assertIn("обрезан", self._ask(p))

    def test_refusal(self):
        FakeAI.mode = "refusal"
        for p in ("claude", "gemini"):
            with self.subTest(p), self.assertRaises(AIError):
                self._ask(p)

    def test_bad_key(self):
        FakeAI.mode = "bad_key"
        for p in ("claude", "gemini", "openai"):
            with self.subTest(p), self.assertRaisesRegex(AIError, "Ключ не подошёл"):
                self._ask(p)

    def test_no_key(self):
        with self.assertRaisesRegex(AIError, "Нет API-ключа"):
            self._ask("gemini", key="")

    def test_qwen(self):
        self.assertEqual(self._ask("qwen", key=""), "Привет")  # ключ не нужен
        body = FakeAI.last["body"]
        self.assertIs(body["think"], True)
        self.assertGreater(body["options"]["num_ctx"], 4096)
        self.assertEqual([m["role"] for m in body["messages"]],
                         ["system", "user", "assistant", "user"])
        self.assertEqual(list_models("qwen", "", self.url), ["qwen-a", "qwen-b"])
        FakeAI.mode = "only_thoughts"
        self.assertEqual(self._ask("qwen", key=""), "мысли")
        FakeAI.mode = "only_thoughts_long"
        with self.assertRaisesRegex(AIError, "не смог"):
            self._ask("qwen", key="")
        FakeAI.mode = "no_model"
        with self.assertRaisesRegex(AIError, "ollama pull m"):
            self._ask("qwen", key="")
        req = Request("qwen", "m", "", "", [Turn("user", "?")], base_url="http://127.0.0.1:9")
        with self.assertRaisesRegex(AIError, "Ollama не запущена"):
            list(stream_answer(req))

    def test_no_connection(self):
        req = Request("openai", "m", "k", "", [Turn("user", "?")], base_url="http://127.0.0.1:9/v1")
        with self.assertRaisesRegex(AIError, "Нет связи|вовремя"):
            list(stream_answer(req))

    def test_models(self):
        self.assertEqual(list_models("claude", "k", self.url), ["m"])
        self.assertEqual(list_models("openai", "k", self.url + "/v1"), ["m"])
        self.assertEqual(list_models("gemini", "k", self.url), ["gemini-x"])


def page(text="", size=(1920, 1080)):
    img = Image.new("RGB", size, "white")
    ImageDraw.Draw(img).multiline_text((200, 200), text, "black", ImageFont.load_default(28))
    return img


class Watching(unittest.TestCase):
    Q1 = "1. What is the capital of France?\nA) London\nB) Paris\nC) Rome\nD) Berlin"
    Q2 = "2. Which law relates current and voltage?\nA) Ohm\nB) Faraday\nC) Lenz\nD) Gauss"

    def test_change_detection(self):
        a, b = signature(page(self.Q1)), signature(page(self.Q2))
        self.assertEqual(changed_percent(a, a), 0)
        self.assertGreater(changed_percent(a, b), Settings().watch_threshold)
        cursor = page(self.Q1)
        ImageDraw.Draw(cursor).rectangle((900, 700, 902, 730), fill="black")
        self.assertLess(changed_percent(a, signature(cursor)), Settings().watch_threshold)
        self.assertEqual(changed_percent(a, signature(page("", (800, 600)))), 100)

    def test_gate(self):
        g = ChangeGate(2, 10, 2)
        a, b, c = (signature(page(t)) for t in (self.Q1, self.Q2, ""))
        self.assertTrue(g.check(a, 0))
        g.mark_sent(a, 0)
        self.assertFalse(g.check(a, 3))       # ничего не изменилось
        self.assertFalse(g.check(b, 6))       # изменилось, но ещё не успокоилось
        self.assertFalse(g.check(b, 9))       # пауза между запросами не прошла
        self.assertTrue(g.check(b, 12))       # изменение не потерялось
        g.mark_sent(b, 12)
        g.check(c, 30)
        self.assertFalse(g.check(c, 33))      # лимит в час
        self.assertTrue(g.check(c, 3601))     # окно лимита сдвинулось


class Misc(unittest.TestCase):
    def test_hotkeys(self):
        self.assertEqual(normalize("shift+ctrl+ы"), "Ctrl+Shift+S")
        self.assertEqual(_to_win("Ctrl+Shift+S"), (0x6, ord("S")))
        self.assertEqual(_to_win("F9"), (0, 0x78))
        self.assertEqual(_to_win("Alt+PgUp"), (0x1, 0x21))
        for bad in ("", "S", "Shift+S", "Ctrl+", "Foo+S"):
            with self.subTest(bad), self.assertRaises(ValueError):
                normalize(bad)

    def test_only_last_image(self):
        i = (b"x", "image/png")
        t = only_last_image([Turn("user", "a", i), Turn("user", "b", i), Turn("user", "c")])
        self.assertEqual([bool(x.image) for x in t], [False, True, False])

    def test_config(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.json"
            self.assertEqual(Settings.load(p), Settings())
            s = Settings(provider="claude", watch_interval=5)
            s.save(p)
            self.assertEqual(Settings.load(p), s)
            p.write_text('{"provider": "zzz", "watch_interval": -5, "models": 3, "x": 1}')
            self.assertEqual(Settings.load(p).provider, Settings().provider)
            self.assertEqual(Settings.load(p).watch_interval, 1)
            p.write_text("{битый")
            self.assertEqual(Settings.load(p), Settings())

    def test_markdown(self):
        html = render_markdown("**a** <img src='file:///x'>\n\n```python\nx = 1")
        self.assertIn("<strong>a</strong>", html)
        self.assertNotIn("<img", html)
        self.assertIn("<pre", html)
        code = re.sub(r"<[^>]+>", "", render_markdown("```html\n<b>\n```"))
        self.assertIn("&lt;b&gt;", code)

    def test_latex(self):
        for src, want in (
            (r"\[ I = \frac{U}{R_{\text{общ}}} = \frac{18\,\text{В}}{9\,\Omega} = 2\,\text{А} \]",
             r"I = U/R\_общ = (18 В)/(9 Ω) = 2 А"),
            (r"$x^2 + \sqrt{a+b} \leq 10^{-3}$", "x² + √(a+b) ≤ 10⁻³"),
            (r"\(\frac{\frac{a}{b}}{c}\)", "(a/b)/c"),
            (r"\(R_1 \cdot R_2\)", "R₁ · R₂"),
            ("цена $5 и ещё $7", "цена $5 и ещё $7"),
            ("```\n$x^2$\n``` и `$y^2$`", "```\n$x^2$\n``` и `$y^2$`"),
        ):
            with self.subTest(src):
                self.assertEqual(latex_to_text(src), want)


if __name__ == "__main__":
    unittest.main()
