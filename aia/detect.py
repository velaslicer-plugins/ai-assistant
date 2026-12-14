"""Finds the Codex installed on this computer (the plugin downloads and installs nothing). Only the
executable and its version number are looked at: no Codex configuration, sign-in or token of the user is read (the version is
asked with CODEX_HOME pointing at the plugin's own folder).

Codex is used only in a version this plugin was tested with: the app-server protocol belongs to the version that serves it,
without a promise across versions. Any other version is shown as "not verified"; the user may use it anyway.
"""

import os
import re
import shutil
import subprocess

TESTED_CODEX = [(0, 170, 0), (0, 172, 0), (0, 174, 0)]
_VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_NO_WINDOW = 0x08000000
_VENDOR = os.path.join("vendor", "x86_64-pc-windows-msvc", "bin", "codex.exe")


def parse_version(text):
    m = _VERSION.search(text or "")
    return tuple(int(x) for x in m.groups()) if m else None


def version_text(v):
    return ".".join(str(x) for x in v) if v else ""


def _run_version(exe, codex_home=None, timeout=15):
    env = dict(os.environ)
    if codex_home:
        env["CODEX_HOME"] = codex_home   # never the user's ~/.codex
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, timeout=timeout, env=env, creationflags=_NO_WINDOW,
                             stdin=subprocess.DEVNULL)
        return parse_version(out.stdout.decode("utf-8", "replace") + out.stderr.decode("utf-8", "replace"))
    except (OSError, subprocess.SubprocessError):
        return None


def _which_all(names, path_env=None):
    found = []
    for directory in (path_env if path_env is not None else os.environ.get("PATH", "")).split(os.pathsep):
        directory = directory.strip().strip('"')
        if not directory:
            continue
        for name in names:
            p = os.path.join(directory, name)
            if os.path.isfile(p) and p not in found:
                found.append(p)
    return found


# ------------------------------------------------------------------ Codex

def _real_codex(path):
    """The codex.exe behind an npm shim (codex.cmd / codex.ps1 / codex in %APPDATA%\\npm), else the path itself."""
    lower = path.lower()
    if lower.endswith(".exe"):
        return path
    base = os.path.dirname(path)
    for pkg in (os.path.join(base, "node_modules", "@openai", "codex"),):
        for inner in (os.path.join(pkg, "node_modules", "@openai", "codex-win32-x64", _VENDOR), os.path.join(pkg, _VENDOR)):
            if os.path.isfile(inner):
                return inner
    return path if lower.endswith(".cmd") else None


def _npm_roots(path_env=None):
    roots = []
    appdata = os.environ.get("APPDATA")
    if appdata:
        roots.append(os.path.join(appdata, "npm", "node_modules"))
    npm = next(iter(_which_all(["npm.cmd"], path_env)), None)
    if npm:
        try:
            out = subprocess.run([npm, "root", "-g"], capture_output=True, timeout=15, creationflags=_NO_WINDOW, stdin=subprocess.DEVNULL)
            root = out.stdout.decode("utf-8", "replace").strip()
            if root and root not in roots:
                roots.append(root)
        except (OSError, subprocess.SubprocessError):
            pass
    return roots


def codex_candidates(path_env=None, manual=None, npm_roots=None):
    """Where a Codex may be, in order: the path the user gave, PATH, the npm global folders, common install places."""
    found = []

    def add(p):
        real = _real_codex(p) if p else None
        if real and os.path.isfile(real) and real not in found:
            found.append(real)
    if manual:
        add(manual)
    for p in _which_all(["codex.exe", "codex.cmd"], path_env):
        add(p)
    for root in (npm_roots if npm_roots is not None else _npm_roots(path_env)):
        pkg = os.path.join(root, "@openai", "codex")
        add(os.path.join(pkg, "node_modules", "@openai", "codex-win32-x64", _VENDOR))
        add(os.path.join(pkg, _VENDOR))
    home = os.path.expanduser("~")
    local = os.environ.get("LOCALAPPDATA", "")
    for p in (os.path.join(home, ".cargo", "bin", "codex.exe"), os.path.join(local, "Microsoft", "WinGet", "Links", "codex.exe"),
              os.path.join(home, "scoop", "shims", "codex.exe"), os.path.join(local, "Programs", "codex", "codex.exe")):
        add(p)
    return found


def compatible(v):
    return bool(v) and tuple(v) in TESTED_CODEX


def tested_text():
    return ", ".join(version_text(v) for v in TESTED_CODEX)


def find_codex(codex_home, path_env=None, manual=None, npm_roots=None, runner=None):
    """{"path", "version", "compatible", "manual"} of the best Codex found (a compatible one first), else None."""
    runner = runner or (lambda exe: _run_version(exe, codex_home))
    best = None
    for exe in codex_candidates(path_env, manual, npm_roots):
        v = runner(exe)
        if not v:
            continue
        item = {"path": exe, "version": version_text(v), "compatible": compatible(v),
                "manual": bool(manual) and os.path.normcase(exe) == os.path.normcase(_real_codex(manual) or "")}
        if item["manual"] or item["compatible"]:
            return item
        best = best or item
    return best
