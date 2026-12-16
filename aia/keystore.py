"""The API keys and tokens of the model providers (D-PLG-006 30.5), one per provider, in the plugin's data folder
(secrets.json): encrypted for the Windows user (DPAPI, as the app keeps printer credentials) on Windows, a file only the user
may read elsewhere. Never in ctx.storage (the settings), never in a log or a message to the page: the page only learns whether
a key is kept. A key is kept with the host it was given for and is used only there: changing the address does not send the
old key to the new one.
"""

import base64
import json
import os
import threading

FILE = "secrets.json"
_ENTROPY = b"Vela.ai-assistant.provider-key.v1"
_lock = threading.Lock()


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    class _Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    def _blob(data):
        buf = ctypes.create_string_buffer(data, len(data))
        return _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf

    def _crypt(fn, data):
        crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
        src, keep1 = _blob(data)
        ent, keep2 = _blob(_ENTROPY)
        out = _Blob()
        # CRYPTPROTECT_UI_FORBIDDEN (1): never a dialog
        if not getattr(crypt32, fn)(ctypes.byref(src), None, ctypes.byref(ent), None, None, 1, ctypes.byref(out)):
            raise OSError("%s failed (%d)" % (fn, ctypes.GetLastError()))
        try:
            return ctypes.string_at(out.pbData, out.cbData)
        finally:
            kernel32.LocalFree(out.pbData)

    def _seal(text):
        return "dpapi:" + base64.b64encode(_crypt("CryptProtectData", text.encode("utf-8"))).decode()

    def _open(stored):
        if not stored.startswith("dpapi:"):
            return ""
        return _crypt("CryptUnprotectData", base64.b64decode(stored[6:])).decode("utf-8")
else:
    def _seal(text):
        return "plain:" + text

    def _open(stored):
        return stored[6:] if stored.startswith("plain:") else ""


def _path(data_dir):
    return os.path.join(data_dir, FILE)


def _read(data_dir):
    try:
        with open(_path(data_dir), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(data_dir, data):
    os.makedirs(data_dir, exist_ok=True)
    path = _path(data_dir)
    tmp = path + ".tmp"
    # created readable by the user only (no effect on Windows, where the value itself is encrypted)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)
    if os.name != "nt":
        os.chmod(path, 0o600)


def load(data_dir, name, host=None):
    """The kept secret of a provider, "" when there is none, it was given for another host than host (None: any), or it
    cannot be read (another Windows user's file)."""
    with _lock:
        stored = _read(data_dir).get(name)
    if not isinstance(stored, dict) or not isinstance(stored.get("v"), str):
        return ""
    if host is not None and str(stored.get("host") or "") != str(host or ""):
        return ""
    try:
        return _open(stored["v"])
    except (OSError, ValueError, UnicodeDecodeError):
        return ""


def has(data_dir, name, host=None):
    return bool(load(data_dir, name, host))


def save(data_dir, name, value, host=""):
    """Keeps value for the provider and the host it is for; an empty value forgets it."""
    with _lock:
        data = _read(data_dir)
        if value:
            data[name] = {"v": _seal(value), "host": str(host or "")}
        else:
            data.pop(name, None)
        _write(data_dir, data)


def scrub(text, *secrets):
    """text with every secret replaced (an error message of a server may repeat what it was sent)."""
    text = str(text or "")
    for s in secrets:
        if s and len(s) >= 4:
            text = text.replace(s, "***")
    return text
