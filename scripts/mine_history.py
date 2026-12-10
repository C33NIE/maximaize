#!/usr/bin/env python3
"""MaximAIze history miner.

Reads past AI-agent sessions (Claude Code, Codex, any role/content JSONL or JSON
export), keeps only what the *person* typed, scores each message for
preference signal (corrections, "always/never", style asks), and writes a
small digest the agent turns into a preference profile.

Token-saving design:
  * Incremental: remembers file mtimes in state.json, only re-reads new/changed files.
  * Strips tool results, system wrappers, pasted logs, secrets.
  * Dedupes and keeps only the highest-signal lines up to --budget characters.

Usage:
  python3 mine_history.py                 # scan default locations
  python3 mine_history.py --path ~/exports/chatgpt.json --budget 8000
  python3 mine_history.py --full          # ignore state, rescan everything
Output: ~/.maximaize/digest.md (override with --out)
"""
import argparse, glob, hashlib, json, os, re, sys, time
from collections import Counter, defaultdict

HOME = os.path.expanduser("~")
DATA = os.path.join(HOME, ".maximaize")
DEFAULT_SOURCES = {
    "claude-code": [os.path.join(HOME, ".claude", "projects", "**", "*.jsonl")],
    "codex": [os.path.join(HOME, ".codex", "sessions", "**", "*.jsonl"),
              os.path.join(HOME, ".codex", "history.jsonl")],
    "gemini": [os.path.join(HOME, ".gemini", "tmp", "**", "*.json")],
}

# --- signal patterns ---------------------------------------------------------
CORRECTION = re.compile(r"\b(no[,.!]|nope|wrong|not what|i said|i meant|instead|actually|undo|revert|stop|don'?t|do not|shouldn'?t|why did you|that'?s not|didn'?t ask|too (long|short|verbose|much)|again)\b", re.I)
RULE = re.compile(r"\b(always|never|prefer|i like|i want|i hate|make sure|from now on|every time|by default|please use|use .* instead|keep it|remember)\b", re.I)
STYLE = re.compile(r"\b(brief|concise|short|detailed|explain|comments?|tests?|typescript|python|tabs|spaces|naming|format|style|commit|branch|pr\b|readme|docs?|emoji|markdown|bullet)\b", re.I)
NOISE = re.compile(r"^\s*(<command-|<local-command|<system-reminder|<user-prompt|caveat:|\[request interrupted)", re.I)
SECRET = re.compile(r"(sk-[A-Za-z0-9_\-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9\-]{10,}|eyJ[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{10,}|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[a-z]{2,})")
INTERRUPT = re.compile(r"\[request interrupted by user", re.I)


def text_of(content):
    """Flatten message content (str or list of blocks) to user-typed text only."""
    if isinstance(content, str):
        return content
    out = []
    if isinstance(content, list):
        for b in content:
            if isinstance(b, str):
                out.append(b)
            elif isinstance(b, dict):
                t = b.get("type", "")
                if t in ("tool_result", "function_call_output", "image", "input_image"):
                    continue
                if "text" in b and isinstance(b["text"], str):
                    out.append(b["text"])
    return "\n".join(out)


def user_msgs_from_obj(o):
    """Yield (text, extra) for user-authored messages in one record of any known format."""
    if not isinstance(o, dict):
        return
    # Claude Code: {"type":"user","message":{"role":"user","content":...}}
    if o.get("type") == "user" and isinstance(o.get("message"), dict):
        if o.get("isMeta") or o.get("isSidechain"):
            return
        yield text_of(o["message"].get("content")), o.get("cwd")
        return
    # Codex new: {"type":"response_item","payload":{"type":"message","role":"user",...}}
    p = o.get("payload")
    if isinstance(p, dict):
        if p.get("type") == "message" and p.get("role") == "user":
            yield text_of(p.get("content")), o.get("cwd")
        elif p.get("type") == "user_message" and isinstance(p.get("message"), str):
            yield p["message"], None
        return
    # Codex history.jsonl: {"session_id","ts","text"}
    if "session_id" in o and isinstance(o.get("text"), str):
        yield o["text"], None
        return
    # Generic: {"role":"user","content":...}
    if o.get("role") in ("user", "human"):
        yield text_of(o.get("content") or o.get("text") or o.get("parts")), None
        return
    # ChatGPT export mapping / nested lists: walk
    for v in o.values():
        if isinstance(v, (dict, list)):
            yield from walk(v)


def walk(v):
    if isinstance(v, list):
        for x in v:
            yield from walk(x)
    elif isinstance(v, dict):
        a = v.get("author")
        if isinstance(a, dict) and a.get("role") == "user" and isinstance(v.get("content"), dict):
            yield text_of(v["content"].get("parts")), None
            return
        yield from user_msgs_from_obj(v)


def tool_files(o):
    """Collect file paths the agent touched (signals languages/stack)."""
    m = o.get("message") if isinstance(o, dict) else None
    if isinstance(m, dict) and isinstance(m.get("content"), list):
        for b in m["content"]:
            if isinstance(b, dict) and b.get("type") == "tool_use":
                inp = b.get("input") or {}
                fp = inp.get("file_path") or inp.get("path")
                if isinstance(fp, str):
                    yield fp


def read_records(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            if path.endswith(".jsonl"):
                for line in f:
                    line = line.strip()
                    if line:
                        try:
                            yield json.loads(line)
                        except ValueError:
                            pass
            else:
                yield json.load(f)
    except (OSError, ValueError):
        return


def clean(t, maxlen):
    t = SECRET.sub("[redacted]", t.strip())
    t = re.sub(r"```.*?```", "[code]", t, flags=re.S)
    t = re.sub(r"\s+", " ", t)
    return t[:maxlen] + ("…" if len(t) > maxlen else "")


def score(t):
    s = 0
    s += 3 * bool(CORRECTION.search(t))
    s += 3 * bool(RULE.search(t))
    s += 1 * bool(STYLE.search(t))
    if len(t) > 600:
        s -= 2  # long pastes are usually task dumps, not preferences
    return s


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--path", action="append", default=[], help="extra file/dir/glob (repeatable)")
    ap.add_argument("--out", default=os.path.join(DATA, "digest.md"))
    ap.add_argument("--budget", type=int, default=10000, help="max chars of quoted messages")
    ap.add_argument("--maxlen", type=int, default=280, help="max chars per quoted message")
    ap.add_argument("--full", action="store_true", help="ignore incremental state")
    ap.add_argument("--project", help="only sessions whose path/cwd contains this string")
    a = ap.parse_args()

    os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
    state_path = os.path.join(DATA, "state.json")
    state = {}
    if not a.full and os.path.exists(state_path):
        try:
            state = json.load(open(state_path))
        except ValueError:
            state = {}

    sources = {k: list(v) for k, v in DEFAULT_SOURCES.items()}
    for p in a.path:
        p = os.path.expanduser(p)
        sources.setdefault("extra", []).extend(
            [os.path.join(p, "**", "*.json*")] if os.path.isdir(p) else [p])

    msgs, files_seen, per_src = [], Counter(), Counter()
    interrupts, sessions, new_state = 0, 0, dict(state)
    for src, globs in sources.items():
        for g in globs:
            for path in glob.glob(g, recursive=True):
                try:
                    mt = os.path.getmtime(path)
                except OSError:
                    continue
                if state.get(path) == mt:
                    continue
                if a.project and a.project not in path:
                    continue
                new_state[path] = mt
                sessions += 1
                for o in read_records(path):
                    for fp in tool_files(o):
                        ext = os.path.splitext(fp)[1].lower()
                        if ext:
                            files_seen[ext] += 1
                    for t, cwd in user_msgs_from_obj(o):
                        if not t or not t.strip():
                            continue
                        if INTERRUPT.search(t):
                            interrupts += 1
                            continue
                        if NOISE.search(t):
                            continue
                        per_src[src] += 1
                        msgs.append((src, clean(t, a.maxlen)))

    # dedupe, score, rank
    seen, ranked = set(), []
    for src, t in msgs:
        h = hashlib.md5(t.lower()[:120].encode()).hexdigest()
        if h in seen:
            continue
        seen.add(h)
        s = score(t)
        if s > 0:
            ranked.append((s, src, t))
    ranked.sort(key=lambda x: -x[0])
    used, picked = 0, []
    for s, src, t in ranked:
        if used + len(t) > a.budget:
            break
        picked.append((s, src, t))
        used += len(t)

    groups = defaultdict(list)
    for s, src, t in picked:
        kind = "correction" if CORRECTION.search(t) else "rule" if RULE.search(t) else "style"
        groups[kind].append(f"- [{src}] {t}")

    if not picked and os.path.exists(a.out):
        os.makedirs(DATA, exist_ok=True)
        json.dump(new_state, open(state_path, "w"))
        print(f"no new high-signal messages ({sessions} sessions); kept existing {a.out}")
        return
    with open(a.out, "w", encoding="utf-8") as f:
        f.write(f"# MaximAIze digest ({time.strftime('%Y-%m-%d')})\n\n")
        f.write(f"Sessions scanned (new/changed): {sessions}. User messages: {sum(per_src.values())} "
                f"({dict(per_src)}). Interrupts: {interrupts}. High-signal kept: {len(picked)}.\n")
        if files_seen:
            f.write("Top file types touched: " + ", ".join(f"{e}×{n}" for e, n in files_seen.most_common(10)) + "\n")
        for kind, title in (("correction", "Corrections (what went wrong before)"),
                            ("rule", "Stated rules / preferences"),
                            ("style", "Style mentions")):
            if groups[kind]:
                f.write(f"\n## {title}\n" + "\n".join(groups[kind]) + "\n")
        if not picked:
            f.write("\nNo new high-signal messages. Keep the existing profile.\n")

    os.makedirs(DATA, exist_ok=True)
    json.dump(new_state, open(state_path, "w"))
    print(f"digest: {a.out} ({used} chars, {len(picked)} items, {sessions} sessions)")


if __name__ == "__main__":
    sys.exit(main())
