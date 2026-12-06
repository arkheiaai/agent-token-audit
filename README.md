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

Comparing the original 7-day baseline (ending 1 Dec) against a clean 4-day post-cleanup window (2–6 Dec, measured with `audit_agent_burn.py --days 4 --monthly-plan-usd 480`):

| Metric | Before (7d to 1 Dec) | After (4d, 2–6 Dec) | Change |
| :--- | ---: | ---: | ---: |
| **Codex avg context / turn** | 193.4k | 71.6k | **-63%** |
| **Codex daily burn** | 1.28B / day | 473M / day | **-63%** |
| **Claude Code avg context / turn** | 270.1k | 150.1k | **-44%** |
| **Shared task board (`BOARD.md`)** | 5.13 MB | 106 KB | **-98%** |
| **Automation `memory.md` total** | 3.0 MB | 53.6 KB | **-98%** |
| **Codex flagship share (`gpt-6.2-astra`)** | 93% *(4 Dec 48h)* | 22.8% *(last 24h)* | **-70 pts** |

*(On Claude Code, daily turn volume actually grew 3.3x once leaner turns stopped stalling out.)*

Even after cutting context bloat roughly in half and with >97% prompt caching, the 4-day post-cleanup workload still priced out at **$2,355 ($4,121/week, or $17,663/month)** at conservative short-context public API list rates against **~$480/month** in combined flat 20x subscriptions (~37x spread, excluding >272k long-context surcharges).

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

- `~/.claude/projects/**/*.jsonl` — timestamp-exact token burn, per-model breakdown (with estimated public API list cost), avg context/turn, top sessions (with log size to spot immortal threads), and tool results `>= 10 KB`
- `~/.codex/sessions/**/*.jsonl` and `~/.codex/archived_sessions/**/*.jsonl` — timestamp-exact token burn (including retired/archived threads so Before/After audits stay accurate), per-model breakdown, avg context/turn, top sessions, and tool outputs `>= 10 KB`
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
