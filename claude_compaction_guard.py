#!/usr/bin/env python3
"""
claude_compaction_guard.py — Non-blocking Claude Code compaction-hygiene hook.

Tracks how many times a Claude Code session has auto-compacted.
- Compaction #1: silent pass-through.
- Compaction #2+ (default --threshold 2): displays a terminal heads-up banner and
  nudges Claude (via SessionStart matcher="compact") to wrap up its current step,
  write a <=15-line handover, and remind the user to rotate to a fresh session.

Strictly non-blocking (always exits 0; never rejects prompts or stalls overnight runs).
Zero dependencies (Python 3.9+ stdlib only). Zero network calls. Never reads prompt text.
"""

import argparse
import json
import os
import re
import sys
import tempfile
import time

STATE_DIR = os.path.join(tempfile.gettempdir(), "claude-compaction-guard")
SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def safe_session_id(raw_id: str) -> str:
    cleaned = SAFE_ID_RE.sub("_", (raw_id or "").strip())[:96]
    return cleaned or "default"


def state_path(sid: str) -> str:
    return os.path.join(STATE_DIR, f"{sid}.json")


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
            if not fn.endswith(".json"):
                continue
            fp = os.path.join(STATE_DIR, fn)
            try:
                if now - os.path.getmtime(fp) > max_age_sec:
                    os.remove(fp)
            except OSError:
                pass
    except Exception:
        pass


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Non-blocking Claude Code compaction-hygiene hook."
    )
    parser.add_argument(
        "--event",
        choices=("precompact", "postcompact"),
        required=True,
        help="Hook lifecycle phase: precompact (PreCompact) or postcompact (SessionStart matcher=compact).",
    )
    parser.add_argument(
        "--threshold",
        type=int,
        default=2,
        help="Compaction count at which to remind user and Claude to rotate (default: 2).",
    )
    args = parser.parse_args()

    try:
        raw = sys.stdin.read()
        hook_in = json.loads(raw) if raw.strip() else {}
        if not isinstance(hook_in, dict):
            hook_in = {}
    except Exception:
        hook_in = {}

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
                    "Wrap up this step, grab a <=15-line handover, and start a fresh session."
                )
            }
            print(json.dumps(out))
        return

    # postcompact (SessionStart with matcher="compact")
    count = read_count(path)
    if count == 0:
        count = 1
        write_count(path, count)

    if count >= args.threshold:
        times_word = "time" if count == 1 else "times"
        out = {
            "systemMessage": (
                f"=== ROTATE SESSION (Compaction #{count}) === "
                "Finish this step, copy the handover one-liner below, and open a fresh session."
            ),
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": (
                    f"[Compaction Hygiene Reminder] This session has now compacted {count} {times_word}. "
                    "Do NOT refuse work or stop mid-step, but as soon as the current atomic task completes: "
                    "(1) write a concise <=15-line handover file (current state, exact file paths + commit SHA, "
                    "dead ends already ruled out, and the immediate next step), and "
                    "(2) end your reply with a clearly visible block so the user does not miss it in a busy terminal:\n"
                    "=== ROTATE SESSION (Compaction #" + str(count) + ") ===\n"
                    "Handover saved: <exact-path>\n"
                    "Paste into a fresh session: Read <exact-path> and continue."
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
