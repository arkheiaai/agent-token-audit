#!/usr/bin/env python3
"""Tests for claude_subagent_context_guard.py (stdlib unittest; run: python3 -m unittest -v)."""
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
GUARD = os.path.join(HERE, "claude_subagent_context_guard.py")


def assistant(ctx, text="working", tool="pytest -q", model="claude-sonnet-5-5", **extra):
    d = {"type": "assistant", "message": {"model": model, "content": [
        {"type": "text", "text": text}, {"type": "tool_use", "name": "Bash", "input": {"command": tool}}],
        "usage": {"input_tokens": 10, "cache_read_input_tokens": ctx, "cache_creation_input_tokens": 0}}}
    d.update(extra)
    return d


class GuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.state = os.path.join(self.root, "state")
        self.proj = os.path.join(self.root, "proj")
        os.makedirs(os.path.join(self.proj, "S1", "subagents"))
        self.parent_tp = os.path.join(self.proj, "S1.jsonl")
        self.sub_tp = os.path.join(self.proj, "S1", "subagents", "agent-A1.jsonl")
        with open(self.sub_tp[:-6] + ".meta.json", "w") as fh:
            json.dump({"description": "Fix bug 42"}, fh)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, *records, raw_tail=None):
        with open(self.sub_tp, "w") as fh:
            fh.write(json.dumps({"type": "user", "message": {"role": "user", "content": "Fix bug 42 and push."}}) + "\n")
            for r in records:
                fh.write((r if isinstance(r, str) else json.dumps(r)) + "\n")
            if raw_tail:
                fh.write(raw_tail)

    def run_guard(self, payload, *args):
        p = subprocess.run([sys.executable, GUARD, "--state-dir", self.state, *args],
                           input=payload if isinstance(payload, str) else json.dumps(payload),
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout) if p.stdout.strip() else None

    def sub(self, **kw):
        d = {"session_id": "S1", "transcript_path": self.parent_tp, "agent_id": "A1", "agent_type": "general-purpose"}
        d.update(kw)
        return d

    def parent(self):
        return {"session_id": "S1", "transcript_path": self.parent_tp}

    # ------------------------------------------------------------------ lifecycle
    def test_full_cycle(self):
        self.write(assistant(50_000))
        self.assertIsNone(self.run_guard(self.sub()))
        self.write(assistant(125_000))
        out = self.run_guard(self.sub())
        self.assertIn("SUBAGENT CONTEXT GUARD", out["hookSpecificOutput"]["additionalContext"])
        self.assertIsNone(self.run_guard(self.sub()), "same band must not repeat")
        self.write(assistant(165_000))
        self.assertIn("FINAL WARNING", self.run_guard(self.sub())["hookSpecificOutput"]["additionalContext"])
        self.write(assistant(185_000, text="note before stop"))
        out = self.run_guard(self.sub())
        self.assertIs(out["continue"], False)
        handover = os.path.join(self.state, "handovers", "S1--A1.md")
        with open(handover) as fh:
            body = fh.read()
        self.assertIn("Fix bug 42 and push.", body)
        self.assertIn("note before stop", body)
        note = self.run_guard(self.parent())
        self.assertIn(handover, note["hookSpecificOutput"]["additionalContext"])
        self.assertIsNone(self.run_guard(self.parent()), "relaunch notice is one-shot")
        self.assertIsNone(self.run_guard({"session_id": "S2", "transcript_path": "x"}))

    def test_subagents_own_handover_is_kept(self):
        self.write(assistant(125_000))
        self.run_guard(self.sub())
        handover = os.path.join(self.state, "handovers", "S1--A1.md")
        with open(handover, "w") as fh:
            fh.write("MY OWN HANDOVER\n" + "x" * 300)
        self.write(assistant(185_000))
        self.assertIs(self.run_guard(self.sub())["continue"], False)
        with open(handover) as fh:
            self.assertTrue(fh.read().startswith("MY OWN HANDOVER"))

    # ------------------------------------------------------------------ review P1-1: private storage
    def test_private_permissions(self):
        self.write(assistant(185_000))
        self.run_guard(self.sub())
        self.assertEqual(stat.S_IMODE(os.stat(self.state).st_mode), 0o700)
        for root, _, files in os.walk(self.state):
            self.assertEqual(stat.S_IMODE(os.stat(root).st_mode), 0o700, root)
            for f in files:
                self.assertEqual(stat.S_IMODE(os.stat(os.path.join(root, f)).st_mode), 0o600, f)

    def test_symlinked_handover_is_not_followed(self):
        victim = os.path.join(self.root, "victim.txt")
        with open(victim, "w") as fh:
            fh.write("precious")
        os.makedirs(os.path.join(self.state, "handovers"), mode=0o700)
        os.chmod(self.state, 0o700)
        os.symlink(victim, os.path.join(self.state, "handovers", "S1--A1.md"))
        self.write(assistant(185_000))
        self.assertIs(self.run_guard(self.sub())["continue"], False)
        with open(victim) as fh:
            self.assertEqual(fh.read(), "precious")

    def test_symlinked_state_dir_is_refused(self):
        real = os.path.join(self.root, "elsewhere")
        os.makedirs(real)
        os.symlink(real, self.state)
        self.write(assistant(185_000))
        self.assertIsNone(self.run_guard(self.sub()))
        self.assertEqual(os.listdir(real), [])

    def test_concurrent_mkdir_race_is_tolerated(self):
        # Gemini R2 P2-1: another hook creates the dir between lexists() and mkdir().
        import importlib.util
        spec = importlib.util.spec_from_file_location("guard_mod", GUARD)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        target = os.path.join(self.root, "racy")
        real_mkdir = os.mkdir

        def racing_mkdir(path, mode=0o777):
            real_mkdir(path, 0o700)  # the "other" hook wins the race
            raise FileExistsError(path)

        mod.os.mkdir = racing_mkdir
        try:
            self.assertTrue(mod.private_dir(target))
        finally:
            mod.os.mkdir = real_mkdir
        self.assertEqual(stat.S_IMODE(os.lstat(target).st_mode), 0o700)

    def test_parallel_hard_stops_all_relaunch(self):
        # Gemini R2 repro: several subagents hit --hard at once on a cold state dir.
        import concurrent.futures as cf
        aids = ["A1", "A2", "A3", "A4", "A5", "A6"]
        for aid in aids:
            with open(os.path.join(self.proj, "S1", "subagents", f"agent-{aid}.jsonl"), "w") as f:
                f.write(json.dumps({"type": "user", "message": {"role": "user", "content": "task"}}) + "\n")
                f.write(json.dumps(assistant(185_000)) + "\n")
        def go(aid):
            inp = dict(self.sub()); inp["agent_id"] = aid
            return self.run_guard(inp)
        with cf.ThreadPoolExecutor(len(aids)) as ex:
            outs = list(ex.map(go, aids))
        self.assertTrue(all(o and o.get("continue") is False for o in outs), outs)
        rel = os.path.join(self.state, "relaunch", "S1")
        self.assertEqual(sorted(os.listdir(rel)), sorted(f"{a}.json" for a in aids))

    def _load(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("guard_mod_r3", GUARD)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_prune_keeps_fresh_empty_dirs(self):
        # Gemini R3 P2-1: prune must not remove an empty dir another hook just created.
        mod = self._load()
        fresh = os.path.join(self.state, "relaunch", "S9")
        os.makedirs(fresh, mode=0o700)
        old = os.path.join(self.state, "relaunch", "S8")
        os.makedirs(old, mode=0o700)
        past = os.path.getmtime(old) - mod.MAX_AGE_SEC - 60
        os.utime(old, (past, past))
        mod.prune(self.state)
        self.assertTrue(os.path.isdir(fresh))
        self.assertFalse(os.path.exists(old))

    def test_write_survives_dir_removed_mid_write(self):
        # Gemini R3 P2-1: the target dir vanishes between private_dir() and open(); one retry.
        mod = self._load()
        target = os.path.join(self.state, "relaunch", "S1", "A1.json")
        real_open = os.open
        calls = {"n": 0}

        def vanishing_open(p, flags, mode=0o777):
            calls["n"] += 1
            if calls["n"] == 1:
                os.rmdir(os.path.dirname(p))  # the "other" hook's prune wins the race
                raise FileNotFoundError(p)
            return real_open(p, flags, mode)

        mod.os.open = vanishing_open
        try:
            self.assertTrue(mod.write_private(target, "{}"))
        finally:
            mod.os.open = real_open
        with open(target) as fh:
            self.assertEqual(fh.read(), "{}")

    def test_private_dir_retries_when_existing_dir_pruned_before_lstat(self):
        # Gemini R4 P3-1 case 1: S1 exists at lexists(), prune removes it before lstat().
        mod = self._load()
        s1 = os.path.join(self.state, "relaunch", "S1")
        os.makedirs(s1, mode=0o700)
        real_lstat = os.lstat
        seen = {"n": 0}

        def racing_lstat(p, *a, **kw):
            if p == s1:
                seen["n"] += 1
                if seen["n"] == 2:  # call 1 is lexists(); call 2 is the lstat() after it
                    os.rmdir(s1)
            return real_lstat(p, *a, **kw)

        mod.os.lstat = racing_lstat
        try:
            self.assertTrue(mod.write_private(os.path.join(s1, "A1.json"), "{}"))
        finally:
            mod.os.lstat = real_lstat
        self.assertTrue(os.path.isfile(os.path.join(s1, "A1.json")))

    def test_private_dir_retries_when_parent_pruned_before_mkdir(self):
        # Gemini R4 P3-1 case 2: relaunch/ exists at lexists(parent), prune removes it before mkdir(S1).
        mod = self._load()
        rel = os.path.join(self.state, "relaunch")
        os.makedirs(rel, mode=0o700)
        s1 = os.path.join(rel, "S1")
        real_mkdir = os.mkdir
        seen = {"n": 0}

        def racing_mkdir(p, *a, **kw):
            seen["n"] += 1
            if seen["n"] == 1 and p == s1:
                os.rmdir(rel)
            return real_mkdir(p, *a, **kw)

        mod.os.mkdir = racing_mkdir
        try:
            self.assertTrue(mod.write_private(os.path.join(s1, "A1.json"), "{}"))
        finally:
            mod.os.mkdir = real_mkdir
        self.assertTrue(os.path.isfile(os.path.join(s1, "A1.json")))

    # ------------------------------------------------------------------ review P2-2: context measure
    def test_trailing_synthetic_and_zero_usage_are_skipped(self):
        synth = assistant(0, model="<synthetic>")
        err = assistant(0, isApiErrorMessage=True)
        self.write(assistant(125_000), synth, err)
        self.assertIsNotNone(self.run_guard(self.sub()))

    def test_huge_last_line_does_not_hide_usage(self):
        big = json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "content": "z" * 2_500_000}]}})
        self.write(assistant(125_000), big)
        self.assertIsNotNone(self.run_guard(self.sub()))

    # ------------------------------------------------------------------ review P2-3: malformed records
    def test_malformed_records_still_stop(self):
        bad_text = assistant(185_000)
        bad_text["message"]["content"][0]["text"] = None
        self.write("null", "123", "[]", '{"type": "assistant", "message": null}', bad_text)
        out = self.run_guard(self.sub())
        self.assertIs(out["continue"], False)
        self.assertIsNotNone(self.run_guard(self.parent()))

    # ------------------------------------------------------------------ review P3-1: scoping
    def test_state_is_scoped_per_session(self):
        self.write(assistant(185_000))
        self.assertIs(self.run_guard(self.sub())["continue"], False)
        os.makedirs(os.path.join(self.proj, "S9", "subagents"))
        other = os.path.join(self.proj, "S9", "subagents", "agent-A1.jsonl")
        with open(other, "w") as fh:
            fh.write(json.dumps(assistant(125_000)) + "\n")
        out = self.run_guard(self.sub(session_id="S9"))
        self.assertIn("additionalContext", out.get("hookSpecificOutput", {}), "a reused agent_id must start fresh")

    def test_missing_session_id_is_ignored(self):
        self.write(assistant(185_000))
        self.assertIsNone(self.run_guard(self.sub(session_id="")))

    def test_bad_input_exits_zero_silently(self):
        for payload in ("", "nope", "[1,2]", "null"):
            self.assertIsNone(self.run_guard(payload))


if __name__ == "__main__":
    unittest.main()
