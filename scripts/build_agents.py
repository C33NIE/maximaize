#!/usr/bin/env python3
"""Write AGENTS.md from SKILL.md, so both tell every agent the same thing. Run after editing SKILL.md."""
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HEAD = """# MaximAIze (AGENTS.md version for Codex, Cursor, Gemini CLI, and other agents)

<!-- Built from SKILL.md by scripts/build_agents.py: edit that file instead. -->
Copy this file's content into your AGENTS.md (or GEMINI.md / .cursorrules).
`<skill_dir>` below, and in the reference files, is `~/.maximaize/skill`.

"""


def build():
    with open(os.path.join(ROOT, "SKILL.md"), encoding="utf-8") as f:
        text = f.read()
    text = re.sub(r"\A---\n.*?\n---\n+# [^\n]*\n+", "", text, flags=re.S)
    return HEAD + text.replace("<skill_dir>/", "~/.maximaize/skill/")


if __name__ == "__main__":
    with open(os.path.join(ROOT, "AGENTS.md"), "w", encoding="utf-8", newline="\n") as f:
        f.write(build())
