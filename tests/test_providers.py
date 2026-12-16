"""The model providers besides Codex (D-PLG-006 30) against fake servers; no real service is called
(run: python plugins-src/ai-assistant/tests/test_providers.py).

- an OpenAI-compatible endpoint (Chat Completions, streamed, tools, pictures) as a local HTTP server, also as "Ollama"
  (/api/show capabilities);
- Claude through a stubbed anthropic client (the requests the plugin builds: no thinking, explicit effort, auto tool choice,
  tool results with pictures, refusal);
- the real anthropic SDK against a fake Anthropic-format server (a custom base URL with a bearer token, as a local proxy such
  as cc-switch): only when the package can be imported (AI_TEST_SITE: a folder with it and its dependencies).
"""

import base64
import contextlib
import io
import json
import os
import queue
import re
import sys
import tempfile
import threading
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
if os.environ.get("AI_TEST_SITE"):
    sys.path.insert(0, os.environ["AI_TEST_SITE"])
from test_flow import wait_for  # noqa: E402
from test_settings import Ctx  # noqa: E402
from test_stream import _load_main  # noqa: E402

main = _load_main()
from ai_assistant.aia import claude, keystore, native, openai_chat, providers  # noqa: E402

HERE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 32
SECRET = "sk-test-SECRET-1234567890"


def sse(chunks):
    return "".join("data: %s\n\n" % json.dumps(c) for c in chunks) + "data: [DONE]\n\n"


class FakeServer:
    """A local HTTP server: answers from routes {(method, path): handler(body, headers) -> (status, content type, text)};
    POST /v1/chat/completions and /v1/messages take the next scripted answer. Every request is recorded."""

    def __init__(self):
        self.requests = []
        self.script = queue.Queue()
        self.routes = {}
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _reply(self, method):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                data = json.loads(body) if body else None
                owner.requests.append({"method": method, "path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": data})
                route = owner.routes.get((method, self.path.split("?")[0]))
                if route is None and self.path.split("?")[0] in ("/v1/chat/completions", "/v1/messages"):
                    route = owner.script.get(timeout=5)
                if route is None:
                    status, ctype, text = 404, "application/json", '{"error": {"message": "not here"}}'
                else:
                    status, ctype, text = route(data, self.headers) if callable(route) else route
                raw = text.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                self._reply("GET")

            def do_POST(self):
                self._reply("POST")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d" % self.httpd.server_address[1]

    def chat(self, chunks):
        self.script.put((200, "text/event-stream", sse(chunks)))

    def posts(self, path):
        return [r for r in self.requests if r["method"] == "POST" and r["path"] == path]

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def tool_call_chunks(name, args, call_id="call_1"):
    text = json.dumps(args)
    half = len(text) // 2
    return [{"choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [
                {"index": 0, "id": call_id, "type": "function", "function": {"name": name, "arguments": text[:half]}}]}}]},
            {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": text[half:]}}]}}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}]


def text_chunks(text):
    return [{"choices": [{"index": 0, "delta": {"content": text[:3]}}]},
            {"choices": [{"index": 0, "delta": {"content": text[3:]}, "finish_reason": "stop"}]}]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ctx = Ctx(self.tmp.name)
        self.app = main.Assistant()
        self.app.found = {}
        self.old_app, main.APP = main.APP, self.app
        self.app.setup(self.ctx)
        self.conv = self.app.conversation("w")
        self.png = os.path.join(self.tmp.name, "view.png")
        with open(self.png, "wb") as f:
            f.write(PNG)
        self.core_calls = []

        def run_core(action, args, card_id):
            self.core_calls.append((action, dict(args)))
            return {"ai": {"ok": True, "summary": "two objects", "pictures": [self.png]},
                    "ui": {"ok": True, "summary": "two objects"}}
        self.conv.run_core = run_core

    def tearDown(self):
        self.conv.stop_client()
        main.APP = self.old_app
        self.tmp.cleanup()

    def choose(self, pid, base_url, model, key=None, auth=None):
        data = {"provider": pid, "native": {"base_url": base_url, "model": model, "auth": auth or ""}}
        if key:
            data["native"]["key"] = key
        self.app.apply_settings(self.ctx, self.conv, data)

    def turn(self, text="hi", images=(), small=None):
        done = threading.Event()
        old = self.conv.set_busy

        def busy(value):
            old(value)
            if not value:
                done.set()
        self.conv.set_busy = busy
        self.conv.send(text, list(images), small)
        self.assertTrue(done.wait(15), "the turn did not end")
        self.conv.set_busy = old

    def kinds(self, kind):
        return [it for it in self.conv.items if it["kind"] == kind]


def data_url(raw, mime="image/png"):
    return "data:%s;base64,%s" % (mime, base64.b64encode(raw).decode())


class OpenAICompatibleTests(Base):
    def setUp(self):
        super().setUp()
        self.server = FakeServer()
        self.server.routes[("GET", "/v1/models")] = (200, "application/json", json.dumps({"object": "list", "data": [
            {"id": "llava-tools", "object": "model"}, {"id": "tiny-text", "object": "model"}]}))

        def show(body, headers):
            caps = {"llava-tools": ["completion", "vision", "tools"], "tiny-text": ["completion"]}.get(body["model"], [])
            return 200, "application/json", json.dumps({"capabilities": caps})
        self.server.routes[("POST", "/api/show")] = show

    def tearDown(self):
        super().tearDown()
        self.server.close()

    def test_ollama_like_endpoint_runs_an_action_with_pictures_both_ways(self):
        self.choose("ollama", self.server.url + "/v1", "llava-tools")
        self.server.chat(tool_call_chunks("model_context", {}))
        self.server.chat(text_chunks("Done, two objects."))
        jpeg = b"\xff\xd8\xff fake small copy"
        self.turn("look", [data_url(PNG)], [data_url(jpeg, "image/jpeg")])
        self.assertEqual([], self.kinds("error"))
        posts = self.server.posts("/v1/chat/completions")
        self.assertEqual(2, len(posts))
        first = posts[0]
        self.assertNotIn("authorization", first["headers"])           # a local service: no key
        self.assertTrue(first["body"]["stream"])
        self.assertEqual("system", first["body"]["messages"][0]["role"])
        user = first["body"]["messages"][1]["content"]
        self.assertEqual("text", user[0]["type"])
        self.assertIn("look", user[0]["text"])
        # the page's smaller copy goes to the model, the original stays for the core
        self.assertEqual(data_url(jpeg, "image/jpeg"), user[1]["image_url"]["url"])
        names = [t["function"]["name"] for t in first["body"]["tools"]]
        self.assertIn("model_context", names)
        self.assertIn("paint_from_image", names)
        self.assertEqual("object", first["body"]["tools"][0]["function"]["parameters"]["type"])
        second = posts[1]["body"]["messages"]
        assistant, tool, pictures = second[2], second[3], second[4]
        self.assertEqual("model_context", assistant["tool_calls"][0]["function"]["name"])
        self.assertEqual("{}", assistant["tool_calls"][0]["function"]["arguments"])
        self.assertEqual(("tool", "call_1"), (tool["role"], tool["tool_call_id"]))
        self.assertEqual("two objects", json.loads(tool["content"])["summary"])
        self.assertNotIn("pictures", json.loads(tool["content"]))
        self.assertEqual("user", pictures["role"])
        self.assertEqual(data_url(PNG), pictures["content"][1]["image_url"]["url"])   # the core's picture, for the model to see
        self.assertEqual([("model_context", {})], self.core_calls)
        self.assertIn("Done, two objects.", "".join(it["text"] for it in self.kinds("agent")))
        # Ollama said what each model can do
        self.assertEqual({"vision": True, "tools": True}, self.app.caps("llava-tools"))
        self.assertEqual({"vision": False, "tools": False}, self.app.caps("tiny-text"))
        state = self.conv.model_state()
        self.assertEqual(("ollama", "llava-tools", True), (state["provider"], state["model"], state["local"]))

    def test_reasoning_effort_only_where_the_model_takes_it(self):
        self.server.routes[("GET", "/v1/models")] = (200, "application/json", json.dumps({"data": [
            {"id": "gpt-oss:20b"}, {"id": "llava-tools"}]}))
        self.choose("ollama", self.server.url + "/v1", "gpt-oss:20b")
        for _ in range(3):
            self.server.chat(text_chunks("ok"))
        self.turn("hi")
        by = {e["id"]: e for e in self.app.model_list}
        self.assertEqual((["low", "medium", "high"], ""), (by["gpt-oss:20b"]["efforts"], by["gpt-oss:20b"]["effort"]))
        self.assertEqual([], by["llava-tools"]["efforts"])
        self.assertNotIn("reasoning_effort", self.server.posts("/v1/chat/completions")[0]["body"])   # the service decides
        self.app.apply_settings(self.ctx, self.conv, {"provider": "ollama", "native": {
            "base_url": self.server.url + "/v1", "model": "gpt-oss:20b", "auth": "", "effort": "high"}})
        self.assertEqual("high", self.conv.model_state()["effort"])
        self.turn("again")
        self.assertEqual("high", self.server.posts("/v1/chat/completions")[1]["body"]["reasoning_effort"])
        # a model not known to take it never gets the field, whatever was saved
        self.app.apply_settings(self.ctx, self.conv, {"provider": "ollama", "native": {
            "base_url": self.server.url + "/v1", "model": "llava-tools", "auth": "", "effort": "high"}})
        self.turn("third")
        self.assertNotIn("reasoning_effort", self.server.posts("/v1/chat/completions")[2]["body"])
        self.assertEqual(("low", "medium", "high"), providers.openai_levels("openai", "gpt-5.2"))
        self.assertEqual((), providers.openai_levels("openai", "gpt-4o"))
        self.assertEqual((), providers.openai_levels("deepseek", "deepseek-reasoner"))

    def test_a_model_without_tools_or_pictures_gets_neither(self):
        self.choose("ollama", self.server.url + "/v1", "tiny-text")
        self.server.chat(text_chunks("Hello there"))
        self.turn("hi")
        body = self.server.posts("/v1/chat/completions")[0]["body"]
        self.assertNotIn("tools", body)
        self.assertEqual(str, type(body["messages"][1]["content"]))       # plain text content for a text model
        self.assertEqual({"vision": False, "tools": False}, self.conv.model_state()["caps"])
        # a picture is refused before anything is sent (the page greys the button out; a pasted one lands here)
        n = len(self.server.requests)
        self.conv.send("paint it like this", [data_url(PNG)])
        self.assertEqual("needs_vision", self.kinds("provider_notice")[-1]["code"])
        self.assertEqual(n, len(self.server.requests))

    def test_the_key_is_kept_apart_and_never_shown_or_logged(self):
        self.server.routes[("GET", "/v1/models")] = (200, "application/json", '{"data": [{"id": "deepseek-flash"}]}')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.choose("deepseek", self.server.url + "/v1", "deepseek-flash", key=SECRET)
            self.assertNotIn(SECRET, json.dumps(self.ctx.storage.saved))     # not in the settings
            self.assertEqual(SECRET, keystore.load(self.tmp.name, "deepseek"))
            with open(os.path.join(self.tmp.name, keystore.FILE), encoding="utf-8") as f:
                stored = f.read()
            if os.name == "nt":
                self.assertNotIn(SECRET, stored)                             # DPAPI, not plain text
            view = self.app.settings_view(self.conv)
            self.assertNotIn(SECRET, json.dumps(view))
            self.assertTrue(next(p for p in view["presets"] if p["id"] == "deepseek")["has_key"])
            # a refused key: the sign-in card of this provider; the server's echo of the key is scrubbed
            self.server.script.put((401, "application/json", json.dumps({"error": {"message": "Authentication Fails, your api key: %s is invalid" % SECRET}})))
            self.turn("hi")
            card = self.kinds("limit")[-1]
            self.assertEqual(("sign_in", "deepseek"), (card["reason"], card["provider"]))
            self.assertNotIn(SECRET, card["text"])
            self.assertIn("***", card["text"])
            self.assertEqual("Bearer " + SECRET, self.server.posts("/v1/chat/completions")[0]["headers"]["authorization"])
            # DeepSeek's chat API takes no pictures: known without asking
            self.assertFalse(self.conv.model_state()["caps"]["vision"])
            # forgetting the key
            self.app.apply_settings(self.ctx, self.conv, {"provider": "deepseek", "native": {
                "base_url": self.server.url + "/v1", "model": "deepseek-flash", "clear_key": True}})
            self.assertEqual("", keystore.load(self.tmp.name, "deepseek"))
            self.turn("hi again")
            self.assertEqual("key_missing", self.kinds("provider_notice")[-1]["code"])
        self.assertNotIn(SECRET, out.getvalue())
        for item in self.conv.items:
            self.assertNotIn(SECRET, json.dumps(item))

    def test_a_kept_key_never_goes_to_another_address(self):
        self.choose("openai_custom", self.server.url + "/v1", "llava-tools", key=SECRET)
        other = FakeServer()
        try:
            other.routes[("GET", "/v1/models")] = (200, "application/json", '{"data": []}')
            popup = main.ChatPopup()
            # the panel: the address changed, no key typed: the list is read without the kept key
            popup.message(self.ctx, {"type": "list_models", "provider": "openai_custom", "base_url": other.url + "/v1"})
            self.assertTrue(wait_for(lambda: [r for r in other.requests if r["path"] == "/v1/models"]))
            self.assertNotIn("authorization", other.requests[-1]["headers"])
            # saved with the new address: the key is not used there (asked again)
            self.choose("openai_custom", other.url + "/v1", "llava-tools")
            self.assertFalse(next(p for p in self.app.settings_view(self.conv)["presets"] if p["id"] == "openai_custom")["has_key"])
            other.chat(text_chunks("hi"))
            self.turn("hi")
            self.assertNotIn("authorization", other.posts("/v1/chat/completions")[-1]["headers"])
        finally:
            other.close()
        # the same host over http is another place; a default port is the same place
        self.assertNotEqual(providers.host_of("https://example.com/v1"), providers.host_of("http://example.com/v1"))
        self.assertEqual(providers.host_of("https://example.com/v1"), providers.host_of("https://EXAMPLE.com:443/x"))
        # a key the server sends back JSON-escaped is scrubbed after decoding too
        e = openai_chat.Endpoint(self.server.url + "/v1", SECRET)
        escaped = "".join("\\u%04x" % ord(ch) for ch in SECRET)
        self.server.routes[("GET", "/v1/escaped")] = (401, "application/json", '{"error": {"message": "bad key %s"}}' % escaped)
        with self.assertRaises(openai_chat.HttpError) as caught:
            e.get_json(self.server.url + "/v1/escaped")
        self.assertNotIn(SECRET, caught.exception.message)
        # addresses with a secret in them are not saved
        for bad in ("https://user:pw@example.com/v1", "https://example.com/v1?key=abc", "https://example.com/v1#x"):
            self.assertEqual("invalid", providers.valid_base_url(bad), bad)

    def test_the_panel_reads_the_list_of_a_provider_not_saved_yet(self):
        popup = main.ChatPopup()
        popup.message(self.ctx, {"type": "list_models", "provider": "openai_custom", "base_url": self.server.url + "/v1", "key": SECRET})
        got = []
        self.assertTrue(wait_for(lambda: got.extend(m for m in self._drain() if m["type"] == "settings_models") or got))
        self.assertEqual("openai_custom", got[0]["provider"])
        self.assertEqual(["llava-tools", "tiny-text"], [m["id"] for m in got[0]["models"]])
        self.assertEqual("Bearer " + SECRET, [r for r in self.server.requests if r["path"] == "/v1/models"][-1]["headers"]["authorization"])
        self.assertEqual("", keystore.load(self.tmp.name, "openai_custom"))   # a typed key is only used, not kept
        popup.message(self.ctx, {"type": "list_models", "provider": "openai", "base_url": "not a url"})
        got = []
        self.assertTrue(wait_for(lambda: got.extend(m for m in self._drain() if m["type"] == "settings_models") or got))
        self.assertEqual("base_url", got[0]["error"])
        # an invalid address is not saved
        self.app.apply_settings(self.ctx, self.conv, {"provider": "openai_custom", "native": {"base_url": "ftp://x"}})
        self.assertTrue(any(m["type"] == "settings_error" for m in self._drain()))
        self.assertEqual("codex", self.app.provider()["id"])

    def test_switching_provider_restarts_every_chat_and_says_so(self):
        other = self.app.conversation("w2")
        other.add("user", text="earlier")
        self.choose("ollama", self.server.url + "/v1", "llava-tools")
        self.assertEqual("provider", self.conv.items[-1]["kind"])
        self.assertEqual("provider_changed", other.items[-1]["code"])
        self.choose("ollama", self.server.url + "/v1", "tiny-text")          # only the model: nothing restarts
        self.assertEqual(1, len([it for it in other.items if it.get("code") == "provider_changed"]))
        self.app.apply_settings(self.ctx, self.conv, {"provider": "codex", "codex_path": "", "local_login": False,
                                                      "model": main.DEFAULT_MODEL})
        self.assertEqual("codex", self.app.provider()["id"])
        self.assertEqual("setup", self.conv.items[-1]["kind"])

    def test_stop_interrupts_the_stream(self):
        self.choose("ollama", self.server.url + "/v1", "llava-tools")
        gate = threading.Event()

        def slow(body, headers):
            gate.wait(5)
            return 200, "text/event-stream", sse(text_chunks("late answer"))
        self.server.script.put(slow)
        done = threading.Event()
        old = self.conv.set_busy

        def busy(value):
            old(value)
            if not value:
                done.set()
        self.conv.set_busy = busy
        self.conv.send("hi", [])
        self.assertTrue(wait_for(lambda: self.server.posts("/v1/chat/completions")))
        self.conv.stop()                                   # the server has not even answered with its headers yet
        self.assertTrue(done.wait(3))                      # the chat is free at once
        gate.set()
        self.assertEqual("stopped", self.kinds("status")[-1]["code"])
        self.assertEqual([], self.kinds("error"))
        time_n = len(self.conv.items)
        self.assertFalse(wait_for(lambda: len(self.conv.items) > time_n, 1))   # the late answer is not shown
        self.assertNotIn("late answer", "".join(it.get("text") or "" for it in self.conv.items))

    def test_an_answer_cut_off_is_an_error_not_an_answer(self):
        self.choose("ollama", self.server.url + "/v1", "llava-tools")
        self.server.script.put((200, "text/event-stream", "".join("data: %s\n\n" % json.dumps(c) for c in text_chunks("half")[:1])))
        self.turn("hi")
        self.assertEqual("network", self.kinds("limit")[-1]["reason"])
        self.server.chat(text_chunks("whole answer"))
        self.turn("again")
        msgs = self.server.posts("/v1/chat/completions")[-1]["body"]["messages"]
        self.assertEqual(["system", "user"], [m["role"] for m in msgs])   # the failed turn is not in the history (sent again)

    def test_a_refused_picture_is_not_sent_again(self):
        self.server.routes[("GET", "/v1/models")] = (200, "application/json", '{"data": [{"id": "mystery"}]}')
        self.choose("openai_custom", self.server.url.replace("127.0.0.1", "localhost") + "/v1", "mystery")
        self.server.script.put((400, "application/json", '{"error": {"message": "this model does not support image input"}}'))
        self.turn("paint", [data_url(PNG)])
        self.assertEqual("no_vision", self.kinds("provider_notice")[-1]["code"])
        self.server.chat(text_chunks("fine"))
        self.turn("just text")
        last = self.server.posts("/v1/chat/completions")[-1]["body"]["messages"]
        self.assertNotIn("image_url", json.dumps(last))
        self.assertEqual(["system", "user"], [m["role"] for m in last])

    def _drain(self):
        out = []
        while True:
            try:
                out.append(self.conv.outbox.get_nowait())
            except queue.Empty:
                return out


# ---------------------------------------------------------------------------------------------------- Claude (stubbed client)

class Block(types.SimpleNamespace):
    pass


class FakeStream:
    def __init__(self, final, text):
        self.final = final
        self.text = text

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def __iter__(self):
        for t in self.text:
            yield types.SimpleNamespace(type="content_block_delta", delta=types.SimpleNamespace(type="text_delta", text=t))

    def get_final_message(self):
        return self.final

    def close(self):
        pass


class FakeAnthropic:
    def __init__(self, answers, models=()):
        self.calls = []
        self.answers = list(answers)
        owner = self
        self.models = types.SimpleNamespace(list=lambda: iter(models))
        self.messages = types.SimpleNamespace(stream=lambda **kw: owner._stream(kw))

    def _stream(self, kw):
        # a snapshot: the plugin appends to the same history list afterwards
        self.calls.append(dict(kw, messages=[dict(m) for m in kw["messages"]]))
        final, text = self.answers.pop(0)
        return FakeStream(final, text)


def model_info(mid, vision=True, effort=True):
    return types.SimpleNamespace(id=mid, display_name=mid.upper(),
                                 capabilities={"image_input": {"supported": vision}, "effort": {"supported": effort}})


class ClaudeTests(Base):
    def use(self, fake, pid="claude", base=providers.OFFICIAL_ANTHROPIC, model="claude-opus-5-5", key=SECRET, auth="api_key"):
        self.app.endpoint_factory = lambda cfg, k: claude.Endpoint(cfg["base_url"], cfg["auth"], k, client=fake)
        self.choose(pid, base, model, key=key, auth=auth)

    def test_requests_follow_the_model_rules_and_share_the_actions(self):
        tool_use = Block(type="tool_use", id="toolu_1", name="model_context", input={})
        fake = FakeAnthropic([
            (types.SimpleNamespace(content=[Block(type="text", text="Let me look."), tool_use], stop_reason="tool_use"), ["Let me look."]),
            (types.SimpleNamespace(content=[Block(type="text", text="Two objects.")], stop_reason="end_turn"), ["Two ", "objects."]),
        ], models=[model_info("claude-opus-5-5"), model_info("claude-haiku-5-5")])
        self.use(fake)
        self.turn("what is open?", [data_url(PNG)])
        self.assertEqual([], self.kinds("error"))
        self.assertEqual(2, len(fake.calls))
        kw = fake.calls[0]
        self.assertEqual("claude-opus-5-5", kw["model"])
        self.assertNotIn("thinking", kw)                                  # Opus 5.5 thinks adaptively on its own
        self.assertEqual({"effort": "medium"}, kw["output_config"])      # set explicitly
        self.assertEqual({"type": "auto", "disable_parallel_tool_use": True}, kw["tool_choice"])   # never forced
        self.assertIn("model_context", [t["name"] for t in kw["tools"]])
        self.assertIn("input_schema", kw["tools"][0])
        self.assertTrue(kw["system"])
        user = kw["messages"][0]["content"]
        self.assertEqual("image", user[0]["type"])
        self.assertEqual(("base64", "image/png"), (user[0]["source"]["type"], user[0]["source"]["media_type"]))
        self.assertEqual("text", user[-1]["type"])
        self.assertNotEqual("assistant", kw["messages"][-1]["role"])     # no prefill
        second = fake.calls[1]["messages"]
        self.assertIs(tool_use, second[1]["content"][1])                 # the assistant's blocks go back unchanged
        result = second[2]["content"][0]
        self.assertEqual(("tool_result", "toolu_1"), (result["type"], result["tool_use_id"]))
        self.assertNotIn("is_error", result)
        self.assertEqual("image", result["content"][1]["type"])          # the core's picture inside the tool result
        self.assertIn("Two objects.", "".join(it["text"] for it in self.kinds("agent")))
        self.assertEqual(("claude-opus-5-5", "medium"), (self.conv.model_state()["model"], self.conv.model_state()["effort"]))

    def test_refusal_and_no_effort_on_another_endpoint(self):
        fake = FakeAnthropic([
            (types.SimpleNamespace(content=[], stop_reason="refusal", stop_details=types.SimpleNamespace(explanation="policy")), []),
            (types.SimpleNamespace(content=[Block(type="text", text="ok")], stop_reason="end_turn"), ["ok"]),
        ])
        self.use(fake, pid="anthropic_custom", base="http://127.0.0.1:9/proxy", model="claude-sonnet-5-5", auth="auth_token")
        self.turn("hi")
        notice = self.kinds("provider_notice")[-1]
        self.assertEqual(("refusal", "policy"), (notice["code"], notice["text"]))
        kw = fake.calls[0]
        self.assertNotIn("output_config", kw)            # an unknown endpoint gets only the common fields
        self.assertNotIn("tool_choice", kw)
        self.assertNotIn("cache_control", kw)
        self.assertEqual(claude.MAX_TOKENS_OTHER, kw["max_tokens"])
        self.turn("again")
        roles = [m["role"] for m in fake.calls[1]["messages"]]
        self.assertEqual(["user"], roles)                # the refused turn was not kept
        self.assertEqual({"vision": True, "tools": True}, self.app.caps("claude-sonnet-5-5"))

    def test_the_chosen_effort_per_model_goes_into_output_config(self):
        done = lambda: (types.SimpleNamespace(content=[Block(type="text", text="ok")], stop_reason="end_turn"), ["ok"])
        sonnet = types.SimpleNamespace(id="claude-sonnet-4-6", display_name="Sonnet 4.6", capabilities={
            "image_input": {"supported": True},
            "effort": {"supported": True, "low": {"supported": True}, "medium": {"supported": True},
                       "high": {"supported": True}, "xhigh": {"supported": False}, "max": {"supported": True}}})
        fake = FakeAnthropic([done() for _ in range(4)], models=[model_info("claude-opus-5-5"), sonnet])
        self.use(fake)
        self.turn("hi")                                                    # the first turn reads the list
        by = {e["id"]: e for e in self.app.model_list}
        self.assertEqual((["low", "medium", "high", "xhigh", "max"], "medium"),
                         (by["claude-opus-5-5"]["efforts"], by["claude-opus-5-5"]["effort"]))     # Opus 5.5's own default
        self.assertEqual((["low", "medium", "high", "max"], "high"),
                         (by["claude-sonnet-4-6"]["efforts"], by["claude-sonnet-4-6"]["effort"]))  # from capabilities.effort
        self.assertEqual({"effort": "medium"}, fake.calls[0]["output_config"])
        data = {"provider": "claude", "native": {"base_url": providers.OFFICIAL_ANTHROPIC, "model": "claude-opus-5-5",
                                                 "auth": "api_key", "effort": "max"}}
        self.app.apply_settings(self.ctx, self.conv, data)
        self.assertEqual("max", self.conv.model_state()["effort"])
        self.turn("again")
        self.assertEqual({"effort": "max"}, fake.calls[1]["output_config"])
        self.assertEqual(3, len(fake.calls[1]["messages"]))                           # the same conversation went on
        # Sonnet 4.6 takes no xhigh: a remembered xhigh falls back to its default
        data["native"].update(model="claude-sonnet-4-6", effort="xhigh")
        self.app.apply_settings(self.ctx, self.conv, data)
        self.turn("third")
        self.assertEqual({"effort": "high"}, fake.calls[2]["output_config"])
        self.assertEqual({"claude|claude-opus-5-5": "max", "claude|claude-sonnet-4-6": "xhigh"},
                         self.ctx.storage.saved["settings"]["efforts"])

    def test_console_sign_in_needs_no_key(self):
        fake = FakeAnthropic([(types.SimpleNamespace(content=[Block(type="text", text="hi")], stop_reason="end_turn"), ["hi"])])
        self.use(fake, key=None, auth="console")
        self.turn("hi")
        self.assertEqual([], self.kinds("provider_notice"))
        self.assertEqual(1, len(fake.calls))
        # an API key sign-in without a key is told before anything is sent
        self.choose("claude", providers.OFFICIAL_ANTHROPIC, "claude-opus-5-5", auth="api_key")
        self.turn("hi")
        self.assertEqual("key_missing", self.kinds("provider_notice")[-1]["code"])


@unittest.skipIf(claude.sdk() is None, "the anthropic package is not importable (set AI_TEST_SITE)")
class AnthropicSdkTests(Base):
    """The real SDK against a fake Anthropic-format server (base URL of a local proxy, bearer token)."""

    def setUp(self):
        super().setUp()
        self.server = FakeServer()
        self.server.routes[("GET", "/v1/models")] = (200, "application/json", json.dumps({
            "data": [{"type": "model", "id": "claude-proxy", "display_name": "Proxy", "created_at": "2026-01-01T00:00:00Z"}],
            "has_more": False, "first_id": "claude-proxy", "last_id": "claude-proxy"}))

    def tearDown(self):
        super().tearDown()
        self.server.close()

    @staticmethod
    def events(blocks, stop):
        out = [("message_start", {"type": "message_start", "message": {"id": "msg_1", "type": "message", "role": "assistant",
                "model": "claude-proxy", "content": [], "stop_reason": None, "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 1}}})]
        for i, b in enumerate(blocks):
            if b["type"] == "text":
                out.append(("content_block_start", {"type": "content_block_start", "index": i, "content_block": {"type": "text", "text": ""}}))
                out.append(("content_block_delta", {"type": "content_block_delta", "index": i, "delta": {"type": "text_delta", "text": b["text"]}}))
            else:
                out.append(("content_block_start", {"type": "content_block_start", "index": i, "content_block": {
                    "type": "tool_use", "id": b["id"], "name": b["name"], "input": {}}}))
                out.append(("content_block_delta", {"type": "content_block_delta", "index": i, "delta": {
                    "type": "input_json_delta", "partial_json": json.dumps(b["input"])}}))
            out.append(("content_block_stop", {"type": "content_block_stop", "index": i}))
        out.append(("message_delta", {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 5}}))
        out.append(("message_stop", {"type": "message_stop"}))
        return 200, "text/event-stream", "".join("event: %s\ndata: %s\n\n" % (e, json.dumps(d)) for e, d in out)

    def test_custom_base_url_with_bearer_token(self):
        self.server.script.put(self.events([{"type": "text", "text": "Checking."},
                                            {"type": "tool_use", "id": "toolu_9", "name": "model_context", "input": {}}], "tool_use"))
        self.server.script.put(self.events([{"type": "text", "text": "Two objects."}], "end_turn"))
        self.choose("anthropic_custom", self.server.url, "", key=SECRET, auth="auth_token")
        self.turn("what is open?")
        self.assertEqual([], self.kinds("error"))
        posts = self.server.posts("/v1/messages")
        self.assertEqual(2, len(posts))
        h = posts[0]["headers"]
        self.assertEqual("Bearer " + SECRET, h.get("authorization"))
        self.assertNotIn("x-api-key", h)
        self.assertEqual("claude-proxy", posts[0]["body"]["model"])      # no model chosen: the endpoint's list decided
        self.assertTrue(posts[0]["body"]["stream"])
        result = posts[1]["body"]["messages"][2]["content"][0]
        self.assertEqual(("tool_result", "toolu_9"), (result["type"], result["tool_use_id"]))
        self.assertEqual("image", result["content"][1]["type"])
        self.assertEqual("tool_use", posts[1]["body"]["messages"][1]["content"][1]["type"])
        self.assertIn("Two objects.", "".join(it["text"] for it in self.kinds("agent")))

    def test_api_key_header_and_a_refused_key(self):
        self.server.script.put((401, "application/json", json.dumps({"type": "error", "error": {"type": "authentication_error", "message": "invalid x-api-key"}})))
        self.choose("anthropic_custom", self.server.url, "claude-proxy", key=SECRET, auth="api_key")
        self.turn("hi")
        self.assertEqual(SECRET, self.server.posts("/v1/messages")[0]["headers"].get("x-api-key"))   # also for proxies that read only it
        card = self.kinds("limit")[-1]
        self.assertEqual(("sign_in", "anthropic_custom"), (card["reason"], card["provider"]))


# ---------------------------------------------------------------------------------------------------- units

class UnitTests(unittest.TestCase):
    def test_keystore_roundtrip_and_scrub(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual("", keystore.load(d, "x"))
            keystore.save(d, "x", SECRET, "api.example.com")
            self.assertEqual(SECRET, keystore.load(d, "x"))
            self.assertEqual(SECRET, keystore.load(d, "x", "api.example.com"))
            self.assertEqual("", keystore.load(d, "x", "evil.example.com"))
            self.assertTrue(keystore.has(d, "x"))
            keystore.save(d, "x", "")
            self.assertFalse(keystore.has(d, "x"))
        self.assertEqual("key *** bad", keystore.scrub("key %s bad" % SECRET, SECRET))

    def test_presets_and_guesses(self):
        self.assertEqual("codex", providers.resolve({})["id"])
        r = providers.resolve({"provider": "qwen", "providers": {"qwen": {"model": "qwen3-vl-plus"}}})
        self.assertEqual(("openai", "https://dashscope.aliyuncs.com/compatible-mode/v1"), (r["kind"], r["base_url"]))
        self.assertTrue(providers.resolve({"provider": "ollama"})["local"])
        self.assertEqual("api_key", providers.resolve({"provider": "claude"})["auth"])
        self.assertEqual("claude-opus-5-5", providers.resolve({"provider": "claude"})["model"])
        self.assertEqual("", providers.valid_base_url("http://localhost:11434/v1"))
        self.assertEqual("invalid", providers.valid_base_url("localhost:11434"))
        self.assertEqual({"vision": False, "tools": True}, providers.guess("deepseek", "deepseek-flash"))
        self.assertTrue(providers.guess("deepseek_anthropic", "deepseek-flash")["vision"])
        self.assertFalse(providers.guess("deepseek_anthropic", "deepseek-v4-pro")["vision"])
        self.assertTrue(providers.guess("qwen", "qwen3-vl-plus")["vision"])
        self.assertIsNone(providers.guess("qwen", "qwen-plus")["vision"])
        self.assertTrue(providers.guess("openai", "gpt-5.2")["vision"])
        self.assertIsNone(providers.guess("openai_custom", "my-model")["vision"])

    def test_error_names(self):
        self.assertEqual("unauthorized", openai_chat.error_code(401, ""))
        self.assertEqual("apiKeySpendLimitExceeded", openai_chat.error_code(402, "Insufficient Balance"))
        self.assertEqual("apiKeySpendLimitExceeded", openai_chat.error_code(429, "You exceeded your current quota"))
        self.assertEqual("rateLimitExceeded", openai_chat.error_code(429, "slow down"))
        self.assertEqual("modelNotFound", openai_chat.error_code(404, "The model `x` does not exist"))
        self.assertEqual("contextWindowExceeded", openai_chat.error_code(400, "maximum context length is 8192 tokens"))
        self.assertEqual("serverOverloaded", openai_chat.error_code(503, ""))
        self.assertEqual("httpConnectionFailed", openai_chat.error_code(0, ""))

    def test_the_page_has_every_text(self):
        page = open(os.path.join(HERE, "ui", "chat.html"), encoding="utf-8").read()
        keys = {k for k in re.findall(r"\bt\('([a-z_]+)'", page) if not k.endswith("_")}
        keys |= {"prov_" + p for p in providers.ORDER} | {"grp_" + k for k in ("codex", "openai", "anthropic")}
        keys |= {"auth_" + k for k in providers.AUTH_KINDS}
        keys |= {"privacy_" + p for p in providers.ORDER if not p.endswith("_custom")} | {"privacy_custom"}
        keys |= {"plimit_%s_title" % r for r in ("usage", "rate", "budget", "model", "busy", "sign_in", "network", "context")}
        keys |= {"plimit_do_%s" % r for r in ("usage", "rate", "budget", "model", "busy", "sign_in", "network", "context")}
        codes = set(re.findall(r'Notice\("([a-z_]+)"', open(os.path.join(HERE, "aia", "native.py"), encoding="utf-8").read()))
        codes |= {"key_missing", "base_url", "needs_vision"}
        keys |= {"pn_" + c for c in codes} | {"pn_%s_do" % c for c in codes}
        keys |= {"nmodel_error_" + e for e in ("failed", "base_url", "key_missing")}
        keys |= {"base_url_hint_" + k for k in ("openai", "anthropic")} | {"base_url_placeholder_" + k for k in ("openai", "anthropic")}
        keys |= {"provider_changed"}
        for lang in ("en", "zh_CN", "zh_TW"):
            texts = json.load(open(os.path.join(HERE, "i18n", lang + ".json"), encoding="utf-8"))
            missing = sorted(k for k in keys if k not in texts)
            self.assertEqual([], missing, lang)
        self.assertNotIn("Claude.ai account", json.dumps(json.load(open(os.path.join(HERE, "i18n", "en.json"), encoding="utf-8"))))


if __name__ == "__main__":
    unittest.main()
