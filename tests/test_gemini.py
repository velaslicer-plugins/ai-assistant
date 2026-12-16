"""Google Gemini through its OpenAI compatibility (D-PLG-006 32) against a fake server that answers the way the Gemini API's
compatibility layer does: model ids with "models/", non-chat models in the list, a whole tool call in one chunk with its
thought signature in extra_content (and no index), errors as a list. No real service is called
(run: python plugins-src/ai-assistant/tests/test_gemini.py).
"""

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_providers import PNG, SECRET, Base, FakeServer, data_url, sse, text_chunks  # noqa: E402
from ai_assistant.aia import openai_chat, providers  # noqa: E402

MODELS = ["models/gemini-3.8-flash", "models/gemini-4-hydrogen", "models/gemini-3-pro-preview", "models/gemma-3-27b-it",
          "models/gemini-embedding-001", "models/imagen-4.0-generate-001", "models/gemini-3.8-flash-tts",
          "models/gemini-3.1-flash-lite-image", "models/gemini-3.8-live", "models/veo-3.0-generate-001"]


def gemini_call(name, args, call_id, signature):
    """Gemini's compatibility layer: the whole call in one chunk, no index, the signature in extra_content."""
    return [{"choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [
                {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)},
                 "extra_content": {"google": {"thought_signature": signature}}}]}}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}]


class GeminiTests(Base):
    def setUp(self):
        super().setUp()
        self.server = FakeServer()
        self.server.routes[("GET", "/v1/models")] = (200, "application/json", json.dumps(
            {"object": "list", "data": [{"id": m, "object": "model", "owned_by": "google"} for m in MODELS]}))

    def tearDown(self):
        super().tearDown()
        self.server.close()

    def test_preset(self):
        r = providers.resolve({"provider": "gemini"})
        self.assertEqual(("openai", "https://generativelanguage.googleapis.com/v1beta/openai", "required", "gemini-3.8-flash", False),
                         (r["kind"], r["base_url"], r["key_kind"], r["model"], r["local"]))
        self.assertEqual("gemini", providers.ORDER[providers.ORDER.index("openai") + 1])

    def test_model_list_capabilities_and_efforts(self):
        self.choose("gemini", self.server.url + "/v1", "gemini-3.8-flash", key=SECRET)
        self.server.chat(text_chunks("hello"))
        self.turn("hi")
        by = {e["id"]: e for e in self.app.model_list}
        # chat models only, without the "models/" prefix
        self.assertEqual(["gemini-3-pro-preview", "gemini-3.8-flash", "gemini-4-hydrogen", "gemma-3-27b-it"], sorted(by))
        self.assertEqual((True, True), (by["gemini-3.8-flash"]["vision"], by["gemini-3.8-flash"]["tools"]))
        self.assertEqual((True, None), (by["gemma-3-27b-it"]["vision"], by["gemma-3-27b-it"]["tools"]))
        self.assertEqual(["low", "medium", "high"], by["gemini-3.8-flash"]["efforts"])
        self.assertEqual(["low", "medium", "high", "xhigh"], by["gemini-4-hydrogen"]["efforts"])
        self.assertEqual(["low", "high"], by["gemini-3-pro-preview"]["efforts"])
        self.assertEqual([], by["gemma-3-27b-it"]["efforts"])
        first = self.server.posts("/v1/chat/completions")[0]
        self.assertEqual("Bearer " + SECRET, first["headers"]["authorization"])
        self.assertEqual("gemini-3.8-flash", first["body"]["model"])
        self.assertNotIn("reasoning_effort", first["body"])                 # not chosen: the model's own default
        self.assertNotIn(SECRET, json.dumps(self.app.settings))

    def test_tool_call_signature_goes_back_and_pictures_both_ways(self):
        self.choose("gemini", self.server.url + "/v1", "gemini-3.8-flash", key=SECRET)
        self.server.chat(gemini_call("model_context", {}, "function-call-1", "SIG_A"))
        self.server.chat(gemini_call("model_context", {}, "function-call-2", "SIG_B"))
        self.server.chat(text_chunks("Two objects."))
        self.turn("look", [data_url(PNG)])
        self.assertEqual([], self.kinds("error"))
        posts = self.server.posts("/v1/chat/completions")
        self.assertEqual(3, len(posts))
        user = posts[0]["body"]["messages"][1]["content"]
        self.assertEqual(data_url(PNG), user[1]["image_url"]["url"])          # the attached picture as a data URL
        third = posts[2]["body"]["messages"]
        calls = [m for m in third if m["role"] == "assistant" and m.get("tool_calls")]
        self.assertEqual([{"google": {"thought_signature": "SIG_A"}}, {"google": {"thought_signature": "SIG_B"}}],
                         [m["tool_calls"][0]["extra_content"] for m in calls])   # every step's signature, as it came
        tools = [m for m in third if m["role"] == "tool"]
        self.assertEqual([("function-call-1", "model_context"), ("function-call-2", "model_context")],
                         [(m["tool_call_id"], m["name"]) for m in tools])
        pictures = [m for m in third if m["role"] == "user" and isinstance(m["content"], list)
                    and m["content"][0]["text"] == "The pictures the action returned:"]
        self.assertEqual(data_url(PNG), pictures[0]["content"][1]["image_url"]["url"])   # the core's picture
        self.assertEqual(2, len(self.core_calls))
        self.assertIn("Two objects.", "".join(it["text"] for it in self.kinds("agent")))

    def test_chosen_effort_only_where_the_model_takes_it(self):
        self.choose("gemini", self.server.url + "/v1", "gemini-4-hydrogen", key=SECRET)
        for _ in range(2):
            self.server.chat(text_chunks("ok"))
        self.turn("hi")
        self.app.apply_settings(self.ctx, self.conv, {"provider": "gemini", "native": {
            "base_url": self.server.url + "/v1", "model": "gemini-4-hydrogen", "auth": "", "effort": "xhigh"}})
        self.turn("again")
        self.assertEqual("xhigh", self.server.posts("/v1/chat/completions")[1]["body"]["reasoning_effort"])
        self.assertEqual((), providers.openai_levels("gemini", "gemma-3-27b-it"))
        self.assertNotIn("xhigh", providers.openai_levels("gemini", "gemini-3.8-flash"))
        self.assertEqual(("low", "high"), providers.openai_levels("openai_custom", "gemini-3-pro-preview",
                                                                  "https://generativelanguage.googleapis.com/v1beta/openai"))

    def test_gemini_is_known_by_preset_or_address(self):
        self.assertFalse(providers.is_gemini("openai", "https://api.openai.com/v1"))
        self.assertTrue(providers.is_gemini("openai_custom", "https://generativelanguage.googleapis.com/v1beta/openai"))


class GeminiErrorTests(unittest.TestCase):
    def test_wrong_key_is_a_sign_in_card_and_list_bodies_are_read(self):
        body = json.dumps([{"error": {"code": 400, "message": "API key not valid. Please pass a valid API key.",
                                      "status": "INVALID_ARGUMENT"}}])
        self.assertEqual("unauthorized", openai_chat.error_code(400, body))
        self.assertEqual("API key not valid. Please pass a valid API key.", openai_chat._message_of(body))

    def test_an_error_in_the_stream_is_reported(self):
        server = FakeServer()
        try:
            err = [{"error": {"code": 429, "message": "Resource has been exhausted (e.g. check quota).", "status": "RESOURCE_EXHAUSTED"}}]
            server.script.put((200, "text/event-stream", sse([err])))
            ep = openai_chat.Endpoint(server.url + "/v1", SECRET)
            with self.assertRaises(openai_chat.HttpError) as cm:
                ep.chat({"model": "gemini-3.8-flash", "messages": []}, lambda t: None, lambda t: None)
            self.assertIn("exhausted", cm.exception.message)
        finally:
            server.close()


if __name__ == "__main__":
    unittest.main()
