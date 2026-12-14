"""The plugin's own Codex folder (CODEX_HOME). The user's ~/.codex is never read or written: the user signs
in here once (account/login/start); their own settings, rules and history do not come in.

config.toml makes Codex a chat-only model: no shell, no terminal sessions, no web search, no sub-agents, no skills, no
project instructions, no memories or apps; the read-only sandbox and "never" approvals make every file write fail (the shell
shows it). Rewritten on every start; the sign-in (written by Codex) is left alone.
"""

import os

CONFIG = """# Written by the AI assistant plugin (D-PLG-006 1.0); rewritten when it starts.
cli_auth_credentials_store = "file"
web_search = "disabled"
project_doc_max_bytes = 0

[history]
persistence = "none"

[features]
shell_tool = false
unified_exec = false
goals = false
view_image = false
apps = false
plugins = false
image_generation = false
browser_use = false
computer_use = false
memories = false
sleep_tool = false
multi_agent_v2 = false

[agents]
enabled = false

[skills]
include_instructions = false

[skills.bundled]
enabled = false
"""

# Every key above that the app-server is started with again on its command line (-c), so a user's own config cannot turn
# them back on when the user chose Codex's own sign-in (their ~/.codex config is used then).
OVERRIDES = [
    'web_search="disabled"', "project_doc_max_bytes=0", 'history.persistence="none"',
    "features.shell_tool=false", "features.unified_exec=false", "features.goals=false", "features.view_image=false",
    "features.apps=false", "features.plugins=false", "features.image_generation=false", "features.browser_use=false",
    "features.computer_use=false", "features.memories=false", "features.sleep_tool=false", "features.multi_agent_v2=false",
    "agents.enabled=false", "skills.include_instructions=false", "skills.bundled.enabled=false",
]


def prepare(home, extra_top="", extra_tables=""):
    """Creates or refreshes the folder (extra_top / extra_tables: more TOML for tests); returns its path. Rules and
    AGENTS.md of the earlier (terminal) version are removed."""
    os.makedirs(home, exist_ok=True)
    config = (extra_top + "\n" if extra_top else "") + CONFIG + ("\n" + extra_tables + "\n" if extra_tables else "")
    with open(os.path.join(home, "config.toml"), "w", encoding="utf-8", newline="\n") as f:
        f.write(config)
    for stale in (os.path.join(home, "rules", "slicer.rules"), os.path.join(home, "rules", "default.rules"), os.path.join(home, "AGENTS.md")):
        if os.path.exists(stale):
            os.remove(stale)
    return home
