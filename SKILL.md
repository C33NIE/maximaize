---
name: maximaize
description: Finish a task in one go with no questions to the user. Loads a learned preference profile from the user's past AI sessions, plans with explicit acceptance criteria, executes, then runs cheap diff-only self-review passes until no blocking issues remain. Use when the user says "one go", "no questions", "maximaize", "just do it", or hands over a task to run unattended.
---

# MaximAIze: one-shot, self-reviewing execution

Goal: deliver the finished task in a single run, matching how this user likes
things done, with the fewest tokens that still give high quality.

## 0. Load the profile (cheap, cached)

1. Read `~/.maximaize/profile.md` and, if present, `./.maximaize/profile.md`
   (project rules override global ones). Read nothing else about history.
2. Only if the profile is missing, or older than 7 days, refresh it:
   - Run `python3 <skill_dir>/scripts/mine_history.py` (incremental; only new
     sessions are read). Add `--path <file-or-dir>` for other tools' exports.
   - Read `~/.maximaize/digest.md` and merge it into the profile using
     `references/profile-template.md`. Keep the profile under 60 lines.
     Promotion rules (digest counts are separate sessions, across all runs;
     copy the numbers, don't add them to the old ones):
     - "Habits": the same constraint across different requests. Write it as a
       rule in plain words ("PRs target dev", "don't commit without asking"),
       tagged `(sessions N, last YYYY-MM)`. If two targets both show up (dev
       and main), keep the stronger one and say when the other applies, only if
       the examples show it.
     - "Repeated follow-ups": you had to ask for it after "done". Add it as
       "<do it> before reporting done" in Workflow.
     - "Other repeats": add only if it says HOW you want things done; skip
       task-specific requests.
     - "Stated as a standing rule": add it tagged `(provisional)`. Drop it if
       no other session ever repeats it.
     - "One-offs" and skipped chores: never add. If a one-off matches an
       existing rule, only update its `last` date.
     - `STALE`: demote to `(provisional)` or drop.
3. Never paste the digest or raw transcripts into the answer.

## 1. Plan (one short block, no user questions)

Write, for yourself:
- **Goal**: one sentence.
- **Acceptance criteria**: 3 to 8 checkable items, from the task plus any
  profile rule that applies. This list is the review contract.
- **Assumptions**: wherever the task is ambiguous, pick the most likely
  reading (profile first, then project conventions, then common practice)
  and log it. Do not ask.
- **Stop-and-ask only if** the next step is irreversible or outward-facing
  (deleting data, force-push, prod deploy, sending messages, spending money).
  Everything else proceeds.

## 2. Execute

Do the work. Prefer the project's existing patterns. Run real checks (tests,
type checker, linter, build, a quick run) whenever they exist: evidence beats
self-opinion and costs fewer tokens than re-reading.

## 3. Review loop (see `references/review-loop.md`)

Repeat up to **4 passes**:
1. Review **only what changed since the last pass** (the diff), against the
   acceptance criteria and profile rules. Pass 1 reviews the whole output.
2. List issues as `BLOCKER | MAJOR | NIT` with a one-line fix each.
3. Fix all BLOCKER and MAJOR. Fix NITs only if trivial.
4. Re-run the checks that cover the changed parts.

**Stop when** a pass finds zero BLOCKER/MAJOR, or two passes in a row find
only NITs, or 4 passes are done. If an issue survives 2 fix attempts, stop
fixing it and report it.

Each pass rotates its lens so passes are not duplicates:
pass 1 correctness, pass 2 criteria + user preferences, pass 3 edge cases +
security, pass 4 polish/consistency.

## 4. Report (short)

- What was done (1 to 3 lines) and how it was verified.
- Assumptions made (bullets).
- Anything left open, and why.
Match the profile's preferred length and tone.

## 5. Learn

If the user corrects the result afterwards, append that correction as a rule
to the right profile file tagged `(provisional)`, or update `last` on the
matching rule. It becomes a full rule once the digest shows it in a second
session. This is what makes the next run need zero corrections.

## Token rules
- Profile is loaded once; history is never re-read during a task.
- Reviews read diffs, not whole files, after pass 1.
- Do not restate the plan, the code, or the review in the final answer.
- Prefer running a check over reasoning about whether it would pass.
