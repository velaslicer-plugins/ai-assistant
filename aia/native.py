"""The plugin's own agent loop for the providers Codex cannot serve (D-PLG-006 30.1): an OpenAI-compatible endpoint (Chat
Completions, aia/openai_chat.py) or Claude / an Anthropic-compatible endpoint (Messages, aia/claude.py).

NativeClient has the calls and callbacks of aia/appserver.Client that the shell uses, and sends the same notifications and
server requests as Codex's app-server: item/agentMessage/delta, item/reasoning/textDelta, turn/started, turn/completed (status
completed / interrupted / failed with a TurnError) and the item/tool/call request answered with respond(rid, {"contentItems",
"success"}). So the conversation, its action cards, the core and actions.TOOLS are one layer for every provider; only the
wire format differs.

Capabilities: a model known not to see pictures gets none (a note instead), a model known to have no tool calling gets no
tools; unknown ones get both and the provider's answer decides.
"""

import base64
import itertools
import json
import os
import threading
import uuid

from . import claude, openai_chat, providers
from .appserver import AppServerError

MAX_STEPS = 40                       # model answers (with tool calls) in one turn
CLAUDE_MAX_IMAGE = 5 * 1024 * 1024   # the Messages API's limit per picture
OTHER_MAX_IMAGE = 20 * 1024 * 1024
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif"}
MODEL_COPY = ".model.jpg"            # beside a user's picture: the smaller copy the page made for the AI model (main.py send)


class Notice(Exception):
    """The turn ends with a provider card instead of an error line: code (provider_notice codes of the page), text."""

    def __init__(self, code, text=""):
        super().__init__(code)
        self.code = code
        self.text = text


class Failed(Exception):
    """The turn failed with a TurnError {"message", "codexErrorInfo"} (the cards of aia/limits.py)."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def _data_url(url):
    """(mime, base64 data) of a data URL, else (None, None)."""
    head, _, b64 = str(url or "").partition(",")
    if not head.startswith("data:") or ";base64" not in head:
        return None, None
    return head[5:].split(";")[0], b64


def _picture(path, limit):
    """(mime, base64) of a picture file for the model: its smaller copy when the page made one; None when too large / unknown."""
    copy = path + MODEL_COPY
    if os.path.isfile(copy):
        path = copy
    mime = IMAGE_TYPES.get(os.path.splitext(path)[1].lower())
    if not mime or not os.path.isfile(path) or os.path.getsize(path) > limit:
        return None
    with open(path, "rb") as f:
        return mime, base64.b64encode(f.read()).decode()


class Turn:
    """One turn: its own Stop (cancel), the request running now (Handle) and its copy of the history. The copy becomes
    the conversation's history when the turn ends (also a stopped one, at a consistent point), unless a newer turn
    started in the meantime; a failed turn leaves the history as it was (a refused picture is not sent again)."""

    def __init__(self, turn_id, history, generation):
        self.id = turn_id
        self.cancel = threading.Event()
        self.handle = None
        self.hist = list(history)
        self.generation = generation
        self.reported = False      # turn/completed sent (Stop sends it at once; the worker then stays silent)


class NativeClient:
    native = True
    proc = None

    def __init__(self, cfg, key, on_notice, on_request, on_exit, log=None, endpoint=None, known=None):
        """known: the provider's model list the app already has (providers.entry), so what each model can do is known to
        a new chat without asking the provider again."""
        self.cfg = cfg
        self.key = key or ""
        self._on_notice = on_notice
        self._on_request = on_request
        self._on_exit = on_exit
        self._log = log or (lambda text: None)
        self.kind = cfg["kind"]
        if endpoint is not None:
            self.endpoint = endpoint
        elif self.kind == "anthropic":
            self.endpoint = claude.Endpoint(cfg["base_url"], cfg.get("auth") or "api_key", self.key, log=self._log)
        else:
            self.endpoint = openai_chat.Endpoint(cfg["base_url"], self.key)
        self.closed = False
        self.history = []
        self.caps = {}
        self._learn(known or [])
        self.model = cfg.get("model") or ""
        self.effort = ""          # the reasoning effort the user chose for the model ("" = the model's own default / not sent)
        self.instructions = ""
        self.tools = []
        self.thread_id = None
        self.turn = None
        self._generation = 0
        self._ids = itertools.count(1)
        self._pending = {}
        self._lock = threading.Lock()

    def _learn(self, entries):
        for e in entries:
            if isinstance(e, dict) and e.get("id"):
                self.caps[e["id"]] = {"vision": e.get("vision"), "tools": e.get("tools")}
                if self.kind == "anthropic" and hasattr(self.endpoint, "caps"):
                    known = self.endpoint.caps.setdefault(e["id"], {})
                    known.setdefault("effort", bool(e.get("efforts") or e.get("effort")))
                    if e.get("efforts"):
                        known.setdefault("levels", tuple(e["efforts"]))

    # ------------------------------------------------------------------ the calls of appserver.Client

    def initialize(self):
        return {}

    def account(self):
        return {"account": {"type": "apiKey"}, "requiresOpenaiAuth": False}

    def login_chatgpt(self):
        raise AppServerError(-32601, "sign-in is set up in the plugin's settings for this provider")

    def models(self):
        """The provider's models as the settings' list (providers.entry); raises AppServerError when it does not answer."""
        try:
            entries = self.endpoint.list_models(self.cfg["id"])
        except openai_chat.HttpError as ex:
            raise AppServerError(-32000, ex.message)
        except Exception as ex:   # noqa: BLE001 - SDK errors
            raise AppServerError(-32000, claude.error_info(ex, self.key)[2])
        self._learn(entries)
        return entries

    def caps_of(self, model):
        return self.caps.get(model) or providers.guess(self.cfg["id"], model, self.cfg.get("base_url", ""))

    def start_thread(self, params):
        self.model = params.get("model") or self.model
        self.instructions = params.get("baseInstructions") or ""
        self.tools = params.get("dynamicTools") or []
        self.thread_id = uuid.uuid4().hex
        self.history = []
        if "effort" in params:
            self.effort = params.get("effort") or ""
        return {"thread": {"id": self.thread_id}, "model": self.model, "reasoningEffort": self.effective_effort()}

    def effective_effort(self):
        """The effort the requests carry now (D-PLG-006 31): Claude output_config.effort (the choice, else the model's own
        default; only where the endpoint and model take it), OpenAI-compatible reasoning_effort (only a chosen level the
        model is known to take); "" when none is sent."""
        if self.kind == "anthropic":
            if not self.endpoint.sets_effort(self.model):
                return ""
            levels = self.endpoint.levels(self.model) if hasattr(self.endpoint, "levels") else providers.CLAUDE_LEVELS
            return self.effort if self.effort in levels else providers.claude_default(self.model, levels)
        levels = providers.openai_levels(self.cfg["id"], self.model, self.cfg.get("base_url", ""))
        return self.effort if self.effort in levels else ""

    def start_turn(self, params):
        if self.closed:
            raise AppServerError(-32000, "the assistant has stopped")
        with self._lock:
            if self.turn is not None and not self.turn.reported:
                raise AppServerError(-32000, "a turn is running")
            if params.get("model"):
                self.model = params["model"]
            if "effort" in params:
                self.effort = params.get("effort") or ""
            self._generation += 1
            turn = self.turn = Turn(uuid.uuid4().hex[:12], self.history, self._generation)
        threading.Thread(target=self._run, args=(turn, params.get("input") or []), name="ai-native-turn", daemon=True).start()
        return {"turn": {"id": turn.id}}

    def interrupt(self, thread_id, turn_id):
        """Stop: the running request is closed (also one still waiting for its answer) and the turn is reported as
        interrupted at once, so the chat is free again; the worker ends on its own and stays silent."""
        with self._lock:
            turn = self.turn
            waiting = list(self._pending.values())
        for slot in waiting:
            slot["event"].set()
        if turn is None:
            return {}
        turn.cancel.set()
        handle = turn.handle          # read once: the worker clears it when its request ends
        if handle is not None:
            handle.close()
        self._complete(turn, "interrupted", None)
        return {}

    def respond(self, rid, result):
        with self._lock:
            slot = self._pending.get(rid)
        if slot is not None:
            slot["result"] = result
            slot["event"].set()

    def respond_error(self, rid, code, message):
        self.respond(rid, {"contentItems": [{"type": "inputText", "text": json.dumps({"ok": False, "error": message})}], "success": False})

    def request(self, method, params=None, timeout=60):
        if method == "account/rateLimits/read":
            return {"rateLimits": {}}
        raise AppServerError(-32601, "%s is not available for this provider" % method)

    def notify(self, method, params=None):
        pass

    def stop(self):
        """The chat drops this client (new chat, other settings, unload): Stop, and nothing more is reported (closed first:
        not even the interrupted turn's end, which could reach the chat's next turn)."""
        self.closed = True
        self.interrupt(self.thread_id, None)

    # ------------------------------------------------------------------ the turn

    def _notice(self, turn, method, params):
        """A notification of this turn, unless it was stopped or the client was dropped."""
        if not self.closed and not turn.cancel.is_set():
            self._on_notice(method, params)

    def _complete(self, turn, status, error):
        with self._lock:
            if turn.reported:
                return
            turn.reported = True
        if not self.closed:
            self._on_notice("turn/completed", {"turn": {"id": turn.id, "status": status, "error": error}})

    def _commit(self, turn):
        """The turn's history becomes the conversation's (not when a newer turn started meanwhile)."""
        with self._lock:
            if turn.generation == self._generation:
                self.history = turn.hist

    def _run(self, turn, blocks):
        self._notice(turn, "turn/started", {"turn": {"id": turn.id}})
        status, error, commit = "completed", None, True
        try:
            if not self.model:
                raise Notice("no_model")
            if self.kind == "anthropic":
                self._claude_turn(turn, blocks)
            else:
                self._openai_turn(turn, blocks)
            if turn.cancel.is_set():
                status = "interrupted"
        except Notice as ex:
            # what the model did so far stays when it only ran long; a refused or rejected request is not kept
            commit = turn.cancel.is_set() or ex.code in ("truncated", "too_many_steps")
            # a rejected picture / tool request is not remembered as "cannot": one bad picture must not switch it off
            self._notice(turn, "vela/notice", {"code": ex.code, "text": ex.text})
        except Failed as ex:
            commit = turn.cancel.is_set()
            if turn.cancel.is_set():
                status = "interrupted"
            else:
                status, error = "failed", {"message": ex.message, "codexErrorInfo": ex.code}
        except Exception as ex:   # noqa: BLE001 - never leaves the turn hanging
            commit = turn.cancel.is_set()
            if turn.cancel.is_set():
                status = "interrupted"
            else:
                self._log("native turn failed: %s" % type(ex).__name__)
                status, error = "failed", {"message": openai_chat._scrub(str(ex), self.key)[:300], "codexErrorInfo": None}
        if commit:
            self._commit(turn)
        self._complete(turn, status, error)

    def _request(self, turn, call):
        """One request of the turn with its own handle (Stop closes it); None when stopped."""
        turn.handle = openai_chat.Handle(turn.cancel)
        try:
            return call(turn.handle)
        finally:
            turn.handle = None

    def _call_tool(self, turn, name, args, call_id):
        """One action through the conversation (its card, the core); the tool's answer {"contentItems", "success"}."""
        rid = "native-%d" % next(self._ids)
        slot = {"event": threading.Event()}
        with self._lock:
            self._pending[rid] = slot
        try:
            if turn.cancel.is_set() or self.closed:   # checked after the slot is known to Stop
                return _declined("the user stopped this turn")
            self._on_request(rid, "item/tool/call", {"threadId": self.thread_id, "callId": call_id, "tool": name, "arguments": args})
            while not slot["event"].wait(0.5):
                if self.closed or turn.cancel.is_set():
                    break
            return slot.get("result") or _declined("the user stopped this turn")
        finally:
            with self._lock:
                self._pending.pop(rid, None)

    def _deltas(self, turn):
        item = uuid.uuid4().hex[:12]

        def text(t):
            if t:
                self._notice(turn, "item/agentMessage/delta", {"itemId": item, "delta": t})

        def thought(t):
            if t:
                self._notice(turn, "item/reasoning/textDelta", {"itemId": item, "delta": t})
        return text, thought

    @staticmethod
    def _split(blocks):
        """(text, [picture paths]) of a turn's input blocks (text / localImage)."""
        text = "\n".join(b.get("text") or "" for b in blocks if b.get("type") == "text")
        paths = [b.get("path") for b in blocks if b.get("type") == "localImage" and b.get("path")]
        return text, paths

    @staticmethod
    def _result_parts(result):
        """(text, [(mime, base64)], success) of a tool answer."""
        text, pics = [], []
        for item in (result or {}).get("contentItems") or []:
            if item.get("type") == "inputText":
                text.append(item.get("text") or "")
            elif item.get("type") == "inputImage":
                mime, b64 = _data_url(item.get("imageUrl"))
                if mime:
                    pics.append((mime, b64))
        return "\n".join(text), pics, bool((result or {}).get("success"))

    # ------------------------------------------------------------------ OpenAI-compatible (Chat Completions)

    def _openai_tools(self):
        return [{"type": "function", "function": {"name": t["name"], "description": t.get("description") or "",
                                                  "parameters": t.get("inputSchema") or {"type": "object", "properties": {}}}}
                for t in self.tools]

    def _openai_turn(self, turn, blocks):
        caps = self.caps_of(self.model)
        text, paths = self._split(blocks)
        parts, missing = [{"type": "text", "text": text}], 0
        for p in paths:
            pic = _picture(p, OTHER_MAX_IMAGE) if caps.get("vision") is not False else None
            if pic:
                parts.append({"type": "image_url", "image_url": {"url": "data:%s;base64,%s" % pic}})
            else:
                missing += 1
        if missing:
            parts[0]["text"] += "\n\n(%d attached picture(s) cannot be shown to you: this model does not take pictures.)" % missing
        turn.hist.append({"role": "user", "content": parts if len(parts) > 1 else parts[0]["text"]})
        turn_start = len(turn.hist)
        use_tools = bool(self.tools) and caps.get("tools") is not False
        for _ in range(MAX_STEPS):
            if turn.cancel.is_set():
                return
            msgs = [{"role": "system", "content": self.instructions}]
            for i, m in enumerate(turn.hist):
                if i < turn_start - 1 and "reasoning_content" in m:
                    m = {k: v for k, v in m.items() if k != "reasoning_content"}   # earlier turns: not sent again
                msgs.append(m)
            body = {"model": self.model, "messages": msgs}
            effort = self.effective_effort()
            if effort:
                body["reasoning_effort"] = effort
            if use_tools:
                body["tools"] = self._openai_tools()
            on_text, on_thought = self._deltas(turn)
            try:
                res = self._request(turn, lambda h: self.endpoint.chat(body, on_text, on_thought, h))
            except openai_chat.HttpError as ex:
                if turn.cancel.is_set():
                    return
                low = ex.message.lower()
                if use_tools and ex.status == 400 and "tool" in low and ("support" in low or "not" in low):
                    raise Notice("no_tools", ex.message)
                if ex.status == 400 and ("image" in low or "vision" in low or "multimodal" in low):
                    raise Notice("no_vision", ex.message)
                raise Failed(ex.code, ex.message)
            if res is None or turn.cancel.is_set():
                return
            assistant = {"role": "assistant", "content": res["content"] or None}
            calls = res["tool_calls"] if use_tools else []
            if calls:
                assistant["tool_calls"] = [{"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": c["arguments"] or "{}"}}
                                           for c in calls]
                for out, c in zip(assistant["tool_calls"], calls):
                    if c.get("extra"):
                        out["extra_content"] = c["extra"]   # Gemini's thought signature: sent back as it came (else HTTP 400)
            if res["reasoning"]:
                assistant["reasoning_content"] = res["reasoning"]   # DeepSeek's thinking: sent back within the turn
            if assistant["content"] is None and not calls:
                assistant["content"] = ""
            turn.hist.append(assistant)
            if not calls:
                if res["finish"] == "length":
                    raise Notice("truncated")
                return
            pictures = []
            for c in calls:
                try:
                    args = json.loads(c["arguments"] or "{}")
                    if not isinstance(args, dict):
                        raise ValueError("not an object")
                except ValueError:
                    result = _declined("the arguments were not valid JSON; call again with a JSON object")
                else:
                    result = self._call_tool(turn, c["name"], args, c["id"])
                rtext, pics, _ = self._result_parts(result)
                reply = {"role": "tool", "tool_call_id": c["id"], "content": rtext}
                if providers.is_gemini(self.cfg["id"], self.cfg.get("base_url", "")):
                    reply["name"] = c["name"]   # as in Gemini's own examples (its functionResponse carries the name)
                turn.hist.append(reply)
                pictures += pics
            if pictures:
                # a tool message carries text only: the pictures follow as the next user message
                if caps.get("vision") is False:
                    turn.hist.append({"role": "user", "content": "(The action returned %d picture(s); this model cannot see pictures.)" % len(pictures)})
                else:
                    turn.hist.append({"role": "user", "content": [{"type": "text", "text": "The pictures the action returned:"}] +
                                         [{"type": "image_url", "image_url": {"url": "data:%s;base64,%s" % p}} for p in pictures]})
        raise Notice("too_many_steps")

    # ------------------------------------------------------------------ Claude / Anthropic-compatible (Messages)

    def _claude_tools(self):
        return [{"name": t["name"], "description": t.get("description") or "",
                 "input_schema": t.get("inputSchema") or {"type": "object", "properties": {}}} for t in self.tools]

    @staticmethod
    def _claude_image(mime, b64):
        return {"type": "image", "source": {"type": "base64", "media_type": mime, "data": b64}}

    def _claude_turn(self, turn, blocks):
        caps = self.caps_of(self.model)
        text, paths = self._split(blocks)
        content, missing = [], 0
        for p in paths:
            pic = _picture(p, CLAUDE_MAX_IMAGE) if caps.get("vision") is not False else None
            if pic:
                content.append(self._claude_image(*pic))
            else:
                missing += 1
        if missing:
            text += "\n\n(%d attached picture(s) cannot be shown to you: too large, or this model does not take pictures.)" % missing
        content.append({"type": "text", "text": text})
        turn.hist.append({"role": "user", "content": content})
        use_tools = bool(self.tools) and caps.get("tools") is not False
        tools = self._claude_tools() if use_tools else None
        for _ in range(MAX_STEPS):
            if turn.cancel.is_set():
                return
            on_text, on_thought = self._deltas(turn)
            try:
                final = self._request(turn, lambda h: self.endpoint.message(self.model, self.instructions, turn.hist, tools, on_text, on_thought, h,
                                                                           effort=self.effective_effort()))
            except Exception as ex:   # noqa: BLE001 - the SDK's errors
                if turn.cancel.is_set():
                    return
                status, code, message = claude.error_info(ex, self.key)
                if message == "anthropic_missing":
                    raise Notice("anthropic_missing")
                low = message.lower()
                if status == 400 and "image" in low:
                    raise Notice("no_vision", message)
                if use_tools and status == 400 and "tool" in low and "support" in low:
                    raise Notice("no_tools", message)
                raise Failed(code, message)
            if final is None or turn.cancel.is_set():
                return
            stop = getattr(final, "stop_reason", None)
            content = list(getattr(final, "content", None) or [])
            if stop == "refusal":
                details = getattr(final, "stop_details", None)
                why = getattr(details, "explanation", None) or ""
                # the refused answer is not kept: the next message starts clean
                raise Notice("refusal", str(why)[:300])
            turn.hist.append({"role": "assistant", "content": content})
            if stop == "pause_turn":
                continue
            uses = [b for b in content if getattr(b, "type", None) == "tool_use"]
            if not uses:
                if stop == "max_tokens":
                    raise Notice("truncated")
                return
            results = []
            for b in uses:
                if stop == "max_tokens":
                    # a tool input cut off by max_tokens parses as a valid partial object: never run it
                    results.append({"type": "tool_result", "tool_use_id": b.id, "is_error": True,
                                    "content": "The call was cut off (answer too long); call it again."})
                    continue
                args = b.input if isinstance(b.input, dict) else None
                result = self._call_tool(turn, b.name, args if args is not None else {}, b.id) if args is not None else \
                    _declined("the arguments were not a JSON object")
                rtext, pics, ok = self._result_parts(result)
                parts = [{"type": "text", "text": rtext or "{}"}]
                skipped = 0
                for mime, b64 in pics:
                    if caps.get("vision") is False or len(b64) * 3 // 4 > CLAUDE_MAX_IMAGE:
                        skipped += 1
                    else:
                        parts.append(self._claude_image(mime, b64))
                if skipped:
                    parts.append({"type": "text", "text": "(%d picture(s) of this result are not shown.)" % skipped})
                entry = {"type": "tool_result", "tool_use_id": b.id, "content": parts}
                if not ok:
                    entry["is_error"] = True
                results.append(entry)
            turn.hist.append({"role": "user", "content": results})
        raise Notice("too_many_steps")


def _declined(reason):
    return {"contentItems": [{"type": "inputText", "text": json.dumps({"ok": False, "declined": True, "summary": reason})}],
            "success": False}
