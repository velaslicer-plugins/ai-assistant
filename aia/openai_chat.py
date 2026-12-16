"""An OpenAI-compatible endpoint through Chat Completions (D-PLG-006 30.3): POST {base}/chat/completions with stream true,
tools as "function" tools, pictures as image_url data URLs. Only the standard library (urllib): the endpoints differ in what
they accept beyond that common core, so nothing else is sent (no parallel_tool_calls, no stream_options).

Codex cannot serve these: its custom providers speak only the Responses API (config reference, wire_api "responses is the only
supported value"), which DeepSeek and most local servers do not offer; so this path is the plugin's own (shared agent loop in
aia/native.py, same actions).
"""

import json
import ssl
import threading
import urllib.error
import urllib.request
from urllib.parse import urlparse, urlunparse

from . import providers

USER_AGENT = "vela-slicer-ai-assistant"


def _context():
    """TLS with the system's trust store when truststore is there (macOS: the bundled Python has no CA file), else the default."""
    try:
        import truststore
        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except Exception:   # noqa: BLE001 - not installed / not usable: Python's own
        return ssl.create_default_context()


class HttpError(Exception):
    """A failed request: status (0: no connection), code (a Codex error name, aia/limits.py), message (keys scrubbed)."""

    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def error_code(status, text):
    """The Codex error name (codexErrorInfo) a failure is shown as: the same cards as Codex's own (aia/limits.py)."""
    low = str(text or "").lower()
    if status == 0:
        return "httpConnectionFailed"
    if status in (401, 403) or "api key not valid" in low or "api_key_invalid" in low:
        return "unauthorized"   # Gemini answers a wrong key with 400 INVALID_ARGUMENT "API key not valid"
    if status == 402 or (status >= 400 and any(w in low for w in ("insufficient", "balance", "quota", "billing", "credit"))):
        return "apiKeySpendLimitExceeded"   # money: the account's balance or spending limit
    if status == 429:
        return "rateLimitExceeded"
    if "context" in low and ("length" in low or "window" in low or "too long" in low or "maximum" in low):
        return "contextWindowExceeded"
    if status == 404 and "model" in low:
        return "modelNotFound"
    if status == 400 and "model" in low and ("not found" in low or "does not exist" in low or "not exist" in low or "invalid model" in low):
        return "modelNotFound"
    if status in (500, 502, 503, 504, 529):
        return "serverOverloaded"
    return None


class Handle:
    """One request of a turn: Stop (cancel) closes its response, also one that is still waiting for its headers (the
    reader sees it as soon as they come). One per request, so a late answer of a stopped turn never touches the next one."""

    def __init__(self, cancel=None):
        self.cancel = cancel or threading.Event()
        self._resp = None
        self._lock = threading.Lock()

    def hold(self, resp):
        """Keeps the open response; False (and closes it) when Stop came first."""
        with self._lock:
            self._resp = resp
        if self.cancel.is_set():
            self.close()
            return False
        return True

    def close(self):
        self.cancel.set()
        with self._lock:
            resp, self._resp = self._resp, None
        if resp is not None:
            try:
                resp.close()
            except Exception:   # noqa: BLE001
                pass


class Endpoint:
    """One OpenAI-compatible endpoint: base URL (…/v1) and key (empty: no Authorization header)."""

    def __init__(self, base_url, key="", timeout=600):
        self.base = str(base_url or "").rstrip("/")
        self.key = key or ""
        self.timeout = timeout

    def _headers(self, body=True):
        h = {"Accept": "application/json", "User-Agent": USER_AGENT}
        if body:
            h["Content-Type"] = "application/json"
        if self.key:
            h["Authorization"] = "Bearer " + self.key
        return h

    def _open(self, url, data=None, timeout=None, headers=None):
        req = urllib.request.Request(url, data=data, headers=headers or self._headers(data is not None),
                                     method="POST" if data is not None else "GET")
        try:
            return urllib.request.urlopen(req, timeout=timeout or self.timeout, context=_context() if url.startswith("https") else None)
        except urllib.error.HTTPError as ex:
            try:
                body = ex.read().decode("utf-8", "replace")
            except Exception:   # noqa: BLE001
                body = ""
            body = _scrub(body, self.key)       # before anything is cut: a key across the cut would not be found
            # and after decoding: a JSON-escaped key (\u0041...) only shows then
            text = _scrub(_message_of(body), self.key) or _scrub(ex.reason or "", self.key)
            text = "HTTP %d: %s" % (ex.code, text)
            raise HttpError(ex.code, error_code(ex.code, body), text[:600])
        except (urllib.error.URLError, OSError, ValueError) as ex:
            raise HttpError(0, "httpConnectionFailed", _scrub(str(getattr(ex, "reason", ex)), self.key)[:300])

    def get_json(self, url, timeout=20):
        with self._open(url, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace") or "{}")

    def post_json(self, url, body, timeout=20):
        with self._open(url, json.dumps(body).encode("utf-8"), timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace") or "{}")

    # ------------------------------------------------------------------ models

    def list_models(self, pid):
        """[providers.entry] of GET {base}/models; what each can do from the local server when it says (Ollama, LM Studio),
        else from providers.guess."""
        data = self.get_json(self.base + "/models")
        gemini = providers.is_gemini(pid, self.base)
        ids = []
        for m in (data.get("data") if isinstance(data, dict) else data) or []:
            mid = m.get("id") if isinstance(m, dict) else m
            if gemini and isinstance(mid, str):
                if not providers.gemini_chat_model(mid):
                    continue            # image, speech, video, embedding and Live API models cannot chat here
                mid = providers.gemini_model_id(mid)
            if isinstance(mid, str) and mid and mid not in ids:
                ids.append(mid)
        local = self.local_caps(ids)
        out = []
        for mid in sorted(ids, key=str.lower):
            caps = local.get(mid) or providers.guess(pid, mid, self.base)
            out.append(providers.entry(mid, vision=caps.get("vision"), tools=caps.get("tools"),
                                       efforts=providers.openai_levels(pid, mid, self.base)))
        return out

    def root(self):
        """The server's address without its /v1 (Ollama's and LM Studio's own APIs live there)."""
        u = urlparse(self.base)
        path = u.path[:-3] if u.path.endswith("/v1") else u.path
        return urlunparse((u.scheme, u.netloc, path.rstrip("/"), "", "", ""))

    def local_caps(self, ids):
        """{model: {"vision", "tools"}} from Ollama (POST /api/show: capabilities ["completion", "vision", "tools", ...]) or
        LM Studio (GET /api/v0/models: type "vlm" / "llm", capabilities ["tool_use"]); {} when neither answers."""
        if not providers.is_local(self.base):
            return {}
        out = {}
        try:
            data = self.get_json(self.root() + "/api/v0/models", timeout=5)
            for m in data.get("data") or []:
                if isinstance(m, dict) and m.get("id"):
                    caps = m.get("capabilities")
                    out[m["id"]] = {"vision": m.get("type") == "vlm",
                                    "tools": ("tool_use" in caps) if isinstance(caps, list) else None}
            if out:
                return out
        except HttpError:
            pass
        for mid in ids[:40]:
            try:
                info = self.post_json(self.root() + "/api/show", {"model": mid}, timeout=5)
            except HttpError:
                return out
            caps = info.get("capabilities") if isinstance(info, dict) else None
            if isinstance(caps, list):
                out[mid] = {"vision": "vision" in caps, "tools": "tools" in caps}
        return out

    # ------------------------------------------------------------------ chat

    def chat(self, body, on_text, on_thought, handle=None):
        """One streamed completion. Returns {"content", "reasoning", "tool_calls": [{"id", "name", "arguments", "extra"}],
        "finish"} (extra: the call's extra_content, e.g. Gemini's {"google": {"thought_signature"}}, which has to be sent back
        with the call; None when there is none), or None when Stop came (handle.cancel); raises HttpError, also when the stream ends without its end
        (no finish_reason and no [DONE]: a proxy that dropped the connection)."""
        handle = handle or Handle()
        body = dict(body, stream=True)
        resp = self._open(self.base + "/chat/completions", json.dumps(body, ensure_ascii=False).encode("utf-8"))
        if not handle.hold(resp):
            return None
        content, reasoning, calls, finish, done = [], [], {}, "", False
        try:
            for raw in resp:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    done = True
                    break
                try:
                    chunk = json.loads(payload)
                except ValueError:
                    continue
                if isinstance(chunk, list):     # Gemini sends an error in the stream as [{"error": {...}}]
                    chunk = chunk[0] if chunk and isinstance(chunk[0], dict) else {}
                if not isinstance(chunk, dict):
                    continue
                if isinstance(chunk.get("error"), (dict, str)):
                    err = chunk["error"]
                    text = _scrub(err.get("message") if isinstance(err, dict) else err, self.key)
                    raise HttpError(200, error_code(200, text), text[:600])
                for choice in chunk.get("choices") or []:
                    delta = choice.get("delta") or choice.get("message") or {}
                    if delta.get("content"):
                        content.append(delta["content"])
                        on_text(delta["content"])
                    think = delta.get("reasoning_content") or delta.get("reasoning")
                    if isinstance(think, str) and think:
                        reasoning.append(think)
                        on_thought(think)
                    for tc in delta.get("tool_calls") or []:
                        i = tc.get("index", len(calls))
                        slot = calls.setdefault(i, {"id": "", "name": "", "arguments": "", "extra": None})
                        if tc.get("id"):
                            slot["id"] = tc["id"]
                        if isinstance(tc.get("extra_content"), dict):
                            slot["extra"] = tc["extra_content"]   # Gemini 3 / 4: the thought signature of the call
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            slot["name"] += fn["name"] if not slot["name"].endswith(fn["name"]) else ""
                        args = fn.get("arguments")
                        if isinstance(args, dict):     # some servers send the whole object at once
                            slot["arguments"] = json.dumps(args)
                        elif isinstance(args, str):
                            slot["arguments"] += args
                    if choice.get("finish_reason"):
                        finish = choice["finish_reason"]
        except HttpError:
            raise
        except Exception as ex:   # noqa: BLE001 - the connection closed (Stop) or broke
            if handle.cancel.is_set():
                return None
            raise HttpError(0, "responseStreamDisconnected", _scrub(str(ex), self.key)[:300])
        finally:
            try:
                resp.close()
            except Exception:   # noqa: BLE001
                pass
        if handle.cancel.is_set():
            return None
        if not done and not finish:
            raise HttpError(0, "responseStreamDisconnected", "the answer ended before it was complete")
        out_calls = []
        for n, i in enumerate(sorted(calls)):
            c = calls[i]
            if c["name"]:
                out_calls.append({"id": c["id"] or "call_%d" % n, "name": c["name"], "arguments": c["arguments"], "extra": c["extra"]})
        return {"content": "".join(content), "reasoning": "".join(reasoning), "tool_calls": out_calls, "finish": finish}


def _message_of(body):
    """The error message of an error body ({"error": {"message"}}, {"error": "..."}, {"message"}, {"detail"}; Gemini wraps
    it in a list: [{"error": {...}}]), else the body."""
    try:
        data = json.loads(body)
    except ValueError:
        return body.strip()[:400]
    if isinstance(data, list) and data and isinstance(data[0], dict):
        data = data[0]
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict) and err.get("message"):
            return str(err["message"])
        if isinstance(err, str):
            return err
        for k in ("message", "detail"):
            if isinstance(data.get(k), str):
                return data[k]
    return body.strip()[:400]


def _scrub(text, key):
    text = str(text or "")
    return text.replace(key, "***") if key and len(key) >= 4 else text
