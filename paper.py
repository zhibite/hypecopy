"""In-memory paper broker for Hyperliquid perps.

Accounting model: USDC collateral plus signed perp positions. Opening a
position does not move cash; fees are deducted immediately and realized PnL
is credited on reductions. Equity = cash + unrealized PnL.
"""

from __future__ import annotations

from typing import Any


class PaperBroker:
    def __init__(self, paper: dict[str, Any]):
        self.p = paper
        self.p.setdefault("positions", {})
        self.p.setdefault("cash", float(self.p.get("start_equity", 0.0)))
        self.p.setdefault("realized_pnl", 0.0)
        self.p.setdefault("fees_paid", 0.0)

    @classmethod
    def create(cls, start_equity: float) -> "PaperBroker":
        return cls(
            {
                "start_equity": float(start_equity),
                "cash": float(start_equity),
                "realized_pnl": 0.0,
                "fees_paid": 0.0,
                "positions": {},
            }
        )

    @property
    def cash(self) -> float:
        return float(self.p["cash"])

    @property
    def positions(self) -> dict[str, dict[str, float]]:
        return self.p["positions"]

    def position(self, coin: str) -> dict[str, float]:
        return self.p["positions"].get(coin, {"szi": 0.0, "avg_entry": 0.0})

    def fill(
        self,
        coin: str,
        delta_szi: float,
        mid: float,
        slippage_bps: float,
        fee_bps: float,
    ) -> dict[str, Any]:
        """Execute a paper fill at mid +/- slippage. Returns a fill record."""
        if delta_szi == 0 or mid <= 0:
            raise ValueError("delta and mid must be non-zero")
        slip = mid * slippage_bps / 10_000.0
        fill_px = mid + slip if delta_szi > 0 else mid - slip
        notional = abs(delta_szi) * fill_px
        fee = notional * fee_bps / 10_000.0
        realized = self._realized_on_fill(coin, delta_szi, fill_px)

        pos = self.p["positions"].setdefault(coin, {"szi": 0.0, "avg_entry": 0.0})
        old_szi = float(pos["szi"])
        old_entry = float(pos["avg_entry"])
        new_szi = old_szi + delta_szi

        if new_szi == 0:
            new_entry = 0.0
        elif old_szi == 0:
            new_entry = fill_px
        elif (old_szi > 0) == (new_szi > 0):
            # Same direction: only adding changes the average entry.
            new_entry = (
                (old_szi * old_entry + delta_szi * fill_px) / new_szi
                if abs(new_szi) > abs(old_szi)
                else old_entry
            )
        else:
            # Flipped through zero: the remainder is a fresh position.
            new_entry = fill_px

        pos["szi"] = new_szi
        pos["avg_entry"] = new_entry
        if new_szi == 0:
            self.p["positions"].pop(coin, None)

        self.p["cash"] = self.cash + realized - fee
        self.p["realized_pnl"] = float(self.p.get("realized_pnl", 0.0)) + realized
        self.p["fees_paid"] = float(self.p.get("fees_paid", 0.0)) + fee

        return {
            "coin": coin,
            "delta": delta_szi,
            "mid": mid,
            "fill_px": fill_px,
            "notional": notional,
            "fee": fee,
            "realized": realized,
            "szi_before": old_szi,
            "szi_after": new_szi,
            "avg_entry_after": new_entry,
            "cash_after": self.cash,
        }

    def _realized_on_fill(self, coin: str, delta_szi: float, fill_px: float) -> float:
        pos = self.p["positions"].get(coin)
        if not pos:
            return 0.0
        qty = float(pos["szi"])
        entry = float(pos["avg_entry"])
        if qty == 0 or (qty > 0) == (delta_szi > 0):
            return 0.0
        # Traded against the position: realize min(|trade|, |position|).
        closed_signed = qty if abs(delta_szi) >= abs(qty) else -delta_szi
        return (fill_px - entry) * closed_signed

    def unrealized(self, marks: dict[str, float]) -> float:
        total = 0.0
        for coin, pos in self.p["positions"].items():
            szi = float(pos["szi"])
            if szi == 0:
                continue
            mark = marks.get(coin) or float(pos["avg_entry"])
            total += (mark - float(pos["avg_entry"])) * szi
        return total

    def equity(self, marks: dict[str, float]) -> float:
        return self.cash + self.unrealized(marks)

    def gross_notional(self, marks: dict[str, float]) -> float:
        return sum(
            abs(float(pos["szi"])) * (marks.get(coin) or float(pos["avg_entry"]))
            for coin, pos in self.p["positions"].items()
            if float(pos["szi"]) != 0
        )

    def net_notional(self, marks: dict[str, float]) -> float:
        return sum(
            float(pos["szi"]) * (marks.get(coin) or float(pos["avg_entry"]))
            for coin, pos in self.p["positions"].items()
        )

    def open_count(self) -> int:
        return sum(1 for pos in self.p["positions"].values() if float(pos["szi"]) != 0)

    def snapshot(self, marks: dict[str, float]) -> list[dict[str, float | str]]:
        rows = []
        for coin, pos in sorted(
            self.p["positions"].items(),
            key=lambda kv: -abs(float(kv[1]["szi"])) * (marks.get(kv[0]) or 1.0),
        ):
            szi = float(pos["szi"])
            entry = float(pos["avg_entry"])
            mark = marks.get(coin) or entry
            rows.append(
                {
                    "coin": coin,
                    "szi": szi,
                    "avg_entry": entry,
                    "mark": mark,
                    "notional": abs(szi) * mark,
                    "upnl": (mark - entry) * szi,
                }
            )
        return rows
