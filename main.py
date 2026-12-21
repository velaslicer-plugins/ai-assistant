"""AI assistant: a chat window over the 3D view that talks to the Codex installed on this computer through
`codex app-server`, Codex's own protocol (as the official editor extensions do). Nothing is downloaded or installed.

Codex is configured as a chat-only model (no shell, no file writing, no web search, no sub-agents; aia/codex_home.py) and
gets our own short instructions. It can change the model only through the actions in aia/actions.py: when it calls one, this
shell checks the arguments, shows an action card ("Run / Cancel"), runs the command through the assistant core's service
mode and gives the result back to the model.

One conversation per project tab, each with its own app-server process and folder; the conversation lives here and is sent
again whenever the window's web page (re)loads.
"""

import base64
import json
import os
import queue
import subprocess
import threading
import time
import uuid
import webbrowser

from slicer import Failure
from slicer.ui import popup, viewport_button

from .aia import actions, appserver, codex_home, detect, jobs, keystore, limits, native, providers

COMPONENT = "ai-chat"
VIEW = "chat"
VERSION = "0.3.3"
OVERRIDES = "dev-overrides.json"
MAX_IMAGE_BYTES = 20 * 1024 * 1024
NO_WINDOW = 0x08000000 if os.name == "nt" else 0   # creationflags is Windows-only (any other value fails on macOS)
CORE_NAME = "slicer-ai.exe" if os.name == "nt" else "slicer-ai"
DEFAULT_MODEL = "gpt-6.2-sol"
PRECISE_MODEL = "gpt-6.2-astra"
RECOMMENDED_MODELS = (DEFAULT_MODEL, PRECISE_MODEL)
INSTALL_COMMAND = "npm install -g @openai/codex"
INSTALL_URL = "https://developers.openai.com/codex/cli"


def _overrides(data_dir):
    """Developer / test settings in the data folder (normally absent): {"codex": path, "core_exe": path,
    "codex_config_top" / "codex_config_tables": TOML, "env": {...}, "settings": {...}, "auto_prompt": "...",
    "auto_images": [paths], "auto_confirm": seconds (the card's first button; a preview-flow question: "auto_mode", default
    preview), "auto_review": [seconds, "apply" / "modify" / "cancel", words for modify], "auto_undo": seconds,
    "auto_reply": words, or {"text": words, "max": n (default 3), "delay": seconds (default 1)}: sent as the user's
    next message when a turn ends with the assistant asking something (D-PLG-006 22.3)}."""
    try:
        with open(os.path.join(data_dir, OVERRIDES), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def model_entries(raw):
    """model/list's Model objects (codex 0.174: id, model, displayName, hidden, isDefault, defaultReasoningEffort,
    inputModalities, ...) as the settings' list: [{"id", "name", "effort", "default", "usable", "why"}].

    The list is what this Codex and its signed-in account offer; hidden models are not asked for (includeHidden false) and
    skipped if they come anyway. Luna is not offered (D-PLG-006 9). A model that takes no pictures is listed but not usable
    (why "no_image"): every turn can carry pictures and the tools answer with pictures. The two recommended models come first."""
    out = []
    for m in raw or []:
        if not isinstance(m, dict) or m.get("hidden"):
            continue
        mid = str(m.get("model") or m.get("id") or "")
        if not mid or "luna" in mid.lower() or any(e["id"] == mid for e in out):
            continue
        modalities = m.get("inputModalities")
        why = "no_image" if isinstance(modalities, list) and "image" not in modalities else ""
        default = str(m.get("defaultReasoningEffort") or "")
        efforts = _efforts(m.get("supportedReasoningEfforts"))
        if default and default not in efforts:
            efforts.append(default)
        out.append({"id": mid, "name": str(m.get("displayName") or mid), "effort": default, "efforts": efforts,
                    "default": bool(m.get("isDefault")), "usable": not why, "why": why})
    rank = {m: i for i, m in enumerate(RECOMMENDED_MODELS)}
    return sorted(out, key=lambda e: rank.get(e["id"], len(rank)))


def _efforts(raw):
    """supportedReasoningEfforts of a model/list entry as a list of effort names, in Codex's order. Codex 0.174 gives
    ReasoningEffortOption objects {reasoningEffort, description}; plain strings (older or other builds) are taken too."""
    out = []
    for e in raw if isinstance(raw, list) else []:
        name = e.get("reasoningEffort") or e.get("effort") if isinstance(e, dict) else e
        if isinstance(name, str) and name and name not in out:
            out.append(name)
    return out


def choose_model(wanted, entries):
    """(model, effort, missing): the model a turn uses. The wanted one when the account can use it (or when the list is not
    known: Codex then says modelNotFound, D-PLG-006 18.3); otherwise the default, the precise one, the list's own default or
    its first usable model, and missing names the wanted one so that the user is told."""
    if not entries:
        return wanted, "", ""
    usable = [e for e in entries if e["usable"]]
    by_id = {e["id"]: e for e in usable}
    if wanted in by_id:
        return wanted, by_id[wanted]["effort"], ""
    pick = next((by_id[m] for m in RECOMMENDED_MODELS if m in by_id), None)
    pick = pick or next((e for e in usable if e["default"]), None) or (usable[0] if usable else None)
    if pick is None:
        return wanted, "", wanted
    return pick["id"], pick["effort"], wanted


def _brief(tool, ai):
    """One plain line in place of a read-only tool's long technical answer on its card (owner 12-15: "Read the model"
    listed every object with its size); the page keeps the full text behind "Show details". None: the summary as it is."""
    if tool == "model_context":
        objects = ((ai.get("data") or {}).get("objects")) or []
        plates = {o.get("plate") for o in objects if isinstance(o, dict) and o.get("plate") is not None}
        return {"key": "brief_context" if plates else "brief_context_one", "n": len(objects), "p": len(plates)}
    if tool == "cut_keep" and ai.get("stage") == "pictures":
        # the core's summary there is a request to the AI (mark the line on the pictures): the card says what happens
        return {"key": "brief_cut_pictures", "n": len(ai.get("pictures") or []), "p": 0}
    return None


def _undo_note(tool, ui):
    """The line under a written card's undo button: symmetrize / cut_keep replace the mesh and write the paint, two steps
    in the app, so Ctrl+Z is pressed twice there (the button undoes both; C-AI-001 30.4). "" for other tools."""
    return "undo_two_steps" if tool in actions.TWO_STEP_UNDO and ui.get("undoable") else ""


def _picture_url(path):
    """A result picture of the core as a data URL for the card (empty when there is none)."""
    if not path or not os.path.isfile(path) or os.path.getsize(path) > MAX_IMAGE_BYTES:
        return ""
    mime = "image/jpeg" if os.path.splitext(path)[1].lower() in (".jpg", ".jpeg") else "image/png"
    with open(path, "rb") as f:
        return "data:%s;base64,%s" % (mime, base64.b64encode(f.read()).decode())


def _card_images(ui):
    """The core's pictures [{"path", "label"}] (the first is the main one) as [{"src", "label", "path"}] for the card (the
    path for the app's picture viewer, ctx.ui.show_images); an old core's {"compare": path, ...} works too."""
    imgs = ui.get("images") or []
    if isinstance(imgs, dict):
        imgs = [{"path": imgs[k], "label": k} for k in ("compare", "after", "reference", "diff") if imgs.get(k)]
    out = []
    for i in imgs:
        if isinstance(i, dict):
            src = _picture_url(i.get("path"))
            if src:
                out.append({"src": src, "label": str(i.get("label") or ""), "path": os.path.abspath(i["path"])})
    return out


def _image_title(ctx, label):
    """The caption of a core picture: its label key in the UI language (img_front: "Expected look (front)"), else the label
    as it is (a new tool may give a sentence)."""
    label = str(label or "")
    return ctx.text("@img_" + label) if label and label in IMAGE_LABELS else label


IMAGE_LABELS = ("compare", "front", "iso", "reference", "diff", "after", "overlay", "regions", "before", "hidden",
                "regions_photo", "regions_view", "palettes", "palette", "view", "plan")


def _cfg(app):
    """The app's provider (a test's stand-in app without one: Codex)."""
    fn = getattr(app, "provider", None)
    return fn() if fn else providers.resolve({})


def _caps(app, model):
    fn = getattr(app, "caps", None)
    return fn(model) if fn else {"vision": True, "tools": True}


class Need(Exception):
    """Codex cannot run yet: no_codex, unverified, sign_in, or failed: detail; another provider: key_missing, base_url."""


class Conversation:
    """The chat of one project tab: its transcript (what the page shows), its Codex app-server and thread, its pending
    action cards."""

    def __init__(self, app, workspace):
        self.app = app
        self.workspace = workspace
        self.items = []
        self.outbox = queue.Queue()
        self.lock = threading.RLock()
        self.client = None
        self.job = None
        self.core = None
        self.core_turn = threading.Lock()   # one core command at a time (the core answers "busy" to a second one)
        self.thread_id = None
        self.turn_id = None
        self.turn_done = threading.Event()
        self.busy = False
        self.cards = {}            # action card id -> {"event", "decision"}
        self.login = None          # threading.Event while a sign-in waits for account/login/completed
        self.streamed = set()      # agent message items shown from their deltas
        self.folder = os.path.join(app.data_dir, "sessions", workspace)
        os.makedirs(self.folder, exist_ok=True)
        self.badge = "none"
        self.popup_visible = False
        self.remembered = None     # "preview" / "direct": the user ticked "remember my choice" (this conversation)
        self.revising = False      # the user pressed Modify on a preview: the next preview-flow action previews again
        self.notes = []            # what the user did on cards since the last turn, told to the model with the next message
        self.turn_serial = 0       # counts the turns; stopped_serial: the last one the user stopped
        self.stopped_serial = -1
        self.scene = app.scenes.get(workspace) if hasattr(app, "scenes") else None   # objects and selection (on_scene)
        self.rate_limits = {}      # the last account/rateLimits snapshot (merged updates)
        self.limit_turn = -1       # the turn whose limit card is shown (error and turn/completed both report it)
        self.pick_lock = threading.Lock()
        self.pick_wanted = None
        self.model_name = ""        # the AI model the thread runs on now (thread/start, or the last turn/start that changed it)
        self.model_effort = ""
        self.model_warned = set()   # wanted models the user was told are not available (once each per conversation)
        self.client_lock = threading.Lock()   # one app-server start at a time (a turn and the settings' model list)
        self.turn_from = 0         # items[turn_from:] belong to the running turn (tests: auto_reply)
        self.auto_replies = 0

    # ------------------------------------------------------------------ transcript

    def add(self, kind, **fields):
        item = dict(fields, id=fields.get("id") or uuid.uuid4().hex[:12], kind=kind)
        with self.lock:
            self.items.append(item)
            # a copy, queued under the lock: stream() goes on adding deltas to the item itself and queues each as an
            # "append"; the page got them twice when the queued item already held them
            self.outbox.put({"type": "item", "item": dict(item)})
        return item

    def patch(self, item_id, **fields):
        with self.lock:
            for it in self.items:
                if it["id"] == item_id:
                    it.update(fields)
                    break
        self.outbox.put({"type": "patch", "id": item_id, "fields": fields})

    def stream(self, kind, text):
        with self.lock:
            last = self.items[-1] if self.items else None
            if last is not None and last["kind"] == kind and not last.get("closed"):
                last["text"] += text
                self.outbox.put({"type": "append", "id": last["id"], "text": text})
                return
        self.add(kind, text=text)

    def close_stream(self):
        with self.lock:
            for it in self.items:
                if it["kind"] in ("agent", "thought"):
                    it["closed"] = True

    def snapshot(self):
        with self.lock:
            return {"type": "reset", "items": [dict(i) for i in self.items], "busy": self.busy, "scene": self.scene,
                    "ai_model": self.model_state()}

    # ------------------------------------------------------------------ the AI model (D-PLG-006 9)

    def model_state(self):
        """What the page shows beside "AI model": the model the next turn uses and its reasoning effort; running is the
        model the thread runs on now (different: the choice takes effect from the next message); missing is a chosen model
        the account cannot use."""
        model, effort, missing = self.app.model_preview()
        if not effort and self.model_name == model and self.model_effort and _cfg(self.app)["kind"] == providers.CODEX:
            effort = self.model_effort   # no choice known (list not read yet): what the running thread uses
        cfg = _cfg(self.app)
        return {"model": model, "effort": effort, "missing": missing, "running": self.model_name, "provider": cfg["id"],
                "caps": _caps(self.app, model), "local": cfg["local"]}

    def post_model(self):
        self.outbox.put({"type": "ai_model", "state": self.model_state()})

    def warn_model(self, missing, used):
        """The chosen model is not on the account's list: one card per conversation and model, with a Settings button."""
        if not missing or missing in self.model_warned:
            return
        self.model_warned.add(missing)
        self.add("model_notice", wanted=missing, used=used if used != missing else "")

    def model_switch(self):
        """turn/start fields that move the thread to the model chosen since it started (from this turn on), else {}."""
        model, effort, missing = self.app.model(self.client)
        self.warn_model(missing, model)
        if not model or (model == self.model_name and (not effort or effort == self.model_effort)):
            return {}
        self.app.log("model %s %s -> %s %s" % (self.model_name, self.model_effort, model, effort))
        out = {}
        if model != self.model_name:
            out["model"] = model
        if effort:
            out["effort"] = effort   # Codex: "for this turn and subsequent turns"; another provider: its request field
        self.model_name, self.model_effort = model, effort or (self.model_effort if model == self.model_name else "")
        self.post_model()
        return out

    def refresh_models(self):
        """The settings panel opened: read the account's model list again (in the background) and send it to the page."""
        if self.app.test_model():
            self.outbox.put({"type": "settings_models", "models": self.app.model_list or [], "error": ""})
            return

        def run():
            error = ""
            try:
                self.app.models(self.start_client(), refresh=True)
            except Need as ex:
                error = str(ex)
            except (appserver.AppServerError, OSError) as ex:
                error = "failed"
                self.app.log("model/list failed: %r" % (ex,))
            self.outbox.put({"type": "settings_models", "models": self.app.model_list or [], "error": error})
            self.post_model()
        threading.Thread(target=run, name="ai-models", daemon=True).start()

    # ------------------------------------------------------------------ the model list (D-PLG-006 18.1)

    def set_scene(self, scene):
        """The tab's objects and selection changed (on_scene): the page's list follows."""
        self.scene = scene
        self.outbox.put({"type": "scene", "scene": scene})

    def current_object(self):
        """The one object selected in the tab (the list shows it), else None."""
        sel = (self.scene or {}).get("selected") or []
        return sel[0] if len(sel) == 1 else None

    def current_line(self):
        """The line in front of each message that tells the model which model the tools work on."""
        if self.scene is None:
            return ""
        objs = self.scene.get("objects") or []
        zh = self.app.lang.startswith("zh")
        i = self.current_object()
        if self.assembling():
            # assembling works on the whole project; the list shows "whole project" (owner 12-15)
            line = ("[当前模型] 正在拼装：作用于整个工程（所有盘上的 %d 个模型），和选中的模型无关" if zh else
                    "[current model] assembling: the whole project (all %d models on every plate); the selection does not matter") % len(objs)
        elif i is not None:
            o = next((x for x in objs if x.get("index") == i), {})
            plate = o.get("plate")
            where = ("（盘 %d）" % (plate + 1) if zh else " (plate %d)" % (plate + 1)) if isinstance(plate, int) else ""
            line = ("[当前模型] 对象 %d「%s」%s" if zh else "[current model] object %d \"%s\"%s") % (i, o.get("name") or "", where)
            size = o.get("size")
            if isinstance(size, list) and len(size) == 3 and all(isinstance(x, (int, float)) for x in size):
                # measured now: the user may have changed or undone things in the app since the last answer
                line += ("，现在 %s mm（以这个为准）" if zh else ", now %s mm (use this)") % "×".join("%g" % round(x, 1) for x in size)
        elif not objs:
            line = "[当前模型] 工程里没有模型" if zh else "[current model] the project has no model"
        elif len(self.scene.get("selected") or []) > 1:
            line = ("[当前模型] 选中了 %d 个模型" if zh else "[current model] %d models are selected") % len(self.scene["selected"])
        else:
            line = ("[当前模型] 未选择（工程里有 %d 个模型）" if zh else "[current model] none selected (the project has %d models)") % len(objs)
        return line + "\n"

    def assembling(self):
        """The latest action of this chat is an assembly one (find_parts, assemble_parts, remove_parts, D-PLG-006 29)."""
        with self.lock:
            for it in reversed(self.items):
                if it["kind"] == "action":
                    return it.get("tool") in actions.ASSEMBLY
        return False

    def pick(self, index):
        """The list's choice: the app selects that object (the 3D view shows it; on_scene then brings the list along)."""
        exe = self.app.info.get("slicer_cli") or ""
        if not exe or not os.path.isfile(exe):
            return

        with self.lock:
            self.pick_wanted = int(index)          # quick changes: only the last choice is carried out, one at a time

        def run():
            with self.pick_lock:
                with self.lock:
                    wanted, self.pick_wanted = self.pick_wanted, None
                if wanted is None:
                    return
                argv = [exe, "--data-dir", self.app.info.get("data_root", ""), "selection", "set", "--object", str(wanted),
                        "--session", self.workspace]
                ok = False
                try:
                    p = subprocess.run(argv, capture_output=True, timeout=60, creationflags=NO_WINDOW)
                    ok = p.returncode == 0
                    if not ok:
                        self.app.log("selection.set %s: %s" % (wanted, p.stdout.decode("utf-8", "replace").strip()[-300:]))
                except (OSError, subprocess.SubprocessError) as ex:
                    self.app.log("selection.set failed: %r" % (ex,))
                if not ok:
                    # the app did not select it (another page, busy): the list goes back to what is really selected
                    self.outbox.put({"type": "scene", "scene": self.scene})
        threading.Thread(target=run, name="ai-pick", daemon=True).start()

    # ------------------------------------------------------------------ errors the user can act on (D-PLG-006 18.3)

    def report_error(self, err, default_code):
        """A Codex error: a limit / model / sign-in card when it is one (once per turn), else the plain error line."""
        err = err if isinstance(err, dict) else {}
        found = limits.card(err, None, self.model_name)
        if found is None:
            self.add("error", code=limits.code_of(err.get("codexErrorInfo")) or default_code, text=err.get("message") or "")
            return
        if self.limit_turn == self.turn_serial:
            return
        self.limit_turn = self.turn_serial
        cfg = _cfg(self.app)
        if cfg["kind"] != providers.CODEX:
            found["provider"] = cfg["id"]     # the card names the provider and its own remedy, not Codex
        if found["reason"] in limits.TIMED:
            found["resets_at"] = limits.resets_at(self.rate_limits)
        item = self.add("limit", **found)
        client = self.client
        if found["reason"] in limits.TIMED and not found["resets_at"] and client is not None:
            # this runs on the app-server's reader thread: ask for the time on another one, then update the card
            def ask():
                try:
                    got = client.request("account/rateLimits/read", None, timeout=10) or {}
                except Exception:   # noqa: BLE001 - the card stays without a time
                    return
                self.rate_limits = limits.merge(self.rate_limits, got.get("rateLimits") or {})
                at = limits.resets_at(self.rate_limits)
                if at:
                    self.patch(item["id"], resets_at=at)
            threading.Thread(target=ask, name="ai-limits", daemon=True).start()

    def set_busy(self, value):
        self.busy = value
        self.outbox.put({"type": "busy", "value": value})
        self.set_badge("busy" if value else "unread")

    def set_badge(self, kind):
        if self.badge == "attention" and kind == "busy":
            return
        self.badge = kind
        self.outbox.put({"type": "_badge", "kind": kind})

    # ------------------------------------------------------------------ Codex

    def _env(self):
        env = dict(os.environ)
        for key in ("OPENAI_API_KEY", "CODEX_API_KEY"):
            env.pop(key, None)      # ChatGPT sign-in only
        if self.app.settings.get("local_login"):
            env.pop("CODEX_HOME", None)   # the user's own Codex folder and sign-in (their choice)
        else:
            env["CODEX_HOME"] = self.app.codex_home
        env.update(self.app.overrides.get("env") or {})
        return env

    def start_client(self):
        """The app-server of this tab, initialized (no thread yet)."""
        with self.client_lock:
            return self._start_client()

    def _start_client(self):
        with self.lock:
            if self.client is not None and not self.client.closed:
                return self.client
        if getattr(self.app, "stopping", False):
            raise Need("failed: the assistant is being unloaded")
        cfg = _cfg(self.app)
        if cfg["kind"] != providers.CODEX:
            # another provider (D-PLG-006 30): the plugin's own loop, no process; the same notifications as Codex
            if providers.valid_base_url(cfg["base_url"]):
                raise Need("base_url")
            key = keystore.load(self.app.data_dir, cfg["id"], providers.host_of(cfg["base_url"]))
            if not key and cfg["key_kind"] == "required" and cfg.get("auth") != "console":
                raise Need("key_missing")
            client = self.app.native_client(cfg, key, self._on_notice, self._on_request, self._on_exit)
            with self.lock:
                self.client, self.job = client, None
            return client
        codex = self.app.codex_path()
        self.app.prepare_home()
        argv = [codex]
        for o in codex_home.OVERRIDES:
            argv += ["-c", o]
        argv.append("app-server")
        job = jobs.Job()
        client = appserver.Client(argv, self._env(), self.folder, self._on_notice, self._on_request, self._on_exit,
                                  log=self.app.log, creationflags=NO_WINDOW)
        job.add(client.proc.pid)
        with self.lock:
            self.client, self.job = client, job
        client.initialize()
        return client

    def ensure(self):
        """App-server, sign-in and thread ready; raises Need."""
        with self.lock:
            if self.client is not None and not self.client.closed and self.thread_id:
                return
        client = self.start_client()
        if not self.app.test_model():
            account = client.account() or {}
            if account.get("account") is None and account.get("requiresOpenaiAuth", True):
                raise Need("sign_in")
        model, effort, missing = self.app.model(client)
        self.warn_model(missing, model)
        params = {"model": model, "sandbox": "read-only", "approvalPolicy": "never", "ephemeral": True, "cwd": self.folder,
                  "baseInstructions": actions.INSTRUCTIONS_ZH if self.app.lang.startswith("zh") else actions.INSTRUCTIONS_EN,
                  "dynamicTools": actions.dynamic_tools()}
        if isinstance(client, native.NativeClient):
            params["effort"] = effort   # another provider: its request field from the first message (Codex: turn/start)
        try:
            result = client.start_thread(params)
        except appserver.AppServerError as ex:
            raise Need("failed: %s" % ex)
        self.thread_id = ((result or {}).get("thread") or {}).get("id")
        self.model_name = (result or {}).get("model") or model
        self.model_effort = (result or {}).get("reasoningEffort") or effort
        self.post_model()

    def stop_client(self):
        with self.lock:
            client, job, core = self.client, self.job, self.core
            self.client = self.job = self.core = None
            self.thread_id = None
            self.model_name = self.model_effort = ""
        if client is not None:
            client.stop()
        if core is not None:
            core.stop()
        if job is not None:
            job.kill()

    def processes(self):
        """(job, [processes]) of this chat now: what shutdown kills when stop_client does not end them in time."""
        with self.lock:
            procs = [x.proc for x in (self.client, self.core) if x is not None and getattr(x, "proc", None) is not None]
            return self.job, procs

    def _on_exit(self, code, stderr):
        with self.lock:
            was = self.client
            self.client = None
            self.thread_id = None
        self.turn_done.set()
        if was is not None and code not in (0, None):
            self.add("error", code="codex_exited", text=str(code))
            self.app.log("codex exited %s: %s" % (code, stderr[-2000:]))

    def _on_notice(self, method, params):
        if method == "vela/notice":
            # another provider's own card (aia/native.py): no model, no tools, no pictures, refused, ...
            self.close_stream()
            self.add("provider_notice", code=str(params.get("code") or ""), text=str(params.get("text") or ""),
                     provider=_cfg(self.app)["id"])
            return
        if method == "item/agentMessage/delta":
            self.streamed.add(params.get("itemId"))
            self.stream("agent", params.get("delta") or "")
        elif method in ("item/reasoning/summaryTextDelta", "item/reasoning/textDelta"):
            self.stream("thought", params.get("delta") or "")
        elif method == "turn/started":
            self.turn_id = (params.get("turn") or {}).get("id")
        elif method == "turn/completed":
            turn = params.get("turn") or {}
            if turn.get("id") and self.turn_id and turn.get("id") != self.turn_id:
                return   # the end of an earlier turn (a dropped connection's) must not end this one
            if turn.get("status") == "failed":
                self.report_error(turn.get("error") or {}, "turn_failed")
            self.turn_done.set()
        elif method in ("item/started", "item/completed"):
            item = params.get("item") or {}
            kind = item.get("type")
            if kind == "agentMessage" and method == "item/completed" and item.get("id") not in self.streamed and item.get("text"):
                self.stream("agent", item["text"])   # a reply that came whole, without deltas
                self.close_stream()
            if kind in ("fileChange", "commandExecution", "webSearch", "mcpToolCall") and method == "item/completed":
                # never allowed here; shown so a refused file change can be seen
                self.close_stream()
                self.add("refused", reason={"fileChange": "file", "commandExecution": "command", "webSearch": "network"}.get(kind, "tool"),
                         status=item.get("status") or "")
        elif method == "error":
            if not params.get("willRetry"):
                self.report_error(params.get("error") or {}, "codex_error")
        elif method == "account/rateLimits/updated":
            self.rate_limits = limits.merge(self.rate_limits, params.get("rateLimits") or {})
        elif method == "account/login/completed":
            if params.get("success"):
                self.add("status", code="signed_in")
                with self.app.lock:
                    self.app.model_list = None   # the account's own models are read again with the next turn
            else:
                self.add("error", code="sign_in_failed", text=params.get("error") or "")
            if self.login is not None:
                self.login.set()

    def _on_request(self, rid, method, params):
        if method == "item/tool/call":
            threading.Thread(target=self._tool_call, args=(rid, params), name="ai-action", daemon=True).start()
        elif method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
            self.client.respond(rid, {"decision": "decline"})
            self.add("refused", reason="file" if "fileChange" in method else "command")
        elif method in ("execCommandApproval", "applyPatchApproval"):
            self.client.respond(rid, {"decision": "denied"})
            self.add("refused", reason="file" if "Patch" in method else "command")
        else:
            self.client.respond_error(rid, -32601, "not supported by this client")

    # ------------------------------------------------------------------ actions

    def _tool_call(self, rid, params):
        try:
            self._tool_call_inner(rid, params)
        except Exception as ex:   # never leave a tool call unanswered (the turn would hang)
            self.app.log("action failed: %r" % (ex,))
            try:
                self.client.respond(rid, actions.declined("the action failed: %s" % ex))
            except Exception:
                pass

    def _tool_call_inner(self, rid, params):
        serial = self.turn_serial
        tool = params.get("tool")
        args, why = actions.check(tool, params.get("arguments"), self.folder)
        client = self.client
        if args is None:
            self.app.log("action refused (%s): %s" % (tool, why))
            client.respond(rid, actions.declined("invalid arguments: " + why))
            return
        self.close_stream()
        current = self.current_object()
        if current is not None and actions.takes_object(tool, args):
            args = dict(args, object=current)   # the model in the list (= the one selected in the 3D view)
        shown = actions.shown_args(args)
        picture = os.path.basename(args.get("image", "")) if "image" in args else ""
        flow = actions.flow(tool)
        if flow == "choice":
            self._choose_way(rid, tool, args, shown, serial)
            return
        if flow == "remove":
            self._ask_remove(rid, tool, args, shown)
            return
        if flow == "preview" and not actions.writes(tool, args):
            flow = None   # a check or pictures for the model (symmetrize check_only, cut_keep without a cut): nothing to ask
            confirm = False
        else:
            confirm = actions.needs_confirmation(tool)
        if flow == "preview":
            mode, card = self._choose_mode(tool, shown, picture)
            if mode is None:
                client.respond(rid, actions.declined("the user cancelled this action"))
                return
            args = dict(args, mode=mode)
        elif flow == "refine":
            # the user already said yes to refining in the chat: always a preview, no "preview or direct" question
            card = self.add("action", tool=tool, args=shown, image=picture, status="running", mode="preview", remembered=True)
            args = dict(args, mode="preview")
        else:
            card = self.add("action", tool=tool, args=shown, image=picture, status="waiting" if confirm else "running")
            if confirm:
                decision, _ = self._wait(card["id"])
                if decision != "run":
                    self.patch(card["id"], status="declined")
                    client.respond(rid, actions.declined("the user declined this action"))
                    return
                self.patch(card["id"], status="running")
        try:
            result = self.run_core(tool, args, card["id"])
        except Exception as ex:   # the core could not be started or answered badly: the model hears it, the turn goes on
            self.app.log("core failed: %r" % (ex,))
            result = {"ok": False, "error": {"code": "core_failed", "message": str(ex)}}
        ai, ui = actions.split(result)
        ai = actions.tidy(tool, ai)
        self._show_result(card["id"], ai, ui)
        if ai.get("ok") and ui.get("stage") == "done" and ui.get("unused"):
            # the parts the assembly left over (D-PLG-006 29): the plugin asks the user itself
            self._offer_remove(ui["unused"])
            ai = dict(ai, next="The plugin is asking the user on a card whether to delete or keep the parts the assembly did "
                               "not use (delete first). Do not ask about them and do not call remove_parts now.")
        if self.stopped_serial == serial and ai.get("ok") and ui.get("stage") in ("preview", "done"):
            # the user pressed Stop while the core worked: the model never gets this answer; the next message tells it
            # (else it calls the action again)
            self.app.log("card %s %s after stop" % (card["id"], ui.get("stage")))
            with self.lock:
                self.notes.append(("late_" + ui.get("stage"), card, ui.get("summary") or ""))
        try:
            client.respond(rid, actions.tool_result(ai))
        except appserver.AppServerError:
            pass

    def _choose_way(self, rid, tool, args, shown, serial):
        """The colouring question (D-PLG-006 27): the core reads the printer's filaments; when they are known the card asks
        with two buttons "like the photo's colours" / "combine the printer's filaments" (the user picks, not the model);
        unknown: no question, the answer is photo with the reason."""
        card = self.add("action", tool=tool, args=shown, image="", status="running")
        try:
            result = self.run_core(tool, args, card["id"])
        except Exception as ex:
            self.app.log("core failed: %r" % (ex,))
            result = {"ok": False, "error": {"code": "core_failed", "message": str(ex)}}
        ai, ui = actions.split(result)
        data = ai.get("data") or {}
        if not ai.get("ok") or not data.get("available"):
            reason = data.get("reason") or (ai.get("error") if isinstance(ai.get("error"), str) else "")
            self.patch(card["id"], status="done", way="photo", summary=ui.get("summary") or reason or "", hint="")
            answer = {"ok": True, "choice": "photo", "asked": False, "reason": reason, "printer": data,
                      "note": "The printer's filaments are unknown: tell the user the reason in one sentence and colour "
                              "the model like the photo."}
        else:
            self.patch(card["id"], status="choosing", summary=ui.get("summary") or "")
            auto = self.app.overrides.get("auto_way") or "photo"   # tests only
            decision, _ = self._wait(card["id"], auto=auto)
            if decision not in actions.WAYS:
                self.patch(card["id"], status="declined")
                self.client.respond(rid, actions.declined("the user cancelled the colouring question"))
                return
            self.patch(card["id"], status="done", way=decision)
            answer = {"ok": True, "choice": decision, "asked": True, "printer": data}
        self.app.log("card %s way %s" % (card["id"], answer["choice"]))
        try:
            self.client.respond(rid, actions.tool_result(answer))
        except appserver.AppServerError:
            pass

    def _ask_remove(self, rid, tool, args, shown):
        """The parts an assembly left over (D-PLG-006 29): the card asks "delete or keep" with buttons, delete first (the
        owner's default); only Delete runs the core."""
        card = self.add("action", tool=tool, args=shown, image="", status="removing")
        auto = self.app.overrides.get("auto_remove") or "delete"   # tests only
        decision, _ = self._wait(card["id"], auto=auto)
        if decision != "delete":
            self.patch(card["id"], status="done", summary="", kept=True)
            self.app.log("card %s kept" % card["id"])
            answer = {"ok": True, "kept": True, "note": "The user keeps these parts; they stay in the project. Do not ask again."}
            try:
                self.client.respond(rid, actions.tool_result(answer))
            except appserver.AppServerError:
                pass
            return
        self.patch(card["id"], status="running")
        try:
            result = self.run_core(tool, args, card["id"])
        except Exception as ex:
            self.app.log("core failed: %r" % (ex,))
            result = {"ok": False, "error": {"code": "core_failed", "message": str(ex)}}
        ai, ui = actions.split(result)
        self._show_result(card["id"], ai, ui)
        try:
            self.client.respond(rid, actions.tool_result(ai))
        except appserver.AppServerError:
            pass

    def _offer_remove(self, unused):
        """After an assembly was written: a card listing the parts it did not use, "delete" (the default) or "keep"
        (owner 12-15). Runs on its own thread; the model hears the outcome with the user's next message."""
        # the objects are named by their ids: the list may change before the user answers (an undo, a deletion)
        ids = [int(u["id"]) for u in unused if isinstance(u, dict) and u.get("id") is not None]
        if not ids:
            return
        shown = {"objects": ["#%s %s" % (u.get("object"), u.get("name") or "") for u in unused if isinstance(u, dict)]}

        def work():
            card = self.add("action", tool="remove_parts", args=shown, image="", status="removing")
            auto = self.app.overrides.get("auto_remove") or "delete"   # tests only
            decision, _ = self._wait(card["id"], auto=auto)
            if decision != "delete":
                self.patch(card["id"], status="done", summary="", kept=True)
                with self.lock:
                    self.notes.append(("kept", card, ""))
                self.set_badge("busy" if self.busy else "none")
                return
            self.patch(card["id"], status="running")
            try:
                result = self.run_core("remove_parts", {"ids": ids}, card["id"])
            except Exception as ex:
                result = {"ok": False, "error": {"code": "core_failed", "message": str(ex)}}
            ai, ui = actions.split(result)
            self._show_result(card["id"], ai, ui)
            with self.lock:
                self.notes.append(("removed" if ai.get("ok") else "remove_failed", card, ui.get("summary") or ""))
            self.set_badge("busy" if self.busy else "unread")
        threading.Thread(target=work, name="ai-remove", daemon=True).start()

    def _wait(self, card_id, auto=None):
        """Blocks until the card's buttons decide (or the turn is stopped: "cancel"). auto: tests only."""
        wait = {"event": threading.Event(), "decision": None, "remember": False}
        with self.lock:
            self.cards[card_id] = wait
        self.set_badge("attention")
        delay = self.app.overrides.get("auto_confirm")   # tests only: seconds before the first button is pressed
        if delay is not None and delay is not False:
            def press():
                wait["decision"] = auto or "run"
                wait["event"].set()
            threading.Timer(float(delay), press).start()
        wait["event"].wait()
        with self.lock:
            self.cards.pop(card_id, None)
        self.badge = "none"
        self.set_badge("busy")
        return wait["decision"], wait["remember"]

    def _choose_mode(self, tool, shown, picture):
        """The question card of a preview-flow action: "preview first or finish directly?", asked with
        buttons (the model cannot answer it). A remembered choice, or Modify on the last preview, skips the question.
        Returns ("preview" / "direct" / None when cancelled, the card); the card is the action's card from then on."""
        mode = None
        if self.revising:
            mode, self.revising = "preview", False
        elif self.remembered in actions.MODES:
            mode = self.remembered
        card = self.add("action", tool=tool, args=shown, image=picture, status="asking" if mode is None else "running",
                        mode=mode or "", remembered=bool(mode))
        self.app.log("card %s %s" % (card["id"], "asking" if mode is None else "mode " + mode))
        if mode is None:
            auto = self.app.overrides.get("auto_mode") or "preview"   # tests only
            decision, remember = self._wait(card["id"], auto=auto)
            if decision not in actions.MODES:
                self.patch(card["id"], status="declined")
                return None, card
            mode = decision
            if remember:
                self.remembered = mode
            self.patch(card["id"], status="running", mode=mode)
        return mode, card

    def _show_result(self, card_id, ai, ui):
        ok = bool(ai.get("ok"))
        error = ai.get("error")
        message = ai.get("message") or (error.get("message") if isinstance(error, dict) else error) or ""
        stage = ui.get("stage") if ok else None
        if stage == "preview":
            # a newer preview replaces one still waiting for review
            with self.lock:
                older = [it for it in self.items if it["kind"] == "action" and it.get("status") == "preview" and it["id"] != card_id]
            for it in older:
                self.patch(it["id"], status="replaced")
                self._discard(it)
            self.patch(card_id, status="preview", summary=ui.get("summary") or message, ask=ai.get("ask"),
                       images=_card_images(ui), preview_id=ui.get("preview_id") or "", step="", undoable=False, force=False,
                       lines=ui.get("lines") or [], warnings=ui.get("warnings") or [])
            self.set_badge("attention")
            self.app.log("card %s preview %s" % (card_id, ui.get("preview_id") or ""))
            self._auto_review(card_id)
            return
        self.app.log("card %s %s" % (card_id, "done" if ok else "failed: " + str(message)[:200]))
        hint = ("pick_other_model" if ui.get("unsuitable") else "choose_model" if ui.get("choose_model")
                else "core_outdated" if ui.get("core_outdated") else "")
        # a failure with a question for the user shows that (in plain words), not the core's technical message
        summary = ui.get("summary") or ("" if not ok and (ai.get("ask") or ui.get("core_outdated")) else message)
        with self.lock:
            tool = next((it.get("tool") for it in self.items if it["id"] == card_id), None)
        self.patch(card_id, status="done" if ok else "failed", summary=summary, hint=hint, brief=_brief(tool, ai) if ok else None,
                   ask=ai.get("ask"), images=_card_images(ui) if ok else [],
                   step=ui.get("step") or "", undoable=bool(ui.get("undoable")), undo_note=_undo_note(tool, ui),
                   lines=ui.get("lines") or [] if ok else [], warnings=ui.get("warnings") or [] if ok else [])
        delay = self.app.overrides.get("auto_undo")   # tests only: seconds before the card's undo button is pressed
        if ok and ui.get("undoable") and delay is not None and delay is not False:
            threading.Timer(float(delay), lambda: self.undo_card(card_id)).start()

    # ------------------------------------------------------------------ preview cards

    def _auto_review(self, card_id):
        """Tests only. auto_view: [seconds, picture index] opens the card's pictures in the app's viewer (as a click on one;
        slicer-cli ui.image_viewer inspects and closes it); auto_review: one [seconds, "apply" / "modify" / "cancel", words for
        modify] per preview, in order."""
        view = self.app.overrides.get("auto_view")
        if view:
            threading.Timer(float(view[0]), lambda: self.outbox.put({"type": "_view", "card": card_id, "index": int(view[1])})).start()
        steps = self.app.overrides.get("auto_review")
        if steps and not isinstance(steps[0], list):
            steps = [steps]
        if steps:
            n = getattr(self, "_reviews", 0)
            self._reviews = n + 1
            if n < len(steps):
                step = steps[n]
                threading.Timer(float(step[0]), lambda: self.review(card_id, step[1], step[2] if len(step) > 2 else "")).start()

    def review(self, card_id, decision, text=""):
        """The preview card's buttons: apply (write it as computed), modify (the user says what to change; the next
        message goes to the model with a note) or cancel (nothing is written)."""
        with self.lock:
            card = next((it for it in self.items if it["id"] == card_id), None)
        if card is None or card.get("status") != "preview":
            return
        if decision == "apply":
            self.patch(card_id, status="applying")

            def work():
                try:
                    result = self.run_core("apply_preview", {"preview_id": card["preview_id"], "force": bool(card.get("force"))}, card_id)
                except Exception as ex:
                    result = {"ok": False, "error": {"code": "core_failed", "message": str(ex)}}
                ai, ui = actions.split(result)
                code = ai.get("error") if isinstance(ai.get("error"), str) else (ai.get("error") or {}).get("code")
                self.app.log("card %s apply %s" % (card_id, "ok" if ai.get("ok") else "failed: %s" % code))
                if ai.get("ok"):
                    self.patch(card_id, status="done", summary=ui.get("summary") or "", images=_card_images(ui) or card.get("images"),
                               step=ui.get("step") or "", undoable=bool(ui.get("undoable")), ask=None,
                               undo_note=_undo_note(card.get("tool"), ui))
                    self.notes.append(("applied", card, ui.get("summary") or ""))
                    if ui.get("unused"):
                        self._offer_remove(ui["unused"])
                    delay = self.app.overrides.get("auto_undo")
                    if ui.get("undoable") and delay is not None and delay is not False:
                        threading.Timer(float(delay), lambda: self.undo_card(card_id)).start()
                elif code == "changed_since":
                    # the paint changed after the preview: the question on the card, Apply again writes anyway
                    self.patch(card_id, status="preview", ask=ai.get("ask") or ai.get("message") or "", force=True)
                else:
                    self.patch(card_id, status="preview", ask=ai.get("ask") or ai.get("message") or code or "")
                self.set_badge("unread")
            threading.Thread(target=work, daemon=True).start()
        elif decision == "modify":
            self.app.log("card %s modify" % card_id)
            self.patch(card_id, status="modifying")
            self._discard(card)
            self.revising = True
            self.notes.append(("modify", card, ""))
            self.outbox.put({"type": "focus", "hint": "modify"})
            if text:   # tests only: the user's words, once the model's reply to the preview is over
                def later():
                    for _ in range(600):
                        if not self.busy:
                            break
                        time.sleep(0.5)
                    self.send(text, [])
                threading.Thread(target=later, daemon=True).start()
        else:
            self.patch(card_id, status="cancelled")
            self._discard(card)
            self.notes.append(("cancelled", card, ""))

    def view_images(self, ctx, card_id, index):
        """A click on a picture of a card or of the user's message: the app shows all pictures of that item over its whole
        main window (ctx.ui.show_images). The paths are in this plugin's data folder: the core writes its
        pictures under work/, the user's pictures are saved under sessions/."""
        with self.lock:
            item = next((it for it in self.items if it["id"] == card_id), None)
        if item is None:
            return
        if item.get("kind") == "user":
            paths = list(item.get("paths") or [])
            mine = ctx.text("@img_attached")
            titles = [mine + (" %d" % (n + 1) if len(paths) > 1 else "") for n in range(len(paths))]
        else:
            pics = [p for p in item.get("images") or [] if p.get("path")]
            paths = [p["path"] for p in pics]
            titles = [_image_title(ctx, p.get("label")) for p in pics]
        if not paths or not hasattr(ctx.ui, "show_images"):   # an app without the viewer API: nothing to show
            return
        try:
            ctx.ui.show_images(paths, max(0, min(int(index or 0), len(paths) - 1)), titles)
        except Failure as ex:
            self.app.log("pictures not shown: %s" % ex)

    def _discard(self, card):
        if not card.get("preview_id"):
            return
        preview_id = card["preview_id"]

        def work():
            try:
                self.run_core("discard_preview", {"preview_id": preview_id}, None)
            except Exception as ex:
                self.app.log("discard failed: %r" % (ex,))
        threading.Thread(target=work, daemon=True).start()

    def _take_notes(self):
        """The card decisions since the last turn, as the plugin's note in front of the user's message (the model does
        not see the buttons)."""
        with self.lock:
            notes, self.notes = self.notes, []
        zh = self.app.lang.startswith("zh")
        lines = []
        for what, card, summary in notes:
            name = card.get("tool") or ""
            if what == "late_preview" and card.get("status") != "preview":
                continue   # the user already pressed Apply / Modify / Cancel on it: that note says so
            if zh:
                lines.append({"applied": "用户在 %s 的预览卡片上点了“应用”，已写入模型。%s" % (name, summary),
                              "modify": "用户在 %s 的预览卡片上点了“修改”，没有写入；下面是用户要改的地方，请按要求带上原来的参考图再调用一次。" % name,
                              "cancelled": "用户取消了 %s 的预览，模型没有改动。" % name,
                              "late_preview": "用户按“停止”之后，你刚才调用的 %s 算完了：效果图已经出来了，在卡片上等用户确认（应用 / 修改 / 取消），"
                                              "还没有写入模型。不要再调用一次。" % name,
                              "late_done": "用户按“停止”之后，你刚才调用的 %s 完成了，已经写入模型。%s 不要再调用一次。" % (name, summary),
                              "removed": "用户在卡片上选了删除拼装没用上的零件，已删除（可撤销）。%s" % summary,
                              "kept": "用户在卡片上选了保留拼装没用上的零件，不要再问。",
                              "remove_failed": "删除拼装没用上的零件没有成功：%s" % summary}[what])
            else:
                lines.append({"applied": "The user pressed Apply on the %s preview; it was written. %s" % (name, summary),
                              "modify": "The user pressed Modify on the %s preview (nothing written); their message says what to change: call it again with the same picture." % name,
                              "cancelled": "The user cancelled the %s preview; nothing was changed." % name,
                              "late_preview": "Your last %s call finished after the user pressed Stop: its preview is ready on the card, "
                                              "waiting for the user (Apply / Modify / Cancel); nothing written yet. Do not call it again." % name,
                              "late_done": "Your last %s call finished after the user pressed Stop and was written. %s Do not call it again." % (name, summary),
                              "removed": "On the card the user chose to delete the parts the assembly did not use; they were deleted (can be undone). %s" % summary,
                              "kept": "On the card the user chose to keep the parts the assembly did not use; do not ask again.",
                              "remove_failed": "Deleting the parts the assembly did not use failed: %s" % summary}[what])
        if not lines:
            return ""
        return ("[插件消息] " if zh else "[plugin] ") + " ".join(lines) + "\n\n"

    def forget_mode(self):
        self.remembered = None

    def undo_card(self, card_id):
        """The card's undo button: straight to the core, not through the model."""
        with self.lock:
            card = next((it for it in self.items if it["id"] == card_id), None)
        if card is None or not card.get("step") or card.get("status") != "done":
            return
        self.patch(card_id, status="undoing")

        def work():
            try:
                result = self.run_core("undo_step", {"step": card["step"]}, card_id)
            except Exception as ex:
                result = {"ok": False, "error": {"code": "core_failed", "message": str(ex)}}
            ai, ui = actions.split(result)
            if ai.get("ok"):
                self.patch(card_id, status="undone", undoable=False, summary=ui.get("summary") or "")
            else:
                error = ai.get("error")
                self.patch(card_id, status="done", ask=ai.get("ask") or ai.get("message")
                           or (error.get("message") if isinstance(error, dict) else error) or "")
        threading.Thread(target=work, daemon=True).start()

    def run_core(self, action, args, card_id):
        exe = self.app.core_exe()
        if not exe:
            return {"ok": False, "error": {"code": "core_missing", "message": "the assistant core is not installed"}}
        if getattr(self.app, "stopping", False):
            return {"ok": False, "error": {"code": "core_stopped", "message": "the assistant is being unloaded"}}
        with self.lock:
            if self.core is None or self.core.proc.poll() is not None:
                env = dict(os.environ)
                env["SLICER_CLI_EXE"] = self.app.info.get("slicer_cli", "")
                self.core = actions.Core(exe, env, creationflags=NO_WINDOW, log=self.app.log)
                if self.job is not None:
                    self.job.add(self.core.proc.pid)
            core = self.core
        def progress(fraction, stage):
            self.app.log("card %s progress %s %s" % (card_id, fraction, stage or ""))
            self.patch(card_id, progress=fraction, stage=stage or "")
        with self.core_turn:
            # the card shows the core's own progress (stage and fraction) as it comes; a preview dropped in the
            # background has no card to show it on
            if card_id:
                self.patch(card_id, progress=0, stage="")
            core.on_progress = progress if card_id else None
            try:
                return core.tool(action, args, self.app.info.get("data_root", ""), self.workspace,
                                 os.path.join(self.app.data_dir, "work", self.workspace), lang=self.app.lang)
            finally:
                core.on_progress = None

    def decide(self, card_id, decision, remember=False):
        with self.lock:
            wait = self.cards.get(card_id)
        if wait is not None:
            wait["decision"] = decision
            wait["remember"] = bool(remember)
            wait["event"].set()

    # ------------------------------------------------------------------ turns

    def send(self, text, images, model_images=None):
        """A message of the user. model_images: the page's smaller copies of the pictures (another provider only), kept
        beside each picture for the AI model (aia/native.py); the core keeps working on the originals."""
        if self.busy:
            return
        if images and _cfg(self.app)["kind"] != providers.CODEX and _caps(self.app, self.app.model_preview()[0]).get("vision") is False:
            # the page greys the attach button out; a pasted picture still lands here
            self.add("provider_notice", code="needs_vision", text="", provider=_cfg(self.app)["id"])
            return
        saved = []
        for i, data_url in enumerate(images or []):
            head, _, b64 = str(data_url).partition(",")
            mime = head[5:].split(";")[0] if head.startswith("data:") else "image/png"
            raw = base64.b64decode(b64)
            if len(raw) > MAX_IMAGE_BYTES:
                self.add("error", code="image_too_large", text="")
                return
            ext = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "image/gif": ".gif"}.get(mime, ".png")
            path = os.path.join(self.folder, "picture-%s-%d%s" % (time.strftime("%Y%m%d-%H%M%S"), i + 1, ext))
            with open(path, "wb") as f:
                f.write(raw)
            saved.append(path)
            small = (model_images or [])[i] if i < len(model_images or []) else None
            if small:
                h2, _, b2 = str(small).partition(",")
                if h2.startswith("data:image/jpeg"):
                    try:
                        with open(path + native.MODEL_COPY, "wb") as f:
                            f.write(base64.b64decode(b2))
                    except (OSError, ValueError) as ex:
                        self.app.log("model copy not kept: %r" % (ex,))
        self.add("user", text=text or "", images=list(images or []), paths=saved)
        self._start_turn(text or "", saved)

    def send_files(self, text, paths):
        """Tests: a message with pictures given as files (copied into the conversation's folder)."""
        images = []
        for p in paths:
            with open(p, "rb") as f:
                ext = os.path.splitext(p)[1].lower()
                images.append("data:%s;base64,%s" % ({".jpg": "image/jpeg", ".jpeg": "image/jpeg"}.get(ext, "image/png"), base64.b64encode(f.read()).decode()))
        self.send(text, images)

    def _start_turn(self, text, pictures):
        self.turn_serial += 1
        with self.lock:
            self.turn_from = len(self.items)
        text = actions.language_line(self.app.lang) + self.current_line() + self._take_notes() + text
        if pictures:
            text += "\n\n(" + ("Attached pictures: " if len(pictures) > 1 else "Attached picture: ") + "; ".join(pictures) + \
                "; a screenshot of the 3D view pointing at something to change goes to locate_regions)"
        blocks = [{"type": "text", "text": text, "text_elements": []}] + [{"type": "localImage", "path": p} for p in pictures]
        self.set_busy(True)
        threading.Thread(target=self._turn, args=(blocks, pictures), name="ai-turn", daemon=True).start()

    def save_view_camera(self, pictures):
        """The 3D view's camera as the message is sent, kept beside each picture (<picture>.camera.json): a screenshot of
        the view is lined up with the model at it (D-PLG-006 26, locate_regions), even when the user turns the view
        afterwards. Read through slicer-cli view.camera (read-only); nothing is kept when the app cannot tell."""
        exe = self.app.info.get("slicer_cli") or ""
        if not pictures or not exe or not os.path.isfile(exe):
            return False
        argv = [exe, "--data-dir", self.app.info.get("data_root", ""), "view", "camera"]
        if self.workspace:
            argv += ["--session", self.workspace]
        try:
            p = subprocess.run(argv, capture_output=True, timeout=20, creationflags=NO_WINDOW)
            lines = p.stdout.decode("utf-8", "replace").strip().splitlines()
            msg = json.loads(lines[-1]) if lines else {}
        except (OSError, subprocess.SubprocessError, ValueError) as ex:
            self.app.log("view.camera failed: %r" % (ex,))
            return False
        cam = msg.get("data") if isinstance(msg, dict) and msg.get("ok") else None
        if not isinstance(cam, dict) or not cam.get("backward"):
            self.app.log("view.camera: %s" % (lines[-1][-300:] if lines else "no reply"))
            return False
        for path in pictures:
            try:
                with open(path + ".camera.json", "w", encoding="utf-8") as f:
                    json.dump(cam, f)
            except OSError as ex:
                self.app.log("camera beside %s: %r" % (path, ex))
        return True

    def _turn(self, blocks, pictures=None):
        try:
            if pictures:
                self.save_view_camera(pictures)
            self.ensure()
            self.turn_done.clear()
            params = {"threadId": self.thread_id, "input": blocks}
            params.update(self.model_switch())   # a model chosen in the settings since the thread started
            result = self.client.start_turn(params)
            self.turn_id = ((result or {}).get("turn") or {}).get("id") or self.turn_id
            while not self.turn_done.wait(1):
                if self.client is None:
                    break
        except Need as ex:
            code = str(ex)
            if code == "no_codex" or code == "unverified":
                self.add("setup", **self.app.setup_card())
            elif code == "sign_in":
                self.add("login", state="needed")
            elif code in ("key_missing", "base_url"):
                self.add("provider_notice", code=code, text="", provider=_cfg(self.app)["id"])
            else:
                self.add("error", code="codex_failed", text=code)
        except appserver.AppServerError as ex:
            self.add("error", code="codex_failed", text=str(ex))
        except Exception as ex:
            self.add("error", code="internal", text=repr(ex))
            self.app.log("turn failed: %r" % (ex,))
        finally:
            self.close_stream()
            self.set_busy(False)
            self._auto_reply()

    def _last_answer(self):
        """The assistant's last message text of the turn that just ended ("" when it said nothing)."""
        with self.lock:
            for it in reversed(self.items[self.turn_from:]):
                if it["kind"] == "agent":
                    return it.get("text") or ""
        return ""

    def _auto_reply(self):
        """Tests only (dev-overrides auto_reply): when the turn ended with the assistant asking something, send the given
        words as the user's next message (at most "max" times per conversation), so a live test runs on without UI
        Automation taking the focus."""
        rule = self.app.overrides.get("auto_reply")
        if not rule or self.stopped_serial == self.turn_serial:
            return
        if isinstance(rule, str):
            rule = {"text": rule}
        text = str(rule.get("text") or "")
        if not text or self.auto_replies >= int(rule.get("max", 3)):
            return
        tail = self._last_answer().strip()[-300:]
        if "?" not in tail and "\uff1f" not in tail:
            return
        self.auto_replies += 1
        self.app.log("auto_reply %d: %s" % (self.auto_replies, text))

        def later():
            if not self.busy:
                self.send(text, [])
        threading.Timer(float(rule.get("delay", 1)), later).start()

    def stop(self):
        if self.busy:
            self.stopped_serial = self.turn_serial   # what this turn's actions still finish is told with the next message
        with self.lock:
            waiting = list(self.cards.items())
        for card_id, wait in waiting:
            wait["decision"] = "cancel"
            wait["event"].set()
        client = self.client
        if client is not None and self.thread_id and self.busy:
            try:
                client.interrupt(self.thread_id, self.turn_id)
                self.add("status", code="stopped")
            except appserver.AppServerError:
                pass

    def new_chat(self):
        self.stop()
        self.stop_client()
        with self.lock:
            self.items = []
            self.notes = []
            self.remembered = None
            self.revising = False
            self.model_warned = set()
        self.outbox.put(self.snapshot())

    def sign_in(self):
        """ChatGPT sign-in: Codex gives the address, the plugin opens the browser; account/login/completed ends it."""
        def run():
            try:
                client = self.start_client()
                self.login = threading.Event()
                answer = client.login_chatgpt() or {}
                url = answer.get("authUrl")
                if not url:
                    raise appserver.AppServerError(-1, "no sign-in address")
                self.add("status", code="signing_in")
                webbrowser.open(url)
                if not self.login.wait(600):
                    self.add("error", code="sign_in_failed", text="timeout")
            except Exception as ex:
                self.add("error", code="sign_in_failed", text=str(ex))
            finally:
                self.login = None
        threading.Thread(target=run, name="ai-sign-in", daemon=True).start()


class Assistant:
    """Shared state: the data folder, the app facts, the settings, the Codex found, the conversations by tab."""

    def __init__(self):
        self.lock = threading.RLock()
        self.conversations = {}
        self.data_dir = ""
        self.info = {}
        self.overrides = {}
        self.codex_home = ""
        self.core_dir = ""
        self.settings = {}       # codex_path, local_login, model, precise, use_unverified (a path the user accepted)
        self.found = None
        self.model_list = None   # model_entries() of the account's model/list; None: not read yet
        self.scenes = {}         # tab -> its objects and selection (on_scene), also before its chat exists
        self._log = None
        self._package = ""
        self.lang = "zh"         # the UI language: zh, zh_TW or en (the app reports zh / en; see ui_language)
        self.stopping = False    # on_unload ran: no Codex or core starts any more

    def setup(self, ctx):
        with self.lock:
            if not self.data_dir:
                self.data_dir = ctx.data_dir
                self.overrides = _overrides(self.data_dir)
                self.codex_home = os.path.join(self.data_dir, "codex-home")
                here = os.path.dirname(os.path.abspath(__file__))
                self.core_dir = os.path.join(here, "core")
                self.settings = ctx.storage.get("settings", {}) or {}
                self.settings.update(self.overrides.get("settings") or {})   # tests only
                self.prepare_home()
            self.info = ctx.app.info()
            self.lang = ui_language(ctx, self.info)
            self._log = ctx.log
            if not self._package:
                try:
                    from slicer import _runtime
                    self._package = _runtime.current_package()
                except (ImportError, AttributeError):
                    pass

    def prepare_home(self):
        codex_home.prepare(self.codex_home, self.overrides.get("codex_config_top", ""), self.overrides.get("codex_config_tables", ""))

    def log(self, text):
        """To the plugin's log, also from the plugin's own threads (print() there has no plugin to log to)."""
        line = "ai-assistant: " + str(text)
        if self._package:
            try:
                from slicer import _runtime
                _runtime._log(self._package, "info", line)
                return
            except (ImportError, AttributeError):
                pass
        print(line)

    def test_model(self):
        return bool(self.overrides.get("codex_config_top"))

    def conversation(self, workspace):
        with self.lock:
            if workspace not in self.conversations:
                self.conversations[workspace] = Conversation(self, workspace)
            return self.conversations[workspace]

    def resolve(self, again=False):
        """The Codex of this computer: {"path", "version", "compatible", "manual"} or None."""
        with self.lock:
            if self.found is not None and not again:
                return self.found or None
        if self.overrides.get("codex"):
            v = detect._run_version(self.overrides["codex"], self.codex_home)
            found = {"path": self.overrides["codex"], "version": detect.version_text(v), "compatible": detect.compatible(v), "manual": True}
        else:
            found = detect.find_codex(self.codex_home, manual=self.settings.get("codex_path") or None)
        with self.lock:
            self.found = found or {}
        return found

    def codex_path(self):
        f = self.resolve()
        if not f:
            raise Need("no_codex")
        if not f["compatible"] and self.settings.get("use_unverified") != f["path"]:
            raise Need("unverified")
        return f["path"]

    def setup_card(self):
        f = self.resolve()
        if not f:
            return {"state": "missing", "command": INSTALL_COMMAND, "url": INSTALL_URL}
        return {"state": "ready" if f["compatible"] or self.settings.get("use_unverified") == f["path"] else "unverified",
                "version": f["version"], "path": f["path"], "tested": detect.tested_text()}

    def core_exe(self):
        given = self.overrides.get("core_exe")
        if given:
            return given
        exe = os.path.join(self.core_dir, CORE_NAME)
        if not os.path.isfile(exe):
            return None
        if os.name != "nt" and not os.access(exe, os.X_OK):
            # a zip keeps no Unix mode on every unpacker: the program gets its execute bit back here
            try:
                os.chmod(exe, os.stat(exe).st_mode | 0o755)
            except OSError as ex:
                self.log("core not executable: %r" % (ex,))
        return exe

    def wanted_model(self):
        """The AI model the user chose in the settings; before 0.4.9 only "precise" was stored (D-PLG-006 9)."""
        chosen = self.settings.get("model")
        if isinstance(chosen, str) and chosen:
            return chosen
        return PRECISE_MODEL if self.settings.get("precise") else DEFAULT_MODEL

    def models(self, client, refresh=False):
        """The account's model list (model_entries), read once per Codex start unless refresh; on failure the last one.
        Another provider: its own list (aia/native.py, with what each model can do); one that does not answer leaves an
        empty list (the chosen model is used as it is, not asked again every message)."""
        mine = getattr(client, "native", False)
        with self.lock:
            if self.model_list is not None and not refresh:
                return self.model_list
        try:
            entries = client.models() if mine else model_entries(client.models())
        except appserver.AppServerError as ex:
            self.log("model/list failed: %s" % ex)
            if refresh:
                raise
            if mine:
                with self.lock:
                    self.model_list = self.model_list or []
            return self.model_list
        with self.lock:
            self.model_list = entries
        return entries

    def model_preview(self):
        """(model, effort, missing) from what is known now (no Codex call): what the page shows and the next turn uses.
        effort: the one the user chose for this model (remembered per model, D-PLG-006 31) when the model takes it, else
        the model's own default; "" when it takes none or is not known yet."""
        if self.test_model():
            return self.overrides.get("model") or DEFAULT_MODEL, "", ""
        cfg = self.provider()
        if cfg["kind"] != providers.CODEX:
            model = self.native_model(cfg)
            return model, self.native_effort(cfg, model), ""
        model, _default, missing = choose_model(self.wanted_model(), self.model_list)
        return model, self.chosen_effort(cfg, model), missing

    def model_levels(self, cfg, model):
        """(levels, default) of a model: the reasoning efforts it takes and its own default ("" = the service decides)."""
        e = next((x for x in self.model_list or [] if x.get("id") == model), None)
        if cfg["kind"] == providers.CODEX:
            return (tuple(e.get("efforts") or ()), e.get("effort") or "") if e else ((), "")
        if cfg["kind"] == "anthropic":
            if cfg["base_url"] != providers.OFFICIAL_ANTHROPIC or not model:
                return (), ""
            levels = tuple(e.get("efforts") or ()) if e is not None else providers.claude_levels(model)
            return levels, (e.get("effort") if e is not None and e.get("effort") in levels else providers.claude_default(model, levels))
        levels = tuple(e.get("efforts") or ()) if e is not None else providers.openai_levels(cfg["id"], model, cfg["base_url"])
        return levels, ""

    def chosen_effort(self, cfg, model):
        """The effort of the next turn for model of the provider cfg (see model_preview)."""
        levels, default = self.model_levels(cfg, model)
        remembered = (self.settings.get("efforts") or {}).get(providers.effort_key(cfg["id"], model))
        return providers.pick_effort(remembered, levels, default)

    # ------------------------------------------------------------------ the model provider (D-PLG-006 30)

    def provider(self):
        """The chosen provider (providers.resolve: no secret in it)."""
        return providers.resolve(self.settings)

    def native_client(self, cfg, key, on_notice, on_request, on_exit):
        """The loop of another provider; tests set endpoint_factory(cfg, key) to give it a stubbed endpoint."""
        factory = getattr(self, "endpoint_factory", None)
        return native.NativeClient(cfg, key, on_notice, on_request, on_exit, log=self.log,
                                   endpoint=factory(cfg, key) if factory else None, known=self.model_list)

    def native_model(self, cfg):
        """The model of another provider: the one written or picked in the settings; else from its list the first that sees
        pictures and calls tools, else the first that calls tools, else the first."""
        if cfg["model"]:
            return cfg["model"]
        entries = self.model_list or []
        for good in (lambda e: e.get("vision") and e.get("tools") is not False, lambda e: e.get("tools") is not False, lambda e: True):
            for e in entries:
                if good(e):
                    return e["id"]
        return ""

    def native_effort(self, cfg, model):
        """The effort the requests set (Claude on the official endpoint: output_config.effort; OpenAI-compatible:
        reasoning_effort where the model takes it, D-PLG-006 31); "" when none is sent."""
        if not model:
            return ""
        return self.chosen_effort(cfg, model)

    def caps(self, model):
        """What the model of the next message can do: {"vision", "tools"} True / False / None (unknown)."""
        cfg = self.provider()
        if cfg["kind"] == providers.CODEX:
            return {"vision": True, "tools": True}   # the Codex list offers only models that take pictures (model_entries)
        for e in self.model_list or []:
            if e.get("id") == model:
                return {"vision": e.get("vision"), "tools": e.get("tools")}
        return providers.guess(cfg["id"], model, cfg["base_url"])

    def provider_card(self):
        """The first card of a chat with another provider: which one, which model, where the data goes."""
        cfg = self.provider()
        model = self.model_preview()[0]
        return {"provider": cfg["id"], "model": model, "base_url": cfg["base_url"], "local": cfg["local"], "caps": self.caps(model)}

    def preview_models(self, conv, data):
        """The settings panel asks for the model list of a provider as typed there (not saved yet): read in the background,
        answered with settings_models tagged with the provider. The typed key is used for this call only."""
        pid = data.get("provider")
        if pid not in providers.PRESETS:
            return
        if pid == providers.CODEX:
            if self.provider()["kind"] == providers.CODEX:
                conv.refresh_models()
            else:
                # Codex is not running for this chat: its list is read once it is chosen and saved
                conv.outbox.put({"type": "settings_models", "models": [], "error": "after_save"})
            return

        def run():
            p = providers.PRESETS[pid]
            base = str(data.get("base_url") if data.get("base_url") is not None else p.get("base_url", "")).strip()
            cfg = providers.resolve({"provider": pid, "providers": {pid: {"base_url": base, "auth": data.get("auth"), "model": ""}}})
            models, error, detail = [], "", ""
            if providers.valid_base_url(base or cfg["base_url"]):
                error = "base_url"
            else:
                # a kept key only for the address it was given for (a changed address in the panel does not get it)
                key = str(data.get("key") or "").strip() or keystore.load(self.data_dir, pid, providers.host_of(cfg["base_url"]))
                if not key and cfg["key_kind"] == "required" and cfg["auth"] != "console":
                    error = "key_missing"
                else:
                    try:
                        models = self.native_client(cfg, key, lambda *a: None, lambda *a: None, lambda *a: None).models()
                    except appserver.AppServerError as ex:
                        error, detail = "failed", str(ex)[:300]
            current = self.provider()
            if not error and current["id"] == pid and current["base_url"] == cfg["base_url"]:
                with self.lock:
                    self.model_list = models
            conv.outbox.put({"type": "settings_models", "models": models, "error": error, "detail": detail, "provider": pid})
            conv.post_model()
        threading.Thread(target=run, name="ai-provider-models", daemon=True).start()

    def model(self, client):
        """(model, effort, missing) of the next turn: the chosen model when the account lists it (choose_model)."""
        if not self.test_model() and client is not None:
            self.models(client)
        return self.model_preview()

    def settings_view(self, conv):
        f = self.resolve() or {}
        cfg = self.provider()
        own = self.settings.get("providers") or {}
        presets = []
        for pid in providers.ORDER:
            p = providers.PRESETS[pid]
            mine = own.get(pid) or {}
            r = providers.resolve({"provider": pid, "providers": own})
            presets.append({"id": pid, "kind": p["kind"], "default_url": p.get("base_url", ""), "base_url": r.get("base_url", ""),
                            "key": p.get("key", "none"), "auth_kinds": list(p.get("auth") or ()), "auth": r.get("auth", ""),
                            "default_model": p.get("model", ""), "model": str(mine.get("model") or ""),
                            "has_key": pid != providers.CODEX and keystore.has(self.data_dir, pid, providers.host_of(r.get("base_url", "")))})
        return {"codex_path": self.settings.get("codex_path", ""), "local_login": bool(self.settings.get("local_login")),
                "model": self.wanted_model(), "models": self.model_list if cfg["kind"] == providers.CODEX else None,
                "default_model": DEFAULT_MODEL, "precise_model": PRECISE_MODEL, "found_version": f.get("version", ""),
                "found_path": f.get("path", ""), "remembered": conv.remembered or "", "provider": cfg["id"], "presets": presets,
                "efforts": dict(self.settings.get("efforts") or {})}

    def apply_settings(self, ctx, conv, data):
        """The panel's Save. A new Codex path or sign-in choice restarts Codex (and its model list); a new model takes
        effect with the next message of every chat (turn/start carries it), the conversation goes on. Another provider
        (D-PLG-006 30.5): its base URL, sign-in kind and model go to the settings, its key to the key store (never to the
        settings); a new provider, address, sign-in or key restarts every chat's connection (the transcript stays)."""
        old = self.provider()
        pid = data.get("provider") if data.get("provider") in providers.PRESETS else old["id"]
        changes = {"provider": pid}
        renew = pid != old["id"]
        if pid != providers.CODEX:
            nat = data.get("native") if isinstance(data.get("native"), dict) else {}
            p = providers.PRESETS[pid]
            base = str(nat.get("base_url") or "").strip().rstrip("/")
            if providers.valid_base_url(base):
                conv.outbox.put({"type": "settings_error", "code": "base_url"})
                return
            auth = nat.get("auth") if nat.get("auth") in (p.get("auth") or ()) else ((p.get("auth") or ("",))[0])
            model = str(nat.get("model") or "").strip()[:200]
            own = dict(self.settings.get("providers") or {})
            before = providers.resolve({"provider": pid, "providers": own})
            own[pid] = {"base_url": base, "model": model, "auth": auth}
            changes["providers"] = own
            key = nat.get("key")
            if isinstance(key, str) and key.strip():
                keystore.save(self.data_dir, pid, key.strip(), providers.host_of(base))
                renew = True
            elif nat.get("clear_key"):
                keystore.save(self.data_dir, pid, "")
                renew = True
            renew = renew or base != before["base_url"] or auth != before["auth"]
            path = self.settings.get("codex_path") or ""
            login = bool(self.settings.get("local_login"))
            model = self.wanted_model()
        else:
            path = str(data.get("codex_path") or "").strip().strip('"')
            login = bool(data.get("local_login"))
            model = data.get("model")
            known = [e["id"] for e in (self.model_list or [])] if old["kind"] == providers.CODEX else []
            if not isinstance(model, str) or not model or len(model) > 100 or (known and model not in known and model != self.wanted_model()):
                model = self.wanted_model()
        restart = path != (self.settings.get("codex_path") or "") or login != bool(self.settings.get("local_login"))
        effort_model = model if pid == providers.CODEX else changes["providers"][pid]["model"]
        effort = data.get("effort") if pid == providers.CODEX else nat.get("effort")
        if isinstance(effort, str) and len(effort) <= 20 and effort_model and (effort == "" or effort.isalpha()):
            # the reasoning effort chosen for this model, remembered per provider and model (D-PLG-006 31)
            efforts = dict(self.settings.get("efforts") or {})
            efforts[providers.effort_key(pid, effort_model)] = effort
            changes["efforts"] = efforts
        self.save_settings(ctx, codex_path=path, local_login=login, model=model, precise=model == PRECISE_MODEL, **changes)
        with self.lock:
            conversations = list(self.conversations.values())
        if restart or renew:
            with self.lock:
                self.model_list = None
            for c in conversations:
                c.stop_client()   # the next message starts with the new settings
                if renew and c is not conv and c.items:
                    c.add("status", code="provider_changed")
            if pid == providers.CODEX:
                conv.add("setup", **self.setup_card())
            else:
                conv.add("provider", **self.provider_card())
        conv.outbox.put({"type": "settings_saved"})
        for c in conversations:
            c.post_model()

    def save_settings(self, ctx, **changes):
        with self.lock:
            self.settings.update(changes)
            self.found = None
        ctx.storage.set("settings", self.settings)

    def shutdown(self, wait=2.0):
        """on_unload: every chat's Codex app-server and assistant core end, so no process of this version outlives it (and
        its folder can be deleted). Each chat stops as "new chat" does, all at once; what is still running after wait
        seconds is killed (its job, then the processes themselves)."""
        with self.lock:
            self.stopping = True
            conversations = list(self.conversations.values())
            self.conversations.clear()
        held = [conv.processes() for conv in conversations]

        def stop(conv):
            try:
                conv.stop()
            except Exception as ex:  # never keeps the others from stopping
                self.log("stop on unload: %r" % (ex,))
            conv.stop_client()

        threads = [threading.Thread(target=stop, args=(conv,), name="ai-unload", daemon=True) for conv in conversations]
        for t in threads:
            t.start()
        deadline = time.monotonic() + wait
        for t in threads:
            t.join(max(0.0, deadline - time.monotonic()))
        for job, procs in held:
            if job is not None:
                job.kill()
            for proc in procs:
                if proc.poll() is None:
                    try:
                        proc.kill()
                    except OSError:
                        pass

    def closed(self, workspace):
        with self.lock:
            conv = self.conversations.pop(workspace, None)
        if conv is not None:
            conv.stop()
            conv.stop_client()


APP = Assistant()


def on_unload():
    """Called by the app before it unloads this version (turned off, reloaded, updated, removed) and when it quits."""
    APP.shutdown()


def _strings(ctx):
    """The page's texts in the language of the moment (the keys of i18n/en.json)."""
    here = os.path.dirname(os.path.abspath(__file__))
    try:
        with open(os.path.join(here, "i18n", "en.json"), encoding="utf-8") as f:
            keys = list(json.load(f).keys())
    except (OSError, ValueError):
        keys = []
    return {k: ctx.text("@" + k) for k in keys}


def ui_language(ctx, info):
    """zh, zh_TW or en. The app tells plugins only "zh" or "en"; traditional Chinese is told apart by the text the app
    gives for one of our keys whose simplified and traditional texts differ (the app picks the plugin's zh_TW.json)."""
    if not str(info.get("language", "zh")).lower().startswith("zh"):
        return "en"
    try:
        here = os.path.dirname(os.path.abspath(__file__))
        cn = json.load(open(os.path.join(here, "i18n", "zh_CN.json"), encoding="utf-8"))
        tw = json.load(open(os.path.join(here, "i18n", "zh_TW.json"), encoding="utf-8"))
        key = next(k for k in cn if k in tw and cn[k] != tw[k])
        return "zh_TW" if ctx.text("@" + key) == tw[key] else "zh"
    except (OSError, ValueError, StopIteration, AttributeError, Exception):
        return "zh"


@popup("ui/chat.xml")
class ChatPopup:
    def opened(self, ctx):
        """Runs while the window's page exists: sends the conversation's messages to the page and the badge to the button.
        Hiding the window does not stop it; the plugin being turned off does (ctx.cancelled)."""
        APP.setup(ctx)
        conv = APP.conversation(ctx.info.get("workspace") or "default")
        conv.set_badge("busy" if conv.busy else "none")
        while not ctx.cancelled:
            try:
                msg = conv.outbox.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                if msg.get("type") == "_view":   # tests: auto_view
                    conv.view_images(ctx, msg.get("card"), msg.get("index"))
                elif msg.get("type") == "_badge":
                    visible = bool((ctx.ui.popup_state(COMPONENT) or {}).get("visible"))
                    conv.popup_visible = visible
                    ctx.ui.set_badge(COMPONENT, "none" if visible and msg["kind"] != "busy" else msg["kind"])
                else:
                    ctx.ui.post(VIEW, msg)
                    status = (msg.get("fields") or {}).get("status") if msg.get("type") == "patch" else None
                    if status:
                        APP.log("card %s posted %s (%d KB)" % (msg.get("id"), status, len(json.dumps(msg)) // 1024))
            except Failure:
                pass   # the page is not ready: it asks for everything again when it has loaded

    def closed(self, ctx):
        APP.conversation(ctx.info.get("workspace") or "default").popup_visible = False

    def message(self, ctx, data):
        APP.setup(ctx)
        conv = APP.conversation(ctx.info.get("workspace") or "default")
        kind = (data or {}).get("type")
        if kind == "ready":
            conv.outbox.put({"type": "strings", "strings": _strings(ctx)})
            conv.outbox.put(conv.snapshot())
            if not conv.items and APP.provider()["kind"] != providers.CODEX:
                conv.add("provider", **APP.provider_card())
                if APP.overrides.get("auto_prompt"):   # tests only
                    conv.send_files(APP.overrides["auto_prompt"], APP.overrides.get("auto_images") or [])
            elif not conv.items:
                card = APP.setup_card()
                conv.add("setup", **card)
                if card["state"] == "ready" and APP.overrides.get("auto_prompt"):   # tests only
                    conv.send_files(APP.overrides["auto_prompt"], APP.overrides.get("auto_images") or [])
        elif kind == "send":
            conv.send((data.get("text") or "").strip(), data.get("images") or [], data.get("model_images") or None)
        elif kind == "stop":
            conv.stop()
        elif kind == "view":
            conv.view_images(ctx, data.get("card"), data.get("index"))
        elif kind == "action":
            decision = data.get("decision")
            conv.decide(data.get("card"), decision if decision in ("run",) + actions.MODES + actions.WAYS + actions.REMOVE else "cancel",
                        data.get("remember"))
        elif kind == "review":
            conv.review(data.get("card"), data.get("decision"))
        elif kind == "forget_mode":
            conv.forget_mode()
            conv.add("status", code="mode_forgotten")
        elif kind == "undo":
            conv.undo_card(data.get("card"))
        elif kind == "sign_in":
            conv.sign_in()
        elif kind == "recheck":
            APP.resolve(again=True)
            conv.stop_client()
            conv.add("setup", **APP.setup_card())
        elif kind == "use_anyway":
            f = APP.resolve() or {}
            APP.save_settings(ctx, use_unverified=f.get("path", ""))
            conv.add("setup", **APP.setup_card())
        elif kind == "settings":
            # one settings panel over the chat, not a message (0.4.9): the page opens it with these values; the
            # account's model list follows when Codex has read it
            conv.outbox.put({"type": "settings", "settings": APP.settings_view(conv)})
            cfg = APP.provider()
            if cfg["kind"] == providers.CODEX:
                conv.refresh_models()
            else:
                APP.preview_models(conv, {"provider": cfg["id"], "base_url": cfg["base_url"], "auth": cfg["auth"]})
        elif kind == "list_models":
            # the panel's provider or address changed (not saved yet): that provider's list
            APP.preview_models(conv, data)
        elif kind == "save_settings":
            APP.apply_settings(ctx, conv, data)
        elif kind == "new_chat":
            conv.new_chat()
        elif kind == "pick_model":
            if isinstance(data.get("object"), int) and not isinstance(data.get("object"), bool):
                conv.pick(data["object"])
        elif kind == "close":
            ctx.ui.popup_close(COMPONENT)
        elif kind == "shown":   # the page drew a card's new state (timeline in the log)
            APP.log("card %s shown %s" % (data.get("card"), data.get("status")))


@viewport_button(COMPONENT)
class ChatButton:
    def on_workspace_closed(self, ctx, session_id):
        APP.closed(session_id)
        with APP.lock:
            APP.scenes.pop(session_id, None)

    def on_scene(self, ctx, value):
        """The tab's objects or selection changed (D-PLG-006 18.1): its chat's model list follows."""
        try:
            scene = json.loads(value) if isinstance(value, str) else dict(value or {})
        except (ValueError, TypeError):
            return
        workspace = ctx.info.get("workspace") or "default"
        with APP.lock:
            APP.scenes[workspace] = scene
            conv = APP.conversations.get(workspace)
        if conv is not None:
            conv.set_scene(scene)

    def on_language(self, ctx, language):
        """The UI language changed: every open chat page gets its texts again."""
        strings = _strings(ctx)
        with APP.lock:
            conversations = list(APP.conversations.values())
        for conv in conversations:
            conv.outbox.put({"type": "strings", "strings": strings})
