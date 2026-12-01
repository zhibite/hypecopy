import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from web import auth, queries
from web.app import app
import scout


class WebQueryDefaultsTests(unittest.TestCase):
    def test_trades_page_without_db_returns_zero_sums(self):
        data = queries.trades_page(None)
        self.assertEqual(data["rows"], [])
        self.assertEqual(data["total"], 0)
        for key in ("notional", "fee", "realized", "buy_notional", "sell_notional"):
            self.assertEqual(data["sums"][key], 0.0)

    def test_default_db_path_matches_bot_runtime_path(self):
        path = queries.default_db_path()
        self.assertEqual(path.name, "hypecopy.db")
        self.assertEqual(path.parent.name, "runtime")

    def test_scout_queries_without_db_are_empty(self):
        self.assertEqual(queries.scout_results(None), [])
        self.assertEqual(queries.scout_status(None), {})
        self.assertIsNone(queries.scout_result(None, "0x" + "1" * 40))


class ScoutWebTests(unittest.TestCase):
    ADDR = "0x" + "1" * 40

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "scout.db"
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.executescript(scout.SCHEMA)
            metrics = {
                "return_pct": 4.2, "max_drawdown_pct": -3.1,
                "liquidations": 0, "copies": 8, "fees": 1.2, "fills": 22,
                "fills_in_window": 40, "capacity_pct": 80.0, "entry_skips": 2,
                "equity": 10_420, "sim_equity": 10_000, "leader_equity": 100_000,
                "flags": ["inactive"], "skipped": {"cooldown": 3}, "open_at_end": 1,
            }
            conn.execute(
                "INSERT INTO results(addr,label,window_days,sim_equity,leader_equity,"
                " updated_at,score,status,error,metrics_json,curve_json,trades_json)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (self.ADDR, "leader", 30, 10_000, 100_000, 1_700_000_000,
                 12.5, "ok", None, json.dumps(metrics),
                 json.dumps([{"ts": 1_700_000_000, "equity": 10_000},
                             {"ts": 1_700_003_600, "equity": 10_420}]),
                 json.dumps([{"ts": 1_700_000_000, "action": "open", "coin": "ETH",
                              "px": 100, "delta": 1, "notional": 100,
                              "realized": 0, "fee": 0.1, "szi_after": 1}])),
            )
            conn.commit()
        finally:
            conn.close()
        self._old_scout_path = queries.SCOUT_DB_PATH
        queries.SCOUT_DB_PATH = self.db_path
        self.token = auth.create_session("admin")
        self.client = TestClient(app)
        self.client.cookies.set(auth.SESSION_COOKIE, self.token)

    def tearDown(self):
        queries.SCOUT_DB_PATH = self._old_scout_path
        self.client.close()
        self.tmp.cleanup()

    def test_scout_page_lists_results(self):
        response = self.client.get("/scout")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Scout 回放", response.text)
        self.assertIn("leader", response.text)

    def test_scout_detail_renders_curve_and_trades(self):
        response = self.client.get(f"/scout/{self.ADDR}")
        self.assertEqual(response.status_code, 200)
        self.assertIn("模拟权益曲线", response.text)
        self.assertIn(self.ADDR, response.text)
        self.assertIn("开仓", response.text)

    def test_scout_status_api(self):
        response = self.client.get("/api/scout/status")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["db_exists"])

    def test_scout_run_rejects_bad_csrf(self):
        response = self.client.post("/scout/run", data={
            "csrf": "wrong", "source": "custom", "window_days": "30",
            "sim_equity": "10000", "addresses": "",
        })
        self.assertEqual(response.status_code, 400)

    def test_scout_run_with_no_candidates_redirects(self):
        csrf = auth.get_session(self.token).csrf
        response = self.client.post("/scout/run", data={
            "csrf": csrf, "source": "custom", "window_days": "30",
            "sim_equity": "10000", "addresses": "",
        }, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertIn("/scout?error=no_candidates", response.headers["location"])

    def test_scout_detail_rejects_bad_address(self):
        response = self.client.get("/scout/not-an-address")
        self.assertEqual(response.status_code, 404)


if __name__ == "__main__":
    unittest.main()
