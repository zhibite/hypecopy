"""SQLite persistence shared by the bot and the dashboard.

The bot owns the write connection (WAL mode); the dashboard opens its own
connections and only runs SELECTs. Account/position snapshots and the
dashboard-facing event tables live in normal columns so the web app never
needs to understand the bot's nested in-memory state.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS account (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  starting_cash REAL NOT NULL,
  cash REAL NOT NULL,
  realized_pnl REAL NOT NULL DEFAULT 0,
  fees_paid REAL NOT NULL DEFAULT 0,
  created_at INTEGER,
  updated_at INTEGER
);

CREATE TABLE IF NOT EXISTS positions (
  coin TEXT PRIMARY KEY,
  szi REAL NOT NULL,
  avg_entry REAL NOT NULL,
  mark REAL,
  upnl REAL,
  notional REAL,
  updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS kv (
  key TEXT PRIMARY KEY,
  value TEXT
);

CREATE TABLE IF NOT EXISTS books (
  master TEXT PRIMARY KEY,
  label TEXT,
  equity REAL,
  equity_ts INTEGER,
  active INTEGER NOT NULL DEFAULT 1,
  updated_at INTEGER
);

CREATE TABLE IF NOT EXISTS target_accounts (
  master TEXT NOT NULL,
  addr TEXT NOT NULL,
  label TEXT,
  initialized INTEGER NOT NULL DEFAULT 0,
  last_success INTEGER,
  stale INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (master, addr)
);

CREATE TABLE IF NOT EXISTS ledger (
  master TEXT NOT NULL,
  addr TEXT NOT NULL,
  coin TEXT NOT NULL,
  our_szi REAL NOT NULL DEFAULT 0,
  prev_szi REAL NOT NULL DEFAULT 0,
  active INTEGER NOT NULL DEFAULT 0,
  blocked INTEGER NOT NULL DEFAULT 0,
  prebaseline INTEGER NOT NULL DEFAULT 0,
  last_signal_ts INTEGER,
  PRIMARY KEY (master, addr, coin)
);

CREATE TABLE IF NOT EXISTS target_positions (
  master TEXT NOT NULL,
  addr TEXT NOT NULL,
  coin TEXT NOT NULL,
  szi REAL NOT NULL,
  notional REAL,
  entry REAL,
  upnl REAL,
  updated_at INTEGER NOT NULL,
  PRIMARY KEY (master, addr, coin)
);

CREATE TABLE IF NOT EXISTS trades (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts INTEGER NOT NULL,
  coin TEXT NOT NULL,
  side TEXT NOT NULL,
  delta REAL NOT NULL,
  fill_px REAL NOT NULL,
  mid REAL,
  notional REAL NOT NULL,
  fee REAL NOT NULL DEFAULT 0,
  realized REAL NOT NULL DEFAULT 0,
  szi_after REAL,
  reason TEXT,
  detail TEXT
);

CREATE TABLE IF NOT EXISTS signals (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts INTEGER NOT NULL,
  master TEXT,
  addr TEXT,
  coin TEXT NOT NULL,
  prev_szi REAL,
  target_szi REAL,
  copy_delta REAL,
  reason TEXT,
  target_notional REAL,
  book_equity REAL,
  copied INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS equity_history (
  ts INTEGER PRIMARY KEY,
  equity REAL NOT NULL,
  cash REAL NOT NULL,
  unrealized REAL NOT NULL,
  gross REAL NOT NULL,
  net REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_trades_ts ON trades(ts DESC);
CREATE INDEX IF NOT EXISTS idx_signals_ts ON signals(ts DESC);
CREATE INDEX IF NOT EXISTS idx_target_positions_master ON target_positions(master, addr);
"""


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _loads(value: Any, default: Any) -> Any:
    if value is None or value == "":
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA busy_timeout=30000")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        try:
            self.conn.close()
        except sqlite3.Error:
            pass

    # -- kv ---------------------------------------------------------------
    def get_kv(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return str(row["value"]) if row else None

    def set_kv(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO kv(key, value) VALUES(?,?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )

    def delete_kv(self, key: str) -> None:
        self.conn.execute("DELETE FROM kv WHERE key=?", (key,))

    # -- state ------------------------------------------------------------
    def load_state(self) -> dict[str, Any] | None:
        acc = self.conn.execute("SELECT * FROM account WHERE id=1").fetchone()
        if acc is None:
            return None
        paper = {
            "start_equity": float(acc["starting_cash"]),
            "cash": float(acc["cash"]),
            "realized_pnl": float(acc["realized_pnl"]),
            "fees_paid": float(acc["fees_paid"]),
            "positions": {},
        }
        for row in self.conn.execute("SELECT * FROM positions"):
            paper["positions"][row["coin"]] = {
                "szi": float(row["szi"]),
                "avg_entry": float(row["avg_entry"]),
            }

        kv = {
            row["key"]: row["value"] for row in self.conn.execute("SELECT key, value FROM kv")
        }
        risk = {
            "peak_equity": _float(kv.get("peak_equity"), paper["start_equity"]),
            "day": kv.get("day") or "",
            "day_start_equity": _float(kv.get("day_start_equity"), paper["start_equity"]),
            "halted": kv.get("halted") == "1",
            "halt_reason": kv.get("halt_reason") or None,
            "halted_at": _float(kv.get("halted_at"), 0.0),
            "flattened": kv.get("flattened") == "1",
        }

        books: dict[str, Any] = {}
        for row in self.conn.execute("SELECT * FROM books"):
            books[row["master"]] = {
                "label": row["label"] or "",
                "equity": float(row["equity"] or 0.0),
                "equity_ts": int(row["equity_ts"] or 0),
                "active": bool(row["active"]),
                "accounts": {},
                "ledger": {},
            }
        for row in self.conn.execute("SELECT * FROM target_accounts"):
            book = books.setdefault(
                row["master"],
                {"label": "", "equity": 0.0, "equity_ts": 0, "active": True,
                 "accounts": {}, "ledger": {}},
            )
            book["accounts"][row["addr"]] = {
                "label": row["label"] or "",
                "initialized": bool(row["initialized"]),
                "last_success": int(row["last_success"] or 0),
                "stale": bool(row["stale"]),
                "positions": {},
            }
        for row in self.conn.execute("SELECT * FROM ledger"):
            book = books.setdefault(
                row["master"],
                {"label": "", "equity": 0.0, "equity_ts": 0, "active": True,
                 "accounts": {}, "ledger": {}},
            )
            acct = book["accounts"].setdefault(
                row["addr"],
                {"label": "", "initialized": False, "last_success": 0,
                 "stale": False, "positions": {}},
            )
            book["ledger"].setdefault(row["addr"], {})[row["coin"]] = {
                "our_szi": float(row["our_szi"] or 0.0),
                "prev_szi": float(row["prev_szi"] or 0.0),
                "active": bool(row["active"]),
                "blocked": bool(row["blocked"]),
                "prebaseline": bool(row["prebaseline"]),
                "last_signal_ts": int(row["last_signal_ts"] or 0),
            }
            _ = acct
        for row in self.conn.execute("SELECT * FROM target_positions"):
            book = books.setdefault(
                row["master"],
                {"label": "", "equity": 0.0, "equity_ts": 0, "active": True,
                 "accounts": {}, "ledger": {}},
            )
            acct = book["accounts"].setdefault(
                row["addr"],
                {"label": "", "initialized": True, "last_success": 0,
                 "stale": False, "positions": {}},
            )
            acct["positions"][row["coin"]] = {
                "szi": float(row["szi"]),
                "notional": float(row["notional"] or 0.0),
                "entry": float(row["entry"] or 0.0),
                "upnl": float(row["upnl"] or 0.0),
            }

        return {
            "paper": paper,
            "risk": risk,
            "books": books,
            "marks": _loads(kv.get("marks_json"), {}),
            "coin_last_trade": _loads(kv.get("coin_last_trade_json"), {}),
            "started_at": int(_float(kv.get("started_at"), time.time())),
            "equity_ts": int(_float(kv.get("equity_ts"), 0.0)),
            "mids_ts": int(_float(kv.get("mids_ts"), 0.0)),
        }

    def save_state(self, state: dict[str, Any], now: int) -> None:
        paper = state["paper"]
        risk = state["risk"]
        with self.conn:
            self.conn.execute(
                "INSERT INTO account(id, starting_cash, cash, realized_pnl, fees_paid,"
                " created_at, updated_at) VALUES(1,?,?,?,?,?,?)"
                " ON CONFLICT(id) DO UPDATE SET cash=excluded.cash,"
                " realized_pnl=excluded.realized_pnl, fees_paid=excluded.fees_paid,"
                " updated_at=excluded.updated_at",
                (
                    paper["start_equity"], paper["cash"], paper["realized_pnl"],
                    paper["fees_paid"], state.get("started_at", now), now,
                ),
            )
            self.conn.execute("DELETE FROM positions")
            for coin, pos in paper["positions"].items():
                mark = float(state.get("marks", {}).get(coin, pos["avg_entry"]))
                szi = float(pos["szi"])
                self.conn.execute(
                    "INSERT INTO positions(coin, szi, avg_entry, mark, upnl, notional, updated_at)"
                    " VALUES(?,?,?,?,?,?,?)",
                    (
                        coin, szi, float(pos["avg_entry"]), mark,
                        (mark - float(pos["avg_entry"])) * szi,
                        abs(szi) * mark, now,
                    ),
                )

            self.conn.execute("DELETE FROM books")
            self.conn.execute("DELETE FROM target_accounts")
            self.conn.execute("DELETE FROM ledger")
            self.conn.execute("DELETE FROM target_positions")
            for master, book in state.get("books", {}).items():
                self.conn.execute(
                    "INSERT INTO books(master, label, equity, equity_ts, active, updated_at)"
                    " VALUES(?,?,?,?,?,?)",
                    (
                        master, book.get("label", ""), float(book.get("equity", 0.0)),
                        int(book.get("equity_ts", 0)), 1 if book.get("active", True) else 0,
                        now,
                    ),
                )
                for addr, acct in book.get("accounts", {}).items():
                    self.conn.execute(
                        "INSERT INTO target_accounts(master, addr, label, initialized,"
                        " last_success, stale) VALUES(?,?,?,?,?,?)",
                        (
                            master, addr, acct.get("label", ""),
                            1 if acct.get("initialized") else 0,
                            int(acct.get("last_success", 0)),
                            1 if acct.get("stale") else 0,
                        ),
                    )
                    for coin, pos in acct.get("positions", {}).items():
                        self.conn.execute(
                            "INSERT INTO target_positions(master, addr, coin, szi,"
                            " notional, entry, upnl, updated_at) VALUES(?,?,?,?,?,?,?,?)",
                            (
                                master, addr, coin, float(pos.get("szi", 0.0)),
                                float(pos.get("notional", 0.0)),
                                float(pos.get("entry", 0.0)),
                                float(pos.get("upnl", 0.0)), now,
                            ),
                        )
                for addr, coins in book.get("ledger", {}).items():
                    for coin, entry in coins.items():
                        self.conn.execute(
                            "INSERT INTO ledger(master, addr, coin, our_szi, prev_szi,"
                            " active, blocked, prebaseline, last_signal_ts)"
                            " VALUES(?,?,?,?,?,?,?,?,?)",
                            (
                                master, addr, coin, float(entry.get("our_szi", 0.0)),
                                float(entry.get("prev_szi", 0.0)),
                                1 if entry.get("active") else 0,
                                1 if entry.get("blocked") else 0,
                                1 if entry.get("prebaseline") else 0,
                                int(entry.get("last_signal_ts", 0)),
                            ),
                        )

            kv = {
                "started_at": str(state.get("started_at", now)),
                "bot_heartbeat": str(now),
                "peak_equity": str(float(risk.get("peak_equity", paper["start_equity"]))),
                "day": str(risk.get("day") or ""),
                "day_start_equity": str(float(risk.get("day_start_equity", paper["start_equity"]))),
                "halted": "1" if risk.get("halted") else "0",
                "halt_reason": str(risk.get("halt_reason") or ""),
                "halted_at": str(int(risk.get("halted_at", 0))),
                "flattened": "1" if risk.get("flattened") else "0",
                "marks_json": _dumps(state.get("marks", {})),
                "coin_last_trade_json": _dumps(state.get("coin_last_trade", {})),
                "equity_ts": str(int(state.get("equity_ts", 0))),
                "mids_ts": str(int(state.get("mids_ts", 0))),
            }
            for key, value in kv.items():
                self.conn.execute(
                    "INSERT INTO kv(key, value) VALUES(?,?)"
                    " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, value),
                )

    # -- event tables -----------------------------------------------------
    def record_trade(self, trade: dict[str, Any]) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO trades(ts, coin, side, delta, fill_px, mid, notional,"
                " fee, realized, szi_after, reason, detail)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    int(trade["ts"]), trade["coin"], trade["side"],
                    float(trade["delta"]), float(trade["fill_px"]),
                    float(trade.get("mid") or 0.0), float(trade["notional"]),
                    float(trade.get("fee") or 0.0), float(trade.get("realized") or 0.0),
                    float(trade.get("szi_after") or 0.0), trade.get("reason"),
                    trade.get("detail"),
                ),
            )

    def recent_signal_ts_by_addr(self, since: int) -> dict[str, int]:
        """Latest signal timestamp per target account since ``since``."""
        try:
            rows = self.conn.execute(
                "SELECT addr, MAX(ts) FROM signals"
                " WHERE ts >= ? AND addr IS NOT NULL GROUP BY addr",
                (int(since),),
            ).fetchall()
        except sqlite3.Error:
            return {}
        return {str(row[0]).lower(): int(row[1]) for row in rows}

    def record_signals(self, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        with self.conn:
            self.conn.executemany(
                "INSERT INTO signals(ts, master, addr, coin, prev_szi, target_szi,"
                " copy_delta, reason, target_notional, book_equity, copied)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                [
                    (
                        int(row["ts"]), row.get("master"), row.get("addr"),
                        row["coin"], float(row.get("prev_szi") or 0.0),
                        float(row.get("target_szi") or 0.0),
                        float(row.get("copy_delta") or 0.0), row.get("reason"),
                        float(row.get("target_notional") or 0.0),
                        float(row.get("book_equity") or 0.0),
                        1 if row.get("copied") else 0,
                    )
                    for row in rows
                ],
            )

    def record_equity(self, ts: int, equity: float, cash: float,
                      unrealized: float, gross: float, net: float) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO equity_history(ts, equity, cash, unrealized, gross, net)"
                " VALUES(?,?,?,?,?,?)"
                " ON CONFLICT(ts) DO UPDATE SET equity=excluded.equity,"
                " cash=excluded.cash, unrealized=excluded.unrealized,"
                " gross=excluded.gross, net=excluded.net",
                (int(ts), float(equity), float(cash), float(unrealized),
                 float(gross), float(net)),
            )


def _float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default
