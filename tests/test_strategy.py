import unittest

from config import Config
from strategy import (
    desired_by_coin,
    new_ledger_entry,
    plan_trade,
    update_ledger,
)


def make_cfg(**overrides):
    base = dict(
        starting_equity_usd=1000.0,
        allocation_per_address=0.10,
        max_coin_pct=0.20,
        max_gross_pct=0.60,
        max_positions=5,
        min_trade_usd=10.0,
        min_target_notional_usd=20_000.0,
        min_signal_pct_of_target_equity=0.01,
        min_add_notional_usd=10_000.0,
        min_add_pct_of_target_equity=0.002,
        cooldown_sec=0.0,
    )
    base.update(overrides)
    return Config(**base)


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.cfg = make_cfg()
        self.scale = 0.0001  # 10% of $1,000 / $1M book
        self.book_equity = 1_000_000.0
        self.mid = 100.0

    def test_new_position_copied(self):
        entry = new_ledger_entry(0.0, prebaseline=False)
        delta, reason = update_ledger(
            entry, -300.0, self.mid, self.scale, self.book_equity, self.cfg, 1.0
        )
        self.assertEqual(reason, "open")
        self.assertAlmostEqual(delta, -0.03)
        self.assertAlmostEqual(entry["our_szi"], -0.03)
        self.assertTrue(entry["active"])
        self.assertFalse(entry["prebaseline"])

    def test_new_position_below_threshold_then_activates(self):
        entry = new_ledger_entry(0.0, prebaseline=False)
        delta, reason = update_ledger(
            entry, -100.0, self.mid, self.scale, self.book_equity, self.cfg, 1.0
        )
        self.assertEqual(reason, "open_ignored_small")
        self.assertEqual(delta, 0.0)
        self.assertFalse(entry["active"])
        self.assertAlmostEqual(entry["prev_szi"], -100.0)

        delta, reason = update_ledger(
            entry, -300.0, self.mid, self.scale, self.book_equity, self.cfg, 2.0
        )
        self.assertEqual(reason, "activate")
        self.assertAlmostEqual(delta, -0.03)
        self.assertTrue(entry["active"])

    def test_baseline_add_copies_only_the_add(self):
        entry = new_ledger_entry(-300.0, prebaseline=True)
        delta, reason = update_ledger(
            entry, -400.0, self.mid, self.scale, self.book_equity, self.cfg, 1.0
        )
        self.assertEqual(reason, "add_from_baseline")
        self.assertAlmostEqual(delta, -0.01)
        self.assertAlmostEqual(entry["our_szi"], -0.01)
        self.assertTrue(entry["active"])

    def test_baseline_reduce_is_ignored(self):
        entry = new_ledger_entry(-300.0, prebaseline=True)
        delta, reason = update_ledger(
            entry, -200.0, self.mid, self.scale, self.book_equity, self.cfg, 1.0
        )
        self.assertEqual(reason, "reduce_ignored_prebaseline")
        self.assertEqual(delta, 0.0)
        self.assertAlmostEqual(entry["our_szi"], 0.0)

    def test_proportional_reduce_and_close(self):
        entry = new_ledger_entry(-400.0, prebaseline=True)
        entry.update(our_szi=-0.04, active=True, prebaseline=False)
        delta, reason = update_ledger(
            entry, -200.0, self.mid, self.scale, self.book_equity, self.cfg, 1.0
        )
        self.assertEqual(reason, "reduce")
        self.assertAlmostEqual(delta, 0.02)
        self.assertAlmostEqual(entry["our_szi"], -0.02)

        delta, reason = update_ledger(
            entry, 0.0, self.mid, self.scale, self.book_equity, self.cfg, 2.0
        )
        self.assertEqual(reason, "close")
        self.assertAlmostEqual(delta, 0.02)
        self.assertAlmostEqual(entry["our_szi"], 0.0)
        self.assertFalse(entry["active"])

    def test_flip_closes_old_and_opens_new(self):
        entry = new_ledger_entry(-400.0, prebaseline=True)
        entry.update(our_szi=-0.04, active=True, prebaseline=False)
        delta, reason = update_ledger(
            entry, 300.0, self.mid, self.scale, self.book_equity, self.cfg, 1.0
        )
        self.assertEqual(reason, "flip")
        self.assertAlmostEqual(delta, 0.07)
        self.assertAlmostEqual(entry["our_szi"], 0.03)
        self.assertTrue(entry["active"])

    def test_blocked_until_target_flat(self):
        entry = new_ledger_entry(-300.0, prebaseline=True)
        entry["blocked"] = True
        delta, reason = update_ledger(
            entry, -300.0, self.mid, self.scale, self.book_equity, self.cfg, 1.0
        )
        self.assertEqual(reason, "blocked")
        self.assertEqual(delta, 0.0)
        delta, reason = update_ledger(
            entry, 0.0, self.mid, self.scale, self.book_equity, self.cfg, 2.0
        )
        self.assertEqual(reason, "unblock")
        self.assertFalse(entry["blocked"])
        self.assertFalse(entry["active"])


class PlanTradeTests(unittest.TestCase):
    def setUp(self):
        self.cfg = make_cfg()
        self.now = 10_000.0

    def test_coin_cap_clips_entry(self):
        plan, reason = plan_trade(
            "BTC", desired_szi=3.0, actual_szi=0.0, mid=100.0,
            equity=1000.0, gross_notional=0.0, open_positions=0,
            cfg=self.cfg, now=self.now, last_trade_ts=0.0,
        )
        self.assertIsNone(reason)
        self.assertIsNotNone(plan)
        self.assertAlmostEqual(plan.desired_szi, 2.0)
        self.assertEqual(plan.clipped, "coin_cap")

    def test_gross_cap_clips_entry(self):
        cfg = make_cfg(max_coin_pct=1.0)
        plan, reason = plan_trade(
            "BTC", desired_szi=8.0, actual_szi=0.0, mid=100.0,
            equity=1000.0, gross_notional=0.0, open_positions=0,
            cfg=cfg, now=self.now, last_trade_ts=0.0,
        )
        self.assertIsNone(reason)
        self.assertIsNotNone(plan)
        self.assertAlmostEqual(plan.desired_szi, 6.0)
        self.assertEqual(plan.clipped, "gross_cap")

    def test_cooldown_blocks_increase(self):
        plan, reason = plan_trade(
            "BTC", desired_szi=1.0, actual_szi=0.0, mid=100.0,
            equity=1000.0, gross_notional=0.0, open_positions=0,
            cfg=make_cfg(cooldown_sec=60.0), now=self.now,
            last_trade_ts=self.now - 10,
        )
        self.assertIsNone(plan)
        self.assertEqual(reason, "cooldown")

    def test_reduction_bypasses_cooldown_and_minimum(self):
        plan, reason = plan_trade(
            "BTC", desired_szi=0.0, actual_szi=1.0, mid=100.0,
            equity=1000.0, gross_notional=100.0, open_positions=1,
            cfg=make_cfg(cooldown_sec=60.0, min_trade_usd=1000.0),
            now=self.now, last_trade_ts=self.now - 1,
        )
        self.assertIsNone(reason)
        self.assertIsNotNone(plan)
        self.assertAlmostEqual(plan.delta, -1.0)

    def test_max_positions_blocks_new_coin(self):
        plan, reason = plan_trade(
            "BTC", desired_szi=1.0, actual_szi=0.0, mid=100.0,
            equity=1000.0, gross_notional=0.0, open_positions=5,
            cfg=self.cfg, now=self.now, last_trade_ts=0.0,
        )
        self.assertIsNone(plan)
        self.assertEqual(reason, "max_positions")


class AggregateTests(unittest.TestCase):
    def test_desired_by_coin_sums_active_books_only(self):
        books = {
            "a": {"ledger": {"x": {"BTC": {"our_szi": 0.1}, "ETH": {"our_szi": -0.2}}}},
            "b": {"ledger": {"y": {"BTC": {"our_szi": 0.05}}}},
            "c": {"ledger": {"z": {"BTC": {"our_szi": 5.0}}}},
        }
        out = desired_by_coin(books, ["a", "b"])
        self.assertAlmostEqual(out["BTC"], 0.15)
        self.assertAlmostEqual(out["ETH"], -0.2)
        self.assertNotIn("c", books["a"]["ledger"])


if __name__ == "__main__":
    unittest.main()
