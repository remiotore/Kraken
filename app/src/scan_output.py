"""Formatters for the /scan Telegram output (one per phase)."""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional


def _fmt_pairs(pairs: Iterable[str], width: int = 80) -> str:
    items = list(pairs)
    if not items:
        return "  (none)"
    if len(items) <= 10:
        return ", ".join(items)
    lines: List[str] = []
    current: List[str] = []
    used = 0
    for ticker in items:
        add = len(ticker) + (2 if current else 0)
        if current and used + add > width:
            lines.append("    " + ", ".join(current))
            current, used = [ticker], len(ticker)
        else:
            current.append(ticker)
            used += add
    if current:
        lines.append("    " + ", ".join(current))
    return "\n".join(lines)


def format_phase0_setup(result: Dict[str, Any], verbose: bool = False) -> str:
    active = result.get("active", 0)
    if active == 0:
        return "⚙️ Setup · no active symbols — aborting scan"

    spot = result.get("spot", 0)
    futures = result.get("futures", 0)
    threshold = result.get("threshold", 0)
    feed_count = result.get("feed_count", 0)
    hold = result.get("hold_policy", "24h")
    pairs = result.get("pairs", [])

    lines = [
        "⚙️ Setup",
        f"  Universe    : {active} active ({spot} spot · {futures} futures)",
        f"  Threshold   : score ≥ {threshold}",
        f"  Feeds       : {feed_count} sources",
        f"  Hold policy : {hold}",
    ]
    leverage = result.get("leverage_policy")
    if leverage and leverage != "auto":
        lines.append(f"  Leverage    : {leverage}")
    lines.extend([
        f"  Trade size  : ${result.get('trade_size_usd', 0):g}",
        f"  Bot leverage: {result.get('leverage', 1):g}x",
        f"  Paper mode  : {'yes' if result.get('paper_mode') else 'no'}",
        f"  Auto-open   : intensity ≥ {result.get('auto_open_threshold', 0)}",
        f"  Auto-close  : intensity ≤ {result.get('auto_close_threshold', 0)}",
        f"  Timeframes  : {result.get('timeframes', '1h, 1d')}",
        f"  MCP         : {result.get('mcp', 'kilo')}",
        f"  Pairs       :",
    ])
    lines.append(_fmt_pairs(pairs))
    return "\n".join(lines)


def format_phase1_news(result: Dict[str, Any], verbose: bool = False) -> str:
    rows = result.get("news_rows", [])
    matched = result.get("matched", {})
    unmatched = result.get("unmatched", [])
    total = len(rows)
    ok = result.get("resolved_count", 0)
    fail = result.get("failed_count", 0)

    head = f"📰 Phase 1 · News\n  Fetched {total} items · Resolved {ok}/{total}"
    if fail:
        head += f" · Failed {fail}"

    lines = [head, f"  Matched tickers ({len(matched)}):"]
    for ticker, count in sorted(matched.items()):
        lines.append(f"    {ticker} ← {count} news")
    if unmatched:
        lines.append(f"  Unmatched pairs ({len(unmatched)}):")
        for ticker in unmatched:
            lines.append(f"    {ticker} ← (no news)")
    return "\n".join(lines)


def format_phase2_scoring(result: Dict[str, Any], verbose: bool = False) -> str:
    opportunities = result.get("opportunities", [])
    candidate_count = result.get("candidate_count", 0)
    threshold = result.get("threshold", 0)
    passed_count = sum(1 for s in result.get("scored", []) if s.get("score", 0) >= threshold)
    if not opportunities:
        return (
            f"🎯 Phase 2 · Scoring — 0 opportunities (threshold ≥ {threshold})\n"
            f"{candidate_count} candidates · 0 passed ≥ {threshold}"
        )

    lines = [f"🎯 Phase 2 · Scoring — {len(opportunities)} opportunity(ies)"]
    for opp in opportunities[:5]:
        ticker = opp.get("ticker", opp.get("symbol", ""))
        base = ticker.split("/")[0]
        leverage = opp.get("leverage")
        lev = f"{leverage:g}x" if isinstance(leverage, (int, float)) else "n/a"
        lines.append(f"▼ {ticker}  {opp.get('direction', '')}")
        lines.append(f"  score {opp.get('score')} · close {opp.get('hold', 'n/a')} · leverage {lev} · intensity {opp.get('intensity', 'n/a')}")
        lines.append(f"/open {base} {opp.get('leverage_arg', 3)}")
    if len(opportunities) > 5:
        lines.append(f"… +{len(opportunities) - 5} more (use /scan verbose)")
    lines.append(f"{candidate_count} candidates · {passed_count}/{candidate_count} passed ≥ {threshold}")

    if verbose:
        lines.append("📊 Phase 2 · Scoring (verbose)")
        lines.append(f"  Candidates: {candidate_count}")
        for s in result.get("scored", []):
            status = "PASS" if s.get("score", 0) >= threshold else "FAIL"
            lines.append(
                f"  {s.get('ticker')}   score {s.get('score')}  {status}  "
                f"(news:{s.get('intensity')} last:{s.get('last', 0):.2f} hold:{s.get('hold')})"
            )
        warnings = result.get("warnings", [])
        if warnings:
            lines.append("  Warnings:")
            for warning in warnings:
                lines.append(f"    {warning}")
        if opportunities:
            lines.append(f"  Open opportunities: {len(opportunities)}")

    return "\n".join(lines)


def format_phase3_close(result: Dict[str, Any]) -> Optional[str]:
    trades = result.get("open_trades", [])
    if not trades:
        return "🤖 Phase 3 · Close review — 0 open trades"

    actions = result.get("close_actions", {})
    lines = [f"🤖 Phase 3 · Close review — {len(trades)} open trade(s)"]
    any_close = any(action.get("action") == "CLOSE" for action in actions.values())
    if not any_close:
        lines.append("  all held")
        return "\n".join(lines)

    for trade in trades:
        action = actions.get(trade.get("id"), {"action": "KEEP", "reason": "no action recommended"})
        ticker = trade.get("ticker", "")
        side = trade.get("direction", "")
        pnl = trade.get("pnl", "n/a")
        lines.append(
            f"  {ticker}  {side}  {pnl}  → {action.get('action', 'KEEP')}  "
            f"({action.get('reason', '')})"
        )
    return "\n".join(lines)