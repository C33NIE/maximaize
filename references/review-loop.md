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

## Lenses
1. Correctness: does it do the goal? do checks pass?
2. Contract: each acceptance criterion ticked? each matching profile rule followed?
3. Edges and safety: empty/large input, errors, secrets, permissions.
4. Polish: consistency with project style, docs, the report itself.

## Anti-loop rules
- Never re-review an unchanged part.
- An issue fixed twice and still present is reported, not retried.
- A pass that only finds NITs after a NIT-only pass ends the loop.
- If a fix breaks a previous criterion, revert that fix and report.
