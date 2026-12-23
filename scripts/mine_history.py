#!/usr/bin/env python3
"""MaximAIze history miner.

Reads past AI-agent sessions (Claude Code, Codex, any role/content JSONL or JSON
export), keeps only what the *person* typed, scores each message for
preference signal (corrections, "always/never", style asks), and writes a
small digest the agent turns into a preference profile.

Token-saving design:
  * Incremental: each history file is parsed once, by a few processes in parallel, and
    the little that matters is cached (secrets redacted) in cache.json for every command.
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
  python3 mine_history.py --refresh --here --write  # everything the weekly refresh needs, in one run
  python3 mine_history.py                 # scan default locations
  python3 mine_history.py --path ~/exports/chatgpt.json --budget 8000
  python3 mine_history.py --full          # ignore state, rescan everything
  python3 mine_history.py --stats         # are your rules working? with vs without, before vs after
  python3 mine_history.py --rules         # short rule check, for the skill's weekly refresh
  python3 mine_history.py --sync [--write] [--here]  # rules you repeat -> CLAUDE.md / AGENTS.md / GEMINI.md
Output: ~/.maximaize/digest.md (override with --out). --stats/--rules/--sync print only;
--sync --write edits just the marked MaximAIze block in each instruction file.
"""
import argparse, glob, hashlib, json, os, re, sys, time
from concurrent.futures import ProcessPoolExecutor
from collections import Counter, defaultdict

HOME = os.path.expanduser("~")
STORE_VERSION = 3
CACHE_VERSION = 1  # bump when read_events or the patterns it uses change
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
# Messages in the user's slot that no person typed: app events, scheduled prompts,
# instruction files, summaries of earlier context, briefs written by another session.
NOISE = re.compile(
    r"^\s*(<command-|<local-command|<system-reminder|<user-prompt|<[a-z][a-z0-9-]*-command>|caveat:|\[request interrupted"
    r"|<(?:task-notification|scheduled-task|[a-z-]+-event|environment_context|user_instructions|turn_aborted"
    r"|permissions instructions|skill)\b"
    r"|# agents\.md instructions for|this session is being continued from a previous conversation"
    r"|(?:background|task) \(from the session that started this)", re.I)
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
        if o.get("isMeta") or o.get("isSidechain") or o.get("isCompactSummary"):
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
                    # Tool output is most of the bytes and never something you typed.
                    if '"type":"tool_result"' in line and '"type":"text"' not in line:
                        continue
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
# "check if cohere has that" and "check #175" ask for something new, not for proof of the last answer.
VERIFY = re.compile(r"\b(test(?:s|ing|ed)?|check(?!\s+(?:#|(?:out|if|whether|for|what|which|when|how|why)\b))"
                    r"|verify|review|lint|does it work)\b", re.I)
_VERIFY = {"tests": "test", "testing": "test", "tested": "test", "does it work": "test", "check": "verify"}
# You (or someone else) doing the check yourself is not asking the agent to do it.
SELF = re.compile(r"\b(i'?ll|i will|myself|i have|i've|already|i did|i ran|he|she|they|"
                  r"(?:testing|checking|trying|reviewing|verifying)(?: it)? now)\b", re.I)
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


def excerpt(t, m, width=90):
    """The part of a message around a match, so a long message still shows why it counted."""
    if len(t) <= width:
        return t.strip()
    a = max(0, min(m.start() - (width - (m.end() - m.start())) // 2, len(t) - width))
    b = min(len(t), a + width)
    if a:
        a = t.find(" ", a, m.start() + 1) + 1 or a
    if b < len(t):
        b = max(t.rfind(" ", m.end(), b), m.end())
    return ("..." if a else "") + t[a:b].strip() + ("..." if b < len(t) else "")


def signatures(t):
    """(key, label, excerpt) for the durable constraints stated in one message.

    Questions ("won't that push to prod?") are skipped: they ask, they don't direct.
    """
    t = "".join(" " if x.rstrip().endswith("?") else x for x in re.findall(r"[^.!?\n]*[.!?\n]|[^.!?\n]+", t))
    out = []

    def hit(m, key, label):
        out.append((key, label, excerpt(t, m)))

    for m in TARGET.finditer(t):
        b = m.group(1).lower()
        b = _BR.get(b, b)
        hit(m, f"target:{b}", f"work targets {b}")
    m = NEW_BRANCH.search(t)
    if m:
        hit(m, "newbranch", "do changes on a new branch")
    for rx, kind, verb in ((AVOID, "avoid", "don't"), (ALWAYS, "always", "always")):
        for m in rx.finditer(t):
            w = words(m.group(1))[:3]
            if w and len(w[0]) > 2 and w[0] not in _NOT_A_RULE:
                hit(m, f"{kind}:{' '.join(w)}", f"{verb} {' '.join(w)}")
    for m in TOO.finditer(t):
        v = (m.group(1) or m.group(2)).lower()
        v = _TOO.get(v, v)
        hit(m, f"too:{v}", f"too {v} (complaint)" if v != "over-engineered" else "don't over-engineer")
    for m in MANNER.finditer(t):
        v = m.group(1).lower()
        v = _MANNER.get(v, v)
        hit(m, f"manner:{v}", f"be {v}")
    for m in PREFER.finditer(t):
        x, y = m.group(1).lower(), m.group(2).lower()
        if x not in STOP and y not in STOP:
            hit(m, f"prefer:{x}>{y}", f"use {x}, not {y}")
    seen, uniq = set(), []
    for h in out:
        if h[0] not in seen:
            seen.add(h[0])
            uniq.append(h)
    return uniq


def followup(t, prev):
    """You asked for a check right after the agent finished: it should have done it unasked.

    prev: None before the agent's first reply, else whether its last reply ended in a question.
    """
    if prev is None or len(t) > 120 or SELF.search(t):
        return None
    # "yes, test it" answers the agent's own offer: the agent was already on it.
    if APPROVAL.match(t) and prev:
        return None
    m = VERIFY.search(t)
    if not m or m.start() > 40:
        return None
    v = m.group(1).lower()
    v = _VERIFY.get(v, v)
    return (f"followup:{v}", f"{v} before saying done (you kept asking)", excerpt(t, m))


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


# --- stats: did MaximAIze reduce corrections? -----------------------------------
# Pushback is narrower than CORRECTION on purpose: only a reaction to the agent's
# last reply that says it got something wrong. The same rule is used on both sides
# of every comparison, so any noise left in it mostly cancels out.
PUSHBACK = re.compile(
    # A bare "no X" is often a spec ("no emails on the site"): count "no" only as a reply.
    r"^\s*(?:nope|nah)\b(?!\W*thanks)|^\s*no\s*[,.!:;-]+(?!\s*thanks)"
    r"|^\s*no\s+(?:i|it|its|it'?s|that|that'?s|this|we|you|not|wait|stop|lets|let'?s|don'?t|dont|remove|revert|undo)\b"
    r"|\b(?:wrong|not what i|i said|i meant|i asked (?:for|you)|that'?s not|didn'?t ask|why did you"
    r"|you (?:forgot|missed|broke|ignored|didn'?t)|undo|revert|still (?:not|broken|fail\w*|doesn'?t|isn'?t|wrong)"
    r"|(?:doesn'?t|does not|didn'?t|isn'?t) work\w*|not working|too (?:verbose|wordy|long|complex))\b", re.I)
INSTALLED = os.path.join(DATA, "installed")
# A session used MaximAIze if the agent read the profile (step 0 of the skill, in
# any tool) or the skill was invoked. Writing or editing the file doesn't count.
USED_TEXT = re.compile(r"(?:^|\s)/maximai?ze\b|^\s*maximai?ze\s*[:,-]", re.I)
PROFILE_PATH = re.compile(r"\.maximaize[\\/]+profile\.md", re.I)
FILE_READERS = {"read", "view", "read_file", "readfile"}
SHELLS = {"bash", "powershell", "shell", "exec_command", "local_shell", "local_shell_call", "run_command"}
# A shell command that prints the profile, not one that merely mentions its path.
SHELL_READ = re.compile(r"(?:^|[\s;&|(\"'\[,])(?:cat|type|get-content|gc|head|tail|less|more|bat|sed\s+-n\s+\S+)\s+"
                        r"[^|;&\n<>]{0,120}\.maximaize[\\/]+profile\.md", re.I)
# Words that mean the same thing when matching a correction to a profile rule.
_CANON = {"verbose": "brief", "wordy": "brief", "concise": "brief", "short": "brief", "long": "brief",
          "explanation": "explain", "explaining": "explain", "committing": "commit", "committed": "commit",
          "pushing": "push", "pushed": "push", "testing": "test", "tested": "test", "asking": "ask",
          "asked": "ask", "develop": "dev", "development": "dev", "master": "main", "pr": "pr", "prs": "pr"}
_RULE_FILLER = {"never", "always", "without", "before", "reporting", "saying", "done", "don", "dont",
                "avoid", "complaint", "kept", "be", "e.g"}
REPORT = re.compile(r"\b(?:i|we)(?:\s+have|'ve)?\s+(?:just\s+|already\s+)?[a-z]+ed\b|^\W*\w+,?\s+testing\b", re.I)
SKIP_SECTIONS = re.compile(r"stack|tools|assumption", re.I)


def used_maximaize(o):
    """True if this record is the agent reading the profile or running the skill."""
    if not isinstance(o, dict):
        return False
    calls = []
    m = o.get("message")
    if o.get("type") == "assistant" and isinstance(m, dict) and isinstance(m.get("content"), list):
        calls = [(b.get("name"), b.get("input")) for b in m["content"]
                 if isinstance(b, dict) and b.get("type") == "tool_use"]
    p = o.get("payload")
    if isinstance(p, dict) and p.get("type") in ("function_call", "local_shell_call", "custom_tool_call"):
        calls.append((p.get("name") or p.get("type"), p.get("arguments") or p.get("action") or p.get("input")))
    for name, inp in calls:
        name = str(name or "").lower()
        blob = inp if isinstance(inp, str) else json.dumps(inp or {})
        if name == "skill" and "maximaize" in blob.lower():
            return True
        name = name.split("__")[-1]
        if name in FILE_READERS and PROFILE_PATH.search(blob):
            return True
        if name in SHELLS and len(blob) < 400 and "<<" not in blob and SHELL_READ.search(blob):
            return True
    return False


def canon_tokens(t):
    return {_CANON.get(w, w) for w in tokens(t)} - _RULE_FILLER


def read_events(path):
    """The little that matters in one history file, small enough to cache:

    {"cwd": {session: folder}, "ext": {file extension: times touched}, "ev": [event, ...]} with events
      ["u", session, day, stamp, text]  something you typed (secrets and pastes already removed)
      ["i", session, day]               you interrupted the agent
      ["a", session, day, asked, n]     n agent replies in a row; asked = the last one ends in "?"
      ["x", session, day]               the agent read the profile or ran the skill
    day is None when the record has no date.
    """
    cwd, ext, ev, sid, typed = {}, Counter(), [], None, False
    for o in read_records(path):
        p = o.get("payload") if isinstance(o, dict) else None
        p = p if isinstance(p, dict) else {}
        # Codex names the session once, in the first record; the rest of the file belongs to it.
        if o.__class__ is dict and o.get("type") == "session_meta" and sid is None and isinstance(p.get("id"), str):
            sid = p["id"]
        sk = session_key(o, path)
        if sid and (sk == path or o.get("type") == "session_meta"):
            sk = sid
        if sk not in cwd and isinstance(o, dict) and (o.get("cwd") or p.get("cwd")):
            cwd[sk] = o.get("cwd") or p.get("cwd")
        for fp in tool_files(o):
            e = os.path.splitext(fp)[1].lower()
            if e:
                ext[e] += 1
        day = date_of(o, None)
        if used_maximaize(o):
            ev.append(["x", sk, day])
        reply = assistant_text(o)
        if reply:
            asked = reply.rstrip().endswith("?")
            if ev and ev[-1][0] == "a" and ev[-1][1] == sk:
                ev[-1][3], ev[-1][4] = asked, ev[-1][4] + 1
            else:
                ev.append(["a", sk, day, asked, 1])
            continue
        live = p.get("type") == "user_message"
        typed = typed or live
        for t, _ in user_msgs_from_obj(o):
            if not t or not t.strip():
                continue
            if INTERRUPT.search(t):
                ev.append(["i", sk, day])
            elif not NOISE.search(t):
                t = re.sub(r"```.*?```", "[code]", SECRET.sub("[redacted]", PASTE.sub(" [paste] ", t)), flags=re.S)
                ev.append(["u", sk, day, msg_time(o), t[:4000]] + (["log"] if p and not live else []))
    # Codex logs each message twice, as typed and as sent to the model (with wrappers): keep the typed one.
    ev = [e[:5] for e in ev if not (typed and len(e) > 5)]
    return {"cwd": cwd, "ext": dict(ext), "ev": ev}


def write_json(path, data):
    """Write through a temp file, so an interrupted run can't leave half a file."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def parse_files(paths, size):
    """read_events for each path; several processes when there is a lot to read."""
    workers = min(4, (os.cpu_count() or 2) // 2)
    paths = sorted(paths, key=lambda p: -size[p])  # big files first, so no worker is left with one at the end
    if workers > 1 and sum(size[p] for p in paths) > 50e6:
        try:
            with ProcessPoolExecutor(workers) as ex:
                return dict(zip(paths, ex.map(read_events, paths)))
        except (OSError, ImportError, RuntimeError):
            pass  # no process pool here (some sandboxes): read one by one
    return {p: read_events(p) for p in paths}


_LOADED = {}


def load(sources, project=None):
    """[(source, path, mtime, read_events result)] for every history file, from the cache where unchanged."""
    memo = json.dumps([sources, project], sort_keys=True)
    if memo in _LOADED:
        return _LOADED[memo]
    cache_path = os.path.join(DATA, "cache.json")
    cache = read_json(cache_path)
    known = cache.get("files", {}) if cache.get("v") == CACHE_VERSION else {}
    found, mt, size = [], {}, {}
    for src, globs in sources.items():
        for path in dict.fromkeys(p for g in globs for p in glob.glob(g, recursive=True)):
            if path in mt or (project and project not in path):
                continue
            try:
                st = os.stat(path)
            except OSError:
                continue
            mt[path], size[path] = st.st_mtime, st.st_size
            found.append((src, path))
    todo = [p for p in mt if p not in known or known[p][:2] != [mt[p], size[p]]]
    for p, data in parse_files(todo, size).items():
        known[p] = [mt[p], size[p], data]
    gone = [p for p in known if p not in mt and not os.path.exists(p)]
    for p in gone:  # you deleted that history: don't keep a copy
        del known[p]
    if todo or gone:
        try:
            write_json(cache_path, {"v": CACHE_VERSION, "files": known})
        except OSError:
            pass  # read-only home: just slower next time
    out = [(src, p, mt[p], known[p][2]) for src, p in found]
    # Codex also lists every prompt in history.jsonl: skip those whose full session is here.
    full = {e[1] for src, p, _, d in out if src == "codex" and os.path.basename(p) != "history.jsonl" for e in d["ev"]}
    out = [(src, p, m, dict(d, ev=[e for e in d["ev"] if e[1] not in full])
            if src == "codex" and os.path.basename(p) == "history.jsonl" else d) for src, p, m, d in out]
    _LOADED[memo] = out
    return out


def session_stats(sources, project):
    """Per-session rows, every message that states a constraint, and project key -> display path."""
    rows, seen, said, cwds, paths = {}, set(), [], {}, {}
    for src, path, mt, data in load(sources, project):
        fallback_day = time.strftime("%Y-%m-%d", time.localtime(mt))
        for k, cwd in data["cwd"].items():
            cwds.setdefault(src + "|" + k, project_of(cwd))
        asked = {}  # session -> did the agent's latest reply end in a question?
        for e in data["ev"]:
            what, sk, day = e[0], src + "|" + e[1], e[2] or fallback_day
            r = rows.setdefault(sk, new_row(day))
            if what == "x":
                r["used"] = True
                continue
            if what == "a":
                asked[sk] = e[3]
                r["replies"] += e[4]
                continue
            r["day"] = min(r["day"], day)
            if what == "i":
                r["interrupts"] += 1
                continue
            stamp, t = e[3], e[4]
            if USED_TEXT.search(t):
                r["used"] = True
            t = clean(t, 2000)
            if not t:
                continue
            # A resumed session copies earlier messages, timestamps and all.
            mid = hashlib.md5((stamp + "|" + t.lower()).encode()).hexdigest() if stamp else None
            if mid and mid in seen:
                continue
            if mid:
                seen.add(mid)
            r["msgs"] += 1
            prev = asked.get(sk)
            # "Yes, revert it" accepts the agent's offer; it doesn't correct it.
            pushed = (prev is not None and len(t) <= 400 and PUSHBACK.search(t) and not APPROVAL.match(t))
            if pushed:
                r["pushback"] += 1
            fu = followup(t, prev)
            if fu:
                r["followups"] += 1
            if len(t) <= 400:
                keys = [k for k, _, _ in signatures(t)] + ([fu[0]] if fu else [])
                # "I merged it into dev" / "how's the test going?" report or ask;
                # they don't tell the agent where to work or what to check.
                if REPORT.search(t) or "?" in t:
                    keys = [k for k in keys if not k.startswith(("target:", "followup:"))]
                if keys or pushed:
                    said.append({"sk": sk, "day": day, "t": t, "keys": keys, "pushed": bool(pushed),
                                 "tok": canon_tokens(t)})
    # Only sessions where the agent answered at least once can show a correction.
    keep = {k for k, r in rows.items() if r["msgs"] and r["replies"]}
    for k in keep:
        pr = cwds.get(k)
        rows[k]["proj"] = pr[0] if pr else None
        rows[k]["src"] = k.split("|", 1)[0]
        if pr:
            paths.setdefault(pr[0], pr[1])
    said = [m for m in said if m["sk"] in keep]
    for m in said:
        m["proj"] = rows[m["sk"]]["proj"]
    return [rows[k] for k in keep], said, paths


def new_row(day):
    return {"day": day, "msgs": 0, "pushback": 0, "followups": 0, "interrupts": 0, "replies": 0, "used": False}


def summarize(rows):
    n = len(rows)
    if not n:
        return {"sessions": 0}
    avg = lambda k: sum(r[k] for r in rows) / n
    clean_runs = sum(1 for r in rows if not (r["pushback"] or r["followups"] or r["interrupts"]))
    return {"sessions": n, "pushback": avg("pushback"), "followups": avg("followups"),
            "interrupts": avg("interrupts"), "msgs": avg("msgs"), "one_shot": 100 * clean_runs / n}


def install_date():
    try:
        d = open(INSTALLED, encoding="utf-8").read().strip()
        return d if DATE.match(d) else None
    except OSError:
        return None


def profile_rules(paths):
    """(rule text, since date or None, file, reworded?) for each correctable rule in the profile files."""
    out = []
    for path in paths:
        try:
            with open(os.path.expanduser(path), encoding="utf-8") as f:
                lines = f.read().splitlines()
        except OSError:
            continue
        section = ""
        for ln in lines:
            if ln.startswith("#"):
                section = ln
                continue
            m = re.match(r"^\s*[-*]\s+(.*)$", ln)
            if not m or SKIP_SECTIONS.search(section) or m.group(1).lower().startswith("e.g."):
                continue
            text, since, reworded = m.group(1).strip(), None, False
            while True:  # peel "(sessions 3, last 2026-11, since 2026-11-02)" style tags off the end
                tag = re.search(r"\s*\(([^()]*)\)\s*$", text)
                if not tag:
                    break
                s = re.search(r"\bsince (\d{4}-\d{2}-\d{2})", tag.group(1))
                since = since or (s.group(1) if s else None)
                reworded = reworded or bool(re.search(r"\breworded\b", tag.group(1)))
                text = text[:tag.start()].rstrip()
            if text:
                out.append((text, since, path, reworded))
    return out


def restates(msg, rt):
    """Does this message ask for the same thing as the rule (rule tokens rt)?"""
    if not rt:
        return False
    for k in msg["keys"]:
        kw = canon_tokens(k.split(":", 1)[-1].replace(">", " "))
        if kw and kw <= rt:
            return True
    # Without a stated constraint, only a short complaint about the agent's work counts.
    if not msg["pushed"] or len(msg["t"]) > 200:
        return False
    inter = len(msg["tok"] & rt)
    return inter >= 2 and inter >= 0.6 * len(rt) or (len(rt) == 1 and inter == 1)


def rule_report(rules, rows, said, fallback):
    days = sorted(r["day"] for r in rows)
    out = []
    for text, since, path, reworded in rules:
        since = since or fallback
        rt = canon_tokens(text)
        hits = [m for m in said if restates(m, rt)]
        item = {"rule": text, "since": since, "file": path, "reworded": reworded}
        if since:
            nb = sum(1 for d in days if d < since)
            na = len(days) - nb
            hb = [m for m in hits if m["day"] < since]
            ha = [m for m in hits if m["day"] >= since]
            rb, ra = (100 * len(hb) / nb if nb else 0), (100 * len(ha) / na if na else 0)
            if na < 10:
                verdict = "too early"
            elif not ha:
                verdict = "working" if hb else "never needed"
            elif rb and ra <= rb / 2:
                verdict = "improving"
            elif len(ha) <= 2:
                verdict = "rarely said"
            else:
                verdict = "still corrected"
            item.update(before=len(hb), after=len(ha), before_rate=rb, after_rate=ra, verdict=verdict,
                        example=(max(ha, key=lambda m: m["day"])["t"][:80] if ha else None))
        else:
            item.update(total=len(hits), verdict="no start date")
        out.append(item)
    return out


def compare(out, title, left, right, lname, rname, note=""):
    metrics = (("pushback", "Corrections per session", "{:.2f}", True),
               ("followups", "Checks you asked for after 'done'", "{:.2f}", True),
               ("interrupts", "Interrupts per session", "{:.2f}", True),
               ("msgs", "Your messages per session", "{:.1f}", True),
               ("one_shot", "Sessions with no correction or re-ask", "{:.0f}%", False))
    out += ["", f"## {title}", ""] + ([note, ""] if note else []) + [
        f"| | {lname} | {rname} | Change |", "|---|---|---|---|",
        f"| Sessions | {left['sessions']} | {right['sessions']} | |"]
    for k, label, fmt, lower_better in metrics:
        b, x = left[k], right[k]
        ch = f"{x - b:+.0f} pts" if k == "one_shot" else (f"{100 * (x - b) / b:+.0f}%" if b else "n/a")
        good = (x < b) == lower_better and x != b
        out.append(f"| {label} | {fmt.format(b)} | {fmt.format(x)} | {ch}{' (better)' if good else ''} |")
    if min(left["sessions"], right["sessions"]) < 10:
        out += ["", "Fewer than 10 sessions on one side: treat the change as noise for now."]


def print_rule_check(rules, profiles):
    """Short, agent-facing rule check: one line per rule worth acting on."""
    if not rules:
        print("rule-check: no rules in " + ", ".join(profiles))
        return
    act = ("still corrected", "improving", "working")
    print("rule-check: times you said each rule again, per 100 sessions, before -> after its `since` date")
    for r in sorted(rules, key=lambda r: act.index(r["verdict"]) if r["verdict"] in act else 9):
        if r["verdict"] not in act:
            continue
        ln = (f"- {r['verdict'].upper()}{' (already reworded)' if r['reworded'] else ''} | {r['rule']} | {r['before_rate']:.0f} -> {r['after_rate']:.0f}"
              f" ({r['after']} times since {r['since']})")
        if r["verdict"] == "still corrected" and r.get("example"):
            ln += f' | latest: "{r["example"]}"'
        print(ln)
    rest = Counter(r["verdict"] for r in rules if r["verdict"] not in act)
    if rest:
        print("- not enough data: " + ", ".join(f"{n} {v}" for v, n in sorted(rest.items()))
              + " (leave these rules as they are)")


def profile_files(a):
    return a.profile or [os.path.join(DATA, "profile.md"), os.path.join(".maximaize", "profile.md")]


def run_stats(a, sources):
    since = a.since or install_date()
    try:
        if since:
            time.strptime(since, "%Y-%m-%d")
    except ValueError:
        sys.exit(f"--since must be a real date as YYYY-MM-DD, got {since!r}")
    rows, said, _ = session_stats(sources, a.project)
    profiles = profile_files(a)
    rules = rule_report(profile_rules(profiles), rows, said, since)
    if a.rules:
        return print_rule_check(rules, profiles)

    used_days = sorted(r["day"] for r in rows if r["used"])
    window = (used_days[0], used_days[-1]) if used_days else None
    used = summarize([r for r in rows if r["used"]])
    unused = summarize([r for r in rows if not r["used"] and window and window[0] <= r["day"] <= window[1]])
    months = defaultdict(list)
    for r in rows:
        months[r["day"][:7]].append(r)
    by_month = {m: summarize(rs) for m, rs in sorted(months.items())}
    before = summarize([r for r in rows if since and r["day"] < since])
    after = summarize([r for r in rows if since and r["day"] >= since])
    if a.json:
        print(json.dumps({"since": since, "rules": rules, "window": window, "used": used, "not_used": unused,
                          "before": before, "after": after, "by_month": by_month}, indent=1))
        return
    if not rows:
        print("No sessions with an agent reply found" + (f" for project '{a.project}'" if a.project else "")
              + ". Add other tools' history with --path.")
        return

    out = ["# MaximAIze stats", "",
           f"{len(rows)} sessions with at least one agent reply"
           + (f", project filter '{a.project}'" if a.project else "") + "."]

    out += ["", "## Your rules: do you still have to say them?", ""]
    if not rules:
        out.append("No profile rules found (" + ", ".join(profiles) + "). Build a profile first.")
    else:
        out += ["Times you said the rule again, per 100 sessions, before and after it went into your profile.",
                "", "| Rule | Since | Before | After | Verdict |", "|---|---|---|---|---|"]
        order = {"still corrected": 0, "improving": 1, "working": 2, "rarely said": 3, "too early": 4,
                 "never needed": 5, "no start date": 6}
        for r in sorted(rules, key=lambda r: order[r["verdict"]]):
            name = r["rule"] if len(r["rule"]) <= 60 else r["rule"][:57] + "..."
            if "before" in r:
                out.append(f"| {name} | {r['since']} | {r['before_rate']:.0f} ({r['before']}) | "
                           f"{r['after_rate']:.0f} ({r['after']}) | {r['verdict']} |")
            else:
                out.append(f"| {name} | - | {r['total']} total | - | {r['verdict']} |")
        stuck = [r for r in rules if r["verdict"] == "still corrected" and r.get("example")]
        if stuck:
            out += ["", "Still corrected, latest example:"]
            out += [f"- {r['rule'][:60]}: \"{r['example']}\"" for r in stuck[:5]]
            out += ["Reword these rules so they are more specific, or check the agent actually loads the profile."]
        if any(r["verdict"] == "no start date" for r in rules):
            out += ["", "Rules with no `since YYYY-MM-DD` tag use --since or your first miner run; "
                    "neither is set, so only totals are shown."]

    if window and unused["sessions"]:
        compare(out, "With vs without MaximAIze, same period", unused, used, "Without", "With",
                f"Sessions between {window[0]} and {window[1]}, so the work you were doing is similar on both sides.")
    elif window:
        out += ["", "## With vs without MaximAIze", "",
                f"Every session from {window[0]} on used MaximAIze (it may be always on through AGENTS.md), "
                "so there is nothing to compare it with. Use the before/after table."]
    else:
        out += ["", "## With vs without MaximAIze", "",
                "No session read ~/.maximaize/profile.md or invoked the skill yet."]

    if since and before["sessions"] and after["sessions"]:
        compare(out, f"Before vs after {since}", before, after, "Before", "After",
                "Your task mix changes over time too: the comparison above is fairer when it exists.")
    elif since:
        out += ["", f"No sessions on one side of {since} yet: nothing to compare before and after."]
    else:
        out += ["", "No install date: pass --since YYYY-MM-DD for a before/after comparison."]

    out += ["", "## By month", "",
            "| Month | Sessions | Used MaximAIze | Corrections | Checks after done | Interrupts | Clean sessions |",
            "|---|---|---|---|---|---|---|"]
    for m, s in by_month.items():
        mark = " (start)" if since and m == since[:7] else ""
        n_used = sum(1 for r in months[m] if r["used"])
        out.append(f"| {m}{mark} | {s['sessions']} | {n_used} | {s['pushback']:.2f} | {s['followups']:.2f} | "
                   f"{s['interrupts']:.2f} | {s['one_shot']:.0f}% |")
    out += ["", "Corrections = replies to the agent that say it got something wrong (\"no\", \"that's not",
            "what I asked\", \"still broken\"). Matching a message to a rule is by shared words, so expect",
            "some misses. Everything is read from your own history, on this machine only."]
    print("\n".join(out))


# --- sync: put the rules you keep repeating where your agent reads them -------
_TOO_RULE = {"verbose": "Keep answers short; skip long explanations.",
             "complex": "Prefer the simplest solution that works.",
             "fancy": "Keep it plain; no fancy extras.",
             "over-engineered": "Don't over-engineer: make the smallest change that does the job."}
_MANNER_RULE = {"brief": "Be brief.", "thorough": "Be thorough: check edge cases before saying it's done.",
                "detailed": "Explain in detail.", "polished": "Polish the result before handing it over.",
                "minimal": "Keep changes minimal.", "step by step": "Work step by step."}
_CHECK_RULE = {"test": "Run the tests (or try it yourself) before saying you're done.",
               "verify": "Check your own work before saying you're done.",
               "review": "Review your own changes before saying you're done.",
               "lint": "Run the linter before saying you're done."}


def rule_sentence(key, examples):
    """A plain-English instruction for one habit, or None if it can't be worded well."""
    kind, _, val = key.partition(":")
    if kind == "target":
        return f"Open PRs and push work against `{val}` unless I say otherwise."
    if kind == "newbranch":
        return "Make changes on a new branch, not the current one."
    if kind == "too":
        return _TOO_RULE.get(val)
    if kind == "manner":
        return _MANNER_RULE.get(val, f"Be {val}.")
    if kind == "prefer":
        x, _, y = val.partition(">")
        return f"Use {x}, not {y}."
    if kind == "followup":
        return _CHECK_RULE.get(val)
    if kind in ("avoid", "always"):
        # Use your own words: the shortest example that states it.
        rx = AVOID if kind == "avoid" else ALWAYS
        for ex in sorted(examples, key=len):
            for m in rx.finditer(ex):
                if " ".join(words(m.group(1))[:3]) == val:
                    phrase = re.sub(r"\s+", " ", m.group(0)).strip(" ,.-")
                    return phrase[0].upper() + phrase[1:] + "."
    return None


def project_of(cwd):
    """(key, display path) of the project a session ran in, or None for scratch/home folders."""
    if not isinstance(cwd, str) or not cwd.strip():
        return None
    p = cwd.strip().replace("\\", "/").rstrip("/")
    # A worktree belongs to the repo it was made from.
    p = re.sub(r"/\.(?:claude/worktrees|worktrees|git/worktrees)/[^/]+(?:/.*)?$", "", p, flags=re.I)
    home = HOME.replace("\\", "/").rstrip("/")
    if p.lower() in (home.lower(), "") or re.search(r"/(?:appdata|\.cache|tmp|temp)/|/scratch-workspaces?/", p + "/", re.I):
        return None
    return (p.lower() if os.name == "nt" else p), p


def _bucket():
    return {"ses": set(), "n": 0, "vx": set(), "ex": [], "last": "", "kinds": Counter()}


def _fill(b, m):
    b["ses"].add(m["sk"])
    b["n"] += 1
    b["vx"].add(" ".join(sorted(m["tok"])))
    b["last"] = max(b["last"], m["day"])
    b["kinds"].update(x.split(":", 1)[1] for x in m["keys"] if x.startswith("followup:"))
    if m["t"] not in b["ex"] and len(b["ex"]) < 20:
        b["ex"].append(m["t"])


def _habit(key, b):
    """The report entry for one habit, or None if it can't be worded as a rule."""
    if key == "followup:":
        verbs = {"test": "test it", "verify": "check it", "review": "review your changes", "lint": "lint it"}
        done = [verbs[v] for v, _ in b["kinds"].most_common() if v in verbs]
        rule = ("Before saying you're done: " + ", ".join(done[:-1])
                + (" and " if len(done) > 1 else "") + done[-1] + ".") if done else None
    else:
        rule = rule_sentence(key, b["ex"])
    if not rule:
        return None
    return {"key": key, "rule": rule, "n": b["n"], "ses": b["ses"], "ex": b["ex"], "last": b["last"]}


def collect_habits(said, min_sessions=2, home_share=0.75):
    """Habits grouped by where they apply: {None: everywhere, project key: that project only}.

    A habit goes to one project when at least `home_share` of its sessions ran there;
    otherwise it applies everywhere. A branch to target is always per project.
    """
    agg = {}
    for m in said:
        # The checks you ask for after "done" (test it, check it, review it) are one habit.
        for k in dict.fromkeys("followup:" if k.startswith("followup:") else k for k in m["keys"]):
            a = agg.setdefault(k, {"all": _bucket(), "p": defaultdict(_bucket)})
            _fill(a["all"], m)
            _fill(a["p"][m["proj"]], m)
    groups = defaultdict(list)
    for k, a in agg.items():
        if k.startswith("target:"):
            for proj, b in a["p"].items():
                if proj and len(b["ses"]) >= min_sessions and len(b["vx"]) >= 2:
                    h = _habit(k, b)
                    if h:
                        groups[proj].append(h)
            continue
        b = a["all"]
        # Free-form "don't X" / "always X" phrases are noisier than the fixed shapes: ask for one more session.
        need = min_sessions + (1 if k.startswith(("avoid:", "always:")) else 0)
        if len(b["ses"]) < need or len(b["vx"]) < 2:
            continue
        h = _habit(k, b)
        if not h:
            continue
        top, tb = max(a["p"].items(), key=lambda kv: len(kv[1]["ses"]))
        home = top if top and len(tb["ses"]) >= home_share * len(b["ses"]) else None
        groups[home].append(h)
    for proj, hs in groups.items():
        hs.sort(key=lambda h: (-len(h["ses"]), -h["n"]))
        # Only one branch can be a project's default: keep the one you named most.
        targets = [h for h in hs if h["key"].startswith("target:")]
        if len(targets) > 1:
            others = ", ".join(f"`{h['key'][7:]}` {h['n']} times" for h in targets[1:3])
            targets[0]["note"] = f"here you also named {others}: edit the rule if those have their own cases"
        # Two habits that word out the same ("Be brief." from two keys) are one habit.
        seen, uniq = set(), []
        for h in hs:
            if (h["key"].startswith("target:") and h is not targets[0]) or h["rule"].lower() in seen:
                continue
            seen.add(h["rule"].lower())
            uniq.append(h)
        groups[proj] = uniq
    return groups


SYNC_START = "<!-- maximaize:start -->"
SYNC_END = "<!-- maximaize:end -->"
SYNC_HEAD = "## How I like to work (kept up to date by MaximAIze; delete a line to drop that rule for good)"
SYNC_BLOCK = re.compile(re.escape(SYNC_START) + r".*?" + re.escape(SYNC_END) + r"(?:\r?\n)?", re.S)
SYNC_STATE = os.path.join(DATA, "sync.json")
TOOL_FILE = {"claude-code": "CLAUDE.md", "codex": "AGENTS.md", "gemini": "GEMINI.md"}
GLOBAL_FILE = {"claude-code": os.path.join(HOME, ".claude", "CLAUDE.md"),
               "codex": os.path.join(HOME, ".codex", "AGENTS.md"),
               "gemini": os.path.join(HOME, ".gemini", "GEMINI.md")}


def sync_targets(rows, paths, groups, here):
    """[(file, group label, rules)]: global rules to each installed tool's global file,
    project rules to the instruction file of each tool you used in that project."""
    out = []
    if groups.get(None):
        for tool, f in GLOBAL_FILE.items():
            if os.path.isdir(os.path.dirname(f)):
                out.append((f, "everywhere", groups[None][:8]))
    tools = defaultdict(set)
    for r in rows:
        if r["proj"]:
            tools[r["proj"]].add(r["src"])
    for proj, hs in groups.items():
        if not proj or (here is not None and proj != here):
            continue
        root = paths[proj]
        if not os.path.isdir(root):
            continue  # moved or deleted since
        root = git_root(root) or root  # agents read instruction files from the repo root down
        names = []
        for t in sorted(tools[proj]):
            n = TOOL_FILE.get(t, "AGENTS.md")
            # A CLAUDE.md that only imports AGENTS.md: write the rules where they really live.
            cf, af = os.path.join(root, "CLAUDE.md"), os.path.join(root, "AGENTS.md")
            if n == "CLAUDE.md" and os.path.exists(af) and "@AGENTS.md" in _read(cf):
                n = "AGENTS.md"
            if n not in names:
                names.append(n)
        for n in names:
            out.append((os.path.join(root, n), os.path.basename(root) or root, hs[:6]))
    return out


VCS_MARKERS = (".git", ".hg", ".svn", ".diversion")


def git_root(path):
    """Root of the repository (git, Mercurial, SVN or Diversion) a folder is in."""
    p = os.path.abspath(path)
    while True:
        if any(os.path.exists(os.path.join(p, v)) for v in VCS_MARKERS):
            return p
        up = os.path.dirname(p)
        if up == p:
            return None
        p = up


def _read(path):
    try:
        with open(path, encoding="utf-8", newline="") as f:  # keep the file's own line endings
            return f.read()
    except OSError:
        return ""


def sync_file(path, rules, st):
    """New file text for one target, and what changed. st is this file's saved sync state."""
    text = _read(path)
    m = SYNC_BLOCK.search(text)
    if st.get("written") and not m:
        return text, {"status": "skipped: you removed the MaximAIze block"}
    inside = [ln[2:].strip() for ln in (m.group(0).splitlines() if m else []) if ln.startswith("- ")]
    written = st.get("written", [])
    # A rule we wrote that is gone now was deleted by you: never write it again.
    ignored = set(st.get("ignored", [])) | {r for r in written if r not in inside}
    yours = [r for r in inside if r not in written]  # lines you added or reworded inside the block
    outside = (SYNC_BLOCK.sub("", text) if m else text).lower()
    ours = [r for r in rules if r not in ignored and r not in yours and r.lower() not in outside]
    lines = yours + ours
    nl = "\r\n" if "\r\n" in text else "\n"
    if not lines:
        new = SYNC_BLOCK.sub("", text) if m else text
    else:
        block = nl.join([SYNC_START, SYNC_HEAD] + [f"- {r}" for r in lines] + [SYNC_END]) + nl
        if m:
            new = text[:m.start()] + block + text[m.end():]
        else:
            new = text + (nl if text and not text.endswith("\n") else "") + (nl if text else "") + block
    status = "unchanged" if new == text else ("create" if not os.path.exists(path) else "update")
    return new, {"status": status, "added": [r for r in ours if r not in inside], "kept": [r for r in ours if r in inside],
                 "yours": yours, "dropped": sorted(ignored & set(rules)), "written": ours,
                 "ignored": sorted(ignored)}


def run_sync(a, sources):
    rows, said, paths = session_stats(sources, a.project)
    groups = collect_habits(said)
    here = None
    if a.here:
        pr = project_of(git_root(os.getcwd()) or os.getcwd())
        here = pr[0] if pr else ""
    targets = sync_targets(rows, paths, groups, here)
    state = read_json(SYNC_STATE)
    files = state.setdefault("files", {})
    print("MaximAIze rule sync" + ("" if a.write else " (preview: nothing written; add --write to apply)"))
    if not targets:
        print("No rule repeated across 2+ sessions yet, or no instruction file to put it in.")
        return
    changed = 0
    for path, label, hs in targets:
        key = os.path.normcase(os.path.abspath(path))
        new, d = sync_file(path, [h["rule"] for h in hs], files.get(key, {}))
        git = " - under version control, shows in your diff" if label != "everywhere" and any(
            os.path.exists(os.path.join(os.path.dirname(path), v)) for v in VCS_MARKERS) else ""
        print(f"\n{os.path.normpath(path)}  [{d['status']}]  {label}{git}")
        notes = {h["rule"]: h.get("note") for h in hs}
        for r in d.get("added", []):
            print(f"  + {r}" + (f"  ({notes[r]})" if notes.get(r) else ""))
        for r in d.get("kept", []):
            print(f"  = {r}")
        for r in d.get("yours", []):
            print(f"  ~ {r}  (yours, kept as is)")
        for r in d.get("dropped", []):
            print(f"  - {r}  (you deleted it, staying out)")
        if a.write and d["status"] in ("create", "update"):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write(new)
            changed += 1
        if a.write and "written" in d:
            files[key] = {"written": d["written"], "ignored": d["ignored"]}
    if a.write:
        write_json(SYNC_STATE, state)
        print(f"\nWrote {changed} file(s). Delete a line inside a MaximAIze block to drop that rule for good.")
    else:
        print("\n+ new  = already there  ~ yours  - deleted by you. Run again with --write to apply.")


SECTION_OF = {"too": "Communication", "manner": "Communication", "prefer": "Code style"}


def draft_profile(sources, path):
    """First profile, from the habits that apply everywhere, so the skill is useful from the first run."""
    _, said, _ = session_stats(sources, None)
    today = time.strftime("%Y-%m-%d")
    sections = {"Communication": [], "Workflow": [], "Code style": []}
    for h in collect_habits(said).get(None, [])[:12]:
        kind, _, val = h["key"].partition(":")
        sec = "Workflow" if val in ("thorough", "polished", "step by step") else SECTION_OF.get(kind, "Workflow")
        sections[sec].append(f"- {h['rule']} (sessions {len(h['ses'])}, last {h['last'][:7]}, since {today})")
    n = sum(map(len, sections.values()))
    used = ", ".join(sorted({m["sk"].split("|")[0] for m in said})) or "none yet"
    lines = ["# MaximAIze profile", f"Updated: {today} · sources: {used}"]
    for name, rules in sections.items():
        if rules:
            lines += ["", f"## {name}"] + rules
    lines += ["", "## Assumption defaults (used instead of asking)",
              "- Ambiguous scope -> smallest change that meets the ask"]
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "x", encoding="utf-8") as f:  # never overwrites a profile
        f.write("\n".join(lines) + "\n")
    return n


def run_refresh(a, sources):
    """The whole weekly refresh in one run: digest, rule check, sync, and a first profile if there is none."""
    run_mine(a, sources)
    with open(a.out, encoding="utf-8") as f:
        print("\n" + f.read())
    profile = os.path.join(DATA, "profile.md")
    if os.path.exists(profile):
        a.rules = True
        run_stats(a, sources)
    else:
        n = draft_profile(sources, profile)
        print(f"profile: wrote a first draft with {n} rule(s) to {profile}. Tidy it using the digest above.")
    print()
    run_sync(a, sources)


def main():
    # User text can hold any character; a Windows console or pipe may not.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("--path", action="append", default=[], help="extra file/dir/glob (repeatable)")
    ap.add_argument("--out", default=os.path.join(DATA, "digest.md"))
    ap.add_argument("--budget", type=int, default=6000, help="max chars of quoted messages")
    ap.add_argument("--maxlen", type=int, default=280, help="max chars per quoted message")
    ap.add_argument("--full", action="store_true", help="ignore incremental state")
    ap.add_argument("--project", help="only sessions whose path/cwd contains this string")
    ap.add_argument("--min-sessions", type=int, default=2, help="separate sessions before a rule counts as recurring")
    ap.add_argument("--stale-days", type=int, default=90, help="flag rules not seen for this many days")
    ap.add_argument("--stats", action="store_true",
                    help="print corrections per session before vs after you started using MaximAIze; writes nothing")
    ap.add_argument("--since", help="with --stats: the day you started (YYYY-MM-DD); default: first miner run")
    ap.add_argument("--json", action="store_true", help="with --stats: print JSON instead of markdown")
    ap.add_argument("--profile", action="append", default=[],
                    help="with --stats: profile file(s) to check rules from (default: global + ./.maximaize)")
    ap.add_argument("--sync", action="store_true",
                    help="preview the rules you keep repeating, grouped into global and per-project files")
    ap.add_argument("--write", action="store_true", help="with --sync: write them (a marked block in each file)")
    ap.add_argument("--here", action="store_true", help="with --sync: global files and the current project only")
    ap.add_argument("--rules", action="store_true",
                    help="only the rule check, short, for the agent's weekly profile refresh (implies --stats)")
    ap.add_argument("--refresh", action="store_true",
                    help="weekly refresh in one run: digest + rule check + sync (add --here --write), "
                         "and a draft profile if there is none")
    a = ap.parse_args()

    sources = {k: list(v) for k, v in DEFAULT_SOURCES.items()}
    for p in a.path:
        p = os.path.expanduser(p)
        sources.setdefault("extra", []).extend(
            [os.path.join(p, "**", "*.json*")] if os.path.isdir(p) else [p])
    if a.refresh:
        return run_refresh(a, sources)
    if a.sync:
        return run_sync(a, sources)
    if a.stats or a.rules:
        return run_stats(a, sources)
    run_mine(a, sources)


def run_mine(a, sources):
    """Update the message store with new sessions and write the digest."""
    if not os.path.exists(INSTALLED):
        os.makedirs(DATA, exist_ok=True)
        with open(INSTALLED, "w", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d") + "\n")

    os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
    # State and the cluster store live next to the digest, so a --project run
    # with its own --out keeps its own counts.
    default_out = a.out == os.path.join(DATA, "digest.md")
    state_path = os.path.join(DATA, "state.json") if default_out else os.path.splitext(a.out)[0] + ".state.json"
    clusters_path = os.path.splitext(a.out)[0] + ".clusters.json"
    store = read_json(clusters_path)
    # No store yet, or one from an older version: rescan everything so session
    # counts cover all history, not just sessions added since last time.
    if a.full or store.get("v") != STORE_VERSION:
        a.full, store = True, None
    state = {} if a.full else read_json(state_path)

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

    def add_habit(key, label, ex, t, sk, day, mid):
        h = habits.setdefault(key, {"label": label, "ses": set(), "mh": set(), "vx": set(),
                                    "ex": [], "first": day, "last": day})
        h["ses"].add(sk)
        h["mh"].add(mid)
        h["vx"].add(hashlib.md5(" ".join(sorted(tokens(t))).encode()).hexdigest()[:8])
        h["first"], h["last"] = min(h["first"], day), max(h["last"], day)
        if ex not in h["ex"] and len(h["ex"]) < 3:
            h["ex"].append(ex)
        touched_h.add(key)

    files_seen, per_src, touched, touched_h, run_sessions = Counter(), Counter(), set(), set(), set()
    interrupts, files, new_state = 0, 0, dict(state)
    for src, path, mt, data in load(sources, a.project):
        if state.get(path) == mt:
            continue
        new_state[path] = mt
        files += 1
        fallback_day = time.strftime("%Y-%m-%d", time.localtime(mt))
        files_seen.update(data["ext"])
        asked = {}  # session -> did the agent's latest reply end in a question?
        for e in data["ev"]:
            if e[0] == "a":
                asked[e[1]] = e[3]
            interrupts += e[0] == "i"
            if e[0] != "u":
                continue
            sk = hashlib.md5((src + "|" + e[1]).encode()).hexdigest()[:10]
            day, stamp = e[2] or fallback_day, e[3]
            per_src[src] += 1
            run_sessions.add(sk)
            t = clean(e[4], a.maxlen)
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
            fu = followup(t, asked.get(e[1]))
            for k, lab, ex in sigs + ([fu] if fu else []):
                add_habit(k, lab, ex, t, sk, day, mid)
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
        out = {"v": STORE_VERSION,
               "msgs": [dict(c, ses=sorted(c["ses"]), mh=sorted(c["mh"])) for c in clusters_kept],
               "habits": {k: dict(h, ses=sorted(h["ses"]), mh=sorted(h["mh"]), vx=sorted(h["vx"]))
                          for k, h in habits.items()}}
        write_json(clusters_path, out)
        write_json(state_path, new_state)  # last: a crash before this only means re-reading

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
        ex = " · ".join(f'"{e}"' for e in h["ex"][:2])
        tag = (f"{h['label']} · {plural(len(h['ses']), 'session')} · "
               f"{plural(len(h['vx']), 'different request')} · last {h['last']}{stale(h['last'])}")
        return f"- [{tag}] e.g. {ex}"

    def chore(c):
        return is_chore(c["rep"], signatures(c["rep"]))

    rule_toks = [canon_tokens(r[0]) for r in profile_rules(profile_files(a))]

    def touches_rule(t):
        tok = canon_tokens(t)
        return any(len(tok & rt) >= min(2, len(rt)) for rt in rule_toks if rt)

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
                       and touches_rule(clusters[i]["rep"])),
                      key=lambda c: (-c["rs"], len(c["rep"])))

    used, sections = 0, []
    for title, items, fmt in (
            (f"Habits: same constraint in {a.min_sessions}+ sessions, across different requests. "
             "Promote as rules", habit_list, hline),
            ("Repeated follow-ups: you asked for this after the agent said done. "
             "Promote as 'do it before reporting done'", follow_list, hline),
            (f"Other repeats ({a.min_sessions}+ sessions, no constraint found): promote only if it says "
             "HOW you want things done; most are task-specific", other[:6], line),
            ("Stated as a standing rule, 1 session so far: add as (provisional)", durable, line),
            ("One-offs (1 session) that mention an existing rule: only update that rule's `last` date",
             one_offs[:8], line)):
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
          f"{len(one_offs)} about existing rules; {len(run_sessions)} sessions in {files} files)")


if __name__ == "__main__":
    sys.exit(main())
