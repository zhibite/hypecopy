"""Read-only queries for the HypeCopy dashboard."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

BJ = timezone(timedelta(hours=8))

PROJECT_DIR = Path(
    os.environ.get("HYPECOPY_PROJECT_DIR", Path(__file__).resolve().parents[1])
)


def default_db_path() -> Path:
    """Must match config.paper.json's runtime state path."""
    return PROJECT_DIR / "runtime" / "hypecopy.db"


DB_PATH = Path(os.environ.get("HYPECOPY_DB_PATH") or default_db_path())
SCOUT_DB_PATH = Path(
    os.environ.get("HYPECOPY_SCOUT_DB_PATH") or (DB_PATH.parent / "scout.db")
)
CONFIG_PATH = Path(
    os.environ.get("HYPECOPY_CONFIG_PATH", PROJECT_DIR / "config.paper.json")
)

PAGE_DEFAULT = 50


def connect() -> sqlite3.Connection | None:
    if not DB_PATH.exists():
        return None
    try:
        conn = sqlite3.connect(str(DB_PATH), timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA query_only=ON")
        return conn
    except sqlite3.Error:
        return None


def connect_write() -> sqlite3.Connection | None:
    if not DB_PATH.exists():
        return None
    try:
        conn = sqlite3.connect(str(DB_PATH), timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        return conn
    except sqlite3.Error:
        return None


def close(conn: sqlite3.Connection | None) -> None:
    if conn is not None:
        try:
            conn.close()
        except sqlite3.Error:
            pass


def _all(conn: sqlite3.Connection | None, sql: str,
         params: tuple | list = ()) -> list[dict[str, Any]]:
    if conn is None:
        return []
    try:
        return [dict(row) for row in conn.execute(sql, tuple(params)).fetchall()]
    except sqlite3.Error:
        return []


def _one(conn: sqlite3.Connection | None, sql: str,
         params: tuple | list = ()) -> dict[str, Any] | None:
    rows = _all(conn, sql, params)
    return rows[0] if rows else None


def _scalar(conn: sqlite3.Connection | None, sql: str,
            params: tuple | list = (), default: float = 0.0) -> float:
    row = _one(conn, sql, params)
    if not row:
        return default
    value = next(iter(row.values()))
    try:
        return float(value) if value is not None else default
    except (TypeError, ValueError):
        return default


def kv_int(conn: sqlite3.Connection | None, key: str) -> int | None:
    row = _one(conn, "SELECT value FROM kv WHERE key = ?", (key,))
    if not row:
        return None
    try:
        return int(row["value"])
    except (TypeError, ValueError):
        return None


def kv_str(conn: sqlite3.Connection | None, key: str) -> str | None:
    row = _one(conn, "SELECT value FROM kv WHERE key = ?", (key,))
    return str(row["value"]) if row else None


def _today_start_bj() -> int:
    return int(
        datetime.now(BJ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    )


def open_positions(conn: sqlite3.Connection | None,
                   limit: int = 500) -> list[dict[str, Any]]:
    return _all(
        conn,
        "SELECT * FROM positions ORDER BY ABS(notional) DESC LIMIT ?",
        (int(limit),),
    )


def recent_trades(conn: sqlite3.Connection | None,
                  limit: int = 20) -> list[dict[str, Any]]:
    return _all(
        conn, "SELECT * FROM trades ORDER BY ts DESC, id DESC LIMIT ?", (int(limit),)
    )


def recent_signals(conn: sqlite3.Connection | None,
                   limit: int = 20) -> list[dict[str, Any]]:
    return _all(
        conn,
        "SELECT s.*, b.label AS book_label, ta.label AS account_label"
        " FROM signals s"
        " LEFT JOIN books b ON b.master = s.master"
        " LEFT JOIN target_accounts ta ON ta.master = s.master AND ta.addr = s.addr"
        " ORDER BY s.ts DESC, s.id DESC LIMIT ?",
        (int(limit),),
    )


def summary(conn: sqlite3.Connection | None) -> dict[str, Any]:
    acc = _one(conn, "SELECT * FROM account WHERE id = 1") or {}
    positions = open_positions(conn, limit=10_000)
    unrealized = sum(float(p.get("upnl") or 0.0) for p in positions)
    gross = sum(abs(float(p.get("notional") or 0.0)) for p in positions)
    net = sum(
        float(p.get("szi") or 0.0) * float(p.get("mark") or 0.0)
        for p in positions
    )
    cash = float(acc.get("cash") or 0.0)
    starting = float(acc.get("starting_cash") or 0.0)
    realized = float(acc.get("realized_pnl") or 0.0)
    fees = float(acc.get("fees_paid") or 0.0)
    equity = cash + unrealized
    total_pnl = equity - starting
    today_start = _today_start_bj()

    today_realized = _scalar(
        conn, "SELECT COALESCE(SUM(realized),0) FROM trades WHERE ts >= ?",
        (today_start,),
    )
    today_fees = _scalar(
        conn, "SELECT COALESCE(SUM(fee),0) FROM trades WHERE ts >= ?",
        (today_start,),
    )
    today_fills = int(_scalar(
        conn, "SELECT COUNT(*) FROM trades WHERE ts >= ?", (today_start,)
    ))
    day_start_equity_row = _one(
        conn,
        "SELECT equity FROM equity_history WHERE ts >= ? ORDER BY ts ASC LIMIT 1",
        (today_start,),
    )
    day_start_equity = (
        float(day_start_equity_row["equity"]) if day_start_equity_row else equity
    )
    day_pnl = equity - day_start_equity

    signals_total = int(_scalar(conn, "SELECT COUNT(*) FROM signals"))
    signals_copied = int(_scalar(
        conn, "SELECT COUNT(*) FROM signals WHERE copied = 1"
    ))
    last_trade_ts = int(_scalar(
        conn, "SELECT COALESCE(MAX(ts),0) FROM trades"
    ) or 0)
    last_signal_ts = int(_scalar(
        conn, "SELECT COALESCE(MAX(ts),0) FROM signals WHERE master IS NOT NULL"
    ) or 0)

    heartbeat = kv_int(conn, "bot_heartbeat")
    now = int(time.time())
    bot_online = bool(heartbeat and now - heartbeat <= 90)
    halted = kv_str(conn, "halted") == "1"
    halt_reason = kv_str(conn, "halt_reason") or None
    peak = float(kv_str(conn, "peak_equity") or 0.0) or starting
    drawdown = ((peak - equity) / peak) if peak > 0 else 0.0

    return {
        "starting_cash": starting,
        "cash": cash,
        "unrealized": unrealized,
        "realized": realized,
        "fees_paid": fees,
        "equity": equity,
        "gross": gross,
        "net": net,
        "gross_pct": (gross / equity) if equity > 0 else 0.0,
        "total_pnl": total_pnl,
        "total_return": (total_pnl / starting) if starting else None,
        "today_realized": today_realized,
        "today_fees": today_fees,
        "today_net": today_realized - today_fees,
        "today_fills": today_fills,
        "day_pnl": day_pnl,
        "open_positions": len(positions),
        "signals_total": signals_total,
        "signals_copied": signals_copied,
        "copy_rate": (signals_copied / signals_total) if signals_total else None,
        "last_trade_ts": last_trade_ts or None,
        "last_signal_ts": last_signal_ts or None,
        "bot_heartbeat": heartbeat,
        "bot_online": bot_online,
        "halted": halted,
        "halt_reason": halt_reason,
        "peak_equity": peak,
        "drawdown": drawdown,
    }


def daily_pnl(conn: sqlite3.Connection | None, days: int = 14) -> list[dict[str, Any]]:
    return _all(
        conn,
        "SELECT date(ts, 'unixepoch', '+8 hours') AS d,"
        "       ROUND(SUM(realized) - SUM(fee), 2) AS pnl,"
        "       COUNT(*) AS n"
        " FROM trades GROUP BY d ORDER BY d DESC LIMIT ?",
        (int(days),),
    )


def equity_series(conn: sqlite3.Connection | None, hours: int = 48) -> list[dict[str, Any]]:
    since = int(time.time()) - max(1, int(hours)) * 3600
    return _all(
        conn,
        "SELECT ts, equity, cash, unrealized, gross, net FROM equity_history"
        " WHERE ts >= ? ORDER BY ts ASC",
        (since,),
    )


def _page_bounds(page: int, per_page: int) -> tuple[int, int]:
    page = max(1, int(page or 1))
    per_page = max(1, min(200, int(per_page or PAGE_DEFAULT)))
    return (page - 1) * per_page, per_page


def trades_page(conn: sqlite3.Connection | None, *, coin: str = "",
                side: str = "", start_ts: int | None = None,
                end_ts: int | None = None, page: int = 1,
                per_page: int = PAGE_DEFAULT) -> dict[str, Any]:
    where: list[str] = []
    params: list[Any] = []
    if coin:
        where.append("coin = ?")
        params.append(coin.upper())
    if side in ("BUY", "SELL"):
        where.append("side = ?")
        params.append(side)
    if start_ts:
        where.append("ts >= ?")
        params.append(int(start_ts))
    if end_ts:
        where.append("ts < ?")
        params.append(int(end_ts))
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    offset, limit = _page_bounds(page, per_page)
    total = int(_scalar(conn, "SELECT COUNT(*) FROM trades" + clause, params))
    rows = _all(
        conn,
        "SELECT * FROM trades" + clause
        + " ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?",
        params + [limit, offset],
    )
    sums_row = _one(
        conn,
        "SELECT COALESCE(SUM(notional),0) AS notional,"
        " COALESCE(SUM(fee),0) AS fee,"
        " COALESCE(SUM(realized),0) AS realized,"
        " COALESCE(SUM(CASE WHEN side='BUY' THEN notional END),0) AS buy_notional,"
        " COALESCE(SUM(CASE WHEN side='SELL' THEN notional END),0) AS sell_notional"
        " FROM trades" + clause,
        params,
    ) or {}
    sums = {
        "notional": 0.0,
        "fee": 0.0,
        "realized": 0.0,
        "buy_notional": 0.0,
        "sell_notional": 0.0,
    }
    sums.update({key: float(value or 0.0) for key, value in sums_row.items()})
    return {
        "rows": rows, "total": total, "page": page, "per_page": limit,
        "offset": offset, "sums": sums,
    }


def signals_page(conn: sqlite3.Connection | None, *, coin: str = "",
                 copied: str = "", reason: str = "", page: int = 1,
                 per_page: int = PAGE_DEFAULT) -> dict[str, Any]:
    where: list[str] = []
    params: list[Any] = []
    if coin:
        where.append("s.coin = ?")
        params.append(coin.upper())
    if copied in ("1", "0"):
        where.append("s.copied = ?")
        params.append(int(copied))
    if reason:
        where.append("s.reason = ?")
        params.append(reason)
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    offset, limit = _page_bounds(page, per_page)
    total = int(_scalar(conn, "SELECT COUNT(*) FROM signals s" + clause, params))
    rows = _all(
        conn,
        "SELECT s.*, b.label AS book_label, ta.label AS account_label"
        " FROM signals s"
        " LEFT JOIN books b ON b.master = s.master"
        " LEFT JOIN target_accounts ta ON ta.master = s.master AND ta.addr = s.addr"
        + clause
        + " ORDER BY s.ts DESC, s.id DESC LIMIT ? OFFSET ?",
        params + [limit, offset],
    )
    return {
        "rows": rows, "total": total, "page": page, "per_page": limit,
        "offset": offset,
    }


def signal_summary(conn: sqlite3.Connection | None) -> list[dict[str, Any]]:
    return _all(
        conn,
        "SELECT copied, reason, COUNT(*) AS n,"
        " COALESCE(SUM(target_notional),0) AS notional"
        " FROM signals GROUP BY copied, reason ORDER BY n DESC",
    )


def books_summary(conn: sqlite3.Connection | None) -> list[dict[str, Any]]:
    return _all(
        conn,
        "SELECT b.*, COUNT(DISTINCT ta.addr) AS accounts,"
        " MAX(ta.last_success) AS last_poll,"
        " SUM(CASE WHEN ta.stale = 1 THEN 1 ELSE 0 END) AS stale_accounts,"
        " (SELECT COUNT(*) FROM target_positions tp WHERE tp.master = b.master)"
        " AS target_positions"
        " FROM books b LEFT JOIN target_accounts ta ON ta.master = b.master"
        " WHERE b.active = 1 GROUP BY b.master ORDER BY b.equity DESC",
    )


def target_positions(conn: sqlite3.Connection | None,
                     limit: int = 400) -> list[dict[str, Any]]:
    return _all(
        conn,
        "SELECT tp.*, b.label AS book_label, ta.label AS account_label,"
        "       COALESCE(l.our_szi, 0) AS our_szi,"
        "       COALESCE(l.active, 0) AS ledger_active,"
        "       COALESCE(l.prebaseline, 0) AS prebaseline,"
        "       COALESCE(l.blocked, 0) AS blocked,"
        "       COALESCE(l.prev_szi, 0) AS prev_szi"
        " FROM target_positions tp"
        " JOIN books b ON b.master = tp.master AND b.active = 1"
        " LEFT JOIN target_accounts ta ON ta.master = tp.master AND ta.addr = tp.addr"
        " LEFT JOIN ledger l ON l.master = tp.master AND l.addr = tp.addr"
        "   AND l.coin = tp.coin"
        " ORDER BY tp.master, ABS(tp.notional) DESC LIMIT ?",
        (int(limit),),
    )


def ledger_rows(conn: sqlite3.Connection | None,
                limit: int = 300) -> list[dict[str, Any]]:
    return _all(
        conn,
        "SELECT l.*, b.label AS book_label, ta.label AS account_label"
        " FROM ledger l"
        " JOIN books b ON b.master = l.master AND b.active = 1"
        " LEFT JOIN target_accounts ta ON ta.master = l.master AND ta.addr = l.addr"
        " WHERE ABS(l.our_szi) > 0 OR l.blocked = 1"
        " ORDER BY ABS(l.our_szi) DESC, l.coin LIMIT ?",
        (int(limit),),
    )


def request_resume() -> str | None:
    conn = connect_write()
    if conn is None:
        return "数据库不可用"
    try:
        conn.execute(
            "INSERT INTO kv(key, value) VALUES('resume_request', ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(int(time.time())),),
        )
        conn.commit()
        return None
    except sqlite3.Error as exc:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        return str(exc)
    finally:
        close(conn)


# ---------------------------------------------------------------------------
# Scout (runtime/scout.db, written by web/app.py's background thread)
# ---------------------------------------------------------------------------

def connect_scout() -> sqlite3.Connection | None:
    if not SCOUT_DB_PATH.exists():
        return None
    try:
        conn = sqlite3.connect(str(SCOUT_DB_PATH), timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA query_only=ON")
        return conn
    except sqlite3.Error:
        return None


def scout_status(conn: sqlite3.Connection | None) -> dict[str, Any]:
    row = _one(conn, "SELECT value FROM meta WHERE key = 'scout_status'")
    if not row:
        return {}
    try:
        parsed = json.loads(row["value"])
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def _parse_metrics(raw: Any) -> dict[str, Any]:
    try:
        parsed = json.loads(raw or "{}")
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def scout_results(conn: sqlite3.Connection | None) -> list[dict[str, Any]]:
    rows = _all(
        conn,
        "SELECT addr, label, window_days, sim_equity, leader_equity,"
        " updated_at, score, status, error, metrics_json"
        " FROM results ORDER BY score DESC, updated_at DESC",
    )
    out: list[dict[str, Any]] = []
    for row in rows:
        metrics = _parse_metrics(row.get("metrics_json"))
        row["metrics"] = metrics
        row["return_pct"] = metrics.get("return_pct") or 0.0
        row["max_drawdown_pct"] = metrics.get("max_drawdown_pct") or 0.0
        row["liquidations"] = int(metrics.get("liquidations") or 0)
        row["copies"] = int(metrics.get("copies") or 0)
        row["fees"] = metrics.get("fees") or 0.0
        row["fills"] = int(metrics.get("fills_in_window") or 0)
        row["capacity_pct"] = metrics.get("capacity_pct")
        row["flags"] = metrics.get("flags") or []
        out.append(row)
    return out


def scout_result(conn: sqlite3.Connection | None,
                 addr: str) -> dict[str, Any] | None:
    row = _one(conn, "SELECT * FROM results WHERE addr = ?", (addr.lower(),))
    if not row:
        return None
    row["metrics"] = _parse_metrics(row.get("metrics_json"))
    try:
        row["curve"] = json.loads(row.get("curve_json") or "[]")
    except (TypeError, ValueError):
        row["curve"] = []
    try:
        row["trades"] = json.loads(row.get("trades_json") or "[]")
    except (TypeError, ValueError):
        row["trades"] = []
    row["flags"] = row["metrics"].get("flags") or []
    return row


def scout_summary(results: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "count": len(results),
        "profitable": sum(1 for r in results if float(r.get("return_pct") or 0) > 0),
        "liquidated": sum(1 for r in results if int(r.get("liquidations") or 0) > 0),
        "errors": sum(1 for r in results if r.get("status") == "error"),
    }
