import asyncio
import httpx
import json
import logging
import math
import os
import re
import sys
import threading
import time
import traceback
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import ccxt
import numpy as np
import talib
from flask import Flask, jsonify, render_template_string, request
from news_pipeline import NewsPipeline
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
TELEGRAM_PROXY = os.getenv("TELEGRAM_PROXY", "")

OPENCODE_SERVER_URL = os.getenv("OPENCODE_SERVER_URL", "http://localhost:54321")
KILO_SERVER_URL = os.getenv("KILO_SERVER_URL", "http://localhost:4097")
MCP_SERVER_NAME = "opencode-macro"
MCP_TOOL_NAME = "run_macro_strategy"
OPENCODE_MODEL = os.getenv("OPENCODE_MODEL", "opencode/nemotron-3.5-super-vl-free")
KILO_MODEL = os.getenv("KILO_MODEL", "nvidia/nemotron-3.5-super-vl:free")
OPENCODE_MODELS_URL = "https://opencode.ai/inference/v1/models"
KILO_MODELS_URL = "https://ai-gateway.kilo.ai/api/v1/models"

MCP_SERVERS = {
    "opencode": {"url": OPENCODE_SERVER_URL, "model": OPENCODE_MODEL},
    "kilo": {"url": KILO_SERVER_URL, "model": KILO_MODEL},
}
MCP_DEFAULTS = {name: cfg["model"] for name, cfg in MCP_SERVERS.items()}
MCP_ACTIVE = "kilo"
_model_menu: List[Dict[str, str]] = []

TRADES_FILE = Path(os.getenv("TRADES_FILE", "trades.json"))
TRADES_TMP = Path(str(TRADES_FILE) + ".tmp")
MONITOR_INTERVAL_SECONDS = 10
TRADE_SIZE_USD = float(os.getenv("TRADE_SIZE_USD", "100"))
LEVERAGE = float(os.getenv("LEVERAGE", "1"))
SCAN_INTERVAL_SECONDS = float(os.getenv("SCAN_INTERVAL_SECONDS", str(4 * 3600)))

# Market data + indicators (only the two timeframes the pipeline uses)
DATA_DIR = Path("market_data")
TIMEFRAMES = ["1h", "1d"]
OHLCV_LIMIT = 200
INDICATOR_TF = "1h"

# Pipeline thresholds (stability + deterministic execution)
MACRO_TF = "1d"        # macro context / EMA200
TIMING_TF = "1h"       # entry timing / RSI / ATR
SCORE_THRESHOLD = float(os.getenv("SCORE_THRESHOLD", "60"))
TOP_N = int(os.getenv("TOP_N", "5"))

MCP_TIMEOUT_SECONDS = float(os.getenv("MCP_TIMEOUT_SECONDS", "120"))
MCP_EXIT_COOLDOWN_SECONDS = float(os.getenv("MCP_EXIT_COOLDOWN_SECONDS", "60"))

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
_mcp_exit_last_check: Dict[int, float] = {}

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
    SPOT_QUOTE_RANK = {"USD": 0, "USDT": 1, "USDC": 2, "EUR": 3}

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
            "Kraken markets: %d spot, %d futures | main: crypto=%d xStocks=%d "
            "forex=%d commodities=%d indices=%d",
            len(self.spot_markets), len(self.futures_markets),
            len(self.crypto_spot), len(self.xstocks_spot) + len(self.xstocks_futures),
            len(self.forex_futures), len(self.commodities_futures), len(self.indices_futures),
        )

    def ensure_loaded(self) -> None:
        if not self._loaded:
            self.refresh()

    def _is_xstock(self, base: str, quote: str) -> bool:
        return quote == "USD" and base in self.XSTOCK_KNOWN

    def _consider(self, store: Dict[str, Tuple[str, str]], base: str, sym: str, quote: str) -> None:
        prev = store.get(base)
        if prev is None or self.SPOT_QUOTE_RANK[quote] < self.SPOT_QUOTE_RANK[prev[1]]:
            store[base] = (sym, quote)

    def _build_categories(self) -> None:
        self.crypto_spot.clear()
        self.xstocks_spot.clear()
        self.xstocks_futures.clear()
        self.forex_futures.clear()
        self.commodities_futures.clear()
        self.indices_futures.clear()
        self.all_symbols.clear()

        # --- Spot ---
        best_xstock: Dict[str, Tuple[str, str]] = {}
        best_crypto: Dict[str, Tuple[str, str]] = {}
        for sym, m in self.spot_markets.items():
            if not m.get("spot"):
                continue
            base = (m.get("base") or "").upper()
            quote = (m.get("quote") or "").upper()
            if quote not in self.SPOT_QUOTE_RANK:
                continue
            if self._is_xstock(base, quote):
                self._consider(best_xstock, base, sym, quote)
            elif base in self.CRYPTO_MAJORS:
                self._consider(best_crypto, base, sym, quote)

        self.xstocks_spot.extend(sym for sym, _ in best_xstock.values())
        self.crypto_spot.extend(sym for sym, _ in best_crypto.values())

        # --- Futures ---
        for sym, m in self.futures_markets.items():
            if not (m.get("swap") or m.get("contract")):
                continue
            base = (m.get("base") or "").upper()
            quote = (m.get("quote") or "").upper()
            if quote not in {"USD"}:
                continue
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

        self.all_symbols = set()
        for lst in (self.crypto_spot, self.xstocks_spot, self.xstocks_futures,
                    self.forex_futures, self.commodities_futures, self.indices_futures):
            self.all_symbols.update(lst)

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

        return f"""Act as a global macro strategist. Read news from the last 30 days in multiple languages (English, Spanish, Chinese, Japanese, Russian, Arabic) and detect events that move markets.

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
- After the table, output ONE summary line per news item in CSV form: "datetime|frase resumen" (single line each, no header). Include current and prior news up to 30 days old.
- Not financial advice.

Conditions may be deterministic (stoploss, trailing, etc) and conditions that are in turn executed via MCP (The minister of country X has said..., the IMF has predicted...)."""


universe = KrakenUniverse()

# =========================
# TRADES (JSON)
# =========================
def _read_trades_file() -> List[Dict[str, Any]]:
    if not TRADES_FILE.exists():
        return []
    try:
        with TRADES_FILE.open("r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        logger.warning("trades.json unreadable, starting empty")
        return []


def _write_trades_file(trades: List[Dict[str, Any]]) -> None:
    with TRADES_TMP.open("w", encoding="utf-8") as f:
        json.dump(trades, f, ensure_ascii=False, indent=2)
    os.replace(TRADES_TMP, TRADES_FILE)


def load_trades() -> List[Dict[str, Any]]:
    with _trades_lock:
        return _read_trades_file()


def save_trades(trades: List[Dict[str, Any]]) -> None:
    with _trades_lock:
        _write_trades_file(trades)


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

    def get_history(self, ticker: str, timeframe: str = "1h", limit: int = 200) -> List[Dict[str, Any]]:
        resolved = universe.resolve(ticker)
        if resolved is None:
            return []
        venue, symbol = resolved
        try:
            ohlcv = self.get_exchange(venue).fetch_ohlcv(symbol, timeframe, limit=limit)
            return [{"t": int(ts), "close": float(c)} for ts, o, h, l, c, v in ohlcv]
        except Exception as e:
            logger.warning("get_history(%s): %s", ticker, e)
            return []

    def open_position(self, ticker: str, direction: str, size_usd: float, leverage: float = LEVERAGE) -> Optional[Dict[str, Any]]:
        resolved = universe.resolve(ticker)
        if resolved is None:
            logger.warning("Ticker %s does not resolve on Kraken", ticker)
            return None
        venue, symbol = resolved
        price = self.get_price(ticker)
        if price is None:
            return None
        size = (size_usd * leverage) / price

        if PAPER_MODE:
            return {"venue": venue, "symbol": symbol, "paper": True, "price": price, "size": size, "leverage": leverage}

        try:
            ex = self.get_exchange(venue)
            side = "buy" if direction == "LONG" else "sell"
            order = ex.create_market_order(symbol, side, size)
            return {"venue": venue, "symbol": symbol, "paper": False,
                    "price": price, "size": size, "order_id": order.get("id"), "leverage": leverage}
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
# MARKET DATA DOWNLOAD + INDICATORS (ta-lib)
# =========================
def _clean(value: Any) -> Optional[float]:
    """Convierte un valor (posiblemente NaN) de ta-lib/numpy a float o None."""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _indicators(closes: List[float], highs: Optional[List[float]] = None, lows: Optional[List[float]] = None, volumes: Optional[List[float]] = None) -> Dict[str, Optional[float]]:
    # Orthogonal base set: trend (EMA50/EMA200), momentum (RSI), volatility (ATR), volume.
    # Calculado con ta-lib. SMA, ROC y dispersión duplicados NO se envían al MCP.
    c = np.asarray(closes, dtype="float64")
    result: Dict[str, Optional[float]] = {
        "ema50": _clean(talib.EMA(c, timeperiod=50)[-1]) if len(c) >= 50 else None,
        "ema200": _clean(talib.EMA(c, timeperiod=200)[-1]) if len(c) >= 200 else None,
        "rsi14": _clean(talib.RSI(c, timeperiod=14)[-1]) if len(c) >= 15 else None,
        "volume": float(volumes[-1]) if volumes else None,
    }
    if highs is not None and lows is not None and len(c) >= 15:
        h = np.asarray(highs, dtype="float64")
        l = np.asarray(lows, dtype="float64")
        result["atr14"] = _clean(talib.ATR(h, l, c, timeperiod=14)[-1])
    else:
        result["atr14"] = None
    return result


def _ticker_stats(ohlcv: List[List[float]]) -> Dict[str, Optional[float]]:
    """Calculates price stats from OHLCV: 24h change, 7d change, volatility, liquidity."""
    if not ohlcv or len(ohlcv) < 2:
        return {"change_24h": None, "change_7d": None, "volatility": None, "avg_volume": None}
    closes = [float(c[4]) for c in ohlcv]
    volumes = [float(c[5]) for c in ohlcv]
    last = closes[-1]
    # Cambio porcentual vs hace ~24h (24 velas 1h) y ~7d (168 velas 1h)
    change_24h = None
    change_7d = None
    if len(closes) > 24:
        change_24h = (last - closes[-25]) / closes[-25] * 100.0
    if len(closes) > 168:
        change_7d = (last - closes[-169]) / closes[-169] * 100.0
    # Volatilidad: desviación estándar de retornos porcentuales anualizada (aprox)
    if len(closes) > 2:
        rets = [ (closes[i] - closes[i-1]) / closes[i-1] for i in range(1, len(closes)) ]
        mean_ret = sum(rets) / len(rets)
        var = sum((r - mean_ret) ** 2 for r in rets) / len(rets)
        volatility = (var ** 0.5) * 100.0  # %, por vela
    else:
        volatility = None
    avg_volume = sum(volumes) / len(volumes) if volumes else None
    return {
        "change_24h": change_24h,
        "change_7d": change_7d,
        "volatility": volatility,
        "avg_volume": avg_volume,
        "last": last,
    }


def _composite_score(ind_daily: Dict[str, Optional[float]], ind_hourly: Dict[str, Optional[float]], last: float, direction: str) -> int:
    """Composite score 0-100 from orthogonal indicators only. No MCP involved."""
    score = 0
    d = ind_daily
    h = ind_hourly

    # Trend alignment (daily): price vs EMA50/EMA200, must agree with news direction.
    if d.get("ema50") is not None and d.get("ema200") is not None and last:
        bull = last > d["ema50"] > d["ema200"]
        bear = last < d["ema50"] < d["ema200"]
        aligned = (direction == "LONG" and bull) or (direction == "SHORT" and bear)
        score += 30 if aligned else (10 if (bull or bear) else 0)

    # Momentum (hourly RSI): room to move, not over-extended.
    rsi = h.get("rsi14")
    if rsi is not None:
        if 40 <= rsi <= 60:
            score += 20
        elif 30 <= rsi < 40 or 60 < rsi <= 70:
            score += 10

    # Volatility (hourly ATR relative to price): enough move room.
    atr = h.get("atr14")
    if atr is not None and last and atr / last > 0.005:
        score += 20

    # Volume: last hourly candle traded (liquidity proxy).
    if h.get("volume") is not None and h["volume"] > 0:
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
            server = MCP_SERVERS[MCP_ACTIVE]
            options = AgentOptions(
                model=server["model"],
                server_url=server["url"],
                mcp_servers={MCP_SERVER_NAME: {"enabled": True}},
                allowed_tools=[f"mcp__{MCP_SERVER_NAME}__{MCP_TOOL_NAME}"],
            )
            self._client = SDKClient(options=options)
            await self._client.connect()
        return self._client

    def switch(self, name: str) -> bool:
        global MCP_ACTIVE
        if name not in MCP_SERVERS:
            return False
        MCP_ACTIVE = name
        self._client = None
        return True

    async def _collect(self, client: SDKClient) -> str:
        chunks: List[str] = []
        async for msg in client.receive_response():
            if hasattr(msg, "content"):
                for block in msg.content:
                    if hasattr(block, "text"):
                        chunks.append(block.text)
        return "".join(chunks)

    async def _run(self, prompt: str) -> str:
        last_error = None
        preview = prompt if len(prompt) <= 4000 else prompt[:4000] + "…"
        logger.info("MCP request payload (%d chars): %s", len(prompt), preview)
        for attempt in range(2):
            try:
                client = await self._ensure_client()
                await asyncio.wait_for(client.query(prompt), timeout=MCP_TIMEOUT_SECONDS)
                return await asyncio.wait_for(self._collect(client), timeout=MCP_TIMEOUT_SECONDS)
            except (httpx.ConnectError, asyncio.TimeoutError) as e:
                last_error = e
                logger.warning("MCP call attempt %d failed: %s", attempt + 1, type(e).__name__)
                # The keep-alive connection to the OpenCode server went stale
                # (for example after a long market-data download). Drop the
                # cached client and retry once on a fresh connection.
                self._client = None
        if last_error:
            raise RuntimeError(f"MCP call failed after 2 attempts: {type(last_error).__name__}")
        raise RuntimeError("MCP call failed")

    async def run_macro_prompt(self, prompt: str) -> str:
        return await self._run(prompt)

    async def ask_condition(self, condition: str) -> bool:
        prompt = ("Based on the latest news, reply ONLY with 'YES' or 'NO' "
                  f"to the following condition: {condition}")
        text = (await self._run(prompt)).strip().upper()
        return text.startswith("YES") or text.startswith("SI")


mcp_client = OpenCodeMCP()
news_pipeline = NewsPipeline()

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


def _na(value: Any, decimals: Optional[int] = None) -> str:
    if value is None:
        return "—"
    if decimals is not None:
        return f"{value:.{decimals}f}"
    return str(value)


# =========================
# OPEN / CLOSE
# =========================
async def open_trade_from_row(row: Dict[str, str], leverage: float = LEVERAGE) -> Optional[Dict[str, Any]]:
    result = await asyncio.to_thread(router.open_position, row["ticker"], row["direction"], TRADE_SIZE_USD, leverage)
    if result is None:
        return None
    resolved = universe.resolve(row["ticker"])
    venue = resolved[0] if resolved else None
    with _trades_lock:
        trades = _read_trades_file()
        # Refuse to open a duplicate position for the same ticker + venue.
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
    # 1) Find the open trade (read under lock), then do network I/O outside it.
    with _trades_lock:
        trades = _read_trades_file()
        t = next((x for x in trades if x["id"] == trade_id and x["status"] == "open"), None)
    if t is None:
        return None
    result = await asyncio.to_thread(router.close_position, t)
    if result is None:
        return None
    # 2) Re-load fresh and re-apply, so a concurrent close can't be overwritten.
    with _trades_lock:
        trades = _read_trades_file()
        t2 = next((x for x in trades if x["id"] == trade_id and x["status"] == "open"), None)
        if t2 is None:
            return None  # already closed by another task
        t2["exit_price"] = result["price"]
        t2["exit_time"] = datetime.utcnow().isoformat()
        t2["status"] = "closed"
        t2["close_reason"] = reason
        _write_trades_file(trades)
    logger.info("Trade closed: #%s %s", t2["id"], t2["ticker"])
    return t2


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


def is_trailing_exit(condition: str) -> Optional[float]:
    # "trailing stop 5%", "trail 2.5%", "trailing loss 3 %"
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

                # Trailing stop: tracks the best price reached and exits when price
                # retraces by trail_pct from that best. Watermark is persisted so it
                # survives across check cycles.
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

                if not close and price_level is None and is_time_based_exit(cond) is None:
                    now = time.time()
                    if now - _mcp_exit_last_check.get(trade["id"], 0.0) >= MCP_EXIT_COOLDOWN_SECONDS:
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
    f"🌐 Dashboard: http://127.0.0.1:{FLASK_PORT}/"
)


def trade_message(trade: Dict[str, Any]) -> str:
    icon = "🟢" if trade["direction"] == "LONG" else "🔴"
    return (
        f"{icon} Trade #{trade['id']} opened\n"
        f"{trade['ticker']} {trade['direction']} @ {trade['entry_price']:.4f}\n"
        f"Venue: {trade['venue']} | {'paper' if trade['paper'] else 'real'}\n"
        f"Leverage: {trade.get('leverage', 1)}x\n"
        f"Exit: {trade['exit_condition']}"
    )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(WELCOME)


async def cmd_mcp(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        server = MCP_SERVERS[MCP_ACTIVE]
        await update.message.reply_text(f"Current model: {server['model']} ({MCP_ACTIVE})")
        return
    name = context.args[0].lower()
    previous = MCP_ACTIVE
    if mcp_client.switch(name):
        if name != previous:
            MCP_SERVERS[name]["model"] = MCP_DEFAULTS[name]
        server = MCP_SERVERS[MCP_ACTIVE]
        await update.message.reply_text(f"Current model: {server['model']} ({MCP_ACTIVE})")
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
        ("opencode", OPENCODE_MODELS_URL, _is_free_opencode),
        ("kilo", KILO_MODELS_URL, _is_free_kilo),
    )
    for server, url, is_free in sources:
        try:
            async with httpx.AsyncClient(timeout=15) as client:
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
    MCP_SERVERS[entry["server"]]["model"] = entry["model"]
    mcp_client.switch(entry["server"])
    await update.message.reply_text(f"Current model: {entry['model']} ({entry['server']})")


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


async def _run_scan_cycle(send) -> None:
    """Ejecuta un ciclo completo de /scan enviando cada mensaje vía send(text).

    send: async callable(text: str). Usado por cmd_scan (Telegram reply) y
    por scheduled_scan (notify al chat fijo TELEGRAM_CHAT_ID).
    """
    await send("🔎 Phase 1/3: analyzing news for affected tickers…")
    try:
        SUGGESTED_LEVERAGE.clear()
        # 1) Refresh Kraken universe
        await asyncio.to_thread(universe.refresh)
        logger.info(
            "scan universe: spot_markets=%d futures_markets=%d main_symbols=%d",
            len(universe.spot_markets), len(universe.futures_markets), len(universe.all_symbols),
        )
        await send(
            f"📦 Kraken universe loaded: {len(universe.all_symbols)} symbols (spot/futures)."
        )

        # Phase 1: local news pipeline filters tickers affected by recent news.
        await send("📰 Analizando noticias recientes y buscando tickers afectados…")
        news_days = max(1, int(os.getenv("NEWS_DAYS", "30")))
        rows = await asyncio.to_thread(
            news_pipeline.build_macro_rows, universe, days=news_days, max_rows=10
        )
        logger.info("scan news payload: days=%d max_rows=10 rows=%d", news_days, len(rows))
        logger.info(
            "scan news rows: %s",
            ", ".join(f"{r['ticker']} {r['direction']} {r['intensity']}" for r in rows) or "none",
        )

        if not rows:
            LAST_SCAN.clear()
            await send("⚠️ No news with clear signal found.")
            return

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
        if not candidates:
            LAST_SCAN.clear()
            await send(
                f"⚠️ Las noticias mencionaron {len(news)} ticker(s) ({news_tickers}) "
                "pero ninguno se resolvió en Kraken."
            )
            return
        await send(
            f"✅ News returned {len(news)} affected ticker(s); "
            f"{len(candidates)} resolved on Kraken."
        )
        logger.info("scan candidates=%d: %s", len(candidates), ", ".join(candidates))

        # Phase 2: download OHLCV for macro + timing timeframes only, score, rank, top-N.
        await send(f"📊 Phase 2/3: scoring {len(candidates)} candidate(s)…")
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
                "intensity": r["intensity"], "hold": r["hold"],
                "last": daily["last"], "exit": r["exit"],
            })

        scored.sort(key=lambda x: x["score"], reverse=True)
        top = scored[:TOP_N]
        if not top:
            LAST_SCAN.clear()
            await send("⚠️ No candidates with usable market data.")
            return

        # Deterministic filter: score >= threshold.
        passed = [s for s in top if s["score"] >= SCORE_THRESHOLD]
        if not passed:
            top_summary = ", ".join(f"{s['ticker']}({s['score']})" for s in top)
            LAST_SCAN.clear()
            await send(
                f"⚠️ Ninguno superó el umbral (score ≥ {SCORE_THRESHOLD:.0f}). "
                f"Top calculated: {top_summary}"
            )
            return
        passed_summary = ", ".join(f"{s['ticker']}({s['score']})" for s in passed)
        logger.info("scan passed=%d: %s", len(passed), passed_summary)
        await send(
            f"📈 {len(passed)} de {len(top)} pasaron el umbral (score ≥ {SCORE_THRESHOLD:.0f}): {passed_summary}"
        )

        # The news pipeline already provided direction/intensity/hold/exit.
        await send(
            f"🧠 News validated for {len(passed)} ticker(s)…"
        )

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

        # Leverage suggested by MCP for each opportunity in this scan.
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
            lv_summary = ", ".join(
                f"{t}={SUGGESTED_LEVERAGE.get(t, LEVERAGE):.0f}x" for t in [r["ticker"] for r in valid_rows]
            )
            await send(
                f"💳 Leverage suggested — {lv_summary}"
            )
        except Exception as e:
            logger.exception("leverage suggestions failed: %s", e)
            await send(f"⚠️ Leverage suggested not available: {e}")

        lines = [f"*Opportunities* (score ≥ {SCORE_THRESHOLD:.0f} — reply /open <n|ticker> [leverage]):"]
        for i, r in enumerate(valid_rows, 1):
            icons = INTENSITY_ICONS.get(int(r.get('intensity', 0)), '0')
            lines.append(f"{i}. ||{icons}|| - ||{r['ticker']}|| - {r['direction']} — {r['exit']}")
        await send("\n".join(lines))

        # AI close suggestions for currently open trades.
        await send("🤖 Phase 3/3: asking AI which trades to open/close…")
        try:
            trades = load_trades()
            open_trades = [t for t in trades if t["status"] == "open"]
            if not open_trades:
                await send("No open trades to evaluate.")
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
                prompt = (
                    "You are a trading assistant. Below are open trades and recent macro news context. "
                    "For each trade, say CLOSE or KEEP with a one-line reason. Reply as a numbered list matching trade ids.\n\n"
                    + "\n".join(trade_lines)
                    + "\n\nBe conservative: only suggest CLOSE if the news/thesis clearly invalidated the trade."
                )
                ans = await mcp_client.run_macro_prompt(prompt)
                await send("*AI close suggestions*\n" + ans)
        except Exception as e:
            logger.exception("scan close suggestions failed: %s", e)
            await send(f"⚠️ AI close suggestions not available: {e}")
    except Exception as e:
        logger.exception("scan error: %s", e)
        await send(f"❌ Error: {str(e) or type(e).__name__}")


async def cmd_scan(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _run_scan_cycle(update.message.reply_text)


async def scheduled_scan() -> None:
    """Ejecuta /scan de forma autónoma cada SCAN_INTERVAL_SECONDS y lo envía a TELEGRAM_CHAT_ID."""
    while True:
        try:
            await asyncio.sleep(SCAN_INTERVAL_SECONDS)
            await _run_scan_cycle(notify)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.exception("scheduled scan loop failed: %s", e)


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
    leverage = SUGGESTED_LEVERAGE.get(row["ticker"], LEVERAGE)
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


def _trade_matches(trade: Dict[str, Any], query: str) -> bool:
    # Exact ticker string match first so trades can be managed during Kraken outages.
    if trade["ticker"] == query:
        return True
    resolved_query = universe.resolve(query)
    resolved_trade = universe.resolve(trade["ticker"])
    return resolved_query is not None and resolved_trade == resolved_query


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
        if not trades:
            await update.message.reply_text("No trades.")
            return
        lines = ["📊 *Trade ROI*"]
        for t in trades:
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
    .chart-card { background:#161b22; border:1px solid #21262d; border-radius:8px; padding:14px; flex:1; min-height: 380px; }
    .chart-card h3 { margin:0 0 8px; font-size:16px; }
    .chart-card .meta { color:#8b949e; font-size:12px; margin-top:8px; }
    .info-card { background:#161b22; border:1px solid #21262d; border-radius:8px; padding:14px; flex:1; }
    .info-card h3 { margin:0 0 8px 0; color:#8b949e; font-size:16px; }
    .info-card .kv { color:#e6e6e6; font-size:13px; line-height:1.6; }
    .info-card .kv b { color:#8b949e; }
    .dashboard-grid { display:grid; grid-template-columns: 2fr 1fr; gap:20px; margin-bottom:30px; align-items: start; }
    @media (max-width: 900px) { .dashboard-grid { grid-template-columns: 1fr; } }
    .chart-col { display:flex; flex-direction:column; gap:12px; min-height: 520px; }
    .stats-col { display:flex; flex-direction:column; gap:12px; }
    .btn { background:#238636; color:#fff; border:0; padding:8px 14px; border-radius:6px; cursor:pointer; }
    .btn:hover { background:#2ea043; }
    .pill { display:inline-block; padding:2px 8px; border-radius:12px; background:#21262d; font-size:12px; }
  </style>
</head>
<body>
  <h1>Kraken Macro Trader</h1>
  <button class="btn" onclick="loadAll()">Refresh</button>
  <span id="last-update" style="color:#8b949e;font-size:12px;margin-left:10px;"></span>

  <div class="dashboard-grid">
    <div class="chart-col">
      <h2 style="margin-top:0;color:#8b949e;">Chart</h2>
      <div style="display:flex;gap:12px;align-items:center;flex-wrap:wrap;margin:8px 0 12px 0;">
        <label style="color:#8b949e;font-size:12px;">Ticker <select id="ticker-select"></select></label>
        <label style="color:#8b949e;font-size:12px;">Timeframe <select id="tf-select"><option value="1h">1h</option><option value="4h">4h</option><option value="1d">1d</option></select></label>
        <label style="color:#8b949e;font-size:12px;">Bars <select id="limit-select"><option value="100">100</option><option value="200" selected>200</option><option value="500">500</option></select></label>
        <button class="btn" id="load-chart">Load</button>
        <span id="chart-status" style="color:#8b949e;font-size:12px;margin-left:8px;"></span>
      </div>
      <div class="chart-card">
        <canvas id="main-chart"></canvas>
      </div>
      <div class="chart-card">
        <h3 style="margin:0 0 8px;color:#8b949e;font-size:15px;">PnL / ROI</h3>
        <div style="font-size:11px;color:#8b949e;margin-bottom:6px;">Cumulative PnL (closed) + unrealized (open), by close/exit time</div>
        <canvas id="pnl-chart"></canvas>
      </div>
    </div>

    <div class="stats-col">
      <div class="info-card">
        <h3>Stats del ticker</h3>
        <div id="ticker-stats" class="kv">Select a ticker</div>
      </div>
      <div class="info-card">
        <h3>Indicators calculados</h3>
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
    let pnlChart = null;

    function fmt(x) { return x == null ? '—' : Number(x).toFixed(4); }

    function escapeHtml(s) {
      return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
    }

    async function fillTickers() {
      try {
        // Todos los símbolos disponibles del universo Kraken, no solo los que ya tienen trades.
        let seen = [];
        try {
          const all = await (await fetch('/api/tickers')).json();
          seen = Array.isArray(all) ? all : [];
        } catch (e) { /* universo no cargado aún */ }
        // Asegura que aparezcan también tickers con trades aunque no estén en el universo.
        try {
          const trades = await (await fetch('/api/trades')).json();
          for (const t of trades) {
            if (!seen.includes(t.ticker)) seen.push(t.ticker);
          }
        } catch (e) {}
        if (!seen.length) seen.push('BTC/USD'); // default if no trades
        tickerSelect.innerHTML = seen.map(s => '<option>' + escapeHtml(s) + '</option>').join('');
        if (seen.length) tickerSelect.value = seen[0];
        loadTickerInfo(seen[0]);
      } catch (e) {
        status.textContent = 'Could not load tickers';
      }
    }

    async function loadTickerInfo(ticker) {
      // Indicators + stats calculated ONLY for this ticker (ta-lib), not the 1600 from Kraken.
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
      // Stats: 24h change, 7d change, volatility, liquidity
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
        // Current price from /api/trades (looks for open trades of this ticker)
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
            '<b>ROI:</b> <span class="' + (open.roi != null && open.roi >= 0 ? 'pos' : 'neg') + '">' + roi + '</span>' +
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
        drawMainChart(ticker, hist, tf);
        status.textContent = hist.length + ' bars · ' + tf + ' · ' + new Date().toLocaleTimeString();
      } catch (e) {
        status.textContent = 'Error loading history';
        console.error(e);
      }
    }

    function drawMainChart(ticker, hist, tf) {
      const ctx = document.getElementById('main-chart');
      if (mainChart) { mainChart.destroy(); mainChart = null; }
      mainChart = new Chart(ctx, {
        type: 'line',
        data: {
          labels: hist.map(p => new Date(p.t).toLocaleString()),
          datasets: [{
            label: ticker + ' close (' + tf + ')',
            data: hist.map(p => p.close),
            borderColor: '#58a6ff',
            backgroundColor: 'rgba(88,166,255,0.08)',
            fill: false,
            tension: 0.2,
            pointRadius: 0,
            borderWidth: 2,
          }]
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
            x: { ticks: { color: '#8b949e', maxTicksLimit: 8 } },
            y: { ticks: { color: '#8b949e' } }
          }
        }
      });
    }

    // PnL / cumulative ROI chart: one point per trade (open or closed),
    // ordered by entry time. Closed trades use realized ROI; open trades use
    // current unrealized ROI. Line connects cumulative sum; bars show per-trade ROI.
    function drawPnlChart(trades) {
      const ctx = document.getElementById('pnl-chart');
      if (pnlChart) { pnlChart.destroy(); pnlChart = null; }
      if (!trades || !trades.length) {
        ctx.getContext('2d').clearRect(0, 0, ctx.width, ctx.height);
        return;
      }
      const pts = trades.slice().sort((a, b) => (a.entry_time || '').localeCompare(b.entry_time || ''));
      const labels = pts.map(t => (t.entry_time || '').slice(0, 16).replace('T', ' '));
      const rois = pts.map(t => t.roi == null ? 0 : t.roi);
      let cum = 0;
      const cumulative = rois.map(r => { cum += r; return cum; });
      pnlChart = new Chart(ctx, {
        type: 'bar',
        data: {
          labels: labels,
          datasets: [{
            label: 'ROI per trade (%)',
            data: rois,
            backgroundColor: rois.map(r => (r >= 0 ? '#2ecc71' : '#e74c3c')),
            borderRadius: 4,
            barThickness: 18,
          }, {
            label: 'Cumulative PnL (%)',
            data: cumulative,
            type: 'line',
            borderColor: '#58a6ff',
            backgroundColor: 'rgba(88,166,255,0.12)',
            fill: true,
            tension: 0.3,
            pointRadius: 3,
            borderWidth: 2,
            yAxisID: 'y1',
          }]
        },
        options: {
          responsive: true,
          interaction: { mode: 'nearest', intersect: false },
          plugins: {
            legend: { labels: { color: '#e6e6e6' } },
            title: { display: true, text: 'PnL / ROI per trade', color: '#e6e6e6' },
          },
          scales: {
            x: { ticks: { color: '#8b949e', maxTicksLimit: 10 } },
            y: {
              id: 'y',
              position: 'left',
              ticks: { color: '#8b949e', callback: v => v + '%' },
              title: { display: true, text: 'ROI %', color: '#8b949e' }
            },
            y1: {
              id: 'y1',
              position: 'right',
              ticks: { color: '#58a6ff', callback: v => v + '%' },
              title: { display: true, text: 'Cumulative %', color: '#58a6ff' },
              grid: { drawOnChartArea: false }
            }
          }
        }
      });
    }

    async function loadPnlChart() {
      try {
        const trades = await (await fetch('/api/trades')).json();
        drawPnlChart(trades);
      } catch (e) { console.error('pnl chart error', e); }
    }

    loadBtn.addEventListener('click', loadChart);
    tickerSelect.addEventListener('change', async () => { loadChart(); loadTickerInfo(tickerSelect.value); });
    tfSelect.addEventListener('change', loadChart);
    limitSelect.addEventListener('change', loadChart);

    // Clic en una fila de trades: selecciona ese ticker en el gráfico.
    const tbody = document.querySelector('#trades-table tbody');
    tbody.addEventListener('click', (e) => {
      const tr = e.target.closest('tr');
      if (tr && tr.dataset.ticker) {
        tickerSelect.value = tr.dataset.ticker;
        loadChart();
        loadTickerInfo(tr.dataset.ticker);
      }
    });

    // Tabla de trades (actualización ligera, separada del chart)
    async function loadTradesTable() {
      try {
        const trades = await (await fetch('/api/trades')).json();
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
      await loadPnlChart();
      document.getElementById('last-update').textContent =
        'Updated: ' + new Date().toLocaleTimeString();
    };

    fillTickers().then(loadChart);
    loadTradesTable();
    loadPnlChart();
    setInterval(loadChart, 15000);
    setInterval(loadTradesTable, 15000);
    setInterval(loadPnlChart, 15000);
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
    return jsonify({"summary": data.summary_for(ticker, INDICATOR_TF)})


@flask_app.route("/api/indicators/<path:ticker>")
def api_indicators(ticker: str):
    # Descarga SOLO el ticker elegido (no los 1600 de Kraken) y calcula
    # indicadores + stats bajo demanda con ta-lib.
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
        ind = _indicators(closes, highs, lows, volumes)
        stats = _ticker_stats(ohlcv)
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
    return jsonify([data.summary_for(sym, INDICATOR_TF) for sym in sorted(universe.all_symbols)])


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


async def _telegram_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Log y notifica errores de Telegram (incluido NetworkError si la API no responde)."""
    err = context.error
    logger.exception("Telegram error: %s", err)
    # Si hay un update con mensaje, intenta avisar al usuario
    if hasattr(update, "message") and update.message:
        try:
            await update.message.reply_text(
                f"❌ Error de Telegram: {type(err).__name__}. "
                f"¿Está la API de Telegram alcanzable desde este contenedor?"
            )
        except Exception:
            pass  # Si no podemos enviar, nada más que hacer


async def main_async():
    global _app
    # Preload Kraken universe at startup
    await asyncio.to_thread(universe.refresh)

    builder = Application.builder().token(TELEGRAM_TOKEN)
    if TELEGRAM_PROXY:
        builder = builder.proxy(TELEGRAM_PROXY)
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

    # Send /help (WELCOME) message on bot start
    if TELEGRAM_CHAT_ID:
        try:
            await tg_app.bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=WELCOME)
        except Exception as e:
            logger.warning("Could not send startup help message: %s", e)

    asyncio.create_task(check_exit_conditions())
    if SCAN_INTERVAL_SECONDS > 0:
        asyncio.create_task(scheduled_scan())
    logger.info("Telegram bot ready. Commands: /help /model /mcp /scan /open <n|ticker> [leverage] /close <id|ticker>|all /roi [x] /status /list")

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