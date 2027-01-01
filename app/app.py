import asyncio
import httpx
import json
import logging
import os
import re
import sys
import threading
import traceback
from datetime import datetime, timedelta
from pathlib import Path
from statistics import mean, stdev
from typing import Any, Dict, List, Optional, Set, Tuple

import ccxt
from flask import Flask, jsonify, render_template_string
from opencode_agent_sdk import SDKClient, AgentOptions
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
)

# =========================
# CONFIG
# =========================
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "YOUR_TOKEN_HERE")
TELEGRAM_CHAT_ID = int(os.getenv("TELEGRAM_CHAT_ID", "0"))

OPENCODE_SERVER_URL = os.getenv("OPENCODE_SERVER_URL", "http://localhost:54321")
MCP_SERVER_NAME = "opencode-macro"
MCP_TOOL_NAME = "run_macro_strategy"
OPENCODE_MODEL = os.getenv("OPENCODE_MODEL", "claude-sonnet-4-5")

TRADES_FILE = Path("trades.json")
MONITOR_INTERVAL_SECONDS = 10
TRADE_SIZE_USD = float(os.getenv("TRADE_SIZE_USD", "100"))

# Market data + indicators
DATA_DIR = Path("market_data")
TIMEFRAMES = ["1h", "4h", "1d"]
OHLCV_LIMIT = 200
INDICATOR_TF = "1h"

# Pipeline thresholds (stability + deterministic execution)
MACRO_TF = "1d"        # macro context / EMA200
TIMING_TF = "1h"       # entry timing / RSI / ATR
SCORE_THRESHOLD = float(os.getenv("SCORE_THRESHOLD", "60"))
TOP_N = int(os.getenv("TOP_N", "5"))

# Kraken
KRAKEN_API_KEY = os.getenv("KRAKEN_API_KEY", "")
KRAKEN_SECRET = os.getenv("KRAKEN_SECRET", "")
PAPER_MODE = os.getenv("PAPER_MODE", "true").lower() == "true"

FLASK_HOST = os.getenv("FLASK_HOST", "0.0.0.0")
FLASK_PORT = int(os.getenv("FLASK_PORT", "5002"))

TOKEN_PATTERNS = [re.compile(r"bot\d+:[0-9A-Za-z_-]{10,}")]
if TELEGRAM_TOKEN and TELEGRAM_TOKEN != "YOUR_TOKEN_HERE":
    TOKEN_PATTERNS.append(re.compile(re.escape(TELEGRAM_TOKEN)))
LOG_FORMAT = "%(asctime)s | %(levelname)s | %(name)s | %(message)s"


def redact(text: str) -> str:
    for pattern in TOKEN_PATTERNS:
        text = pattern.sub("botREDACTED", text)
    return text


class RedactFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


class RedactTelegramToken(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact(str(record.msg))
        if record.args:
            record.args = tuple(
                redact(arg) if isinstance(arg, str) else arg
                for arg in record.args
            )
        return True


def redact_excepthook(exc_type, exc_value, exc_tb) -> None:
    tb = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
    sys.stderr.write(redact(tb))


sys.excepthook = redact_excepthook

logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
handler = logging.getLogger().handlers[0]
handler.setFormatter(RedactFormatter(LOG_FORMAT))
handler.addFilter(RedactTelegramToken())
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("macro-trader")

_app: Optional[Application] = None
_trades_lock = threading.Lock()

# =========================
# KRAKEN UNIVERSE (spot + futures)
# =========================
class KrakenUniverse:
    """
    Loads Kraken Spot and Kraken Futures markets and builds categorized lists
    to inject into the macro prompt.
    """

    # Major cryptos always included regardless of volume
    CRYPTO_MAJORS = {
        "BTC", "ETH", "SOL", "XRP", "ADA", "DOGE", "BNB", "AVAX",
        "DOT", "LINK", "ATOM", "LTC", "NEAR", "APT", "ARB", "OP",
        "SUI", "TON", "TRX", "SHIB", "PEPE", "WIF", "INJ", "SEI", "TIA",
    }

    # Known xStocks (generic detection also catches X-suffixed USD pairs)
    XSTOCK_KNOWN = {
        "AAPLX", "TSLAX", "NVDAX", "AMZNX", "GOOGLX", "METAX", "MSFTX",
        "COINX", "MSTRX", "HOODX", "CRCLX", "SPYX", "QQQX", "GLDX",
        "AMDX", "INTCX", "SKHYX", "NFLXX", "JPMX", "VX", "MAX",
    }

    FOREX_BASES = {"EUR", "GBP", "CHF", "AUD", "JPY", "CAD", "NZD", "SEK", "NOK"}
    COMMODITY_BASES = {"XAU", "XAG", "WTI", "USOIL", "NG", "XPT", "XPD"}
    INDEX_BASES = {"SPX", "NDX", "US500", "US100", "NAS100", "SP500"}

    def __init__(self):
        params: Dict[str, Any] = {"enableRateLimit": True}
        if KRAKEN_API_KEY and KRAKEN_SECRET and not PAPER_MODE:
            params["apiKey"] = KRAKEN_API_KEY
            params["secret"] = KRAKEN_SECRET

        self.spot = ccxt.kraken(params)
        self.futures = ccxt.krakenfutures(params)

        self._loaded = False
        self.spot_markets: Dict[str, Any] = {}
        self.futures_markets: Dict[str, Any] = {}

        # Categorized lists (populated in refresh())
        self.crypto_spot: List[str] = []
        self.xstocks_spot: List[str] = []
        self.xstocks_futures: List[str] = []
        self.forex_futures: List[str] = []
        self.commodities_futures: List[str] = []
        self.indices_futures: List[str] = []
        self.all_symbols: Set[str] = set()

    def refresh(self) -> None:
        """Reload markets from Kraken and rebuild categories."""
        self.spot_markets = self.spot.load_markets()
        self.futures_markets = self.futures.load_markets()
        self._build_categories()
        self._loaded = True
        logger.info(
            "Kraken universe: %d spot, %d futures | crypto=%d xStocks=%d "
            "forex=%d commodities=%d indices=%d",
            len(self.spot_markets), len(self.futures_markets),
            len(self.crypto_spot), len(self.xstocks_spot) + len(self.xstocks_futures),
            len(self.forex_futures), len(self.commodities_futures), len(self.indices_futures),
        )

    def ensure_loaded(self) -> None:
        if not self._loaded:
            self.refresh()

    def _is_xstock(self, base: str, quote: str) -> bool:
        if quote != "USD":
            return False
        if base in self.XSTOCK_KNOWN:
            return True
        return len(base) >= 3 and base.endswith("X") and base.isupper()

    def _build_categories(self) -> None:
        self.crypto_spot.clear()
        self.xstocks_spot.clear()
        self.xstocks_futures.clear()
        self.forex_futures.clear()
        self.commodities_futures.clear()
        self.indices_futures.clear()
        self.all_symbols.clear()

        # --- Spot ---
        for sym, m in self.spot_markets.items():
            if not m.get("spot"):
                continue
            base = (m.get("base") or "").upper()
            quote = (m.get("quote") or "").upper()
            if quote not in {"USD", "USDT", "USDC", "EUR"}:
                continue
            self.all_symbols.add(sym)
            if self._is_xstock(base, quote):
                self.xstocks_spot.append(sym)
            elif base in self.CRYPTO_MAJORS:
                self.crypto_spot.append(sym)

        # --- Futures ---
        for sym, m in self.futures_markets.items():
            if not (m.get("swap") or m.get("contract")):
                continue
            base = (m.get("base") or "").upper()
            quote = (m.get("quote") or "").upper()
            if quote not in {"USD"}:
                continue
            self.all_symbols.add(sym)
            if self._is_xstock(base, quote):
                self.xstocks_futures.append(sym)
            elif base in self.FOREX_BASES:
                self.forex_futures.append(sym)
            elif base in self.COMMODITY_BASES:
                self.commodities_futures.append(sym)
            elif base in self.INDEX_BASES:
                self.indices_futures.append(sym)

        for lst in (self.crypto_spot, self.xstocks_spot, self.xstocks_futures,
                    self.forex_futures, self.commodities_futures, self.indices_futures):
            lst.sort()

    def resolve(self, ticker: str) -> Optional[Tuple[str, str]]:
        """
        Given a ticker returned by the MCP, return (venue, ccxt_symbol).
        venue ∈ {'spot', 'futures'}.
        Tries common variants: AAPL → AAPLX/USD, EUR → EUR/USD:USD, etc.
        """
        self.ensure_loaded()
        t = ticker.strip()

        # 1) Exact match in spot
        if t in self.spot_markets:
            return "spot", t

        # 2) Exact match in futures
        if t in self.futures_markets:
            return "futures", t

        # 3) Normalize: add X to base if it's an xStock without suffix
        upper = t.upper()
        candidates: List[str] = []

        if not upper.endswith("X") and "/" not in upper:
            candidates.append(f"{upper}X/USD")
            candidates.append(f"{upper}X/USD:USD")
        if upper.endswith("X") and "/" not in upper:
            candidates.append(f"{upper}/USD")
            candidates.append(f"{upper}/USD:USD")
        if upper in self.FOREX_BASES:
            candidates.append(f"{upper}/USD:USD")
        if upper in self.COMMODITY_BASES:
            candidates.append(f"{upper}/USD:USD")
        if upper in self.INDEX_BASES:
            candidates.append(f"{upper}/USD:USD")

        for c in candidates:
            if c in self.spot_markets:
                return "spot", c
            if c in self.futures_markets:
                return "futures", c

        return None

    # --- Dynamic prompt builder ---
    def build_prompt(self) -> str:
        self.ensure_loaded()

        def fmt(lst: List[str], limit: int = 120) -> str:
            items = lst[:limit]
            suffix = f" … (+{len(lst)-limit} more)" if len(lst) > limit else ""
            return ", ".join(items) + suffix

        crypto_str = fmt(self.crypto_spot, 60)
        xspot_str = fmt(self.xstocks_spot, 120)
        xfut_str = fmt(self.xstocks_futures, 120)
        fx_str = fmt(self.forex_futures, 40)
        cmd_str = fmt(self.commodities_futures, 20)
        idx_str = fmt(self.indices_futures, 10)

        return f"""Act as a global macro strategist. Read news from the last 24h in multiple languages (English, Spanish, Chinese, Japanese, Russian, Arabic) and detect events that move markets.

## Tickers AVAILABLE on Kraken (you can only choose from this list)

**Crypto spot (quote USD/USDT):**
{crypto_str}

**xStocks spot (tokenized equities, quote USD):**
{xspot_str}

**xStocks perpetuals (Kraken Futures):**
{xfut_str}

**Forex perpetuals (Kraken Futures):**
{fx_str}

**Commodity perpetuals (Kraken Futures):**
{cmd_str}

**Index perpetuals (Kraken Futures):**
{idx_str}

## Instruction

For each relevant macro event, choose the MOST DIRECTLY affected ticker from the list above and return ONLY this table:

| Ticker | Direction (LONG/SHORT) | Intensity (0-5 icons, 5=extreme, 0="0") | Hold (hours/days/weeks) | Deterministic exit |

Rules:
- **Ticker must be EXACTLY one of the symbols listed above.** Do not invent tickers. If an asset is not in the list, do not include it.
- When a "Diagnosis" section is provided, treat EMA50/EMA200, RSI14, ATR14 and volume as reference only — never as a trade signal. The final execution decision is deterministic (score threshold + liquidity), not the MCP.
- Intensity = icon strength 0-5: "0" = no edge, "●●●●●" = extreme (strong catalyst, not priced-in, high gap risk). Output intensity as the icon string only, e.g. "●●●".
- Deterministic exit = objective and verifiable condition to close (e.g. "close if it loses X", "close when data Y is published", "close if spread Z crosses W", "close after N days"). No "when convenient".
- Maximum 10 rows. If there is no clear edge, say so.
- Cite source and date of each news item. If data is missing, write "insufficient".
- Not financial advice.

Conditions may be deterministic (stoploss, trailing, etc) and conditions that are in turn executed via MCP (The minister of country X has said..., the IMF has predicted...)."""


universe = KrakenUniverse()

# =========================
# TRADES (JSON)
# =========================
def load_trades() -> List[Dict[str, Any]]:
    with _trades_lock:
        if not TRADES_FILE.exists():
            return []
        with TRADES_FILE.open("r", encoding="utf-8") as f:
            return json.load(f)


def save_trades(trades: List[Dict[str, Any]]) -> None:
    with _trades_lock:
        with TRADES_FILE.open("w", encoding="utf-8") as f:
            json.dump(trades, f, ensure_ascii=False, indent=2)


def next_trade_id(trades: List[Dict[str, Any]]) -> int:
    return max([t["id"] for t in trades], default=0) + 1


# =========================
# KRAKEN ROUTER
# =========================
class KrakenRouter:
    def get_exchange(self, venue: str):
        return universe.futures if venue == "futures" else universe.spot

    def get_price(self, ticker: str) -> Optional[float]:
        resolved = universe.resolve(ticker)
        if resolved is None:
            logger.warning("Cannot resolve ticker %s on Kraken", ticker)
            return None
        venue, symbol = resolved
        try:
            t = self.get_exchange(venue).fetch_ticker(symbol)
            return float(t["last"])
        except Exception as e:
            logger.warning("get_price(%s → %s/%s): %s", ticker, venue, symbol, e)
            return None

    def get_history(self, ticker: str, limit: int = 168) -> List[Dict[str, Any]]:
        resolved = universe.resolve(ticker)
        if resolved is None:
            return []
        venue, symbol = resolved
        try:
            ohlcv = self.get_exchange(venue).fetch_ohlcv(symbol, "1h", limit=limit)
            return [{"t": int(ts), "close": float(c)} for ts, o, h, l, c, v in ohlcv]
        except Exception as e:
            logger.warning("get_history(%s): %s", ticker, e)
            return []

    def open_position(self, ticker: str, direction: str, size_usd: float) -> Optional[Dict[str, Any]]:
        resolved = universe.resolve(ticker)
        if resolved is None:
            logger.warning("Ticker %s does not resolve on Kraken", ticker)
            return None
        venue, symbol = resolved
        price = self.get_price(ticker)
        if price is None:
            return None
        size = size_usd / price

        if PAPER_MODE:
            return {"venue": venue, "symbol": symbol, "paper": True, "price": price, "size": size}

        try:
            ex = self.get_exchange(venue)
            side = "buy" if direction == "LONG" else "sell"
            order = ex.create_market_order(symbol, side, size)
            return {"venue": venue, "symbol": symbol, "paper": False,
                    "price": price, "size": size, "order_id": order.get("id")}
        except Exception as e:
            logger.exception("Kraken order failed %s %s: %s", venue, symbol, e)
            return None

    def close_position(self, trade: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        price = self.get_price(trade["ticker"])
        if price is None:
            return None
        if trade.get("paper") or PAPER_MODE:
            return {"price": price, "paper": True}
        try:
            venue = trade.get("venue")
            symbol = trade.get("symbol")
            ex = self.get_exchange(venue)
            side = "sell" if trade["direction"] == "LONG" else "buy"
            order = ex.create_market_order(symbol, side, trade["size"])
            return {"price": price, "order_id": order.get("id")}
        except Exception as e:
            logger.exception("Kraken close failed: %s", e)
            return None


# =========================
# MARKET DATA DOWNLOAD + INDICATORS (stdlib; swap in ta-lib when available)
# =========================
def _rsi(closes: List[float], period: int = 14) -> Optional[float]:
    if len(closes) < period + 1:
        return None
    gains: List[float] = []
    losses: List[float] = []
    for i in range(1, len(closes)):
        change = closes[i] - closes[i - 1]
        gains.append(max(change, 0.0))
        losses.append(max(-change, 0.0))
    avg_gain = mean(gains[-period:])
    avg_loss = mean(losses[-period:])
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def _ema(values: List[float], period: int) -> Optional[float]:
    if len(values) < period:
        return None
    k = 2.0 / (period + 1.0)
    ema = mean(values[:period])
    for v in values[period:]:
        ema = v * k + ema * (1.0 - k)
    return ema


def _atr(highs: List[float], lows: List[float], closes: List[float], period: int = 14) -> Optional[float]:
    if len(closes) < period + 1:
        return None
    trs: List[float] = []
    for i in range(1, len(closes)):
        trs.append(max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        ))
    return mean(trs[-period:])


def _indicators(closes: List[float], highs: Optional[List[float]] = None, lows: Optional[List[float]] = None, volumes: Optional[List[float]] = None) -> Dict[str, Optional[float]]:
    # Orthogonal base set: trend (EMA50/EMA200), momentum (RSI), volatility (ATR), volume.
    # SMA, ROC and dispersion duplicates are NOT sent to the MCP; they live only as optional
    # diagnosis if someone re-adds them later. The MCP never decides on them.
    return {
        "ema50": _ema(closes, 50),
        "ema200": _ema(closes, 200),
        "rsi14": _rsi(closes),
        "atr14": _atr(highs, lows, closes) if highs is not None and lows is not None else None,
        "volume": float(volumes[-1]) if volumes else None,
    }


def _composite_score(ind_daily: Dict[str, Optional[float]], ind_hourly: Dict[str, Optional[float]], last: float, direction: str) -> int:
    """Composite score 0-100 from orthogonal indicators only. No MCP involved."""
    score = 0
    d = ind_daily
    h = ind_hourly

    # Trend alignment (daily): price vs EMA50/EMA200, must agree with news direction.
    if d["ema50"] is not None and d["ema200"] is not None and last:
        bull = last > d["ema50"] > d["ema200"]
        bear = last < d["ema50"] < d["ema200"]
        aligned = (direction == "LONG" and bull) or (direction == "SHORT" and bear)
        score += 30 if aligned else (10 if (bull or bear) else 0)

    # Momentum (hourly RSI): room to move, not over-extended.
    rsi = h["rsi14"]
    if rsi is not None:
        if 40 <= rsi <= 60:
            score += 20
        elif 30 <= rsi < 40 or 60 < rsi <= 70:
            score += 10

    # Volatility (hourly ATR relative to price): enough move room.
    atr = h["atr14"]
    if atr is not None and last and atr / last > 0.005:
        score += 20

    # Volume: last hourly candle traded (liquidity proxy).
    if h["volume"] is not None and h["volume"] > 0:
        score += 15

    return min(score, 100)


class KrakenData:
    def __init__(self, universe: "KrakenUniverse"):
        self.universe = universe
        DATA_DIR.mkdir(parents=True, exist_ok=True)

    def _path(self, symbol: str, timeframe: str) -> Path:
        safe = symbol.replace("/", "_").replace(":", "_")
        return DATA_DIR / timeframe / f"{safe}.json"

    def download_ohlcv(self, symbol: str, timeframe: str, venue: str, limit: int = OHLCV_LIMIT) -> List[List[float]]:
        ex = self.universe.futures if venue == "futures" else self.universe.spot
        try:
            ohlcv = ex.fetch_ohlcv(symbol, timeframe, limit=limit)
        except Exception as e:
            logger.warning("download_ohlcv(%s %s %s): %s", symbol, timeframe, venue, e)
            return []
        path = self._path(symbol, timeframe)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            path.write_text(json.dumps(ohlcv), encoding="utf-8")
        except Exception as e:
            logger.warning("write_ohlcv(%s): %s", path, e)
        return ohlcv

    def download_all(self, timeframes: List[str] = TIMEFRAMES, limit: int = OHLCV_LIMIT) -> None:
        self.universe.ensure_loaded()
        seen: Set[str] = set()
        for sym in self.universe.all_symbols:
            if sym in seen:
                continue
            seen.add(sym)
            venue, _ = self.universe.resolve(sym) or ("spot", sym)
            for tf in timeframes:
                self.download_ohlcv(sym, tf, venue, limit=limit)

    def download_for(self, symbols: List[str], timeframes: List[str] = TIMEFRAMES, limit: int = OHLCV_LIMIT) -> None:
        self.universe.ensure_loaded()
        seen: Set[str] = set()
        for sym in symbols:
            if sym in seen:
                continue
            seen.add(sym)
            venue, _ = self.universe.resolve(sym) or ("spot", sym)
            for tf in timeframes:
                self.download_ohlcv(sym, tf, venue, limit=limit)

    def summary_for(self, symbol: str, timeframe: str = INDICATOR_TF) -> str:
        path = self._path(symbol, timeframe)
        if not path.exists():
            return f"{symbol}: no data"
        try:
            ohlcv = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return f"{symbol}: unreadable data"
        if not ohlcv:
            return f"{symbol}: empty data"
        closes = [float(c[4]) for c in ohlcv]
        highs = [float(c[2]) for c in ohlcv]
        lows = [float(c[3]) for c in ohlcv]
        volumes = [float(c[5]) for c in ohlcv]
        ind = _indicators(closes, highs, lows, volumes)
        last = closes[-1]
        ema50 = ind["ema50"]
        ema200 = ind["ema200"]
        rsi = ind["rsi14"]
        atr = ind["atr14"]
        vol = ind["volume"]
        parts = [f"{symbol}@{timeframe} close={last:.4f}"]
        if ema50 is not None:
            parts.append(f"ema50={ema50:.4f}")
        if ema200 is not None:
            parts.append(f"ema200={ema200:.4f}")
        if rsi is not None:
            parts.append(f"rsi14={rsi:.1f}")
        if atr is not None:
            parts.append(f"atr14={atr:.4f}")
        if vol is not None:
            parts.append(f"vol={vol:.0f}")
        return " | ".join(parts)

    def indicators_for(self, symbol: str, timeframe: str = INDICATOR_TF) -> Optional[Dict[str, Any]]:
        path = self._path(symbol, timeframe)
        if not path.exists():
            return None
        try:
            ohlcv = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not ohlcv:
            return None
        closes = [float(c[4]) for c in ohlcv]
        highs = [float(c[2]) for c in ohlcv]
        lows = [float(c[3]) for c in ohlcv]
        volumes = [float(c[5]) for c in ohlcv]
        return {"last": closes[-1], "indicators": _indicators(closes, highs, lows, volumes)}


data = KrakenData(universe)


router = KrakenRouter()

# =========================
# MCP CLIENT
# =========================
class OpenCodeMCP:
    def __init__(self):
        self._client: Optional[SDKClient] = None

    async def _ensure_client(self) -> SDKClient:
        if self._client is None:
            options = AgentOptions(
                model=OPENCODE_MODEL,
                server_url=OPENCODE_SERVER_URL,
                mcp_servers={MCP_SERVER_NAME: {"enabled": True}},
                allowed_tools=[f"mcp__{MCP_SERVER_NAME}__{MCP_TOOL_NAME}"],
            )
            self._client = SDKClient(options=options)
            await self._client.connect()
        return self._client

    async def _collect(self, client: SDKClient) -> str:
        chunks: List[str] = []
        async for msg in client.receive_response():
            if hasattr(msg, "content"):
                for block in msg.content:
                    if hasattr(block, "text"):
                        chunks.append(block.text)
        return "".join(chunks)

    async def _run(self, prompt: str) -> str:
        try:
            client = await self._ensure_client()
            await client.query(prompt)
            return await self._collect(client)
        except httpx.ConnectError:
            # The keep-alive connection to the OpenCode server went stale
            # (for example after a long market-data download). Drop the
            # cached client and retry once on a fresh connection.
            self._client = None
            client = await self._ensure_client()
            await client.query(prompt)
            return await self._collect(client)

    async def run_macro_prompt(self, prompt: str) -> str:
        return await self._run(prompt)

    async def ask_condition(self, condition: str) -> bool:
        prompt = ("Based on the latest news, reply ONLY with 'YES' or 'NO' "
                  f"to the following condition: {condition}")
        text = (await self._run(prompt)).strip().upper()
        return text.startswith("YES") or text.startswith("SI")


mcp_client = OpenCodeMCP()

# =========================
# TABLE PARSER
# =========================
def parse_macro_table(markdown: str) -> List[Dict[str, str]]:
    rows: List[Dict[str, str]] = []
    for line in markdown.strip().splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) < 5:
            continue
        if cells[0].lower() == "ticker" or set(cells[0]) <= {"-", ":"}:
            continue
        rows.append({
            "ticker": cells[0],
            "direction": cells[1].upper(),
            "intensity": _parse_intensity(cells[2]),
            "hold": cells[3],
            "exit": cells[4],
        })
    return rows


def _parse_intensity(raw: str) -> int:
    raw = raw.strip()
    if raw == "0":
        return 0
    return min(max(raw.count("●"), 0), 5)


# =========================
# OPEN / CLOSE
# =========================
async def open_trade_from_row(row: Dict[str, str]) -> Optional[Dict[str, Any]]:
    result = await asyncio.to_thread(router.open_position, row["ticker"], row["direction"], TRADE_SIZE_USD)
    if result is None:
        return None
    trades = load_trades()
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
    }
    trades.append(trade)
    save_trades(trades)
    logger.info("Trade opened: #%s %s", trade["id"], trade["ticker"])
    return trade


async def close_trade(trade_id: int, reason: str = "manual") -> Optional[Dict[str, Any]]:
    trades = load_trades()
    for t in trades:
        if t["id"] == trade_id and t["status"] == "open":
            result = await asyncio.to_thread(router.close_position, t)
            if result is None:
                return None
            t["exit_price"] = result["price"]
            t["exit_time"] = datetime.utcnow().isoformat()
            t["status"] = "closed"
            t["close_reason"] = reason
            save_trades(trades)
            logger.info("Trade closed: #%s %s", t["id"], t["ticker"])
            return t
    return None


def _calc_roi(entry: float, exit_price: float, direction: str) -> float:
    sign = 1 if direction == "LONG" else -1
    return (exit_price - entry) / entry * sign * 100


# =========================
# EXITS
# =========================
def is_price_based_exit(condition: str) -> Optional[float]:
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


def is_time_based_exit(condition: str) -> Optional[timedelta]:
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

                if not close:
                    delta = is_time_based_exit(cond)
                    if delta:
                        entry = datetime.fromisoformat(trade["entry_time"])
                        if datetime.utcnow() - entry >= delta:
                            close, reason = True, f"Time exit ({delta})"

                if not close and price_level is None and is_time_based_exit(cond) is None:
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
        await asyncio.sleep(MONITOR_INTERVAL_SECONDS)


# =========================
# NOTIFY
# =========================
async def notify(text: str) -> None:
    if _app is None or not TELEGRAM_CHAT_ID:
        logger.warning("notify: missing app/chat_id")
        return
    try:
        await _app.bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=text)
    except Exception as e:
        logger.warning("notify failed: %s", e)


# =========================
# OPPORTUNITIES
# =========================
LAST_SCAN: List[Dict[str, str]] = []

INTENSITY_ICONS = {0: "0", 1: "●", 2: "●●", 3: "●●●", 4: "●●●●", 5: "●●●●●"}

WELCOME = (
    "🤖 Macro-trader bot (Kraken).\n"
    "/help — list all commands\n"
    "/scan — refresh Kraken tickers, compute indicators, and run macro scan\n"
    "/open <n|ticker> — open a scan result immediately\n"
    "/close <id|ticker> — close a trade\n"
    "/roi [id|ticker] — ROI for a trade or all open trades\n"
    "/status — open trades and ROI\n"
    "/list — tradeable tickers on Kraken\n"
    f"🌐 Dashboard: http://127.0.0.1:{FLASK_PORT}/"
)


def trade_message(trade: Dict[str, Any]) -> str:
    icon = "🟢" if trade["direction"] == "LONG" else "🔴"
    return (
        f"{icon} Trade #{trade['id']} opened\n"
        f"{trade['ticker']} {trade['direction']} @ {trade['entry_price']:.4f}\n"
        f"Venue: {trade['venue']} | {'paper' if trade['paper'] else 'real'}\n"
        f"Exit: {trade['exit_condition']}"
    )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(WELCOME)


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    trades = [t for t in load_trades() if t["status"] == "open"]
    if not trades:
        await update.message.reply_text("No open trades.")
        return
    lines = ["📊 *Open trades*"]
    for t in trades:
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


async def cmd_scan(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text("🔎 Phase 1/3: scanning news for affected tickers…")
    try:
        # 1) Refresh Kraken universe
        await asyncio.to_thread(universe.refresh)

        # Phase 1: MCP filters tickers affected by recent news (no price data).
        prompt = universe.build_prompt()
        raw = await mcp_client.run_macro_prompt(prompt)
        rows = parse_macro_table(raw)

        if not rows:
            LAST_SCAN.clear()
            await update.message.reply_text("⚠️ No tickers affected by recent news.")
            return

        # Keep only candidates that resolve on Kraken (existence + venue).
        news: Dict[str, Dict[str, str]] = {r["ticker"]: r for r in rows}
        candidates: List[str] = []
        resolved: Dict[str, Tuple[str, str]] = {}
        for ticker, r in news.items():
            res = universe.resolve(ticker)
            if res is None:
                continue
            resolved[ticker] = res
            candidates.append(ticker)
        if not candidates:
            LAST_SCAN.clear()
            await update.message.reply_text("⚠️ No tradeable tickers affected by news.")
            return

        # Phase 2: download OHLCV for macro + timing timeframes only, score, rank, top-N.
        await update.message.reply_text(f"📊 Phase 2/3: scoring {len(candidates)} candidate(s)…")
        await asyncio.to_thread(data.download_for, candidates, timeframes=[MACRO_TF, TIMING_TF])

        scored = []
        for sym in candidates:
            venue, symbol = resolved[sym]
            daily = data.indicators_for(sym, MACRO_TF)
            hourly = data.indicators_for(sym, TIMING_TF)
            if not daily or not hourly:
                continue
            r = news[sym]
            score = _composite_score(daily["indicators"], hourly["indicators"], daily["last"], r["direction"])
            scored.append({
                "ticker": sym, "venue": venue, "symbol": symbol,
                "direction": r["direction"], "score": score,
                "last": daily["last"], "exit": r["exit"],
            })

        scored.sort(key=lambda x: x["score"], reverse=True)
        top = scored[:TOP_N]
        if not top:
            LAST_SCAN.clear()
            await update.message.reply_text("⚠️ No candidates with usable market data.")
            return

        # MCP once on the top-N, with base indicators as optional diagnosis only (not decision input).
        diag_lines = [data.summary_for(s["ticker"], TIMING_TF) for s in top]
        prompt = universe.build_prompt()
        prompt += "\n\n## Diagnosis (reference only — not a decision input)\n" + "\n".join(diag_lines)
        logger.info("Macro prompt built (%d chars)", len(prompt))
        raw = await mcp_client.run_macro_prompt(prompt)
        mcp_rows = parse_macro_table(raw)
        mcp_dir = {r["ticker"]: r for r in mcp_rows}

        # Phase 3: deterministic execution rule (score threshold + liquidity). No MCP call.
        valid_rows: List[Dict[str, str]] = []
        for s in top:
            if s["score"] < SCORE_THRESHOLD:
                continue
            mcp = mcp_dir.get(s["ticker"])
            valid_rows.append({
                "ticker": s["ticker"],
                "direction": mcp["direction"] if mcp else s["direction"],
                "intensity": str(mcp["intensity"]) if mcp else "3",
                "hold": mcp["hold"] if mcp else "",
                "exit": mcp["exit"] if mcp else s["exit"],
            })

        if not valid_rows:
            LAST_SCAN.clear()
            await update.message.reply_text(f"⚠️ No candidates passed the score threshold ({SCORE_THRESHOLD:.0f}).")
            return

        LAST_SCAN.clear()
        LAST_SCAN.extend(valid_rows)
        lines = [f"*Opportunities* (score ≥ {SCORE_THRESHOLD:.0f} — reply /open <n> or /open <ticker>):"]
        for i, r in enumerate(valid_rows, 1):
            icons = INTENSITY_ICONS.get(int(r.get('intensity', 0)), '0')
            lines.append(f"{i}. ||{icons}|| - ||{r['ticker']}|| - {r['direction']} — {r['exit']}")
        await update.message.reply_text("\n".join(lines), parse_mode="Markdown")
    except Exception as e:
        logger.exception("scan error: %s", e)
        await update.message.reply_text(f"❌ Error: {e}")


async def cmd_open(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.message.reply_text("Usage: /open <n|ticker>")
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
    trade = await open_trade_from_row(row)
    if trade is None:
        await update.message.reply_text(f"Could not open {row['ticker']} {row['direction']}.")
        return
    await update.message.reply_text(trade_message(trade))
    await notify(trade_message(trade))


async def cmd_close(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.message.reply_text("Usage: /close <id|ticker>")
        return
    query = context.args[0].strip()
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


def _trade_matches(trade: Dict[str, Any], query: str) -> bool:
    resolved = universe.resolve(query)
    return resolved is not None and universe.resolve(trade["ticker"]) == resolved


async def _trade_roi_line(trade: Dict[str, Any]) -> str:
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


async def cmd_roi(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    trades = load_trades()
    if not context.args:
        open_trades = [t for t in trades if t["status"] == "open"]
        if not open_trades:
            await update.message.reply_text("No open trades.")
            return
        lines = ["📊 *Open trade ROI*"]
        for t in open_trades:
            lines.append(await _trade_roi_line(t))
        await update.message.reply_text("\n".join(lines))
        return
    query = context.args[0].strip()
    if query.isdigit():
        t = next((x for x in trades if x["id"] == int(query)), None)
        if t is None:
            await update.message.reply_text(f"No trade #{query} found.")
            return
        await update.message.reply_text(await _trade_roi_line(t))
        return
    matches = [t for t in trades if _trade_matches(t, query)]
    if not matches:
        await update.message.reply_text(f"No trade for {query}.")
        return
    open_matches = [t for t in matches if t["status"] == "open"]
    if len(open_matches) == 1:
        await update.message.reply_text(await _trade_roi_line(open_matches[0]))
        return
    if open_matches:
        ids = ", ".join(f"#{t['id']}" for t in open_matches)
        await update.message.reply_text(f"Multiple open trades for {query}: {ids}. Use /roi <id>.")
        return
    await update.message.reply_text(await _trade_roi_line(matches[-1]))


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
    .chart-card { background:#161b22; border:1px solid #21262d; border-radius:8px; padding:14px; }
    .chart-card h3 { margin:0 0 8px; font-size:16px; }
    .chart-card .meta { color:#8b949e; font-size:12px; margin-top:8px; }
    .btn { background:#238636; color:#fff; border:0; padding:8px 14px; border-radius:6px; cursor:pointer; }
    .btn:hover { background:#2ea043; }
    .pill { display:inline-block; padding:2px 8px; border-radius:12px; background:#21262d; font-size:12px; }
  </style>
</head>
<body>
  <h1>Kraken Macro Trader</h1>
  <button class="btn" onclick="loadAll()">Refresh</button>
  <span id="last-update" style="color:#8b949e;font-size:12px;margin-left:10px;"></span>

  <h2>Trades</h2>
  <table id="trades-table">
    <thead><tr>
      <th>ID</th><th>Ticker</th><th>Dir</th><th>Venue</th><th>Entry</th>
      <th>Current/Exit</th><th>ROI</th><th>Status</th><th>Type</th><th>Exit condition</th>
    </tr></thead>
    <tbody></tbody>
  </table>

  <h2>Charts per pair</h2>
  <div class="charts" id="charts"></div>

  <script>
    const charts = {};

    function fmt(x) { return x == null ? '—' : Number(x).toFixed(4); }

    async function loadAll() {
      try {
        const trades = await (await fetch('/api/trades')).json();
        renderTable(trades);
        await renderCharts(trades);
        document.getElementById('last-update').textContent =
          'Updated: ' + new Date().toLocaleTimeString();
      } catch (e) {
        console.error(e);
      }
    }

    function renderTable(trades) {
      const tbody = document.querySelector('#trades-table tbody');
      tbody.innerHTML = '';
      for (const t of trades) {
        const tr = document.createElement('tr');
        const roiCls = t.roi == null ? '' : (t.roi >= 0 ? 'pos' : 'neg');
        const price = t.status === 'closed' ? t.exit_price : t.current_price;
        tr.innerHTML = `
          <td>${t.id}</td>
          <td><b>${t.ticker}</b></td>
          <td class="${t.direction === 'LONG' ? 'long' : 'short'}">${t.direction}</td>
          <td>${t.venue || '—'}</td>
          <td>${fmt(t.entry_price)}</td>
          <td>${fmt(price)}</td>
          <td class="${roiCls}">${t.roi == null ? '—' : t.roi.toFixed(2) + '%'}</td>
          <td>${t.status}</td>
          <td class="${t.paper ? 'paper' : 'real'}">${t.paper ? 'paper' : 'real'}</td>
          <td>${t.exit_condition || ''}</td>
        `;
        tbody.appendChild(tr);
      }
    }

    async function renderCharts(trades) {
      const byTicker = {};
      for (const t of trades) {
        (byTicker[t.ticker] = byTicker[t.ticker] || []).push(t);
      }
      const container = document.getElementById('charts');
      const tickers = Object.keys(byTicker);

      for (const existing of Object.keys(charts)) {
        if (!tickers.includes(existing)) {
          charts[existing].destroy();
          delete charts[existing];
          document.getElementById('card-' + existing)?.remove();
        }
      }

      for (const ticker of tickers) {
        let card = document.getElementById('card-' + ticker);
        if (!card) {
          card = document.createElement('div');
          card.className = 'chart-card';
          card.id = 'card-' + ticker;
          card.innerHTML = `<h3>${ticker}</h3>
            <canvas id="chart-${ticker}" height="200"></canvas>
            <div class="meta" id="meta-${ticker}"></div>`;
          container.appendChild(card);
        }
        const hist = await (await fetch('/api/history/' + encodeURIComponent(ticker))).json();
        drawChart(ticker, hist, byTicker[ticker]);
      }
    }

    function drawChart(ticker, hist, trades) {
      const ctx = document.getElementById('chart-' + ticker);
      const labels = hist.map(p => new Date(p.t).toLocaleString());
      const data = hist.map(p => p.close);

      const metaEl = document.getElementById('meta-' + ticker);
      metaEl.innerHTML = trades.map(t => {
        const tag = t.status === 'closed' ? 'closed' : 'open';
        const dir = t.direction === 'LONG'
          ? '<span class="long">LONG</span>'
          : '<span class="short">SHORT</span>';
        return `<div><span class="pill">#${t.id}</span> ${dir} @ ${fmt(t.entry_price)} `
             + `→ ${t.status === 'closed' ? fmt(t.exit_price) : 'live'} (${tag})</div>`;
      }).join('');

      if (charts[ticker]) charts[ticker].destroy();

      const entryPoints = trades.map(t => ({
        x: labels[findClosestIdx(hist, new Date(t.entry_time).getTime())],
        y: t.entry_price,
      }));
      const exitPoints = trades
        .filter(t => t.status === 'closed' && t.exit_time)
        .map(t => ({
          x: labels[findClosestIdx(hist, new Date(t.exit_time).getTime())],
          y: t.exit_price,
        }));

      charts[ticker] = new Chart(ctx, {
        type: 'line',
        data: {
          labels,
          datasets: [
            {
              label: ticker + ' close',
              data,
              borderColor: '#58a6ff',
              backgroundColor: 'rgba(88,166,255,0.08)',
              fill: true,
              tension: 0.2,
              pointRadius: 0,
              borderWidth: 2,
            },
            {
              label: 'Entries',
              type: 'scatter',
              data: entryPoints,
              backgroundColor: '#2ecc71',
              pointRadius: 6,
              pointHoverRadius: 8,
            },
            {
              label: 'Exits',
              type: 'scatter',
              data: exitPoints,
              backgroundColor: '#e74c3c',
              pointRadius: 6,
              pointHoverRadius: 8,
            },
          ],
        },
        options: {
          responsive: true,
          interaction: { mode: 'nearest', intersect: false },
          plugins: { legend: { labels: { color: '#e6e6e6' } } },
          scales: {
            x: { ticks: { color: '#8b949e', maxTicksLimit: 6 } },
            y: { ticks: { color: '#8b949e' } },
          },
        },
      });
    }

    function findClosestIdx(hist, targetTs) {
      let best = 0, bestDiff = Infinity;
      for (let i = 0; i < hist.length; i++) {
        const d = Math.abs(hist[i].t - targetTs);
        if (d < bestDiff) { bestDiff = d; best = i; }
      }
      return best;
    }

    loadAll();
    setInterval(loadAll, 15000);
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
    return jsonify(router.get_history(ticker))


@flask_app.route("/api/data/<path:ticker>")
def api_data(ticker: str):
    return jsonify({"summary": data.summary_for(ticker, INDICATOR_TF)})


@flask_app.route("/api/data/all")
def api_data_all():
    return jsonify([data.summary_for(sym, INDICATOR_TF) for sym in sorted(universe.all_symbols)])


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
    server = make_server(FLASK_HOST, FLASK_PORT, flask_app, threaded=True)
    logger.info("Flask dashboard at http://%s:%d/", FLASK_HOST, FLASK_PORT)
    server.serve_forever()


# =========================
# MAIN
# =========================
async def _preload_market_data() -> None:
    try:
        await asyncio.to_thread(data.download_all)
    except Exception:
        logger.exception("background market data preload failed")


async def main_async():
    global _app
    # Preload Kraken universe at startup
    await asyncio.to_thread(universe.refresh)

    tg_app = Application.builder().token(TELEGRAM_TOKEN).build()
    tg_app.add_handler(CommandHandler("help", cmd_help))
    tg_app.add_handler(CommandHandler("status", cmd_status))
    tg_app.add_handler(CommandHandler("open", cmd_open))
    tg_app.add_handler(CommandHandler("close", cmd_close))
    tg_app.add_handler(CommandHandler("scan", cmd_scan))
    tg_app.add_handler(CommandHandler("roi", cmd_roi))
    tg_app.add_handler(CommandHandler("list", cmd_list))

    await tg_app.initialize()
    await tg_app.start()
    await tg_app.updater.start_polling()
    _app = tg_app

    asyncio.create_task(check_exit_conditions())
    logger.info("Telegram bot ready. Commands: /help /scan /open <n|ticker> /close <id|ticker> /roi [x] /status /list")

    # Preload market data after the bot is pollable; otherwise /help is unreachable for minutes.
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