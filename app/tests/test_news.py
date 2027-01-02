import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.src import news_pipeline as np


class FakeUniverse:
    crypto_spot = ["BTC/USD", "ETH/USD"]
    xstocks_spot = []
    xstocks_futures = ["AAPLX/USD:USD"]
    forex_futures = ["EUR/USD:USD"]
    commodities_futures = ["XAU/USD:USD"]
    indices_futures = ["SPX/USD:USD", "US100/USD:USD"]


def article(link, title, sentiment, text=""):
    return {
        "link": link,
        "title": title,
        "text": text,
        "sentiment": sentiment,
        "source": "test",
        "published": datetime.now(timezone.utc),
    }


class TestNewsRows(unittest.TestCase):
    def test_term_boundaries(self):
        self.assertTrue(np._contains_term("Apple reports earnings", "apple"))
        self.assertFalse(np._contains_term("Apples are fruit", "apple"))
        self.assertTrue(np._contains_term("S&P 500 rises", "s&p 500"))

    def test_build_rows_direction(self):
        articles = [
            article("1", "Apple reports record profits", 0.8),
            article("2", "Bitcoin crashes amid selloff", -0.7),
        ]
        rows = np.build_rows(FakeUniverse(), articles, max_rows=10)
        by_ticker = {row["ticker"]: row for row in rows}
        self.assertIn("AAPLX/USD:USD", by_ticker)
        self.assertEqual(by_ticker["AAPLX/USD:USD"]["direction"], "LONG")
        self.assertIn("BTC/USD", by_ticker)
        self.assertEqual(by_ticker["BTC/USD"]["direction"], "SHORT")
        for row in rows:
            self.assertIn(row["exit"], ["close after 12 hours", "close after 24 hours"])

    def test_non_main_ignored(self):
        articles = [article("3", "CFX token launches", 0.9)]
        self.assertEqual(np.build_rows(FakeUniverse(), articles), [])


if __name__ == "__main__":
    unittest.main()