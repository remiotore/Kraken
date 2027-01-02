"""Kraken execution router (price, history, open/close position).

Autocontenido: recibe el universo por constructor; solo importa de config.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from app.src.config import LEVERAGE, logger


class KrakenRouter:
    def __init__(self, universe: Any):
        self.universe = universe

    def get_exchange(self, venue: str):
        return self.universe.futures if venue == "futures" else self.universe.spot

    def get_price(self, ticker: str) -> Optional[float]:
        resolved = self.universe.resolve(ticker)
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
        resolved = self.universe.resolve(ticker)
        if resolved is None:
            return []
        venue, symbol = resolved
        try:
            ohlcv = self.get_exchange(venue).fetch_ohlcv(symbol, timeframe, limit=limit)
            return [
                {"t": int(ts), "o": float(o), "h": float(h), "l": float(l), "c": float(c), "v": float(v)}
                for ts, o, h, l, c, v in ohlcv
            ]
        except Exception as e:
            logger.warning("get_history(%s): %s", ticker, e)
            return []

    def open_position(
        self, ticker: str, direction: str, size_usd: float, leverage: float = LEVERAGE
    ) -> Optional[Dict[str, Any]]:
        resolved = self.universe.resolve(ticker)
        if resolved is None:
            logger.warning("Ticker %s does not resolve on Kraken", ticker)
            return None
        venue, symbol = resolved
        price = self.get_price(ticker)
        if price is None:
            return None
        size = (size_usd * leverage) / price

        from app.src.config import PAPER_MODE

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
        from app.src.config import PAPER_MODE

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
