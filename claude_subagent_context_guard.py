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
subagent type; useful for testing), --state-dir DIR (default
~/.claude/subagent-guard).

Privacy: handovers contain the subagent's task text and recent notes, so they are
kept in a private per-user directory (0700, owner-checked, never a symlink) and
written as 0600 files via a temp file + atomic rename that never follows symlinks.
Nothing is sent over the network. State older than 14 days is pruned.

It never blocks a tool call, never touches the main conversation's context except
to deliver a relaunch notice, and always exits 0. Python 3.9+, standard library only.
Hook input fields used: agent_id / agent_type (present only inside subagents),
session_id, transcript_path (the parent's transcript; the subagent's is
<dir>/<session_id>/subagents/agent-<agent_id>.jsonl).
"""
import argparse
import glob
import json
import os
import re
import secrets
import stat
import sys
import time

CHUNK_BYTES = 1_000_000
MAX_SCAN_BYTES = 16_000_000
MAX_AGE_SEC = 14 * 86400
DEFAULT_STATE_DIR = os.path.join(os.path.expanduser("~"), ".claude", "subagent-guard")
USAGE_KEYS = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")


def safe(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", s)[:120]


# ---------------------------------------------------------------- private storage
def private_dir(path: str) -> bool:
    """Create (0700) or accept an existing directory only if it is ours and not a symlink."""
    for _attempt in range(2):  # a concurrent prune() may remove an old empty dir mid-call: retry once
        try:
            if not os.path.lexists(path):
                parent = os.path.dirname(path)
                if parent and parent != path and not os.path.lexists(parent):
                    os.makedirs(parent, mode=0o700, exist_ok=True)
                try:
                    os.mkdir(path, 0o700)
                except FileExistsError:
                    pass  # a concurrent hook created it first; the lstat checks below still apply
            st = os.lstat(path)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                return False
            if hasattr(os, "getuid") and st.st_uid != os.getuid():
                return False
            if st.st_mode & 0o077:
                os.chmod(path, 0o700)
            return True
        except FileNotFoundError:
            continue
        except OSError:
            return False
    return False


def write_private(path: str, data: str) -> bool:
    """Atomic 0600 write: O_EXCL|O_NOFOLLOW temp file in the same dir, then os.replace."""
    d = os.path.dirname(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    for _attempt in range(2):  # a concurrent prune() may remove an empty dir under us: retry once
        if not private_dir(d):
            return False
        tmp = os.path.join(d, f".{os.path.basename(path)}.{secrets.token_hex(6)}.tmp")
        try:
            fd = os.open(tmp, flags, 0o600)
            with os.fdopen(fd, "w") as fh:
                fh.write(data)
            os.replace(tmp, path)
            return True
        except FileNotFoundError:
            continue
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            return False
    return False


def read_json(path: str) -> dict:
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            return {}
        with open(path, "r") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


# ---------------------------------------------------------------- transcript reading
def subagent_transcript(hook_in: dict, agent_id: str, sid: str) -> str:
    tp = str(hook_in.get("agent_transcript_path") or "")
    if tp and os.path.isfile(tp):
        return tp
    tp = str(hook_in.get("transcript_path") or "")
    if not tp:
        return ""
    if os.path.basename(tp) == f"agent-{agent_id}.jsonl" and os.path.isfile(tp):
        return tp
    base = os.path.dirname(tp)
    name = f"agent-{agent_id}.jsonl"
    if sid:
        cand = os.path.join(base, sid, "subagents", name)
        if os.path.isfile(cand):
            return cand
    hits = glob.glob(os.path.join(glob.escape(base), "*", "subagents", glob.escape(name)))
    return hits[0] if len(hits) == 1 else ""


def iter_lines_backwards(path: str):
    """Yield complete lines from the end of the file, reading in chunks, up to MAX_SCAN_BYTES."""
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        pos = fh.tell()
        buf = b""
        scanned = 0
        while pos > 0 and scanned < MAX_SCAN_BYTES:
            step = min(CHUNK_BYTES, pos)
            pos -= step
            scanned += step
            fh.seek(pos)
            buf = fh.read(step) + buf
            parts = buf.split(b"\n")
            buf = parts[0]  # may be a partial line; keep for the next chunk
            for raw in reversed(parts[1:]):
                if raw.strip():
                    yield raw.decode("utf-8", "ignore")
        if pos == 0 and buf.strip():
            yield buf.decode("utf-8", "ignore")


def as_dict(x) -> dict:
    return x if isinstance(x, dict) else {}


def context_tokens(path: str) -> int:
    """Context size of the latest real assistant turn (skips synthetic/error/zero records)."""
    for line in iter_lines_backwards(path):
        if '"usage"' not in line or '"assistant"' not in line:
            continue
        try:
            d = as_dict(json.loads(line))
        except ValueError:
            continue
        if d.get("type") != "assistant" or d.get("isApiErrorMessage"):
            continue
        msg = as_dict(d.get("message"))
        if msg.get("model") == "<synthetic>":
            continue
        u = as_dict(msg.get("usage"))
        try:
            total = sum(int(u.get(k) or 0) for k in USAGE_KEYS)
        except (TypeError, ValueError):
            continue
        if total > 0:
            return total
    return 0


def first_task_prompt(path: str) -> str:
    try:
        with open(path, "r", errors="ignore") as fh:
            for line in fh:
                try:
                    d = as_dict(json.loads(line))
                except ValueError:
                    continue
                if d.get("type") != "user":
                    continue
                c = as_dict(d.get("message")).get("content")
                if isinstance(c, str):
                    return c
                if isinstance(c, list):
                    t = "\n".join(str(as_dict(b).get("text") or "") for b in c if as_dict(b).get("type") == "text")
                    if t.strip():
                        return t
    except OSError:
        pass
    return ""


def recent_activity(path: str, n_text: int = 4, n_tools: int = 25):
    texts, tools = [], []
    for line in iter_lines_backwards(path):
        if len(texts) >= n_text and len(tools) >= n_tools:
            break
        try:
            d = as_dict(json.loads(line))
        except ValueError:
            continue
        if d.get("type") != "assistant":
            continue
        content = as_dict(d.get("message")).get("content")
        if not isinstance(content, list):
            continue
        for b in reversed(content):
            b = as_dict(b)
            if b.get("type") == "text" and len(texts) < n_text:
                t = str(b.get("text") or "").strip()
                if t:
                    texts.append(t[:1500])
            elif b.get("type") == "tool_use" and len(tools) < n_tools:
                inp = as_dict(b.get("input"))
                brief = str(inp.get("command") or inp.get("file_path") or inp.get("description")
                            or inp.get("pattern") or "")
                first = brief.splitlines()[0][:160] if brief else ""
                tools.append(f"{b.get('name')}: {first}")
    return list(reversed(texts)), list(reversed(tools))


def auto_handover_text(transcript: str, agent_id: str, agent_type: str, ctx: int) -> str:
    try:
        task = first_task_prompt(transcript)
        texts, tools = recent_activity(transcript)
    except Exception:
        task, texts, tools = "", [], []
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
    return "\n\n".join(parts) + "\n"


# ---------------------------------------------------------------- housekeeping
def prune(state_dir: str) -> None:
    now = time.time()
    for root, dirs, files in os.walk(state_dir, topdown=False, followlinks=False):
        for name in files:
            p = os.path.join(root, name)
            try:
                if now - os.lstat(p).st_mtime > MAX_AGE_SEC:
                    os.unlink(p)
            except OSError:
                pass
        if root != state_dir:
            try:
                # Only old, empty dirs: a fresh empty dir may be one a concurrent hook has just
                # created and is about to write into (Gemini R3 P2-1).
                if now - os.lstat(root).st_mtime > MAX_AGE_SEC:
                    os.rmdir(root)  # only succeeds when empty
            except OSError:
                pass


def emit(obj: dict) -> None:
    print(json.dumps(obj))


# ---------------------------------------------------------------- main conversation side
def parent_side(sid: str, state_dir: str) -> None:
    """Deliver relaunch notices for subagents stopped in this session, exactly once each."""
    qdir = os.path.join(state_dir, "relaunch", safe(sid))
    if not os.path.isdir(qdir) or os.path.islink(qdir):
        return
    notes = []
    for f in sorted(glob.glob(os.path.join(glob.escape(qdir), "*.json"))):
        claim = f"{f}.{secrets.token_hex(6)}.claimed"
        try:
            os.replace(f, claim)  # atomic claim: a concurrent hook call cannot also deliver it
        except OSError:
            continue
        rec = read_json(claim)
        try:
            os.unlink(claim)
        except OSError:
            pass
        if not rec.get("agent_id"):
            continue
        notes.append(
            f"- Subagent {rec['agent_id']} ({rec.get('agent_type') or 'unknown type'}, "
            f"\"{rec.get('description') or ''}\") was stopped at ~{int(rec.get('ctx') or 0) // 1000}k tokens. "
            f"Handover: {rec.get('handover')}"
        )
    if notes:
        emit({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": (
            "SUBAGENT CONTEXT GUARD - bloated subagent(s) stopped and handed over:\n" + "\n".join(notes) +
            "\nIf a stopped subagent's work is not finished, start a FRESH agent of the same type with a prompt "
            "like: 'Continue this task. First read the handover at <path>; check git/PR state; do not redo "
            "finished steps.' Do NOT resume the old agent with SendMessage - that reloads its bloated context."
        )}})


# ---------------------------------------------------------------- subagent side
def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--soft", "--threshold", dest="soft", type=int, default=120_000)
    ap.add_argument("--hard", type=int, default=0)
    ap.add_argument("--step", type=int, default=40_000)
    ap.add_argument("--agent-type", default="")
    ap.add_argument("--state-dir", default=DEFAULT_STATE_DIR)
    args = ap.parse_args()
    hard = args.hard or args.soft + 60_000
    try:
        hook_in = json.load(sys.stdin)
    except ValueError:
        return
    if not isinstance(hook_in, dict):
        return
    sid = str(hook_in.get("session_id") or "")
    if not sid:
        return  # cannot scope state or notices without a session
    state_dir = os.path.abspath(args.state_dir)
    if not private_dir(state_dir):
        return

    agent_id = str(hook_in.get("agent_id") or "")
    agent_type = str(hook_in.get("agent_type") or "")
    if not agent_id:
        parent_side(sid, state_dir)
        if secrets.randbelow(50) == 0:
            prune(state_dir)
        return
    if args.agent_type and agent_type != args.agent_type:
        return

    transcript = subagent_transcript(hook_in, agent_id, sid)
    if not transcript:
        return
    ctx = context_tokens(transcript)
    if ctx < args.soft:
        return

    key = f"{safe(sid)}--{safe(agent_id)}"
    handover = os.path.join(state_dir, "handovers", f"{key}.md")
    state_path = os.path.join(state_dir, "state", f"{key}.json")
    state = read_json(state_path)

    if ctx >= hard:
        if state.get("stopped"):
            emit({"continue": False, "stopReason": f"Subagent context guard: stopped at ~{ctx // 1000}k tokens."})
            return
        # Stop first in spirit: everything below is best-effort and cannot prevent the stop.
        try:
            st = os.lstat(handover)
            own = stat.S_ISREG(st.st_mode) and st.st_size > 200 and st.st_mtime >= float(state.get("t0") or 0)
        except OSError:
            own = False
        if not own:
            write_private(handover, auto_handover_text(transcript, agent_id, agent_type, ctx))
        meta_desc = ""
        meta = read_json(transcript[: -len(".jsonl")] + ".meta.json")
        if isinstance(meta.get("description"), str):
            meta_desc = meta["description"]
        write_private(os.path.join(state_dir, "relaunch", safe(sid), f"{safe(agent_id)}.json"), json.dumps(
            {"agent_id": agent_id, "agent_type": agent_type, "description": meta_desc,
             "ctx": ctx, "handover": handover, "own_handover": own, "t": time.time()}))
        state.update(stopped=True, ctx=ctx, t=time.time())
        write_private(state_path, json.dumps(state))
        emit({"continue": False, "stopReason": (
            f"Subagent context guard: context ~{ctx // 1000}k tokens passed the {hard // 1000}k limit. "
            f"Handover saved to {handover}; the parent session will start a fresh agent from it.")})
        return

    band = (ctx - args.soft) // max(args.step, 1)
    if band <= int(state.get("band", -1)):
        return
    state.update(band=band, ctx=ctx, t=time.time())
    state.setdefault("t0", time.time())
    if not write_private(state_path, json.dumps(state)):
        return  # without state we would nudge on every tool call
    private_dir(os.path.dirname(handover))  # so the subagent can write the handover we name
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
