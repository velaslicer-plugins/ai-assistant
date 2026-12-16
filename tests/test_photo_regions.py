"""Painting after a reference photo by parts (D-PLG-006 21): the model's region picks, the filament colour card and its
undo, with a fake core and a fake Codex client (run: python -I plugins-src/ai-assistant/tests/test_photo_regions.py)."""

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

# the main session's reading of the Benchy photo (12-13): region -> filament after the filament change
PICK = [{"regions": [19, 1, 4, 6, 30, 5, 23, 25, 21, 3], "filament": 2},
        {"regions": [20, 22, 2, 7, 14, 24, 27, 28, 16, 17, 18], "filament": 3},
        {"regions": [9, 11, 13], "filament": 1}, {"regions": [15, 8, 10, 12, 26, 29], "filament": 4}]
PROPOSAL = [{"filament": 1, "from": "#FF8000", "to": "#F0D020", "colour": "yellow", "share_pct": 19, "why": "rough"},
            {"filament": 2, "from": "#3060E0", "to": "#8030C0", "colour": "purple", "share_pct": 20, "why": "missing"},
            {"filament": 3, "from": "#F0F0F0", "to": "#20A040", "colour": "green", "share_pct": 12, "why": "missing"}]


class RawClient:
    """Keeps every tool answer as it is (text and pictures)."""

    def __init__(self):
        self.raw = {}
        self.closed = False

    def respond(self, rid, result):
        self.raw[rid] = result

    def answer(self, rid):
        return json.loads(self.raw[rid]["contentItems"][0]["text"])


class PhotoRegionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conv = main.Conversation(FakeApp(self.tmp.name), "w")
        self.conv.client = RawClient()
        self.photo = os.path.join(self.conv.folder, "picture-1.png")
        with open(self.photo, "wb") as f:
            f.write(b"\x89PNG photo")
        self.png = os.path.join(self.tmp.name, "regions.png")
        with open(self.png, "wb") as f:
            f.write(b"\x89PNG regions")
        self.calls = []
        self.colours = ["#FF8000", "#3060E0", "#F0F0F0", "#4A4A4A"]
        self.old = None

        def run_core(action, args, card_id):
            self.calls.append((action, dict(args)))
            if action == "find_regions":
                return {"ai": {"ok": True, "summary": "30 regions", "regions": [{"region": i} for i in range(1, 31)],
                               "photo": {"proposal": PROPOSAL, "lined_up": True}, "next": "pick",
                               "pictures": [self.png, self.png]},
                        "ui": {"ok": True, "stage": "done", "summary": "30 regions", "undoable": False,
                               "images": [{"path": self.png, "label": "regions_photo"}, {"path": self.png, "label": "regions"}]}}
            if action == "set_filament_colours":
                self.old = list(self.colours)
                for ch in args["changes"]:
                    self.colours[ch["filament"] - 1] = ch["colour"]
                return {"ai": {"ok": True, "stage": "done", "summary": "changed", "step": "s1"},
                        "ui": {"ok": True, "stage": "done", "summary": "changed", "step": "s1", "undoable": True, "images": []}}
            if action == "undo_step":
                self.colours = self.old
                return {"ai": {"ok": True, "summary": "undone"}, "ui": {"ok": True, "summary": "undone"}}
            if action == "paint_regions":
                return {"ai": {"ok": True, "stage": "preview", "summary": "preview"},
                        "ui": {"ok": True, "stage": "preview", "summary": "preview", "preview_id": "s2",
                               "images": [{"path": self.png, "label": "compare"}]}}
            if action == "apply_preview":
                return {"ai": {"ok": True, "stage": "done", "summary": "painted", "step": "s2"},
                        "ui": {"ok": True, "stage": "done", "summary": "painted", "step": "s2", "undoable": True,
                               "images": [{"path": self.png, "label": "compare"}]}}
            return {"ai": {"ok": True}, "ui": {"ok": True}}
        self.conv.run_core = run_core

    def tearDown(self):
        self.tmp.cleanup()

    def card(self):
        cards = [it for it in self.conv.items if it["kind"] == "action"]
        return cards[-1] if cards else {}   # the tool thread may not have added it yet

    def tool(self, rid, name, args):
        th = threading.Thread(target=self.conv._tool_call_inner, args=(rid, {"tool": name, "arguments": args}), daemon=True)
        th.start()
        return th

    def test_photo_regions_then_filaments_then_the_models_pick(self):
        # 1. find_regions with the photo: read-only, no question; the pictures go to the model as images
        th = self.tool(1, "find_regions", {"image": self.photo})
        th.join(5)
        self.assertEqual(("find_regions", {"image": os.path.abspath(self.photo)}), self.calls[0])
        items = self.conv.client.raw[1]["contentItems"]
        self.assertEqual(["inputText", "inputImage", "inputImage"], [i["type"] for i in items])
        self.assertNotIn("pictures", self.conv.client.answer(1))
        self.assertEqual(PROPOSAL, self.conv.client.answer(1)["photo"]["proposal"])
        self.assertEqual("regions_photo", self.card()["images"][0]["label"])
        self.assertEqual("picture-1.png", self.card()["image"])
        # 2. the model proposes the filament change: the card waits for the user
        changes = [{"filament": p["filament"], "colour": p["to"]} for p in PROPOSAL]
        th = self.tool(2, "set_filament_colours", {"changes": changes})
        self.assertTrue(wait_for(lambda: self.card().get("status") == "waiting"))
        self.assertEqual(1, len(self.calls))                         # nothing changed before the user agrees
        self.assertEqual(["1 → #F0D020", "2 → #8030C0", "3 → #20A040"], self.card()["args"]["changes"])
        self.conv.decide(self.card()["id"], "run")
        th.join(5)
        self.assertEqual("done", self.card()["status"])
        self.assertTrue(self.card()["undoable"])
        self.assertEqual(["#F0D020", "#8030C0", "#20A040", "#4A4A4A"], self.colours)
        colour_card = self.card()
        # 3. the model's pick from the pictures: the preview card, Apply writes
        th = self.tool(3, "paint_regions", {"paint": PICK})
        self.assertTrue(wait_for(lambda: self.card().get("status") == "asking"))
        self.conv.decide(self.card()["id"], "preview")
        th.join(5)
        self.assertEqual(("paint_regions", {"paint": PICK, "mode": "preview"}), self.calls[-1])
        self.assertEqual("preview", self.card()["status"])
        self.conv.review(self.card()["id"], "apply")
        self.assertTrue(wait_for(lambda: self.card()["status"] == "done"))
        # 4. the filament change is undone from its own card: the old colours come back
        self.conv.undo_card(colour_card["id"])
        self.assertTrue(wait_for(lambda: colour_card["status"] == "undone"))
        self.assertEqual(("undo_step", {"step": "s1"}), self.calls[-1])
        self.assertEqual(["#FF8000", "#3060E0", "#F0F0F0", "#4A4A4A"], self.colours)

    def test_declining_the_filament_change_changes_nothing(self):
        th = self.tool(1, "set_filament_colours", {"changes": [{"filament": 2, "colour": "purple"}]})
        self.assertTrue(wait_for(lambda: self.card().get("status") == "waiting"))
        self.conv.decide(self.card()["id"], "cancel")
        th.join(5)
        self.assertEqual([], self.calls)
        self.assertEqual("declined", self.card()["status"])
        self.assertTrue(self.conv.client.answer(1)["declined"])

    def test_arguments(self):
        clean, why = actions.check("find_regions", {"image": self.photo}, self.conv.folder)
        self.assertIsNone(why)
        self.assertEqual(os.path.abspath(self.photo), clean["image"])
        outside = os.path.join(self.tmp.name, "elsewhere.png")
        open(outside, "wb").close()
        self.assertIsNone(actions.check("find_regions", {"image": outside}, self.conv.folder)[0])
        clean, why = actions.check("paint_regions", {"paint": [{"regions": [15], "from_picture": True},
                                                               {"regions": [9], "filament": 1}]})
        self.assertIsNone(why)
        self.assertEqual(["15 → \U0001F4F7", "9 → 1"], actions.shown_args(clean)["paint"])
        self.assertIsNone(actions.check("set_filament_colours", {"changes": []})[0])
        self.assertIsNone(actions.check("set_filament_colours", {"changes": [{"filament": 1}]})[0])
        self.assertIsNone(actions.check("set_filament_colours", {"changes": [{"filament": 0, "colour": "red"}]})[0])
        self.assertTrue(actions.needs_confirmation("set_filament_colours"))
        self.assertIsNone(actions.flow("set_filament_colours"))
        self.assertIn("set_filament_colours", [t["name"] for t in actions.dynamic_tools()])
        self.assertEqual("set_filament_colours", actions.CORE_TOOL["set_filament_colours"])

    def test_the_instructions_name_the_photo_path(self):
        for text in (actions.INSTRUCTIONS_ZH, actions.INSTRUCTIONS_EN):
            self.assertIn("find_regions", text)
            self.assertIn("set_filament_colours", text)
            self.assertIn("from_picture", text)
            self.assertIn("paint_from_image", text)
        self.assertIn("对称", actions.INSTRUCTIONS_ZH)
        self.assertIn("mirror", actions.INSTRUCTIONS_EN)

    def test_the_instructions_follow_the_owners_trial(self):
        # D-PLG-006 22.2: the photo table first, no question before the colour card, the AI fills an empty filament,
        # no second split after the colour change, from_picture only for regions of several colours
        for text in (actions.INSTRUCTIONS_ZH, actions.INSTRUCTIONS_EN):
            for word in ("visible_pct", "filament_after", "minor", "photo"):
                self.assertIn(word, text)
        self.assertIn("不要先停下来问用户", actions.INSTRUCTIONS_ZH)
        self.assertIn("不要再调用 find_regions", actions.INSTRUCTIONS_ZH)
        self.assertIn("不要用在船身", actions.INSTRUCTIONS_ZH)
        self.assertIn("do not stop to ask the user first", actions.INSTRUCTIONS_EN)
        self.assertIn("do not call find_regions again", actions.INSTRUCTIONS_EN)
        self.assertIn("never for a large region of one colour", actions.INSTRUCTIONS_EN)
        self.assertIn("visible_pct", actions.TOOLS["find_regions"][3])

    def test_the_photo_picture_has_a_title_in_every_language(self):
        here = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "i18n")
        for name in ("en.json", "zh_CN.json", "zh_TW.json"):
            with open(os.path.join(here, name), encoding="utf-8") as f:
                d = json.load(f)
            for key in ("img_regions_photo", "action_set_filament_colours", "arg_changes"):
                self.assertTrue(d.get(key), (name, key))
        self.assertIn("regions_photo", main.IMAGE_LABELS)

CHECK = {"photo_match_pct": 90, "refine": {"paint": {"11": 1, "13": 1, "17": 3, "18": 3}, "match_pct": 91},
         "suspicious": [{"region": 11, "why": ["small_part"], "painted": 4, "suggest": 1}],
         "in_words": ["自检：照片看得见的部分有 90% 和照片颜色一致（这是和照片比，不是和标准答案比）。"]}


class PhotoCheckTests(unittest.TestCase):
    """D-PLG-006 23: the check against the photo after paint_regions, the question whether to refine, refine_regions as
    a preview (no "preview or direct" question) and its Apply / Cancel; the dev-overrides auto_reply drives it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app = FakeApp(self.tmp.name)
        self.conv = main.Conversation(self.app, "w")
        self.conv.client = RawClient()
        self.png = os.path.join(self.tmp.name, "p.png")
        with open(self.png, "wb") as f:
            f.write(b"PNG p")
        self.calls = []
        self.n = 0

        def run_core(action, args, card_id):
            self.calls.append((action, dict(args)))
            if action in ("paint_regions", "refine_regions"):
                self.n += 1
                chk = dict(CHECK) if action == "paint_regions" else {"photo_match_pct": 91, "refine": None, "suspicious": [],
                                                                      "in_words": ["自检：照片看得见的部分有 91% 和照片颜色一致。"]}
                return {"ai": {"ok": True, "stage": "preview", "summary": "preview", "check": chk, "check_next": "ask"},
                        "ui": {"ok": True, "stage": "preview", "summary": "preview", "preview_id": "s%d" % self.n,
                               "lines": ["regions 9 painted with filament 1"] + chk["in_words"],
                               "images": [{"path": self.png, "label": "compare"}]}}
            if action == "apply_preview":
                return {"ai": {"ok": True, "stage": "done", "summary": "painted", "step": args["preview_id"]},
                        "ui": {"ok": True, "stage": "done", "summary": "painted", "step": args["preview_id"], "undoable": True,
                               "images": [{"path": self.png, "label": "compare"}]}}
            return {"ai": {"ok": True}, "ui": {"ok": True}}
        self.conv.run_core = run_core

    def tearDown(self):
        self.tmp.cleanup()

    def card(self):
        cards = [it for it in self.conv.items if it["kind"] == "action"]
        return cards[-1] if cards else {}   # the tool thread may not have added it yet

    def tool(self, rid, name, args):
        th = threading.Thread(target=self.conv._tool_call_inner, args=(rid, {"tool": name, "arguments": args}), daemon=True)
        th.start()
        return th

    def paint(self):
        th = self.tool(1, "paint_regions", {"paint": [{"regions": [9], "filament": 1}]})
        self.assertTrue(wait_for(lambda: self.card().get("status") == "asking"))
        self.conv.decide(self.card()["id"], "preview")
        th.join(5)
        return self.card()

    def end_turn(self, answer):
        self.conv.turn_serial += 1
        self.conv.turn_from = len(self.conv.items)
        self.conv.stream("agent", answer)
        self.conv.close_stream()
        self.conv._auto_reply()

    def test_the_check_is_on_the_card_and_goes_to_the_model(self):
        card = self.paint()
        self.assertEqual("preview", card["status"])
        self.assertTrue(any("90%" in x for x in card["lines"]))
        ans = self.conv.client.answer(1)
        self.assertEqual(90, ans["check"]["photo_match_pct"])
        self.assertEqual({"11": 1, "13": 1, "17": 3, "18": 3}, ans["check"]["refine"]["paint"])
        self.assertIn("check_next", ans)

    def test_yes_refines_as_a_preview_and_apply_writes_it(self):
        # the owner's live test: auto_reply answers the question, auto_review applies each preview
        self.app.overrides = {"auto_reply": {"text": "要，精修吧。", "delay": 0}, "auto_review": [[0, "apply"], [0, "apply"]]}
        replies = []

        def model(text, images):            # the model: a yes to the refine question -> refine_regions
            replies.append(text)
            self.tool(2, "refine_regions", {})
        self.conv.send = model
        card = self.paint()
        self.assertTrue(wait_for(lambda: card["status"] == "done"))
        self.end_turn("照片看得见的部分有 90% 和照片颜色一致。舷窗圈 11、13 和船尾的桩 17、18 可疑，细小的部件单独再对一次位、"
                      "对称的舷窗涂成一样后预计 91%。要不要进一步精修？")
        self.assertTrue(wait_for(lambda: replies == ["要，精修吧。"]))
        self.assertTrue(wait_for(lambda: self.card() is not card and self.card()["status"] == "done"))
        refine = self.card()
        self.assertEqual("refine_regions", refine["tool"])
        self.assertEqual("preview", refine["mode"])                       # no "preview or direct" question
        self.assertIn(("refine_regions", {"mode": "preview"}), self.calls)
        self.assertEqual(("apply_preview", {"preview_id": "s2", "force": False}), self.calls[-1])
        self.assertTrue(any("91%" in x for x in refine["lines"]))
        self.assertEqual(91, self.conv.client.answer(2)["check"]["photo_match_pct"])

    def test_no_refine_without_a_question_and_cancel_writes_nothing(self):
        self.app.overrides = {"auto_reply": {"text": "要", "delay": 0}}
        sent = []
        self.conv.send = lambda text, images: sent.append(text)
        self.paint()
        self.end_turn("照片看得见的部分有 91% 和照片颜色一致，没有更多可以精修的。")   # no question: no reply
        self.assertFalse(wait_for(lambda: sent, timeout=0.5))
        # the user said yes on their own; the refine preview comes, then Cancel: nothing written, the preview dropped
        th = self.tool(3, "refine_regions", {"regions": [11, 13]})
        th.join(5)
        card = self.card()
        self.assertEqual("preview", card["status"])
        self.assertIn(("refine_regions", {"regions": [11, 13], "mode": "preview"}), self.calls)
        self.assertTrue(wait_for(lambda: ("discard_preview", {"preview_id": "s1"}) in self.calls))  # the older one replaced
        self.conv.review(card["id"], "cancel")
        self.assertTrue(wait_for(lambda: ("discard_preview", {"preview_id": "s2"}) in self.calls))
        self.assertEqual("cancelled", card["status"])
        self.assertNotIn("apply_preview", [c[0] for c in self.calls])

    def test_refine_arguments_and_texts(self):
        self.assertEqual({}, actions.check("refine_regions", {})[0])
        self.assertEqual({"regions": [11, 13]}, actions.check("refine_regions", {"regions": [11, 13]})[0])
        self.assertIsNone(actions.check("refine_regions", {"regions": []})[0])
        self.assertIsNone(actions.check("refine_regions", {"regions": [0]})[0])
        self.assertIsNone(actions.check("refine_regions", {"mode": "direct"})[0])   # the shell decides: always a preview
        self.assertEqual("refine", actions.flow("refine_regions"))
        self.assertEqual("refine_regions", actions.CORE_TOOL["refine_regions"])
        self.assertIn("refine_regions", [t["name"] for t in actions.dynamic_tools()])
        self.assertIn("要不要进一步精修", actions.INSTRUCTIONS_ZH)
        self.assertIn("照片看得见的部分", actions.INSTRUCTIONS_ZH)
        self.assertIn("用户同意后才调用 refine_regions", actions.INSTRUCTIONS_ZH)
        self.assertIn("Call refine_regions only after the user says yes", actions.INSTRUCTIONS_EN)
        for text in (actions.INSTRUCTIONS_ZH, actions.INSTRUCTIONS_EN):
            for word in ("small_part", "mirror_of", "same_part_as", "through_opening", "check.refine", "inside_of", "rim_pair"):
                self.assertIn(word, text)
        self.assertIn("孔、洞的内壁通常和它的边框同色", actions.INSTRUCTIONS_ZH)
        self.assertIn("The walls of holes and openings usually have the colour of their frame", actions.INSTRUCTIONS_EN)
        self.assertIn("船沿顶面和舷墙内壁常常不同色，两块各按照片定", actions.INSTRUCTIONS_ZH)
        self.assertIn("a gunwale's top and the bulwark's inside often differ in colour, so go by the photo", actions.INSTRUCTIONS_EN)
        here = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "i18n")
        for name in ("en.json", "zh_CN.json", "zh_TW.json"):
            with open(os.path.join(here, name), encoding="utf-8") as f:
                d = json.load(f)
            for key in ("action_refine_regions", "arg_regions"):
                self.assertTrue(d.get(key), (name, key))


class ScreenshotTests(unittest.TestCase):
    """D-PLG-006 26: after painting the user sends a screenshot of the 3D view with a mark on it; the camera of the view
    goes beside the picture, locate_regions names the regions under the marks, the model paints them."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conv = main.Conversation(FakeApp(self.tmp.name), "w")
        self.conv.client = RawClient()
        self.shot = os.path.join(self.conv.folder, "picture-2.png")
        with open(self.shot, "wb") as f:
            f.write(b"\x89PNG shot")
        self.png = os.path.join(self.tmp.name, "view.png")
        with open(self.png, "wb") as f:
            f.write(b"\x89PNG view")
        self.calls = []

        def run_core(action, args, card_id):
            self.calls.append((action, dict(args)))
            if action == "locate_regions":
                return {"ai": {"ok": True, "summary": "The arrow points at region 12", "lined_up": True,
                               "marks": [{"kind": "arrow", "regions": [{"region": 12, "inside_of": 13, "mirror_of": 10,
                                                                        "share": 0.9}]}],
                               "next": "paint", "pictures": [self.png]},
                        "ui": {"ok": True, "stage": "done", "summary": "The arrow points at region 12", "undoable": False,
                               "images": [{"path": self.png, "label": "regions_view"}]}}
            if action == "paint_regions":
                return {"ai": {"ok": True, "stage": "preview", "summary": "preview"},
                        "ui": {"ok": True, "stage": "preview", "summary": "preview", "preview_id": "s4",
                               "images": [{"path": self.png, "label": "compare"}]}}
            return {"ai": {"ok": True}, "ui": {"ok": True}}
        self.conv.run_core = run_core

    def tearDown(self):
        self.tmp.cleanup()

    def tool(self, rid, name, args):
        th = threading.Thread(target=self.conv._tool_call_inner, args=(rid, {"tool": name, "arguments": args}), daemon=True)
        th.start()
        return th

    def card(self):
        cards = [it for it in self.conv.items if it["kind"] == "action"]
        return cards[-1] if cards else {}   # the tool thread may not have added it yet

    def test_the_tool_is_given_read_only_and_takes_only_the_users_pictures(self):
        self.assertIn("locate_regions", [t["name"] for t in actions.dynamic_tools()])
        self.assertEqual("locate_regions", actions.CORE_TOOL["locate_regions"])
        self.assertFalse(actions.needs_confirmation("locate_regions"))
        self.assertIsNone(actions.flow("locate_regions"))
        clean, why = actions.check("locate_regions", {"screenshot": self.shot}, self.conv.folder)
        self.assertEqual({"screenshot": os.path.abspath(self.shot)}, clean)
        self.assertIsNone(actions.check("locate_regions", {"screenshot": self.png}, self.conv.folder)[0])
        self.assertIsNone(actions.check("locate_regions", {}, self.conv.folder)[0])
        for text in (actions.INSTRUCTIONS_ZH, actions.INSTRUCTIONS_EN):
            self.assertIn("locate_regions", text)
        self.assertIn("先结合用户的话、标注和块号图认清指的是哪块", actions.INSTRUCTIONS_ZH)
        self.assertIn("Work out which regions the user means from their words, the marks and the picture first",
                      actions.INSTRUCTIONS_EN)
        here = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "i18n")
        for name in ("en.json", "zh_CN.json", "zh_TW.json"):
            with open(os.path.join(here, name), encoding="utf-8") as f:
                texts = json.load(f)
            for key in ("action_locate_regions", "arg_screenshot"):
                self.assertTrue(texts.get(key), (name, key))

    def test_a_marked_screenshot_then_paint_without_a_question_about_the_split(self):
        th = self.tool(1, "locate_regions", {"screenshot": self.shot})
        th.join(5)
        self.assertEqual(("locate_regions", {"screenshot": os.path.abspath(self.shot)}), self.calls[0])
        items = self.conv.client.raw[1]["contentItems"]
        self.assertEqual(["inputText", "inputImage"], [i["type"] for i in items])     # the numbered view goes to the model
        self.assertEqual(12, self.conv.client.answer(1)["marks"][0]["regions"][0]["region"])
        self.assertEqual("done", self.card()["status"])
        th = self.tool(2, "paint_regions", {"paint": [{"regions": [10, 12], "filament": 1}]})
        self.assertTrue(wait_for(lambda: self.card().get("status") == "asking"))
        self.conv.decide(self.card()["id"], "preview")
        th.join(5)
        self.assertIn(("paint_regions", {"paint": [{"regions": [10, 12], "filament": 1}], "mode": "preview"}), self.calls)

    def fake_cli(self, reply):
        if os.name == "nt":
            path = os.path.join(self.tmp.name, "fake-cli.cmd")
            with open(path, "w", encoding="ascii") as f:
                f.write("@echo off\r\necho %s\r\n" % reply)
        else:
            path = os.path.join(self.tmp.name, "fake-cli")
            with open(path, "w", encoding="ascii") as f:
                f.write("#!/bin/sh\ncat <<'EOF'\n%s\nEOF\n" % reply)
            os.chmod(path, 0o755)
        self.conv.app.info.update(slicer_cli=path, data_root=self.tmp.name)
        return path

    def test_the_views_camera_goes_beside_the_picture_when_it_is_sent(self):
        cam = {"backward": [0, -1, 0], "right": [1, 0, 0], "up": [0, 0, 1], "target": [100, 100, 20], "distance": 300,
               "zoom": 12.5, "perspective": False, "width": 1600, "height": 900, "tab": "prepare"}
        self.fake_cli(json.dumps({"ok": True, "data": cam}))
        self.assertTrue(self.conv.save_view_camera([self.shot]))
        with open(self.shot + ".camera.json", encoding="utf-8") as f:
            self.assertEqual(cam, json.load(f))
        os.remove(self.shot + ".camera.json")
        self.fake_cli(json.dumps({"ok": False, "error": {"code": "no_view"}}))
        self.assertFalse(self.conv.save_view_camera([self.shot]))
        self.assertFalse(os.path.exists(self.shot + ".camera.json"))
        # a turn with a picture: the camera is kept before the model sees the message, which names the tool
        order = []
        self.conv.save_view_camera = lambda pics: order.append(("camera", list(pics)))

        class Turn:
            def __init__(self, conv):
                self.conv = conv

            def start_turn(self, params):
                order.append(("turn", params["input"][0]["text"]))
                self.conv.turn_done.set()
                return {"turn": {"id": "t1"}}
        self.conv.ensure = lambda: None
        self.conv.client = Turn(self.conv)
        self.conv.thread_id = "th"
        self.conv._start_turn("这孔里应该都是绿色", [self.shot])
        self.assertTrue(wait_for(lambda: len(order) == 2))
        self.assertEqual(("camera", [self.shot]), order[0])
        self.assertIn("locate_regions", order[1][1])


if __name__ == "__main__":
    unittest.main()
