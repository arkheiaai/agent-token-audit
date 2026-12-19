# agent-token-audit

A tiny, zero-dependency, read-only Python script to audit where your **Claude Code** and **Codex** weekly token quotas are actually going.

## Why I built this

I run 20x subscriptions on both Claude Code and Codex (plus local open-weight models) and started hitting my weekly cap in **about a single day**. Before blaming silent rate-limit nerfs, I audited my local `~/.claude` and `~/.codex` session logs over a 7-day window.

I guessed I was burning 2–3 billion tokens/week. The actual number on one laptop alone was **12.7 billion tokens in 7 days**:

- **Codex:** 8.97B tokens across 46,377 turns (**193k avg tokens/turn**)
- **Claude Code:** 3.73B tokens across 13,813 turns (**270k avg tokens/turn**)

Almost none of it was "thinking harder." It was **four silent context multipliers** I had accidentally built into my own workflow:

1. **Immortal multi-week threads:** One Codex session had been alive for 28 days (**1.34 GB** JSONL log, still burning 379M tokens/day). Two Claude threads had been alive 2+ weeks (**288 MB** and **205 MB**) averaging 270k tokens/turn.
2. **A 5.13 MB shared task board markdown file** (~1.28M tokens, including a single 1.17 MB line!) that my startup instructions told every new session to read.
3. **A 391 KB / 5,023-line engineering contract (`DONE.md`)** (~98k tokens) read whole before builds, plus **3.0 MB** of append-only `memory.md` files across scheduled automations.
4. **Raw tool dumps & repeated screenshots:** Hundreds of >10 KB `Read` and shell outputs (250 MB+ in 48h) and 1 MB+ PNGs read repeatedly inside long-lived threads, then re-billed on every subsequent turn.

Even with >97% prompt-cache hit rates, carrying 200k–270k tokens per turn across thousands of tool calls hits you three ways at once:
- **Quota burn:** evaporates a weekly 20x allowance in a day.
- **Speed:** slows every tool turn down (and causes brutal prefill stalls whenever a >5 min pause evicts the KV cache).
- **Signal quality:** stale logs, repeated screenshots, and giant markdown dumps dilute attention ("context rot"), leading to more retries and even slower runs.

## Before vs. After (one laptop, normalised per turn & per day)

Comparing the original 7-day baseline (ending `2026-12-01`) against a 5-day post-cleanup window (`2026-12-02 08:23 UTC` to `2026-12-07 08:23 UTC`, measured with `audit_agent_burn.py --days 5 --monthly-plan-usd 480`):

| Metric | Before (7d to 2026-12-01) | After (5d: 2026-12-02 08:23 -> 2026-12-07 08:23 UTC) | Change |
| :--- | ---: | ---: | ---: |
| **Codex avg context / turn** | 193.4k | 72.5k | **-63%** |
| **Codex daily burn** | 1.28B / day | 445.5M / day | **-65%** |
| **Claude Code avg context / turn** | 270.1k | 148.4k *(130.1k last 24h)* | **-45%** |
| **Shared task board (`BOARD.md`)** | 5.13 MB | 106.1 KB | **-98%** |
| **Automation `memory.md` total** | 3.0 MB | 54.0 KB | **-98%** |
| **Codex flagship share (`gpt-6.2-astra`)** | 93% *(48h audit, 4 Dec)* | 28.7% *(last 24h to 2026-12-07 08:23 UTC)* | **-64 pts** |

*(On Claude Code, daily turn volume grew ~3x once leaner turns stopped stalling out.)*

Over that exact 5-day post-cleanup window (`6,549.7M` tokens, >97% prompt-cached), standard short-context public API list prices work out to **$2,646.76** (**$3,705/week**, or **$15,881/month** run-rate) compared with **~$480/month** in combined flat 20x subscriptions (**~33x below public API list prices**). This compares local token logs against published API list rates only; it does not establish provider internal compute economics.

## New in v2: Compaction vs. Fresh-Restart Tax (and Non-Blocking Claude Code Hook)

After running a full follow-on 7-day window (`2026-12-07 11:23 UTC` to `2026-12-14 11:23 UTC` — total burn down **-52%** from baseline: `12.70B -> 6.10B`, `$2,474/week` conservative cached list cost), I added `[Compaction vs. Fresh-Restart Tax]` to `audit_agent_burn.py` to measure what actually happens when you keep auto-compacting instead of rotating to a fresh session with a short `<=15-line` handover:

| Metric (7d to 2026-12-14, 1 laptop) | Claude Code (`47` main sessions) | Codex (`359` main sessions) |
| :--- | ---: | ---: |
| **Fresh / short (`<=150` turns)** | 101.3k tok/turn | 56.9k tok/turn |
| **Long (`>500` turns)** | 230.8k tok/turn | 73.9k tok/turn |
| **Turns after compaction #2+** | **229.4k** (`4,464` turns) | **73.9k** (`30,100` turns) |
| **Compaction tax vs. fresh** | **2.26x** (`-56%` by restarting) | **1.30x** (`-23%` by restarting) |
| **Extra tokens burned past compaction #2** | **~571.8M** | **~511.3M** |
| **Compactions detected** | 53 *(worst threads: 14 each)* | 685 *(worst threads: 62–110 each)* |

Claude Code and Codex compact very differently: Claude leaves a high post-compaction floor (`2.26x` heavier per turn), whereas Codex holds a tighter token floor (`1.30x`) by lossy-compacting single long threads 60–110 times. Together, staying past compaction #2 burned **~1.08B extra tokens** in one week.

### Optional drop-in fix: `claude_compaction_guard.py` (non-blocking Claude Code `/clear`-and-go hook)

Measuring the leak doesn't stop it, and hard turn-cap blockers that reject prompts at 2 AM are worse than the burn they try to fix. [`claude_compaction_guard.py`](./claude_compaction_guard.py) is a tiny, zero-dependency, **strictly non-blocking** Claude Code hook (`PreCompact` + `SessionStart` on `compact` and `clear`):

- Always exits `0` — **never** blocks prompts, rejects work, or stalls overnight runs.
- Tracks compactions per `session_id` in your OS temp directory (never reads prompts or code; zero network calls).
- Once a session reaches `--threshold` (default `2`, or `1` to nudge right at the first compaction), it shows a visible `=== ROTATE SESSION ===` banner and tells Claude to finish its current atomic step and write a `<=15-line` handover to a per-directory temp file (never dirties your git repo) containing: current state + files/SHA, **exact test command & current failures**, **what we tried that failed & why**, and the immediate next step.
- When you simply type **`/clear`**, the `SessionStart` (`matcher: "clear"`) hook automatically injects that handover straight into your brand-new empty session and atomically consumes it (one-shot, scoped per working directory so it never bleeds across projects or repeats on later unrelated `/clear`s). No `/exit`, no manual copy-paste.

*(Community credits: `/clear` auto-load pattern via `u/Feeling_Swimmer3270`, exact test-command + failure state via `u/Emergency-Rock-7066`, and ruled-out dead ends via `u/AgentYurt`.)*

Add to `~/.claude/settings.json` (adjust the script path and `--threshold 1` or `2`):

```json
{
  "hooks": {
    "PreCompact": [
      {
        "matcher": "",
        "hooks": [
          {
            "type": "command",
            "command": "python3 /path/to/claude_compaction_guard.py --event precompact --threshold 1",
            "timeout": 5
          }
        ]
      }
    ],
    "SessionStart": [
      {
        "matcher": "compact",
        "hooks": [
          {
            "type": "command",
            "command": "python3 /path/to/claude_compaction_guard.py --event postcompact --threshold 1",
            "timeout": 5
          }
        ]
      },
      {
        "matcher": "clear",
        "hooks": [
          {
            "type": "command",
            "command": "python3 /path/to/claude_compaction_guard.py --event onclear",
            "timeout": 5
          }
        ]
      }
    ]
  }
}
```

### New in v3: subagents get the same treatment (`claude_subagent_context_guard.py`)

The compaction guard only rotates the **main** conversation. Subagents never got that. They run on large-context models, their auto-compact point is very late, and in practice they just keep growing, with every turn re-reading everything. One 7-day window on one laptop: **58 subagents, ~280M tokens, 34 of them past 100k context, the largest at 356k**, and almost none ever compacted.

Making subagents default to a cheaper model helps the price per token but not the bloat. [`claude_subagent_context_guard.py`](./claude_subagent_context_guard.py) gives every subagent the same *hand over, start fresh* cycle as the main window. It is a single `PostToolUse` hook, uses only the standard library, and always exits `0`:

1. **Soft limit (default 120k context tokens).** The subagent is told to finish the step it is on, save or push its work, and write a short handover (goal, what is done with paths/SHAs, what it ran, dead ends, next steps) to a handover file the hook names. Then it returns its report. If it keeps going, the reminder repeats every `--step` tokens (default 40k).
2. **Hard limit (default soft + 60k).** If the subagent is still running, the hook writes an automatic handover from the subagent's own transcript, unless the subagent already wrote one. The automatic handover holds the original task, its latest notes and its recent tool calls. The hook then stops **that subagent only** (`continue: false`). The main session keeps going.
3. **Relaunch.** On the main session's next tool call, the same hook says which subagent was stopped and where its handover is. It tells Claude to start a **fresh** agent from the handover, and not to resume the old one, since resuming reloads the bloated context.

The hook works out where it is running from the `agent_id` field Claude Code puts in hook input inside subagents. A user-level install therefore covers every subagent (and in-process teammate) in every project. In the main conversation it only delivers relaunch notices.

Add to `~/.claude/settings.json` (merge with any existing `PostToolUse` hooks):

```json
{
  "hooks": {
    "PostToolUse": [
      {
        "matcher": "*",
        "hooks": [
          {
            "type": "command",
            "command": "python3 /path/to/claude_subagent_context_guard.py --soft 120000 --hard 180000",
            "timeout": 10
          }
        ]
      }
    ]
  },
  "env": { "CLAUDE_CODE_SUBAGENT_MODEL": "sonnet" }
}
```

The `env` line is optional. It makes subagents that don't name a model run on Sonnet, while an explicit model on the Agent call still wins. To watch the full stop-and-relaunch cycle once, add a second, temporary hook entry with `--agent-type Explore --soft 1000 --hard 1000 --state-dir /tmp/guard-trial`, run one throwaway Explore subagent, then **remove that entry** (otherwise every Explore agent, including the relaunched one, is stopped at once). Tests: `python3 -m unittest -v test_claude_subagent_context_guard`.

Unlike the compaction guard, this hook **reads the subagent's local transcript**. It reads the end of the file to get the current context size. Only at the hard limit does it also read the task and recent notes to write the handover. Handovers contain that task text, so they are kept in a private per-user folder, `~/.claude/subagent-guard/`. The folder is mode 0700 and owner-checked, and the hook refuses to use it if it is a symlink. Files are written as 0600, via a temp file and an atomic rename that never follows symlinks. Nothing is sent anywhere, and state older than 14 days is pruned.

Side note from the same audit: an empty subagent already starts at roughly **57k tokens** (system prompt, `CLAUDE.md`, memory index), before doing anything. Spawning one for a two-line job costs more than doing the job in the main session.

### What `audit_agent_burn.py` does NOT do

- Does not read, log, or transmit prompt text, code, or secrets (zero network calls, strictly read-only).
- Does not model `>272k` long-context API surcharges or 1-hour cache-write multipliers (so API list estimates are a conservative lower bound).
- Does not measure code quality, test pass rates, or provider internal margins.

## Quick start

Requires Python 3.9+. Standard library only. Strictly read-only, zero network calls, and never prints prompt text or secrets.

```bash
python3 audit_agent_burn.py
```

Optional flags:

```bash
# Audit last 3 days and scan your main repos directory for oversized AGENTS.md / CLAUDE.md / BOARD.md files
python3 audit_agent_burn.py --days 3 --scan-dir ~/code --top 10

# Compare estimated API list cost against your combined monthly flat subscription spend (USD)
python3 audit_agent_burn.py --days 7 --monthly-plan-usd 400

# Hide API cost estimates or exclude archived Codex sessions
python3 audit_agent_burn.py --no-api-cost --no-archived
```

### What it checks

- `~/.claude/projects/**/*.jsonl` — timestamp-exact token burn, cache-hit %, per-model breakdown (with estimated public API list cost), avg context/turn, top sessions (with log size to spot immortal threads), and tool results `>= 10 KB`
- `~/.codex/sessions/**/*.jsonl` and `~/.codex/archived_sessions/**/*.jsonl` — timestamp-exact token burn (including retired/archived threads so Before/After audits stay accurate), cache-hit %, per-model breakdown (including `gpt-6.3-astra` and `sol` tiers), avg context/turn, top sessions, and tool outputs `>= 10 KB`
- **Compaction vs. Fresh-Restart Tax** — compares fresh/short (`<=150` turns), medium, long, and post-compaction (`#2+`) turns per CLI, quantifies extra tokens burned past compaction #2, and flags compaction-thrashing threads (`>=5` compactions)
- **API-equivalent cost summary** — conservative lower-bound estimate using standard short-context public API list prices with prompt caching (excludes `> 272k` long-context surcharges and 1-hour cache-write multipliers); pass `--monthly-plan-usd` to see your API-to-subscription multiplier
- `~/.codex/automations/*/memory.md` — active vs. paused automations and bloated append-only memory files
- Oversized `AGENTS.md`, `CLAUDE.md`, `DONE.md`, `BOARD.md`, and `MEMORY.md` files in `~` and `--scan-dir`

## The fix: drop-in context hygiene rules

See [`CONTEXT-HYGIENE.md`](./CONTEXT-HYGIENE.md) for the 7-rule block I added to my `AGENTS.md` and `CLAUDE.md` files to treat the context window as working memory instead of a filing cabinet:

1. Never load large task/board files whole (grep the item ID; archive history to linked files)
2. Maintain a short line-range index for large spec/contract docs instead of reading 5,000 lines cold
3. Cap verbose shell/test outputs entering context (`| tail -n 80`, `--tb=short`, or redirect to file)
4. Inspect screenshots/large artifacts in short disposable sessions rather than pinning them in long threads
5. Retire multi-day threads (handover note + fresh session or `/compact` around ~100k context)
6. Rotate scheduled automation `memory.md` files to a rolling `< 10 KB` window
7. Bound parallel subagent fan-out with exact file paths and line ranges

## License

MIT

---

*Built while running multi-agent engineering workflows at [Arkheia](https://arkheia.ai/detection/developers/): early-beta risk alerts for coding agents (starting with DeepSeek V4.1 Flash via MCP or API proxy).*
