import unittest

from web.queries import trades_page


class WebQueryDefaultsTests(unittest.TestCase):
    def test_trades_page_without_db_returns_zero_sums(self):
        data = trades_page(None)
        self.assertEqual(data["rows"], [])
        self.assertEqual(data["total"], 0)
        for key in ("notional", "fee", "realized", "buy_notional", "sell_notional"):
            self.assertEqual(data["sums"][key], 0.0)


if __name__ == "__main__":
    unittest.main()
