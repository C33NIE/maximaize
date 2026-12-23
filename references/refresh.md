# Profile refresh (weekly)

Only when `~/.maximaize/profile.md` is missing or more than 7 days old, or the
user asks for it. Never paste the digest or raw transcripts into the answer.

## 1. Run one command
```
python3 <skill_dir>/scripts/mine_history.py --refresh --here --write
```
On Windows use `python` or `py -3`: `python3` is often only a Store shortcut.
Add `--path <file-or-dir>` for other tools' exports. It prints, in this order:
- the **digest**: what the user kept saying, counted in separate sessions;
- the **rule check** for the existing profile, or a note that it wrote a first
  draft profile;
- the **sync**: which rules it put in the MaximAIze block of the global
  instruction files and this project's CLAUDE.md / AGENTS.md / GEMINI.md. It
  keeps lines the user added there and never re-adds one the user deleted.

## 2. Merge the digest into the profile
Use the shape in `<skill_dir>/references/profile-template.md`. Keep it under 60
lines. Counts already cover all history: copy them, don't add them up. Every
new rule gets `since <today>`; only step 3 changes an existing `since`. A rule
that holds in one project goes in `./.maximaize/profile.md`.

| Digest section | What to do |
|---|---|
| Habits | Write as a plain rule ("PRs target dev"), tagged `(sessions N, last YYYY-MM, since YYYY-MM-DD)`. If two targets show up (dev and main), keep the stronger one; say when the other applies only if the examples show it. Skip one whose examples are about the product, not about how to work. |
| Repeated follow-ups | Add "<do it> before reporting done" to Workflow. |
| Other repeats | Add only if it says HOW the user wants things done. |
| Stated as a standing rule | Add tagged `(provisional, since YYYY-MM-DD)`, if it really is a rule. Drop it later if no other session repeats it. |
| One-offs, skipped chores | Never add. A one-off only updates the `last` date of the rule it matches. |
| Marked `STALE` | Demote to `(provisional)` or drop. |

Set `Updated:` to today, even if nothing else changed.

## 3. Act on the rule check
- `STILL CORRECTED`: the rule isn't changing what the agent does. Rewrite it to
  say exactly what to do and when, using the quoted latest message; set `since`
  to today and add `reworded` to its tag. If it already says `reworded`, leave
  it and flag it in the report: it needs the user's own wording.
- `IMPROVING` / `WORKING`: keep it as it is.
- "not enough data": change nothing. Never delete a rule because of this check.

## 4. Add to the final report
At most three lines: the strongest `WORKING` or `IMPROVING` rule with its
numbers ("'PRs target dev': said 29 -> 9 times per 100 sessions"), any rule
flagged for the user's wording, and the files the sync changed.
