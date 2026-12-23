"""Run with: python -m unittest discover tests   (standard library only)"""
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import build_agents  # noqa: E402
import mine_history as m  # noqa: E402

SCRIPT = os.path.join(ROOT, "scripts", "mine_history.py")


def claude(sid, day, *turns, cwd="/work/app"):
    """Claude Code records: turns alternate between you and the agent, you first."""
    out = []
    for i, t in enumerate(turns):
        who = "assistant" if i % 2 else "user"
        out.append({"type": who, "sessionId": sid, "cwd": cwd, "timestamp": f"{day}T10:{i:02d}:00Z",
                    "message": {"role": who, "content": t if who == "user" else [{"type": "text", "text": t}]}})
    return out


class Home(unittest.TestCase):
    """Each test gets its own empty home folder, so your real history is never touched."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name

    def path(self, *p):
        return os.path.join(self.home, *p)

    def write(self, rel, records):
        f = self.path(*rel.split("/"))
        os.makedirs(os.path.dirname(f), exist_ok=True)
        with open(f, "w", encoding="utf-8") as fh:
            fh.write("\n".join(json.dumps(r, separators=(",", ":")) for r in records) + "\n")
        return f

    def read(self, *p):
        with open(self.path(*p), encoding="utf-8") as f:
            return f.read()

    def run_cli(self, *args):
        env = dict(os.environ, HOME=self.home, USERPROFILE=self.home, PYTHONDONTWRITEBYTECODE="1")
        r = subprocess.run([sys.executable, SCRIPT, *args], cwd=self.home, env=env,
                           capture_output=True, encoding="utf-8")
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def two_sessions(self):
        self.write(".claude/projects/p/a.jsonl", claude("a", "2026-11-01", "add a login page", "Done.", "now test it"))
        self.write(".claude/projects/p/b.jsonl",
                   claude("b", "2026-11-02", "fix the footer", "Fixed.", "test the footer on mobile", cwd="/work/site"))


class Refresh(Home):
    def test_first_run_writes_profile_and_syncs(self):
        self.two_sessions()
        out = self.run_cli("--refresh", "--here", "--write")
        self.assertIn("test before saying done", out)
        self.assertIn("first draft with 1 rule(s)", out)
        profile = self.read(".maximaize", "profile.md")
        self.assertRegex(profile, r"Before saying you're done: test it\. \(sessions 2, last 2026-11, since \d{4}-")
        self.assertEqual(len(m.profile_rules([self.path(".maximaize", "profile.md")])), 1)
        self.assertIn("- Before saying you're done: test it.", self.read(".claude", "CLAUDE.md"))

    def test_second_run_keeps_your_profile_and_deleted_lines(self):
        self.two_sessions()
        self.run_cli("--refresh", "--write")
        mine = "# MaximAIze profile\n\n## Workflow\n- Mine (since 2026-11-01)\n"
        with open(self.path(".maximaize", "profile.md"), "w", encoding="utf-8") as f:
            f.write(mine)
        block = self.read(".claude", "CLAUDE.md").replace("- Before saying you're done: test it.\n", "")
        with open(self.path(".claude", "CLAUDE.md"), "w", encoding="utf-8") as f:
            f.write(block)
        out = self.run_cli("--refresh", "--write")
        self.assertIn("rule-check:", out)
        self.assertEqual(self.read(".maximaize", "profile.md"), mine)
        self.assertNotIn("test it", self.read(".claude", "CLAUDE.md"))

    def test_preview_leaves_instruction_files_alone(self):
        self.two_sessions()
        self.run_cli("--refresh")
        self.assertFalse(os.path.exists(self.path(".claude", "CLAUDE.md")))

    def test_no_history_at_all(self):
        self.assertIn("first draft with 0 rule(s)", self.run_cli("--refresh", "--here", "--write"))
        self.assertIn("No sessions", self.run_cli("--stats"))


class Cache(Home):
    def cache(self):
        return json.loads(self.read(".maximaize", "cache.json"))["files"]

    def test_changed_files_are_read_again_and_deleted_ones_forgotten(self):
        self.two_sessions()
        self.run_cli()
        self.assertEqual(len(self.cache()), 2)
        self.write(".claude/projects/p/b.jsonl",
                   claude("b", "2026-11-02", "fix the footer", "Fixed.", "ok test that too", "Ran.", "be concise"))
        self.assertIn("be brief", self.run_cli("--min-sessions", "1") and self.read(".maximaize", "digest.md"))
        os.remove(self.path(".claude", "projects", "p", "a.jsonl"))
        self.run_cli()
        self.assertEqual(len(self.cache()), 1)

    def test_same_counts_with_cold_and_warm_cache(self):
        self.two_sessions()
        cold = self.run_cli("--stats", "--json")
        self.assertEqual(cold, self.run_cli("--stats", "--json"))
        self.assertEqual(json.loads(cold)["by_month"]["2026-11"]["followups"], 1)

    def test_broken_cache_is_rebuilt(self):
        self.two_sessions()
        good = self.run_cli("--stats", "--json")
        with open(self.path(".maximaize", "cache.json"), "w") as f:
            f.write('{"v": 1, "fil')
        self.assertEqual(good, self.run_cli("--stats", "--json"))

    def test_no_secrets_on_disk(self):
        key = "sk-" + "a1B2" * 8
        self.write(".claude/projects/p/a.jsonl",
                   claude("a", "2026-11-01", f"always use {key} and mail me@example.com", "ok"))
        self.run_cli("--refresh", "--write")
        for name in os.listdir(self.path(".maximaize")):
            text = self.read(".maximaize", name)
            self.assertNotIn(key, text, name)
            self.assertNotIn("me@example.com", text, name)


class Reading(Home):
    def events(self, records):
        return m.read_events(self.write("x.jsonl", records))

    def typed(self, records):
        return [e[4] for e in self.events(records)["ev"] if e[0] == "u"]

    def test_messages_nobody_typed_are_skipped(self):
        for t in ("<task-notification>\n<task-id>1</task-id>", "<scheduled-task name=\"x\">always test",
                  "<ci-monitor-event>", "<environment_context>\n<cwd>/x</cwd>", "# AGENTS.md instructions for /x\nnever",
                  "This session is being continued from a previous conversation that ran out of context."):
            self.assertEqual(self.typed(claude("a", "2026-11-01", t)), [], t)
        summary = claude("a", "2026-11-01", "always push to dev")
        summary[0]["isCompactSummary"] = True
        self.assertEqual(self.typed(summary), [])
        self.assertEqual(self.typed(claude("a", "2026-11-01", "<div> is not centered")), ["<div> is not centered"])

    def test_tool_results_are_skipped_but_interrupts_count(self):
        rec = claude("a", "2026-11-01", [{"type": "tool_result", "content": "never do this"}])
        self.assertEqual(self.events(rec)["ev"], [])
        rec = claude("a", "2026-11-01", [{"type": "tool_result", "content": "x"},
                                         {"type": "text", "text": "[Request interrupted by user for tool use]"}])
        self.assertEqual([e[0] for e in self.events(rec)["ev"]], ["i"])

    def test_codex_session_id_folder_and_double_logging(self):
        def rec(kind, **p):
            return {"timestamp": "2026-11-01T10:00:00Z", "type": kind, "payload": p}

        def said(role, text):
            return rec("response_item", type="message", role=role, content=[{"type": "input_text", "text": text}])
        got = self.events([
            rec("session_meta", id="S1", cwd="/work/app"),
            said("user", "# AGENTS.md instructions for /work/app\nnever push"),
            said("user", "fix it"), rec("event_msg", type="user_message", message="fix it"),
            said("assistant", "Shall I push?")])
        self.assertEqual([(e[0], e[1]) for e in got["ev"]], [("u", "S1"), ("a", "S1")])
        self.assertTrue(got["ev"][1][3])
        self.assertEqual(got["cwd"], {"S1": "/work/app"})
        # Older Codex logs have only the model's copy.
        self.assertEqual(len(self.typed([rec("session_meta", id="S1"), said("user", "fix it")])), 1)

    def test_codex_history_file_does_not_double_count(self):
        self.write(".codex/sessions/r.jsonl", [
            {"timestamp": "2026-11-01T10:00:00Z", "type": "session_meta", "payload": {"id": "S1"}},
            {"timestamp": "2026-11-01T10:00:01Z", "type": "event_msg",
             "payload": {"type": "user_message", "message": "be concise"}}])
        self.write(".codex/history.jsonl", [{"session_id": "S1", "ts": 1793527201, "text": "be concise"},
                                            {"session_id": "S2", "ts": 1793527300, "text": "be brief please"}])
        self.run_cli()
        self.assertIn("User messages: 2", self.read(".maximaize", "digest.md"))


class Signals(unittest.TestCase):
    def keys(self, t):
        return [k for k, _, _ in m.signatures(t)]

    def test_constraints(self):
        self.assertEqual(self.keys("open a PR against develop"), ["target:dev"])
        self.assertEqual(self.keys("too wordy, do it on a new branch"), ["newbranch", "too:verbose"])
        self.assertEqual(self.keys("won't that push to prod?"), [])
        self.assertEqual(self.keys("why? push to main."), ["target:main"])

    def test_excerpt_shows_the_constraint(self):
        t = "word " * 60 + "then push it to staging please " + "word " * 60
        ex = m.signatures(t)[0][2]
        self.assertIn("push it to staging", ex)
        self.assertLess(len(ex), 100)
        self.assertEqual(m.signatures("fix build.yaml and push to dev")[0][2], "fix build.yaml and push to dev")

    def test_followups(self):
        self.assertEqual(m.followup("test it", False)[0], "followup:test")
        self.assertEqual(m.followup("check it", False)[0], "followup:verify")
        self.assertIsNone(m.followup("test it", None))
        self.assertIsNone(m.followup("yes, test it", True))
        for t in ("check #175", "check if cohere has that", "check out main", "check what it costs"):
            self.assertIsNone(m.followup(t, False), t)


class Docs(unittest.TestCase):
    def test_agents_md_is_built_from_skill_md(self):
        with open(os.path.join(ROOT, "AGENTS.md"), encoding="utf-8") as f:
            text = f.read()
        self.assertTrue(text.startswith(build_agents.build()), "run: python scripts/build_agents.py")

    def test_files_named_in_the_skill_exist(self):
        with open(os.path.join(ROOT, "SKILL.md"), encoding="utf-8") as f:
            names = m.re.findall(r"<skill_dir>/([\w./-]+\w)", f.read())
        self.assertTrue(names)
        for n in names:
            self.assertTrue(os.path.exists(os.path.join(ROOT, n)), n)


if __name__ == "__main__":
    unittest.main()
