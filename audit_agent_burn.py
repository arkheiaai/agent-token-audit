#!/usr/bin/env python3
"""
audit_agent_burn.py — Read-only local token, model-mix & API-equivalent burn auditor for Claude Code and Codex.

Zero dependencies (Python 3.9+ stdlib only). Strictly read-only. Zero network calls.
Never prints prompt text, secrets, or message contents — only counts, byte sizes, model totals, and paths.

Usage:
    python3 audit_agent_burn.py
    python3 audit_agent_burn.py --days 7 --scan-dir ~/code --top 8
    python3 audit_agent_burn.py --days 5 --monthly-plan-usd 400
"""

import argparse
import datetime
import glob
import json
import os
import sys
from collections import defaultdict


# Standard short-context public API list prices (USD per 1M tokens):
#   (uncached_input, cache_write_5m, cache_read, output)
# Ordered longest/most-specific prefix first. Conservative lower bound:
# excludes long-context (>272k) surcharges and 1-hour cache-write multipliers.
MODEL_RATES_USD_PER_1M = (
    # Anthropic Claude 5.x
    ("claude-fable-5", (8.00, 10.00, 0.20, 40.00)),
    ("claude-opus-5", (4.00, 5.00, 0.20, 20.00)),
    ("claude-sonnet-5", (2.00, 2.50, 0.10, 10.00)),
    ("claude-haiku-5", (0.10, 0.125, 0.01, 0.50)),
    # Anthropic Claude 4.x
    ("claude-opus-4-6", (5.00, 6.25, 0.50, 25.00)),
    ("claude-opus-4-5", (5.00, 6.25, 0.50, 25.00)),
    ("claude-opus-4", (15.00, 18.75, 1.50, 75.00)),
    ("claude-sonnet-4", (3.00, 3.75, 0.30, 15.00)),
    ("claude-haiku-4", (1.00, 1.25, 0.10, 5.00)),
    # OpenAI GPT-6 / Codex
    ("gpt-6.2-astra", (8.00, 8.00, 0.40, 40.00)),
    ("gpt-6-astra", (10.00, 10.00, 1.00, 50.00)),
    ("gpt-6.2-sol", (2.00, 2.00, 0.10, 10.00)),
    ("gpt-6.1-sol", (2.00, 2.00, 0.10, 10.00)),
    ("gpt-6-sol", (2.00, 2.00, 0.20, 10.00)),
    # OpenAI GPT-5 / Codex
    ("gpt-5.4", (2.50, 2.50, 0.25, 15.00)),
    ("gpt-5.2", (1.75, 1.75, 0.175, 14.00)),
    ("gpt-5", (1.25, 1.25, 0.125, 10.00)),
)


def lookup_model_rate(model_name: str):
    m = (model_name or "").strip().lower()
    if "/" in m:
        m = m.rsplit("/", 1)[-1]
    for prefix, rates in MODEL_RATES_USD_PER_1M:
        if m.startswith(prefix):
            return rates
    return None


def estimate_claude_model_usd(model_name: str, stats: dict):
    rates = lookup_model_rate(model_name)
    if rates is None:
        return None
    r_in, r_cw, r_cr, r_out = rates
    return (
        stats.get("in", 0) * r_in
        + stats.get("cw", 0) * r_cw
        + stats.get("cr", 0) * r_cr
        + stats.get("out", 0) * r_out
    ) / 1e6


def estimate_codex_model_usd(model_name: str, stats: dict):
    rates = lookup_model_rate(model_name)
    if rates is None:
        return None
    r_in, _r_cw, r_cr, r_out = rates
    return (
        stats.get("unc", 0) * r_in
        + stats.get("cr", 0) * r_cr
        + stats.get("out", 0) * r_out
    ) / 1e6


def fmt_usd(val) -> str:
    if val is None:
        return "   n/a"
    return f"${val:,.2f}"


def home_short(path: str) -> str:
    home = os.path.expanduser("~")
    if path.startswith(home):
        return "~" + path[len(home):]
    return path


def audit_instruction_files(scan_dirs):
    target_names = {
        "AGENTS.md",
        "CLAUDE.md",
        "DONE.md",
        "BOARD.md",
        "MEMORY.md",
        "COPILOT-INSTRUCTIONS.md",
    }
    candidates = [
        os.path.expanduser("~/AGENTS.md"),
        os.path.expanduser("~/CLAUDE.md"),
        os.path.expanduser("~/.claude/CLAUDE.md"),
        os.path.expanduser("~/.claude/DONE.md"),
        os.path.expanduser("~/.codex/AGENTS.md"),
    ]
    found = set()
    for p in candidates:
        if os.path.isfile(p):
            found.add(os.path.realpath(p))

    skip_dirs = {
        ".git",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".next",
        "dist",
        "build",
        ".temporary-worktrees",
    }
    for base in scan_dirs:
        base_exp = os.path.expanduser(base)
        if not os.path.isdir(base_exp):
            continue
        base_depth = base_exp.rstrip(os.sep).count(os.sep)
        for root, dirs, files in os.walk(base_exp):
            depth = root.rstrip(os.sep).count(os.sep) - base_depth
            dirs[:] = [
                d for d in dirs if not d.startswith(".") and d not in skip_dirs
            ]
            if depth >= 3:
                dirs[:] = []
            for fn in files:
                if fn in target_names:
                    found.add(os.path.realpath(os.path.join(root, fn)))

    rows = []
    for p in found:
        try:
            sz = os.path.getsize(p)
            with open(p, "rb") as fh:
                lines = sum(1 for _ in fh)
            rows.append((sz, lines, home_short(p)))
        except OSError:
            pass

    rows.sort(reverse=True)
    return rows


def audit_codex_automations():
    auto_dir = os.path.expanduser("~/.codex/automations")
    rows = []
    if not os.path.isdir(auto_dir):
        return rows
    for toml_path in sorted(glob.glob(os.path.join(auto_dir, "*", "automation.toml"))):
        name = os.path.basename(os.path.dirname(toml_path))
        status = "unknown"
        try:
            with open(toml_path, "r", errors="replace") as f:
                for line in f:
                    s = line.strip()
                    if s.startswith("status"):
                        status = s.split("=", 1)[1].strip().strip('"').strip("'")
                        break
        except OSError:
            pass
        mem = os.path.join(os.path.dirname(toml_path), "memory.md")
        msz = os.path.getsize(mem) if os.path.isfile(mem) else 0
        rows.append((msz, status, name))
    rows.sort(reverse=True)
    return rows


def audit_claude(cutoff_iso: str, cutoff_ts: float, top_n: int):
    proj_root = os.path.expanduser("~/.claude/projects")
    totals = defaultdict(int)
    by_model = defaultdict(lambda: defaultdict(int))
    by_session = defaultdict(lambda: defaultdict(int))
    large_tools = defaultdict(lambda: [0, 0])
    files_scanned = 0

    if not os.path.isdir(proj_root):
        return None

    for root, _, files in os.walk(proj_root):
        for fn in files:
            if not fn.endswith(".jsonl"):
                continue
            fp = os.path.join(root, fn)
            try:
                st = os.stat(fp)
            except OSError:
                continue
            if st.st_mtime < cutoff_ts:
                continue
            files_scanned += 1
            rel = os.path.relpath(fp, proj_root)
            seen_ids = set()
            tool_id_to_name = {}
            try:
                with open(fp, "r", errors="replace") as f:
                    for line in f:
                        if '"usage"' not in line and '"tool_use"' not in line and '"tool_result"' not in line:
                            continue
                        try:
                            obj = json.loads(line)
                        except Exception:
                            continue
                        ts = obj.get("timestamp") or ""
                        msg = obj.get("message") or {}

                        content = msg.get("content")
                        if isinstance(content, list):
                            for blk in content:
                                if not isinstance(blk, dict):
                                    continue
                                bt = blk.get("type")
                                if bt == "tool_use":
                                    tool_id_to_name[blk.get("id")] = blk.get("name", "unknown")
                                elif bt == "tool_result" and ts and ts >= cutoff_iso:
                                    tname = tool_id_to_name.get(blk.get("tool_use_id"), "unknown")
                                    bc = blk.get("content")
                                    sz = (
                                        len(bc)
                                        if isinstance(bc, str)
                                        else len(json.dumps(bc))
                                        if bc is not None
                                        else 0
                                    )
                                    if sz >= 10_000:
                                        large_tools[tname][0] += 1
                                        large_tools[tname][1] += sz

                        if not ts or ts < cutoff_iso:
                            continue

                        u = msg.get("usage")
                        if not isinstance(u, dict):
                            continue
                        mid = msg.get("id")
                        if mid:
                            if mid in seen_ids:
                                continue
                            seen_ids.add(mid)
                        model = msg.get("model", "unknown")
                        inp = u.get("input_tokens") or 0
                        cw = u.get("cache_creation_input_tokens") or 0
                        cr = u.get("cache_read_input_tokens") or 0
                        out = u.get("output_tokens") or 0
                        tot = inp + cw + cr + out
                        for k, v in (
                            ("tot", tot),
                            ("in", inp),
                            ("cw", cw),
                            ("cr", cr),
                            ("out", out),
                            ("turns", 1),
                        ):
                            totals[k] += v
                            by_model[model][k] += v
                            by_session[rel][k] += v
                        by_session[rel]["file_bytes"] = st.st_size
            except OSError:
                pass

    top_sessions = sorted(
        by_session.items(), key=lambda x: -x[1]["tot"]
    )[:top_n]
    return {
        "files": files_scanned,
        "totals": totals,
        "by_model": by_model,
        "top_sessions": top_sessions,
        "large_tools": sorted(large_tools.items(), key=lambda x: -x[1][1])[:top_n],
    }


def audit_codex(cutoff_iso: str, cutoff_ts: float, top_n: int, include_archived: bool = True):
    roots = [("active", os.path.expanduser("~/.codex/sessions"))]
    if include_archived:
        roots.append(("archived", os.path.expanduser("~/.codex/archived_sessions")))
    existing_roots = [(tag, path) for tag, path in roots if os.path.isdir(path)]
    if not existing_roots:
        return None

    totals = defaultdict(int)
    by_model = defaultdict(lambda: defaultdict(int))
    by_session = defaultdict(lambda: defaultdict(int))
    large_outputs = [0, 0]
    files_scanned = 0
    archived_scanned = 0
    seen_basenames = set()

    for tag, sess_root in existing_roots:
        for root, _, files in os.walk(sess_root):
            for fn in files:
                if not fn.endswith(".jsonl"):
                    continue
                if fn in seen_basenames:
                    continue
                fp = os.path.join(root, fn)
                try:
                    st = os.stat(fp)
                except OSError:
                    continue
                if st.st_mtime < cutoff_ts:
                    continue
                seen_basenames.add(fn)
                files_scanned += 1
                if tag == "archived":
                    archived_scanned += 1
                rel = os.path.relpath(fp, sess_root)
                if tag == "archived":
                    rel = f"[archived] {rel}"
                cur_model = "unknown"
                last_sig = None
                try:
                    with open(fp, "r", errors="replace") as f:
                        for line in f:
                            if '"function_call_output"' in line and len(line) >= 10_000:
                                try:
                                    obj = json.loads(line)
                                    ts = obj.get("timestamp") or ""
                                    if not ts or ts >= cutoff_iso:
                                        large_outputs[0] += 1
                                        large_outputs[1] += len(line)
                                except Exception:
                                    pass
                                continue
                            if '"turn_context"' in line and '"model"' in line:
                                try:
                                    obj = json.loads(line)
                                    m = (obj.get("payload") or {}).get("model")
                                    if m:
                                        cur_model = m
                                except Exception:
                                    pass
                                continue
                            if '"token_count"' not in line:
                                continue
                            try:
                                obj = json.loads(line)
                            except Exception:
                                continue
                            ts = obj.get("timestamp") or ""
                            if ts and ts < cutoff_iso:
                                continue
                            info = (obj.get("payload") or {}).get("info")
                            if not isinstance(info, dict):
                                continue
                            tu = info.get("total_token_usage") or {}
                            lu = info.get("last_token_usage") or {}
                            sig = (
                                tu.get("input_tokens"),
                                tu.get("cached_input_tokens"),
                                tu.get("output_tokens"),
                            )
                            if sig == last_sig or not lu:
                                continue
                            last_sig = sig
                            inp = lu.get("input_tokens") or 0
                            cr = lu.get("cached_input_tokens") or 0
                            out = lu.get("output_tokens") or 0
                            unc = max(0, inp - cr)
                            tot = inp + out
                            for k, v in (
                                ("tot", tot),
                                ("unc", unc),
                                ("cr", cr),
                                ("out", out),
                                ("turns", 1),
                            ):
                                totals[k] += v
                                by_model[cur_model][k] += v
                                by_session[rel][k] += v
                            by_session[rel]["file_bytes"] = st.st_size
                except OSError:
                    pass

    top_sessions = sorted(
        by_session.items(), key=lambda x: -x[1]["tot"]
    )[:top_n]
    return {
        "files": files_scanned,
        "archived_files": archived_scanned,
        "totals": totals,
        "by_model": by_model,
        "top_sessions": top_sessions,
        "large_outputs": large_outputs,
    }


def print_model_breakdown(by_model: dict, total_tok: int, estimator, show_cost: bool):
    rows = [
        (m, d)
        for m, d in by_model.items()
        if d.get("tot", 0) > 0
    ]
    rows.sort(key=lambda x: -x[1]["tot"])
    total_usd = 0.0
    unpriced_tok = 0
    if not rows:
        return total_usd, unpriced_tok

    print("  By model:")
    for model, d in rows:
        pct = (100.0 * d["tot"] / total_tok) if total_tok else 0.0
        m_avg = (d["tot"] / d["turns"] / 1000.0) if d["turns"] else 0.0
        usd = estimator(model, d)
        if usd is None:
            unpriced_tok += d["tot"]
        else:
            total_usd += usd
        cost_col = f" | est. API {fmt_usd(usd):>10s}" if show_cost else ""
        print(
            f"    {model:24s} | {d['tot']/1e6:7.1f}M tok ({pct:5.1f}%) | "
            f"{d['turns']:6,d} turns | avg {m_avg:5.1f}k/turn{cost_col}"
        )
    return total_usd, unpriced_tok


def main():
    parser = argparse.ArgumentParser(
        description="Read-only local token, model-mix & API-equivalent burn audit for Claude Code and Codex."
    )
    parser.add_argument(
        "--days", type=int, default=7, help="Lookback window in days (default: 7)"
    )
    parser.add_argument(
        "--top", type=int, default=8, help="Number of top offenders to display (default: 8)"
    )
    parser.add_argument(
        "--scan-dir",
        action="append",
        default=[],
        help="Extra directory to scan (up to 3 levels deep) for large AGENTS.md/CLAUDE.md/DONE.md/BOARD.md files.",
    )
    parser.add_argument(
        "--no-archived",
        action="store_true",
        help="Exclude ~/.codex/archived_sessions/ when auditing Codex.",
    )
    parser.add_argument(
        "--no-api-cost",
        action="store_true",
        help="Hide estimated public API list-price columns and summary.",
    )
    parser.add_argument(
        "--monthly-plan-usd",
        type=float,
        default=None,
        help="Optional combined monthly flat subscription spend (USD) to calculate the API-vs-subscription multiplier.",
    )
    args = parser.parse_args()
    show_cost = not args.no_api_cost

    now = datetime.datetime.now(datetime.timezone.utc)
    cutoff_dt = now - datetime.timedelta(days=args.days)
    cutoff_iso = cutoff_dt.isoformat()
    cutoff_ts = cutoff_dt.timestamp()

    win_start = cutoff_dt.strftime("%Y-%m-%d %H:%M UTC")
    win_end = now.strftime("%Y-%m-%d %H:%M UTC")
    print(f"=== AGENT TOKEN & CONTEXT AUDIT (last {args.days}d: {win_start} -> {win_end}, read-only) ===\n")

    claude_usd = 0.0
    codex_usd = 0.0
    unpriced_total_tok = 0
    combined_tok = 0

    # 1. Claude Code
    claude = audit_claude(cutoff_iso, cutoff_ts, args.top)
    if claude and claude["totals"]["turns"] > 0:
        t = claude["totals"]
        combined_tok += t["tot"]
        avg_ctx = (t["tot"] / t["turns"]) / 1000.0
        print(
            f"[Claude Code] {t['tot']/1e6:,.1f}M tokens | {t['turns']:,} turns | "
            f"avg {avg_ctx:,.1f}k tok/turn | cache_read={t['cr']/1e6:,.1f}M | "
            f"cache_write={t['cw']/1e6:,.1f}M | out={t['out']/1e6:,.2f}M"
        )
        claude_usd, unp = print_model_breakdown(
            claude["by_model"], t["tot"], estimate_claude_model_usd, show_cost
        )
        unpriced_total_tok += unp
        print("  Top sessions (check for multi-day immortal threads):")
        for rel, d in claude["top_sessions"]:
            s_avg = (d["tot"] / d["turns"] / 1000.0) if d["turns"] else 0
            print(
                f"    {d['tot']/1e6:7.1f}M tok | avg {s_avg:5.1f}k/turn | "
                f"turns={d['turns']:5d} | log={d['file_bytes']/1e6:5.1f}MB | {rel[:68]}"
            )
        if claude["large_tools"]:
            print("  Tool results >=10KB dumped into context:")
            for tn, (cnt, chars) in claude["large_tools"]:
                print(
                    f"    {tn:28s} | {cnt:5d} calls | {chars/1e6:6.2f} MB (~{chars/4e6:5.2f}M raw tok)"
                )
        print()
    else:
        print("[Claude Code] No recent sessions found in ~/.claude/projects/\n")

    # 2. Codex
    codex = audit_codex(
        cutoff_iso, cutoff_ts, args.top, include_archived=not args.no_archived
    )
    if codex and codex["totals"]["turns"] > 0:
        t = codex["totals"]
        combined_tok += t["tot"]
        avg_ctx = (t["tot"] / t["turns"]) / 1000.0
        arch_note = (
            f" (incl. {codex['archived_files']} archived)"
            if codex.get("archived_files")
            else ""
        )
        print(
            f"[Codex]       {t['tot']/1e6:,.1f}M tokens | {t['turns']:,} turns | "
            f"avg {avg_ctx:,.1f}k tok/turn | cached={t['cr']/1e6:,.1f}M | "
            f"uncached={t['unc']/1e6:,.1f}M | out={t['out']/1e6:,.2f}M{arch_note}"
        )
        codex_usd, unp = print_model_breakdown(
            codex["by_model"], t["tot"], estimate_codex_model_usd, show_cost
        )
        unpriced_total_tok += unp
        print("  Top sessions (check for multi-day immortal threads):")
        for rel, d in codex["top_sessions"]:
            s_avg = (d["tot"] / d["turns"] / 1000.0) if d["turns"] else 0
            print(
                f"    {d['tot']/1e6:7.1f}M tok | avg {s_avg:5.1f}k/turn | "
                f"turns={d['turns']:5d} | log={d['file_bytes']/1e6:5.1f}MB | {rel[:68]}"
            )
        lo_cnt, lo_bytes = codex["large_outputs"]
        if lo_cnt:
            print(
                f"  Tool outputs >=10KB dumped into context: {lo_cnt:,} calls | {lo_bytes/1e6:.2f} MB"
            )
        print()
    else:
        print("[Codex] No recent sessions found in ~/.codex/sessions/\n")

    # 3. API-equivalent cost summary
    if show_cost and combined_tok > 0:
        combined_usd = claude_usd + codex_usd
        weekly_usd = combined_usd * (7.0 / args.days) if args.days > 0 else combined_usd
        monthly_usd = combined_usd * (30.0 / args.days) if args.days > 0 else combined_usd
        print("[API-Equivalent Cost Estimate (Standard Public List Prices w/ Caching)]")
        print(
            f"  Last {args.days}d total:  {combined_tok/1e6:,.1f}M tokens | "
            f"Claude Code {fmt_usd(claude_usd)} + Codex {fmt_usd(codex_usd)} = {fmt_usd(combined_usd)}"
        )
        print(
            f"  Extrapolated:   {fmt_usd(weekly_usd)}/week | {fmt_usd(monthly_usd)}/month"
        )
        if args.monthly_plan_usd and args.monthly_plan_usd > 0:
            mult = monthly_usd / args.monthly_plan_usd
            print(
                f"  vs. ${args.monthly_plan_usd:,.0f}/mo flat plan: ~{mult:,.1f}x API-to-subscription spread"
            )
        if unpriced_total_tok > 0:
            print(
                f"  Unmapped models excluded from cost: {unpriced_total_tok/1e6:,.1f}M tokens"
            )
        print(
            "  Note: Conservative lower bound (standard short-context list rates, 5-min cache writes;"
        )
        print(
            "        excludes >272k long-context surcharges and 1-hour cache-write multipliers)."
        )
        print()

    # 4. Codex automation memory.md files
    autos = audit_codex_automations()
    if autos:
        tot_mem = sum(r[0] for r in autos)
        print(f"[Codex Automation Memory] {len(autos)} automations | {tot_mem/1024:,.1f} KB total")
        for msz, status, name in autos[: args.top]:
            if msz > 0:
                flag = "  <-- BLOATED" if msz >= 50_000 else ""
                print(
                    f"    {msz/1024:7.1f} KB (~{msz//4:6,d} tok) | {status:7s} | {name}{flag}"
                )
        print()

    # 5. Instruction / shared markdown files
    scan_dirs = args.scan_dir or [os.getcwd()]
    md_rows = audit_instruction_files(scan_dirs)
    if md_rows:
        print("[Instruction & Shared Markdown Files] (largest first)")
        for sz, lines, path in md_rows[: args.top]:
            flag = "  <-- DO NOT LOAD WHOLE" if sz >= 50_000 else ""
            print(
                f"    {sz/1024:7.1f} KB | {lines:5d} lines | ~{sz//4:7,d} tok | {path}{flag}"
            )
        print()

    # 6. Summary guidance
    print("=== QUICK CHECKLIST ===")
    print("  • Avg context/turn > 100k? Retire multi-day threads; start fresh per task.")
    print("  • Flagship model > 70% of turns? Default routine work to a lighter/faster model.")
    print("  • Markdown files > 50KB? Add an index or grep-only rule; never load whole.")
    print("  • Automation memory.md > 20KB? Rotate older runs to an archive file.")
    print("  • Large tool outputs? Pipe logs/tests through `| tail -n 80` or redirect to file.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
