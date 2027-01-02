import importlib.util
import unittest
from pathlib import Path

CONFIG_PATH = Path(__file__).resolve().parents[1] / "src" / "config.py"
_spec = importlib.util.spec_from_file_location("auto_trade_config", CONFIG_PATH)
cfg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cfg)


class TestAutoTradeThresholds(unittest.TestCase):
    def test_open_at_five(self):
        self.assertTrue(cfg.should_auto_open(5))
        self.assertFalse(cfg.should_auto_open(4))
        self.assertFalse(cfg.should_auto_open(3))

    def test_close_at_four_or_less(self):
        self.assertTrue(cfg.should_auto_close(4))
        self.assertTrue(cfg.should_auto_close(3))
        self.assertFalse(cfg.should_auto_close(5))

    def test_auto_trade_refresh_default(self):
        self.assertEqual(cfg.DEFAULT_AUTO_TRADE_REFRESH_SECONDS, 3600)
        self.assertEqual(cfg.AUTO_TRADE_REFRESH_SECONDS, 3600)


if __name__ == "__main__":
    unittest.main()