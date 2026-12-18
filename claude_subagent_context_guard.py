#!/usr/bin/env python3
"""Claude Code subagent context guard: hand over and restart bloated subagents.

The main-session compaction guard (claude_compaction_guard.py) rotates the *main*
conversation: handover, /clear, fresh session. Subagents never get that treatment.
They run on large-context models, inherit a very late auto-compact point, and in
practice just keep growing - and every turn re-reads the whole context. In one
7-day audit, 34 of 58 subagents passed 100k tokens and the largest reached 356k.

This hook gives each subagent the same "hand over, start fresh" cycle:

  1. SOFT limit (default 120k context tokens). The subagent is told, via
     additionalContext, to finish its current step, save/push its work, write a
     short handover to a file the hook names, and stop with a final report.
  2. HARD limit (default soft + 60k). If the subagent is still going, the hook
     writes an automatic handover from the subagent's transcript (original task,
     latest notes, recent tool calls) unless the subagent already wrote one, then
     stops that subagent only (`continue: false`). The parent session is not stopped.
  3. RELAUNCH. On the parent session's next tool call the same hook tells the
     parent which subagent was stopped and where its handover is, and asks it to
     start a FRESH subagent from the handover (not to resume the old one, which
     would reload the bloated context).

Install (user-level, so it runs for every subagent in every project): add to
~/.claude/settings.json under hooks.PostToolUse, matcher "*":

  {"type": "command", "timeout": 10,
   "command": "python3 /path/to/claude_subagent_context_guard.py"}

Options: --soft TOKENS (120000), --hard TOKENS (soft + 60000), --step TOKENS
(40000; repeat the soft nudge every step), --agent-type NAME (only guard this
subagent type; useful for testing), --state-dir DIR.

It never blocks a tool call, never touches the main conversation's context except
to deliver a relaunch notice, and always exits 0. Python 3.8+, standard library only.
Hook input fields used: agent_id / agent_type (present only inside subagents),
session_id, transcript_path (the parent's transcript; the subagent's is
<dir>/<session_id>/subagents/agent-<agent_id>.jsonl).
"""
import argparse
import glob
import json
import os
import re
import sys
import tempfile
import time

TAIL_BYTES = 600_000
MAX_AGE_SEC = 14 * 86400


def safe(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", s)[:80] or "default"


def subagent_transcript(hook_in: dict, agent_id: str) -> str:
    tp = str(hook_in.get("agent_transcript_path") or "")
    if tp and os.path.isfile(tp):
        return tp
    tp = str(hook_in.get("transcript_path") or "")
    if tp.endswith(f"agent-{agent_id}.jsonl") and os.path.isfile(tp):
        return tp
    sid = str(hook_in.get("session_id") or "")
    if tp and sid:
        cand = os.path.join(os.path.dirname(tp), sid, "subagents", f"agent-{agent_id}.jsonl")
        if os.path.isfile(cand):
            return cand
        hits = glob.glob(os.path.join(os.path.dirname(tp), "*", "subagents", f"agent-{agent_id}.jsonl"))
        if hits:
            return hits[0]
    return ""


def read_tail_lines(path: str):
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        fh.seek(max(0, size - TAIL_BYTES))
        return fh.read().decode("utf-8", "ignore").splitlines()


def context_tokens(lines) -> int:
    for line in reversed(lines):
        if '"usage"' not in line:
            continue
        try:
            u = json.loads(line)["message"]["usage"]
        except Exception:
            continue
        return sum(int(u.get(k, 0) or 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
    return 0


def first_task_prompt(path: str) -> str:
    try:
        with open(path, "r", errors="ignore") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                if d.get("type") != "user":
                    continue
                c = (d.get("message") or {}).get("content")
                if isinstance(c, str):
                    return c
                if isinstance(c, list):
                    t = "\n".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text")
                    if t:
                        return t
    except Exception:
        pass
    return ""


def recent_activity(lines, n_text=4, n_tools=25):
    texts, tools = [], []
    for line in reversed(lines):
        if len(texts) >= n_text and len(tools) >= n_tools:
            break
        try:
            d = json.loads(line)
        except Exception:
            continue
        if d.get("type") != "assistant":
            continue
        for b in reversed((d.get("message") or {}).get("content") or []):
            if not isinstance(b, dict):
                continue
            if b.get("type") == "text" and b.get("text", "").strip() and len(texts) < n_text:
                texts.append(b["text"].strip()[:1500])
            elif b.get("type") == "tool_use" and len(tools) < n_tools:
                inp = b.get("input") or {}
                brief = inp.get("command") or inp.get("file_path") or inp.get("description") or inp.get("pattern") or ""
                tools.append(f"{b.get('name')}: {str(brief).splitlines()[0][:160] if str(brief) else ''}")
    return list(reversed(texts)), list(reversed(tools))


def write_auto_handover(path: str, transcript: str, lines, agent_id: str, agent_type: str, ctx: int) -> None:
    task = first_task_prompt(transcript)
    texts, tools = recent_activity(lines)
    parts = [
        f"# Automatic handover for stopped subagent {agent_id} ({agent_type or 'unknown type'})",
        f"Written by claude_subagent_context_guard at {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}; "
        f"context was ~{ctx // 1000}k tokens. The subagent did not write its own handover, so this is "
        "reconstructed from its transcript. Check repo/git state before redoing anything.",
        f"Full transcript: {transcript}",
        "## Original task (verbatim, truncated)",
        task[:8000] or "(not found)",
        "## Latest notes from the subagent (oldest first)",
        "\n\n---\n\n".join(texts) or "(none)",
        "## Most recent tool calls (oldest first)",
        "\n".join(f"- {t}" for t in tools) or "(none)",
    ]
    with open(path, "w") as fh:
        fh.write("\n\n".join(parts) + "\n")


def prune(state_dir: str) -> None:
    now = time.time()
    for f in glob.glob(os.path.join(state_dir, "**", "*"), recursive=True):
        try:
            if os.path.isfile(f) and now - os.path.getmtime(f) > MAX_AGE_SEC:
                os.remove(f)
        except Exception:
            pass


def emit(obj: dict) -> None:
    print(json.dumps(obj))


def parent_side(hook_in: dict, state_dir: str) -> None:
    """Main conversation: deliver relaunch notices for subagents stopped in this session."""
    sid = safe(str(hook_in.get("session_id") or ""))
    qdir = os.path.join(state_dir, "relaunch", sid)
    notes = []
    for f in sorted(glob.glob(os.path.join(qdir, "*.json"))):
        try:
            rec = json.load(open(f))
            os.rename(f, f + ".delivered")
        except Exception:
            continue
        notes.append(
            f"- Subagent {rec['agent_id']} ({rec.get('agent_type') or 'unknown type'}, "
            f"\"{rec.get('description') or ''}\") was stopped at ~{rec['ctx'] // 1000}k tokens. "
            f"Handover: {rec['handover']}"
        )
    if notes:
        emit({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": (
            "SUBAGENT CONTEXT GUARD - bloated subagent(s) stopped and handed over:\n" + "\n".join(notes) +
            "\nIf a stopped subagent's work is not finished, start a FRESH agent of the same type with a prompt "
            "like: 'Continue this task. First read the handover at <path>; check git/PR state; do not redo "
            "finished steps.' Do NOT resume the old agent with SendMessage - that reloads its bloated context."
        )}})


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--soft", "--threshold", dest="soft", type=int, default=120_000)
    ap.add_argument("--hard", type=int, default=0)
    ap.add_argument("--step", type=int, default=40_000)
    ap.add_argument("--agent-type", default="")
    ap.add_argument("--state-dir", default=os.path.join(tempfile.gettempdir(), "claude-subagent-guard"))
    args = ap.parse_args()
    hard = args.hard or args.soft + 60_000
    try:
        hook_in = json.load(sys.stdin)
    except Exception:
        return
    if not isinstance(hook_in, dict):
        return
    state_dir = args.state_dir
    os.makedirs(state_dir, exist_ok=True)

    agent_id = str(hook_in.get("agent_id") or "")
    agent_type = str(hook_in.get("agent_type") or "")
    if not agent_id:
        parent_side(hook_in, state_dir)
        if int(time.time()) % 50 == 0:
            prune(state_dir)
        return
    if args.agent_type and agent_type != args.agent_type:
        return

    transcript = subagent_transcript(hook_in, agent_id)
    if not transcript:
        return
    lines = read_tail_lines(transcript)
    ctx = context_tokens(lines)
    if ctx < args.soft:
        return

    aid = safe(agent_id)
    hdir = os.path.join(state_dir, "handovers")
    os.makedirs(hdir, exist_ok=True)
    handover = os.path.join(hdir, f"{aid}.md")
    state_path = os.path.join(state_dir, f"{aid}.json")
    try:
        state = json.load(open(state_path))
    except Exception:
        state = {}

    if ctx >= hard:
        if state.get("stopped"):
            emit({"continue": False, "stopReason": f"Subagent context guard: stopped at ~{ctx // 1000}k tokens."})
            return
        own = os.path.isfile(handover) and os.path.getsize(handover) > 200
        if not own:
            write_auto_handover(handover, transcript, lines, agent_id, agent_type, ctx)
        meta_desc = ""
        try:
            meta = json.load(open(transcript[: -len(".jsonl")] + ".meta.json"))
            meta_desc = meta.get("description", "")
        except Exception:
            pass
        sid = safe(str(hook_in.get("session_id") or ""))
        qdir = os.path.join(state_dir, "relaunch", sid)
        os.makedirs(qdir, exist_ok=True)
        with open(os.path.join(qdir, f"{aid}.json"), "w") as fh:
            json.dump({"agent_id": agent_id, "agent_type": agent_type, "description": meta_desc,
                       "ctx": ctx, "handover": handover, "own_handover": own, "t": time.time()}, fh)
        state.update(stopped=True, ctx=ctx, t=time.time())
        json.dump(state, open(state_path, "w"))
        emit({"continue": False, "stopReason": (
            f"Subagent context guard: context ~{ctx // 1000}k tokens passed the {hard // 1000}k limit. "
            f"Handover saved to {handover}; the parent session will start a fresh agent from it.")})
        return

    band = (ctx - args.soft) // max(args.step, 1)
    if band <= state.get("band", -1):
        return
    state.update(band=band, ctx=ctx, t=time.time())
    json.dump(state, open(state_path, "w"))
    emit({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": (
        f"{'FINAL WARNING. ' if band >= 1 else ''}SUBAGENT CONTEXT GUARD: your context is ~{ctx // 1000}k tokens "
        f"and every further turn re-reads all of it. You will be stopped automatically at ~{hard // 1000}k. Now: "
        "(1) finish only the step you are on and commit/push or save any work; "
        f"(2) write a handover of at most 30 lines to {handover} - goal, what is done (paths, SHAs, PRs), "
        "what you ran and the results, dead ends, and the exact next steps; "
        "(3) stop and return your final report, starting with the line "
        f"'HANDOVER: {handover}' if work remains, so the parent can continue in a fresh agent. "
        "Do not start any new investigation.")}})


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    sys.exit(0)
