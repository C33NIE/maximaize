---
name: maximaize
description: Finish a task in one go with no questions to the user. Loads a learned preference profile from the user's past AI sessions, plans with explicit acceptance criteria, executes, proves each criterion with a real check, then runs cheap diff-only self-review passes until no blocking issues remain. Use when the user says "one go", "no questions", "maximaize", "just do it", or hands over a task to run unattended. Also use for "refresh my profile" or "what have you learned about how I work".
---

# MaximAIze: one-shot, self-reviewing execution

Goal: deliver the finished task in a single run, matching how this user likes
things done, with the fewest tokens that still give high quality.

## 0. Load the profile

Read `~/.maximaize/profile.md` and, if present, `./.maximaize/profile.md`
(project rules override global ones). Read nothing else about history.
Only if the global profile is missing, or its `Updated:` date is more than 7
days old, follow `<skill_dir>/references/refresh.md` first (one command, then
a short edit). If the refresh fails, carry on without it and say so.

What the user says in this task always beats the profile.

## 1. Size the task, then plan (no user questions)

| Size | Looks like | Plan | Review passes |
|---|---|---|---|
| Small | one obvious edit, a question | none: just do it, following the profile | 1 quick look at the diff |
| Normal | a feature, a bug, a document | the block below | up to 2 |
| Large or risky | many files, data, auth, money, public API | the block below | up to 4 |

Write, for yourself:
- **Goal**: one sentence.
- **Acceptance criteria**: 3 to 8 items, from the task plus every profile rule
  that applies. Give each one the check that will prove it: a command, a
  screen to open, a value to compare. "Looks right" is not a check.
- **Assumptions**: wherever the task is ambiguous, pick the most likely
  reading (profile first, then project conventions, then common practice)
  and log it. Do not ask.
- **Stop and ask only if** the next step is irreversible or outward-facing
  (deleting data, force-push, prod deploy, sending messages, spending money)
  and the user didn't already ask for it. Finish everything else first.

## 2. Execute

- Look before writing: find how the project already does this and follow it.
- For a bug, reproduce it first; fix the cause, not the symptom.
- Change only what the goal needs. Note other problems you see in the report.
- If the same approach fails twice, stop repeating it: re-read the error,
  question the assumption behind it, and try a different route.

## 3. Prove it, then review

**Prove it.** Run the check for every acceptance criterion, and the project's
own tests, type checker, linter or build where they exist. Do every "before
reporting done" rule in the profile now, not when the user asks. Mark each
criterion `met` (with what you ran and saw), `not met`, or `not checked` (with
why). Never report something as working that you didn't see working.

**Review** up to the passes from step 1, with the lenses and stop rules in
`<skill_dir>/references/review-loop.md` (read it for Normal and Large tasks):
1. Pass 1 reviews the whole output; later passes only what changed since.
2. List issues as `BLOCKER | MAJOR | NIT` with a one-line fix each.
3. Fix every BLOCKER and MAJOR, and trivial NITs. Re-run the affected checks.
4. Stop at a pass with no BLOCKER or MAJOR. An issue that survives 2 fixes gets
   reported, not retried.

## 4. Report (short)

- What was done (1 to 3 lines) and what you ran to verify it.
- Assumptions made, only those that could change the result.
- Anything not met, not checked or left open, and why. Say this plainly.
- Only if the profile was refreshed: the lines `refresh.md` asks for.

Match the profile's preferred length and tone.

## 5. Learn

If the user corrects the result, fix it, then record the general rule behind
the correction (not the one-time detail) in the right profile file:
`- <rule> (provisional, since <today>)`. If a rule already covers it, update
its `last` date and make its wording more specific instead. Project-only rules
go in `./.maximaize/profile.md`.

## Token rules
- History is never re-read during a task; the profile is loaded once.
- Prefer running a check over reasoning about whether it would pass.
- Do not restate the plan, the code, or the review in the final answer.
