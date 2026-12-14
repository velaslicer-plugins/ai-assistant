"""The streamed reply reaches the page once (run: python -I plugins-src/ai-assistant/tests/test_stream.py)."""

import importlib
import os
import queue
import sys
import tempfile
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGINS = os.path.join(HERE, "..", "..")


def _load_main():
    """main.py as the app loads it (a package), with the app's slicer module stubbed."""
    slicer = types.ModuleType("slicer")
    slicer.Failure = type("Failure", (Exception,), {})
    ui = types.ModuleType("slicer.ui")
    ui.popup = lambda *a, **k: (lambda c: c)
    ui.viewport_button = lambda *a, **k: (lambda c: c)
    slicer.ui = ui
    sys.modules.setdefault("slicer", slicer)
    sys.modules.setdefault("slicer.ui", ui)
    package = types.ModuleType("ai_assistant")
    package.__path__ = [os.path.join(PLUGINS, "ai-assistant")]
    sys.modules["ai_assistant"] = package
    return importlib.import_module("ai_assistant.main")


class StreamTests(unittest.TestCase):
    def test_deltas_queued_before_the_page_reads_the_item_are_not_shown_twice(self):
        main = _load_main()
        with tempfile.TemporaryDirectory() as data:
            conv = main.Conversation(types.SimpleNamespace(data_dir=data), "w")
            for delta in ("已", "按参考图", "完成分", "色"):
                conv.stream("agent", delta)
            # the page's side (chat.html): item adds, append extends
            page = {}
            while True:
                try:
                    msg = conv.outbox.get_nowait()
                except queue.Empty:
                    break
                if msg["type"] == "item":
                    page[msg["item"]["id"]] = dict(msg["item"])
                elif msg["type"] == "append":
                    page[msg["id"]]["text"] += msg["text"]
            self.assertEqual(["已按参考图完成分色"], [i["text"] for i in page.values()])
            self.assertEqual("已按参考图完成分色", conv.items[-1]["text"])


if __name__ == "__main__":
    unittest.main()
