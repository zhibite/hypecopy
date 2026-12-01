import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from config import Config
import scout


def _cfg(tmp: str) -> Config:
    cfg = Config()
    cfg.base_dir = tmp
    cfg.state_path = "runtime/hypecopy.db"
    cfg.watchlist_path = "data/watchlist.json"
    return cfg


class CandidateTests(unittest.TestCase):
    def test_parse_addresses_dedupes_and_lowercases(self):
        text = "0x" + "A" * 40 + " 0x" + "a" * 40 + " not-an-address"
        self.assertEqual(scout.parse_addresses(text), ["0x" + "a" * 40])

    def test_load_watchlist_labels_master_and_sub(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg(tmp)
            path = Path(tmp) / "data" / "watchlist.json"
            path.parent.mkdir(parents=True)
            master = "0x" + "1" * 40
            sub = "0x" + "2" * 40
            path.write_text(json.dumps({
                "tiers": {"core": [{
                    "master": master,
                    "monitor": [master, sub],
                    "label": "leader",
                }]}
            }), encoding="utf-8")
            rows = scout.load_watchlist(cfg, ["core"])
            by_addr = {r["addr"]: r for r in rows}
            self.assertEqual(by_addr[master]["label"], "leader")
            self.assertIn("子账户", by_addr[sub]["label"])

    def test_load_watchlist_star_means_all_tiers(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg(tmp)
            path = Path(tmp) / "data" / "watchlist.json"
            path.parent.mkdir(parents=True)
            a = "0x" + "a" * 40
            b = "0x" + "b" * 40
            path.write_text(json.dumps({
                "tiers": {
                    "core": [{"master": a, "monitor": [a], "label": "a"}],
                    "watch": [{"master": b, "monitor": [b], "label": "b"}],
                }
            }), encoding="utf-8")
            rows = scout.load_watchlist(cfg, ["*"])
            self.assertEqual({r["addr"] for r in rows}, {a, b})


class DbTests(unittest.TestCase):
    def test_result_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg(tmp)
            conn = scout.connect(cfg)
            try:
                scout._save_result(
                    conn, "0x" + "1" * 40, "leader", 30, 10_000, 100_000,
                    12.5, "ok", None,
                    {"return_pct": 4.2, "max_drawdown_pct": -3.1,
                     "liquidations": 0, "copies": 8, "flags": ["inactive"]},
                    [{"ts": 1, "equity": 10_000}],
                    [{"ts": 1, "action": "open", "coin": "ETH"}],
                )
                row = conn.execute("SELECT * FROM results").fetchone()
            finally:
                conn.close()
            self.assertEqual(row["label"], "leader")
            self.assertAlmostEqual(row["score"], 12.5)
            metrics = json.loads(row["metrics_json"])
            self.assertEqual(metrics["copies"], 8)
            self.assertTrue(Path(tmp, "runtime", "scout.db").exists())

    def test_status_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg(tmp)
            conn = scout.connect(cfg)
            try:
                scout.write_status(conn, {"running": True, "done": 3, "total": 5})
                self.assertEqual(scout.read_status(conn)["done"], 3)
            finally:
                conn.close()


class StatusSchemaTests(unittest.TestCase):
    def test_schema_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg(tmp)
            scout.connect(cfg).close()
            conn = sqlite3.connect(str(Path(tmp) / "runtime" / "scout.db"))
            try:
                tables = {r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )}
            finally:
                conn.close()
            self.assertTrue({"fills", "candles", "results", "meta"} <= tables)


if __name__ == "__main__":
    unittest.main()
