"""Codex errors the user can act on (D-PLG-006 18.3): usage or rate limit used up, model not available, service busy, signed
out, no connection, conversation too long. Built from the app-server's own messages (codex 0.174, generate-json-schema):

- notification "error": {error: TurnError, willRetry, threadId, turnId}; TurnError = {message, codexErrorInfo, additionalDetails}
- notification "turn/completed": turn.status "failed" with turn.error (a TurnError)
- notification "account/rateLimits/updated": {rateLimits: RateLimitSnapshot} (sparse: merge into the last one);
  request "account/rateLimits/read" answers {rateLimits: RateLimitSnapshot, ...}
- RateLimitSnapshot: primary / secondary {usedPercent, windowDurationMins, resetsAt (Unix seconds)}, rateLimitReachedType, ...

codexErrorInfo is a string (usageLimitExceeded, rateLimitExceeded, modelNotFound, ...) or an object with one key
(httpConnectionFailed, responseStreamConnectionFailed, ... each {httpStatusCode})."""

REASONS = {
    "usageLimitExceeded": "usage",
    "rateLimitExceeded": "rate",
    "sessionBudgetExceeded": "budget",
    "apiKeySpendLimitExceeded": "budget",
    "projectSpendLimitExceeded": "budget",
    "organizationSpendLimitExceeded": "budget",
    "modelNotFound": "model",
    "serverOverloaded": "busy",
    "flexUnavailable": "busy",
    "policyCapacityUnavailable": "busy",
    "unauthorized": "sign_in",
    "contextWindowExceeded": "context",
    "httpConnectionFailed": "network",
    "responseStreamConnectionFailed": "network",
    "responseStreamDisconnected": "network",
    "responseTooManyFailedAttempts": "network",
}

# the reasons a reset time belongs to (the account's usage windows)
TIMED = ("usage", "rate", "budget")


def code_of(info):
    """The codexErrorInfo as one name: the string itself, or the key of the one-key object."""
    if isinstance(info, str):
        return info
    if isinstance(info, dict) and len(info) == 1:
        return next(iter(info))
    return None


def reason(error):
    """The kind of problem of a TurnError (None: show it as an ordinary error)."""
    if not isinstance(error, dict):
        return None
    r = REASONS.get(code_of(error.get("codexErrorInfo")))
    if r is None:
        # an older Codex without codexErrorInfo: the words of the message
        text = str(error.get("message") or "").lower()
        if "usage limit" in text or "usage_limit" in text:
            r = "usage"
        elif "rate limit" in text or "too many requests" in text:
            r = "rate"
        elif "model_not_found" in text or ("model" in text and "not found" in text) or "does not exist" in text:
            r = "model"
    return r


def merge(old, update):
    """A sparse rate limit update over the last snapshot (a null value does not clear what was known)."""
    out = dict(old or {})
    for k, v in (update or {}).items():
        if v is None:
            continue
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = merge(out[k], v)
        else:
            out[k] = v
    return out


def _seconds(value):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v / 1000.0 if v > 1e12 else v     # milliseconds from a future Codex: seconds here


def resets_at(snapshot):
    """When the limit that was hit ends (Unix seconds) or None: the earliest reset of a window used up (100 %); else the window
    used most."""
    wins = [w for w in ((snapshot or {}).get(k) for k in ("primary", "secondary")) if isinstance(w, dict) and _seconds(w.get("resetsAt"))]
    if not wins:
        return None
    full = [w for w in wins if (w.get("usedPercent") or 0) >= 100]
    if full:
        return min(_seconds(w["resetsAt"]) for w in full)
    return _seconds(max(wins, key=lambda w: w.get("usedPercent") or 0)["resetsAt"])


def card(error, snapshot, model):
    """The chat item for an error the user can act on, or None. {"reason", "resets_at", "model", "text"}."""
    r = reason(error)
    if r is None:
        return None
    return {"reason": r, "resets_at": resets_at(snapshot) if r in TIMED else None, "model": model or "",
            "text": str(error.get("message") or "")[:500]}
