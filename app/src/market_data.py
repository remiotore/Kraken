"""Market data download + ta-lib indicators + composite score.

Autocontenido: recibe el universo por constructor; solo importa de config y libs externas.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

import numpy as np
import talib

from app.src.config import DATA_DIR, INDICATOR_TF, OHLCV_LIMIT, TIMEFRAMES, logger


def _calc_roi(entry: float, exit_price: float, direction: str) -> float:
    if not entry:
        return 0.0
    if str(direction).upper() == "SHORT":
        return (entry - exit_price) / entry * 100.0
    return (exit_price - entry) / entry * 100.0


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
        rets = [(closes[i] - closes[i - 1]) / closes[i - 1] for i in range(1, len(closes))]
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
    def __init__(self, universe: Any):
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
