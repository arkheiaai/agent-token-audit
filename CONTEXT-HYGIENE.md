## Context Hygiene & On-Demand Reading

The context window is working memory, not a filing cabinet. Read on demand; never load whole reference files or raw command dumps when a targeted slice will do.

1. **Never load large tracking or board files whole.** Locate the target item with `rg -n '<ID>' <file>` and read or edit only the matching slice. Keep active lines compact (under ~1,500 chars: current state, latest commit/verdict, next action) and link verbose history to a separate archive or per-item log.
2. **Never load large spec/contract files whole.** Maintain a short index file (<=150 lines) mapping section headings to line ranges. Read the index first, then fetch only the line range that applies to the current task.
3. **Cap every tool output entering context.** Pipe verbose test, build, log, git, or JSON commands through a filter (`| tail -n 80`, `--tb=short`, `jq`, or redirect full stdout to a scratch file and inspect only failures/summary lines). Avoid dumping >10 KB of raw stdout into chat unless diagnosing a specific failure slice.
4. **Never keep large artifacts or screenshots pinned in long threads.** Inspect screenshots or multi-MB files in a short disposable session (or compact immediately after extracting findings). Do not re-read the same PNG or large file repeatedly in one thread.
5. **No immortal threads.** Start a fresh session per distinct task or PR review. When a thread crosses ~100k context or finishes a milestone, write a 10-line handover note (file paths, commit SHA, next step) and start fresh (or `/compact`) instead of carrying 200k+ tokens across days.
6. **Keep scheduled/automation memory bounded.** Cap any recurring automation's `memory.md` at ~10 KB (rolling last 10 runs) and rotate older entries into an archive file.
7. **Bound subagent fan-out.** Do not spawn parallel subagents that each cold-read the same large files from scratch. Pass exact file paths, line ranges, and diff hashes in the subagent brief; keep subagents short-lived.
