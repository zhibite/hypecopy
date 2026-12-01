"""Hyperliquid WebSocket stream for live target account state.

The engine prefers pushed state over REST polling:

  * ``allDexsClearinghouseState`` — positions + account value for every perp
    dex of one user (main dex is the ``""`` entry)
  * ``spotState`` — spot balances for one user
  * ``allMids`` — global mid prices

Hyperliquid documents at most 10 unique users per IP across user-scoped WS
subscriptions (the server currently tolerates 15), so the engine points the
stream only at its most important accounts and leaves the rest on REST
polling.  Each tracked account needs two subscriptions plus one global
``allMids`` subscription; new subscriptions are capped at 30 per minute, so
they are staggered.  Until an account's snapshot arrives the engine falls
back to REST (see ``Engine.poll_targets``).  On disconnect the cached
snapshot is dropped so pre-disconnect data is never treated as current.
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable, Iterable

from api import main_positions

WS_URL_DEFAULT = "wss://api.hyperliquid.xyz/ws"
SUBSCRIBE_INTERVAL_S = 2.2  # under Hyperliquid's 30 new subscriptions/min cap
RECV_TIMEOUT_S = 0.5
MAX_BACKOFF_S = 30.0


def parse_all_dexs(
    data: dict[str, Any],
) -> tuple[dict[str, dict[str, float]], dict[str, float]]:
    """Parse an ``allDexsClearinghouseState`` payload.

    Returns ``(main_dex_positions, account_value_by_dex)``.  Payloads are full
    snapshots (all dexes, all positions), so callers can replace their cache.
    """
    positions: dict[str, dict[str, float]] = {}
    perp_by_dex: dict[str, float] = {}
    for dex, inner in data.get("clearinghouseStates") or []:
        dex = str(dex)
        try:
            perp_by_dex[dex] = float(inner["marginSummary"]["accountValue"])
        except (KeyError, TypeError, ValueError):
            perp_by_dex[dex] = 0.0
        if dex == "":
            positions = main_positions(inner)
    return positions, perp_by_dex


def parse_spot(data: dict[str, Any]) -> list[dict[str, Any]]:
    return list((data.get("spotState") or {}).get("balances") or [])


def parse_mids(data: dict[str, Any]) -> dict[str, float]:
    out: dict[str, float] = {}
    for key, value in (data.get("mids") or {}).items():
        try:
            out[key] = float(value)
        except (TypeError, ValueError):
            continue
    return out


def _subscription(channel: str, addr: str) -> dict[str, str]:
    sub = {"type": channel}
    if channel != "allMids":
        sub["user"] = addr
    return sub


class HyperliquidStream:
    def __init__(
        self,
        url: str = WS_URL_DEFAULT,
        on_log: Callable[..., None] | None = None,
    ):
        self.url = url
        self._on_log = on_log or (lambda *args, **kwargs: None)
        self._lock = threading.Lock()
        self._accounts: set[str] = set()
        self._positions: dict[str, dict[str, dict[str, float]]] = {}
        self._perp_by_dex: dict[str, dict[str, float]] = {}
        self._spot: dict[str, list[dict[str, Any]]] = {}
        self._mids: dict[str, float] = {}
        self._mids_ts = 0.0
        self._connected = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="hl-ws", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=5.0)
        self._thread = None

    # -- account set (dynamic: watchlist + discovered subaccounts) ---------
    def set_accounts(self, addrs: Iterable[str]) -> None:
        desired = {str(addr).lower() for addr in addrs if addr}
        with self._lock:
            removed = self._accounts - desired
            self._accounts = desired
            for addr in removed:
                self._positions.pop(addr, None)
                self._perp_by_dex.pop(addr, None)
                self._spot.pop(addr, None)

    # -- snapshots used by the engine --------------------------------------
    def connected(self) -> bool:
        with self._lock:
            return self._connected

    def positions(self, addr: str) -> dict[str, dict[str, float]] | None:
        with self._lock:
            data = self._positions.get(addr)
            return dict(data) if data is not None else None

    def perp_by_dex(self, addr: str) -> dict[str, float] | None:
        with self._lock:
            data = self._perp_by_dex.get(addr)
            return dict(data) if data is not None else None

    def spot_balances(self, addr: str) -> list[dict[str, Any]] | None:
        with self._lock:
            data = self._spot.get(addr)
            return list(data) if data is not None else None

    def mids(self) -> tuple[dict[str, float], float]:
        with self._lock:
            return dict(self._mids), self._mids_ts

    # -- connection --------------------------------------------------------
    def _run(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            try:
                from websockets.sync.client import connect

                with connect(
                    self.url,
                    proxy=None,
                    open_timeout=15,
                    ping_interval=20,
                    ping_timeout=20,
                    close_timeout=5,
                ) as ws:
                    self._set_connected(True)
                    backoff = 1.0
                    self._loop(ws)
            except Exception as exc:  # noqa: BLE001
                if not self._stop.is_set():
                    self._on_log("ws_error", error=repr(exc))
            finally:
                self._set_connected(False)
            if self._stop.wait(backoff):
                return
            backoff = min(backoff * 2.0, MAX_BACKOFF_S)

    def _set_connected(self, value: bool) -> None:
        with self._lock:
            changed = self._connected != value
            self._connected = value
            accounts = len(self._accounts)
            if not value:
                # Never let pre-disconnect snapshots look current.
                self._positions.clear()
                self._perp_by_dex.clear()
                self._spot.clear()
                self._mids = {}
                self._mids_ts = 0.0
        if changed:
            if value:
                self._on_log("ws_connected", accounts=accounts)
            else:
                self._on_log("ws_disconnected")

    def _loop(self, ws: Any) -> None:
        subscribed: set[tuple[str, str]] = set()
        next_subscribe = 0.0
        while not self._stop.is_set():
            now = time.monotonic()
            with self._lock:
                accounts = set(self._accounts)
            wanted = {("allDexsClearinghouseState", addr) for addr in accounts}
            wanted |= {("spotState", addr) for addr in accounts}
            wanted.add(("allMids", ""))

            for channel, addr in list(subscribed - wanted):
                ws.send(
                    json.dumps(
                        {
                            "method": "unsubscribe",
                            "subscription": _subscription(channel, addr),
                        }
                    )
                )
                subscribed.discard((channel, addr))

            if now >= next_subscribe:
                missing = wanted - subscribed
                if missing:
                    # allMids first so prices are available immediately, then
                    # both channels per account so each account becomes usable
                    # for equity/positions as early as possible.
                    channel, addr = min(
                        missing,
                        key=lambda item: (item[0] != "allMids", item[1], item[0]),
                    )
                    ws.send(
                        json.dumps(
                            {
                                "method": "subscribe",
                                "subscription": _subscription(channel, addr),
                            }
                        )
                    )
                    subscribed.add((channel, addr))
                    next_subscribe = now + SUBSCRIBE_INTERVAL_S

            try:
                raw = ws.recv(timeout=RECV_TIMEOUT_S)
            except TimeoutError:
                continue
            self._handle(raw)

    def _handle(self, raw: str | bytes) -> None:
        try:
            message = json.loads(raw)
        except (TypeError, ValueError):
            return
        channel = message.get("channel")
        data = message.get("data") or {}
        now = time.time()
        if channel == "allDexsClearinghouseState":
            addr = str(data.get("user") or "").lower()
            if not addr:
                return
            positions, perp_by_dex = parse_all_dexs(data)
            with self._lock:
                first = addr not in self._positions
                self._positions[addr] = positions
                self._perp_by_dex[addr] = perp_by_dex
            if first:
                self._on_log("ws_snapshot", user=addr,
                             channel="allDexsClearinghouseState")
        elif channel == "spotState":
            addr = str(data.get("user") or "").lower()
            if not addr:
                return
            balances = parse_spot(data)
            with self._lock:
                first = addr not in self._spot
                self._spot[addr] = balances
            if first:
                self._on_log("ws_snapshot", user=addr, channel="spotState")
        elif channel == "allMids":
            mids = parse_mids(data)
            with self._lock:
                self._mids = mids
                self._mids_ts = now
        elif channel == "error":
            self._on_log("ws_error", error=str(data)[:300])
