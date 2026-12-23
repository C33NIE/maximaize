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
2. **Checks its own rules.** Each weekly refresh measures whether a rule
   stopped you repeating yourself. A rule you still have to repeat gets
   rewritten more specifically; one that keeps failing is flagged for you to
   word yourself. The report names a rule that works, with numbers ("'PRs
   target dev': 29 -> 9 times per 100 sessions").
3. **Writes the rules where your agents look.** The refresh also syncs them
   into your CLAUDE.md / AGENTS.md / GEMINI.md, so they apply in every session,
   not just when you invoke the skill (see "Stop repeating yourself").
4. **Plans without asking.** Turns your request into a "definition of done"
   checklist. When something is unclear it picks the most likely meaning
   and notes the assumption. It only stops before irreversible actions
   (deleting data, pushing, deploying, sending messages).
5. **Proves it's done.** Every item on the checklist names the check that will
   prove it, and the report says what was run. Anything not met or not checked
   is said plainly instead of passing as done.
6. **Reviews itself.** 1 to 4 passes depending on the size of the task, each
   with a different lens (correctness, your preferences, edge cases, polish).
   Stops when no blocker/major issues remain.
7. **Low token use.** Small tasks skip the planning, the profile is loaded once
   per task, the refresh steps are only read when a refresh is due, and reviews
   read diffs.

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

## Stop repeating yourself
```bash
python3 scripts/mine_history.py --sync           # preview, writes nothing
python3 scripts/mine_history.py --sync --write   # apply
```
Finds what you keep telling your agent ("test it before saying done", "PRs
against dev") and writes it where your agents already look, so every session
follows it, with or without this skill:
- Rules you repeat across projects go in a marked block in each installed
  tool's global file (`~/.claude/CLAUDE.md`, `~/.codex/AGENTS.md`,
  `~/.gemini/GEMINI.md`).
- Rules you only repeat in one project go in that repo's `CLAUDE.md`,
  `AGENTS.md` or `GEMINI.md` (whichever tools you used there), so "PRs against
  dev" from one repo doesn't leak into the others.
- Only the MaximAIze block is touched. Lines you add inside it are kept; a line
  you delete is never added back; delete the whole block and that file is left
  alone. `--here` limits it to the global files and the current project.

## Build your profile
```bash
python3 scripts/mine_history.py --refresh             # digest, rule check, sync preview and a first profile
python3 scripts/mine_history.py --refresh --write     # same, and applies the sync
python3 scripts/mine_history.py                       # digest only
python3 scripts/mine_history.py --path ~/Downloads/chatgpt-export/conversations.json
python3 scripts/mine_history.py --project myapp       # only one project's sessions
```
`--refresh` is what the skill runs every week. With no profile yet, it writes a
first draft from the habits that apply everywhere; it never overwrites one.

Python 3.8+, standard library only. Each session file is parsed once and what
matters is cached, so later runs only read what changed (2.2 GB of history:
about 9 seconds the first time, under 2 after that). On Windows, run `python`
or `py -3` instead of `python3`.

Supported history: Claude Code (`~/.claude/projects`), Codex
(`~/.codex/sessions`, `~/.codex/history.jsonl`), Gemini CLI (`~/.gemini/tmp`),
ChatGPT data export, and any JSON/JSONL with `role`/`content` messages.

## Is it working?
```bash
python3 scripts/mine_history.py --stats                    # read-only report
python3 scripts/mine_history.py --stats --since 2026-11-01 # set the before/after date yourself
python3 scripts/mine_history.py --stats --json             # for charts
python3 scripts/mine_history.py --rules                    # just the rule check (what the skill runs)
```
Reads your whole history (writes nothing) and answers three questions:
1. **Are your rules working?** For each rule in your profile, how often you
   still had to say it (per 100 sessions) before and after it was added (its
   `since` date). Rules marked "still corrected" show your latest message, so
   you can make them more specific.
2. **With vs without MaximAIze, in the same weeks.** A session counts as "with"
   if the agent read `~/.maximaize/profile.md` or you invoked the skill.
   Comparing the same period keeps "different work, different month" out of
   the numbers. (If MaximAIze is always on through `AGENTS.md`, every session
   counts as "with", so use the before/after table instead.)
3. **Before vs after**, plus a month-by-month table.

Corrections are replies like "no", "that's not what I asked" or "still
broken"; checks you had to ask for after "done" and interrupts are counted
too. Matching uses words and patterns, so treat small differences as noise
and wait for 10+ sessions on each side.

## Privacy
Everything stays on your machine. The script makes no network calls, only
reads what you typed (not tool output), and redacts API keys, tokens and email
addresses. Your profile and a cache of your own messages live in
`~/.maximaize/`; the cache drops a session once you delete its history. The only
thing it writes anywhere else is the marked MaximAIze block, and only with
`--sync --write`.

## Files
| File | Purpose |
|---|---|
| `SKILL.md` | Claude Code skill (the workflow) |
| `AGENTS.md` | Same workflow for other agents, built from `SKILL.md` |
| `scripts/build_agents.py` | Rebuilds `AGENTS.md` after you edit `SKILL.md` |
| `scripts/mine_history.py` | History miner, `--refresh` (everything in one run), `--sync` rules into instruction files, `--stats` / `--rules` checks |
| `references/refresh.md` | Weekly refresh steps, read only when one is due |
| `references/review-loop.md` | Review pass template, severities, stop rules |
| `references/profile-template.md` | Profile shape |
| `tests/` | `python3 -m unittest discover tests` |

## Status
v0.1, early. Issues and PRs welcome, especially parsers for more AI tools.

## License
MIT
