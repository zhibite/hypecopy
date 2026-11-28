"""Copy-ledger and trade-planning logic.

The bot never copies a target's *existing* book. For each (address, coin) it
keeps a ledger entry whose ``our_szi`` is the part of the target's position
that was built after the bot started. New positions, adds, proportional
reductions, closes and flips are translated into ledger deltas here; risk
caps and execution are handled by the engine.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from config import Config


def _sig_new(cur_notional: float, book_equity: float, cfg: Config) -> bool:
    if cur_notional < cfg.min_target_notional_usd:
        return False
    return book_equity > 0 and cur_notional / book_equity >= cfg.min_signal_pct_of_target_equity


def _sig_add(delta_notional: float, book_equity: float, cfg: Config) -> bool:
    if delta_notional < cfg.min_add_notional_usd:
        return False
    return book_equity > 0 and delta_notional / book_equity >= cfg.min_add_pct_of_target_equity


def new_ledger_entry(prev_szi: float, prebaseline: bool) -> dict[str, Any]:
    return {
        "our_szi": 0.0,
        "prev_szi": float(prev_szi),
        "active": False,
        "blocked": False,
        "prebaseline": bool(prebaseline),
        "last_signal_ts": 0,
    }


def update_ledger(
    entry: dict[str, Any],
    target_szi: float,
    mid: float,
    scale: float,
    book_equity: float,
    cfg: Config,
    now: float,
) -> tuple[float, str | None]:
    """Apply one target position change to a ledger entry.

    Returns ``(copy_delta, reason)``. ``copy_delta`` is the signed coin size the
    ledger wants to add to our position for this address. Reasons beginning
    with ``*_ignored`` mean the change was deliberately not copied.
    """
    prev = float(entry.get("prev_szi", 0.0))
    cur = float(target_szi)

    if entry.get("blocked"):
        entry["prev_szi"] = cur
        if cur == 0:
            entry["blocked"] = False
            entry["active"] = False
            entry["prebaseline"] = False
            entry["our_szi"] = 0.0
            return 0.0, "unblock"
        return 0.0, "blocked"

    dT = cur - prev
    if dT == 0 and entry.get("prev_szi") == cur:
        return 0.0, None

    our = float(entry.get("our_szi", 0.0))
    active = bool(entry.get("active", False))
    prebaseline = bool(entry.get("prebaseline", False))
    cur_ntl = abs(cur) * mid
    delta_ntl = abs(dT) * mid
    sig_new = _sig_new(cur_ntl, book_equity, cfg)
    sig_add = _sig_add(delta_ntl, book_equity, cfg)

    delta = 0.0
    reason: str | None = None

    if prev == 0.0 and cur != 0.0:
        # Brand-new position after the baseline: copy the whole thing if it
        # clears the significance floor.
        if sig_new:
            delta = scale * cur
            active = True
            reason = "open"
        else:
            reason = "open_ignored_small"
        prebaseline = False
    elif prev != 0.0 and cur == 0.0:
        # Target closed. If we copied part of it, close that part.
        if active and our != 0.0:
            delta = -our
            reason = "close"
        else:
            reason = "close_ignored_prebaseline"
        active = False
        prebaseline = False
    elif (prev > 0) == (cur > 0):
        if abs(cur) > abs(prev):
            if active:
                if sig_add:
                    delta = scale * dT
                    reason = "add"
                else:
                    reason = "add_ignored_small"
            elif prebaseline:
                # Position existed before we started. Copy only the new add,
                # never the pre-existing base.
                if sig_add:
                    delta = scale * dT
                    active = True
                    reason = "add_from_baseline"
                else:
                    reason = "add_ignored_small"
            else:
                # A new position that was below the floor; it has now grown.
                if sig_new:
                    delta = scale * cur
                    active = True
                    reason = "activate"
                else:
                    reason = "activate_ignored_small"
        else:
            if active and our != 0.0:
                # Reduce our copied part by the same percentage.
                delta = our * dT / prev
                reason = "reduce"
            else:
                reason = "reduce_ignored_prebaseline"
    else:
        # Flip through zero: close our copy, then treat the new side as new.
        if active and our != 0.0:
            delta = -our
            reason = "flip_close"
        active = False
        prebaseline = False
        if sig_new:
            delta += scale * cur
            active = True
            reason = "flip" if delta != 0 else "flip_open"
        else:
            reason = reason or "flip_ignored_small"

    entry["our_szi"] = our + delta
    entry["active"] = active
    entry["prebaseline"] = prebaseline
    entry["prev_szi"] = cur
    entry["blocked"] = False
    if delta != 0.0:
        entry["last_signal_ts"] = now
    return delta, reason


@dataclass
class TradePlan:
    coin: str
    delta: float
    desired_szi: float
    actual_szi: float
    mid: float
    notional: float
    increase: bool
    clipped: str | None = None


def plan_trade(
    coin: str,
    desired_szi: float,
    actual_szi: float,
    mid: float,
    equity: float,
    gross_notional: float,
    open_positions: int,
    cfg: Config,
    now: float,
    last_trade_ts: float,
) -> tuple[TradePlan | None, str | None]:
    """Apply position/risk caps to a desired coin position.

    Returns ``(plan, skip_reason)``. A plan's ``delta`` is already capped but
    not yet rounded to the exchange size grid.
    """
    if mid <= 0:
        return None, "no_mid"
    delta = desired_szi - actual_szi
    if abs(delta) < 1e-12:
        return None, None

    actual_ntl = abs(actual_szi) * mid
    closing = desired_szi == 0.0 and actual_szi != 0.0
    flip = (
        desired_szi != 0.0
        and actual_szi != 0.0
        and (desired_szi > 0) != (actual_szi > 0)
    )
    if flip:
        increase = True
    elif actual_szi == 0.0:
        increase = desired_szi != 0.0
    else:
        increase = abs(desired_szi) > abs(actual_szi) and (
            (desired_szi > 0) == (actual_szi > 0)
        )

    if not closing and abs(delta) * mid < cfg.min_trade_usd:
        return None, "below_min_trade"
    if increase and now - last_trade_ts < cfg.cooldown_sec:
        return None, "cooldown"
    if actual_szi == 0.0 and desired_szi != 0.0 and open_positions >= cfg.max_positions:
        return None, "max_positions"

    clipped: str | None = None
    max_coin_ntl = max(0.0, equity * cfg.max_coin_pct)
    if abs(desired_szi) * mid > max_coin_ntl:
        capped = math.copysign(max_coin_ntl / mid, desired_szi) if desired_szi else 0.0
        desired_szi = capped
        delta = desired_szi - actual_szi
        clipped = "coin_cap"

    if increase:
        max_gross = max(0.0, equity * cfg.max_gross_pct)
        projected = gross_notional - actual_ntl + abs(desired_szi) * mid
        if projected > max_gross:
            allowed = max(0.0, max_gross - (gross_notional - actual_ntl))
            sign = desired_szi if desired_szi != 0 else actual_szi
            desired_szi = math.copysign(allowed / mid, sign) if sign else 0.0
            delta = desired_szi - actual_szi
            clipped = "gross_cap"

    if abs(delta) < 1e-12:
        return None, clipped or None
    if not closing and abs(delta) * mid < cfg.min_trade_usd:
        return None, "below_min_trade_after_cap"
    return (
        TradePlan(
            coin=coin,
            delta=delta,
            desired_szi=desired_szi,
            actual_szi=actual_szi,
            mid=mid,
            notional=abs(delta) * mid,
            increase=increase,
            clipped=clipped,
        ),
        None,
    )


def desired_by_coin(
    books: dict[str, Any], active_masters: list[str]
) -> dict[str, float]:
    out: dict[str, float] = {}
    for master in active_masters:
        book = books.get(master)
        if not book:
            continue
        for coins in book.get("ledger", {}).values():
            for coin, entry in coins.items():
                value = float(entry.get("our_szi", 0.0))
                if value:
                    out[coin] = out.get(coin, 0.0) + value
    return out


def scale_for_address(
    our_equity: float, book_equity: float, cfg: Config
) -> float:
    if our_equity <= 0 or book_equity <= 0:
        return 0.0
    return cfg.allocation_per_address * our_equity / book_equity
