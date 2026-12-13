#!/usr/bin/env python3
"""MaximAIze history miner.

Reads past AI-agent sessions (Claude Code, Codex, any role/content JSONL or JSON
export), keeps only what the *person* typed, scores each message for
preference signal (corrections, "always/never", style asks), and writes a
small digest the agent turns into a preference profile.

Token-saving design:
  * Incremental: remembers file mtimes in state.json, only re-reads new/changed files.
  * Strips tool results, system wrappers, pasted logs, secrets.
  * Groups differently-worded versions of the same ask and counts how many
    separate sessions each appeared in (persisted in digest.clusters.json), so
    one frustrated session can't look like a habit.
  * Separates habits from chores: pulls the constraint out of each request
    ("...against dev", "don't commit without asking", "too verbose") and counts
    it across different tasks, and spots checks you keep asking for after the
    agent says it's done.
  * Keeps only the highest-signal groups up to --budget characters.

Usage:
  python3 mine_history.py                 # scan default locations
  python3 mine_history.py --path ~/exports/chatgpt.json --budget 8000
  python3 mine_history.py --full          # ignore state, rescan everything
Output: ~/.maximaize/digest.md (override with --out)
"""
import argparse, glob, hashlib, json, os, re, sys, time
from collections import Counter, defaultdict

HOME = os.path.expanduser("~")
STORE_VERSION = 2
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
NOISE = re.compile(r"^\s*(<command-|<local-command|<system-reminder|<user-prompt|<[a-z][a-z0-9-]*-command>|caveat:|\[request interrupted)", re.I)
PASTE = re.compile(r"<pasted_content[^>]*>.*?(</pasted_content[^>]*>|$)", re.I | re.S)
SECRET = re.compile(r"(sk-[A-Za-z0-9_\-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9\-]{10,}|eyJ[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{10,}|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[a-z]{2,})")
INTERRUPT = re.compile(r"\[request interrupted by user", re.I)
# Phrasing that signals a standing rule even if said in only one session.
# Bare "always"/"never" is NOT enough: it's often a one-off said in frustration.
DURABLE = re.compile(r"\b(from now on|going forward|by default|in (the )?future|remember (that|to)|as a rule)\b", re.I)
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}")
# Text the agent app wraps around or appends to what the person typed.
HARNESS = re.compile(
    r"(^\s*the user sent a new message while you were working:\s*"
    r"|\s*this is how claude code surfaces messages the user sends mid-turn.*$"
    r"|\[[^\]]{0,600}\b(mention this to the user|continue working normally|system[- ]reminder|usage limit)\b[^\]]{0,600}\])",
    re.I | re.S)
STOP = set("""a an the and or but if then so to of in on at for with by from as is are was were be been
being it its this that these those i me my you your we our they them he she do does did done have has
had can could would should will just please pls ok okay also very really there here what which who
when where how why all any some not no yes up out into about than too more most only own same such
let lets get got make made use used using want need like one thing things stuff again still way stop
keep already said told now first last time bit lot much many even ever every well right sure guys hey""".split())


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
                data = json.load(f)
                # A top-level list is a list of conversations (ChatGPT export) or of
                # messages (Gemini CLI): yield items so each gets its own session/date.
                if isinstance(data, list):
                    yield from data
                else:
                    yield data
    except (OSError, ValueError):
        return


def session_key(o, path):
    """Stable id of the conversation a record belongs to (falls back to the file)."""
    if isinstance(o, dict):
        for k in ("sessionId", "session_id", "conversation_id"):
            if isinstance(o.get(k), str) and o[k]:
                return o[k]
        p = o.get("payload")
        if isinstance(p, dict) and isinstance(p.get("id"), str) and o.get("type") == "session_meta":
            return p["id"]
        if "mapping" in o and isinstance(o.get("id"), str):
            return o["id"]
    return path


def date_of(o, fallback):
    """YYYY-MM-DD of a record, from whatever timestamp field the format uses."""
    if isinstance(o, dict):
        for k in ("timestamp", "ts", "create_time", "created_at"):
            v = o.get(k)
            if isinstance(v, (int, float)) and v > 0:
                return time.strftime("%Y-%m-%d", time.localtime(v / 1000 if v > 1e12 else v))
            if isinstance(v, str) and DATE.match(v):
                return v[:10]
    return fallback


def msg_time(o):
    """Exact timestamp of a record, used to spot the same message copied into a resumed session."""
    if isinstance(o, dict):
        for k in ("timestamp", "ts", "create_time", "created_at"):
            if o.get(k):
                return str(o[k])
    return ""


def tokens(t):
    """Content words used to group differently-worded versions of the same ask."""
    out = set()
    for w in re.findall(r"[a-z0-9][a-z0-9'_\-./]*", t.lower()):
        w = w.strip("'.-/")
        if len(w) < 2 or w in STOP or w in ("code", "redacted"):
            continue
        if len(w) > 4 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        out.add(w)
    return out


def similar(a, b):
    if not a or not b:
        return False
    inter = len(a & b)
    if inter / len(a | b) >= 0.5:
        return True
    small, large = sorted((len(a), len(b)))
    # A short complaint ("too verbose") inside a slightly longer one still matches,
    # but a single word never swallows long messages.
    return inter / small >= 0.8 and (small >= 3 or large <= small + 1)


def clean(t, maxlen):
    t = PASTE.sub(" [paste] ", t)  # pasted logs/docs are content, not preferences
    t = HARNESS.sub(" ", t)
    t = SECRET.sub("[redacted]", t.strip())
    t = re.sub(r"```.*?```", "[code]", t, flags=re.S)
    t = re.sub(r"\s+", " ", t).strip()
    if not re.sub(r"\[(paste|code|redacted)\]", "", t).strip():
        return ""
    return t[:maxlen] + ("…" if len(t) > maxlen else "")


# --- habits vs chores ----------------------------------------------------------
# A chore is a request ("push this branch"). A habit is the constraint that keeps
# coming back across *different* requests ("...against dev", "don't commit
# without asking", "too verbose"), or something you keep having to ask for after
# the agent says it's done ("test it"). The miner pulls those constraints out of
# each message and counts them per session, separately from the message itself.
_BR = {"develop": "dev", "development": "dev", "master": "main", "production": "prod", "stage": "staging"}
TARGET = re.compile(r"\b(?:prs?|pull requests?|merg\w*|commit\w*|push\w*|deploy\w*|mov\w*|base|target\w*|rebase)\b"
                    r"[^.?!\n]{0,40}?\b(?:against|to|into|onto|on|off)\s+(?:the\s+)?(?:latest\s+)?"
                    r"(dev|develop|development|main|master|staging|stage|prod|production|release)\b", re.I)
NEW_BRANCH = re.compile(r"\b(?:on|to|in|into|onto|off to|hop off to)\s+(?:a\s+)?(?:new|separate|fresh) branch\b", re.I)
AVOID = re.compile(r"\b(?:don'?t|dont|do not|never|no need to|avoid)\s+((?:[a-z'-]+ *){1,6})", re.I)
ALWAYS = re.compile(r"\b(?:always|make sure (?:to|you)|remember to|from now on,?)\s+((?:[a-z'-]+ *){1,6})", re.I)
# Verbs after "don't" that hedge or describe, rather than tell the agent what not to do.
_NOT_A_RULE = set("""think know see understand need want have get care worry mind like believe feel yet really
even seem seems mean wanna gotta matter exist remember forget wait""".split())
# "too long"/"too short" are left out: usually about the product ("0.6s is too long"), not the replies.
TOO = re.compile(r"\b(?:too|overly|way too)\s+(verbose|wordy|complex|complicated|fancy)\b|\b(over-?engineer)", re.I)
_TOO = {"wordy": "verbose", "complicated": "complex", "over-engineer": "over-engineered",
        "overengineer": "over-engineered"}
MANNER = re.compile(r"\b(thorough(?:ly)?|be brief|keep it (?:brief|short)|briefly|concise(?:ly)?|step by step"
                    r"|in detail|pristine|minimal)\b", re.I)
_MANNER = {"thoroughly": "thorough", "be brief": "brief", "keep it brief": "brief", "keep it short": "brief",
           "briefly": "brief", "concise": "brief", "concisely": "brief", "pristine": "polished",
           "in detail": "detailed"}
APPROVAL = re.compile(r"^\s*(yes|yeah|yep|yup|sure|ok|okay|go ahead|do it|alright|please do)\b", re.I)
PREFER = re.compile(r"\b(?:use|with|prefer)\s+([\w.+#-]+)\s+(?:instead of|over|rather than|not)\s+([\w.+#-]+)", re.I)
VERIFY = re.compile(r"\b(test(?:s|ing|ed)?|check(?! out)|verify|review|lint|does it work)\b", re.I)
_VERIFY = {"tests": "test", "testing": "test", "tested": "test", "does it work": "test", "check": "verify"}
SELF = re.compile(r"\b(i'?ll|i will|myself|i have|i've|already|i did|i ran)\b", re.I)
ACTION = re.compile(
    r"^(?:(?:yes|yeah|yep|sure|ok|okay|alright|great|cool|nice|now|then|and|so|please|pls|just|lets|let's"
    r"|go ahead and|can you|could you)[,!.]?\s+)*(?:commit|push|pull|merge|open|create|make|add|remove|delete"
    r"|fix|run|test|try|deploy|build|install|move|rename|update|continue|do|check|review|start|go|proceed|ship"
    r"|redo|retry|undo|revert|close|bump|release|get rid)\b", re.I)


def words(t):
    """Content words in order (for short, readable habit keys)."""
    out = []
    for w in re.findall(r"[a-z][a-z'-]*", t.lower()):
        w = w.strip("'-")
        if len(w) > 1 and w not in STOP and w not in out:
            out.append(w)
    return out


def signatures(t):
    """(key, label) pairs for the durable constraints stated in one message.

    Questions ("won't that push to prod?") are skipped: they ask, they don't direct.
    """
    t = " ".join(x for x in re.findall(r"[^.!?\n]+[.!?\n]?", t) if not x.rstrip().endswith("?"))
    out = []
    for m in TARGET.finditer(t):
        b = m.group(1).lower()
        b = _BR.get(b, b)
        out.append((f"target:{b}", f"work targets {b}"))
    if NEW_BRANCH.search(t):
        out.append(("newbranch", "do changes on a new branch"))
    for rx, kind, verb in ((AVOID, "avoid", "don't"), (ALWAYS, "always", "always")):
        for m in rx.finditer(t):
            w = words(m.group(1))[:3]
            if w and len(w[0]) > 2 and w[0] not in _NOT_A_RULE:
                out.append((f"{kind}:{' '.join(w)}", f"{verb} {' '.join(w)}"))
    for m in TOO.finditer(t):
        v = (m.group(1) or m.group(2)).lower()
        v = _TOO.get(v, v)
        out.append((f"too:{v}", f"too {v} (complaint)" if v != "over-engineered" else "don't over-engineer"))
    for m in MANNER.finditer(t):
        v = m.group(1).lower()
        v = _MANNER.get(v, v)
        out.append((f"manner:{v}", f"be {v}"))
    for m in PREFER.finditer(t):
        x, y = m.group(1).lower(), m.group(2).lower()
        if x not in STOP and y not in STOP:
            out.append((f"prefer:{x}>{y}", f"use {x}, not {y}"))
    seen, uniq = set(), []
    for k, lab in out:
        if k not in seen:
            seen.add(k)
            uniq.append((k, lab))
    return uniq


def followup(t, prev):
    """You asked for a check right after the agent finished: it should have done it unasked."""
    if prev is None or len(t) > 120 or SELF.search(t):
        return None
    # "yes, test it" answers the agent's own offer: the agent was already on it.
    if APPROVAL.match(t) and prev.rstrip().endswith("?"):
        return None
    m = VERIFY.search(t)
    if not m or m.start() > 40:
        return None
    v = m.group(1).lower()
    v = _VERIFY.get(v, v)
    return (f"followup:{v}", f"{v} before saying done (you kept asking)")


def is_chore(t, sigs):
    """A plain request with no stated constraint: says what to do now, not how you like things."""
    return not sigs and not DURABLE.search(t) and (bool(ACTION.match(t)) or len(tokens(t)) <= 2)


def assistant_text(o):
    """The agent's visible reply in one record, if this record is one."""
    if not isinstance(o, dict):
        return None
    if o.get("type") == "assistant" and isinstance(o.get("message"), dict):
        return text_of(o["message"].get("content")) or None
    p = o.get("payload")
    if isinstance(p, dict) and p.get("type") == "message" and p.get("role") == "assistant":
        return text_of(p.get("content")) or None
    if o.get("role") in ("assistant", "model"):
        return text_of(o.get("content") or o.get("parts")) or None
    return None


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
    ap.add_argument("--min-sessions", type=int, default=2, help="separate sessions before a rule counts as recurring")
    ap.add_argument("--stale-days", type=int, default=90, help="flag rules not seen for this many days")
    a = ap.parse_args()

    os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
    # State and the cluster store live next to the digest, so a --project run
    # with its own --out keeps its own counts.
    default_out = a.out == os.path.join(DATA, "digest.md")
    state_path = os.path.join(DATA, "state.json") if default_out else os.path.splitext(a.out)[0] + ".state.json"
    clusters_path = os.path.splitext(a.out)[0] + ".clusters.json"
    store = None
    if os.path.exists(clusters_path):
        try:
            store = json.load(open(clusters_path, encoding="utf-8"))
        except ValueError:
            store = None
    # No store yet, or one from an older version: rescan everything so session
    # counts cover all history, not just sessions added since last time.
    if a.full or not isinstance(store, dict) or store.get("v") != STORE_VERSION:
        a.full, store = True, None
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

    clusters = store["msgs"] if store else []
    habits = store["habits"] if store else {}
    index = defaultdict(set)  # token -> cluster ids
    seen_ids = set()  # message ids already counted, across runs
    for i, c in enumerate(clusters):
        seen_ids.update(c["mh"])
        for w in c["tok"]:
            index[w].add(i)
        c["ses"], c["mh"] = set(c["ses"]), set(c["mh"])
    for h in habits.values():
        seen_ids.update(h["mh"])
        h["ses"], h["mh"], h["vx"] = set(h["ses"]), set(h["mh"]), set(h["vx"])

    def add(t, s, src, sk, day, mid):
        """File one scored message under the cluster of same-meaning messages."""
        tok = tokens(t)
        best, best_j = None, 0.0
        for i in set().union(*(index[w] for w in tok)) if tok else ():
            ct = set(clusters[i]["tok"])
            if similar(tok, ct):
                j = len(tok & ct) / len(tok | ct)
                if j > best_j:
                    best, best_j = i, j
        if best is None and not tok:
            best = next((i for i, c in enumerate(clusters) if c["rep"].lower() == t.lower()), None)
        if best is None:
            clusters.append({"rep": t, "rs": s, "tok": sorted(tok), "ses": set(), "mh": set(),
                             "src": [], "first": day, "last": day, "durable": False})
            best = len(clusters) - 1
            for w in tok:
                index[w].add(best)
        c = clusters[best]
        c["ses"].add(sk)
        c["mh"].add(mid)
        c["first"], c["last"] = min(c["first"], day), max(c["last"], day)
        # Questions and bug reports ("is X on by default?") aren't rules.
        c["durable"] = c["durable"] or bool(DURABLE.search(t) and "?" not in t and len(t) < 200)
        if src not in c["src"]:
            c["src"].append(src)
        if s > c["rs"] or (s == c["rs"] and len(t) < len(c["rep"])):
            c["rep"], c["rs"] = t, s  # keep the clearest wording; tokens stay as grouped
        touched.add(best)

    def add_habit(key, label, t, sk, day, mid):
        h = habits.setdefault(key, {"label": label, "ses": set(), "mh": set(), "vx": set(),
                                    "ex": [], "first": day, "last": day})
        h["ses"].add(sk)
        h["mh"].add(mid)
        h["vx"].add(hashlib.md5(" ".join(sorted(tokens(t))).encode()).hexdigest()[:8])
        h["first"], h["last"] = min(h["first"], day), max(h["last"], day)
        ex = t if len(t) <= 100 else t[:97] + "..."
        if ex not in h["ex"] and len(h["ex"]) < 3:
            h["ex"].append(ex)
        touched_h.add(key)

    files_seen, per_src, touched, touched_h, run_sessions = Counter(), Counter(), set(), set(), set()
    interrupts, files, new_state = 0, 0, dict(state)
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
                files += 1
                fallback_day = time.strftime("%Y-%m-%d", time.localtime(mt))
                last_reply = {}  # session -> the agent's latest visible reply
                for o in read_records(path):
                    for fp in tool_files(o):
                        ext = os.path.splitext(fp)[1].lower()
                        if ext:
                            files_seen[ext] += 1
                    sk = hashlib.md5((src + "|" + session_key(o, path)).encode()).hexdigest()[:10]
                    reply = assistant_text(o)
                    if reply:
                        last_reply[sk] = reply
                        continue
                    day, stamp = date_of(o, fallback_day), msg_time(o)
                    for t, cwd in user_msgs_from_obj(o):
                        if not t or not t.strip():
                            continue
                        if INTERRUPT.search(t):
                            interrupts += 1
                            continue
                        if NOISE.search(t):
                            continue
                        per_src[src] += 1
                        run_sessions.add(sk)
                        t = clean(t, a.maxlen)
                        if not t:
                            continue
                        # Same text at the same instant is one message, even if a resumed
                        # session copied it into another file. A long message repeated word
                        # for word is a copy (forks restamp it), not a habit.
                        key = "" if len(t) > 80 else (stamp or sk)
                        mid = hashlib.md5((key + "|" + t.lower()).encode()).hexdigest()[:12]
                        if mid in seen_ids:
                            continue
                        seen_ids.add(mid)
                        sigs = signatures(t)
                        fu = followup(t, last_reply.get(sk))
                        for k, lab in sigs + ([fu] if fu else []):
                            add_habit(k, lab, t, sk, day, mid)
                        s = score(t)
                        if s > 0:
                            add(t, s, src, sk, day, mid)

    # Keep the store bounded: forget the oldest one-session clusters first.
    if len(clusters) > 5000:
        keep = sorted(range(len(clusters)), key=lambda i: (len(clusters[i]["ses"]) > 1, clusters[i]["last"]))
        drop = set(keep[: len(clusters) - 5000])
        touched = {i for i in touched if i not in drop}
        clusters_kept = [c for i, c in enumerate(clusters) if i not in drop]
    else:
        clusters_kept = clusters

    def save():
        os.makedirs(DATA, exist_ok=True)
        json.dump(new_state, open(state_path, "w"))
        out = {"v": STORE_VERSION,
               "msgs": [dict(c, ses=sorted(c["ses"]), mh=sorted(c["mh"])) for c in clusters_kept],
               "habits": {k: dict(h, ses=sorted(h["ses"]), mh=sorted(h["mh"]), vx=sorted(h["vx"]))
                          for k, h in habits.items()}}
        json.dump(out, open(clusters_path, "w", encoding="utf-8"))

    if not touched and not touched_h and os.path.exists(a.out):
        save()
        print(f"no new high-signal messages ({files} files); kept existing {a.out}")
        return

    stale_cut = time.strftime("%Y-%m-%d", time.localtime(time.time() - a.stale_days * 86400))

    def kind(t):
        if DURABLE.search(t):
            return "rule"
        return "correction" if CORRECTION.search(t) else "rule" if RULE.search(t) else "style"

    def plural(n, w):
        return f"{n} {w}{'s' * (n != 1)}"

    def stale(d):
        return " · STALE" if d < stale_cut else ""

    def line(c):
        tag = (f"{kind(c['rep'])} · {plural(len(c['ses']), 'session')} · {plural(len(c['mh']), 'msg')}"
               f" · last {c['last']}{stale(c['last'])}")
        return f"- [{tag}] {c['rep']}"

    def hline(h):
        ex = " · ".join(f'"{e[:90]}"' for e in h["ex"][:2])
        tag = (f"{h['label']} · {plural(len(h['ses']), 'session')} · "
               f"{plural(len(h['vx']), 'different request')} · last {h['last']}{stale(h['last'])}")
        return f"- [{tag}] e.g. {ex}"

    def chore(c):
        return is_chore(c["rep"], signatures(c["rep"]))

    by_strength = lambda h: (-len(h["ses"]), -len(h["vx"]))
    promoted = {k for k, h in habits.items() if len(h["ses"]) >= a.min_sessions}
    found = [habits[k] for k in promoted]
    habit_list = sorted((h for h in found if not h["label"].endswith("(you kept asking)")), key=by_strength)
    follow_list = sorted((h for h in found if h["label"].endswith("(you kept asking)")), key=by_strength)
    recurring = [c for c in clusters_kept if len(c["ses"]) >= a.min_sessions]
    chores = sorted((c for c in recurring if chore(c)), key=lambda c: -len(c["ses"]))
    other = sorted((c for c in recurring if not chore(c) and not signatures(c["rep"])),
                   key=lambda c: (-len(c["ses"]), -len(c["mh"]), -c["rs"]))
    durable = sorted((c for c in clusters_kept if len(c["ses"]) < a.min_sessions and c["durable"]),
                     key=lambda c: c["last"], reverse=True)
    one_offs = sorted((clusters[i] for i in touched
                       if len(clusters[i]["ses"]) < a.min_sessions and not clusters[i]["durable"]
                       and not chore(clusters[i])
                       and not any(k in promoted for k, _ in signatures(clusters[i]["rep"]))),
                      key=lambda c: (-c["rs"], len(c["rep"])))

    used, sections = 0, []
    for title, items, fmt in (
            (f"Habits: same constraint in {a.min_sessions}+ sessions, across different requests. "
             "Promote as rules", habit_list, hline),
            ("Repeated follow-ups: you asked for this after the agent said done. "
             "Promote as 'do it before reporting done'", follow_list, hline),
            (f"Other repeats ({a.min_sessions}+ sessions, no constraint found): promote only if it says "
             "HOW you want things done; most are task-specific", other[:10], line),
            ("Stated as a standing rule, 1 session so far: add as (provisional)", durable, line),
            ("One-offs (1 session): do NOT add; only bump a matching existing rule", one_offs, line)):
        out = []
        for c in items:
            ln = fmt(c)
            if used + len(ln) > a.budget:
                break
            out.append(ln)
            used += len(ln)
        sections.append((title, out))

    with open(a.out, "w", encoding="utf-8") as f:
        f.write(f"# MaximAIze digest ({time.strftime('%Y-%m-%d')})\n\n")
        f.write(f"Files scanned (new/changed): {files}. Sessions: {len(run_sessions)}. "
                f"User messages: {sum(per_src.values())} ({dict(per_src)}). Interrupts: {interrupts}.\n")
        f.write("Counts are distinct sessions over all runs; copies in resumed sessions are ignored. "
                f"STALE = not seen in {a.stale_days} days: demote or drop.\n")
        if chores:
            f.write(f"Skipped {plural(len(chores), 'repeated chore')} (plain requests, not rules), e.g. "
                    + ", ".join(f'"{c["rep"][:40]}"' for c in chores[:4]) + ".\n")
        if files_seen:
            f.write("Top file types touched: " + ", ".join(f"{e}×{n}" for e, n in files_seen.most_common(10)) + "\n")
        for title, out in sections:
            if out:
                f.write(f"\n## {title}\n" + "\n".join(out) + "\n")
        if not any(out for _, out in sections):
            f.write("\nNo high-signal messages. Keep the existing profile.\n")

    save()
    print(f"digest: {a.out} ({used} chars; {len(habit_list)} habits, {len(follow_list)} follow-ups, "
          f"{len(chores)} chores skipped, {len(other)} other repeats, {len(durable)} provisional, "
          f"{len(one_offs)} new one-offs; {len(run_sessions)} sessions in {files} files)")


if __name__ == "__main__":
    sys.exit(main())
