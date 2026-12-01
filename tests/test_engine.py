import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from config import Config
from engine import Engine

MASTER = "0x" + "1" * 40
PRICE = 2000.0
BOOK_EQUITY = 1_000_000.0


class FakeApi:
    def __init__(self):
        self.target = {"ETH": -100.0}
        self.mids = {"ETH": PRICE, "BTC": 50_000.0}

    def meta_and_asset_ctxs(self):
        return {
            "ETH": {"sz_decimals": 4, "day_ntl_vlm": 1e9, "mark_px": PRICE},
            "BTC": {"sz_decimals": 5, "day_ntl_vlm": 1e9, "mark_px": 50_000.0},
        }

    def spot_meta(self):
        return {"tokens": [], "universe": []}

    def perp_dexs(self):
        return [""]

    def all_mids(self):
        return dict(self.mids)

    def sub_accounts(self, user):
        return []

    def spot_state(self, user):
        return {"balances": []}

    def clearinghouse_state(self, user, dex=""):
        positions = []
        for coin, szi in self.target.items():
            positions.append(
                {
                    "position": {
                        "coin": coin,
                        "szi": str(szi),
                        "entryPx": str(PRICE),
                        "positionValue": str(abs(szi) * PRICE),
                        "unrealizedPnl": "0",
                    }
                }
            )
        return {
            "marginSummary": {"accountValue": str(BOOK_EQUITY)},
            "assetPositions": positions,
        }


class FakeStream:
    """Minimal stand-in for HyperliquidStream in engine tests."""

    def __init__(self, api):
        self.api = api
        self.positions_by_addr = {}
        self.accounts = set()
        self.started = False
        self._connected = True

    def set_accounts(self, addrs):
        self.accounts = set(addrs)

    def start(self):
        self.started = True

    def stop(self):
        self.started = False

    def connected(self):
        return self._connected

    def positions(self, addr):
        if addr not in self.accounts:
            return None
        data = self.positions_by_addr.get(addr)
        return dict(data) if data is not None else None

    def perp_by_dex(self, addr):
        if addr not in self.accounts:
            return None
        return {"": BOOK_EQUITY}

    def spot_balances(self, addr):
        if addr not in self.accounts:
            return None
        return []

    def mids(self):
        return dict(self.api.mids), time.time()


class EngineEndToEndTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / "watchlist.json").write_text(
            json.dumps(
                {
                    "tiers": {
                        "core": [
                            {"master": MASTER, "monitor": [MASTER], "label": "test"}
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )
        self.cfg = Config(
            base_dir=str(root),
            starting_equity_usd=1000.0,
            poll_interval_sec=20,
            equity_refresh_sec=300,
            subaccount_refresh_sec=3600,
            allocation_per_address=0.10,
            max_coin_pct=0.20,
            max_gross_pct=0.60,
            max_positions=5,
            min_trade_usd=10.0,
            min_target_notional_usd=20_000.0,
            min_signal_pct_of_target_equity=0.01,
            min_add_notional_usd=10_000.0,
            min_add_pct_of_target_equity=0.002,
            min_coin_day_volume_usd=5_000_000.0,
            cooldown_sec=0.0,
            watchlist_path="watchlist.json",
            tiers=["core"],
            state_path="state.db",
            log_path="events.jsonl",
        )
        self.api = FakeApi()
        self.engine = Engine(self.cfg)
        self.engine.api = self.api

    def tearDown(self):
        try:
            self.engine.store.close()
        finally:
            self.tmp.cleanup()

    def _db(self):
        conn = sqlite3.connect(str(Path(self.tmp.name) / "state.db"))
        conn.row_factory = sqlite3.Row
        return conn

    def test_add_reduce_close_flow(self):
        self.engine.startup()
        conn = self._db()
        try:
            row = conn.execute(
                "SELECT * FROM ledger WHERE master=? AND coin='ETH'", (MASTER,)
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertAlmostEqual(row["prev_szi"], -100.0)
            self.assertAlmostEqual(row["our_szi"], 0.0)
            self.assertEqual(row["prebaseline"], 1)
        finally:
            conn.close()

        # Target adds 100 ETH: copy only the add ($20 notional at scale 1e-4).
        self.api.target["ETH"] = -200.0
        self.engine.step()
        conn = self._db()
        try:
            pos = conn.execute("SELECT * FROM positions WHERE coin='ETH'").fetchone()
            self.assertIsNotNone(pos)
            self.assertAlmostEqual(pos["szi"], -0.01, places=8)
            trade = conn.execute("SELECT * FROM trades ORDER BY id DESC").fetchone()
            self.assertEqual(trade["reason"], "copy")
            self.assertEqual(trade["side"], "SELL")
            signal = conn.execute(
                "SELECT * FROM signals WHERE reason='add_from_baseline'"
                " ORDER BY id DESC"
            ).fetchone()
            self.assertIsNotNone(signal)
            self.assertEqual(signal["copied"], 1)
        finally:
            conn.close()

        # Target halves the position: our copy halves too.
        self.api.target["ETH"] = -100.0
        self.engine.step()
        conn = self._db()
        try:
            pos = conn.execute("SELECT * FROM positions WHERE coin='ETH'").fetchone()
            self.assertAlmostEqual(pos["szi"], -0.005, places=8)
            signal = conn.execute(
                "SELECT * FROM signals WHERE reason='reduce' ORDER BY id DESC"
            ).fetchone()
            self.assertIsNotNone(signal)
            self.assertEqual(signal["copied"], 1)
        finally:
            conn.close()

        # Target closes: we close and the position row disappears.
        self.api.target["ETH"] = 0.0
        self.engine.step()
        conn = self._db()
        try:
            pos = conn.execute("SELECT * FROM positions WHERE coin='ETH'").fetchone()
            self.assertIsNone(pos)
            signals = [
                r["reason"]
                for r in conn.execute(
                    "SELECT reason FROM signals ORDER BY id"
                ).fetchall()
            ]
            self.assertIn("close", signals)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) AS n FROM trades").fetchone()["n"], 3
            )
        finally:
            conn.close()


    def test_uses_stream_without_rest_polling(self):
        stream = FakeStream(self.api)
        stream.positions_by_addr[MASTER] = {
            "ETH": {
                "szi": -100.0,
                "entry": PRICE,
                "notional": 100 * PRICE,
                "upnl": 0.0,
            }
        }
        self.engine.stream = stream

        calls = {"clearinghouse": 0, "mids": 0}
        real_clearinghouse = self.api.clearinghouse_state
        real_mids = self.api.all_mids

        def counting_clearinghouse(*args, **kwargs):
            calls["clearinghouse"] += 1
            return real_clearinghouse(*args, **kwargs)

        def counting_mids(*args, **kwargs):
            calls["mids"] += 1
            return real_mids(*args, **kwargs)

        self.api.clearinghouse_state = counting_clearinghouse
        self.api.all_mids = counting_mids

        self.engine.startup()
        self.assertTrue(stream.started)
        self.assertIn(MASTER, stream.accounts)
        self.assertEqual(calls, {"clearinghouse": 0, "mids": 0})

        # Position update arrives over the stream; no REST poll is needed.
        stream.positions_by_addr[MASTER]["ETH"]["szi"] = -200.0
        self.engine.step()
        conn = self._db()
        try:
            pos = conn.execute("SELECT * FROM positions WHERE coin='ETH'").fetchone()
            self.assertIsNotNone(pos)
            self.assertAlmostEqual(pos["szi"], -0.01, places=8)
            trade = conn.execute("SELECT * FROM trades ORDER BY id DESC").fetchone()
            self.assertEqual(trade["reason"], "copy")
        finally:
            conn.close()
        self.assertEqual(calls, {"clearinghouse": 0, "mids": 0})

    def test_below_min_trade_resyncs_instead_of_retrying_forever(self):
        self.engine.startup()
        self.api.target["ETH"] = -200.0
        self.engine.step()  # copy the add -> our position -0.01 ETH

        # A tiny proportional reduce is below min_trade_usd: it must resync the
        # ledger to the actual position rather than retry every cycle.
        self.api.target["ETH"] = -199.9
        self.engine.step()
        conn = self._db()
        try:
            first = conn.execute(
                "SELECT COUNT(*) AS n FROM signals WHERE reason='below_min_trade'"
            ).fetchone()["n"]
        finally:
            conn.close()

        self.engine.step()
        conn = self._db()
        try:
            second = conn.execute(
                "SELECT COUNT(*) AS n FROM signals WHERE reason='below_min_trade'"
            ).fetchone()["n"]
            ledger = conn.execute(
                "SELECT our_szi FROM ledger WHERE master=? AND coin='ETH'", (MASTER,)
            ).fetchone()
            position = conn.execute(
                "SELECT szi FROM positions WHERE coin='ETH'"
            ).fetchone()
        finally:
            conn.close()

        self.assertEqual(first, second)
        self.assertAlmostEqual(ledger["our_szi"], position["szi"], places=12)

    def test_stream_cap_leaves_overflow_on_rest(self):
        stream = FakeStream(self.api)
        stream.positions_by_addr[MASTER] = {
            "ETH": {
                "szi": -100.0,
                "entry": PRICE,
                "notional": 100 * PRICE,
                "upnl": 0.0,
            }
        }
        self.engine.stream = stream
        self.engine.cfg.ws_max_users = 0

        calls = {"clearinghouse": 0}
        real_clearinghouse = self.api.clearinghouse_state

        def counting_clearinghouse(*args, **kwargs):
            calls["clearinghouse"] += 1
            return real_clearinghouse(*args, **kwargs)

        self.api.clearinghouse_state = counting_clearinghouse

        self.engine.startup()
        self.assertEqual(stream.accounts, set())
        self.assertGreater(calls["clearinghouse"], 0)


if __name__ == "__main__":
    unittest.main()
