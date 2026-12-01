"""Historical replay of a candidate's fills through the live copy rules.

The replay answers one question: *if this engine had been copying this wallet
with the current settings, what would have happened to our paper account?*
It deliberately imports the same ``strategy.update_ledger`` and
``strategy.plan_trade`` the live paper engine uses, so the sizing, thresholds,
cooldowns and caps cannot drift into a second implementation.

What is modeled
---------------
* fills -> position deltas using HL's ``startPosition`` + signed ``sz``;
* fills coalesced into one observation per engine poll interval, because the
  live engine only reads the leader's position once per cycle;
* flips split into a close and an open (the copier cannot flip atomically);
* the leader's current equity as a constant denominator (same approximation
  copycat's Scout makes; see docs/scout.md);
* per-coin leverage copied from the leader, capped by
  ``scout_max_leverage`` and the coin's max leverage;
* taker fee, slippage, margin tracking and isolated liquidation at
  ``liq = entry * (1 -/+ distance)`` with maintenance margin
  ``1 / (2 * coin_max_leverage)``;
* mark-to-market on historical candles, with hourly equity points.

What is not modeled
-------------------
funding payments, cross-margin, order-book depth/impact, leader deposits or
withdrawals during the window, and the exact live poll phase.  These are
listed in ``docs/scout.md`` and surfaced as flags on the dashboard.
"""

from __future__ import annotations

import bisect
import math
from dataclasses import dataclass, field
from typing import Any, Iterable

from config import Config
from strategy import new_ledger_entry, plan_trade, scale_for_address, update_ledger

FLAT_EPS = 1e-6
INTERVAL_MS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "1h": 3_600_000}
CURVE_STEP_MS = 3_600_000
MAX_TRADES = 400
MARGIN_ROOM_FRAC = 0.95


# ---------------------------------------------------------------------------
# Fills -> position events
# ---------------------------------------------------------------------------

@dataclass
class PositionEvent:
    coin: str
    time_ms: int
    bucket_ms: int
    kind: str            # open | add | reduce | close
    side: str            # long | short
    delta_sz: float
    start_position: float
    end_position: float
    px: float


def is_perp_coin(coin: str) -> bool:
    """Main-DEX perp names only.  hypecopy deliberately never copies spot
    (``@151``, ``PURR/USDC``), outcome markets (``#12100``) or HIP-3
    tokenized stocks (``xyz:NVDA``)."""
    if not coin:
        return False
    if coin[0] in "@#":
        return False
    if "/" in coin or ":" in coin:
        return False
    return True


def _flat(value: float) -> float:
    return 0.0 if abs(value) < FLAT_EPS else value


def normalize_fill(raw: dict[str, Any]) -> dict[str, Any] | None:
    """One HL fill -> the small normalized shape the replay needs.

    ``startPosition`` is the key field: it is the leader's position *before*
    this fill, so the position after it is arithmetic, not a guess.  Fills
    without it are dropped and counted by the caller.
    """
    try:
        coin = str(raw.get("coin") or "")
        if not is_perp_coin(coin):
            return None
        side = str(raw.get("side") or "")
        if side not in ("B", "A", "Buy", "Sell"):
            return None
        is_buy = side in ("B", "Buy")
        sz = abs(float(raw.get("sz") or 0.0))
        px = float(raw.get("px") or 0.0)
        start = float(raw.get("startPosition"))
        t = int(raw.get("time") or 0)
    except (TypeError, ValueError):
        return None
    if sz <= 0 or px <= 0 or t <= 0:
        return None
    signed = sz if is_buy else -sz
    return {
        "time_ms": t,
        "coin": coin,
        "is_buy": is_buy,
        "sz": sz,
        "px": px,
        "start_position": start,
        "end_position": start + signed,
        "dir": str(raw.get("dir") or ""),
        "fee": _to_float(raw.get("fee")),
        "closed_pnl": _to_float(raw.get("closedPnl")),
        "tid": str(raw.get("tid") or raw.get("hash") or ""),
    }


def _to_float(value: Any) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def coalesce_fills(fills: list[dict[str, Any]], poll_ms: int) -> list[dict[str, Any]]:
    """Collapse each coin's fills inside one poll bucket into one synthetic
    fill, mirroring what the live engine can actually observe.

    A 20s bucket of 40 partial TWAP fills is one add to the live engine; an
    open+close inside the same bucket is invisible.  Keeping every fill here
    would overstate what hypecopy could have copied.
    """
    if poll_ms <= 0:
        poll_ms = 20_000
    buckets: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for fill in fills:
        buckets.setdefault((fill["coin"], fill["time_ms"] // poll_ms), []).append(fill)

    out: list[dict[str, Any]] = []
    for (coin, bucket), group in buckets.items():
        group.sort(key=lambda f: (f["time_ms"], f["tid"]))
        ends = {round(f["end_position"], 12) for f in group}
        firsts = [f for f in group if f["time_ms"] == group[0]["time_ms"]]
        first = next(
            (f for f in firsts if round(f["start_position"], 12) not in ends),
            firsts[0],
        )
        net = sum((f["sz"] if f["is_buy"] else -f["sz"]) for f in group)
        if abs(net) < FLAT_EPS:
            # Net position unchanged across the bucket: the live engine sees
            # nothing to copy.  The leader's fees in this round trip are not
            # ours to pay.
            continue
        gross = sum(f["sz"] for f in group)
        px = (
            sum(f["sz"] * f["px"] for f in group) / gross
            if gross > 0
            else group[-1]["px"]
        )
        # The engine observes at the end of its cycle, not at the leader's
        # fill time.  Use the bucket end (clamped by the caller's window).
        observe_ms = (bucket + 1) * poll_ms
        out.append({
            "time_ms": observe_ms,
            "bucket_ms": bucket * poll_ms,
            "coin": coin,
            "is_buy": net > 0,
            "sz": abs(net),
            "px": px,
            "start_position": first["start_position"],
            "end_position": first["start_position"] + net,
            "dir": "",
            "fee": sum(f["fee"] for f in group),
            "closed_pnl": sum(f["closed_pnl"] for f in group),
            "tid": group[-1]["tid"],
        })
    out.sort(key=lambda f: (f["time_ms"], f["coin"]))
    return out


def _classify(coin: str, t: int, bucket: int, start: float, end: float,
              px: float) -> list[PositionEvent]:
    start, end = _flat(start), _flat(end)
    if start == 0.0 and end == 0.0:
        return []
    if start == 0.0:
        return [PositionEvent(coin, t, bucket, "open", _side(end), abs(end),
                              start, end, px)]
    if end == 0.0:
        return [PositionEvent(coin, t, bucket, "close", _side(start), abs(start),
                              start, end, px)]
    if (start > 0) == (end > 0):
        kind = "add" if abs(end) > abs(start) else "reduce"
        return [PositionEvent(coin, t, bucket, kind, _side(start),
                              abs(abs(end) - abs(start)), start, end, px)]
    # Flip: close the old side, then open the new one.  The copier cannot
    # flip atomically across accounts, so the live engine would place both.
    return [
        PositionEvent(coin, t, bucket, "close", _side(start), abs(start),
                      start, 0.0, px),
        PositionEvent(coin, t, bucket, "open", _side(end), abs(end),
                      0.0, end, px),
    ]


def _side(signed: float) -> str:
    return "long" if signed > 0 else "short"


def reconstruct(fills: list[dict[str, Any]]) -> dict[str, list[PositionEvent]]:
    """Normalized/coalesced fills -> per-coin chronological events."""
    by_coin: dict[str, list[PositionEvent]] = {}
    for fill in sorted(fills, key=lambda f: (f["time_ms"], f["coin"], f["tid"])):
        events = _classify(
            fill["coin"], int(fill["time_ms"]), int(fill.get("bucket_ms") or fill["time_ms"]),
            float(fill["start_position"]), float(fill["end_position"]),
            float(fill["px"]),
        )
        if events:
            by_coin.setdefault(fill["coin"], []).extend(events)
    return by_coin


def merged_timeline(by_coin: dict[str, list[PositionEvent]]) -> list[PositionEvent]:
    events = [event for rows in by_coin.values() for event in rows]
    events.sort(key=lambda e: (e.time_ms, e.coin, 0 if e.kind == "close" else 1))
    return events


def build_events(raw_fills: Iterable[dict[str, Any]], poll_ms: int
                 ) -> tuple[dict[str, list[PositionEvent]], int, int]:
    """Raw HL fills -> (events by coin, usable fills, dropped fills)."""
    normalized: list[dict[str, Any]] = []
    dropped = 0
    for raw in raw_fills:
        # Spot / HIP-3 / outcome fills are outside hypecopy's universe by
        # design; they are filtered, not "dropped".  A perp fill with no
        # startPosition is a real data problem and is counted.
        if not is_perp_coin(str(raw.get("coin") or "")):
            continue
        fill = normalize_fill(raw)
        if fill is None:
            dropped += 1
            continue
        normalized.append(fill)
    coalesced = coalesce_fills(normalized, poll_ms)
    return reconstruct(coalesced), len(normalized), dropped


def trip_spans(by_coin: dict[str, list[PositionEvent]],
               window_end_ms: int) -> dict[str, list[tuple[int, int]]]:
    """Per coin, every interval in which the leader held a position and we
    could therefore hold a copy.

    A position that existed before the window starts from its first event
    (an add or reduce), not only from an ``open`` -- otherwise a leader who
    was already short BTC for the whole window would fetch no candles at all,
    even though an ``add_from_baseline`` can open our copy.
    """
    spans: dict[str, list[tuple[int, int]]] = {}
    for coin, events in by_coin.items():
        span_start: int | None = None
        for event in events:
            if span_start is None and (
                abs(event.start_position) > FLAT_EPS or abs(event.end_position) > FLAT_EPS
            ):
                span_start = event.time_ms
            if span_start is not None and abs(event.end_position) < FLAT_EPS:
                if event.time_ms > span_start:
                    spans.setdefault(coin, []).append((span_start, event.time_ms))
                span_start = None
        if span_start is not None:
            spans.setdefault(coin, []).append((span_start, window_end_ms))
    return spans


# ---------------------------------------------------------------------------
# Simulated account
# ---------------------------------------------------------------------------

@dataclass
class Candle:
    t: int
    o: float
    h: float
    l: float
    c: float


@dataclass
class SimPosition:
    coin: str
    szi: float
    avg_entry: float
    leverage: int
    margin: float
    liq_px: float | None
    opened_ms: int


@dataclass
class SimResult:
    equity: float
    return_pct: float
    max_drawdown_pct: float
    liquidations: int
    copies: int
    fills: int
    fees: float
    open_at_end: int
    skipped: dict[str, int]
    signal_skips: dict[str, int]
    flags: list[str]
    curve: list[tuple[int, float]]
    trades: list[dict[str, Any]]
    coins: list[str]
    fills_in_window: int
    dropped_fills: int
    leader_equity: float
    sim_equity: float
    last_fill_ts: int | None

    def metrics(self) -> dict[str, Any]:
        entry_skip_reasons = {
            "max_positions", "coin_cap", "gross_cap", "below_min_trade",
            "below_min_trade_after_cap", "below_min_trade_after_rounding",
            "below_size_grid", "margin_room",
        }
        entry_skips = sum(v for k, v in self.skipped.items()
                          if k in entry_skip_reasons)
        denom = self.copies + entry_skips
        capacity = (self.copies / denom * 100.0) if denom > 0 else None
        return {
            "equity": round(self.equity, 2),
            "return_pct": round(self.return_pct, 4),
            "max_drawdown_pct": round(self.max_drawdown_pct, 4),
            "liquidations": self.liquidations,
            "copies": self.copies,
            "fills": self.fills,
            "fees": round(self.fees, 4),
            "open_at_end": self.open_at_end,
            "skipped": dict(sorted(self.skipped.items())),
            "signal_skips": dict(sorted(self.signal_skips.items())),
            "entry_skips": entry_skips,
            "capacity_pct": round(capacity, 2) if capacity is not None else None,
            "flags": list(self.flags),
            "coins": list(self.coins),
            "fills_in_window": self.fills_in_window,
            "dropped_fills": self.dropped_fills,
            "leader_equity": round(self.leader_equity, 2),
            "sim_equity": round(self.sim_equity, 2),
            "last_fill_ts": self.last_fill_ts,
            "copies_per_day": round(self.copies / max(1.0, self._days), 3),
        }

    _days: float = field(default=30.0, repr=False)


def _liq_price(entry: float, side: str, leverage: int,
               coin_max_lev: int) -> float | None:
    """Isolated liquidation price using HL's maintenance-margin fraction.

    Mirrors copycat's ``liq_distance_pct``: maintenance is
    ``1 / (2 * coin_max_leverage)``; a 1x long can never be liquidated.
    """
    if entry <= 0 or leverage <= 0:
        return None
    maint = 1.0 / (2.0 * max(1, int(coin_max_lev)))
    base = 1.0 / max(1, int(leverage)) - maint
    if base <= 0:
        return None
    if side == "long":
        frac = base / (1.0 - maint)
        return entry * (1.0 - frac) if frac < 1.0 else None
    frac = base / (1.0 + maint)
    return entry * (1.0 + frac)


class SimAccount:
    """USDC collateral + isolated perp positions, with fees and liquidations.

    Opening does not move cash; fees do.  Equity = cash + unrealized.  A
    liquidation removes the position and loses exactly its posted margin
    (isolated), matching copycat's Scout simulation.
    """

    def __init__(self, equity: float, fee_bps: float) -> None:
        self.start_equity = float(equity)
        self.cash = float(equity)
        self.fee_bps = float(fee_bps)
        self.positions: dict[str, SimPosition] = {}
        self.realized = 0.0
        self.fees = 0.0
        self.liquidations = 0
        self.fills = 0
        self.copies = 0
        self.skipped: dict[str, int] = {}
        self.trades: list[dict[str, Any]] = []
        self.peak = float(equity)
        self.trough_pct = 0.0

    # -- views ------------------------------------------------------------
    def position(self, coin: str) -> SimPosition | None:
        return self.positions.get(coin)

    def open_count(self) -> int:
        return len(self.positions)

    def posted_margin(self) -> float:
        return sum(p.margin for p in self.positions.values())

    def available_margin(self) -> float:
        # Isolated: cash not already posted backs new orders.  Unrealized
        # gains are locked inside their own position.
        return max(0.0, self.cash - self.posted_margin())

    def gross(self, marks: dict[str, float]) -> float:
        return sum(
            abs(p.szi) * (marks.get(coin) or p.avg_entry)
            for coin, p in self.positions.items()
        )

    def unrealized(self, marks: dict[str, float]) -> float:
        total = 0.0
        for coin, pos in self.positions.items():
            mark = marks.get(coin) or pos.avg_entry
            pnl = (mark - pos.avg_entry) * pos.szi
            total += max(-pos.margin, pnl)
        return total

    def equity(self, marks: dict[str, float]) -> float:
        return self.cash + self.unrealized(marks)

    def mark(self, marks: dict[str, float]) -> float:
        eq = self.equity(marks)
        if eq > self.peak:
            self.peak = eq
        if self.peak > 0:
            self.trough_pct = min(self.trough_pct, (eq - self.peak) / self.peak * 100.0)
        return eq

    def skip(self, reason: str) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + 1

    # -- fills ------------------------------------------------------------
    def fill(self, coin: str, delta: float, px: float, leverage: int,
             coin_max_lev: int, time_ms: int, reason: str) -> None:
        if abs(delta) < FLAT_EPS or px <= 0:
            return
        fee = abs(delta) * px * self.fee_bps / 10_000.0
        self.cash -= fee
        self.fees += fee
        self.fills += 1
        old = self.positions.get(coin)
        action = "open"
        realized = 0.0

        if old is None:
            self._open(coin, delta, px, leverage, coin_max_lev, time_ms)
            self.copies += 1
        elif (old.szi > 0) == (delta > 0):
            action = "add" if abs(old.szi + delta) > abs(old.szi) else "reduce"
            new_szi = old.szi + delta
            if abs(new_szi) < FLAT_EPS:
                self._close(coin)
                action = "close"
            else:
                add_notional = abs(delta) * px
                total_cost = abs(old.szi) * old.avg_entry + add_notional
                old.avg_entry = total_cost / abs(new_szi)
                old.szi = new_szi
                old.margin += add_notional / max(1, leverage)
                old.liq_px = _liq_price(old.avg_entry, _side(new_szi),
                                        old.leverage, coin_max_lev)
        else:
            close_qty = min(abs(delta), abs(old.szi))
            realized = (px - old.avg_entry) * close_qty * (1.0 if old.szi > 0 else -1.0)
            self.cash += realized
            self.realized += realized
            margin_closed = old.margin * (close_qty / abs(old.szi))
            new_szi = old.szi + delta
            if abs(new_szi) < FLAT_EPS:
                self._close(coin)
                action = "close"
            elif (new_szi > 0) == (old.szi > 0):
                old.szi = new_szi
                old.margin = max(0.0, old.margin - margin_closed)
                old.liq_px = _liq_price(old.avg_entry, _side(new_szi),
                                        old.leverage, coin_max_lev)
                action = "reduce"
            else:
                # Flip: close the old side and open the remainder in one fill.
                self._close(coin)
                self._open(coin, new_szi, px, old.leverage, coin_max_lev, time_ms)
                self.copies += 1
                action = "flip"

        self.trades.append({
            "ts": int(time_ms // 1000),
            "coin": coin,
            "action": action,
            "delta": round(delta, 10),
            "px": round(px, 8),
            "notional": round(abs(delta) * px, 4),
            "fee": round(fee, 4),
            "realized": round(realized, 4),
            "szi_after": round(self.positions[coin].szi, 10) if coin in self.positions else 0.0,
            "reason": reason,
        })
        if len(self.trades) > MAX_TRADES:
            self.trades = self.trades[-MAX_TRADES:]

    def _open(self, coin: str, szi: float, px: float, leverage: int,
              coin_max_lev: int, time_ms: int) -> None:
        notional = abs(szi) * px
        self.positions[coin] = SimPosition(
            coin=coin,
            szi=szi,
            avg_entry=px,
            leverage=max(1, int(leverage)),
            margin=notional / max(1, leverage),
            liq_px=_liq_price(px, _side(szi), leverage, coin_max_lev),
            opened_ms=int(time_ms),
        )

    def _close(self, coin: str) -> None:
        self.positions.pop(coin, None)

    def liquidate(self, coin: str, price: float, time_ms: int, why: str) -> bool:
        pos = self.positions.pop(coin, None)
        if pos is None:
            return False
        loss = pos.margin
        self.cash -= loss
        self.realized -= loss
        self.liquidations += 1
        self.trades.append({
            "ts": int(time_ms // 1000),
            "coin": coin,
            "action": "liquidation",
            "delta": 0.0,
            "px": round(price, 8),
            "notional": round(abs(pos.szi) * price, 4),
            "fee": 0.0,
            "realized": round(-loss, 4),
            "szi_after": 0.0,
            "reason": why,
        })
        if len(self.trades) > MAX_TRADES:
            self.trades = self.trades[-MAX_TRADES:]
        return True


# ---------------------------------------------------------------------------
# Simulation
# ---------------------------------------------------------------------------

def _to_candles(rows: Iterable[dict[str, Any]]) -> list[Candle]:
    out: list[Candle] = []
    for row in rows:
        try:
            out.append(Candle(
                int(row["t"]),
                float(row["o"]),
                float(row["h"]),
                float(row["l"]),
                float(row["c"]),
            ))
        except (KeyError, TypeError, ValueError):
            continue
    out.sort(key=lambda c: c.t)
    return out


def _mark_at(candles: list[Candle], times: list[int], t: int,
             fallback: float) -> float:
    idx = bisect.bisect_right(times, t) - 1
    if idx >= 0:
        return candles[idx].c
    return fallback


def _exec_price(candles: list[Candle], times: list[int], t: int, is_buy: bool,
                fallback: float, slippage_bps: float, interval_ms: int) -> float:
    """Next interval's open, so the replay never fills on information that
    only became known at the event's own bar close."""
    target = (t // interval_ms + 1) * interval_ms
    idx = bisect.bisect_left(times, target)
    px = candles[idx].o if idx < len(candles) and times[idx] == target else fallback
    slip = slippage_bps / 10_000.0
    return px * (1.0 + slip) if is_buy else px * (1.0 - slip)


def _round_delta(delta: float, sz_decimals: int) -> float:
    step = 10.0 ** (-max(0, int(sz_decimals)))
    qty = math.floor(abs(delta) / step + 1e-9) * step
    if qty <= 0:
        return 0.0
    return math.copysign(round(qty, int(sz_decimals)), delta)


def _block_ledger(entry: dict[str, Any]) -> None:
    entry["our_szi"] = 0.0
    entry["active"] = False
    entry["blocked"] = True


def _is_increase(want: float, have: float) -> bool:
    if abs(want) < FLAT_EPS:
        return False
    if abs(have) < FLAT_EPS:
        return True
    return (want > 0) == (have > 0) and abs(want) > abs(have)


def _execute_desired(acct: SimAccount, ledger: dict[str, dict[str, Any]],
                     marks: dict[str, float], candles: dict[str, list[Candle]],
                     times: dict[str, list[int]], meta: dict[str, dict[str, Any]],
                     leader_leverage: dict[str, float], max_lev: dict[str, int],
                     cfg: Config, now_ms: int,
                     last_trade_ts: dict[str, float], interval_ms: int,
                     slippage_bps: float) -> None:
    desired = {
        coin: float(entry.get("our_szi") or 0.0)
        for coin, entry in ledger.items()
        if abs(float(entry.get("our_szi") or 0.0)) > FLAT_EPS
    }
    coins = set(desired) | set(acct.positions)
    if not coins:
        return
    order = sorted(
        coins,
        key=lambda c: (
            1 if _is_increase(desired.get(c, 0.0), _szi(acct, c)) else 0,
            -abs(desired.get(c, 0.0)),
            c,
        ),
    )
    for coin in order:
        want = float(desired.get(coin, 0.0))
        have = _szi(acct, coin)
        mid = marks.get(coin)
        if not mid or mid <= 0:
            acct.skip("no_mid")
            continue
        coin_meta = meta.get(coin)
        if not coin_meta:
            acct.skip("unknown_coin")
            continue
        entry = ledger.get(coin)
        if entry is None:
            continue
        plan, reason = plan_trade(
            coin=coin,
            desired_szi=want,
            actual_szi=have,
            mid=mid,
            equity=acct.equity(marks),
            gross_notional=acct.gross(marks),
            open_positions=acct.open_count(),
            cfg=cfg,
            now=now_ms / 1000.0,
            last_trade_ts=last_trade_ts.get(coin, 0.0),
        )
        if plan is None:
            if reason is None:
                continue
            if reason == "max_positions":
                _block_ledger(entry)
            elif reason in (
                "coin_cap", "gross_cap", "below_min_trade",
                "below_min_trade_after_cap",
            ):
                entry["our_szi"] = have
            acct.skip(reason)
            continue

        if abs(float(plan.desired_szi)) < FLAT_EPS:
            delta = -have
        else:
            delta = _round_delta(float(plan.delta), int(coin_meta.get("sz_decimals") or 0))
        if abs(delta) < FLAT_EPS:
            entry["our_szi"] = have
            acct.skip("below_size_grid")
            continue
        if plan.increase and abs(delta) * mid < cfg.min_trade_usd:
            entry["our_szi"] = have
            acct.skip("below_min_trade_after_rounding")
            continue

        pos = acct.position(coin)
        if pos is not None:
            lev = max(1, int(pos.leverage))
        else:
            lev = int(leader_leverage.get(coin, max_lev.get(coin, 1)) or 1)
            lev = max(1, min(lev, max_lev.get(coin, 50), int(cfg.scout_max_leverage)))
        exec_px = _exec_price(
            candles.get(coin) or [], times.get(coin) or [], now_ms,
            delta > 0, mid, slippage_bps, interval_ms,
        )
        if plan.increase and _is_increase(want, have):
            add_margin = abs(delta) * exec_px / max(1, lev)
            if add_margin > acct.available_margin() * MARGIN_ROOM_FRAC + 1e-9:
                acct.skip("margin_room")
                continue

        acct.fill(coin, delta, exec_px, lev, max_lev.get(coin, 50), now_ms,
                  "copy")
        last_trade_ts[coin] = now_ms / 1000.0
        now_pos = acct.position(coin)
        entry["our_szi"] = now_pos.szi if now_pos is not None else 0.0


def _szi(acct: SimAccount, coin: str) -> float:
    pos = acct.position(coin)
    return pos.szi if pos is not None else 0.0


def _advance(acct: SimAccount, candles: dict[str, list[Candle]],
             times: dict[str, list[int]], marks: dict[str, float],
             from_ms: int, to_ms: int, curve: list[tuple[int, float]],
             curve_state: dict[str, int]) -> None:
    """Move marks (and liquidation checks) to ``to_ms``, then write hourly
    equity points up to it."""
    for coin, pos in list(acct.positions.items()):
        rows = candles.get(coin) or []
        ts = times.get(coin) or []
        if not rows:
            continue
        idx = bisect.bisect_right(ts, max(from_ms, pos.opened_ms))
        while idx < len(rows) and rows[idx].t <= to_ms:
            bar = rows[idx]
            if pos.liq_px is not None:
                hit = (bar.l <= pos.liq_px if pos.szi > 0 else bar.h >= pos.liq_px)
                if hit:
                    marks[coin] = pos.liq_px
                    acct.liquidate(coin, pos.liq_px, bar.t, "bar wick")
                    break
            marks[coin] = bar.c
            idx += 1
    for coin, pos in acct.positions.items():
        marks[coin] = _mark_at(
            candles.get(coin) or [], times.get(coin) or [], to_ms, marks.get(coin, pos.avg_entry)
        )
    while curve_state["next"] <= to_ms:
        t = curve_state["next"]
        sample: dict[str, float] = {}
        for coin, pos in acct.positions.items():
            sample[coin] = _mark_at(
                candles.get(coin) or [], times.get(coin) or [], t,
                marks.get(coin, pos.avg_entry),
            )
        curve.append((int(t // 1000), round(acct.equity(sample), 6)))
        curve_state["next"] += CURVE_STEP_MS


def simulate(raw_fills: Iterable[dict[str, Any]],
             candles_by_coin: dict[str, list[dict[str, Any]]],
             *,
             leader_equity: float,
             leader_leverage: dict[str, float],
             coin_meta: dict[str, dict[str, Any]],
             cfg: Config,
             sim_equity: float,
             window_start_ms: int,
             window_end_ms: int,
             poll_ms: int,
             fee_bps: float | None = None,
             slippage_bps: float | None = None) -> SimResult:
    """Replay one candidate.  Pure: no network, no clock, no persistence."""
    poll_ms = max(1_000, int(poll_ms))
    fee_bps = cfg.taker_fee_bps if fee_bps is None else float(fee_bps)
    slippage_bps = cfg.slippage_bps if slippage_bps is None else float(slippage_bps)
    interval_ms = INTERVAL_MS.get(cfg.scout_candle_interval, 60_000)

    by_coin, fills_in_window, dropped = build_events(raw_fills, poll_ms)
    candles = {coin: _to_candles(rows) for coin, rows in candles_by_coin.items()}
    times = {coin: [c.t for c in rows] for coin, rows in candles.items()}
    max_lev = {
        coin: int((meta or {}).get("max_leverage") or 20)
        for coin, meta in coin_meta.items()
    }
    # Unknown coins are allowed through to plan_trade (the live engine skips
    # them with "unknown_coin"), but liquidation still needs *some* cap.
    for coin in by_coin:
        max_lev.setdefault(coin, 20)

    acct = SimAccount(sim_equity, fee_bps)
    marks: dict[str, float] = {}
    curve: list[tuple[int, float]] = [(int(window_start_ms // 1000), round(sim_equity, 6))]
    curve_state = {"next": ((window_start_ms // CURVE_STEP_MS) + 1) * CURVE_STEP_MS}
    last_trade_ts: dict[str, float] = {}
    signal_skips: dict[str, int] = {}
    flags: list[str] = []
    last_fill_ts: int | None = None

    timeline = merged_timeline(by_coin)
    if not timeline:
        flags.append("no_fills")
        return SimResult(
            equity=sim_equity, return_pct=0.0, max_drawdown_pct=0.0,
            liquidations=0, copies=0, fills=0, fees=0.0, open_at_end=0,
            skipped={}, signal_skips={}, flags=flags, curve=curve, trades=[],
            coins=[], fills_in_window=fills_in_window, dropped_fills=dropped,
            leader_equity=leader_equity, sim_equity=sim_equity,
            last_fill_ts=None,
            _days=max(1.0, (window_end_ms - window_start_ms) / 86_400_000),
        )

    # Every coin's ledger starts from the position it held when our window
    # began: pre-existing size is baseline, never copied; only changes after
    # that point are.  This is the same baseline semantics as the live engine.
    ledger: dict[str, dict[str, Any]] = {}
    for coin, events in by_coin.items():
        first = events[0]
        ledger[coin] = new_ledger_entry(
            first.start_position,
            prebaseline=abs(first.start_position) > FLAT_EPS,
        )
        marks.setdefault(coin, _mark_at(
            candles.get(coin) or [], times.get(coin) or [],
            window_start_ms, first.px,
        ))

    # Group events into observation buckets.  Within a bucket the live engine
    # updates all ledgers first, then executes every desired coin in one pass.
    grouped: dict[int, list[PositionEvent]] = {}
    for event in timeline:
        grouped.setdefault(event.bucket_ms, []).append(event)

    last_ms = window_start_ms
    for bucket in sorted(grouped):
        events = grouped[bucket]
        t = min((bucket // poll_ms + 1) * poll_ms, window_end_ms)
        if t <= last_ms:
            t = min(last_ms + 1, window_end_ms)
        _advance(acct, candles, times, marks, last_ms, t, curve, curve_state)

        for event in events:
            if last_fill_ts is None or event.time_ms > last_fill_ts:
                last_fill_ts = event.time_ms
            entry = ledger.get(event.coin)
            if entry is None:
                continue
            mid = _mark_at(
                candles.get(event.coin) or [], times.get(event.coin) or [],
                t, event.px,
            )
            # No candles for this coin: the event's own price is the only
            # mark available, so keep marks current for execution/equity.
            marks[event.coin] = mid
            scale = scale_for_address(acct.equity(marks), leader_equity, cfg)
            if scale <= 0:
                flags.append("equity_depleted")
                continue
            _, signal_reason = update_ledger(
                entry, event.end_position, mid, scale, leader_equity, cfg,
                t / 1000.0,
            )
            if signal_reason and ("ignored" in signal_reason or signal_reason == "blocked"):
                signal_skips[signal_reason] = signal_skips.get(signal_reason, 0) + 1
        _execute_desired(
            acct, ledger, marks, candles, times, coin_meta, leader_leverage,
            max_lev, cfg, t, last_trade_ts, interval_ms, slippage_bps,
        )
        acct.mark(marks)
        last_ms = t

    _advance(acct, candles, times, marks, last_ms, window_end_ms, curve, curve_state)
    acct.mark(marks)
    if not curve or curve[-1][0] != int(window_end_ms // 1000):
        curve.append((int(window_end_ms // 1000), round(acct.equity(marks), 6)))

    final = acct.equity(marks)
    ret = (final / sim_equity - 1.0) * 100.0 if sim_equity > 0 else 0.0
    if acct.liquidations > 0:
        flags.append("liquidated")
    if not candles or all(not rows for rows in candles.values()):
        flags.append("no_candles")
    if dropped:
        flags.append("dropped_fills")
    if last_fill_ts is not None and window_end_ms - last_fill_ts > 7 * 86_400_000:
        flags.append("inactive")

    return SimResult(
        equity=final,
        return_pct=ret,
        max_drawdown_pct=acct.trough_pct,
        liquidations=acct.liquidations,
        copies=acct.copies,
        fills=acct.fills,
        fees=acct.fees,
        open_at_end=acct.open_count(),
        skipped=dict(acct.skipped),
        signal_skips=dict(signal_skips),
        flags=flags,
        curve=curve,
        trades=acct.trades,
        coins=sorted(by_coin),
        fills_in_window=fills_in_window,
        dropped_fills=dropped,
        leader_equity=leader_equity,
        sim_equity=sim_equity,
        last_fill_ts=last_fill_ts,
        _days=max(1.0, (window_end_ms - window_start_ms) / 86_400_000),
    )


def score(metrics: dict[str, Any]) -> tuple[float, list[str]]:
    """Risk-adjusted rank, modeled on copycat's ``score_candidate``.

    Return / max(5%, |drawdown|), minus 10 per simulated liquidation.  A
    wallet with fewer than five copied opens is banded below every wallet
    with a real sample, so a two-trade lucky streak cannot top the board.
    """
    ret = float(metrics.get("return_pct") or 0.0)
    dd = abs(float(metrics.get("max_drawdown_pct") or 0.0))
    liqs = int(metrics.get("liquidations") or 0)
    copies = int(metrics.get("copies") or 0)
    flags = list(metrics.get("flags") or [])
    if liqs > 0 and "liquidated" not in flags:
        flags.append("liquidated")
    raw = ret / max(5.0, dd) - 10.0 * liqs
    raw = max(-100.0, min(100.0, raw))
    if copies < 5:
        if "too_few_trades" not in flags:
            flags.append("too_few_trades")
        return -200.0 + raw / 100.0, flags
    return raw, flags
