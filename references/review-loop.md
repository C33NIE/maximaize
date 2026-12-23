# Review loop details

## Pass template (keep it this small)
```
Pass N (lens: <lens>) on <diff summary>
- BLOCKER: <issue> -> <fix>
- MAJOR:   <issue> -> <fix>
- NIT:     <issue> -> <fix or skip>
Checks re-run: <command> -> pass/fail
Verdict: continue | stop (<reason>)
```

## Severity
- BLOCKER: wrong result, broken build/tests, criterion unmet, data loss risk,
  violates a profile "never" rule.
- MAJOR: works but misses a stated preference, an obvious edge case, or a
  security hole; would likely trigger a user correction.
- NIT: wording, naming, formatting with no behavioural effect.

An issue needs a concrete failure: this input or step gives that wrong result.
If you can't name one, it is a NIT or not an issue.

## Lenses
With 2 passes, combine 1+2 and 3+4.
1. Correctness: does it do the goal? do checks pass?
2. Contract: re-read the user's request word by word. Is every part of it done,
   with evidence? Is each matching profile rule followed?
3. Edges and safety: empty/large input, errors, secrets, permissions, and
   whoever else calls the code you changed.
4. Polish: consistency with project style, docs that are now out of date, debug
   leftovers, the report itself.

## Not only code
- Writing: does it answer the question in the first lines? is each fact backed
  by a source you opened? right length for this user?
- Data or research: re-derive one key number another way; check dates and units.
- UI: open it and look, at a narrow and a wide size.

## Anti-loop rules
- Never re-review an unchanged part.
- An issue fixed twice and still present is reported, not retried.
- A pass with no BLOCKER or MAJOR ends the loop.
- If a fix breaks a previous criterion, revert that fix and report.
