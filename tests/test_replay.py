import unittest

from config import Config
import replay


T0 = 1_700_000_000_000


def _cfg() -> Config:
    cfg = Config()
    cfg.allocation_per_address = 0.1
    cfg.min_trade_usd = 1.0
    cfg.taker_fee_bps = 0.0
    cfg.slippage_bps = 0.0
    cfg.scout_candle_interval = "1m"
    cfg.scout_max_leverage = 10
    return cfg


def _fill(coin="ETH", side="B", sz=300, px=100, start=0.0, t=T0 + 1000, tid="1"):
    return {
        "coin": coin, "side": side, "sz": str(sz), "px": str(px),
        "startPosition": str(start), "time": t, "tid": tid,
        "dir": "", "fee": "0", "closedPnl": "0",
    }


class EventBuildTests(unittest.TestCase):
    def test_poll_bucket_coalesces_and_drops_spot(self):
        raw = [
            _fill(sz=1, px=100, start=0, t=T0 + 1000, tid="1"),
            _fill(sz=1, px=101, start=1, t=T0 + 2000, tid="2"),
            _fill(coin="SOL", sz=5, px=50, start=0, t=T0 + 3000, tid="3"),
            _fill(coin="SOL", side="A", sz=5, px=51, start=5, t=T0 + 4000, tid="4"),
            _fill(coin="@151", sz=1, px=1, start=0, t=T0 + 5000, tid="5"),
        ]
        by_coin, usable, dropped = replay.build_events(raw, 20_000)
        self.assertEqual(usable, 4)
        self.assertEqual(dropped, 0)       # spot is filtered, not a data error
        self.assertNotIn("SOL", by_coin)   # open+close inside one poll is invisible
        self.assertNotIn("@151", by_coin)  # spot is never copied
        events = by_coin["ETH"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].kind, "open")
        self.assertAlmostEqual(events[0].delta_sz, 2.0)
        self.assertAlmostEqual(events[0].px, 100.5)

    def test_missing_start_position_is_counted_as_dropped(self):
        raw = [{"coin": "ETH", "side": "B", "sz": "1", "px": "100",
                "time": T0, "tid": "bad"}]
        _, usable, dropped = replay.build_events(raw, 20_000)
        self.assertEqual(usable, 0)
        self.assertEqual(dropped, 1)

    def test_flip_splits_into_close_and_open(self):
        raw = [
            _fill(sz=2, px=100, start=0, t=T0, tid="a"),
            _fill(side="A", sz=5, px=90, start=2, t=T0 + 60_000, tid="b"),
        ]
        by_coin, _, _ = replay.build_events(raw, 20_000)
        kinds = [(e.kind, e.delta_sz, e.start_position, e.end_position)
                 for e in by_coin["BTC" if "BTC" in by_coin else "ETH"]]
        self.assertEqual([k[0] for k in kinds], ["open", "close", "open"])
        self.assertAlmostEqual(kinds[1][1], 2.0)
        self.assertAlmostEqual(kinds[2][1], 3.0)
        self.assertEqual(kinds[2][3], -3.0)


class SimulateTests(unittest.TestCase):
    def test_open_close_profit(self):
        raw = [
            _fill(sz=300, px=100, start=0, t=T0 + 1000, tid="1"),
            _fill(side="A", sz=300, px=110, start=300, t=T0 + 300_000, tid="2"),
        ]
        result = replay.simulate(
            raw, {}, leader_equity=100_000,
            leader_leverage={"ETH": 10},
            coin_meta={"ETH": {"sz_decimals": 2, "max_leverage": 20}},
            cfg=_cfg(), sim_equity=10_000,
            window_start_ms=T0, window_end_ms=T0 + 600_000, poll_ms=20_000,
        )
        metrics = result.metrics()
        self.assertEqual(metrics["copies"], 1)
        self.assertEqual(metrics["fills"], 2)
        self.assertAlmostEqual(metrics["equity"], 10_030.0)
        self.assertAlmostEqual(metrics["return_pct"], 0.3)
        self.assertEqual(metrics["liquidations"], 0)
        self.assertIn("no_candles", metrics["flags"])

    def test_liquidation_loses_margin(self):
        raw = [_fill(sz=300, px=100, start=0, t=T0 + 1000, tid="1")]
        candles = {"ETH": [
            {"t": T0 + 60_000, "o": 100, "h": 101, "l": 90, "c": 95},
            {"t": T0 + 120_000, "o": 95, "h": 96, "l": 94, "c": 95},
        ]}
        result = replay.simulate(
            raw, candles, leader_equity=100_000,
            leader_leverage={"ETH": 10},
            coin_meta={"ETH": {"sz_decimals": 2, "max_leverage": 20}},
            cfg=_cfg(), sim_equity=10_000,
            window_start_ms=T0, window_end_ms=T0 + 600_000, poll_ms=20_000,
        )
        metrics = result.metrics()
        self.assertEqual(metrics["liquidations"], 1)
        self.assertEqual(metrics["copies"], 1)
        # 3 ETH at 100 = $300 notional at 10x -> $30 margin lost.
        self.assertAlmostEqual(metrics["equity"], 9_970.0)
        self.assertIn("liquidated", metrics["flags"])

    def test_fees_and_slippage_are_charged(self):
        cfg = _cfg()
        cfg.taker_fee_bps = 4.5
        cfg.slippage_bps = 5.0
        raw = [
            _fill(sz=300, px=100, start=0, t=T0 + 1000, tid="1"),
            _fill(side="A", sz=300, px=110, start=300, t=T0 + 300_000, tid="2"),
        ]
        result = replay.simulate(
            raw, {}, leader_equity=100_000,
            leader_leverage={"ETH": 10},
            coin_meta={"ETH": {"sz_decimals": 2, "max_leverage": 20}},
            cfg=cfg, sim_equity=10_000,
            window_start_ms=T0, window_end_ms=T0 + 600_000, poll_ms=20_000,
        )
        metrics = result.metrics()
        self.assertGreater(metrics["fees"], 0)
        self.assertLess(metrics["return_pct"], 0.3)


class ScoreTests(unittest.TestCase):
    def test_too_few_trades_is_banded(self):
        score, flags = replay.score({
            "return_pct": 100.0, "max_drawdown_pct": -1.0,
            "liquidations": 0, "copies": 2,
        })
        self.assertLess(score, -199.0)
        self.assertIn("too_few_trades", flags)

    def test_liquidation_penalty(self):
        no_liq, _ = replay.score({
            "return_pct": 10.0, "max_drawdown_pct": -5.0,
            "liquidations": 0, "copies": 10,
        })
        with_liq, flags = replay.score({
            "return_pct": 10.0, "max_drawdown_pct": -5.0,
            "liquidations": 1, "copies": 10,
        })
        self.assertLess(with_liq, no_liq)
        self.assertIn("liquidated", flags)


if __name__ == "__main__":
    unittest.main()
