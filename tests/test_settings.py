"""The settings panel and the AI model choice (0.4.9) with a fake Codex client: no Codex is started
(run: python plugins-src/ai-assistant/tests/test_settings.py)."""

import os
import queue
import re
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_flow import wait_for  # noqa: E402
from test_stream import _load_main  # noqa: E402

main = _load_main()
HERE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")


def entry(model, effort="medium", hidden=False, default=False, modalities=("text", "image")):
    """A Model of model/list as codex 0.174 sends it (app-server generate-json-schema, ModelListResponse)."""
    return {"id": model, "model": model, "displayName": model.upper(), "description": "", "hidden": hidden, "isDefault": default,
            "defaultReasoningEffort": effort, "supportedReasoningEfforts": [], "inputModalities": list(modalities)}


class FakeCodex:
    """The calls of aia/appserver.Client the shell makes in a turn."""

    def __init__(self, listed):
        self.listed = listed
        self.closed = False
        self.threads = []
        self.turns = []
        self.conv = None

    def account(self):
        return {"account": {"type": "chatgpt"}}

    def models(self):
        return list(self.listed)

    def start_thread(self, params):
        self.threads.append(params)
        return {"thread": {"id": "th%d" % len(self.threads)}, "model": params["model"], "reasoningEffort": "medium"}

    def start_turn(self, params):
        self.turns.append(params)
        self.conv.turn_done.set()
        return {"turn": {"id": "t%d" % len(self.turns)}}

    def stop(self):
        self.closed = True


class Storage:
    def __init__(self):
        self.saved = {}

    def get(self, key, default=None):
        return self.saved.get(key, default)

    def set(self, key, value):
        self.saved[key] = dict(value)


class Ctx:
    def __init__(self, data_dir):
        self.data_dir = data_dir
        self.storage = Storage()
        self.info = {"workspace": "w"}
        self.log = lambda *a: None
        self.app = type("AppInfo", (), {"info": staticmethod(lambda: {"language": "en"})})()

    def text(self, key):
        return key


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ctx = Ctx(self.tmp.name)
        self.app = main.Assistant()
        self.app.found = {}            # resolve(): no search for a real Codex on this computer
        self.old_app, main.APP = main.APP, self.app
        self.app.setup(self.ctx)
        self.conv = self.app.conversation("w")

    def tearDown(self):
        main.APP = self.old_app
        self.tmp.cleanup()

    def use(self, listed):
        codex = FakeCodex(listed)
        codex.conv = self.conv

        def start():
            self.conv.client = codex
            return codex
        self.conv.start_client = start
        return codex

    def drain(self):
        out = []
        while True:
            try:
                out.append(self.conv.outbox.get_nowait())
            except queue.Empty:
                return out

    def turn(self, text="hi"):
        done = threading.Event()
        old = self.conv.set_busy

        def busy(value):
            old(value)
            if not value:
                done.set()
        self.conv.set_busy = busy
        self.conv.send(text, [])
        self.assertTrue(done.wait(5))
        self.conv.set_busy = old

    def test_settings_open_once_as_a_panel_not_as_messages(self):
        codex = self.use([entry(main.DEFAULT_MODEL), entry(main.PRECISE_MODEL, "high")])
        popup = main.ChatPopup()
        before = len(self.conv.items)
        popup.message(self.ctx, {"type": "settings"})
        popup.message(self.ctx, {"type": "settings"})
        self.assertEqual(before, len(self.conv.items))                 # nothing added to the chat
        self.assertFalse([it for it in self.conv.items if it["kind"] == "settings"])
        self.assertTrue(wait_for(lambda: self.app.model_list is not None))
        sent = self.drain()
        panels = [m for m in sent if m["type"] == "settings"]
        self.assertEqual(2, len(panels))                                 # the same panel shown again, not a second one
        self.assertEqual(main.DEFAULT_MODEL, panels[0]["settings"]["model"])
        self.assertTrue(wait_for(lambda: any(m["type"] == "settings_models" for m in sent + self.drain())))
        self.assertEqual([main.DEFAULT_MODEL, main.PRECISE_MODEL], [e["id"] for e in self.app.model_list])
        self.assertFalse(codex.threads)                                  # reading the list starts no conversation
        # the page: one panel element; "Settings" closes it when it is open; the old settings card is gone
        page = open(os.path.join(HERE, "ui", "chat.html"), encoding="utf-8").read()
        self.assertEqual(1, page.count('id="panel"'))
        self.assertNotIn("case 'settings'", page)
        self.assertRegex(page, r"setBtn\.onclick = function \(\) \{ if \(!panel\.hidden\) closePanel\(\);")

    def test_a_new_model_goes_with_the_next_turn_and_is_saved(self):
        codex = self.use([entry(main.DEFAULT_MODEL), entry(main.PRECISE_MODEL, "high"), entry("gpt-6.2-luna"),
                          entry("secret", hidden=True)])
        self.turn()
        self.assertEqual(main.DEFAULT_MODEL, codex.threads[0]["model"])
        self.assertNotIn("model", codex.turns[0])
        self.assertEqual([main.DEFAULT_MODEL, main.PRECISE_MODEL], [e["id"] for e in self.app.model_list])   # no Luna, no hidden
        self.app.apply_settings(self.ctx, self.conv, {"model": main.PRECISE_MODEL, "codex_path": "", "local_login": False})
        self.assertEqual(main.PRECISE_MODEL, self.ctx.storage.saved["settings"]["model"])
        self.assertTrue(self.ctx.storage.saved["settings"]["precise"])
        state = [m["state"] for m in self.drain() if m["type"] == "ai_model"][-1]
        self.assertEqual((main.PRECISE_MODEL, main.DEFAULT_MODEL), (state["model"], state["running"]))   # "from the next message"
        self.turn()
        self.assertEqual(1, len(codex.threads))                          # the same conversation goes on
        self.assertEqual(main.PRECISE_MODEL, codex.turns[1]["model"])
        self.assertEqual("high", codex.turns[1]["effort"])
        self.turn()
        self.assertNotIn("model", codex.turns[2])                         # already on it
        # a model the list does not have is not saved
        self.app.apply_settings(self.ctx, self.conv, {"model": "made-up", "codex_path": "", "local_login": False})
        self.assertEqual(main.PRECISE_MODEL, self.app.wanted_model())

    def test_an_unavailable_model_is_told_once_and_another_one_used(self):
        codex = self.use([entry(main.PRECISE_MODEL, "high"), entry("gpt-other", default=True)])
        self.turn()
        self.assertEqual(main.PRECISE_MODEL, codex.threads[0]["model"])
        notices = [it for it in self.conv.items if it["kind"] == "model_notice"]
        self.assertEqual(1, len(notices))
        self.assertEqual((main.DEFAULT_MODEL, main.PRECISE_MODEL), (notices[0]["wanted"], notices[0]["used"]))
        self.assertEqual(main.DEFAULT_MODEL, self.conv.model_state()["missing"])   # also beside the model name
        self.turn()
        self.assertEqual(1, len([it for it in self.conv.items if it["kind"] == "model_notice"]))   # no repeat

    def test_the_old_precise_setting_still_counts(self):
        self.app.settings = {"precise": True}
        self.assertEqual(main.PRECISE_MODEL, self.app.wanted_model())
        self.app.settings = {"model": "gpt-other", "precise": True}
        self.assertEqual("gpt-other", self.app.wanted_model())

    def test_choose_model(self):
        listed = main.model_entries([entry("gpt-x", default=True), entry("gpt-text", modalities=("text",)), entry(main.PRECISE_MODEL)])
        self.assertEqual([main.PRECISE_MODEL, "gpt-x", "gpt-text"], [e["id"] for e in listed])
        self.assertEqual("no_image", listed[2]["why"])
        self.assertEqual(("gpt-x", "medium", ""), main.choose_model("gpt-x", listed))
        self.assertEqual((main.PRECISE_MODEL, "medium", "gpt-text"), main.choose_model("gpt-text", listed))   # cannot take pictures
        self.assertEqual(("gpt-x", "medium", main.DEFAULT_MODEL), main.choose_model(main.DEFAULT_MODEL, listed[1:]))
        self.assertEqual((main.DEFAULT_MODEL, "", ""), main.choose_model(main.DEFAULT_MODEL, None))   # list not known
        self.assertEqual(("gpt-text", "", "gpt-text"), main.choose_model("gpt-text", listed[2:]))

    def test_the_page_shows_the_model_and_has_every_new_text(self):
        page = open(os.path.join(HERE, "ui", "chat.html"), encoding="utf-8").read()
        self.assertIn('id="aimodel"', page)
        self.assertIn("m.type === 'ai_model'", page)
        self.assertIn("case 'model_notice'", page)
        self.assertIn("ai_model", self.conv.snapshot())
        import json
        for lang in ("en", "zh_CN", "zh_TW"):
            texts = json.load(open(os.path.join(HERE, "i18n", lang + ".json"), encoding="utf-8"))
            for key in set(re.findall(r"t\('((?:ai_model|model_notice|effort)[a-z_]*)'", page)) | {"effort_medium", "effort_high"}:
                self.assertIn(key, texts, (lang, key))
            for level in ("none", "minimal", "low", "medium", "high", "xhigh", "max"):
                self.assertIn("effort_" + level, texts, (lang, level))       # the top bar
                self.assertIn("effort_opt_" + level, texts, (lang, level))   # the dropdown


def sol(default="low", efforts=("low", "medium", "high", "xhigh")):
    """gpt-6.1-sol as the owner's Codex lists it (12-15): ReasoningEffortOption objects."""
    e = entry("gpt-6.1-sol", default)
    e["supportedReasoningEfforts"] = [{"reasoningEffort": x, "description": x + " effort"} for x in efforts]
    return e


class EffortTests(SettingsTests):
    """D-PLG-006 31: the reasoning effort is chosen apart from the model, remembered per model and goes with turn/start."""

    def save(self, model, effort=None):
        data = {"model": model, "codex_path": "", "local_login": False}
        if effort is not None:
            data["effort"] = effort
        self.app.apply_settings(self.ctx, self.conv, data)

    def test_every_supported_effort_is_listed_in_either_form(self):
        strings = entry("gpt-str", "medium")
        strings["supportedReasoningEfforts"] = ["low", "medium", "high", "max", "medium"]
        listed = main.model_entries([sol(), strings, entry("gpt-none", "")])
        by = {e["id"]: e for e in listed}
        self.assertEqual(["low", "medium", "high", "xhigh"], by["gpt-6.1-sol"]["efforts"])
        self.assertEqual("low", by["gpt-6.1-sol"]["effort"])
        self.assertEqual(["low", "medium", "high", "max"], by["gpt-str"]["efforts"])
        self.assertEqual([], by["gpt-none"]["efforts"])
        odd = entry("gpt-odd", "high")
        odd["supportedReasoningEfforts"] = [{"reasoningEffort": "low", "description": ""}]
        self.assertEqual(["low", "high"], main.model_entries([odd])[0]["efforts"])   # the default is always offered

    def test_the_default_is_preselected_then_the_choice_is_remembered_and_sent(self):
        self.app.settings["model"] = "gpt-6.1-sol"
        codex = self.use([sol(), entry(main.DEFAULT_MODEL, "medium")])
        self.turn()
        # nothing chosen yet: the model's own default (the thread said medium, so the turn sets it)
        self.assertEqual("low", self.conv.model_state()["effort"])
        self.assertEqual("low", codex.turns[0]["effort"])
        self.assertNotIn("model", codex.turns[0])
        self.save("gpt-6.1-sol", "xhigh")
        self.assertEqual({"codex|gpt-6.1-sol": "xhigh"}, self.ctx.storage.saved["settings"]["efforts"])
        state = self.conv.model_state()
        self.assertEqual(("gpt-6.1-sol", "xhigh"), (state["model"], state["effort"]))
        self.turn()
        self.assertEqual(1, len(codex.threads))                     # the conversation goes on
        self.assertEqual({"xhigh"}, {codex.turns[1]["effort"]})
        self.assertNotIn("model", codex.turns[1])
        self.turn()
        self.assertNotIn("effort", codex.turns[2])                   # already on it
        # another model: its own default; back again: the remembered choice
        self.save(main.DEFAULT_MODEL)
        self.turn()
        self.assertEqual((main.DEFAULT_MODEL, "medium"), (codex.turns[3]["model"], codex.turns[3]["effort"]))
        self.save("gpt-6.1-sol")
        self.assertEqual("xhigh", self.conv.model_state()["effort"])
        self.turn()
        self.assertEqual(("gpt-6.1-sol", "xhigh"), (codex.turns[4]["model"], codex.turns[4]["effort"]))
        # a level the model does not take (an old setting, a changed list): its default instead
        self.save("gpt-6.1-sol", "max")
        self.assertEqual("low", self.conv.model_state()["effort"])
        view = self.app.settings_view(self.conv)
        self.assertEqual("max", view["efforts"]["codex|gpt-6.1-sol"])

    def test_a_model_without_efforts_sends_none(self):
        self.app.settings["model"] = "gpt-plain"
        codex = self.use([entry("gpt-plain", "")])
        self.turn()
        self.turn()
        self.assertEqual("", self.app.model_preview()[1])
        self.assertTrue(all("effort" not in t for t in codex.turns))

    def test_the_panel_has_an_effort_dropdown_apart_from_the_model(self):
        page = open(os.path.join(HERE, "ui", "chat.html"), encoding="utf-8").read()
        self.assertIn("effortBox('aieffort')", page)
        self.assertIn("effortBox('neffort')", page)
        self.assertIn("b.hidden = !levels.length", page)            # hidden when the model reports none
        self.assertNotIn("if (m.effort) label += ' · '", page)      # no longer one combined option per model
        self.assertIn("aiModel.model + (aiModel.effort ? ' · ' + effortText(aiModel.effort) : '')", page)


if __name__ == "__main__":
    unittest.main()
