"""Configuración compartida, enmascaramiento de tokens y logging.

Autocontenido: no importa de app.
"""

from __future__ import annotations

import logging
import os
import re
import sys
import traceback
from pathlib import Path
from typing import Any, Dict, List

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
OPENCODE_MODEL = os.getenv("OPENCODE_MODEL", "[envsitter: OPENCODE_MODEL redacted]")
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
# Autonomous trade refresh/scan interval in seconds (0 disables). Default: 1 hour.
DEFAULT_AUTO_TRADE_REFRESH_SECONDS = 3600
AUTO_TRADE_REFRESH_SECONDS = float(os.getenv("AUTO_TRADE_REFRESH_SECONDS", str(DEFAULT_AUTO_TRADE_REFRESH_SECONDS)))

# Auto-trade thresholds (intensity 0-5 from the macro news pipeline)
# Open when intensity >= AUTO_TRADE_THRESHOLD_OPEN; close when <= AUTO_TRADE_THRESHOLD_CLOSE.
AUTO_TRADE_THRESHOLD_OPEN = int(os.getenv("AUTO_TRADE_THRESHOLD_OPEN", "5"))
AUTO_TRADE_THRESHOLD_CLOSE = int(os.getenv("AUTO_TRADE_THRESHOLD_CLOSE", "4"))


def should_auto_open(intensity: int) -> bool:
    return intensity >= AUTO_TRADE_THRESHOLD_OPEN


def should_auto_close(intensity: int) -> bool:
    return intensity <= AUTO_TRADE_THRESHOLD_CLOSE


# Market data + indicators (only the two timeframes the pipeline uses)
DATA_DIR = Path("market_data")
SPOT_QUOTE_RANK = {"USD": 0, "USDT": 1, "USDC": 2, "EUR": 3, "GBP": 4}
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


def setup_logging() -> logging.Logger:
    sys.excepthook = redact_excepthook
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
    handler = logging.getLogger().handlers[0]
    handler.setFormatter(RedactFormatter(LOG_FORMAT))
    handler.addFilter(RedactTelegramToken())
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    return logging.getLogger("macro-trader")


logger = logging.getLogger("macro-trader")
