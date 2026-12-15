#!/usr/bin/env python3
"""
claude_compaction_guard.py — Non-blocking Claude Code compaction-hygiene & /clear auto-handover hook.

Lifecycle:
1. PreCompact (--event precompact):
   Increments per-session compaction count; displays a terminal heads-up banner once count >= --threshold.
2. SessionStart matcher="compact" (--event postcompact):
   Once count >= --threshold, tells Claude to finish its current atomic step, write a <=15-line handover
   (current state, files + SHA, exact test command + current failures, what failed & why, next step)
   to a per-directory temp file, and display a visible === ROTATE SESSION === block telling the user
   to simply type `/clear`.
3. SessionStart matcher="clear" (--event onclear):
   When the user runs `/clear` in that same directory, atomically consumes (one-shot) the pending
   handover file and injects it straight into the brand-new empty session context. No copy-paste,
   no /exit, no dirty git working tree, and zero cross-project bleed.

Strictly non-blocking (always exits 0; never rejects prompts or stalls overnight runs).
Zero dependencies (Python 3.9+ stdlib only). Zero network calls. Never reads prompt text.
"""

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import time

STATE_DIR = os.path.join(tempfile.gettempdir(), "claude-compaction-guard")
SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_.-]+")
MAX_HANDOVER_BYTES = 6144
MAX_HANDOVER_AGE_SEC = 24 * 3600


def safe_session_id(raw_id: str) -> str:
    cleaned = SAFE_ID_RE.sub("_", (raw_id or "").strip())[:96]
    return cleaned or "default"


def state_path(sid: str) -> str:
    return os.path.join(STATE_DIR, f"{sid}.json")


def handover_path_for_cwd(raw_cwd: str) -> str:
    cwd = os.path.realpath((raw_cwd or "").strip() or os.getcwd())
    digest = hashlib.sha256(cwd.encode("utf-8")).hexdigest()[:12]
    return os.path.join(STATE_DIR, f"handover-{digest}.md")


def read_count(path: str) -> int:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return int(data.get("count", 0))
    except Exception:
        return 0


def write_count(path: str, count: int) -> None:
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    payload = {"count": count, "updated_at": int(time.time())}
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f)
    os.replace(tmp, path)


def prune_old_state(max_age_sec: int = 14 * 86400) -> None:
    try:
        if not os.path.isdir(STATE_DIR):
            return
        now = time.time()
        for fn in os.listdir(STATE_DIR):
            if not (fn.endswith(".json") or fn.endswith(".md")):
                continue
            fp = os.path.join(STATE_DIR, fn)
            try:
                if now - os.path.getmtime(fp) > max_age_sec:
                    os.remove(fp)
            except OSError:
                pass
    except Exception:
        pass


def consume_handover(hpath: str) -> str:
    if not os.path.isfile(hpath):
        return ""
    try:
        if time.time() - os.path.getmtime(hpath) > MAX_HANDOVER_AGE_SEC:
            return ""
        consumed = f"{hpath}.consumed.{int(time.time())}.{os.getpid()}.md"
        os.replace(hpath, consumed)
        with open(consumed, "r", encoding="utf-8", errors="replace") as f:
            text = f.read(MAX_HANDOVER_BYTES).strip()
        return text
    except OSError:
        return ""


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Non-blocking Claude Code compaction-hygiene & /clear auto-handover hook."
    )
    parser.add_argument(
        "--event",
        choices=("precompact", "postcompact", "onclear"),
        required=True,
        help="Hook phase: precompact (PreCompact), postcompact (SessionStart compact), or onclear (SessionStart clear).",
    )
    parser.add_argument(
        "--threshold",
        type=int,
        default=2,
        help="Compaction count at which to nudge handover & /clear rotation (default: 2).",
    )
    args = parser.parse_args()

    try:
        raw = sys.stdin.read()
        hook_in = json.loads(raw) if raw.strip() else {}
        if not isinstance(hook_in, dict):
            hook_in = {}
    except Exception:
        hook_in = {}

    raw_cwd = str(hook_in.get("cwd") or "")
    hpath = handover_path_for_cwd(raw_cwd)

    if args.event == "onclear":
        prune_old_state()
        handover_text = consume_handover(hpath)
        if not handover_text:
            return
        out = {
            "systemMessage": (
                "=== HANDOVER LOADED === "
                "Fresh session primed automatically from <=15-line handover — ready to continue."
            ),
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": (
                    "[Auto-Loaded Handover from Previous Session]\n"
                    f"{handover_text}\n\n"
                    "Continue cleanly from this handover. Briefly confirm the next step and proceed."
                ),
            },
        }
        print(json.dumps(out))
        return

    raw_sid = str(hook_in.get("session_id") or "").strip()
    if not raw_sid:
        return
    sid = safe_session_id(raw_sid)
    path = state_path(sid)

    if args.event == "precompact":
        prune_old_state()
        count = read_count(path) + 1
        write_count(path, count)
        if count >= args.threshold:
            out = {
                "systemMessage": (
                    f"=== ROTATE SESSION (Compaction #{count}) === "
                    "Avg context roughly doubles past early compactions. "
                    "Wrap up this step, let Claude save the <=15-line handover, then type /clear."
                )
            }
            print(json.dumps(out))
        return

    # postcompact (SessionStart with matcher="compact")
    os.makedirs(STATE_DIR, exist_ok=True)
    count = read_count(path)
    if count == 0:
        count = 1
        write_count(path, count)

    if count >= args.threshold:
        times_word = "time" if count == 1 else "times"
        out = {
            "systemMessage": (
                f"=== ROTATE SESSION (Compaction #{count}) === "
                "Finish this step, then simply type /clear — the handover will auto-load."
            ),
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": (
                    f"[Compaction Hygiene Reminder] This session has now compacted {count} {times_word}. "
                    "Do NOT refuse work or stop mid-step, but as soon as the current atomic task completes:\n"
                    f"(1) Write a concise <=15-line handover to `{hpath}` containing ONLY:\n"
                    "    - Current state & exact file paths + commit SHA\n"
                    "    - Exact test/verification command and any current failing checks\n"
                    "    - What we tried that failed and why (dead ends already ruled out)\n"
                    "    - The immediate next step\n"
                    "(2) End your reply with this clearly visible block:\n"
                    f"=== ROTATE SESSION (Compaction #{count}) ===\n"
                    f"Handover saved: {hpath}\n"
                    "Type `/clear` now — your fresh session will auto-load this handover."
                ),
            },
        }
        print(json.dumps(out))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    sys.exit(0)
