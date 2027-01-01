import hashlib
import html
import json
import logging
import os
import re
import threading
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import feedparser
import httpx
import trafilatura
from vaderSentiment.vaderSentiment import SentimentIntensityAnalyzer

try:
    import chromadb
except Exception:
    chromadb = None

logger = logging.getLogger("news")

DEFAULT_FEEDS = [
    "https://www.ft.com/rss/home",
    "https://foreignpolicy.com/feed/",
    "https://www.defenseone.com/rss/all/",
]

CACHE_TTL_DAYS = 7
CHUNK = 8000

SYMBOL_TERMS: Dict[str, List[str]] = {
    "BTC": ["bitcoin", "btc"],
    "ETH": ["ethereum", "eth"],
    "SOL": ["solana", "sol"],
    "XRP": ["xrp"],
    "ADA": ["cardano", "ada"],
    "DOGE": ["dogecoin", "doge"],
    "BNB": ["binance coin", "bnb"],
    "AVAX": ["avalanche", "avax"],
    "DOT": ["polkadot"],
    "LINK": ["chainlink"],
    "ATOM": ["cosmos", "atom"],
    "LTC": ["litecoin"],
    "NEAR": ["near protocol"],
    "APT": ["aptos"],
    "ARB": ["arbitrum"],
    "OP": ["optimism"],
    "SUI": ["sui network", "sui"],
    "TON": ["ton coin", "the open network"],
    "TRX": ["tron", "trx"],
    "SHIB": ["shiba inu", "shib"],
    "PEPE": ["pepe"],
    "WIF": ["dogwifhat", "wif"],
    "INJ": ["injective"],
    "SEI": ["sei network", "sei"],
    "TIA": ["celestia"],
    "AAPLX": ["apple", "aapl"],
    "TSLAX": ["tesla", "tsla"],
    "NVDAX": ["nvidia", "nvda"],
    "AMZNX": ["amazon", "amzn"],
    "GOOGLX": ["alphabet", "google", "googl"],
    "METAX": ["meta platforms", "facebook", "meta"],
    "MSFTX": ["microsoft", "msft"],
    "COINX": ["coinbase"],
    "MSTRX": ["strategy", "microstrategy", "mstr"],
    "HOODX": ["robinhood", "hood"],
    "CRCLX": ["circle"],
    "SPYX": ["spy etf", "spdr s&p 500", "spy"],
    "QQQX": ["invesco qqq", "qqq"],
    "GLDX": ["grayscale bitcoin", "gldx"],
    "AMDX": ["advanced micro devices", "amd"],
    "INTCX": ["intel", "intc"],
    "SKHYX": ["sk hynix", "hynix"],
    "NFLXX": ["netflix"],
    "JPMX": ["jpmorgan", "jpmorgan chase", "jpm"],
    "VX": ["volix", "vix"],
    "MAX": ["magna", "max"],
    "EUR": ["euro", "eur"],
    "GBP": ["pound sterling", "british pound", "gbp"],
    "CHF": ["swiss franc", "chf"],
    "AUD": ["australian dollar", "aud"],
    "JPY": ["japanese yen", "japan", "jpy", "yen"],
    "CAD": ["canadian dollar", "cad"],
    "NZD": ["new zealand dollar", "nzd"],
    "SEK": ["swedish krona", "sek"],
    "NOK": ["norwegian krone", "nok"],
    "XAU": ["gold", "xau"],
    "XAG": ["silver", "xag"],
    "WTI": ["wti", "crude oil", "usoil", "oil"],
    "USOIL": ["wti", "crude oil", "usoil", "oil"],
    "NG": ["natural gas"],
    "XPT": ["palladium", "xpt"],
    "XPD": ["platinum", "xpd"],
    "SPX": ["s&p 500", "spx", "sp500", "s and p 500"],
    "NDX": ["nasdaq composite", "nasdaq", "ndx"],
    "US500": ["s&p 500", "sp500", "us500"],
    "US100": ["us 100", "us100", "10-year", "ten-year", "treasury"],
    "NAS100": ["nasdaq 100", "nas100"],
    "SP500": ["s&p 500", "sp500", "sp 500"],
}

STOP_WORDS = {
    "the", "a", "an", "and", "or", "but", "if", "then", "than", "so", "to",
    "of", "in", "on", "for", "with", "is", "are", "was", "were", "be", "been",
    "being", "it", "its", "this", "that", "these", "those", "as", "at", "by",
    "from", "after", "before", "into", "over", "under", "about", "weather",
}


def _clean(value: str) -> str:
    if not value:
        return ""
    value = html.unescape(value)
    value = re.sub(r"<[^>]+>", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def _normalize_link(url: str) -> str:
    if not url:
        return ""
    url = url.strip()
    if not url.lower().startswith(("http://", "https://")):
        return ""
    url = url.split("#", 1)[0]
    return url


def _parse_published(entry: Dict[str, Any]) -> Optional[datetime]:
    for key in ("published_parsed", "updated_parsed"):
        value = entry.get(key)
        if value:
            try:
                return datetime(*value[:6], tzinfo=timezone.utc)
            except Exception:
                pass
    for key in ("published", "updated"):
        value = entry.get(key)
        if not value:
            continue
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed
        except ValueError:
            continue
    return None


def _parse_iso(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    except ValueError:
        return None


def _article_id(link: str) -> str:
    return hashlib.sha1(link.encode("utf-8")).hexdigest()


def _contains_term(text: str, term: str) -> bool:
    if not term:
        return False
    pattern = rf"(?<!\w){re.escape(term)}(?!\w)"
    return re.search(pattern, text, re.I) is not None


def _intensity(magnitude: float, count: int) -> int:
    if magnitude >= 0.7:
        level = 5
    elif magnitude >= 0.45:
        level = 4
    elif magnitude >= 0.25:
        level = 3
    elif magnitude >= 0.12:
        level = 2
    elif magnitude > 0.05:
        level = 1
    else:
        return 0
    if count >= 3:
        level = min(5, level + 1)
    return level


def _index(universe: Any) -> Dict[str, str]:
    index: Dict[str, str] = {}

    def add(symbol: str) -> None:
        base = symbol.split("/")[0].upper()
        if base and base not in index:
            index[base] = symbol

    for attr in (
        "crypto_spot",
        "xstocks_spot",
        "xstocks_futures",
        "forex_futures",
        "commodities_futures",
        "indices_futures",
    ):
        for symbol in getattr(universe, attr, []) or []:
            add(symbol)
    return index


def build_rows(
    universe: Any,
    articles: List[Dict[str, Any]],
    max_rows: int = 10,
) -> List[Dict[str, Any]]:
    index = _index(universe)
    terms_by_base = {
        base: terms for base, terms in SYMBOL_TERMS.items() if base in index
    }
    if not terms_by_base or not articles:
        return []

    logger.info("news rows input: %d articles, %d universe bases", len(articles), len(index))
    matches: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for article in articles:
        text = f"{article['title']}\n{article.get('text', '')}"
        for base, terms in terms_by_base.items():
            if any(_contains_term(text, term) for term in terms):
                matches[base].append(article)

    rows: List[Dict[str, Any]] = []
    for base, hits in matches.items():
        symbol = index.get(base)
        if not symbol:
            continue
        average = sum(h["sentiment"] for h in hits) / len(hits)
        latest = max(hits, key=lambda h: h["published"])
        logger.info("news match %s: %d articles avg=%.3f", base, len(hits), average)
        score = average if abs(average) >= 0.05 else latest["sentiment"]
        if abs(score) < 0.05:
            logger.info("news skip %s: sentiment %.3f below threshold", base, score)
            continue
        hours = 24 if _intensity(abs(score), len(hits)) >= 3 else 12
        rows.append({
            "ticker": symbol,
            "direction": "LONG" if score > 0 else "SHORT",
            "intensity": _intensity(abs(score), len(hits)),
            "hold": f"{hours}h",
            "exit": f"close after {hours} hours",
        })

    rows.sort(key=lambda row: (-row["intensity"], row["ticker"]))
    logger.info("news matched %d/%d bases", len(matches), len(terms_by_base))
    logger.info("news final rows: %s", ", ".join(f"{r['ticker']} {r['direction']} {r['intensity']}" for r in rows[:max_rows]) or "none")
    return rows[:max_rows]


class NewsPipeline:
    def __init__(
        self,
        feeds: Optional[List[str]] = None,
        cache_path: Optional[str] = None,
        chroma_path: Optional[str] = None,
    ) -> None:
        env_feeds = os.getenv("NEWS_FEEDS", "")
        self.feeds = feeds or [
            f.strip() for f in env_feeds.split("|") if f.strip()
        ] or DEFAULT_FEEDS
        self.cache_path = Path(cache_path or os.getenv("NEWS_CACHE_PATH", "news_cache.json"))
        self.chroma_path = Path(chroma_path or os.getenv("CHROMADB_PATH", "chroma"))
        self._lock = threading.Lock()
        self._analyzer = SentimentIntensityAnalyzer()
        self._cache: Dict[str, Dict[str, Any]] = {}
        self._collection = None
        self._chroma_ok = False
        self._load_cache()
        self._init_chroma()

    def _load_cache(self) -> None:
        try:
            raw = json.loads(self.cache_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._cache = raw
        except FileNotFoundError:
            self._cache = {}
        except Exception as e:
            logger.warning("Could not read news cache %s: %s", self.cache_path, e)
            self._cache = {}

    def _save_cache(self) -> None:
        cutoff = datetime.now(timezone.utc) - timedelta(days=CACHE_TTL_DAYS)
        cache = dict(self._cache)
        if self._chroma_ok:
            cache = {
                link: item for link, item in cache.items()
                if (dt := _parse_iso(item.get("published"))) and dt >= cutoff
            }
        tmp = self.cache_path.with_suffix(self.cache_path.suffix + ".tmp")
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.cache_path)

    def _init_chroma(self) -> None:
        if chromadb is None:
            logger.warning("chromadb not installed; narrative tracking disabled")
            return
        try:
            self.chroma_path.mkdir(parents=True, exist_ok=True)
            client = chromadb.PersistentClient(path=str(self.chroma_path))
            self._collection = client.get_or_create_collection("narratives")
            self._chroma_ok = True
        except Exception as e:
            logger.warning("ChromaDB unavailable: %s", e)
            self._collection = None
            self._chroma_ok = False

    def _fetch_entries(self, limit_per_feed: int) -> List[Dict[str, Any]]:
        entries: List[Dict[str, Any]] = []
        headers = {
            "User-Agent": "Mozilla/5.0 (compatible; KrakenNewsBot/1.0)",
            "Accept": "application/rss+xml, application/xml, text/html, */*",
        }
        with httpx.Client(timeout=15, follow_redirects=True, headers=headers) as client:
            for feed_index, feed in enumerate(self.feeds, 1):
                logger.info("news fetch %d/%d: %s", feed_index, len(self.feeds), feed)
                try:
                    resp = client.get(feed)
                    resp.raise_for_status()
                    parsed = feedparser.parse(resp.content)
                    for entry in parsed.entries[:limit_per_feed]:
                        link = _normalize_link(entry.get("link", ""))
                        title = _clean(entry.get("title", ""))
                        if not link or not title:
                            continue
                        entries.append({
                            "link": link,
                            "title": title,
                            "summary": _clean(entry.get("summary", "")),
                            "published": _parse_published(entry),
                            "source": feed,
                        })
                except Exception as e:
                    logger.warning("News feed failed %s: %s", feed, e)
                else:
                    logger.info("news fetch %d/%d ok: %d entries", feed_index, len(self.feeds), len(parsed.entries))
        return entries

    def _extract_text(self, url: str, fallback: str) -> str:
        try:
            resp = httpx.get(
                url,
                timeout=15,
                follow_redirects=True,
                headers={"User-Agent": "Mozilla/5.0 (compatible; KrakenNewsBot/1.0)"},
            )
            resp.raise_for_status()
            text = trafilatura.extract(resp.text, include_comments=False, include_tables=False)
            return _clean(text or fallback)
        except Exception:
            return _clean(fallback)

    def _add_chroma(self, article: Dict[str, Any]) -> None:
        if not self._collection or not self._chroma_ok:
            return
        try:
            self._collection.add(
                ids=[_article_id(article["link"])],
                documents=[f"{article['title']}\n{article['text']}"[:CHUNK]],
                metadatas=[{
                    "source": article["source"][500],
                    "published": article["published"].isoformat(),
                    "sentiment": round(float(article["sentiment"]), 4),
                    "title": article["title"][500],
                    "link": article["link"],
                }],
            )
            logger.info("news narrative stored: %s", article["link"])
        except Exception as e:
            logger.warning("ChromaDB add failed: %s", e)
            self._chroma_ok = False
            self._collection = None

    def _chroma_articles(self, cutoff: datetime) -> List[Dict[str, Any]]:
        if not self._collection or not self._chroma_ok:
            return []
        articles: List[Dict[str, Any]] = []
        try:
            offset = 0
            while True:
                result = self._collection.get(limit=1000, offset=offset)
                ids = result.get("ids") or []
                documents = result.get("documents") or []
                metadatas = result.get("metadatas") or []
                if not ids:
                    break
                for doc, meta in zip(documents, metadatas):
                    meta = meta or {}
                    published = _parse_iso(meta.get("published"))
                    if not published or published < cutoff:
                        continue
                    articles.append({
                        "link": meta.get("link", ""),
                        "title": _clean(meta.get("title", "")),
                        "text": _clean(doc or ""),
                        "sentiment": float(meta.get("sentiment", 0.0)),
                        "source": meta.get("source", ""),
                        "published": published,
                    })
                if len(ids) < 1000:
                    break
                offset += 1000
        except Exception as e:
            logger.warning("ChromaDB read failed: %s", e)
            self._chroma_ok = False
            self._collection = None
            return []
        return articles

    def _corpus(self, days: int) -> List[Dict[str, Any]]:
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        if self._collection and self._chroma_ok and days > CACHE_TTL_DAYS:
            articles = self._chroma_articles(cutoff)
            if articles:
                logger.info("news corpus: %d articles from ChromaDB (days=%d)", len(articles), days)
                return articles
        articles = [
            item for item in self._cache.values()
            if (dt := _parse_iso(item.get("published"))) and dt >= cutoff
        ]
        logger.info("news corpus: %d articles from cache (days=%d, chroma=%s)", len(articles), days, self._chroma_ok)
        return articles

    def refresh(self, days: int = 30, limit_per_feed: int = 10) -> List[Dict[str, Any]]:
        with self._lock:
            entries = self._fetch_entries(limit_per_feed)
            cutoff = datetime.now(timezone.utc) - timedelta(days=days)
            logger.info("news refresh: %d entries from %d feeds, days=%d", len(entries), len(self.feeds), days)
            new_articles = []
            for entry_index, entry in enumerate(entries, 1):
                link = entry["link"]
                if link in self._cache:
                    logger.info("news skip %d/%d cached: %s", entry_index, len(entries), link)
                    continue
                published = entry["published"]
                if published and published < cutoff:
                    logger.info("news skip %d/%d old: %s (%s)", entry_index, len(entries), link, published.date())
                    continue
                logger.info("news fetch article %d/%d: %s", entry_index, len(entries), link)
                text = self._extract_text(link, entry["summary"])
                if not text:
                    logger.warning("news skip %d/%d empty text: %s", entry_index, len(entries), link)
                    continue
                scores = self._analyzer.polarity_scores(f"{entry['title']} {text}"[:CHUNK])
                logger.info("news analyze %d/%d: %s sentiment=%.3f chars=%d", entry_index, len(entries), link, scores["compound"], len(text))
                article = {
                    "link": link,
                    "title": entry["title"],
                    "source": entry["source"],
                    "published": (published or datetime.now(timezone.utc)).isoformat(),
                    "sentiment": scores["compound"],
                    "pos": scores["pos"],
                    "neg": scores["neg"],
                    "neu": scores["neu"],
                    "text": text[:CHUNK],
                }
                self._cache[link] = article
                new_articles.append(article)
                self._add_chroma(article)
            if new_articles:
                self._save_cache()
            logger.info("news new=%d cached=%d", len(new_articles), len(self._cache))
            return self._corpus(days)

    def build_macro_rows(
        self,
        universe: Any,
        days: int = 30,
        max_rows: int = 10,
    ) -> List[Dict[str, Any]]:
        articles = self.refresh(days=days)
        return build_rows(universe, articles, max_rows=max_rows)