"""symmetrize and cut_keep in the shell (C-AI-001 30): arguments, the card, the pictures for the model, the undo note
(run: python -I plugins-src/ai-assistant/tests/test_cutsym.py)."""

import json
import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_flow import FakeApp, wait_for  # noqa: E402
from test_stream import _load_main  # noqa: E402

main = _load_main()
actions = main.actions
HERE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")

U_LINE = {"view": "right", "points": [[335, 95], [375, 168], [425, 168], [465, 95]], "keep_point": [400, 70]}


class Client:
    """Keeps the whole answer (text and pictures)."""

    def __init__(self):
        self.answers = {}

    def respond(self, rid, result):
        self.answers[rid] = result


class ArgumentTests(unittest.TestCase):
    def test_good_arguments_pass(self):
        good = [("symmetrize", {}), ("symmetrize", {"keep": "auto"}), ("symmetrize", {"check_only": True}),
                ("symmetrize", {"keep": "left", "view": "front"}), ("symmetrize", {"keep": "-y", "region_z_mm": [3, 40.5]}),
                ("cut_keep", {}), ("cut_keep", {"views": ["front", "top"]}), ("cut_keep", {"line": U_LINE}),
                ("cut_keep", {"planes": [{"point": [0, 0, 30], "normal": [0, 0, -1]}]}), ("cut_keep", {"object": 2, "line": U_LINE})]
        for tool, args in good:
            self.assertEqual((args, None), actions.check(tool, args, None), (tool, args))

    def test_bad_arguments_are_refused(self):
        bad = [("symmetrize", {"keep": "top"}), ("symmetrize", {"view": "top"}), ("symmetrize", {"region_z_mm": [1]}),
               ("symmetrize", {"check_only": "yes"}), ("symmetrize", {"mode": "direct"}), ("symmetrize", {"plane": 1}),
               ("cut_keep", {"line": {"view": "right", "points": [[1, 2]], "keep_point": [3, 4]}}),
               ("cut_keep", {"line": {"view": "right", "points": [[1, 2], [3, 4]]}}),
               ("cut_keep", {"line": {"view": "iso", "points": [[1, 2], [3, 4]], "keep_point": [3, 4]}}),
               ("cut_keep", {"line": {"view": "right", "points": [[1, 2], [3, "x"]], "keep_point": [3, 4]}}),
               ("cut_keep", {"planes": [{"point": [0, 0], "normal": [0, 0, 1]}]}),
               ("cut_keep", {"planes": [{"point": [0, 0, 0]}]}), ("cut_keep", {"planes": []}),
               ("cut_keep", {"views": ["iso"]}), ("cut_keep", {"mode": "preview"})]
        for tool, args in bad:
            clean, why = actions.check(tool, args, None)
            self.assertIsNone(clean, (tool, args))
            self.assertTrue(why)

    def test_only_calls_that_cut_or_mirror_write(self):
        self.assertTrue(actions.writes("symmetrize", {}))
        self.assertFalse(actions.writes("symmetrize", {"check_only": True}))
        self.assertFalse(actions.writes("cut_keep", {}))
        self.assertFalse(actions.writes("cut_keep", {"views": ["front"]}))
        self.assertTrue(actions.writes("cut_keep", {"line": U_LINE}))
        self.assertTrue(actions.writes("cut_keep", {"planes": [{"point": [0, 0, 1], "normal": [0, 0, 1]}]}))
        self.assertTrue(actions.writes("resize", {}))

    def test_the_card_lists_the_cut(self):
        shown = actions.shown_args({"line": U_LINE, "planes": [{"point": [0, 0, 30.5], "normal": [0, 0, -1.0]}]})
        self.assertEqual("right: (335, 95) – (375, 168) – (425, 168) – (465, 95) | ✓ (400, 70)", shown["line"])
        self.assertEqual(["(0, 0, 30.5) → (0, 0, -1)"], shown["planes"])

    def test_strings_and_the_core_list(self):
        self.assertTrue({"symmetrize", "cut_keep"} <= set(actions.REQUIRED_CORE_TOOLS))
        tools = json.load(open(os.path.join(HERE, "required-tools.json"), encoding="utf-8"))["tools"]
        self.assertEqual(actions.REQUIRED_CORE_TOOLS, tools)
        for lang in ("en", "zh_CN", "zh_TW"):
            t = json.load(open(os.path.join(HERE, "i18n", lang + ".json"), encoding="utf-8"))
            for key in ("action_symmetrize", "action_cut_keep", "img_view", "img_plan", "brief_cut_pictures", "undo_two_steps",
                        "arg_keep", "arg_view", "arg_region_z_mm", "arg_check_only", "arg_planes", "arg_line", "arg_views"):
                self.assertIn(key, t, (lang, key))
            self.assertIn("Ctrl+Z", t["undo_two_steps"])
        self.assertIn("view", main.IMAGE_LABELS)
        self.assertIn("plan", main.IMAGE_LABELS)
        for text in (actions.INSTRUCTIONS_ZH, actions.INSTRUCTIONS_EN):
            self.assertIn("keep_point", text)
            self.assertIn("Ctrl+Z", text)


class FlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conv = main.Conversation(FakeApp(self.tmp.name), "w")
        self.conv.client = Client()
        self.conv.set_scene({"objects": [{"index": 0, "name": "hw.stl", "plate": 0, "parts": 1}], "selected": [0]})
        self.png = os.path.join(self.tmp.name, "view-right.png")
        with open(self.png, "wb") as f:
            f.write(b"\x89PNG fake")
        self.calls = []

        def run_core(action, args, card_id):
            self.calls.append((action, dict(args)))
            if action == "cut_keep" and not args.get("line"):
                # the core's answer for pictures (C-AI-001 30.3, tooldefs.split_adjust)
                return {"ai": {"ok": True, "stage": "pictures", "summary": "Mark the cut line", "pictures": [self.png, self.png]},
                        "ui": {"ok": True, "stage": "pictures", "summary": "Mark the cut line", "undoable": False,
                               "images": [{"path": self.png, "label": "view"}, {"path": self.png, "label": "view"}]}}
            if action == "symmetrize" and args.get("check_only"):
                return {"ai": {"ok": True, "stage": "pictures", "summary": "找到对称面，吻合 89.4%（只检查，没有改动）", "pictures": [],
                               "next": "If pictures are attached, find the cut line the user means"},
                        "ui": {"ok": True, "stage": "pictures", "summary": "找到对称面，吻合 89.4%（只检查，没有改动）", "undoable": False}}
            if args.get("mode") == "preview":
                return {"ai": {"ok": True, "stage": "preview", "summary": "效果图"},
                        "ui": {"ok": True, "stage": "preview", "summary": "效果图", "preview_id": "p1",
                               "images": [{"path": self.png, "label": "compare"}, {"path": self.png, "label": "plan"}]}}
            return {"ai": {"ok": True, "stage": "done", "summary": "已完成（可撤销）", "step": "s3"},
                    "ui": {"ok": True, "stage": "done", "summary": "已完成（可撤销）", "step": "s3", "undoable": True,
                           "images": [{"path": self.png, "label": "compare"}]}}
        self.conv.run_core = run_core

    def tearDown(self):
        self.tmp.cleanup()

    def call(self, rid, tool, args):
        th = threading.Thread(target=self.conv._tool_call_inner, args=(rid, {"tool": tool, "arguments": args}), daemon=True)
        th.start()
        th.join(5)
        self.assertFalse(th.is_alive())
        return [it for it in self.conv.items if it["kind"] == "action"][-1]

    def test_a_check_asks_nothing_and_changes_nothing(self):
        card = self.call(1, "symmetrize", {"check_only": True})
        self.assertEqual(("symmetrize", {"check_only": True, "object": 0}), self.calls[-1])   # no mode: nothing to write
        self.assertEqual("done", card["status"])
        self.assertFalse(card["undoable"])
        self.assertEqual("", card["undo_note"])
        self.assertIn("89.4%", card["summary"])
        # the model is not told to mark a cut line after a check (the core's "pictures" stage of cut_keep)
        answer = json.loads(self.conv.client.answers[1]["contentItems"][0]["text"])
        self.assertEqual("checked", answer["stage"])
        self.assertIn("Only a check", answer["next"])
        self.assertEqual(1, len(self.conv.client.answers[1]["contentItems"]))

    def test_the_grid_pictures_go_to_the_model_and_on_the_card(self):
        card = self.call(1, "cut_keep", {})
        self.assertNotIn("mode", self.calls[-1][1])
        self.assertEqual({"key": "brief_cut_pictures", "n": 2, "p": 0}, card["brief"])
        self.assertEqual(["view", "view"], [i["label"] for i in card["images"]])
        answer = self.conv.client.answers[1]
        self.assertEqual(["inputText", "inputImage", "inputImage"], [i["type"] for i in answer["contentItems"]])
        self.assertEqual("pictures", json.loads(answer["contentItems"][0]["text"])["stage"])

    def test_a_cut_asks_preview_or_direct_and_notes_two_ctrl_z(self):
        self.conv.app.overrides["auto_confirm"] = 0.05   # the card's first button: preview
        card = self.call(1, "cut_keep", {"line": U_LINE})
        self.assertEqual("preview", self.calls[-1][1]["mode"])
        self.assertEqual("preview", card["status"])
        self.assertEqual(["compare", "plan"], [i["label"] for i in card["images"]])
        self.conv.review(card["id"], "apply")
        self.assertTrue(wait_for(lambda: card["status"] == "done"))
        self.assertEqual("apply_preview", self.calls[-1][0])
        self.assertEqual("undo_two_steps", card["undo_note"])

    def test_symmetrize_direct_notes_two_ctrl_z(self):
        self.conv.remembered = "direct"
        card = self.call(1, "symmetrize", {"keep": "auto"})
        self.assertEqual(("symmetrize", {"keep": "auto", "object": 0, "mode": "direct"}), self.calls[-1])
        self.assertEqual("done", card["status"])
        self.assertEqual("undo_two_steps", card["undo_note"])
        self.conv.remembered = "direct"
        card = self.call(2, "resize", {"factor": 2})
        self.assertEqual("", card["undo_note"])


if __name__ == "__main__":
    unittest.main()
