"""The colouring question (photo's colours or the printer's filaments), the colour schemes card, filaments from the
printer and the instructions (D-PLG-006 27), with a fake core and a fake Codex client
(run: python plugins-src/ai-assistant/tests/test_colour_way.py)."""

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

PRINTER = {"available": True, "stale": False, "reason": None,
           "heads": [{"head": 1, "present": True, "colour": "#000000", "type": "PETG"},
                     {"head": 2, "present": True, "colour": "#F72323", "type": "PETG"}],
           "differences": [{"filament": 2, "project_colour": "#8E2C9E", "printer_colour": "#F72323",
                            "project_type": "PLA", "printer_type": "PETG", "colour_differs": True, "type_differs": True}]}


class ColourWayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conv = main.Conversation(FakeApp(self.tmp.name), "w")
        self.conv.client = FakeClient()
        self.calls = []
        self.printer = PRINTER

        def run_core(action, args, card_id):
            self.calls.append((action, dict(args)))
            if action == "choose_colour_way":
                ok = self.printer is not None
                data = self.printer if ok else {"available": False, "reason": "软件里没有设打印机地址（设备页），读不到打印机上装的耗材"}
                return {"ai": {"ok": True, "summary": "打印机上装的耗材：…", "data": data},
                        "ui": {"ok": True, "summary": "打印机上装的耗材：…"}}
            return {"ai": {"ok": True, "summary": "ok"}, "ui": {"ok": True, "summary": "ok", "stage": "done"}}
        self.conv.run_core = run_core

    def tearDown(self):
        self.tmp.cleanup()

    def card(self):
        cards = [it for it in self.conv.items if it["kind"] == "action"]
        return cards[-1] if cards else {}

    def ask(self, rid=1):
        th = threading.Thread(target=self.conv._tool_call_inner, args=(rid, {"tool": "choose_colour_way", "arguments": {}}),
                              daemon=True)
        th.start()
        return th

    def test_the_card_asks_with_two_buttons_and_the_user_picks(self):
        th = self.ask()
        self.assertTrue(wait_for(lambda: self.card().get("status") == "choosing"))
        self.assertTrue(wait_for(lambda: self.card().get("id") in self.conv.cards))
        self.conv.decide(self.card()["id"], "printer")
        th.join(5)
        answer = self.conv.client.answers[1]
        self.assertEqual("printer", answer["choice"])
        self.assertTrue(answer["asked"])
        self.assertEqual(2, answer["printer"]["heads"][1]["head"])
        self.assertEqual("done", self.card()["status"])
        self.assertEqual("printer", self.card()["way"])

    def test_photo_and_cancel(self):
        th = self.ask(1)
        self.assertTrue(wait_for(lambda: self.card().get("id") in self.conv.cards))
        self.conv.decide(self.card()["id"], "photo")
        th.join(5)
        self.assertEqual("photo", self.conv.client.answers[1]["choice"])
        th = self.ask(2)
        self.assertTrue(wait_for(lambda: self.card().get("id") in self.conv.cards and self.card().get("status") == "choosing"))
        self.conv.decide(self.card()["id"], "cancel")
        th.join(5)
        self.assertTrue(self.conv.client.answers[2]["declined"])

    def test_unknown_printer_asks_nothing_and_answers_photo(self):
        self.printer = None
        th = self.ask()
        th.join(5)
        answer = self.conv.client.answers[1]
        self.assertEqual("photo", answer["choice"])
        self.assertFalse(answer["asked"])
        self.assertIn("打印机地址", answer["reason"])
        self.assertEqual("done", self.card()["status"])
        self.assertEqual({}, self.conv.cards)                      # no card waits for buttons

    def test_message_from_the_page_passes_the_way(self):
        # the page posts {type: action, decision: photo|printer}; anything else is cancel
        self.assertIn("photo", actions.WAYS)
        self.assertIn("printer", actions.WAYS)
        self.assertEqual("choice", actions.flow("choose_colour_way"))
        self.assertFalse(actions.needs_confirmation("choose_colour_way"))
        self.assertEqual("printer_filaments", actions.CORE_TOOL["choose_colour_way"])


class ToolTests(unittest.TestCase):
    def test_set_filament_colours_from_printer_and_checks(self):
        clean, why = actions.check("set_filament_colours", {"from_printer": [2]})
        self.assertIsNone(why)
        self.assertEqual({"from_printer": [2]}, clean)
        self.assertIsNotNone(actions.check("set_filament_colours", {})[1])
        self.assertIsNotNone(actions.check("set_filament_colours", {"from_printer": [0]})[1])
        self.assertEqual({"from_printer": ["2", "3"]}, actions.shown_args({"from_printer": [2, 3]}))

    def test_suggest_palettes_is_read_only_and_known_to_the_core(self):
        self.assertFalse(actions.needs_confirmation("suggest_palettes"))
        self.assertIsNone(actions.flow("suggest_palettes"))
        self.assertEqual("suggest_palettes", actions.CORE_TOOL["suggest_palettes"])
        self.assertEqual(({"count": 3}, None), actions.check("suggest_palettes", {"count": 3}))
        self.assertIsNotNone(actions.check("suggest_palettes", {"count": 9})[1])
        names = [t["name"] for t in actions.dynamic_tools()]
        self.assertIn("choose_colour_way", names)
        self.assertIn("suggest_palettes", names)

    def test_paint_regions_takes_a_mixed_filament_number(self):
        clean, why = actions.check("paint_regions", {"paint": [{"regions": [3], "filament": 5}]})
        self.assertIsNone(why)

    def test_images_of_the_schemes_have_captions(self):
        self.assertIn("palettes", main.IMAGE_LABELS)
        self.assertIn("palette", main.IMAGE_LABELS)

    def test_instructions_say_the_flow_in_both_languages(self):
        zh, en = actions.INSTRUCTIONS_ZH, actions.INSTRUCTIONS_EN
        for words in ("choose_colour_way", "suggest_palettes", "from_printer", "colour_on_printer", "need_sync",
                      "recommended_why", "60/30/10"):
            self.assertIn(words, zh, words)
            self.assertIn(words, en, words)
        self.assertIn("不要叫用户再加耗材槽", zh)
        self.assertIn("Never tell the user to add a filament slot", en)
        self.assertIn("同步耗材", zh)
        self.assertIn("Sync Filaments", en)
        self.assertIn("混色", zh)
        self.assertIn("mixed filament", en)


class StringTests(unittest.TestCase):
    def test_three_languages(self):
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        keys = ("action_choose_colour_way", "ask_way", "way_photo", "way_printer", "way_chosen_photo", "way_chosen_printer",
                "action_suggest_palettes", "img_palettes", "img_palette", "arg_from_printer", "arg_count")
        for lang in ("en", "zh_CN", "zh_TW"):
            with open(os.path.join(here, "i18n", lang + ".json"), encoding="utf-8") as f:
                d = json.load(f)
            for k in keys:
                self.assertTrue(d.get(k), (lang, k))


if __name__ == "__main__":
    unittest.main()
