"""Claude or an Anthropic-compatible endpoint through the Messages API with the official anthropic SDK (D-PLG-006 30.4).

Sign-in: an API key (x-api-key), a bearer token (Authorization, e.g. a local proxy such as cc-switch or a vendor's
Anthropic-format endpoint) or the user's Claude Console sign-in (`ant auth login`; the SDK's own resolution: ANTHROPIC_API_KEY,
ANTHROPIC_AUTH_TOKEN, then the active profile). A claude.ai Pro / Max subscription cannot be used by other apps.

Requests (shared/models.md, python/claude-api/README.md of the Claude API reference, 2026-12-15): thinking is left out (Claude
Opus 5.5 always thinks adaptively, the other current models do by default), output_config.effort is set explicitly on the
official endpoint for models that take it, tool_choice stays auto (forced tool use is refused by Opus 5.5) with one tool call
per answer, no assistant prefill, streaming, stop_reason "refusal" ends the turn. The assistant's content blocks go back
unchanged (thinking blocks included) while the tools run.
"""

from . import providers

MAX_TOKENS_OFFICIAL = 32000
MAX_TOKENS_OTHER = 8192          # vendors' Anthropic-format endpoints have smaller output limits


def sdk():
    """The anthropic package, or None when it is not installed (the plugin's dependency; tests stub it)."""
    try:
        import anthropic
        return anthropic
    except ImportError:
        return None


class Endpoint:
    def __init__(self, base_url, auth, key="", client=None, log=None):
        self.base = str(base_url or providers.OFFICIAL_ANTHROPIC).rstrip("/")
        self.auth = auth
        self.key = key or ""
        self.official = self.base == providers.OFFICIAL_ANTHROPIC
        self._log = log or (lambda text: None)
        self._client = client
        self.caps = {}            # model id -> {"vision", "tools", "effort", "levels"} from the Models API

    def client(self):
        if self._client is not None:
            return self._client
        a = sdk()
        if a is None:
            raise RuntimeError("anthropic_missing")
        kw = {"base_url": self.base, "max_retries": 2}
        if self.auth == "console":
            pass                    # the SDK's own resolution (env, then the `ant auth login` profile)
        elif not self.key:
            # a local proxy without a key: a placeholder is still "given", so no key of the environment goes there
            kw["api_key"] = "none"
        elif self.auth == "auth_token":
            kw["auth_token"] = self.key
        else:
            kw["api_key"] = self.key
            if not self.official:
                # SDK 2.x sends an API key as "Authorization: Bearer"; Anthropic-format endpoints of other vendors and
                # local proxies may read only the x-api-key header of the Messages API, so it goes in both
                kw["default_headers"] = {"x-api-key": self.key}
        self._client = a.Anthropic(**kw)
        return self._client

    # ------------------------------------------------------------------ models

    def list_models(self, pid):
        """[providers.entry] of the Models API (GET /v1/models); what each can do from its capabilities (official) or guessed."""
        out = []
        for m in self.client().models.list():
            mid = getattr(m, "id", None)
            if not mid:
                continue
            caps = getattr(m, "capabilities", None)
            if caps is not None and not isinstance(caps, dict) and hasattr(caps, "model_dump"):
                caps = caps.model_dump()      # a typed ModelCapabilities in the SDK; a dict in raw answers
            vision = effort = None
            levels = providers.claude_levels(mid)
            if isinstance(caps, dict):
                vision = _leaf(caps, "image_input")
                effort = _leaf(caps, "effort")
                levels = providers.claude_levels(mid, caps.get("effort"))
            if vision is None:
                vision = providers.guess(pid, mid, self.base)["vision"]
            self.caps[mid] = {"vision": vision, "tools": True, "effort": effort, "levels": levels}
            levels = self.levels(mid)
            out.append(providers.entry(mid, getattr(m, "display_name", "") or mid, vision=vision, tools=True,
                                       effort=providers.claude_default(mid, levels), efforts=levels))
        return out

    def levels(self, model):
        """The effort levels the requests may carry for model: () off the official endpoint or when it takes none."""
        if not self.sets_effort(model):
            return ()
        known = (self.caps.get(model) or {}).get("levels")
        return tuple(known) if known else providers.claude_levels(model) or providers.CLAUDE_LEVELS

    def sets_effort(self, model):
        """Whether requests carry output_config.effort: the official endpoint and a model that takes it."""
        if not self.official:
            return False
        known = (self.caps.get(model) or {}).get("effort")
        return known if known is not None else model in providers.CLAUDE_EFFORT

    # ------------------------------------------------------------------ messages

    def message(self, model, system, messages, tools, on_text, on_thought, handle=None, effort=""):
        """One streamed answer: the SDK's final Message (content blocks, stop_reason, stop_details), or None when Stop came
        (handle: an openai_chat.Handle; it closes the stream, also one opened while Stop was pressed)."""
        from .openai_chat import Handle
        handle = handle or Handle()
        kw = {"model": model, "max_tokens": MAX_TOKENS_OFFICIAL if self.official else MAX_TOKENS_OTHER,
              "system": system, "messages": messages}
        if tools:
            kw["tools"] = tools
            if self.official:
                kw["tool_choice"] = {"type": "auto", "disable_parallel_tool_use": True}
        if self.sets_effort(model):
            # the user's choice for this model (D-PLG-006 31), else the model's own default, set explicitly
            levels = self.levels(model)
            kw["output_config"] = {"effort": effort if effort in levels else providers.claude_default(model, levels)}
        if self.official:
            kw["cache_control"] = {"type": "ephemeral"}   # the instructions, tools and history are the same prefix every step
        try:
            with self.client().messages.stream(**kw) as stream:
                if not handle.hold(stream):
                    return None
                for event in stream:
                    if handle.cancel.is_set():
                        return None
                    if getattr(event, "type", "") != "content_block_delta":
                        continue
                    delta = event.delta
                    if getattr(delta, "type", "") == "text_delta":
                        on_text(delta.text)
                    elif getattr(delta, "type", "") == "thinking_delta" and getattr(delta, "thinking", ""):
                        on_thought(delta.thinking)
                return None if handle.cancel.is_set() else stream.get_final_message()
        except Exception:
            if handle.cancel.is_set():
                return None
            raise


def _leaf(caps, key):
    v = caps.get(key)
    if isinstance(v, dict) and isinstance(v.get("supported"), bool):
        return v["supported"]
    return None


def error_info(ex, key=""):
    """(status, Codex error name, message) of an SDK exception (the cards of aia/limits.py)."""
    from .openai_chat import error_code, _scrub
    a = sdk()
    status = getattr(ex, "status_code", None)
    message = getattr(ex, "message", None) or str(ex)
    if a is not None and isinstance(ex, getattr(a, "APIConnectionError", ())):
        return 0, "httpConnectionFailed", _scrub(message, key)[:300]
    if str(ex) == "anthropic_missing":
        return -1, None, "anthropic_missing"
    low = message.lower()
    if "could not resolve authentication" in low:
        return 401, "unauthorized", _scrub(message, key)[:300]
    if isinstance(status, int):
        code = error_code(status, message)
        if status == 529 or "overloaded" in low:
            code = "serverOverloaded"
        return status, code, ("HTTP %d: " % status) + _scrub(message, key)[:600]
    return -1, None, _scrub(message, key)[:600]
