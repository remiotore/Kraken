"""Kraken spot/futures universe loader and categorizer.

Autocontenido: solo importa de config y ccxt.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Set, Tuple

import ccxt

from app.src.config import (
    KRAKEN_API_KEY,
    KRAKEN_SECRET,
    PAPER_MODE,
    SPOT_QUOTE_RANK,
    logger,
)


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
