import unittest

from web.queries import default_db_path, trades_page


class WebQueryDefaultsTests(unittest.TestCase):
    def test_trades_page_without_db_returns_zero_sums(self):
        data = trades_page(None)
        self.assertEqual(data["rows"], [])
        self.assertEqual(data["total"], 0)
        for key in ("notional", "fee", "realized", "buy_notional", "sell_notional"):
            self.assertEqual(data["sums"][key], 0.0)

    def test_default_db_path_matches_bot_runtime_path(self):
        path = default_db_path()
        self.assertEqual(path.name, "hypecopy.db")
        self.assertEqual(path.parent.name, "runtime")


if __name__ == "__main__":
    unittest.main()
