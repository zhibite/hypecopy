"""Scout: fetch a candidate's history, replay it, and persist the result.

The web dashboard runs this in a background thread; the CLI runs it
synchronously.  Nothing here signs or places an order.

Data flow
---------
watchlist + custom addresses
        |
        v
HL /info: clearinghouseState (equity, leverage), userFillsByTime,
          metaAndAssetCtxs, candleSnapshot
        |
        v
runtime/scout.db: fills cache, candles cache, results, run status
        |
        v
replay.simulate()  ->  score()  ->  results row
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable

from api import InfoClient
from config import Config
import replay

ADDRESS_RE = re.compile(r"0x[0-9a-fA-F]{40}")
DAY_MS = 86_400_000
RUN_LOCK = threading.Lock()
STATUS_KEY = "scout_status"

SCHEMA = """
CREATE TABLE IF NOT EXISTS fills (
  addr TEXT NOT NULL,
  fid TEXT NOT NULL,
  t INTEGER NOT NULL,
  raw TEXT NOT NULL,
  PRIMARY KEY (addr, fid)
);
CREATE INDEX IF NOT EXISTS idx_scout_fills_addr_t ON fills(addr, t);

CREATE TABLE IF NOT EXISTS fills_meta (
  addr TEXT PRIMARY KEY,
  start_ms INTEGER NOT NULL,
  end_ms INTEGER NOT NULL,
  fetched_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS candles (
  coin TEXT NOT NULL,
  interval TEXT NOT NULL,
  t INTEGER NOT NULL,
  o REAL NOT NULL,
  h REAL NOT NULL,
  l REAL NOT NULL,
  c REAL NOT NULL,
  PRIMARY KEY (coin, interval, t)
);

CREATE TABLE IF NOT EXISTS candles_meta (
  coin TEXT NOT NULL,
  interval TEXT NOT NULL,
  start_ms INTEGER NOT NULL,
  end_ms INTEGER NOT NULL,
  fetched_at INTEGER NOT NULL,
  PRIMARY KEY (coin, interval, start_ms, end_ms)
);

CREATE TABLE IF NOT EXISTS results (
  addr TEXT PRIMARY KEY,
  label TEXT,
  window_days INTEGER NOT NULL,
  sim_equity REAL NOT NULL,
  leader_equity REAL,
  updated_at INTEGER NOT NULL,
  score REAL NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'ok',
  error TEXT,
  metrics_json TEXT,
  curve_json TEXT,
  trades_json TEXT
);

CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT
);
"""


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

def db_path(cfg: Config) -> Path:
    state = Path(cfg.resolve(cfg.state_path))
    return state.with_name("scout.db")


def connect(cfg: Config) -> sqlite3.Connection:
    path = db_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


def _kv_get(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return str(row["value"]) if row else None


def _kv_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?,?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
    conn.commit()


def read_status(conn: sqlite3.Connection | None) -> dict[str, Any]:
    if conn is None:
        return {}
    try:
        raw = _kv_get(conn, STATUS_KEY)
        return json.loads(raw) if raw else {}
    except (sqlite3.Error, ValueError, TypeError):
        return {}


def write_status(conn: sqlite3.Connection, status: dict[str, Any]) -> None:
    _kv_set(conn, STATUS_KEY, json.dumps(status, ensure_ascii=False, separators=(",", ":")))


# ---------------------------------------------------------------------------
# Candidates
# ---------------------------------------------------------------------------

def parse_addresses(text: str) -> list[str]:
    seen: dict[str, None] = {}
    for match in ADDRESS_RE.findall(text or ""):
        seen.setdefault(match.lower(), None)
    return list(seen)


def load_watchlist(cfg: Config, tiers: Iterable[str] | None = None) -> list[dict[str, Any]]:
    """Watchlist JSON -> unique candidates with human labels.

    A row's monitor list includes its master and trading subaccounts.  The
    master keeps the row label; subaccounts get a "· 子账户" suffix.
    """
    path = cfg.resolve(cfg.watchlist_path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    selected = data.get("tiers") or {}
    wanted = list(tiers) if tiers is not None else list(cfg.tiers)
    if not wanted or "*" in wanted:
        wanted = list(selected)
    out: dict[str, dict[str, Any]] = {}
    for tier in wanted:
        for row in selected.get(tier) or []:
            master = str(row.get("master") or "").lower()
            label = str(row.get("label") or "")
            if not ADDRESS_RE.fullmatch(master):
                continue
            out.setdefault(master, {
                "addr": master, "label": label or master[:10],
                "source": f"watchlist:{tier}", "master": master,
            })
            for addr in row.get("monitor") or []:
                addr = str(addr).lower()
                if not ADDRESS_RE.fullmatch(addr) or addr == master:
                    continue
                out.setdefault(addr, {
                    "addr": addr,
                    "label": f"{label} · 子账户" if label else "子账户",
                    "source": f"watchlist:{tier}", "master": master,
                })
    return list(out.values())


def custom_candidates(addresses: Iterable[str]) -> list[dict[str, Any]]:
    seen: dict[str, None] = {}
    for addr in addresses:
        if ADDRESS_RE.fullmatch(str(addr)):
            seen.setdefault(str(addr).lower(), None)
    return [
        {"addr": addr, "label": "自定义", "source": "custom", "master": None}
        for addr in seen
    ]


# ---------------------------------------------------------------------------
# HL reads + cache
# ---------------------------------------------------------------------------

class CandidateError(RuntimeError):
    pass


def _meta_cached(client: InfoClient, conn: sqlite3.Connection, max_age_s: int = 3600
                 ) -> dict[str, dict[str, Any]]:
    cached = _kv_get(conn, "meta_cache")
    cached_at = int(_kv_get(conn, "meta_cache_at") or 0)
    if cached and time.time() - cached_at < max_age_s:
        try:
            return json.loads(cached)
        except ValueError:
            pass
    raw = client.meta_and_asset_ctxs()
    meta: dict[str, dict[str, Any]] = {}
    for coin, row in (raw or {}).items():
        try:
            meta[coin] = {
                "sz_decimals": int(row.get("sz_decimals") or 0),
                "max_leverage": int(row.get("max_leverage") or 20),
                "day_ntl_vlm": float(row.get("day_ntl_vlm") or 0.0),
                "mark_px": float(row.get("mark_px") or 0.0),
            }
        except (TypeError, ValueError):
            continue
    if meta:
        _kv_set(conn, "meta_cache", json.dumps(meta, separators=(",", ":")))
        _kv_set(conn, "meta_cache_at", str(int(time.time())))
    return meta


def _insert_fill(conn: sqlite3.Connection, addr: str, raw: dict[str, Any]) -> None:
    t = int(raw.get("time") or 0)
    fid = str(raw.get("tid") or raw.get("hash") or "")
    if not fid:
        fid = f"{t}:{raw.get('coin')}:{raw.get('side')}:{raw.get('sz')}:{raw.get('px')}"
    conn.execute(
        "INSERT OR IGNORE INTO fills(addr, fid, t, raw) VALUES(?,?,?,?)",
        (addr, fid, t, json.dumps(raw, separators=(",", ":"))),
    )


def fetch_fills(client: InfoClient, conn: sqlite3.Connection, addr: str,
                start_ms: int, end_ms: int, cfg: Config) -> list[dict[str, Any]]:
    """Fills in [start_ms, end_ms], cached in scout.db.

    Coverage is extended incrementally: a cached run ending near `end_ms`
    fetches only the tail; a wider window (e.g. 30d -> 90d) refetches from
    the new start.  Duplicate fills are ignored by primary key.
    """
    row = conn.execute(
        "SELECT start_ms, end_ms, fetched_at FROM fills_meta WHERE addr=?",
        (addr,),
    ).fetchone()
    now = int(time.time())
    fetch_start = start_ms
    if row is not None:
        old_start, old_end, fetched_at = int(row[0]), int(row[1]), int(row[2])
        covered_start = old_start <= start_ms
        fresh = fetched_at > now - 3600
        covered_end = old_end >= end_ms - 60_000
        if covered_start and covered_end and (fresh or end_ms < now - 3600):
            return _load_fills(conn, addr, start_ms, end_ms)
        if covered_start:
            fetch_start = max(start_ms, old_end - 60_000)

    page_start = fetch_start
    pages = 0
    complete = False
    max_pages = int(cfg.scout_max_fills_pages)
    while page_start < end_ms and pages < max_pages:
        batch = client.user_fills_by_time(addr, page_start, end_ms)
        if not batch:
            complete = True
            break
        last_t = page_start
        for raw in batch:
            try:
                t = int(raw.get("time") or 0)
            except (TypeError, ValueError):
                continue
            if t > end_ms:
                continue
            _insert_fill(conn, addr, raw)
            last_t = max(last_t, t)
        pages += 1
        if len(batch) < 2000:
            complete = True
            break
        if last_t <= page_start:
            break
        page_start = last_t + 1
    if page_start >= end_ms:
        complete = True

    # Never claim coverage past the last page we actually fetched: an HFT
    # wallet that hits the page cap must be resumed, not treated as complete.
    covered_end = end_ms if complete else min(end_ms, page_start)
    new_start = min(start_ms, int(row[0])) if row is not None else start_ms
    new_end = max(covered_end, int(row[1])) if row is not None else covered_end
    conn.execute(
        "INSERT INTO fills_meta(addr, start_ms, end_ms, fetched_at) VALUES(?,?,?,?)"
        " ON CONFLICT(addr) DO UPDATE SET start_ms=excluded.start_ms,"
        " end_ms=excluded.end_ms, fetched_at=excluded.fetched_at",
        (addr, new_start, new_end, now),
    )
    conn.commit()
    return _load_fills(conn, addr, start_ms, end_ms)


def _load_fills(conn: sqlite3.Connection, addr: str, start_ms: int,
                end_ms: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT raw FROM fills WHERE addr=? AND t BETWEEN ? AND ? ORDER BY t ASC",
        (addr, int(start_ms), int(end_ms)),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        try:
            out.append(json.loads(row[0]))
        except (TypeError, ValueError):
            continue
    return out


def fetch_account(client: InfoClient, addr: str) -> tuple[float, dict[str, float]]:
    state = client.clearinghouse_state(addr, "")
    try:
        equity = float(state["marginSummary"]["accountValue"])
    except (KeyError, TypeError, ValueError) as exc:
        raise CandidateError("无法读取账户权益") from exc
    leverage: dict[str, float] = {}
    for item in state.get("assetPositions") or []:
        try:
            pos = item["position"]
            coin = str(pos["coin"])
            if not replay.is_perp_coin(coin):
                continue
            leverage[coin] = float((pos.get("leverage") or {}).get("value") or 1.0)
        except (KeyError, TypeError, ValueError):
            continue
    return equity, leverage


def fetch_candles(client: InfoClient, conn: sqlite3.Connection, coin: str,
                  interval: str, spans: Iterable[tuple[int, int]],
                  cfg: Config) -> list[dict[str, Any]]:
    spans = list(spans)
    if not spans:
        return []
    interval_ms = replay.INTERVAL_MS.get(interval, 60_000)
    chunk_ms = interval_ms * int(cfg.scout_candle_chunk)
    now = int(time.time())
    for start_ms, end_ms in spans:
        if end_ms <= start_ms:
            continue
        # Coverage is density-based, not keyed on the exact span: a 30d run's
        # cached bars already satisfy a later 7d run on the same coin.  A
        # span ending near "now" must also have a bar within two intervals,
        # since that bar may still have been forming at fetch time.
        row = conn.execute(
            "SELECT COUNT(*) AS n, MIN(t) AS mn, MAX(t) AS mx FROM candles"
            " WHERE coin=? AND interval=? AND t BETWEEN ? AND ?",
            (coin, interval, int(start_ms), int(end_ms)),
        ).fetchone()
        expected = max(1, int((end_ms - start_ms) // interval_ms))
        recent = end_ms < now - 3600 or (
            row["mx"] is not None and int(row["mx"]) >= end_ms - 2 * interval_ms
        )
        if (row["n"] >= expected * 0.9 and row["mn"] is not None
                and int(row["mn"]) <= start_ms + interval_ms and recent):
            continue
        cursor = int(start_ms)
        pages = 0
        fetched_any = False
        while cursor < end_ms and pages < 30:
            batch_end = min(cursor + chunk_ms, end_ms)
            try:
                rows = client.candle_snapshot(coin, interval, cursor, batch_end)
            except Exception:  # noqa: BLE001 - candles are optional; replay falls back
                rows = []
            if not rows:
                break
            fetched_any = True
            last_t = cursor
            for bar in rows:
                try:
                    t = int(bar["t"])
                    if t < start_ms or t > end_ms:
                        continue
                    conn.execute(
                        "INSERT OR IGNORE INTO candles(coin, interval, t, o, h, l, c)"
                        " VALUES(?,?,?,?,?,?,?)",
                        (coin, interval, t, float(bar["o"]), float(bar["h"]),
                         float(bar["l"]), float(bar["c"])),
                    )
                    last_t = max(last_t, t)
                except (KeyError, TypeError, ValueError):
                    continue
            pages += 1
            if last_t <= cursor:
                break
            cursor = last_t + interval_ms
        if fetched_any:
            conn.execute(
                "INSERT OR REPLACE INTO candles_meta"
                "(coin, interval, start_ms, end_ms, fetched_at) VALUES(?,?,?,?,?)",
                (coin, interval, int(start_ms), int(end_ms), now),
            )
            conn.commit()
    rows = conn.execute(
        "SELECT t, o, h, l, c FROM candles WHERE coin=? AND interval=?"
        " AND t BETWEEN ? AND ? ORDER BY t ASC",
        (coin, interval, min(s for s, _ in spans), max(e for _, e in spans)),
    ).fetchall()
    return [dict(row) for row in rows]


# ---------------------------------------------------------------------------
# One candidate + one run
# ---------------------------------------------------------------------------

def run_candidate(client: InfoClient, conn: sqlite3.Connection, cfg: Config,
                  candidate: dict[str, Any], window_days: int,
                  sim_equity: float, meta: dict[str, dict[str, Any]],
                  now_ms: int | None = None) -> dict[str, Any]:
    now_ms = int(now_ms or time.time() * 1000)
    start_ms = now_ms - int(window_days) * DAY_MS
    addr = candidate["addr"]
    label = candidate.get("label") or addr[:10]
    try:
        leader_equity, leader_leverage = fetch_account(client, addr)
        if leader_equity <= 0:
            raise CandidateError("leader 当前权益为 0，无法按权益比例回放")
        raw_fills = fetch_fills(client, conn, addr, start_ms, now_ms, cfg)
        poll_ms = max(1_000, int(cfg.poll_interval_sec * 1000))
        by_coin, _, _ = replay.build_events(raw_fills, poll_ms)
        spans = replay.trip_spans(by_coin, now_ms)
        candles: dict[str, list[dict[str, Any]]] = {}
        for coin, coin_spans in spans.items():
            clamped = [(s, min(e, now_ms)) for s, e in coin_spans if s < now_ms]
            if clamped:
                candles[coin] = fetch_candles(
                    client, conn, coin, cfg.scout_candle_interval, clamped, cfg,
                )
        result = replay.simulate(
            raw_fills,
            candles,
            leader_equity=leader_equity,
            leader_leverage=leader_leverage,
            coin_meta=meta,
            cfg=cfg,
            sim_equity=sim_equity,
            window_start_ms=start_ms,
            window_end_ms=now_ms,
            poll_ms=poll_ms,
        )
        metrics = result.metrics()
        score, flags = replay.score(metrics)
        metrics["flags"] = sorted(set(flags))
        metrics["score"] = round(score, 2)
        metrics["window_days"] = int(window_days)
        metrics["address"] = addr
        metrics["label"] = label
        metrics["generated_at"] = int(time.time())
        curve = [{"ts": int(t), "equity": round(float(v), 4)}
                 for t, v in result.curve]
        _save_result(conn, addr, label, window_days, sim_equity, leader_equity,
                     score, "ok", None, metrics, curve, result.trades)
        return {"addr": addr, "label": label, "status": "ok", "score": score,
                "metrics": metrics}
    except Exception as exc:  # noqa: BLE001 - one bad wallet must not stop the run
        message = str(exc) or type(exc).__name__
        _save_result(conn, addr, label, window_days, sim_equity, None, -200.0,
                     "error", message, {"flags": ["error"], "window_days": window_days},
                     [], [])
        return {"addr": addr, "label": label, "status": "error", "error": message}


def _save_result(conn: sqlite3.Connection, addr: str, label: str, window_days: int,
                 sim_equity: float, leader_equity: float | None, score: float,
                 status: str, error: str | None, metrics: dict[str, Any],
                 curve: list[dict[str, Any]], trades: list[dict[str, Any]]) -> None:
    conn.execute(
        "INSERT INTO results(addr, label, window_days, sim_equity, leader_equity,"
        " updated_at, score, status, error, metrics_json, curve_json, trades_json)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)"
        " ON CONFLICT(addr) DO UPDATE SET label=excluded.label,"
        " window_days=excluded.window_days, sim_equity=excluded.sim_equity,"
        " leader_equity=excluded.leader_equity, updated_at=excluded.updated_at,"
        " score=excluded.score, status=excluded.status, error=excluded.error,"
        " metrics_json=excluded.metrics_json, curve_json=excluded.curve_json,"
        " trades_json=excluded.trades_json",
        (addr, label, int(window_days), float(sim_equity), leader_equity,
         int(time.time()), float(score), status, error,
         json.dumps(metrics, ensure_ascii=False, separators=(",", ":")),
         json.dumps(curve, separators=(",", ":")),
         json.dumps(trades[-200:], separators=(",", ":"))),
    )
    conn.commit()


def run_scout(cfg: Config, candidates: list[dict[str, Any]],
              window_days: int | None = None,
              sim_equity: float | None = None,
              progress: Callable[[dict[str, Any]], None] | None = None
              ) -> dict[str, Any]:
    window_days = int(window_days or cfg.scout_window_days)
    sim_equity = float(sim_equity or cfg.scout_sim_equity_usd)
    window_days = max(1, min(90, window_days))
    candidates = candidates[: int(cfg.scout_max_candidates)]
    conn = connect(cfg)
    started = int(time.time())
    status = {
        "running": True, "started_at": started, "updated_at": started,
        "finished_at": None, "total": len(candidates), "done": 0,
        "current": None, "error": None, "window_days": window_days,
        "sim_equity": sim_equity,
    }
    write_status(conn, status)
    if progress:
        progress(dict(status))
    try:
        client = InfoClient(cfg.api_url)
        meta = _meta_cached(client, conn)
        now_ms = int(time.time() * 1000)
        for i, candidate in enumerate(candidates):
            status.update(current=candidate.get("label") or candidate["addr"],
                          updated_at=int(time.time()))
            write_status(conn, status)
            if progress:
                progress(dict(status))
            result = run_candidate(client, conn, cfg, candidate, window_days,
                                   sim_equity, meta, now_ms)
            status.update(done=i + 1, updated_at=int(time.time()),
                          last=result, error=result.get("error"))
            write_status(conn, status)
            if progress:
                progress(dict(status))
        status.update(running=False, current=None, finished_at=int(time.time()),
                      updated_at=int(time.time()))
        write_status(conn, status)
        if progress:
            progress(dict(status))
        return status
    except Exception as exc:  # noqa: BLE001
        status.update(running=False, current=None, error=str(exc),
                      finished_at=int(time.time()), updated_at=int(time.time()))
        write_status(conn, status)
        if progress:
            progress(dict(status))
        raise
    finally:
        conn.close()


def start_background_run(cfg: Config, candidates: list[dict[str, Any]],
                         window_days: int | None = None,
                         sim_equity: float | None = None) -> bool:
    """Start a run in a daemon thread.  False when one is already active."""
    if not candidates:
        raise ValueError("no candidates")
    if not RUN_LOCK.acquire(blocking=False):
        return False

    def worker() -> None:
        try:
            run_scout(cfg, candidates, window_days, sim_equity)
        except Exception as exc:  # noqa: BLE001 - surface a failed start on the page
            try:
                conn = connect(cfg)
                status = read_status(conn)
                status.update(running=False, current=None, error=str(exc),
                              finished_at=int(time.time()),
                              updated_at=int(time.time()))
                write_status(conn, status)
                conn.close()
            except Exception:  # noqa: BLE001
                pass
        finally:
            RUN_LOCK.release()

    threading.Thread(target=worker, name="scout-run", daemon=True).start()
    return True
