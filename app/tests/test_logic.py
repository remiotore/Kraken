import unittest
from datetime import timedelta

import app


class TestParsing(unittest.TestCase):
    def test_parse_intensity(self):
        self.assertEqual(app._parse_intensity("0"), 0)
        self.assertEqual(app._parse_intensity("●"), 1)
        self.assertEqual(app._parse_intensity("●●●"), 3)
        self.assertEqual(app._parse_intensity("●●●●●●"), 5)  # capped at 5
        self.assertEqual(app._parse_intensity("abc"), 0)

    def test_na(self):
        self.assertEqual(app._na(None), "—")
        self.assertEqual(app._na(1.2345, 2), "1.23")
        self.assertEqual(app._na(7), "7")

    def test_parse_macro_table(self):
        md = """| Ticker | Direction | Intensity | Hold | Exit |
|---|---|---|---|---|
| BTC/USD | LONG | ●●● | 1d | stop at 90000 |
| ETH/USD | SHORT | 0 | 4h | - |
| not a row
| Ticker | Direction | Intensity | Hold | Exit |
"""
        rows = app.parse_macro_table(md)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["ticker"], "BTC/USD")
        self.assertEqual(rows[0]["direction"], "LONG")
        self.assertEqual(rows[0]["intensity"], 3)
        self.assertEqual(rows[1]["direction"], "SHORT")
        self.assertEqual(rows[1]["intensity"], 0)


class TestScore(unittest.TestCase):
    def test_composite_score_bounds(self):
        daily = {"ema50": 100.0, "ema200": 90.0}
        hourly = {"rsi14": 50.0, "atr14": 1.0, "volume": 1000.0}
        # aligned LONG, good rsi, atr, volume -> high score
        s = app._composite_score(daily, hourly, 110.0, "LONG")
        self.assertTrue(0 <= s <= 100)
        self.assertGreater(s, 50)
        # misaligned -> low
        s2 = app._composite_score(daily, hourly, 110.0, "SHORT")
        self.assertLess(s2, s)
        # missing indicators -> still returns a score, no crash
        s3 = app._composite_score({}, {}, None, "LONG")
        self.assertEqual(s3, 0)


class TestExits(unittest.TestCase):
    def test_price_exit(self):
        self.assertEqual(app.is_price_based_exit("close if it loses 90000"), 90000.0)
        self.assertEqual(app.is_price_based_exit("stop loss at 1.2345"), 1.2345)
        self.assertEqual(app.is_price_based_exit("drop below 1,234.5"), 1234.5)
        self.assertIsNone(app.is_price_based_exit("after 2 days"))

    def test_time_exit(self):
        self.assertEqual(app.is_time_based_exit("close after 3 days"), timedelta(days=3))
        self.assertEqual(app.is_time_based_exit("exit after 12 hours"), timedelta(hours=12))
        self.assertIsNone(app.is_time_based_exit("stop at 100"))


class TestRoi(unittest.TestCase):
    def test_calc_roi(self):
        self.assertAlmostEqual(app._calc_roi(100.0, 110.0, "LONG"), 10.0)
        self.assertAlmostEqual(app._calc_roi(100.0, 90.0, "LONG"), -10.0)
        self.assertAlmostEqual(app._calc_roi(100.0, 90.0, "SHORT"), 10.0)


if __name__ == "__main__":
    unittest.main()
