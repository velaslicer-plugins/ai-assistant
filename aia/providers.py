"""The model providers the user can choose in the settings (D-PLG-006 30): the ChatGPT account through Codex (the default),
an OpenAI-compatible endpoint (Chat Completions: OpenAI, Google Gemini, DeepSeek, Qwen on DashScope, Ollama, LM Studio, any other) and Claude
or an Anthropic-compatible endpoint (Messages API, the official anthropic SDK).

Each preset only fills the base URL in; every preset keeps its own base URL, model and sign-in kind in the settings and its
own key in the key store (aia/keystore.py). The base URLs below are the vendors' documented ones (checked 2026-12-15, D-PLG-006
30.2); a preset is added only when its URL is in the vendor's own documentation.

What a model can do (pictures, tools) comes from the provider when it says (Claude's Models API, Ollama's /api/show, LM Studio's
/api/v0/models), else from the table in guess(); anything else is unknown (None): the user may try it.
"""

import re
from urllib.parse import urlparse

CODEX = "codex"

# id -> kind ("codex", "openai": Chat Completions, "anthropic": Messages), base URL, key ("required", "optional", "none"),
# local (the service runs on this computer), default model ("" : the first usable one of the list), auth kinds offered
PRESETS = {
    "codex": {"kind": "codex"},
    "openai": {"kind": "openai", "base_url": "https://api.openai.com/v1", "key": "required"},
    # Gemini API's OpenAI compatibility (ai.google.dev/gemini-api/docs/openai, 2026-12-15): Bearer key from Google AI Studio;
    # gemini-3.8-flash is the stable model the deprecation table recommends as the replacement of the older ones
    "gemini": {"kind": "openai", "base_url": "https://generativelanguage.googleapis.com/v1beta/openai", "key": "required",
               "model": "gemini-3.8-flash"},
    "deepseek": {"kind": "openai", "base_url": "https://api.deepseek.com", "key": "required", "model": "deepseek-flash"},
    "qwen": {"kind": "openai", "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1", "key": "required"},
    "qwen_intl": {"kind": "openai", "base_url": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1", "key": "required"},
    "ollama": {"kind": "openai", "base_url": "http://localhost:11434/v1", "key": "none", "local": True},
    "lmstudio": {"kind": "openai", "base_url": "http://localhost:1234/v1", "key": "none", "local": True},
    "openai_custom": {"kind": "openai", "base_url": "", "key": "optional"},
    "claude": {"kind": "anthropic", "base_url": "https://api.anthropic.com", "key": "required", "model": "claude-opus-5-5",
               "auth": ("api_key", "console")},
    "deepseek_anthropic": {"kind": "anthropic", "base_url": "https://api.deepseek.com/anthropic", "key": "required",
                           "model": "deepseek-flash", "auth": ("api_key", "auth_token")},
    "glm_anthropic": {"kind": "anthropic", "base_url": "https://open.bigmodel.cn/api/anthropic", "key": "required",
                      "auth": ("api_key", "auth_token")},
    "anthropic_custom": {"kind": "anthropic", "base_url": "", "key": "optional", "auth": ("api_key", "auth_token")},
}

ORDER = ("codex", "openai", "gemini", "deepseek", "qwen", "qwen_intl", "ollama", "lmstudio", "openai_custom",
         "claude", "deepseek_anthropic", "glm_anthropic", "anthropic_custom")

OFFICIAL_ANTHROPIC = "https://api.anthropic.com"
AUTH_KINDS = ("api_key", "auth_token", "console")

# Claude models whose effort we set explicitly (output_config.effort; their thinking is adaptive when thinking is left out)
# when the Models API does not tell (an older SDK answer): the current ones of shared/models.md (2026-12-15)
CLAUDE_EFFORT = ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-opus-5", "claude-sonnet-5",
                 "claude-fable-5", "claude-mythos-5", "claude-opus-4-8", "claude-opus-4-7", "claude-opus-4-6", "claude-sonnet-4-6")
EFFORT = "medium"   # Claude Opus 5.5's own default, set explicitly (D-PLG-006 30.4)

# Reasoning effort levels (D-PLG-006 31): Claude's output_config.effort, low to max (Models API capabilities.effort.<level>;
# when it does not tell: xhigh arrived with Opus 4.7, so the 4.6 models have four levels). Each model's own default: medium on
# Claude Opus 5.5 and Claude Haiku 5.5, high on the others (Claude API reference shared/models.md, 2026-12-15).
CLAUDE_LEVELS = ("low", "medium", "high", "xhigh", "max")
CLAUDE_NO_XHIGH = ("claude-opus-4-6", "claude-sonnet-4-6")
CLAUDE_MEDIUM_DEFAULT = ("claude-opus-5-5", "claude-haiku-5-5")
# OpenAI-compatible reasoning_effort: only where it is known to be taken (OpenAI's reasoning models on its own endpoint,
# gpt-oss on any endpoint); the levels every one of them takes. Not sent unless the user picks one (the service decides).
OPENAI_LEVELS = ("low", "medium", "high")
# Gemini's OpenAI compatibility maps reasoning_effort to its thinking levels / budgets (D-PLG-006 32; Gemini API docs "OpenAI
# compatibility" and "Thinking", 2026-12-15): low / medium / high on Gemini 4, 3.x and 2.5; xhigh only on gemini-4-neon and
# gemini-4-hydrogen; gemini-3-pro-preview has only low and high. Thinking cannot be turned off on Gemini 3 / 4, so no "none".
GEMINI_HOST = "generativelanguage.googleapis.com"
GEMINI_XHIGH = ("gemini-4-neon", "gemini-4-hydrogen")
# Not chat models (pictures, speech, video, music, embeddings, the Live API): left out of the Gemini model list
GEMINI_NOT_CHAT = ("embedding", "imagen", "veo", "lyria", "tts", "-image", "native-audio", "-live", "aqa")


def is_gemini(pid, base_url=""):
    return pid == "gemini" or GEMINI_HOST in str(base_url or "").lower()


def gemini_model_id(model_id):
    """A model id of Gemini's list without its "models/" prefix (the native API's resource name)."""
    m = str(model_id or "")
    return m[len("models/"):] if m.startswith("models/") else m


def gemini_chat_model(model_id):
    """A Gemini or Gemma model that answers chat (not an image, speech, video, embedding or Live API model)."""
    m = gemini_model_id(model_id).lower()
    return (m.startswith("gemini-") or m.startswith("gemma-")) and not any(w in m for w in GEMINI_NOT_CHAT)


def gemini_levels(model):
    m = gemini_model_id(model).lower()
    if m.startswith("gemini-3-pro"):
        return ("low", "high")
    if m.startswith(GEMINI_XHIGH):
        return ("low", "medium", "high", "xhigh")
    if re.match(r"gemini-(2\.5|3|4)[-.]", m):
        return OPENAI_LEVELS
    return ()


def claude_levels(model, caps_effort=None):
    """The effort levels a Claude model takes: from the Models API's capabilities.effort ({"supported", "<level>":
    {"supported"}}) when given, else from the model table; () when it takes none."""
    if isinstance(caps_effort, dict):
        if caps_effort.get("supported") is False:
            return ()
        found = tuple(l for l in CLAUDE_LEVELS if isinstance(caps_effort.get(l), dict) and caps_effort[l].get("supported"))
        if found:
            return found
    if model not in CLAUDE_EFFORT:
        return ()
    return tuple(l for l in CLAUDE_LEVELS if not (l == "xhigh" and model in CLAUDE_NO_XHIGH))


def claude_default(model, levels):
    """A Claude model's own default effort (one of levels)."""
    want = "medium" if model in CLAUDE_MEDIUM_DEFAULT else "high"
    return want if want in levels else (levels[len(levels) // 2] if levels else "")


def openai_levels(pid, model, base_url=""):
    """The reasoning_effort levels an OpenAI-compatible model takes, () when it is not known to take the field."""
    m = str(model or "").lower()
    if is_gemini(pid, base_url):
        return gemini_levels(m)
    if "gpt-oss" in m:
        return OPENAI_LEVELS
    if pid == "openai" or "api.openai.com" in str(base_url or ""):
        if re.match(r"(gpt-5|gpt-6|o1|o3|o4)", m) and "chat" not in m:
            return OPENAI_LEVELS
    return ()


def effort_key(pid, model):
    """The key of a model's remembered effort in settings["efforts"]."""
    return "%s|%s" % (pid, model)


def pick_effort(remembered, levels, default):
    """The effort a turn uses: the remembered one when the model takes it ("" = the service decides, when the model's own
    default is that), else the model's default; "" when the model takes none."""
    if not levels:
        return ""
    if remembered in levels or (remembered == "" and default == ""):
        return remembered
    return default if (default in levels or default == "") else ""


def preset(pid):
    return PRESETS.get(pid) or PRESETS[CODEX]


def kind(pid):
    return preset(pid)["kind"]


def resolve(settings):
    """The provider the settings choose: {"id", "kind", "base_url", "model", "auth", "key_kind", "local"} (no secret)."""
    pid = settings.get("provider") if settings.get("provider") in PRESETS else CODEX
    p = PRESETS[pid]
    own = (settings.get("providers") or {}).get(pid) or {}
    base = str(own.get("base_url") or "").strip().rstrip("/")
    if not base or valid_base_url(base):
        base = str(p.get("base_url") or "").rstrip("/")   # a saved address that is not allowed (any more) is not used
    auths = p.get("auth") or ()
    auth = own.get("auth") if own.get("auth") in auths else (auths[0] if auths else "")
    return {"id": pid, "kind": p["kind"], "base_url": base, "model": str(own.get("model") or p.get("model") or ""),
            "auth": auth, "key_kind": p.get("key", "none"), "local": is_local(base) if base else bool(p.get("local"))}


def is_local(base_url):
    """The endpoint is on this computer (nothing leaves it unless that service forwards it)."""
    try:
        host = (urlparse(base_url).hostname or "").lower()
    except ValueError:
        return False
    return host in ("localhost", "127.0.0.1", "::1") or host.endswith(".localhost")


def valid_base_url(text):
    """Why text is not a usable base URL ("" when it is): http(s) with a host, no spaces; no user name / password, query
    or fragment (a secret there would end up in the settings and on the page; the key has its own field)."""
    text = str(text or "").strip()
    if not text:
        return "empty"
    try:
        u = urlparse(text)
        port = u.port
    except ValueError:
        return "invalid"
    if u.scheme not in ("http", "https") or not u.hostname or " " in text:
        return "invalid"
    if u.username is not None or u.password is not None or "@" in u.netloc or u.query or u.fragment or ("?" in text) or ("#" in text):
        return "invalid"
    return "" if port is None or port > 0 else "invalid"


def host_of(base_url):
    """scheme://host:port of a base URL (lower case, default port filled in): the place a kept key belongs to; http and
    https of the same host are different places."""
    try:
        u = urlparse(str(base_url or "").strip())
        port = u.port or {"http": 80, "https": 443}.get(u.scheme, 0)
    except ValueError:
        return ""
    if not u.hostname:
        return ""
    return "%s://%s:%d" % (u.scheme.lower(), u.hostname.lower(), port)


def guess(pid, model, base_url=""):
    """What the model can do when the provider does not say: {"vision": True/False/None, "tools": True/False/None}.

    From the vendors' model pages (D-PLG-006 30.3): DeepSeek's chat API takes no pictures, on its Anthropic endpoint only
    deepseek-flash does (deepseek-v4-pro replaces them with "[Unsupported Image]"); OpenAI's GPT-4o / 4.1 / 5 / 6 and o3 / o4 see
    pictures; Qwen sees pictures with its VL / Omni / QVQ models; every Claude model sees pictures; every Gemini chat model sees
    pictures and calls functions, Gemma 3 / 4 (not the 1B one) see pictures, their function calling is not documented on the
    Gemini API. Tools: all of these."""
    m = str(model or "").lower()
    if not m:
        return {"vision": None, "tools": None}
    if pid == "deepseek":
        return {"vision": False, "tools": True}
    if is_gemini(pid, base_url) or m.startswith("gemini-") or m.startswith("models/gemini-"):
        g = gemini_model_id(m)
        if g.startswith("gemini-"):
            return {"vision": True, "tools": True} if gemini_chat_model(g) else {"vision": None, "tools": False}
        if g.startswith("gemma-"):
            return {"vision": False if "-1b" in g else (True if re.match(r"gemma-[34]", g) else None), "tools": None}
    if pid == "deepseek_anthropic":
        return {"vision": m.startswith("deepseek-flash") or m.startswith("claude-haiku") or m.startswith("claude-sonnet"),
                "tools": True}
    if m.startswith("claude-"):
        return {"vision": True, "tools": True}
    if pid == "openai" or (pid == "openai_custom" and "api.openai.com" in base_url):
        if re.match(r"(gpt-4o|gpt-4\.1|gpt-5|gpt-6|o3|o4|chatgpt-4o)", m):
            return {"vision": True, "tools": True}
        if m.startswith("gpt-3.5"):
            return {"vision": False, "tools": True}
        return {"vision": None, "tools": None}
    if pid in ("qwen", "qwen_intl") or m.startswith("qwen") or m.startswith("qvq"):
        vision = bool(re.search(r"(^|[-_.])(vl|omni|qvq)([-_.]|$)|^qvq", m)) or None
        return {"vision": vision, "tools": True if re.match(r"qwen(3|-plus|-max|-turbo|-flash)", m) else None}
    return {"vision": None, "tools": None}


def entry(model_id, name="", vision=None, tools=None, effort="", efforts=()):
    """One model of the settings' list (the same fields as main.model_entries, plus what it can do). effort: the model's own
    default reasoning effort ("" = not sent, the service decides); efforts: the levels it takes (empty: no choice)."""
    return {"id": model_id, "name": name or model_id, "effort": effort, "efforts": list(efforts), "default": False,
            "usable": True, "why": "", "vision": vision, "tools": tools}
