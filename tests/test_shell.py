"""Tests of the shell's pure parts (run: python -I plugins-src/ai-assistant/tests/test_shell.py)."""

import json
import os
import re
import sys
import tempfile
import unittest

HERE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, HERE)

from aia import actions, codex_home, detect  # noqa: E402


class CodexHomeTests(unittest.TestCase):
    def test_the_config_makes_a_chat_only_model(self):
        with tempfile.TemporaryDirectory() as home:
            os.makedirs(os.path.join(home, "rules"))
            for stale in ("rules/slicer.rules", "rules/default.rules", "AGENTS.md"):
                open(os.path.join(home, stale), "w").close()
            codex_home.prepare(home, 'model_provider = "m"', "[model_providers.m]\nname = \"m\"")
            config = open(os.path.join(home, "config.toml"), encoding="utf-8").read()
            self.assertTrue(config.startswith('model_provider = "m"'))
            for line in ("shell_tool = false", "unified_exec = false", 'web_search = "disabled"', "enabled = false", "include_instructions = false",
                         "project_doc_max_bytes = 0"):
                self.assertIn(line, config)
            self.assertLess(config.index('web_search = "disabled"'), config.index("[history]"))
            for stale in ("rules/slicer.rules", "rules/default.rules", "AGENTS.md"):
                self.assertFalse(os.path.exists(os.path.join(home, stale)), stale)
        self.assertIn("features.shell_tool=false", codex_home.OVERRIDES)
        self.assertIn('web_search="disabled"', codex_home.OVERRIDES)


class ActionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.picture = os.path.join(self.tmp.name, "picture-1.png")
        open(self.picture, "wb").close()

    def tearDown(self):
        self.tmp.cleanup()

    def test_every_core_command_is_a_tool(self):
        names = {t["name"] for t in actions.dynamic_tools()}
        self.assertEqual({"model_context", "paint_from_image", "undo_step", "resize", "stretch_section", "place", "tune_params",
                          "find_regions", "paint_regions", "resize_keep_walls", "set_filament_colours", "refine_regions",
                          "locate_regions", "suggest_palettes", "choose_colour_way",
                          "find_parts", "assemble_parts", "remove_parts", "symmetrize", "cut_keep"}, names)
        self.assertEqual({"context", "paint-from-image", "undo", "resize", "stretch-section", "place", "tune-params",
                          "find-regions", "paint-regions", "resize-keep-walls", "set-filament-colours", "refine-regions",
                          "locate-regions", "suggest-palettes", "printer-filaments", "find-parts", "assemble-parts",
                          "remove-parts", "symmetrize", "cut-keep"},
                         {actions.core_command(n) for n in names})
        self.assertFalse(actions.needs_confirmation("find_regions"))
        self.assertIsNone(actions.flow("find_regions"))
        for name in ("paint_from_image", "resize", "stretch_section", "place", "tune_params", "paint_regions", "resize_keep_walls",
                     "symmetrize", "cut_keep"):
            self.assertTrue(actions.needs_confirmation(name))
            self.assertEqual("preview", actions.flow(name))
        self.assertFalse(actions.needs_confirmation("model_context"))
        self.assertTrue(actions.needs_confirmation("paint_from_image"))
        self.assertTrue(actions.needs_confirmation("undo_step"))
        for name in names:
            self.assertIn(name, actions.INSTRUCTIONS_ZH)
            self.assertIn(name, actions.INSTRUCTIONS_EN)

    def test_good_arguments_pass_and_are_shaped_for_the_core(self):
        args, why = actions.check("paint_from_image", {"image": self.picture, "object": 0, "colours": "1,2,4", "hints": ["蓝色用黑色代替"],
                                                       "detail": "high", "use_mixed": True}, self.tmp.name)
        self.assertIsNone(why)
        self.assertEqual(["蓝色用黑色代替"], args["hint"])
        self.assertNotIn("hints", args)
        self.assertEqual(os.path.abspath(self.picture), args["image"])
        self.assertEqual(({}, None), actions.check("model_context", {}, self.tmp.name))
        self.assertEqual(({"step": "s3"}, None), actions.check("undo_step", {"step": "s3"}, self.tmp.name))

    def test_adjust_arguments(self):
        good = [("resize", {"factor": 1.5}), ("resize", {"target_mm": 200, "axis": "longest", "keep_proportions": False}),
                ("stretch_section", {"change_mm": 30}), ("stretch_section", {"zone": 4, "change_mm": -10.5}),
                ("stretch_section", {"from_mm": 4, "to_mm": 55.5, "new_length_mm": 80}), ("stretch_section", {"total_length_mm": 120}),
                ("resize_keep_walls", {"target_mm": 50, "at": "bottom"}), ("resize_keep_walls", {"factor": 0.8}),
                ("place", {"action": "lay_flat", "face": 2, "center": True}), ("place", {"action": "rotate", "degrees": [0, 90.5, -45]}),
                ("tune_params", {"intents": ["stronger", "smoother"], "level": "strong", "object": 0})]
        for tool, args in good:
            self.assertEqual((args, None), actions.check(tool, args, self.tmp.name), tool)
        bad = [("resize", {"factor": 0}), ("resize", {"factor": "2"}), ("resize", {"factor": float("nan")}), ("resize", {"axis": "w"}),
               ("resize", {"factor": True}), ("stretch_section", {"segment": 0}), ("stretch_section", {"change_mm": 1e9}),
               ("place", {}), ("place", {"action": "print"}), ("place", {"action": "rotate", "degrees": [1, 2]}),
               ("place", {"action": "rotate", "degrees": [1, 2, "x"]}), ("place", {"action": "rotate", "degrees": [1, 2, 999]}),
               ("tune_params", {}), ("tune_params", {"intents": []}), ("tune_params", {"intents": ["cheaper"]}),
               ("tune_params", {"intents": ["stronger"], "level": "max"}), ("tune_params", {"intents": ["stronger"], "mode": "direct"})]
        for tool, args in bad:
            clean, why = actions.check(tool, args, self.tmp.name)
            self.assertIsNone(clean, (tool, args))
            self.assertTrue(why)

    def test_every_argument_has_a_label(self):
        en = json.load(open(os.path.join(HERE, "i18n", "en.json"), encoding="utf-8"))
        for name, spec in actions.TOOLS.items():
            self.assertIn("action_" + name, en)
            for arg in spec[2].get("properties", {}):
                if arg not in ("image", "hints"):
                    self.assertIn("arg_" + arg, en, (name, arg))

    def test_bad_arguments_are_refused(self):
        outside = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
        outside.close()
        try:
            bad = [("paint_from_image", {}), ("paint_from_image", {"image": outside.name}), ("paint_from_image", {"image": self.picture, "object": -1}),
                   ("paint_from_image", {"image": self.picture, "object": True}), ("paint_from_image", {"image": self.picture, "detail": "max"}),
                   ("paint_from_image", {"image": self.picture, "colours": "1;rm"}), ("paint_from_image", {"image": self.picture, "cmd": "x"}),
                   # the user picks preview or direct on the card: the model cannot
                   ("paint_from_image", {"image": self.picture, "mode": "direct"}), ("paint_from_image", {"image": self.picture, "preview_only": False}),
                   ("undo_step", {"step": "../x"}), ("undo_step", {"force": "yes"}), ("model_context", {"a": 1}), ("shell", {}),
                   ("model_context", "text")]
            for tool, args in bad:
                clean, why = actions.check(tool, args, self.tmp.name)
                self.assertIsNone(clean, (tool, args))
                self.assertTrue(why)
        finally:
            os.remove(outside.name)

    def test_region_arguments(self):
        args, why = actions.check("paint_regions", {"paint": [{"regions": [8, 9], "colour": "black"}, {"regions": [3], "filament": 2}]}, None)
        self.assertIsNone(why)
        self.assertEqual(["8, 9 → black", "3 → 2"], actions.shown_args(args)["paint"])
        for bad in ({"paint": []}, {"paint": [{"colour": "black"}]}, {"paint": [{"regions": [0]}]}, {"paint": [{"regions": [1], "x": 1}]},
                    {"paint": ["8 black"]}, {"paint": [{"regions": [1], "filament": "2"}]}, {"paint": [{"regions": [1]}], "mode": "direct"}):
            clean, why = actions.check("paint_regions", bad, None)
            self.assertIsNone(clean, bad)
        self.assertEqual(({}, None), actions.check("find_regions", {}, None))

    def test_pictures_go_to_the_model_as_images(self):
        png = os.path.join(self.tmp.name, "regions-1.png")
        with open(png, "wb") as f:
            f.write(b"PNG fake")
        out = actions.tool_result({"ok": True, "summary": "30 regions", "pictures": [png, os.path.join(self.tmp.name, "missing.png")]})
        self.assertEqual(["inputText", "inputImage"], [i["type"] for i in out["contentItems"]])
        self.assertNotIn("pictures", json.loads(out["contentItems"][0]["text"]))
        self.assertTrue(out["contentItems"][1]["imageUrl"].startswith("data:image/png;base64,"))

    def test_results_go_back_as_tool_answers(self):
        good = actions.tool_result({"ok": True, "summary": "done", "step": "s1"})
        self.assertTrue(good["success"])
        self.assertEqual("inputText", good["contentItems"][0]["type"])
        self.assertFalse(actions.tool_result({"ok": False})["success"])
        no = actions.declined("the user declined this action")
        self.assertFalse(no["success"])
        self.assertTrue(json.loads(no["contentItems"][0]["text"])["declined"])

    def test_painting_asks_preview_or_direct_on_the_card(self):
        self.assertEqual("preview", actions.flow("paint_from_image"))
        self.assertIsNone(actions.flow("undo_step"))
        self.assertIsNone(actions.flow("model_context"))
        self.assertIn("先看效果图", actions.INSTRUCTIONS_ZH)
        self.assertIn("preview first", actions.INSTRUCTIONS_EN)

    def test_the_model_and_the_card_get_their_own_part(self):
        self.assertEqual(set(actions.TOOLS) | {"apply_preview", "discard_preview"}, set(actions.CORE_TOOL))
        self.assertFalse({"apply_preview", "discard_preview"} & {t["name"] for t in actions.dynamic_tools()})
        ai, ui = actions.split({"ai": {"ok": True, "summary": "s"}, "ui": {"ok": True, "images": {"compare": "c.png"}}})
        self.assertNotIn("images", ai)
        self.assertEqual("c.png", ui["images"]["compare"])
        failed = {"ok": False, "error": {"code": "timeout", "message": "the core did not answer"}}
        self.assertEqual(actions.split(failed), (failed, failed))


@unittest.skipUnless(os.name == "nt", "Windows install layout")
class DetectTests(unittest.TestCase):
    """Fake executables in temporary folders and a fake version runner: no real PATH, no ~/.codex."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.versions = {}

    def tearDown(self):
        self.tmp.cleanup()

    def exe(self, rel, version):
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, "wb").close()
        self.versions[os.path.normcase(path)] = version
        return path

    def run_version(self, exe):
        return detect.parse_version(self.versions.get(os.path.normcase(exe), ""))

    def codex(self, path_env, manual=None, npm_roots=()):
        return detect.find_codex(os.path.join(self.root, "home"), path_env=path_env, manual=manual, npm_roots=list(npm_roots), runner=self.run_version)

    def test_a_tested_codex_on_path_is_used(self):
        self.exe(r"bin\codex.exe", "codex-cli 0.174.0")
        found = self.codex(os.path.join(self.root, "bin"))
        self.assertEqual("0.174.0", found["version"])
        self.assertTrue(found["compatible"])

    def test_an_npm_shim_leads_to_the_real_exe(self):
        npm = os.path.join(self.root, "npm")
        os.makedirs(npm)
        open(os.path.join(npm, "codex.cmd"), "w").close()
        real = self.exe(r"npm\node_modules\@openai\codex\node_modules\@openai\codex-win32-x64\vendor\x86_64-pc-windows-msvc\bin\codex.exe", "codex-cli 0.174.0")
        self.assertEqual(os.path.normcase(real), os.path.normcase(self.codex(npm)["path"]))

    def test_an_untested_version_is_found_but_marked(self):
        self.exe(r"old\codex.exe", "codex-cli 0.160.2")
        found = self.codex(os.path.join(self.root, "old"))
        self.assertEqual("0.160.2", found["version"])
        self.assertFalse(found["compatible"])
        self.assertFalse(detect.compatible((0, 175, 0)))
        self.assertTrue(detect.compatible((0, 174, 0)))

    def test_a_tested_one_wins_over_an_untested_one(self):
        self.exe(r"a\codex.exe", "codex-cli 0.150.0")
        self.exe(r"b\codex.exe", "codex-cli 0.174.0")
        self.assertEqual("0.174.0", self.codex(os.pathsep.join([os.path.join(self.root, "a"), os.path.join(self.root, "b")]))["version"])

    def test_the_users_path_comes_first_even_when_untested(self):
        self.exe(r"bin\codex.exe", "codex-cli 0.174.0")
        mine = self.exe(r"mine\codex.exe", "codex-cli 0.180.0")
        found = self.codex(os.path.join(self.root, "bin"), manual=mine)
        self.assertEqual("0.180.0", found["version"])
        self.assertTrue(found["manual"])
        self.assertFalse(found["compatible"])

    def test_npm_global_folder_is_searched(self):
        self.exe(r"globals\@openai\codex\node_modules\@openai\codex-win32-x64\vendor\x86_64-pc-windows-msvc\bin\codex.exe", "codex-cli 0.174.0")
        found = self.codex(os.path.join(self.root, "nothing"), npm_roots=[os.path.join(self.root, "globals")])
        self.assertEqual("0.174.0", found["version"])

    def test_nothing_found(self):
        self.assertIsNone(self.codex(os.path.join(self.root, "nothing")))


@unittest.skipIf(os.name == "nt", "macOS install layout (links)")
class MacDetectTests(unittest.TestCase):
    """macOS: links as npm, nvm and Homebrew make them, in a temporary home; a fake version runner."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self.tmp.name)
        self.home = os.path.join(self.root, "home")
        os.makedirs(self.home)
        self.versions = {}
        self.name, self.vendor = detect._mac_vendor()

    def tearDown(self):
        self.tmp.cleanup()

    def exe(self, rel, version):
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, "wb").close()
        self.versions[path] = version
        return path

    def link(self, rel, target):
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        os.symlink(target, path)
        return path

    def npm_install(self, prefix, version, hoisted=False):
        """<prefix>/bin/codex -> ../lib/node_modules/@openai/codex/bin/codex.js, the binary in its platform package."""
        pkg = os.path.join(prefix, "lib", "node_modules", "@openai", "codex")
        js = os.path.join(pkg, "bin", "codex.js")
        os.makedirs(os.path.dirname(js))
        open(js, "w").close()
        where = os.path.join(os.path.dirname(pkg), self.name) if hoisted else os.path.join(pkg, "node_modules", "@openai", self.name)
        real = self.exe(os.path.relpath(os.path.join(where, self.vendor), self.root), version)
        self.link(os.path.relpath(os.path.join(prefix, "bin", "codex"), self.root), js)
        open(os.path.join(prefix, "bin", "npm"), "w").close()
        return real

    def codex(self, path_env, manual=None, npm_roots=None):
        return detect.find_codex(os.path.join(self.root, "codex-home"), path_env=path_env, manual=manual, npm_roots=npm_roots,
                                 runner=lambda exe: detect.parse_version(self.versions.get(exe, "")), home=self.home)

    def test_the_npm_link_leads_to_the_native_binary(self):
        real = self.npm_install(os.path.join(self.root, "prefix"), "codex-cli 0.174.0")
        found = self.codex(os.path.join(self.root, "prefix", "bin"))
        self.assertEqual(real, found["path"])
        self.assertTrue(found["compatible"])

    def test_a_hoisted_platform_package_is_found(self):
        real = self.npm_install(os.path.join(self.root, "prefix"), "codex-cli 0.174.0", hoisted=True)
        self.assertEqual(real, self.codex(os.path.join(self.root, "prefix", "bin"))["path"])

    def test_nvm_and_npm_global_are_found_without_path(self):
        real = self.npm_install(os.path.join(self.home, ".nvm", "versions", "node", "v24.1.0"), "codex-cli 0.174.0")
        self.assertEqual(real, self.codex("/usr/bin:/bin")["path"])

    def test_npm_global_root_without_link(self):
        prefix = os.path.join(self.home, ".npm-global")
        real = self.npm_install(prefix, "codex-cli 0.172.0")
        os.remove(os.path.join(prefix, "bin", "codex"))
        self.assertEqual(real, self.codex("/usr/bin:/bin")["path"])

    def test_a_homebrew_style_link_to_the_binary(self):
        real = self.exe("Caskroom/codex/0.174.0/codex-aarch64-apple-darwin", "codex-cli 0.174.0")
        self.link("brew/bin/codex", real)
        self.assertEqual(real, self.codex(os.path.join(self.root, "brew", "bin"))["path"])

    def test_the_users_path_and_untested_versions(self):
        self.npm_install(os.path.join(self.root, "prefix"), "codex-cli 0.174.0")
        mine = self.exe("mine/codex", "codex-cli 0.180.0")
        found = self.codex(os.path.join(self.root, "prefix", "bin"), manual=mine)
        self.assertTrue(found["manual"])
        self.assertFalse(found["compatible"])

    def test_a_js_link_without_its_binary_is_skipped(self):
        js = os.path.join(self.root, "lone", "lib", "node_modules", "@openai", "codex", "bin", "codex.js")
        os.makedirs(os.path.dirname(js))
        open(js, "w").close()
        self.link("lone/bin/codex", js)
        self.assertIsNone(self.codex(os.path.join(self.root, "lone", "bin")))

    def test_nothing_found(self):
        self.assertIsNone(self.codex(os.path.join(self.root, "nothing"), npm_roots=[]))


@unittest.skipIf(os.name == "nt", "process groups")
class MacJobTests(unittest.TestCase):
    def test_kill_ends_the_group_with_its_children(self):
        import subprocess
        import time
        from aia import jobs
        proc = subprocess.Popen(["/bin/sh", "-c", "sleep 60 & echo $!; wait"], stdout=subprocess.PIPE, start_new_session=True)
        child = int(proc.stdout.readline())
        job = jobs.Job()
        self.assertTrue(job.add(proc.pid))
        job.kill()
        proc.wait(5)
        for _ in range(50):
            try:
                os.kill(child, 0)
            except OSError:
                break
            time.sleep(0.05)
        else:
            self.fail("the child outlived the job")
        proc.stdout.close()
        job.kill()   # twice is harmless


class StringsTests(unittest.TestCase):
    def test_every_language_has_every_text(self):
        keys = [set(json.load(open(os.path.join(HERE, "i18n", n), encoding="utf-8"))) for n in ("en.json", "zh_CN.json", "zh_TW.json")]
        self.assertEqual(keys[0], keys[1])
        self.assertEqual(keys[0], keys[2])

    def test_every_text_of_the_page_is_translated(self):
        page = open(os.path.join(HERE, "ui", "chat.html"), encoding="utf-8").read()
        used = set(re.findall(r"\bt\('([a-z_]+)'", page)) | set(re.findall(r'data-t="([a-z_]+)"', page))
        used -= {"action_", "arg_", "refused_", "mode_running_", "remembered_", "stage_", "limit_", "limit_do_", "way_chosen_",
                 "auth_", "base_url_hint_", "base_url_placeholder_", "nmodel_error_", "pn_"}   # the providers' (test_providers.py)
        from aia import limits
        reasons = set(limits.REASONS.values())
        used |= {"limit_%s_title" % r for r in reasons} | {"limit_do_" + r for r in reasons}
        used |= {"stage_" + n for n in actions.STAGES}
        used |= {"action_" + n for n in actions.TOOLS} | {"action_" + s for s in ("waiting", "running", "done", "failed", "declined", "asking",
                                                                                  "preview", "applying", "modifying", "cancelled", "replaced",
                                                                                  "undoing", "undone")}
        used |= {"arg_" + a for a in ("image", "object", "part", "colours", "hint", "detail", "use_mixed", "step", "force")}
        used |= {"mode_running_" + m for m in actions.MODES} | {"remembered_" + m for m in actions.MODES} | {"mode_forgotten"}
        used |= {"way_chosen_" + w for w in actions.WAYS} | {"action_choosing"}
        used |= {"img_" + k for k in ("compare", "front", "iso", "reference", "diff", "after", "overlay", "regions", "before")}
        used |= {"pick_other_model", "choose_model"}
        used |= {"refused_" + r for r in ("file", "command", "network", "tool")} | {"signing_in", "signed_in", "stopped"}
        zh = json.load(open(os.path.join(HERE, "i18n", "zh_CN.json"), encoding="utf-8"))
        for lang in ("zh_CN", "zh_TW", "en"):
            texts = json.load(open(os.path.join(HERE, "i18n", lang + ".json"), encoding="utf-8"))
            self.assertEqual(set(), used - set(texts), lang)
        for key in used - {"agent", "list_sep", "view_actual"}:
            self.assertRegex(zh[key], "[一-鿿]", key)


class LanguageTests(unittest.TestCase):
    """The answer follows the app's interface language (owner 12-12: English UI, Chinese answers)."""

    def test_each_message_names_the_interface_language(self):
        self.assertIn("English", actions.language_line("en"))
        self.assertIn("简体中文", actions.language_line("zh"))
        self.assertIn("繁體中文", actions.language_line("zh_TW"))
        self.assertIn("[UI language]", actions.INSTRUCTIONS_EN)
        self.assertIn("[界面语言]", actions.INSTRUCTIONS_ZH)

    def test_traditional_chinese_is_told_apart_by_the_app_text(self):
        from test_stream import _load_main
        main = _load_main()
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        tw = json.load(open(os.path.join(here, "i18n", "zh_TW.json"), encoding="utf-8"))
        cn = json.load(open(os.path.join(here, "i18n", "zh_CN.json"), encoding="utf-8"))

        class Ctx:
            def __init__(self, table):
                self.table = table

            def text(self, key):
                return self.table.get(key[1:], key)
        self.assertEqual("zh_TW", main.ui_language(Ctx(tw), {"language": "zh"}))
        self.assertEqual("zh", main.ui_language(Ctx(cn), {"language": "zh"}))
        self.assertEqual("en", main.ui_language(Ctx(cn), {"language": "en"}))

    def test_paint_takes_the_new_arguments(self):
        props = actions.TOOLS["paint_from_image"][2]["properties"]
        self.assertIn("accept_colours", props)
        self.assertIn("from_view", props)


if __name__ == "__main__":
    unittest.main()
