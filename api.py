"""Minimal stdlib client for the Hyperliquid info API.

Paper mode never signs anything, so no SDK or API key is required.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from typing import Any


class InfoClient:
    def __init__(
        self,
        url: str,
        timeout: float = 30.0,
        retries: int = 4,
        min_interval: float = 0.05,
    ):
        self.url = url
        self.timeout = timeout
        self.retries = retries
        # Ignore any proxy configured on the host; Hyperliquid is direct.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        # Spread request bursts (e.g. the per-account equity fan-out) instead
        # of firing them all at once and tripping the API rate limiter.
        self._min_interval = min_interval
        self._throttle_lock = threading.Lock()
        self._next_request_at = 0.0

    def _wait_turn(self) -> None:
        with self._throttle_lock:
            now = time.monotonic()
            wait = max(0.0, self._next_request_at - now)
            self._next_request_at = max(now, self._next_request_at) + self._min_interval
        if wait > 0:
            time.sleep(wait)

    def post(self, body: dict[str, Any]) -> Any:
        data = json.dumps(body).encode()
        last: Exception | None = None
        for attempt in range(self.retries):
            self._wait_turn()
            req = urllib.request.Request(
                self.url, data=data, headers={"Content-Type": "application/json"}
            )
            try:
                with self._opener.open(req, timeout=self.timeout) as resp:
                    return json.loads(resp.read())
            except urllib.error.HTTPError as exc:
                last = exc
                if exc.code == 429:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                if 400 <= exc.code < 500:
                    raise
                time.sleep(1.0 * (attempt + 1))
            except Exception as exc:  # network / timeout / JSON
                last = exc
                time.sleep(1.0 * (attempt + 1))
        assert last is not None
        raise last

    # -- market data -----------------------------------------------------
    def all_mids(self) -> dict[str, float]:
        raw = self.post({"type": "allMids"})
        out: dict[str, float] = {}
        for key, value in raw.items():
            try:
                out[key] = float(value)
            except (TypeError, ValueError):
                continue
        return out

    def meta_and_asset_ctxs(self) -> dict[str, dict[str, Any]]:
        meta, ctxs = self.post({"type": "metaAndAssetCtxs"})
        out: dict[str, dict[str, Any]] = {}
        for universe, ctx in zip(meta.get("universe", []), ctxs):
            if universe.get("isDelisted"):
                continue
            name = universe["name"]
            try:
                day_vol = float(ctx.get("dayNtlVlm") or 0.0)
            except (TypeError, ValueError):
                day_vol = 0.0
            try:
                mark = float(ctx.get("markPx") or 0.0)
            except (TypeError, ValueError):
                mark = 0.0
            out[name] = {
                "sz_decimals": int(universe.get("szDecimals") or 0),
                "max_leverage": universe.get("maxLeverage"),
                "day_ntl_vlm": day_vol,
                "mark_px": mark,
            }
        return out

    def spot_meta(self) -> dict[str, Any]:
        return self.post({"type": "spotMeta"})

    def perp_dexs(self) -> list[str]:
        raw = self.post({"type": "perpDexs"}) or []
        return [d.get("name") if d else "" for d in raw]

    # -- account data ----------------------------------------------------
    def sub_accounts(self, user: str) -> list[dict[str, Any]]:
        raw = self.post({"type": "subAccounts", "user": user}) or []
        return raw

    def clearinghouse_state(self, user: str, dex: str = "") -> dict[str, Any]:
        return self.post({"type": "clearinghouseState", "user": user, "dex": dex})

    def spot_state(self, user: str) -> dict[str, Any]:
        return self.post({"type": "spotClearinghouseState", "user": user})

    def user_fills_by_time(self, user: str, start_ms: int,
                           end_ms: int | None = None) -> list[dict[str, Any]]:
        body: dict[str, Any] = {
            "type": "userFillsByTime", "user": user, "startTime": int(start_ms),
        }
        if end_ms is not None:
            body["endTime"] = int(end_ms)
        return self.post(body) or []

    def candle_snapshot(self, coin: str, interval: str,
                        start_ms: int, end_ms: int) -> list[dict[str, Any]]:
        """Historical bars from HL's candleSnapshot endpoint.

        Each row is ``{t, T, o, h, l, c, v, n}``; ``t`` is the bar open in
        milliseconds.  The endpoint returns at most 5000 bars per request.
        """
        return self.post({
            "type": "candleSnapshot",
            "req": {
                "coin": coin,
                "interval": interval,
                "startTime": int(start_ms),
                "endTime": int(end_ms),
            },
        }) or []


def build_spot_price_map(
    mids: dict[str, float], spot_meta: dict[str, Any]
) -> dict[str, float]:
    """Map spot token symbol -> USD price using spot pair mids."""
    token_name = {t["index"]: t["name"] for t in spot_meta.get("tokens", [])}
    px: dict[str, float] = {}
    for universe in spot_meta.get("universe", []):
        base_idx, quote_idx = universe["tokens"]
        base = token_name.get(base_idx, "")
        quote = token_name.get(quote_idx, "")
        key = f"@{universe['index']}"
        mid = mids.get(key)
        if mid is None:
            mid = mids.get(universe.get("name", ""))
        if mid is None or mid <= 0:
            continue
        if quote == "USDC":
            px[base] = mid
        elif base == "USDC":
            px[quote] = 1.0 / mid
    px["USDC"] = 1.0
    for symbol in ("HYPE", "UBTC", "UETH", "USDT0"):
        if symbol in mids:
            px.setdefault(symbol, mids[symbol])
    return px


def spot_value(
    spot_state: dict[str, Any], px_map: dict[str, float]
) -> tuple[float, dict[str, float], list[str]]:
    """Return (total USD, per-coin USD, unpriced coin symbols)."""
    total = 0.0
    detail: dict[str, float] = {}
    missing: list[str] = []
    for balance in spot_state.get("balances", []):
        try:
            amount = float(balance["total"])
        except (KeyError, TypeError, ValueError):
            continue
        if amount == 0:
            continue
        coin = balance.get("coin", "")
        price = px_map.get(coin)
        if price is None:
            missing.append(coin)
            continue
        usd = amount * price
        total += usd
        detail[coin] = detail.get(coin, 0.0) + usd
    return total, detail, missing


def main_positions(state: dict[str, Any]) -> dict[str, dict[str, float]]:
    """Positions on the main perp DEX, keyed by coin (HIP-3 coins skipped)."""
    out: dict[str, dict[str, float]] = {}
    for entry in state.get("assetPositions", []):
        pos = entry["position"]
        coin = pos["coin"]
        if ":" in coin:
            continue
        try:
            szi = float(pos["szi"])
        except (KeyError, TypeError, ValueError):
            continue
        out[coin] = {
            "szi": szi,
            "entry": float(pos.get("entryPx") or 0.0),
            "notional": abs(float(pos.get("positionValue") or 0.0)),
            "upnl": float(pos.get("unrealizedPnl") or 0.0),
        }
    return out
