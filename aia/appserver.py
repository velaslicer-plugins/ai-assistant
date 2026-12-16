"""A client of `codex app-server`: Codex's own protocol, JSON-RPC 2.0 without the "jsonrpc" field, one message
per line on the process's stdin / stdout. This is how the official editor extensions talk to Codex; no Node.js, no adapter.

The protocol belongs to the Codex version that serves it (no promise across versions), so the plugin uses only versions it
was tested with (detect.TESTED_CODEX).

Callbacks run on the reader thread and must not block: on_notice(method, params) for notifications, on_request(id, method,
params) for server requests (answer later with respond / respond_error), on_exit(code, stderr_tail).
"""

import itertools
import json
import os
import subprocess
import threading

CLIENT_INFO = {"name": "slicer_ai_assistant", "title": "Slicer AI assistant", "version": "0.2.0"}


class AppServerError(Exception):
    def __init__(self, code, message, data=None):
        super().__init__(message)
        self.code = code
        self.data = data


class Client:
    def __init__(self, argv, env, cwd, on_notice, on_request, on_exit, log=None, creationflags=0):
        self._log = log or (lambda text: None)
        self._on_notice = on_notice
        self._on_request = on_request
        self._on_exit = on_exit
        self._ids = itertools.count(1)
        self._pending = {}
        self._lock = threading.Lock()
        self._write = threading.Lock()
        self._stderr = []
        self.closed = False
        self.proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, cwd=cwd,
                                     creationflags=creationflags, start_new_session=os.name != "nt")
        threading.Thread(target=self._read, name="codex-read", daemon=True).start()
        threading.Thread(target=self._read_stderr, name="codex-stderr", daemon=True).start()

    # ------------------------------------------------------------------ sending

    def _send(self, obj):
        data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        with self._write:
            if self.closed:
                raise AppServerError(-32000, "codex has stopped")
            try:
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
            except OSError as ex:
                raise AppServerError(-32000, "codex has stopped: %s" % ex)

    def request(self, method, params, timeout=60):
        rid = next(self._ids)
        done = threading.Event()
        slot = {"event": done}
        with self._lock:
            self._pending[rid] = slot
        self._send({"id": rid, "method": method, "params": params})
        if not done.wait(timeout):
            with self._lock:
                self._pending.pop(rid, None)
            raise AppServerError(-32001, "%s timed out" % method)
        if "error" in slot:
            e = slot["error"] or {}
            raise AppServerError(e.get("code", -32000), e.get("message", "error"), e.get("data"))
        return slot.get("result")

    def notify(self, method, params=None):
        msg = {"method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg)

    def respond(self, rid, result):
        self._send({"id": rid, "result": result})

    def respond_error(self, rid, code, message):
        self._send({"id": rid, "error": {"code": code, "message": message}})

    # ------------------------------------------------------------------ calls the shell uses

    def initialize(self):
        result = self.request("initialize", {"clientInfo": CLIENT_INFO, "capabilities": {"experimentalApi": True, "requestAttestation": False}})
        self.notify("initialized")
        return result

    def account(self):
        return self.request("account/read", {"refreshToken": False})

    def login_chatgpt(self):
        """{"type": "chatgpt", "loginId", "authUrl"}: the client opens authUrl; account/login/completed follows."""
        return self.request("account/login/start", {"type": "chatgpt"})

    def models(self):
        found, cursor = [], None
        for _ in range(10):
            params = {"includeHidden": False, "limit": 100}
            if cursor:
                params["cursor"] = cursor
            page = self.request("model/list", params) or {}
            found += page.get("data") or []
            cursor = page.get("nextCursor")
            if not cursor:
                break
        return found

    def start_thread(self, params):
        return self.request("thread/start", params, timeout=120)

    def start_turn(self, params):
        return self.request("turn/start", params, timeout=120)

    def interrupt(self, thread_id, turn_id):
        return self.request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id or ""}, timeout=15)

    # ------------------------------------------------------------------ reading

    def _read(self):
        try:
            for line in self.proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    self._log("codex: not JSON: %r" % line[:200])
                    continue
                try:
                    self._dispatch(msg)
                except Exception as ex:   # a callback failure must not stop the reader
                    self._log("codex: handler failed: %r" % (ex,))
        finally:
            self.closed = True
            code = self.proc.wait()
            with self._lock:
                pending = list(self._pending.values())
                self._pending.clear()
            for slot in pending:
                slot["error"] = {"code": -32000, "message": "codex has stopped"}
                slot["event"].set()
            self._on_exit(code, "".join(self._stderr[-30:]))

    def _read_stderr(self):
        for line in self.proc.stderr:
            text = line.decode("utf-8", "replace")
            self._stderr.append(text)
            del self._stderr[:-60]

    def _dispatch(self, msg):
        method = msg.get("method")
        if method is None and "id" in msg:
            with self._lock:
                slot = self._pending.pop(msg["id"], None)
            if slot is not None:
                if "error" in msg:
                    slot["error"] = msg["error"]
                else:
                    slot["result"] = msg.get("result")
                slot["event"].set()
            return
        if "id" in msg:
            self._on_request(msg["id"], method, msg.get("params") or {})
        else:
            self._on_notice(method, msg.get("params") or {})

    def stop(self):
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(3)
        except subprocess.TimeoutExpired:
            self.proc.kill()
