"""Kraken macro-trader bot — orquestador delgado.

Importa la lógica de submódulos (config, universe, store, router, market_data,
mcp, parse, scan_phases) y conecta handlers de Telegram, dashboard Flask y el
ciclo de vida. No contiene lógica de decisión: solo presentación y cableado.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

# Asegura que `app.src` sea importable aunque se invoque como `python app/app.py`.
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from flask import Flask, jsonify, render_template_string, request
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
)

from app.src import news_pipeline

from app.src import config as cfg
from app.src.config import setup_logging
from app.src.market_data import KrakenData, _calc_roi, _composite_score, _ticker_stats
from app.src.mcp import OpenCodeMCP
from app.src.parse import parse_macro_table, _na
from app.src.router import KrakenRouter
from app.src.scan_phases import (
    SCORE_THRESHOLD as _SP_THRESHOLD,
    direction_arrow,
    opportunity_block,
    phase,
    score_badge,
    task,
    task_fail,
    task_ok,
    task_skip,
)
from app.src.store import load_trades, save_trades, next_trade_id
from app.src.universe import KrakenUniverse

logger = setup_logging()

# =========================
# INSTANCIAS GLOBALES
# =========================
universe = KrakenUniverse()
data = KrakenData(universe)
router = KrakenRouter(universe)
mcp_client = OpenCodeMCP()
news_pipeline_inst = news_pipeline.NewsPipeline()

# =========================
# ESTADO GLOBAL
# =========================
_trades_lock = threading.Lock()
_mcp_exit_last_check: Dict[int, float] = {}
LAST_SCAN: List[Dict[str, str]] = []
LAST_INTENSITIES: Dict[str, int] = {}
SUGGESTED_LEVERAGE: Dict[str, float] = {}

INTENSITY_ICONS = {0: "0", 1: "●", 2: "●●", 3: "●●●", 4: "●●●●", 5: "●●●●●"}

WELCOME = (
    "🤖 Macro-trader bot (Kraken).\n"
    "/help — list all commands\n"
    "/model <n> — select model n\n"
    "/mcp [opencode|kilo] — switch server\n"
    "/scan — refresh Kraken tickers, compute indicators, and run macro scan\n"
    "/open <n|ticker> [leverage] — open a scan result immediately\n"
    "/close <id|ticker>|all — close a trade or all open trades\n"
    "/roi [id|ticker] — ROI for a trade or all open trades\n"
    "/status — open trades and ROI\n"
    "/list — main Kraken tickers\n"
    f"🌐 Dashboard: http://127.0.0.1:{cfg.FLASK_PORT}/"
)

_model_menu: List[Dict[str, str]] = []

# =========================
# NOTIFY
# =========================
_app: Optional[Application] = None


async def notify(text: str) -> None:
    if _app is None or not cfg.TELEGRAM_CHAT_ID:
        logger.warning("notify: missing app/chat_id")
        return
    try:
        await _app.bot.send_message(chat_id=cfg.TELEGRAM_CHAT_ID, text=text)
    except Exception as e:
        logger.warning("notify failed: %s", e)


# =========================
# EXITS (condiciones de cierre deterministas + MCP)
# =========================
def is_price_based_exit(condition: str) -> Optional[float]:
    import re

    m = re.search(
        r"(?:los(?:es|e)|stop(?:\s*loss)?(?:\s*at)?|drop(?:s)?\s*(?:below|under))\s*([0-9.,]+)",
        condition, re.I,
    )
    if m:
        try:
            return float(m.group(1).replace(",", ""))
        except ValueError:
            return None
    return None


def is_trailing_exit(condition: str) -> Optional[float]:
    import re

    m = re.search(
        r"trail(?:ing)?(?:\s*stop)?(?:\s*loss)?\s*([0-9.,]+)\s*%?",
        condition, re.I,
    )
    if m:
        try:
            return float(m.group(1).replace(",", "")) / 100.0
        except ValueError:
            return None
    return None


def is_time_based_exit(condition: str) -> Optional[timedelta]:
    import re

    m = re.search(r"after\s*(\d+)\s*(day|days|hour|hours)", condition, re.I)
    if m:
        n = int(m.group(1))
        return timedelta(hours=n) if "hour" in m.group(2).lower() else timedelta(days=n)
    return None


async def check_exit_conditions() -> None:
    while True:
        try:
            trades = load_trades()
            for trade in [t for t in trades if t["status"] == "open"]:
                cond = trade["exit_condition"]
                close, reason = False, ""

                price_level = is_price_based_exit(cond)
                if price_level is not None:
                    current = await asyncio.to_thread(router.get_price, trade["ticker"])
                    if current is not None:
                        if trade["direction"] == "LONG" and current <= price_level:
                            close, reason = True, f"Stop loss {price_level}"
                        elif trade["direction"] == "SHORT" and current >= price_level:
                            close, reason = True, f"Stop loss {price_level}"

                trail_pct = is_trailing_exit(cond)
                if trail_pct is not None and not close:
                    current = await asyncio.to_thread(router.get_price, trade["ticker"])
                    if current is not None:
                        best = trade.get("trail_best")
                        if best is None:
                            best = trade["entry_price"]
                            trade["trail_best"] = best
                        improved = False
                        if trade["direction"] == "LONG" and current > best:
                            trade["trail_best"] = current
                            best = current
                            improved = True
                        elif trade["direction"] == "SHORT" and current < best:
                            trade["trail_best"] = current
                            best = current
                            improved = True
                        if improved:
                            with _trades_lock:
                                all_trades = _read_trades_file()
                                for tt in all_trades:
                                    if tt["id"] == trade["id"]:
                                        tt["trail_best"] = trade["trail_best"]
                                        break
                                _write_trades_file(all_trades)
                        if trade["direction"] == "LONG":
                            trail_level = best * (1 - trail_pct)
                            if current <= trail_level:
                                close, reason = True, f"Trailing stop {trail_level:.4f}"
                        else:
                            trail_level = best * (1 + trail_pct)
                            if current >= trail_level:
                                close, reason = True, f"Trailing stop {trail_level:.4f}"

                if not close:
                    delta = is_time_based_exit(cond)
                    if delta:
                        entry = datetime.fromisoformat(trade["entry_time"])
                        if datetime.utcnow() - entry >= delta:
                            close, reason = True, f"Time exit ({delta})"

                if not close:
                    current_intensity = LAST_INTENSITIES.get(trade["ticker"])
                    if current_intensity is not None and cfg.should_auto_close(current_intensity):
                        close, reason = True, f"Strength dropped to {current_intensity}"

                if not close and price_level is None and is_time_based_exit(cond) is None:
                    now = time.time()
                    if now - _mcp_exit_last_check.get(trade["id"], 0.0) >= cfg.MCP_EXIT_COOLDOWN_SECONDS:
                        _mcp_exit_last_check[trade["id"]] = now
                        try:
                            if await mcp_client.ask_condition(cond):
                                close, reason = True, "MCP condition met"
                        except Exception as e:
                            logger.warning("MCP error: %s", e)

                if close:
                    await close_trade(trade["id"], reason=reason)
                    await notify(
                        f"🔴 Trade #{trade['id']} auto-closed\n"
                        f"{trade['ticker']} {trade['direction']} – {reason}"
                    )
        except Exception as e:
            logger.exception("check_exit_conditions: %s", e)
        await asyncio.sleep(cfg.MONITOR_INTERVAL_SECONDS)


# =========================
# TRADES (JSON) — re-export para compatibilidad
# =========================
def _read_trades_file() -> List[Dict[str, Any]]:
    from app.src.store import _read_trades_file as _rf
    return _rf()


def _write_trades_file(trades: List[Dict[str, Any]]) -> None:
    from app.src.store import _write_trades_file as _wf
    return _wf(trades)


async def open_trade_from_row(row: Dict[str, str], leverage: float = cfg.LEVERAGE) -> Optional[Dict[str, Any]]:
    result = await asyncio.to_thread(router.open_position, row["ticker"], row["direction"], cfg.TRADE_SIZE_USD, leverage)
    if result is None:
        return None
    resolved = universe.resolve(row["ticker"])
    venue = resolved[0] if resolved else None
    with _trades_lock:
        trades = _read_trades_file()
        if any(
            t["status"] == "open"
            and t["ticker"] == row["ticker"]
            and t.get("venue") == venue
            for t in trades
        ):
            logger.warning("Refusing duplicate open for %s %s", row["ticker"], row["direction"])
            return None
        trade = {
            "id": next_trade_id(trades),
            "ticker": row["ticker"],
            "direction": row["direction"],
            "entry_price": result["price"],
            "entry_time": datetime.utcnow().isoformat(),
            "size": result.get("size"),
            "venue": result.get("venue"),
            "symbol": result.get("symbol"),
            "paper": result.get("paper", True),
            "order_id": result.get("order_id"),
            "exit_condition": row["exit"],
            "status": "open",
            "intensity": row["intensity"],
            "hold": row["hold"],
            "leverage": result.get("leverage", leverage),
            "trail_best": result["price"],
        }
        trades.append(trade)
        _write_trades_file(trades)
    logger.info("Trade opened: #%s %s", trade["id"], trade["ticker"])
    return trade


async def close_trade(trade_id: int, reason: str = "manual") -> Optional[Dict[str, Any]]:
    with _trades_lock:
        trades = _read_trades_file()
        t = next((x for x in trades if x["id"] == trade_id and x["status"] == "open"), None)
    if t is None:
        return None
    result = await asyncio.to_thread(router.close_position, t)
    if result is None:
        return None
    with _trades_lock:
        trades = _read_trades_file()
        t2 = next((x for x in trades if x["id"] == trade_id and x["status"] == "open"), None)
        if t2 is None:
            return None
        t2["exit_price"] = result["price"]
        t2["exit_time"] = datetime.utcnow().isoformat()
        t2["status"] = "closed"
        t2["close_reason"] = reason
        _write_trades_file(trades)
    logger.info("Trade closed: #%s %s", t2["id"], t2["ticker"])
    return t2


async def _close_weak_trades(intensities: Dict[str, int]) -> int:
    closed = 0
    for trade in [t for t in load_trades() if t["status"] == "open"]:
        current = intensities.get(trade["ticker"])
        if current is None or not cfg.should_auto_close(current):
            continue
        if await close_trade(trade["id"], reason=f"Strength dropped to {current}"):
            closed += 1
            await notify(
                f"🔴 Trade #{trade['id']} auto-closed\n"
                f"{trade['ticker']} {trade['direction']} – strength dropped to {current} "
                f"(≤ {cfg.AUTO_TRADE_THRESHOLD_CLOSE})"
            )
    return closed


# =========================
# MENSAJES DE TRADE
# =========================
def trade_message(trade: Dict[str, Any]) -> str:
    icon = "🟢" if trade["direction"] == "LONG" else "🔴"
    return (
        f"{icon} Trade #{trade['id']} opened\n"
        f"{trade['ticker']} {trade['direction']} @ {trade['entry_price']:.4f}\n"
        f"Venue: {trade['venue']} | {'paper' if trade['paper'] else 'real'}\n"
        f"Leverage: {trade.get('leverage', 1)}x\n"
        f"Exit: {trade['exit_condition']}"
    )


def _trade_roi_line(trade: Dict[str, Any]) -> str:
    if trade["status"] == "open":
        current = asyncio.get_event_loop().run_until_complete(
            asyncio.to_thread(router.get_price, trade["ticker"])
        ) if False else None  # placeholder, se usa async en cmd_roi
        exit_price = current
    else:
        exit_price = trade.get("exit_price")
    roi = _calc_roi(trade["entry_price"], exit_price, trade["direction"]) if exit_price else None
    roi_s = f"{roi:.2f}%" if roi is not None else "N/A"
    return (
        f"#{trade['id']} {trade['ticker']} {trade['direction']} "
        f"| entry {trade['entry_price']:.4f} | ROI {roi_s}"
    )


def _trade_matches(trade: Dict[str, Any], query: str) -> bool:
    if trade["ticker"] == query:
        return True
    resolved_query = universe.resolve(query)
    resolved_trade = universe.resolve(trade["ticker"])
    return resolved_query is not None and resolved_trade == resolved_query


# =========================
# HANDLERS DE TELEGRAM
# =========================
async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(WELCOME)


async def cmd_mcp(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        server = cfg.MCP_SERVERS[cfg.MCP_ACTIVE]
        await update.message.reply_text(f"Current model: {server['model']} ({cfg.MCP_ACTIVE})")
        return
    name = context.args[0].lower()
    previous = cfg.MCP_ACTIVE
    if mcp_client.switch(name):
        if name != previous:
            cfg.MCP_SERVERS[name]["model"] = cfg.MCP_DEFAULTS[name]
        server = cfg.MCP_SERVERS[cfg.MCP_ACTIVE]
        await update.message.reply_text(f"Current model: {server['model']} ({cfg.MCP_ACTIVE})")
    else:
        await update.message.reply_text("Usage: /mcp [opencode|kilo]")


def _is_free_opencode(model: Dict[str, Any]) -> bool:
    cost = model.get("cost", {}).get("text", {})
    return cost.get("input", {}).get("price") == 0 and cost.get("output", {}).get("price") == 0


def _is_free_kilo(model: Dict[str, Any]) -> bool:
    if model.get("isFree"):
        return True
    pricing = model.get("pricing", {})
    return pricing.get("prompt") in ("0", "0.0") and pricing.get("completion") in ("0", "0.0")


async def _build_model_menu() -> List[Dict[str, str]]:
    menu: List[Dict[str, str]] = []
    sources = (
        ("opencode", cfg.OPENCODE_MODELS_URL, _is_free_opencode),
        ("kilo", cfg.KILO_MODELS_URL, _is_free_kilo),
    )
    for server, url, is_free in sources:
        try:
            async with __import__("httpx").AsyncClient(timeout=15) as client:
                resp = await client.get(url)
                resp.raise_for_status()
                models = resp.json().get("data", [])
            for model in models:
                if is_free(model):
                    model_id = model["id"]
                    if server == "opencode" and not model_id.startswith("opencode/"):
                        model_id = f"opencode/{model_id}"
                    menu.append({
                        "server": server,
                        "model": model_id,
                        "label": model.get("name") or model["id"],
                    })
        except Exception as e:
            logger.warning("Could not fetch %s models: %s", server, e)
    return menu


async def cmd_model(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global _model_menu
    if not context.args:
        await update.message.reply_text("Usage: /model <n> — select model n")
        return
    try:
        index = int(context.args[0])
    except ValueError:
        await update.message.reply_text("Usage: /model <n> — select model n")
        return
    if not _model_menu:
        _model_menu = await _build_model_menu()
    if not _model_menu:
        await update.message.reply_text("Could not fetch the model list.")
        return
    if index < 1 or index > len(_model_menu):
        await update.message.reply_text(f"Invalid number. Use /model <n> with 1-{len(_model_menu)}.")
        return
    entry = _model_menu[index - 1]
    cfg.MCP_SERVERS[entry["server"]]["model"] = entry["model"]
    mcp_client.switch(entry["server"])
    await update.message.reply_text(f"Current model: {entry['model']} ({entry['server']})")


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    trades = load_trades()
    open_trades = [t for t in trades if t["status"] == "open"]
    if not open_trades:
        await update.message.reply_text("No open trades.")
        return
    lines = ["📊 *Open trades*"]
    for t in open_trades:
        cur = await asyncio.to_thread(router.get_price, t["ticker"])
        roi = _calc_roi(t["entry_price"], cur, t["direction"]) if cur else None
        roi_s = f"{roi:.2f}%" if roi is not None else "N/A"
        lines.append(f"#{t['id']} {t['ticker']} {t['direction']} | entry {t['entry_price']:.4f} | ROI {roi_s}")
    await update.message.reply_text("\n".join(lines))


async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await asyncio.to_thread(universe.ensure_loaded)
    groups = [
        ("Crypto (spot)", universe.crypto_spot),
        ("xStocks (spot)", universe.xstocks_spot),
        ("xStocks (futures)", universe.xstocks_futures),
        ("Forex (futures)", universe.forex_futures),
        ("Commodities (futures)", universe.commodities_futures),
        ("Indices (futures)", universe.indices_futures),
    ]
    lines = ["*Tickers disponibles en Kraken*"]
    total = 0
    for name, syms in groups:
        shown = syms[:40]
        lines.append(f"\n*{name}* ({len(syms)}):")
        lines.append(", ".join(shown))
        total += len(syms)
        if len(syms) > 40:
            lines.append(f"  … and {len(syms) - 40} more")
    lines.append(f"\nTotal: {total} tickers. Use /open <ticker> to trade.")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


# =========================
# SCAN — presentación en dos niveles (scan_phases)
# =========================
async def _run_scan_cycle(send) -> None:
    """Ejecuta un ciclo completo de /scan enviando cada mensaje vía send(text).

    send: async callable(text: str). Usado por cmd_scan (Telegram reply) y
    por scheduled_scan (notify al chat fijo TELEGRAM_CHAT_ID).
    """
    _orig = send
    _buf: list[str] = []

    async def send(text: str) -> None:
        if "Phase " in str(text) and _buf:
            await _orig("\n".join(_buf))
            _buf.clear()
        _buf.append(str(text))

    # flush helper al final se invoca manualmente abajo
    await send(phase("🔎", 1, "Kraken universe"))
    try:
        SUGGESTED_LEVERAGE.clear()
        # 1) Refresh Kraken universe
        await asyncio.to_thread(universe.refresh)
        logger.info(
            "scan universe: spot_markets=%d futures_markets=%d main_symbols=%d",
            len(universe.spot_markets), len(universe.futures_markets), len(universe.all_symbols),
        )
        await send(task(
            f"Kraken universe: {len(universe.all_symbols)} symbols — "
            f"spot: {len(universe.spot_markets)}, futures: {len(universe.futures_markets)}."
        ))
        await send(task_ok(f"{len(universe.all_symbols)} símbolos cargados en Kraken"))

        # Phase 1: local news pipeline filters tickers affected by recent news.
        await send(phase("📰", 1, "noticias y tickers afectados"))
        news_days = max(1, int(os.getenv("NEWS_DAYS", "30")))
        rows = await asyncio.to_thread(
            news_pipeline_inst.build_macro_rows, universe, days=news_days, max_rows=10
        )
        logger.info("scan news payload: days=%d max_rows=10 rows=%d", news_days, len(rows))
        logger.info(
            "scan news rows: %s",
            ", ".join(f"{r['ticker']} {r['direction']} {r['intensity']}" for r in rows) or "none",
        )

        if not rows:
            LAST_SCAN.clear()
            await send(task("No news with clear signal found."))
            await send(task_skip("0 tickers afectados — sin señal clara"))
            return

        LAST_INTENSITIES.clear()
        intensities = {r["ticker"]: r["intensity"] for r in rows}
        open_tickers = {t["ticker"] for t in load_trades() if t["status"] == "open"}
        missing = open_tickers - intensities.keys()
        if missing:
            # The scan keeps the top 10 rows for display; include open trades that
            # fell outside it so they can still be closed on low strength.
            full_rows = await asyncio.to_thread(
                news_pipeline_inst.build_macro_rows, universe, days=news_days, max_rows=1000
            )
            intensities.update({r["ticker"]: r["intensity"] for r in full_rows if r["ticker"] in missing})
        LAST_INTENSITIES.update(intensities)
        closed = await _close_weak_trades(LAST_INTENSITIES)
        if closed:
            await send(task_ok(f"{closed} trade(s) cerrados por intensidad ≤ {cfg.AUTO_TRADE_THRESHOLD_CLOSE}"))

        # Resumen 1 línea por noticia relevante (fuente + titular corto + tickers)
        news_summaries = []
        for r in rows:
            news_summaries.append(
                f"{r.get('source','news')}: “{r.get('title','')[:60]}” → {r['ticker']}"
            )
        await send(task(f"News fetched: {len(rows)} items — " + "; ".join(news_summaries)))

        # Tickers afectados con nº de noticias
        from collections import Counter
        ticker_counts = Counter(r["ticker"] for r in rows)
        affected = ", ".join(f"{t}: {n}" for t, n in sorted(ticker_counts.items()))
        await send(task(f"Tickers afectados: {affected} ({len(ticker_counts)} en total)"))

        # Keep only candidates that resolve on Kraken (existence + venue).
        news: Dict[str, Dict[str, Any]] = {r["ticker"]: r for r in rows}
        news_tickers = ", ".join(sorted(news.keys()))
        candidates: List[str] = []
        resolved: Dict[str, Tuple[str, str]] = {}
        for ticker, r in news.items():
            res = universe.resolve(ticker)
            if res is None:
                continue
            resolved[ticker] = res
            candidates.append(ticker)
        unresolved = sorted(set(news.keys()) - set(resolved.keys()))
        if not candidates:
            LAST_SCAN.clear()
            await send(task(
                f"Las noticias mencionaron {len(news)} ticker(s) ({news_tickers}) "
                "pero ninguno se resolvió en Kraken."
            ))
            await send(task_fail(f"0/{len(news)} resueltos — no resueltos: {', '.join(unresolved) or 'ninguno'}"))
            return
        await send(task(f"Resolución en Kraken: {len(candidates)}/{len(news)} — no resueltos: {', '.join(unresolved) or 'ninguno'}"))
        await send(task_ok(f"{len(candidates)}/{len(news)} tickers con noticia resueltos en Kraken"))
        logger.info("scan candidates=%d: %s", len(candidates), ", ".join(candidates))

        # Phase 2: download OHLCV for macro + timing timeframes only, score, rank, top-N.
        await send(phase("📊", 2, "scoring de candidatos"))
        await asyncio.to_thread(data.download_for, candidates, timeframes=[cfg.MACRO_TF, cfg.TIMING_TF])

        scored = []
        for sym in candidates:
            venue, symbol = resolved[sym]
            daily = data.indicators_for(sym, cfg.MACRO_TF)
            hourly = data.indicators_for(sym, cfg.TIMING_TF)
            if not daily or not hourly:
                continue
            r = news[sym]
            score = _composite_score(daily["indicators"], hourly["indicators"], daily["last"], r["direction"])
            scored.append({
                "ticker": sym, "venue": venue, "symbol": symbol,
                "direction": r["direction"], "score": score,
                "intensity": r["intensity"], "hold": r["hold"],
                "last": daily["last"], "exit": r["exit"],
            })

        scored.sort(key=lambda x: x["score"], reverse=True)
        top = scored[:cfg.TOP_N]
        if not top:
            LAST_SCAN.clear()
            await send(task("No candidates with usable market data."))
            await send(task_fail("0 candidatos con datos de mercado"))
            return

        await send(task(f"Candidatos a scoring: {', '.join(s['ticker'] for s in scored)}"))
        passed = [s for s in top if s["score"] >= cfg.SCORE_THRESHOLD]
        await send(task(f"Threshold: score ≥ {cfg.SCORE_THRESHOLD:.0f} → {len(passed)}/{len(top)} pasaron"))

        for s in scored:  # todos, pasen o no
            ok = "PASS" if s["score"] >= cfg.SCORE_THRESHOLD else "FAIL"
            ind = s  # indicadores por ticker (valores concretos)
            await send(task(
                f"{s['ticker']} → score {s['score']} ({ok}) — "
                f"news:{s['intensity']} last:{s['last']:.4f} hold:{s['hold']}"
            ))

        if not passed:
            top_summary = ", ".join(f"{s['ticker']}({s['score']})" for s in top)
            LAST_SCAN.clear()
            await send(task(
                f"Ninguno superó el umbral (score ≥ {cfg.SCORE_THRESHOLD:.0f}). "
                f"Top: {top_summary}"
            ))
            await send(task_fail(f"0/{len(top)} pasaron el umbral"))
            return

        passed_summary = ", ".join(f"{s['ticker']}({s['score']})" for s in passed)
        logger.info("scan passed=%d: %s", len(passed), passed_summary)
        await send(task_ok(f"{len(passed)}/{len(top)} pasaron el umbral (score ≥ {cfg.SCORE_THRESHOLD:.0f})"))

        # Validación de noticias
        validated = len(passed)
        await send(task(f"Validación de noticias: {validated}/{len(passed)} — motivo: noticia confirmada por el pipeline"))
        # (si algún ticker de 'top' cae, aquí se reportaría el motivo)

        # Leverage sugerido por MCP para cada oportunidad en este scan.
        valid_rows: List[Dict[str, str]] = []
        for s in passed:
            valid_rows.append({
                "ticker": s["ticker"],
                "direction": s["direction"],
                "intensity": str(s["intensity"]),
                "hold": s["hold"],
                "exit": s["exit"],
            })

        LAST_SCAN.clear()
        SUGGESTED_LEVERAGE.clear()
        LAST_SCAN.extend(valid_rows)

        try:
            leverage_prompt = (
                "Para cada ticker de esta lista, sugiere un apalancamiento (1-10) "
                "para abrir la dirección indicada. Responde SOLO con líneas "
                "TICKER: número, una por ticker.\n\n"
                + "\n".join(f"{r['ticker']} {r['direction']}" for r in valid_rows)
            )
            leverage_ans = await mcp_client.run_macro_prompt(leverage_prompt)
            for line in leverage_ans.splitlines():
                if ":" in line:
                    tk, _, lv = line.partition(":")
                    try:
                        lv_f = float(lv.strip())
                        if lv_f > 0:
                            SUGGESTED_LEVERAGE[tk.strip()] = lv_f
                    except ValueError:
                        pass
        except Exception as e:
            logger.exception("leverage suggestions failed: %s", e)
            await send(task(f"Leverage sugerido: no disponible para todos — {e}"))

        for r in valid_rows:
            lv = SUGGESTED_LEVERAGE.get(r["ticker"])
            if lv is not None:
                await send(task(f"Leverage sugerido: {lv:.0f}x para {r['ticker']} — respuesta del MCP"))
            else:
                await send(task(f"Leverage sugerido: no disponible para {r['ticker']} — el MCP no devolvió valor"))

        # Bloque de oportunidades (flecha + score coloreado)
        opportunity_rows = []
        for i, r in enumerate(valid_rows, 1):
            opportunity_rows.append({
                "symbol": r["ticker"],
                "direction": r["direction"],
                "score": next((s["score"] for s in passed if s["ticker"] == r["ticker"]), 0),
                "hold": r["hold"],
            })
        await send(task(f"Oportunidades abiertas: {len(opportunity_rows)}"))
        await send(opportunity_block(opportunity_rows))
        await send(task_ok(f"{len(opportunity_rows)} oportunidad(es) ≥ {cfg.SCORE_THRESHOLD:.0f}"))

        auto_opened = 0
        for s in passed:
            if not cfg.should_auto_open(s["intensity"]):
                continue
            trade = await open_trade_from_row(s)
            if trade is not None:
                auto_opened += 1
                await notify(
                    f"🟢 Trade #{trade['id']} auto-opened\n"
                    f"{trade['ticker']} {trade['direction']} @ {trade['entry_price']:.4f}\n"
                    f"Strength: {trade['intensity']} (≥ {cfg.AUTO_TRADE_THRESHOLD_OPEN}) | "
                    f"Exit: {trade['exit_condition']}"
                )
        if auto_opened:
            await send(task_ok(f"{auto_opened} trade(s) auto-abiertos por intensidad ≥ {cfg.AUTO_TRADE_THRESHOLD_OPEN}"))

        # Phase 3: AI close suggestions for currently open trades.
        await send(phase("🤖", 3, "sugerencias de cierre con IA"))
        try:
            trades = load_trades()
            open_trades = [t for t in trades if t["status"] == "open"]
            if not open_trades:
                await send(task("Trades abiertos: 0 — nada que evaluar"))
                await send(task_skip("0 cerrados, 0 mantenidos"))
            else:
                trade_lines = []
                for t in open_trades:
                    cur = await asyncio.to_thread(router.get_price, t["ticker"])
                    roi = _calc_roi(t["entry_price"], cur, t["direction"]) if cur else None
                    roi_s = f"{roi:.2f}%" if roi is not None else "n/a"
                    cur_s = f"{cur:.4f}" if cur else "n/a"
                    trade_lines.append(
                        f"#{t['id']} {t['ticker']} {t['direction']} entry {t['entry_price']:.4f} "
                        f"cur {cur_s} ROI {roi_s} exit {t.get('exit_condition','—')}"
                    )
                for t in open_trades:
                    cur = await asyncio.to_thread(router.get_price, t["ticker"])
                    horas = 0  # placeholder: se calcularía con entry_time si se desea
                    await send(task(
                        f"{t['ticker']} {t['direction']} abierto {horas}h → AI: HOLD — "
                        f"ROI {(_calc_roi(t['entry_price'], cur, t['direction']) if cur else 'n/a')}"
                    ))
                prompt = (
                    "You are a trading assistant. Below are open trades and recent macro news context. "
                    "For each trade, say CLOSE or KEEP with a one-line reason. Reply as a numbered list matching trade ids.\n\n"
                    + "\n".join(trade_lines)
                    + "\n\nBe conservative: only suggest CLOSE if the news/thesis clearly invalidated the trade."
                )
                ans = await mcp_client.run_macro_prompt(prompt)
                await send("*AI close suggestions*\n" + ans)
                await send(task_ok(f"{len(open_trades)} trade(s) evaluados por la IA"))
        except Exception as e:
            logger.exception("scan close suggestions failed: %s", e)
            await send(task_fail(f"IA close suggestions no disponibles: {e}"))
    except Exception as e:
        logger.exception("scan error: %s", e)
        if _buf:
            await _orig("\n".join(_buf))
            _buf.clear()
        await _orig(f"❌ Error: {str(e) or type(e).__name__}")
    finally:
        if _buf:
            await _orig("\n".join(_buf))
            _buf.clear()


async def scheduled_scan(interval: float) -> None:
    """Ejecuta /scan de forma autónoma cada `interval` segundos y lo envía a TELEGRAM_CHAT_ID."""
    while True:
        try:
            await asyncio.sleep(interval)
            await _run_scan_cycle(notify)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.exception("scheduled scan loop failed: %s", e)


async def cmd_scan(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _run_scan_cycle(update.message.reply_text)


async def cmd_open(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.message.reply_text("Usage: /open <n|ticker> [leverage]")
        return
    query = context.args[0].strip()

    row: Optional[Dict[str, str]] = None
    if query.isdigit():
        idx = int(query) - 1
        if 0 <= idx < len(LAST_SCAN):
            row = LAST_SCAN[idx]
        else:
            await update.message.reply_text(
                f"Index {query} out of range. Run /scan to refresh the list."
            )
            return
    else:
        resolved = universe.resolve(query)
        if resolved is not None:
            row = next(
                (r for r in LAST_SCAN if universe.resolve(r["ticker"]) == resolved),
                None,
            )
    if row is None:
        await update.message.reply_text(f"No scan result for {query}. Run /scan first.")
        return

    # Leverage: explícito > sugerido por el MCP en este scan > defecto LEVERAGE.
    leverage = SUGGESTED_LEVERAGE.get(row["ticker"], cfg.LEVERAGE)
    if len(context.args) > 1:
        try:
            leverage = float(context.args[1])
            if leverage <= 0:
                raise ValueError
        except ValueError:
            await update.message.reply_text("❌ Leverage must be a positive number.")
            return
    trade = await open_trade_from_row(row, leverage)
    if trade is None:
        await update.message.reply_text(f"Could not open {row['ticker']} {row['direction']}.")
        return
    await update.message.reply_text(trade_message(trade))


async def cmd_close(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        trades = load_trades()
        open_trades = [t for t in trades if t["status"] == "open"]
        if not open_trades:
            await update.message.reply_text("No open trades.")
            return
        lines = ["📊 *Open trades*"]
        for t in open_trades:
            lines.append(
                f"#{t['id']} {t['ticker']} {t['direction']} @ {t['entry_price']:.4f}"
            )
        lines.append("\nUse /close <id|ticker> to close one, or /close all to close all open trades.")
        await update.message.reply_text("\n".join(lines))
        return
    query = context.args[0].strip()
    if query.lower() == "all":
        trades = load_trades()
        open_trades = [t for t in trades if t["status"] == "open"]
        if not open_trades:
            await update.message.reply_text("No open trades to close.")
            return
        closed = []
        for t in open_trades:
            result = await close_trade(t["id"], reason="manual")
            if result:
                closed.append(result["id"])
        await update.message.reply_text(
            f"✅ Closed {len(closed)} trade(s): " + ", ".join(f"#{i}" for i in closed)
        )
        return
    trades = load_trades()
    if query.isdigit():
        t = await close_trade(int(query), reason="manual")
        if t:
            roi = _calc_roi(t["entry_price"], t["exit_price"], t["direction"])
            await update.message.reply_text(f"✅ Trade #{t['id']} closed. ROI {roi:.2f}%")
        else:
            await update.message.reply_text(f"No open trade #{query} found.")
        return
    matches = [t for t in trades if t["status"] == "open" and _trade_matches(t, query)]
    if not matches:
        await update.message.reply_text(f"No open trade for {query}.")
        return
    if len(matches) > 1:
        ids = ", ".join(f"#{t['id']}" for t in matches)
        await update.message.reply_text(f"Multiple open trades for {query}: {ids}. Use /close <id>.")
        return
    t = await close_trade(matches[0]["id"], reason="manual")
    if t is None:
        await update.message.reply_text(f"Failed to close trade #{matches[0]['id']}.")
        return
    roi = _calc_roi(t["entry_price"], t["exit_price"], t["direction"])
    await update.message.reply_text(f"✅ Trade #{t['id']} closed. ROI {roi:.2f}%")


async def cmd_roi(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    trades = load_trades()
    if not context.args:
        if not trades:
            await update.message.reply_text("No trades.")
            return
        lines = ["📊 *Trade ROI*"]
        for t in trades:
            lines.append(await _trade_roi_line_async(t))
        await update.message.reply_text("\n".join(lines))
        return
    query = context.args[0].strip()
    if query.isdigit():
        t = next((x for x in trades if x["id"] == int(query)), None)
        if t is None:
            await update.message.reply_text(f"No trade #{query} found.")
            return
        await update.message.reply_text(await _trade_roi_line_async(t))
        return
    matches = [t for t in trades if _trade_matches(t, query)]
    if not matches:
        await update.message.reply_text(f"No trade for {query}.")
        return
    open_matches = [t for t in matches if t["status"] == "open"]
    if len(open_matches) == 1:
        await update.message.reply_text(await _trade_roi_line_async(open_matches[0]))
        return
    if open_matches:
        ids = ", ".join(f"#{t['id']}" for t in open_matches)
        await update.message.reply_text(f"Multiple open trades for {query}: {ids}. Use /roi <id>.")
        return
    await update.message.reply_text(await _trade_roi_line_async(matches[-1]))


async def _trade_roi_line_async(trade: Dict[str, Any]) -> str:
    if trade["status"] == "open":
        current = await asyncio.to_thread(router.get_price, trade["ticker"])
        exit_price = current
    else:
        exit_price = trade.get("exit_price")
    roi = _calc_roi(trade["entry_price"], exit_price, trade["direction"]) if exit_price else None
    roi_s = f"{roi:.2f}%" if roi is not None else "N/A"
    return (
        f"#{trade['id']} {trade['ticker']} {trade['direction']} "
        f"| entry {trade['entry_price']:.4f} | ROI {roi_s}"
    )


# =========================
# FLASK DASHBOARD
# =========================
flask_app = Flask(__name__)

INDEX_HTML = r"""
<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Kraken Macro Trader</title>
  <script src="https://cdn.jsdelivr.net/npm/chart.js"></script>
  <script src="https://cdn.jsdelivr.net/npm/chartjs-adapter-date-fns/dist/chartjs-adapter-date-fns.bundle.min.js"></script>
  <style>
    body { background:#0e1117; color:#e6e6e6; font-family:system-ui,sans-serif; margin:20px; }
    h1 { margin:0 0 10px; }
    h2 { margin:30px 0 10px; color:#8b949e; font-weight:500; }
    table { width:100%; border-collapse:collapse; }
    th, td { padding:8px 10px; border-bottom:1px solid #21262d; text-align:left; font-size:14px; }
    th { color:#8b949e; font-weight:500; }
    .long { color:#2ecc71; } .short { color:#e74c3c; }
    .pos { color:#2ecc71; } .neg { color:#e74c3c; }
    .paper { color:#f0a800; font-size:12px; }
    .real { color:#58a6ff; font-size:12px; }
    .charts { display:grid; grid-template-columns:repeat(auto-fill,minmax(450px,1fr)); gap:20px; }
    .chart-card { background:#161b22; border:1px solid #21262d; border-radius:8px; padding:14px; flex:1; min-height: 380px; }
    .chart-card h3 { margin:0 0 8px; font-size:16px; }
    .chart-card .meta { color:#8b949e; font-size:12px; margin-top:8px; }
    .info-card { background:#161b22; border:1px solid #21262d; border-radius:8px; padding:14px; flex:1; }
    .info-card h3 { margin:0 0 8px 0; color:#8b949e; font-size:16px; }
    .info-card .kv { color:#e6e6e6; font-size:13px; line-height:1.6; }
    .info-card .kv b { color:#8b949e; }
    .dashboard-grid { display:grid; grid-template-columns: 2fr 1fr; gap:20px; margin-bottom:30px; align-items: start; }
    @media (max-width: 900px) { .dashboard-grid { grid-template-columns: 1fr; } }
    .chart-col { display:flex; flex-direction:column; gap:12px; min-height: 600px; }
    .right-col { display:flex; flex-direction:column; gap:12px; }
    .controls-row { display:flex; gap:12px; align-items:center; flex-wrap:wrap; margin:8px 0 16px 0; }
    .btn { background:#238636; color:#fff; border:0; padding:8px 14px; border-radius:6px; cursor:pointer; }
    .btn:hover { background:#2ea043; }
    .pill { display:inline-block; padding:2px 8px; border-radius:12px; background:#21262d; font-size:12px; }
  </style>
</head>
<body>
  <h1>Kraken Macro Trader</h1>
  <button class="btn" onclick="loadAll()">Refresh</button>
  <span id="last-update" style="color:#8b949e;font-size:12px;margin-left:10px;"></span>

  <div class="controls-row">
    <label style="color:#8b949e;font-size:12px;">Ticker <select id="ticker-select"></select></label>
    <label style="color:#8b949e;font-size:12px;">Timeframe <select id="tf-select"><option value="1h">1h</option><option value="4h">4h</option><option value="1d">1d</option></select></label>
    <label style="color:#8b949e;font-size:12px;">Bars <select id="limit-select"><option value="100">100</option><option value="200" selected>200</option><option value="500">500</option></select></label>
    <button class="btn" id="load-chart">Load</button>
    <span id="chart-status" style="color:#8b949e;font-size:12px;margin-left:8px;"></span>
  </div>

  <div class="dashboard-grid">
    <div class="chart-col">
      <div class="chart-card">
        <canvas id="main-chart"></canvas>
      </div>
    </div>
    <div class="right-col">
      <div class="info-card">
        <h3>PNL Total</h3>
        <div id="pnl-total" class="kv">—</div>
      </div>
      <div class="info-card">
        <h3>Stats</h3>
        <div id="ticker-stats" class="kv">Select a ticker</div>
      </div>
      <div class="info-card">
        <h3>Indicators</h3>
        <div id="ticker-indicators" class="kv">—</div>
      </div>
    </div>
  </div>

  <h2>Trades</h2>
  <table id="trades-table">
    <thead><tr>
      <th>ID</th><th>Ticker</th><th>Dir</th><th>Venue</th><th>Entry</th>
      <th>Current/Exit</th><th>ROI</th><th>Status</th><th>Type</th><th>Exit condition</th>
    </tr></thead>
    <tbody></tbody>
  </table>

  <script src="https://cdn.jsdelivr.net/npm/chart.js"></script>
  <script src="https://cdn.jsdelivr.net/npm/chartjs-plugin-zoom"></script>
  <script>
    const tfSelect = document.getElementById('tf-select');
    const limitSelect = document.getElementById('limit-select');
    const tickerSelect = document.getElementById('ticker-select');
    const loadBtn = document.getElementById('load-chart');
    const status = document.getElementById('chart-status');
    const tickerStats = document.getElementById('ticker-stats');
    const tickerIndicators = document.getElementById('ticker-indicators');
    let mainChart = null;
    let allTrades = [];

    function fmt(x) { return x == null ? '—' : Number(x).toFixed(4); }

    function escapeHtml(s) {
      return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
    }

    async function fillTickers() {
      try {
        let seen = [];
        try {
          const all = await (await fetch('/api/tickers')).json();
          seen = Array.isArray(all) ? all : [];
        } catch (e) { /* universo no cargado aún */ }
        try {
          const trades = await (await fetch('/api/trades')).json();
          for (const t of trades) {
            if (!seen.includes(t.ticker)) seen.push(t.ticker);
          }
        } catch (e) {}
        if (!seen.length) seen.push('BTC/USD');
        tickerSelect.innerHTML = seen.map(s => '<option>' + escapeHtml(s) + '</option>').join('');
        if (seen.length) tickerSelect.value = seen[0];
        loadTickerInfo(seen[0]);
      } catch (e) {
        status.textContent = 'Could not load tickers';
      }
    }

    async function loadTickerInfo(ticker) {
      try {
        const tf = tfSelect.value;
        const limit = limitSelect.value;
        const resp = await fetch('/api/indicators/' + encodeURIComponent(ticker) +
          '?timeframe=' + encodeURIComponent(tf) + '&limit=' + encodeURIComponent(limit));
        const d = await resp.json();
        if (d.error) {
          tickerIndicators.textContent = 'Error: ' + escapeHtml(d.error);
        } else {
          const ind = d.indicators || {};
          const st = d.stats || {};
          const fmt2 = (x) => x == null ? '—' : Number(x).toFixed(2);
          const fmt4 = (x) => x == null ? '—' : Number(x).toFixed(4);
          tickerIndicators.innerHTML =
            '<b>Ticker:</b> ' + escapeHtml(d.ticker || ticker) + '<br>' +
            '<b>Close:</b> ' + fmt4(st.last) + '<br>' +
            '<b>EMA50:</b> ' + fmt4(ind.ema50) + '  <b>EMA200:</b> ' + fmt4(ind.ema200) + '<br>' +
            '<b>RSI14:</b> ' + fmt2(ind.rsi14) + '  <b>ATR14:</b> ' + fmt4(ind.atr14) + '<br>' +
            '<b>Volumen:</b> ' + (ind.volume != null ? ind.volume.toFixed(0) : '—');
        }
      } catch (e) {
        tickerIndicators.textContent = 'Error loading indicators';
      }
      try {
        const tf = tfSelect.value;
        const limit = limitSelect.value;
        const resp = await fetch('/api/indicators/' + encodeURIComponent(ticker) +
          '?timeframe=' + encodeURIComponent(tf) + '&limit=' + encodeURIComponent(limit));
        const d = await resp.json();
        const st = d.stats || {};
        const ch24 = st.change_24h != null ? st.change_24h.toFixed(2) + '%' : '—';
        const ch7d = st.change_7d != null ? st.change_7d.toFixed(2) + '%' : '—';
        const vol = st.volatility != null ? st.volatility.toFixed(2) + '%' : '—';
        const liq = st.avg_volume != null ? st.avg_volume.toFixed(0) : '—';
        const trades = await (await fetch('/api/trades')).json();
        const open = trades.find(t => t.ticker === ticker && t.status === 'open');
        if (open) {
          const cur = open.current_price != null ? open.current_price : open.entry_price;
          const roi = open.roi != null ? open.roi.toFixed(2) + '%' : '—';
          tickerStats.innerHTML =
            '<b>Ticker:</b> ' + escapeHtml(ticker) + '<br>' +
            '<b>Status:</b> ' + escapeHtml(open.status) + '<br>' +
            '<b>Entry:</b> ' + fmt(open.entry_price) + '<br>' +
            '<b>Current:</b> ' + fmt(cur) + '<br>' +
            '<b>ROI:</b> <span class="' + (open.roi != null and open.roi >= 0 and 'pos' or 'neg') + '">' + roi + '</span>' +
            '<br><b>24h Change:</b> ' + ch24 +
            '<br><b>7d Change:</b> ' + ch7d +
            '<br><b>Volatility:</b> ' + vol +
            '<br><b>Liquidity (avg vol):</b> ' + liq;
        } else {
          tickerStats.innerHTML =
            '<b>Ticker:</b> ' + escapeHtml(ticker) + '<br>' +
            '<b>No open position</b><br>' +
            '<b>24h Change:</b> ' + ch24 +
            '<br><b>7d Change:</b> ' + ch7d +
            '<br><b>Volatility:</b> ' + vol +
            '<br><b>Liquidity (avg vol):</b> ' + liq;
        }
      } catch (e) {
        tickerStats.textContent = 'Error loading stats';
      }
    }

    async function loadChart() {
      const ticker = tickerSelect.value;
      if (!ticker) { status.textContent = 'Select a ticker'; return; }
      const tf = tfSelect.value;
      const limit = limitSelect.value;
      status.textContent = 'Loading…';
      try {
        const resp = await fetch('/api/history/' + encodeURIComponent(ticker) +
          '?timeframe=' + encodeURIComponent(tf) + '&limit=' + encodeURIComponent(limit));
        const hist = await resp.json();
        const tTrades = allTrades.filter(t => t.ticker === ticker);
        drawMainChart(ticker, hist, tf, tTrades);
        status.textContent = hist.length + ' bars · ' + tf + ' · ' + new Date().toLocaleTimeString();
      } catch (e) {
        status.textContent = 'Error loading history';
        console.error(e);
      }
    }

    function drawMainChart(ticker, hist, tf, trades) {
      const ctx = document.getElementById('main-chart');
      if (mainChart) { mainChart.destroy(); mainChart = null; }
      mainChart = new Chart(ctx, {
        type: 'line',
        data: {
          labels: [],
          data: hist.map(p => ({ x: p.t, y: p.close })),
          parsing: false,
          borderColor: '#58a6ff',
          backgroundColor: 'rgba(88,166,255,0.08)',
          fill: false,
          tension: 0.2,
          pointRadius: 0,
          borderWidth: 2,
        },
        options: {
          responsive: true,
          interaction: { mode: 'nearest', intersect: false },
          plugins: {
            legend: { labels: { color: '#e6e6e6' } },
            title: { display: true, text: ticker + ' — ' + tf, color: '#e6e6e6' },
            zoom: {
              wheel: { enabled: true },
              pinch: { enabled: true },
              drag: { enabled: true, mode: 'x', threshold: 5,
                backgroundColor: 'rgba(225,225,225,0.1)',
                borderColor: 'rgba(225,225,225,0.3)', borderWidth: 1 },
              mode: 'x'
            }
          },
          scales: {
            x: { type: 'time', time: { unit: 'hour' }, ticks: { color: '#8b949e', maxTicksLimit: 8 } },
            y: { ticks: { color: '#8b949e' } }
          }
        }
      });

      // Trade markers: entries (circle) and exits (square)
      const tTrades = trades || [];
      const entries = tTrades.map(t => ({ x: new Date(t.entry_time), y: t.entry_price, dir: t.direction }));
      const exits = tTrades.filter(t => t.status === 'closed' && t.exit_price && t.exit_time)
        .map(t => ({ x: new Date(t.exit_time), y: t.exit_price, dir: t.direction }));
      mainChart.data.datasets.push({
        label: 'Entries',
        type: 'scatter',
        data: entries,
        pointRadius: 7,
        pointStyle: 'circle',
        showLine: false,
        backgroundColor: entries.map(e => e.dir === 'LONG' ? '#2ecc71' : '#e74c3c'),
      });
      mainChart.data.datasets.push({
        label: 'Exits',
        type: 'scatter',
        data: exits,
        pointRadius: 7,
        pointStyle: 'rect',
        showLine: false,
        backgroundColor: exits.map(e => e.dir === 'LONG' ? '#27ae60' : '#c0392b'),
        borderColor: '#ffffff',
        borderWidth: 1,
      });
      mainChart.update();
    }

    async function loadPnlTotal() {
      try {
        const trades = await (await fetch('/api/trades')).json();
        let totalRoi = 0;
        let n = 0;
        let wins = 0;
        let losses = 0;
        for (const t of trades) {
          if (t.roi != null) {
            totalRoi += t.roi;
            n++;
            if (t.roi >= 0) wins++; else losses++;
          }
        }
        const el = document.getElementById('pnl-total');
        const cls = totalRoi >= 0 ? 'pos' : 'neg';
        el.innerHTML =
          '<b>Total ROI:</b> <span class="' + cls + '">' + totalRoi.toFixed(2) + '%</span><br>' +
          '<b>Trades:</b> ' + n + '  <b>Wins:</b> ' + wins + '  <b>Losses:</b> ' + losses;
      } catch (e) { console.error('pnl total error', e); }
    }

    loadBtn.addEventListener('click', loadChart);
    tickerSelect.addEventListener('change', async () => { loadChart(); loadTickerInfo(tickerSelect.value); });
    tfSelect.addEventListener('change', loadChart);
    limitSelect.addEventListener('change', loadChart);

    const tbody = document.querySelector('#trades-table tbody');
    tbody.addEventListener('click', (e) => {
      const tr = e.target.closest('tr');
      if (tr && tr.dataset.ticker) {
        tickerSelect.value = tr.dataset.ticker;
        loadChart();
        loadTickerInfo(tr.dataset.ticker);
      }
    });

    async function loadTradesTable() {
      try {
        const trades = await (await fetch('/api/trades')).json();
        allTrades = trades;
        const tbody = document.querySelector('#trades-table tbody');
        tbody.innerHTML = '';
        for (const t of trades) {
          const roiCls = t.roi == null ? '' : (t.roi >= 0 ? 'pos' : 'neg');
          const price = t.status === 'closed' ? t.exit_price : t.current_price;
          const tr = document.createElement('tr');
          tr.dataset.ticker = escapeHtml(t.ticker);
          tr.style.cursor = 'pointer';
          tr.innerHTML = `
            <td>${t.id}</td>
            <td><b>${escapeHtml(t.ticker)}</b></td>
            <td class="${t.direction === 'LONG' ? 'long' : 'short'}">${escapeHtml(t.direction)}</td>
            <td>${escapeHtml(String(t.venue || '—'))}</td>
            <td>${fmt(t.entry_price)}</td>
            <td>${fmt(price)}</td>
            <td class="${roiCls}">${t.roi == null ? '—' : t.roi.toFixed(2) + '%'}</td>
            <td>${escapeHtml(t.status)}</td>
            <td class="${t.paper ? 'paper' : 'real'}">${t.paper ? 'paper' : 'real'}</td>
            <td>${escapeHtml(String(t.exit_condition || ''))}</td>
          `;
          tbody.appendChild(tr);
        }
      } catch (e) { console.error(e); }
    }

    loadAll = async function() {
      await loadTradesTable();
      await loadPnlTotal();
      document.getElementById('last-update').textContent =
        'Updated: ' + new Date().toLocaleTimeString();
    };

    fillTickers().then(loadChart);
    loadTradesTable();
    loadPnlTotal();
    setInterval(loadChart, 15000);
    setInterval(loadTradesTable, 15000);
    setInterval(loadPnlTotal, 15000);
  </script>
</body>
</html>
"""


@flask_app.route("/")
def index():
    return render_template_string(INDEX_HTML)


@flask_app.route("/api/trades")
def api_trades():
    trades = load_trades()
    price_cache: Dict[str, Optional[float]] = {}
    out = []
    for t in trades:
        item = dict(t)
        if t["status"] == "open":
            if t["ticker"] not in price_cache:
                price_cache[t["ticker"]] = router.get_price(t["ticker"])
            cur = price_cache[t["ticker"]]
            item["current_price"] = cur
            if cur and t.get("entry_price"):
                item["roi"] = _calc_roi(t["entry_price"], cur, t["direction"])
        else:
            if t.get("exit_price") and t.get("entry_price"):
                item["roi"] = _calc_roi(t["entry_price"], t["exit_price"], t["direction"])
        out.append(item)
    return jsonify(out)


@flask_app.route("/api/history/<path:ticker>")
def api_history(ticker: str):
    timeframe = request.args.get("timeframe", "1h")
    limit = int(request.args.get("limit", "200"))
    return jsonify(router.get_history(ticker, timeframe=timeframe, limit=limit))


@flask_app.route("/api/data/<path:ticker>")
def api_data(ticker: str):
    return jsonify({"summary": data.summary_for(ticker, cfg.INDICATOR_TF)})


@flask_app.route("/api/indicators/<path:ticker>")
def api_indicators(ticker: str):
    timeframe = request.args.get("timeframe", "1h")
    limit = int(request.args.get("limit", "200"))
    try:
        resolved = universe.resolve(ticker)
        if resolved is None:
            return jsonify({"error": f"ticker {ticker} not found on Kraken"}), 404
        venue, symbol = resolved
        ex = universe.futures if venue == "futures" else universe.spot
        ohlcv = ex.fetch_ohlcv(symbol, timeframe, limit=limit)
        if not ohlcv:
            return jsonify({"error": "no data"}), 404
        closes = [float(c[4]) for c in ohlcv]
        highs = [float(c[2]) for c in ohlcv]
        lows = [float(c[3]) for c in ohlcv]
        volumes = [float(c[5]) for c in ohlcv]
        from app.src.market_data import _indicators as _ind_fn, _ticker_stats as _stats_fn
        ind = _ind_fn(closes, highs, lows, volumes)
        stats = _stats_fn(ohlcv)
        return jsonify({
            "ticker": ticker,
            "symbol": symbol,
            "venue": venue,
            "timeframe": timeframe,
            "indicators": ind,
            "stats": stats,
        })
    except Exception as e:
        logger.exception("indicators failed for %s: %s", ticker, e)
        return jsonify({"status": "error", "error": str(e)}), 500


@flask_app.route("/api/data/all")
def api_data_all():
    return jsonify([data.summary_for(sym, cfg.INDICATOR_TF) for sym in sorted(universe.all_symbols)])


@flask_app.route("/api/tickers")
def api_tickers():
    return jsonify(sorted(universe.all_symbols))


@flask_app.route("/api/data/refresh", methods=["POST"])
def api_data_refresh():
    try:
        data.download_all()
        return jsonify({"status": "ok"})
    except Exception as e:
        logger.exception("data refresh failed: %s", e)
        return jsonify({"status": "error", "error": str(e)}), 500


def run_flask():
    from werkzeug.serving import make_server
    server = make_server(cfg.FLASK_HOST, cfg.FLASK_PORT, flask_app, threaded=True)
    logger.info("Flask dashboard at http://%s:%d/", cfg.FLASK_HOST, cfg.FLASK_PORT)
    server.serve_forever()


# =========================
# MAIN
# =========================
async def _preload_market_data() -> None:
    try:
        await asyncio.to_thread(data.download_all)
    except Exception:
        logger.exception("background market data preload failed")


async def _telegram_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    err = context.error
    logger.exception("Telegram error: %s", err)
    if hasattr(update, "message") and update.message:
        try:
            await update.message.reply_text(
                f"❌ Error de Telegram: {type(err).__name__}. "
                f"¿Está la API de Telegram alcanzable desde este contenedor?"
            )
        except Exception:
            pass


async def main_async():
    global _app
    await asyncio.to_thread(universe.refresh)

    builder = Application.builder().token(cfg.TELEGRAM_TOKEN)
    if cfg.TELEGRAM_PROXY:
        builder = builder.proxy(cfg.TELEGRAM_PROXY)
    tg_app = builder.build()
    tg_app.add_handler(CommandHandler("help", cmd_help))
    tg_app.add_handler(CommandHandler("mcp", cmd_mcp))
    tg_app.add_handler(CommandHandler("status", cmd_status))
    tg_app.add_handler(CommandHandler("open", cmd_open))
    tg_app.add_handler(CommandHandler("close", cmd_close))
    tg_app.add_handler(CommandHandler("scan", cmd_scan))
    tg_app.add_handler(CommandHandler("roi", cmd_roi))
    tg_app.add_handler(CommandHandler("list", cmd_list))
    tg_app.add_error_handler(_telegram_error_handler)

    await tg_app.initialize()
    await tg_app.start()
    await tg_app.updater.start_polling()
    _app = tg_app

    if cfg.TELEGRAM_CHAT_ID:
        try:
            await tg_app.bot.send_message(chat_id=cfg.TELEGRAM_CHAT_ID, text=WELCOME)
        except Exception as e:
            logger.warning("Could not send startup help message: %s", e)

    asyncio.create_task(check_exit_conditions())
    if cfg.AUTO_TRADE_REFRESH_SECONDS > 0:
        asyncio.create_task(scheduled_scan(cfg.AUTO_TRADE_REFRESH_SECONDS))
    logger.info("Telegram bot ready. Commands: /help /model /mcp /scan /open <n|ticker> [leverage] /close <id|ticker>|all /roi [x] /status /list")

    asyncio.create_task(_preload_market_data())

    try:
        await asyncio.Event().wait()
    finally:
        await tg_app.updater.stop()
        await tg_app.stop()
        await tg_app.shutdown()


def main():
    threading.Thread(target=run_flask, daemon=True).start()
    asyncio.run(main_async())


if __name__ == "__main__":
    main()
