"""Persistencia de trades en JSON (trades.json).

Autocontenido: solo importa de config.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from typing import Any, Dict, List

from app.src.config import TRADES_FILE, TRADES_TMP

logger = logging.getLogger("macro-trader")

_trades_lock = threading.Lock()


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
    with open(TRADES_FILE, "w", encoding="utf-8") as f:
        json.dump(trades, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())


def load_trades() -> List[Dict[str, Any]]:
    with _trades_lock:
        return _read_trades_file()


def save_trades(trades: List[Dict[str, Any]]) -> None:
    with _trades_lock:
        _write_trades_file(trades)


def next_trade_id(trades: List[Dict[str, Any]]) -> int:
    return max([t["id"] for t in trades], default=0) + 1
