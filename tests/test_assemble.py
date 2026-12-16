"""Assembling parts from several plates after a picture (D-PLG-006 29), with a fake core and a fake Codex client:
find_parts is read only and hands its pictures to the model, assemble_parts goes through the preview card, and after the
assembly is written the plugin itself asks "delete or keep" for the parts it did not use (delete first)
(run: python plugins-src/ai-assistant/tests/test_assemble.py)."""

import json
import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_flow import FakeApp, FakeClient, wait_for  # noqa: E402
from test_stream import _load_main  # noqa: E402

main = _load_main()
actions = main.actions
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

PLAN = {"groups": [{"name": "tank", "kind": "stack", "parts": [{"object": 41, "up": "-z"}, {"object": 42}]},
                   {"name": "booster", "kind": "stack", "parts": [{"object": 40}, {"object": 25, "point_to": "tank"}],
                    "beside": "tank", "angle": 30, "gap": 1.0}]}
UNUSED = [{"object": 3, "id": 103, "name": "SHUTTLE.obj_A"}, {"object": 4, "id": 104, "name": "LINK TOWER.obj"}]


class AssembleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conv = main.Conversation(FakeApp(self.tmp.name), "w")
        self.conv.client = FakeClient()
        self.calls = []
        self.picture = os.path.join(self.tmp.name, "parts-1.png")
        with open(self.picture, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\n")
        self.conv.folder = self.tmp.name
        pic = self.picture

        def run_core(action, args, card_id):
            self.calls.append((action, dict(args)))
            if action == "find_parts":
                return {"ai": {"ok": True, "summary": "找到 52 个零件", "objects": [], "pictures": [pic]},
                        "ui": {"ok": True, "stage": "done", "summary": "找到 52 个零件", "images": [{"path": pic, "label": "parts"}]}}
            if action == "assemble_parts" and args.get("mode") == "preview":
                return {"ai": {"ok": True, "stage": "preview", "summary": "预览"},
                        "ui": {"ok": True, "stage": "preview", "summary": "预览", "preview_id": "a1", "images": [{"path": pic, "label": "assembly"}],
                               "lines": ["#41 TANK5B.obj：起点（把握大）"]}}
            if action in ("apply_preview", "assemble_parts"):
                return {"ai": {"ok": True, "stage": "done", "summary": "已拼好", "step": "a1"},
                        "ui": {"ok": True, "stage": "done", "summary": "已拼好", "step": "a1", "undoable": True, "unused": UNUSED}}
            if action == "remove_parts":
                return {"ai": {"ok": True, "stage": "done", "summary": "已删除 2 个", "step": "a2"},
                        "ui": {"ok": True, "stage": "done", "summary": "已删除 2 个", "step": "a2", "undoable": True}}
            return {"ai": {"ok": True, "summary": "ok"}, "ui": {"ok": True, "summary": "ok", "stage": "done"}}
        self.conv.run_core = run_core

    def tearDown(self):
        self.tmp.cleanup()

    def cards(self, tool=None):
        return [it for it in self.conv.items if it["kind"] == "action" and (tool is None or it.get("tool") == tool)]

    def call(self, rid, tool, args):
        th = threading.Thread(target=self.conv._tool_call_inner, args=(rid, {"tool": tool, "arguments": args}), daemon=True)
        th.start()
        return th

    def test_find_parts_is_read_only_and_gives_the_pictures(self):
        th = self.call(1, "find_parts", {})
        th.join(5)
        self.assertEqual("find_parts", self.calls[0][0])
        self.assertEqual("done", self.cards("find_parts")[0]["status"])
        self.assertFalse(actions.needs_confirmation("find_parts"))
        result = actions.tool_result({"ok": True, "pictures": [self.picture]})
        self.assertEqual("inputImage", result["contentItems"][1]["type"])

    def test_preview_apply_then_the_card_asks_about_the_left_over_parts(self):
        self.conv.app.overrides["auto_mode"] = "preview"
        th = self.call(1, "assemble_parts", {"plan": PLAN})
        self.assertTrue(wait_for(lambda: self.cards("assemble_parts") and self.cards("assemble_parts")[0]["id"] in self.conv.cards))
        self.conv.decide(self.cards("assemble_parts")[0]["id"], "preview")
        th.join(5)
        card = self.cards("assemble_parts")[0]
        self.assertEqual("preview", card["status"])
        self.assertEqual("a1", card["preview_id"])
        self.assertEqual("preview", self.conv.client.answers[1]["stage"])
        self.conv.review(card["id"], "apply")
        self.assertTrue(wait_for(lambda: self.cards("remove_parts")))
        rm = self.cards("remove_parts")[0]
        self.assertEqual("removing", rm["status"])
        self.assertEqual(["#3 SHUTTLE.obj_A", "#4 LINK TOWER.obj"], rm["args"]["objects"])
        self.assertTrue(wait_for(lambda: rm["id"] in self.conv.cards))
        self.conv.decide(rm["id"], "delete")
        self.assertTrue(wait_for(lambda: self.cards("remove_parts")[0]["status"] == "done"))
        self.assertIn(("remove_parts", {"ids": [103, 104]}), self.calls)   # by id: the list may change before the answer
        self.assertTrue(self.cards("remove_parts")[0]["undoable"])
        note = self.conv._take_notes()
        self.assertIn("已删除", note)

    def test_keep_runs_nothing(self):
        self.conv.app.overrides["auto_mode"] = "direct"
        th = self.call(1, "assemble_parts", {"plan": PLAN})
        self.assertTrue(wait_for(lambda: self.cards("assemble_parts") and self.cards("assemble_parts")[0]["id"] in self.conv.cards))
        self.conv.decide(self.cards("assemble_parts")[0]["id"], "direct")
        th.join(5)
        answer = self.conv.client.answers[1]
        self.assertEqual("done", answer["stage"])
        self.assertIn("Do not ask", answer["next"])
        self.assertTrue(wait_for(lambda: self.cards("remove_parts") and self.cards("remove_parts")[0]["id"] in self.conv.cards))
        self.conv.decide(self.cards("remove_parts")[0]["id"], "keep")
        self.assertTrue(wait_for(lambda: self.cards("remove_parts")[0]["status"] == "done"))
        self.assertTrue(self.cards("remove_parts")[0]["kept"])
        self.assertNotIn("remove_parts", [c[0] for c in self.calls])
        self.assertTrue(wait_for(lambda: self.conv.badge in ("none", "busy")))
        self.assertIn("保留", self.conv._take_notes())

    def test_the_model_can_ask_to_remove_later(self):
        th = self.call(1, "remove_parts", {})
        self.assertTrue(wait_for(lambda: self.cards("remove_parts") and self.cards("remove_parts")[0]["id"] in self.conv.cards))
        self.assertEqual("removing", self.cards("remove_parts")[0]["status"])
        self.conv.decide(self.cards("remove_parts")[0]["id"], "keep")
        th.join(5)
        self.assertTrue(self.conv.client.answers[1]["kept"])
        th = self.call(2, "remove_parts", {"objects": [7]})
        self.assertTrue(wait_for(lambda: len(self.cards("remove_parts")) == 2 and self.cards("remove_parts")[1]["id"] in self.conv.cards))
        self.conv.decide(self.cards("remove_parts")[1]["id"], "delete")
        th.join(5)
        self.assertEqual("remove_parts", self.calls[-1][0])
        self.assertEqual({"objects": [7]}, self.calls[-1][1])

    def test_arguments(self):
        clean, why = actions.check("assemble_parts", {"plan": PLAN})
        self.assertIsNone(why)
        _, why = actions.check("assemble_parts", {"plan": {"groups": [{"name": "x", "parts": [{"object": 1, "up": "sideways"}]}]}})
        self.assertIn("up", why)
        _, why = actions.check("assemble_parts", {"plan": {"groups": []}})
        self.assertTrue(why)
        _, why = actions.check("find_parts", {"image": "C:/somewhere/else.png"}, self.tmp.name)
        self.assertIn("image", why)
        clean, why = actions.check("find_parts", {"image": self.picture}, self.tmp.name)
        self.assertIsNone(why)
        shown = actions.shown_args({"plan": PLAN})
        self.assertEqual("tank (stack): #41, #42", shown["plan"][0])
        self.assertIn("booster", shown["plan"][1])
        self.assertEqual("remove", actions.flow("remove_parts"))
        self.assertEqual("preview", actions.flow("assemble_parts"))
        _, why = actions.check("undo_step", {"step": "a12"})
        self.assertIsNone(why)

    def test_instructions_and_texts(self):
        for text in (actions.INSTRUCTIONS_ZH, actions.INSTRUCTIONS_EN):
            for tool in ("find_parts", "assemble_parts", "remove_parts"):
                self.assertIn(tool, text)
        self.assertIn("默认删除", actions.INSTRUCTIONS_ZH)
        self.assertIn("delete first", actions.INSTRUCTIONS_EN)
        keys = ("action_find_parts", "action_assemble_parts", "action_remove_parts", "arg_plan", "arg_objects", "ask_remove",
                "remove_delete", "remove_keep", "remove_kept", "action_removing", "img_parts", "img_guide", "img_maker_photo",
                "img_cover", "img_assembly", "img_photo_compare")
        for lang in ("zh_CN", "zh_TW", "en"):
            texts = json.load(open(os.path.join(HERE, "i18n", lang + ".json"), encoding="utf-8"))
            for k in keys:
                self.assertTrue(texts.get(k), lang + " " + k)
        page = open(os.path.join(HERE, "ui", "chat.html"), encoding="utf-8").read()
        self.assertIn("'removing'", page)


if __name__ == "__main__":
    unittest.main()
