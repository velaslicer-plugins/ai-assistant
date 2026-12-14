"""on_unload ends every chat's Codex and core processes (run: python -I plugins-src/ai-assistant/tests/test_unload.py)."""

import os
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_stream import _load_main  # noqa: E402

main = _load_main()
from ai_assistant.aia import actions, appserver, jobs  # noqa: E402

# Ends when its stdin closes (as codex app-server does).
POLITE = "import sys\nsys.stdin.buffer.read()\n"
# Never ends by itself: ignores stdin.
STUBBORN = "import time\ntime.sleep(120)\n"


def child(script):
    return [sys.executable, "-I", "-c", script]


class UnloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app = main.Assistant()
        self.app.data_dir = self.tmp.name
        self.started = []

    def tearDown(self):
        for proc in self.started:
            if proc.poll() is None:
                proc.kill()
                proc.wait(5)
        self.tmp.cleanup()

    def chat(self, workspace, script):
        conv = self.app.conversation(workspace)
        client = appserver.Client(child(script), dict(os.environ), conv.folder, lambda m, p: None, lambda i, m, p: None,
                                  lambda code, err: None)
        job = jobs.Job()
        job.add(client.proc.pid)
        conv.client, conv.job = client, job
        self.started.append(client.proc)
        return conv, client.proc

    def test_on_unload_ends_the_processes_of_every_chat(self):
        _, first = self.chat("a", POLITE)
        _, second = self.chat("b", POLITE)
        app, main.APP = main.APP, self.app
        try:
            main.on_unload()
        finally:
            main.APP = app
        first.wait(5)
        second.wait(5)
        self.assertIsNotNone(first.poll())
        self.assertIsNotNone(second.poll())
        self.assertEqual({}, self.app.conversations)

    def test_a_process_that_ignores_stop_is_killed_after_the_wait(self):
        conv, proc = self.chat("a", STUBBORN)
        # a core that does not answer its shutdown either: outside the job too, so only the direct kill ends it
        core = actions.Core.__new__(actions.Core)
        core.proc = subprocess.Popen(child(STUBBORN), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        core.call = lambda *a, **k: time.sleep(30)
        conv.core = core
        self.started.append(core.proc)
        began = time.monotonic()
        self.app.shutdown(wait=0.5)
        self.assertLess(time.monotonic() - began, 3.0)
        proc.wait(5)
        core.proc.wait(5)
        self.assertIsNotNone(proc.poll())
        self.assertIsNotNone(core.proc.poll())

    def test_nothing_starts_after_unload(self):
        self.app.shutdown(wait=0.1)
        conv = self.app.conversation("late")
        self.app.overrides = {"core_exe": sys.executable}
        answer = conv.run_core("set_colour", {}, None)
        self.assertEqual("core_stopped", answer["error"]["code"])
        with self.assertRaises(main.Need):
            conv.start_client()

    def test_a_job_is_killed_once_when_two_threads_ask(self):
        job = jobs.Job()
        proc = subprocess.Popen(child(STUBBORN))
        self.started.append(proc)
        job.add(proc.pid)
        job.kill()
        job.kill()
        proc.wait(5)
        self.assertIsNone(job.handle)


if __name__ == "__main__":
    unittest.main()
