"""Finds the Codex installed on this computer (the plugin downloads and installs nothing). Only the
executable and its version number are looked at: no Codex configuration, sign-in or token of the user is read (the version is
asked with CODEX_HOME pointing at the plugin's own folder).

Codex is used only in a version this plugin was tested with: the app-server protocol belongs to the version that serves it,
without a promise across versions. Any other version is shown as "not verified"; the user may use it anyway.
"""

import glob
import os
import platform
import re
import subprocess

TESTED_CODEX = [(0, 170, 0), (0, 172, 0), (0, 174, 0)]
_VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_WINDOWS = os.name == "nt"
_NO_WINDOW = 0x08000000 if _WINDOWS else 0   # creationflags is Windows-only (any other value fails on macOS)
_VENDOR = os.path.join("vendor", "x86_64-pc-windows-msvc", "bin", "codex.exe")


def _mac_vendor():
    """(platform package, vendor path) of the native Codex the npm package @openai/codex carries for this Mac
    (its bin/codex.js picks the same one: vendor/<target triple>/bin/codex)."""
    arm = platform.machine().lower() in ("arm64", "aarch64")
    return ("codex-darwin-arm64" if arm else "codex-darwin-x64",
            os.path.join("vendor", "aarch64-apple-darwin" if arm else "x86_64-apple-darwin", "bin", "codex"))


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

def _real_codex(path, windows=_WINDOWS):
    """The codex.exe behind an npm shim (codex.cmd / codex.ps1 / codex in %APPDATA%\\npm), else the path itself.
    macOS: see _real_codex_mac."""
    if not windows:
        return _real_codex_mac(path)
    lower = path.lower()
    if lower.endswith(".exe"):
        return path
    base = os.path.dirname(path)
    for pkg in (os.path.join(base, "node_modules", "@openai", "codex"),):
        for inner in (os.path.join(pkg, "node_modules", "@openai", "codex-win32-x64", _VENDOR), os.path.join(pkg, _VENDOR)):
            if os.path.isfile(inner):
                return inner
    return path if lower.endswith(".cmd") else None


def _mac_npm_package(pkg):
    """The native Codex inside an npm package folder @openai/codex (its platform package nested or hoisted beside it)."""
    name, vendor = _mac_vendor()
    for inner in (os.path.join(pkg, "node_modules", "@openai", name, vendor),
                  os.path.join(os.path.dirname(pkg), name, vendor), os.path.join(pkg, vendor)):
        if os.path.isfile(inner):
            return inner
    return None


def _real_codex_mac(path):
    """macOS: the native codex behind a link. npm, nvm and bun put a link <bin>/codex to .../@openai/codex/bin/codex.js
    (a Node script; an app started from the Finder has no node on its PATH), so the vendor binary is used instead;
    Homebrew's link leads to the binary itself. None for a script that leads to no binary."""
    real = os.path.realpath(path)
    if real.endswith(".js"):
        return _mac_npm_package(os.path.dirname(os.path.dirname(real)))
    if os.path.isdir(real):
        return None
    return real


def _npm_roots(path_env=None, windows=_WINDOWS):
    if not windows:
        return _npm_roots_mac(path_env)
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


# macOS: where Codex and the npm that installed it usually are. An app started from the Finder gets only
# /usr/bin:/bin:/usr/sbin:/sbin as PATH, so these are looked at whatever PATH says.
def _mac_bin_dirs(home):
    dirs = ["/opt/homebrew/bin", "/usr/local/bin", os.path.join(home, ".npm-global", "bin"), os.path.join(home, ".local", "bin"),
            os.path.join(home, ".bun", "bin"), os.path.join(home, ".volta", "bin")]
    newest = lambda d: [int(x) for x in re.findall(r"\d+", d.replace(home, ""))]   # v22.1.0 before v9.0.0
    dirs += sorted(glob.glob(os.path.join(home, ".nvm", "versions", "node", "*", "bin")), key=newest, reverse=True)
    dirs += sorted(glob.glob(os.path.join(home, ".local", "share", "fnm", "node-versions", "*", "installation", "bin")), key=newest, reverse=True)
    return dirs


def _npm_roots_mac(path_env=None, home=None):
    """npm global folders: <prefix>/lib/node_modules of every bin folder that holds an npm (no npm is run: it is a Node
    script that a Finder-started app cannot run)."""
    home = home or os.path.expanduser("~")
    roots = []
    dirs = [d for d in (path_env if path_env is not None else os.environ.get("PATH", "")).split(os.pathsep) if d] + _mac_bin_dirs(home)
    for d in dirs:
        if os.path.exists(os.path.join(d, "npm")):
            root = os.path.join(os.path.dirname(d), "lib", "node_modules")
            if os.path.isdir(root) and root not in roots:
                roots.append(root)
    return roots


def codex_candidates(path_env=None, manual=None, npm_roots=None, windows=_WINDOWS, home=None):
    """Where a Codex may be, in order: the path the user gave, PATH, the npm global folders, common install places."""
    if not windows:
        return _codex_candidates_mac(path_env, manual, npm_roots, home)
    found = []

    def add(p):
        real = _real_codex(p, True) if p else None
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


def _codex_candidates_mac(path_env=None, manual=None, npm_roots=None, home=None):
    home = home or os.path.expanduser("~")
    found = []

    def add(p):
        real = _real_codex_mac(p) if p else None
        if real and os.path.isfile(real) and real not in found:
            found.append(real)
    if manual:
        add(manual)
    for p in _which_all(["codex"], path_env):
        add(p)
    for root in (npm_roots if npm_roots is not None else _npm_roots_mac(path_env, home)):
        real = _mac_npm_package(os.path.join(root, "@openai", "codex"))
        if real:
            add(real)
    for d in _mac_bin_dirs(home):
        add(os.path.join(d, "codex"))
    return found


def compatible(v):
    return bool(v) and tuple(v) in TESTED_CODEX


def tested_text():
    return ", ".join(version_text(v) for v in TESTED_CODEX)


def find_codex(codex_home, path_env=None, manual=None, npm_roots=None, runner=None, home=None):
    """{"path", "version", "compatible", "manual"} of the best Codex found (a compatible one first), else None."""
    runner = runner or (lambda exe: _run_version(exe, codex_home))
    best = None
    for exe in codex_candidates(path_env, manual, npm_roots, home=home):
        v = runner(exe)
        if not v:
            continue
        item = {"path": exe, "version": version_text(v), "compatible": compatible(v),
                "manual": bool(manual) and os.path.normcase(exe) == os.path.normcase(_real_codex(manual) or "")}
        if item["manual"] or item["compatible"]:
            return item
        best = best or item
    return best
