import unittest

from paper import PaperBroker


class PaperBrokerTests(unittest.TestCase):
    def test_long_open_reduce_close_no_fees(self):
        broker = PaperBroker.create(1000.0)
        broker.fill("BTC", 1.0, 100.0, 0.0, 0.0)
        self.assertAlmostEqual(broker.cash, 1000.0)
        self.assertAlmostEqual(broker.equity({"BTC": 110.0}), 1010.0)

        broker.fill("BTC", -0.5, 110.0, 0.0, 0.0)
        self.assertAlmostEqual(broker.cash, 1005.0)
        self.assertAlmostEqual(broker.equity({"BTC": 110.0}), 1010.0)

        broker.fill("BTC", -0.5, 110.0, 0.0, 0.0)
        self.assertAlmostEqual(broker.cash, 1010.0)
        self.assertAlmostEqual(broker.equity({"BTC": 110.0}), 1010.0)
        self.assertEqual(broker.open_count(), 0)

    def test_short_pnl(self):
        broker = PaperBroker.create(1000.0)
        broker.fill("ETH", -2.0, 100.0, 0.0, 0.0)
        self.assertAlmostEqual(broker.equity({"ETH": 90.0}), 1020.0)
        broker.fill("ETH", 2.0, 90.0, 0.0, 0.0)
        self.assertAlmostEqual(broker.cash, 1020.0)

    def test_add_average_entry(self):
        broker = PaperBroker.create(1000.0)
        broker.fill("BTC", 1.0, 100.0, 0.0, 0.0)
        broker.fill("BTC", 1.0, 120.0, 0.0, 0.0)
        pos = broker.position("BTC")
        self.assertAlmostEqual(pos["avg_entry"], 110.0)
        self.assertAlmostEqual(broker.equity({"BTC": 110.0}), 1000.0)

    def test_flip_realizes_and_resets_entry(self):
        broker = PaperBroker.create(1000.0)
        broker.fill("BTC", 1.0, 100.0, 0.0, 0.0)
        broker.fill("BTC", -2.0, 110.0, 0.0, 0.0)
        pos = broker.position("BTC")
        self.assertAlmostEqual(pos["szi"], -1.0)
        self.assertAlmostEqual(pos["avg_entry"], 110.0)
        self.assertAlmostEqual(broker.cash, 1010.0)
        self.assertAlmostEqual(broker.equity({"BTC": 100.0}), 1020.0)

    def test_fee_and_slippage_accounting(self):
        broker = PaperBroker.create(1000.0)
        fill = broker.fill("BTC", 0.01, 60000.0, 5.0, 4.5)
        self.assertAlmostEqual(fill["fill_px"], 60030.0)
        self.assertAlmostEqual(fill["notional"], 600.3)
        self.assertAlmostEqual(fill["fee"], 600.3 * 4.5 / 10_000)
        self.assertAlmostEqual(broker.cash, 1000.0 - 600.3 * 4.5 / 10_000)
        # A 30 dollar adverse entry move on 0.01 BTC plus the fee.
        self.assertAlmostEqual(
            broker.equity({"BTC": 60000.0}),
            1000.0 - 0.3 - 600.3 * 4.5 / 10_000,
        )


if __name__ == "__main__":
    unittest.main()
