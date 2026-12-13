# MaximAIze

**Make your AI agent finish the task in one go.** MaximAIze is a skill for
Claude Code, Codex, Cursor, Gemini CLI and other agents. It learns how *you*
like things done from your past AI sessions, plans without asking you
questions, does the work, then reviews itself in cheap passes until nothing
serious is left.

![Before vs after MaximAIze (illustrative example)](assets/before-after.png)

## How it works
1. **Learns your preferences.** `scripts/mine_history.py` reads your past
   sessions and keeps only the high-signal things you typed: corrections
   ("no, too verbose"), rules ("never commit without asking"), and style asks.
   It tells **habits from chores**: "push this branch" is a chore, but
   "...against dev" showing up across many different requests is a habit, and
   so is a check you keep asking for after the agent says it's done ("test
   it"). Counts are *separate sessions*, so one frustrated session can't pass
   as a habit. Only habits seen in 2+ sessions (or stated as a standing rule,
   "from now on...") reach `~/.maximaize/profile.md`, which you can edit.
   Rules you stop repeating get flagged as stale.
2. **Plans without asking.** Turns your request into a "definition of done"
   checklist. When something is unclear it picks the most likely meaning
   and notes the assumption. It only stops before irreversible actions
   (deleting data, pushing, deploying, sending messages).
3. **Reviews itself.** Up to 4 passes, each with a different lens
   (correctness, your preferences, edge cases, polish), each looking only at
   what changed. Stops when no blocker/major issues remain.
4. **Low token use.** Profile is loaded once per task, history is never
   re-read mid-task, reviews read diffs, and the final report is short.

## Install

**Claude Code**
```bash
git clone https://github.com/C33NIE/maximaize ~/.claude/skills/maximaize
```
Then say: `maximaize: <your task>` or "do this in one go".

**Codex, Cursor, Gemini CLI, others**
```bash
git clone https://github.com/C33NIE/maximaize ~/.maximaize/skill
```
Paste the contents of `AGENTS.md` into your agent's instruction file
(`~/.codex/AGENTS.md`, a project `AGENTS.md`, `GEMINI.md`, or `.cursorrules`).

## Build your profile
```bash
python3 scripts/mine_history.py                       # Claude Code + Codex + Gemini CLI history
python3 scripts/mine_history.py --path ~/Downloads/chatgpt-export/conversations.json
python3 scripts/mine_history.py --project myapp       # only one project's sessions
```
Python 3.8+, standard library only. Runs are incremental: only new or
changed sessions are read.

Supported history: Claude Code (`~/.claude/projects`), Codex
(`~/.codex/sessions`, `~/.codex/history.jsonl`), Gemini CLI (`~/.gemini/tmp`),
ChatGPT data export, and any JSON/JSONL with `role`/`content` messages.

## Privacy
Everything stays on your machine. The script makes no network calls, only
reads what you typed (not tool output), and redacts API keys, tokens and email
addresses from the digest. Your profile lives in `~/.maximaize/`.

## Files
| File | Purpose |
|---|---|
| `SKILL.md` | Claude Code skill (the workflow) |
| `AGENTS.md` | Same workflow for other agents |
| `scripts/mine_history.py` | Incremental history miner |
| `references/review-loop.md` | Review pass template, severities, stop rules |
| `references/profile-template.md` | Profile shape |

## Status
v0.1, early. Issues and PRs welcome, especially parsers for more AI tools.

## License
MIT
