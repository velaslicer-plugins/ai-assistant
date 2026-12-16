"""Owner 12-15 fixes (D-PLG-006 31): a core older than the shell, assembling on the whole project, long tool answers
folded on the card, the page's fonts, and assembling what the project has when the picture shows more
(run: python plugins-src/ai-assistant/tests/test_batch_1215.py)."""

import json
import os
import re
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_assemble import PLAN  # noqa: E402
from test_flow import FakeApp, FakeClient, wait_for  # noqa: E402
from test_stream import _load_main  # noqa: E402

main = _load_main()
actions = main.actions
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OLD_TOOLS = ["paint_from_image", "context", "undo", "resize", "stretch_section", "resize_keep_walls", "place", "tune_params",
             "find_regions", "paint_regions", "set_filament_colours", "suggest_palettes", "refine_regions", "locate_regions"]


def page():
    with open(os.path.join(HERE, "ui", "chat.html"), encoding="utf-8") as f:
        return f.read()


class StubCore(actions.Core):
    """actions.Core without a process: hello and tools/call answered from a script (the 0.4.14 core: no assembly tools)."""

    def __init__(self, hello, answers=None):
        self._log = lambda text: None
        self.on_progress = None
        self.hello_answer = hello
        self.answers = answers or {}
        self.sent = []

    def call(self, method, params, timeout=900):
        self.sent.append((method, params.get("name")))
        if method == "hello":
            return self.hello_answer
        return self.answers.get(params.get("name"), {"ok": False, "error": {"code": "core_error", "message": "unknown tool %s" % params.get("name")}})


class OutdatedCoreTests(unittest.TestCase):
    def test_a_core_without_the_tool_gets_a_plain_answer_not_a_call(self):
        core = StubCore({"version": "0.1.0", "protocol": 1, "tools": OLD_TOOLS})
        result = core.tool("find_parts", {}, "d", "s", "w")
        self.assertEqual([("hello", None)], core.sent)            # tools/call never sent
        self.assertEqual("core_outdated", result["ai"]["error"]["code"])
        self.assertIn("find_parts", result["ai"]["error"]["message"])
        self.assertIn("go on", result["ai"]["error"]["message"])     # the model goes on with what it can do
        self.assertTrue(result["ui"]["core_outdated"])
        # a tool the core has goes through; hello is asked once
        core.answers["context"] = {"ai": {"ok": True}, "ui": {"ok": True}}
        self.assertTrue(core.tool("model_context", {}, "d", "s", "w")["ai"]["ok"])
        self.assertEqual(1, [m for m, _ in core.sent].count("hello"))

    def test_an_unknown_tool_error_is_turned_into_the_plain_answer(self):
        core = StubCore({"ok": False, "error": {"code": "core_error", "message": "unknown method hello"}})
        result = core.tool("assemble_parts", {"plan": PLAN}, "d", "s", "w")
        self.assertIn(("tools/call", "assemble_parts"), core.sent)   # no tool list known: asked, then mapped
        self.assertEqual("core_outdated", result["ai"]["error"]["code"])

    def test_the_card_says_to_reinstall_the_plugin(self):
        with tempfile.TemporaryDirectory() as tmp:
            conv = main.Conversation(FakeApp(tmp), "w")
            client = FakeClient()
            conv.client = client
            conv.run_core = lambda action, args, card_id: actions.outdated(action)
            conv._tool_call_inner(1, {"tool": "find_parts", "arguments": {}})
            card = [it for it in conv.items if it["kind"] == "action"][-1]
            self.assertEqual(("failed", "core_outdated", ""), (card["status"], card["hint"], card["summary"]))
            self.assertEqual("core_outdated", client.answers[1]["error"]["code"])
        for lang in ("en", "zh_CN", "zh_TW"):
            with open(os.path.join(HERE, "i18n", lang + ".json"), encoding="utf-8") as f:
                self.assertIn("core_outdated", json.load(f))

    def test_the_build_checks_the_same_tools(self):
        with open(os.path.join(HERE, "required-tools.json"), encoding="utf-8") as f:
            self.assertEqual(actions.REQUIRED_CORE_TOOLS, json.load(f)["tools"])
        for tool in ("find_parts", "assemble_parts", "remove_parts"):
            self.assertIn(tool, actions.REQUIRED_CORE_TOOLS)
        with open(os.path.join(HERE, "build-package.ps1"), encoding="utf-8") as f:
            script = f.read()
        self.assertIn("required-tools.json", script)
        self.assertIn("Get-CoreInfo $CoreDir 'slicer-ai.exe' $true", script)        # the Windows core is asked
        self.assertIn("Get-CoreInfo $MacCoreDir 'slicer-ai' $false", script)        # the Mac core's hello answer is read


class AssemblingScopeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conv = main.Conversation(FakeApp(self.tmp.name), "w")
        self.conv.client = FakeClient()
        self.conv.app.lang = "en"
        self.conv.scene = {"objects": [{"index": i, "name": "P%d" % i, "plate": i % 6} for i in range(52)], "selected": [3]}
        self.calls = []

        def run_core(action, args, card_id):
            self.calls.append((action, dict(args)))
            return {"ai": {"ok": True, "summary": "ok", "data": {"objects": self.conv.scene["objects"]}},
                    "ui": {"ok": True, "stage": "done", "summary": "Models: " + ", ".join('%d "P%d" 30.0x30.0x45.7mm' % (i, i) for i in range(52))}}
        self.conv.run_core = run_core

    def tearDown(self):
        self.tmp.cleanup()

    def test_assembling_ignores_the_selected_model(self):
        self.assertIn("object 3", self.conv.current_line())
        self.conv._tool_call_inner(1, {"tool": "find_parts", "arguments": {}})
        self.assertNotIn("object", self.calls[0][1])                       # never narrowed to the selection
        line = self.conv.current_line()
        self.assertIn("whole project", line)
        self.assertIn("52", line)
        self.conv._tool_call_inner(2, {"tool": "model_context", "arguments": {}})
        self.assertIn("object 3", self.conv.current_line())                  # another action: the selection counts again
        text = page()
        self.assertIn("if (assembling())", text)
        self.assertIn("ASSEMBLY = ['find_parts', 'assemble_parts', 'remove_parts']", text)
        self.assertEqual(("find_parts", "assemble_parts", "remove_parts"), actions.ASSEMBLY)
        for words in ("never ask the user to pick a plate or a model", "不要让用户选盘或选模型"):
            self.assertIn(words, actions.INSTRUCTIONS_EN + actions.INSTRUCTIONS_ZH)

    def test_the_context_card_shows_one_line_and_keeps_the_details(self):
        self.conv._tool_call_inner(1, {"tool": "model_context", "arguments": {}})
        card = [it for it in self.conv.items if it["kind"] == "action"][-1]
        self.assertEqual({"key": "brief_context", "n": 52, "p": 6}, card["brief"])
        self.assertTrue(card["summary"].startswith("Models: "))            # still there, behind "Show details"
        text = page()
        self.assertIn("if (it.summary) summaryOf(e, it);", text)
        self.assertIn("full.hidden = !it.open;", text)                     # folded by default
        for lang in ("en", "zh_CN", "zh_TW"):
            with open(os.path.join(HERE, "i18n", lang + ".json"), encoding="utf-8") as f:
                texts = json.load(f)
            for key in ("brief_context", "brief_context_one", "show_details", "hide_details", "models_whole_project",
                        "models_whole_project_title"):
                self.assertIn(key, texts, (lang, key))


class PageTests(unittest.TestCase):
    def test_latin_fonts_come_before_the_cjk_ones(self):
        m = re.search(r"body \{ font: 14px/1\.5 ([^;]+);", page())
        fonts = [f.strip().strip('"') for f in m.group(1).split(",")]
        latin = fonts.index("Segoe UI")
        for cjk in ("Microsoft YaHei UI", "PingFang SC", "Noto Sans SC"):
            self.assertLess(latin, fonts.index(cjk), cjk)                  # ’ “ ” from a Latin font: no gap after them


class MissingThingsTests(unittest.TestCase):
    def test_the_model_assembles_what_there_is_and_says_what_is_missing(self):
        for words in ("still assemble the parts the project has", "照样把工程里有的零件拼起来"):
            self.assertIn(words, actions.INSTRUCTIONS_EN + actions.INSTRUCTIONS_ZH)


if __name__ == "__main__":
    unittest.main()
