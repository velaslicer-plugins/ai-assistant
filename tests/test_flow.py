"""The preview flow of an action card with a fake core and a fake Codex client
(run: python -I plugins-src/ai-assistant/tests/test_flow.py)."""

import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_stream import _load_main  # noqa: E402

main = _load_main()


class FakeClient:
    def __init__(self):
        self.answers = {}
        self.closed = False

    def respond(self, rid, result):
        self.answers[rid] = json.loads(result["contentItems"][0]["text"])


class FakeApp:
    def __init__(self, data_dir):
        self.data_dir = data_dir
        self.overrides = {}
        self.info = {"language": "zh_CN"}
        self.lang = "zh"

    def log(self, text):
        pass

    def model_preview(self):
        return main.DEFAULT_MODEL, "", ""

    def model(self, client):
        return self.model_preview()


def wait_for(cond, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


class FlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conv = main.Conversation(FakeApp(self.tmp.name), "w")
        self.conv.client = FakeClient()
        self.picture = os.path.join(self.conv.folder, "picture-1.png")
        open(self.picture, "wb").close()
        self.png = os.path.join(self.tmp.name, "p.png")
        with open(self.png, "wb") as f:
            f.write(b"\x89PNG fake")
        self.calls = []

        def run_core(action, args, card_id):
            self.calls.append((action, dict(args)))
            if action == "paint_from_image" and args.get("mode") == "preview":
                pid = "s%d" % len(self.calls)
                return {"ai": {"ok": True, "stage": "preview", "summary": "预览"},
                        "ui": {"ok": True, "stage": "preview", "summary": "预览", "preview_id": pid,
                               "images": [{"path": self.png, "label": "compare"}, {"path": self.png, "label": "iso"}]}}
            if action in ("paint_from_image", "apply_preview"):
                return {"ai": {"ok": True, "stage": "done", "summary": "已写入", "step": "s9"},
                        "ui": {"ok": True, "stage": "done", "summary": "已写入", "step": "s9", "undoable": True,
                               "images": [{"path": self.png, "label": "compare"}]}}
            return {"ai": {"ok": True, "stage": "cancelled"}, "ui": {"ok": True, "stage": "cancelled"}}
        self.conv.run_core = run_core

    def tearDown(self):
        self.tmp.cleanup()

    def card(self):
        cards = [it for it in self.conv.items if it["kind"] == "action"]
        return cards[-1] if cards else {}

    def call(self, rid=1, **extra):
        args = dict({"image": self.picture}, **extra)
        th = threading.Thread(target=self.conv._tool_call_inner, args=(rid, {"tool": "paint_from_image", "arguments": args}), daemon=True)
        th.start()
        return th

    def press(self, decision, remember=False):
        self.assertTrue(wait_for(lambda: self.card().get("id") in self.conv.cards))
        self.conv.decide(self.card()["id"], decision, remember)

    def test_the_card_asks_and_a_preview_writes_only_on_apply(self):
        th = self.call()
        self.assertTrue(wait_for(lambda: self.card().get("status") == "asking"))
        self.press("preview")
        th.join(5)
        card = self.card()
        self.assertEqual("preview", card["status"])
        self.assertEqual(2, len(card["images"]))
        self.assertTrue(card["images"][0]["src"].startswith("data:image/png;base64,"))
        self.assertEqual("preview", self.calls[0][1]["mode"])
        answer = self.conv.client.answers[1]
        self.assertEqual("preview", answer["stage"])
        self.assertNotIn("preview_id", json.dumps(answer))          # only the user's Apply writes it
        self.conv.review(card["id"], "apply")
        self.assertTrue(wait_for(lambda: self.card()["status"] == "done"))
        self.assertEqual(("apply_preview", {"preview_id": "s1", "force": False}), self.calls[-1])
        self.assertTrue(self.card()["undoable"])
        note = self.conv._take_notes()
        self.assertTrue(note.startswith("[插件消息]") and "应用" in note)
        self.assertEqual("", self.conv._take_notes())

    def test_direct_writes_at_once(self):
        th = self.call()
        self.press("direct")
        th.join(5)
        self.assertEqual("direct", self.calls[0][1]["mode"])
        self.assertEqual("done", self.card()["status"])
        self.assertEqual("done", self.conv.client.answers[1]["stage"])

    def test_cancel_on_the_question_runs_nothing(self):
        th = self.call()
        self.press("cancel")
        th.join(5)
        self.assertEqual([], self.calls)
        self.assertEqual("declined", self.card()["status"])
        self.assertTrue(self.conv.client.answers[1]["declined"])

    def test_a_remembered_choice_is_not_asked_again_until_cleared(self):
        th = self.call()
        self.press("direct", remember=True)
        th.join(5)
        th = self.call(rid=2)
        th.join(5)
        self.assertEqual("done", self.card()["status"])
        self.assertTrue(self.card()["remembered"])
        self.assertEqual("direct", self.calls[-1][1]["mode"])
        self.conv.forget_mode()
        th = self.call(rid=3)
        self.assertTrue(wait_for(lambda: self.card().get("status") == "asking"))
        self.press("cancel")
        th.join(5)

    def test_modify_previews_again_and_tells_the_model(self):
        th = self.call()
        self.press("preview")
        th.join(5)
        first = self.card()
        self.conv.review(first["id"], "modify")
        self.assertEqual("modifying", first["status"])
        self.assertTrue(wait_for(lambda: ("discard_preview", {"preview_id": "s1"}) in self.calls))
        self.assertIn("修改", self.conv._take_notes())
        th = self.call(rid=2)       # the model calls again with the user's wishes: no question, a preview
        th.join(5)
        self.assertEqual("preview", self.card()["status"])
        self.assertNotEqual(first["id"], self.card()["id"])

    def test_a_newer_preview_replaces_one_waiting_for_review(self):
        th = self.call()
        self.press("preview")
        th.join(5)
        first = self.card()
        th = self.call(rid=2)
        self.press("preview")
        th.join(5)
        self.assertEqual("replaced", first["status"])
        self.assertTrue(wait_for(lambda: ("discard_preview", {"preview_id": "s1"}) in self.calls))
        self.conv.review(first["id"], "apply")       # a replaced card cannot be applied any more
        time.sleep(0.2)
        self.assertNotIn("apply_preview", [c[0] for c in self.calls])

    def test_cancel_on_the_preview_writes_nothing(self):
        th = self.call()
        self.press("preview")
        th.join(5)
        self.conv.review(self.card()["id"], "cancel")
        self.assertEqual("cancelled", self.card()["status"])
        self.assertTrue(wait_for(lambda: ("discard_preview", {"preview_id": "s1"}) in self.calls))
        self.assertNotIn("apply_preview", [c[0] for c in self.calls])

    def test_a_preview_finished_after_stop_is_told_with_the_next_message(self):
        gate = threading.Event()
        inner = self.conv.run_core

        def slow(action, args, card_id):
            if action == "paint_from_image":
                gate.wait(5)
            return inner(action, args, card_id)
        self.conv.run_core = slow
        self.conv.client.interrupt = lambda thread, turn: None
        self.conv.thread_id, self.conv.turn_id, self.conv.busy = "t", "u", True
        th = self.call()
        self.press("preview")
        self.assertTrue(wait_for(lambda: self.card().get("status") == "running"))
        self.conv.stop()                      # the user presses Stop while the core works
        self.conv.busy = False
        gate.set()
        th.join(5)
        self.assertEqual("preview", self.card()["status"])
        note = self.conv._take_notes()
        self.assertIn("效果图已经出来了", note)
        self.assertIn("不要再调用一次", note)
        self.assertEqual("", self.conv._take_notes())   # told once
        # a preview the user already decided on is not told as waiting
        self.conv.notes.append(("late_preview", dict(self.card(), status="cancelled"), ""))
        self.assertEqual("", self.conv._take_notes())

    def test_a_click_on_a_picture_asks_the_app_to_show_the_items_pictures(self):
        shown = []
        ctx = types.SimpleNamespace(text=lambda key: {"@img_compare": "对比图", "@img_iso": "斜视", "@img_attached": "你发的图"}.get(key, key),
                                    ui=types.SimpleNamespace(show_images=lambda paths, index, titles: shown.append((paths, index, titles))))
        th = self.call()
        self.press("preview")
        th.join(5)
        card = self.card()
        self.assertEqual([self.png, self.png], [p["path"] for p in card["images"]])
        self.conv.view_images(ctx, card["id"], 1)
        self.assertEqual(([self.png, self.png], 1, ["对比图", "斜视"]), shown[-1])
        # the user's own pictures: the copies saved in the conversation's folder (the plugin's data folder)
        self.conv._start_turn = lambda text, pictures: None
        self.conv.send_files("看图", [self.png, self.png])
        user = [it for it in self.conv.items if it["kind"] == "user"][-1]
        self.conv.view_images(ctx, user["id"], 5)
        paths, index, titles = shown[-1]
        self.assertEqual(2, len(paths))
        self.assertTrue(all(p.startswith(self.conv.folder) for p in paths))
        self.assertEqual((1, ["你发的图 1", "你发的图 2"]), (index, titles))


class AutoReplyTests(unittest.TestCase):
    """dev-overrides auto_reply (D-PLG-006 22.3): a turn that ends with the assistant asking gets the given answer, at most
    max times; a statement, a stopped turn or no override gets none."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app = FakeApp(self.tmp.name)
        self.conv = main.Conversation(self.app, "w")
        self.sent = []
        self.conv.send = lambda text, images: self.sent.append(text)

    def tearDown(self):
        self.tmp.cleanup()

    def end_turn(self, answer):
        self.conv.turn_serial += 1
        self.conv.turn_from = len(self.conv.items)
        self.conv.stream("agent", answer)
        self.conv.close_stream()
        self.conv._auto_reply()

    def test_a_question_gets_the_answer(self):
        self.app.overrides = {"auto_reply": {"text": "直接改，不用问。", "max": 2, "delay": 0}}
        self.end_turn("照片里的绿色没有耗材。要把 1 号换成绿色吗？")
        self.assertTrue(wait_for(lambda: self.sent == ["直接改，不用问。"]))
        self.end_turn("Shall I change filament 1 to green?")
        self.assertTrue(wait_for(lambda: len(self.sent) == 2))
        self.end_turn("Which one?")                                    # max reached
        self.end_turn("还要改吗？")
        self.assertFalse(wait_for(lambda: len(self.sent) > 2, timeout=0.3))

    def test_no_reply_to_a_statement_a_stop_or_without_the_override(self):
        self.end_turn("要改吗？")                                       # no override
        self.app.overrides = {"auto_reply": "Yes, go ahead."}
        self.end_turn("Done: the preview is on the card.")
        self.conv.stopped_serial = self.conv.turn_serial + 1
        self.end_turn("Shall I go on?")                                 # the user stopped this turn
        self.assertFalse(wait_for(lambda: self.sent, timeout=1.5))


class ProgressTests(unittest.TestCase):
    """The core's progress notices reach the card as they come (stage and fraction), and the result is on the card
    before the model gets its answer (it once sat at 5 %)."""

    def test_progress_and_result_reach_the_card_before_the_model(self):
        order = []

        class Proc:
            pid = 0

            def poll(self):
                return None

        class FakeCore:
            def __init__(self, *a, **k):
                self.proc = Proc()
                self.on_progress = None

            def tool(self, action, args, *a, **k):
                for stage, f in (("prepare", 0.01), ("register", 0.3), ("register", 0.6), ("verify", 0.8), ("render", 0.9)):
                    self.on_progress(f, stage)
                return {"ai": {"ok": True, "stage": "preview", "summary": "预览"},
                        "ui": {"ok": True, "stage": "preview", "summary": "预览", "preview_id": "s1", "images": []}}

        with tempfile.TemporaryDirectory() as tmp:
            app = FakeApp(tmp)
            app.core_exe = lambda: "core.exe"
            app.overrides = {"auto_mode": "preview", "auto_confirm": 0}
            conv = main.Conversation(app, "w")
            client = FakeClient()
            client.respond = lambda rid, result: order.append("answer")
            conv.client = client
            patch = conv.patch

            def patched(item_id, **fields):
                if fields.get("status") == "preview":
                    order.append("card")
                patch(item_id, **fields)
            conv.patch = patched
            picture = os.path.join(conv.folder, "picture-1.png")
            open(picture, "wb").close()
            real = main.actions.Core
            main.actions.Core = FakeCore
            try:
                conv._tool_call_inner(1, {"tool": "paint_from_image", "arguments": {"image": picture}})
            finally:
                main.actions.Core = real
            seen = []
            while not conv.outbox.empty():
                m = conv.outbox.get()
                if m.get("type") == "patch":
                    f = m["fields"]
                    if f.get("stage"):
                        seen.append((f["stage"], f["progress"]))
            self.assertEqual([("prepare", 0.01), ("register", 0.3), ("register", 0.6), ("verify", 0.8), ("render", 0.9)], seen)
            self.assertEqual(["card", "answer"], order)


SCENE = {"objects": [{"index": 0, "name": "1.stl", "plate": 0, "parts": 1}, {"index": 1, "name": "cup.stl", "plate": 1, "parts": 2}],
         "selected": [1]}


class ModelListTests(FlowTests.__bases__[0]):
    """D-PLG-006 18.1, 18.2: the list follows the 3D selection, the tools work on it, a model that cannot be done says so."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conv = main.Conversation(FakeApp(self.tmp.name), "w")
        self.conv.client = FakeClient()
        self.calls = []

        def run_core(action, args, card_id):
            self.calls.append((action, dict(args)))
            if action == "resize_keep_walls":
                return {"ai": {"ok": False, "error": "solid_model", "ask": "这个模型是实心的", "unsuitable": True, "hint": "pick another"},
                        "ui": {"ok": False, "error": {"code": "solid_model", "message": "solid"}, "ask": "这个模型是实心的", "unsuitable": True}}
            return {"ai": {"ok": True, "summary": "ok"}, "ui": {"ok": True, "stage": "done", "summary": "ok"}}
        self.conv.run_core = run_core

    def tearDown(self):
        self.tmp.cleanup()

    def test_the_scene_goes_to_the_page_and_into_each_message(self):
        self.conv.set_scene(SCENE)
        msgs = []
        while not self.conv.outbox.empty():
            msgs.append(self.conv.outbox.get())
        self.assertEqual({"type": "scene", "scene": SCENE}, msgs[-1])
        self.assertEqual(SCENE, self.conv.snapshot()["scene"])
        self.assertEqual(1, self.conv.current_object())
        self.assertEqual("[当前模型] 对象 1「cup.stl」（盘 2）\n", self.conv.current_line())
        # the size measured when the message goes out (the user may have undone things in the app since the last answer)
        sized = {"objects": [dict(SCENE["objects"][1], size=[78.4, 78.4, 60.0])], "selected": [1]}
        self.conv.set_scene(sized)
        self.assertEqual("[当前模型] 对象 1「cup.stl」（盘 2），现在 78.4×78.4×60 mm（以这个为准）\n", self.conv.current_line())
        self.conv.set_scene(dict(SCENE, selected=[0, 1]))
        self.assertIsNone(self.conv.current_object())
        self.assertIn("选中了 2 个模型", self.conv.current_line())
        self.conv.set_scene({"objects": [], "selected": []})
        self.assertIn("没有模型", self.conv.current_line())

    def test_tools_work_on_the_selected_model(self):
        self.conv.set_scene(SCENE)
        self.conv.remembered = "direct"
        th = threading.Thread(target=self.conv._tool_call_inner, args=(1, {"tool": "find_regions", "arguments": {}}), daemon=True)
        th.start(); th.join(5)
        self.assertEqual(("find_regions", {"object": 1}), self.calls[-1])
        th = threading.Thread(target=self.conv._tool_call_inner, args=(2, {"tool": "resize", "arguments": {"object": 0, "factor": 2}}), daemon=True)
        th.start(); th.join(5)
        self.assertEqual(0, self.calls[-1][1]["object"])                     # the model named one wins
        th = threading.Thread(target=self.conv._tool_call_inner, args=(3, {"tool": "tune_params", "arguments": {"intents": ["faster"]}}), daemon=True)
        th.start(); th.join(5)
        self.assertNotIn("object", self.calls[-1][1])                       # settings for the whole project stay so

    def test_a_model_that_cannot_be_done_says_so_and_points_at_the_list(self):
        self.conv.set_scene(SCENE)
        self.conv.remembered = "direct"
        th = threading.Thread(target=self.conv._tool_call_inner, args=(1, {"tool": "resize_keep_walls", "arguments": {"target_mm": 50}}), daemon=True)
        th.start(); th.join(5)
        card = [it for it in self.conv.items if it["kind"] == "action"][-1]
        self.assertEqual("failed", card["status"])
        self.assertEqual("pick_other_model", card["hint"])
        self.assertEqual("这个模型是实心的", card["ask"])
        self.assertEqual("", card["summary"])                               # not the core's English message
        self.assertTrue(self.conv.client.answers[1]["unsuitable"])

    def test_the_list_selects_in_the_app(self):
        runs = []
        exe = os.path.join(self.tmp.name, "slicer-cli.exe")
        open(exe, "w").close()
        self.conv.app.info.update(slicer_cli=exe, data_root="D:/data")
        real = main.subprocess.run
        main.subprocess.run = lambda argv, **kw: runs.append(argv) or types.SimpleNamespace(returncode=0, stdout=b"")
        try:
            self.conv.pick(1)
            self.assertTrue(wait_for(lambda: runs))
        finally:
            main.subprocess.run = real
        self.assertEqual([exe, "--data-dir", "D:/data", "selection", "set", "--object", "1", "--session", "w"], runs[0])

    def test_a_refused_choice_puts_the_list_back(self):
        exe = os.path.join(self.tmp.name, "slicer-cli.exe")
        open(exe, "w").close()
        self.conv.app.info.update(slicer_cli=exe, data_root="D:/data")
        self.conv.set_scene(SCENE)
        while not self.conv.outbox.empty():
            self.conv.outbox.get()
        real = main.subprocess.run
        main.subprocess.run = lambda argv, **kw: types.SimpleNamespace(returncode=5, stdout=b"not_in_prepare")
        try:
            self.conv.pick(0)
            self.assertTrue(wait_for(lambda: not self.conv.outbox.empty()))
        finally:
            main.subprocess.run = real
        self.assertEqual({"type": "scene", "scene": SCENE}, self.conv.outbox.get())

    def test_paint_regions_keeps_the_model_of_its_regions(self):
        self.conv.set_scene(SCENE)
        self.conv.remembered = "direct"
        th = threading.Thread(target=self.conv._tool_call_inner, args=(1, {"tool": "paint_regions", "arguments": {"paint": [{"regions": [8], "filament": 2}]}}), daemon=True)
        th.start(); th.join(5)
        self.assertNotIn("object", self.calls[-1][1])


class LimitTests(unittest.TestCase):
    """D-PLG-006 18.3: Codex's error, turn/completed and account/rateLimits/updated messages as the app-server sends them."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conv = main.Conversation(FakeApp(self.tmp.name), "w")
        self.conv.client = None
        self.conv.model_name = "gpt-6.2-sol"

    def tearDown(self):
        self.tmp.cleanup()

    def limit_items(self):
        return [it for it in self.conv.items if it["kind"] == "limit"]

    def test_usage_limit_with_the_reset_time_once_per_turn(self):
        reset = 1765400000
        self.conv._on_notice("account/rateLimits/updated", {"rateLimits": {"primary": {"usedPercent": 100, "windowDurationMins": 300, "resetsAt": reset},
                                                                          "secondary": {"usedPercent": 40, "resetsAt": reset + 86400}}})
        self.conv._on_notice("account/rateLimits/updated", {"rateLimits": {"secondary": {"usedPercent": 41}, "planType": None}})
        err = {"message": "You've hit your usage limit.", "codexErrorInfo": "usageLimitExceeded"}
        self.conv._on_notice("error", {"error": err, "willRetry": False, "threadId": "t", "turnId": "u"})
        self.conv._on_notice("turn/completed", {"turn": {"id": "u", "status": "failed", "error": err}})
        items = self.limit_items()
        self.assertEqual(1, len(items))
        self.assertEqual("usage", items[0]["reason"])
        self.assertEqual(reset, items[0]["resets_at"])
        self.assertEqual([], [it for it in self.conv.items if it["kind"] == "error"])

    def test_a_retried_error_shows_nothing(self):
        self.conv._on_notice("error", {"error": {"message": "slow down", "codexErrorInfo": "rateLimitExceeded"}, "willRetry": True})
        self.assertEqual([], self.conv.items)

    def test_model_not_found_names_the_model(self):
        self.conv._on_notice("turn/completed", {"turn": {"status": "failed", "error": {"message": "The model gpt-6.2-sol does not exist",
                                                                                         "codexErrorInfo": "modelNotFound"}}})
        item = self.limit_items()[0]
        self.assertEqual(("model", "gpt-6.2-sol", None), (item["reason"], item["model"], item["resets_at"]))

    def test_network_codes_are_objects_and_other_errors_stay_plain(self):
        self.conv._on_notice("error", {"error": {"message": "x", "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 502}}}, "willRetry": False})
        self.assertEqual("network", self.limit_items()[0]["reason"])
        self.conv.turn_serial += 1
        self.conv._on_notice("error", {"error": {"message": "boom", "codexErrorInfo": "badRequest"}, "willRetry": False})
        self.assertEqual({"kind": "error", "code": "badRequest", "text": "boom"}, {k: self.conv.items[-1][k] for k in ("kind", "code", "text")})

    def test_the_reset_time_is_asked_for_when_unknown(self):
        asked = []

        class Client:
            closed = False

            def request(self, method, params, timeout=60):
                asked.append(method)
                return {"rateLimits": {"primary": {"usedPercent": 100, "resetsAt": 1765400123000}}}
        self.conv.client = Client()
        self.conv._on_notice("error", {"error": {"message": "limit", "codexErrorInfo": "rateLimitExceeded"}, "willRetry": False})
        self.assertTrue(wait_for(lambda: self.limit_items()[0].get("resets_at")))   # asked on another thread, then the card
        self.assertEqual(["account/rateLimits/read"], asked)
        self.assertEqual(1765400123, self.limit_items()[0]["resets_at"])     # milliseconds read as seconds


if __name__ == "__main__":
    unittest.main()
