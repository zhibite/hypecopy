"""Paper copy-trading engine.

Loop:
  refresh mids/meta -> refresh target-book equity -> poll target main-DEX
  positions -> update copy ledgers -> apply risk caps -> paper fills ->
  persist snapshot + events.

Only main-DEX crypto perps are copied in v1; HIP-3 tokenized stocks are used
for the target's equity denominator but never traded.
"""

from __future__ import annotations

import json
import math
import signal
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from api import (
    InfoClient,
    build_spot_price_map,
    main_positions,
    spot_value,
)
from config import Config
from paper import PaperBroker
from store import Store
from strategy import (
    desired_by_coin,
    new_ledger_entry,
    plan_trade,
    scale_for_address,
    update_ledger,
)


def utc_day(ts: float | None = None) -> str:
    moment = datetime.fromtimestamp(ts if ts is not None else time.time(), timezone.utc)
    return moment.strftime("%Y-%m-%d")


def iso_utc(ts: float | None = None) -> str:
    moment = datetime.fromtimestamp(ts if ts is not None else time.time(), timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def load_watchlist(path: Path, tiers: list[str]) -> list[dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    selected = data.get("tiers", {})
    entries: dict[str, dict[str, Any]] = {}
    for tier in tiers:
        for row in selected.get(tier, []):
            master = str(row.get("master", "")).lower()
            if not master:
                continue
            entry = entries.setdefault(
                master,
                {"master": master, "label": row.get("label", ""), "monitor": set()},
            )
            if row.get("label") and not entry["label"]:
                entry["label"] = row["label"]
            for addr in row.get("monitor") or []:
                entry["monitor"].add(str(addr).lower())
            entry["monitor"].add(master)
    for entry in entries.values():
        entry["monitor"] = sorted(entry["monitor"])
    return list(entries.values())


class Engine:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.api = InfoClient(cfg.api_url)
        self.store = Store(cfg.resolve(cfg.state_path))
        self.log_path = cfg.resolve(cfg.log_path)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)

        self.stream = None
        if cfg.ws_enabled:
            from stream import HyperliquidStream

            self.stream = HyperliquidStream(cfg.ws_url, on_log=self._log)

        state = self.store.load_state()
        if state is None:
            state = self._new_state()
        self.state = state
        self.broker = PaperBroker(self.state["paper"])

        self.watch_entries = load_watchlist(cfg.resolve(cfg.watchlist_path), cfg.tiers)
        self.active_masters = [entry["master"] for entry in self.watch_entries]
        self._sync_watchlist()

        self.meta: dict[str, dict[str, Any]] = {}
        self.meta_ts = 0.0
        self.spot_meta: dict[str, Any] | None = None
        self.spot_meta_ts = 0.0
        self.dex_names: list[str] = [""]
        self.dex_ts = 0.0
        self.mids: dict[str, float] = {}
        self.mids_ts = float(self.state.get("mids_ts", 0))
        self.equity_ts = float(self.state.get("equity_ts", 0))
        self.subaccount_ts = 0.0
        self.marks: dict[str, float] = dict(self.state.get("marks", {}))
        self._equity = 0.0
        self._gross = 0.0
        self._unrealized = 0.0
        self._net = 0.0
        self._cycle_signals: list[dict[str, Any]] = []
        self._execution_skips: list[dict[str, Any]] = []
        self._traded_coins: set[str] = set()
        self._ignored_coins: set[str] = set()
        self._last_status = 0.0
        self._stop = False
        self._startup_done = False
        self._logged_stale_books: set[str] = set()
        self._ws_selected: set[str] = set()

    # ------------------------------------------------------------------ setup
    def _new_state(self) -> dict[str, Any]:
        start = float(self.cfg.starting_equity_usd)
        now = int(time.time())
        return {
            "paper": PaperBroker.create(start).p,
            "risk": {
                "peak_equity": start,
                "day": utc_day(),
                "day_start_equity": start,
                "halted": False,
                "halt_reason": None,
                "halted_at": 0.0,
                "flattened": False,
            },
            "books": {},
            "marks": {},
            "coin_last_trade": {},
            "started_at": now,
            "equity_ts": 0,
            "mids_ts": 0,
        }

    def _sync_watchlist(self) -> None:
        books = self.state["books"]
        for entry in self.watch_entries:
            master = entry["master"]
            book = books.setdefault(
                master,
                {
                    "label": entry["label"],
                    "equity": 0.0,
                    "equity_ts": 0,
                    "active": True,
                    "accounts": {},
                    "ledger": {},
                },
            )
            book["active"] = True
            book["label"] = entry["label"] or book.get("label", "")
            for addr in entry["monitor"]:
                acct = book["accounts"].setdefault(
                    addr,
                    {
                        "label": "master" if addr == master else "sub",
                        "initialized": False,
                        "last_success": 0,
                        "stale": False,
                        "positions": {},
                    },
                )
                book["ledger"].setdefault(addr, {})
                if addr == master:
                    acct["label"] = "master"
        for master, book in books.items():
            book["active"] = master in self.active_masters
            for addr, acct in book["accounts"].items():
                book["ledger"].setdefault(addr, {})

    def _log(self, event: str, **fields: Any) -> None:
        record = {"ts": int(time.time()), "event": event, **fields}
        try:
            with open(self.log_path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        except OSError as exc:
            print(f"log write failed: {exc}", file=sys.stderr, flush=True)

    def _say(self, message: str) -> None:
        print(f"[{iso_utc()}] {message}", flush=True)

    def _fail(self, message: str, exc: Exception | None = None) -> None:
        print(f"[{iso_utc()}] ERROR {message}" + (f": {exc!r}" if exc else ""),
              file=sys.stderr, flush=True)

    # -------------------------------------------------------------- market data
    def refresh_meta(self, force: bool = False) -> None:
        now = time.time()
        if self.meta and not force and now - self.meta_ts < 3600:
            return
        try:
            self.meta = self.api.meta_and_asset_ctxs()
            self.meta_ts = now
        except Exception as exc:  # noqa: BLE001
            self._fail("metaAndAssetCtxs failed", exc)

    def refresh_spot_meta(self, force: bool = False) -> None:
        now = time.time()
        if self.spot_meta is not None and not force and now - self.spot_meta_ts < 3600:
            return
        try:
            self.spot_meta = self.api.spot_meta()
            self.spot_meta_ts = now
        except Exception as exc:  # noqa: BLE001
            self._fail("spotMeta failed", exc)

    def refresh_dex_names(self, force: bool = False) -> None:
        now = time.time()
        if not force and now - self.dex_ts < 3600:
            return
        try:
            self.dex_names = self.api.perp_dexs() or [""]
            self.dex_ts = now
        except Exception as exc:  # noqa: BLE001
            self._fail("perpDexs failed", exc)

    def refresh_mids(self) -> None:
        if self.stream is not None and self.stream.connected():
            mids, mids_ts = self.stream.mids()
            if mids and time.time() - mids_ts <= self.cfg.max_mids_age_sec:
                self.mids = mids
                self.mids_ts = mids_ts
                self.state["mids_ts"] = int(mids_ts)
                return
        try:
            self.mids = self.api.all_mids()
            self.mids_ts = time.time()
            self.state["mids_ts"] = int(self.mids_ts)
        except Exception as exc:  # noqa: BLE001
            self._fail("allMids failed", exc)

    def mids_fresh(self, now: float | None = None) -> bool:
        now = now or time.time()
        return bool(self.mids) and now - self.mids_ts <= self.cfg.max_mids_age_sec

    # ------------------------------------------------------------------ targets
    def sync_subaccounts(self, now: float | None = None) -> None:
        now = now or time.time()
        self.subaccount_ts = now
        if not self.cfg.include_discovered_subaccounts:
            self._sync_stream_accounts()
            return
        tasks = []
        for master in self.active_masters:
            tasks.append(master)
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = {
                pool.submit(self.api.sub_accounts, master): master for master in tasks
            }
            for future in as_completed(futures):
                master = futures[future]
                try:
                    subs = future.result()
                except Exception as exc:  # noqa: BLE001
                    self._fail(f"subAccounts failed for {master}", exc)
                    continue
                book = self.state["books"].get(master)
                if not book:
                    continue
                added = 0
                for sub in subs or []:
                    addr = str(sub.get("subAccountUser", "")).lower()
                    if not addr:
                        continue
                    if addr not in book["accounts"]:
                        book["accounts"][addr] = {
                            "label": f"sub:{sub.get('name', '')}".rstrip(":"),
                            "initialized": False,
                            "last_success": 0,
                            "stale": False,
                            "positions": {},
                        }
                        book["ledger"].setdefault(addr, {})
                        added += 1
                if added:
                    self._log("subaccounts_added", master=master, added=added)
        self._sync_stream_accounts()

    def _account_tasks(self) -> list[tuple[str, str, dict[str, Any], dict[str, Any]]]:
        tasks = []
        for master in self.active_masters:
            book = self.state["books"].get(master)
            if not book:
                continue
            for addr, acct in book["accounts"].items():
                tasks.append((master, addr, acct, book))
        return tasks

    def _sync_stream_accounts(self) -> None:
        """Point the WS stream at the most important accounts.

        Hyperliquid allows at most 10 unique users per IP on WebSocket
        subscriptions, so overflow accounts stay on REST polling.  Prefer
        accounts we currently copy, then recently active ones, then masters.
        """
        if self.stream is None:
            return
        tasks = self._account_tasks()
        activity = self.store.recent_signal_ts_by_addr(int(time.time()) - 86_400)

        def priority(task: tuple[str, str, dict[str, Any], dict[str, Any]]):
            master, addr, acct, book = task
            ledger = book["ledger"].get(addr, {})
            copied = any(
                float(entry.get("our_szi", 0.0)) != 0.0
                for entry in ledger.values()
            )
            notional = sum(
                abs(float(pos.get("notional", 0.0)))
                for pos in (acct.get("positions") or {}).values()
            )
            return (
                1 if copied else 0,
                activity.get(addr, 0),
                notional,
                1 if addr == master else 0,
                addr,
            )

        limit = max(0, int(self.cfg.ws_max_users))
        selected = [addr for _, addr, _, _ in sorted(tasks, key=priority, reverse=True)[:limit]]
        if set(selected) != self._ws_selected:
            self._ws_selected = set(selected)
            self._log(
                "ws_accounts", tracked=len(selected), total=len(tasks),
                rest=len(tasks) - len(selected),
            )
        self.stream.set_accounts(selected)

    def poll_targets(self, now: float | None = None) -> dict[str, dict[str, dict[str, float]]]:
        now = now or time.time()
        tasks = self._account_tasks()
        results: dict[str, dict[str, dict[str, float]]] = {}
        connected = self.stream is not None and self.stream.connected()
        rest_tasks = []
        for master, addr, acct, book in tasks:
            positions = self.stream.positions(addr) if connected else None
            if positions is None:
                rest_tasks.append((master, addr, acct, book))
                continue
            self._accept_positions(master, addr, acct, book, positions, now)
            results[addr] = positions

        if not rest_tasks:
            return results

        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = {
                pool.submit(self.api.clearinghouse_state, addr, self.cfg.dex): (
                    master, addr, acct, book,
                )
                for master, addr, acct, book in rest_tasks
            }
            for future in as_completed(futures):
                master, addr, acct, book = futures[future]
                try:
                    raw = future.result()
                    positions = main_positions(raw)
                except Exception as exc:  # noqa: BLE001
                    self._fail(f"clearinghouseState failed for {addr}", exc)
                    if acct.get("last_success") and now - acct["last_success"] > self.cfg.max_account_stale_sec:
                        if not acct.get("stale"):
                            acct["stale"] = True
                            self._log("account_stale", master=master, addr=addr)
                    continue

                self._accept_positions(master, addr, acct, book, positions, now)
                results[addr] = positions
        return results

    def _accept_positions(
        self,
        master: str,
        addr: str,
        acct: dict[str, Any],
        book: dict[str, Any],
        positions: dict[str, dict[str, float]],
        now: float,
    ) -> None:
        acct["last_success"] = int(now)
        acct["positions"] = positions
        recovered = bool(acct.get("stale"))
        acct["stale"] = False
        if not acct.get("initialized"):
            self._baseline_account(book, addr, acct, positions)
        elif recovered:
            self._rebaseline_account(book, addr, acct, positions)
            self._log("account_rebaselined", master=master, addr=addr)

    def _baseline_account(
        self,
        book: dict[str, Any],
        addr: str,
        acct: dict[str, Any],
        positions: dict[str, dict[str, float]],
    ) -> None:
        ledger: dict[str, dict[str, Any]] = {}
        for coin, pos in positions.items():
            ledger[coin] = new_ledger_entry(pos["szi"], prebaseline=True)
        book["ledger"][addr] = ledger
        acct["initialized"] = True
        self._log("account_baselined", addr=addr, positions=len(ledger))

    def _rebaseline_account(
        self,
        book: dict[str, Any],
        addr: str,
        acct: dict[str, Any],
        positions: dict[str, dict[str, float]],
    ) -> None:
        ledger: dict[str, dict[str, Any]] = {}
        for coin, pos in positions.items():
            ledger[coin] = new_ledger_entry(pos["szi"], prebaseline=True)
        book["ledger"][addr] = ledger
        acct["initialized"] = True

    def startup_reconcile(self, states: dict[str, dict[str, dict[str, float]]]) -> None:
        """After a restart, catch up reductions that happened while offline.

        We deliberately do not copy positions opened while offline: the entry
        prices are unknown and chasing them is exactly the mistake the research
        warns about.
        """
        adjustments = 0
        for master in self.active_masters:
            book = self.state["books"].get(master)
            if not book:
                continue
            for addr, acct in book["accounts"].items():
                positions = states.get(addr)
                if positions is None or not acct.get("initialized"):
                    continue
                ledger = book["ledger"].setdefault(addr, {})
                for coin, entry in list(ledger.items()):
                    cur = float(positions.get(coin, {}).get("szi", 0.0))
                    prev = float(entry.get("prev_szi", 0.0))
                    our = float(entry.get("our_szi", 0.0))
                    if cur == 0.0:
                        if our:
                            entry["our_szi"] = 0.0
                            entry["active"] = False
                            adjustments += 1
                        entry["prev_szi"] = 0.0
                        entry["prebaseline"] = False
                    elif prev == 0.0 or (cur > 0) != (prev > 0):
                        if our:
                            adjustments += 1
                        entry.update(
                            our_szi=0.0, active=False, blocked=False,
                            prebaseline=True, prev_szi=cur,
                        )
                    elif abs(cur) < abs(prev):
                        if our:
                            entry["our_szi"] = our * abs(cur) / abs(prev)
                            entry["active"] = True
                            adjustments += 1
                        entry["prev_szi"] = cur
                        entry["prebaseline"] = False if our else True
                    else:
                        entry["prev_szi"] = cur
                        entry["active"] = our != 0.0
                        entry["prebaseline"] = False if our else entry.get("prebaseline", True)
                for coin, pos in positions.items():
                    if coin not in ledger:
                        ledger[coin] = new_ledger_entry(pos["szi"], prebaseline=True)
        if adjustments:
            self._log("startup_reconcile", adjustments=adjustments)
            self._say(f"startup reconcile: {adjustments} offline reduction(s) applied")

    def _coin_allowed(self, coin: str) -> bool:
        if ":" in coin:
            return False
        upper = coin.upper()
        whitelist = {c.upper() for c in self.cfg.coin_whitelist}
        blacklist = {c.upper() for c in self.cfg.coin_blacklist}
        if whitelist and upper not in whitelist:
            return False
        if upper in blacklist:
            return False
        meta = self.meta.get(coin)
        if not meta:
            return False
        return float(meta.get("day_ntl_vlm", 0.0)) >= self.cfg.min_coin_day_volume_usd

    def process_targets(
        self,
        states: dict[str, dict[str, dict[str, float]]],
        now: float | None = None,
    ) -> None:
        now = now or time.time()
        our_equity = self.broker.equity(self.marks)
        for master in self.active_masters:
            book = self.state["books"].get(master)
            if not book:
                continue
            equity = float(book.get("equity", 0.0))
            equity_ts = float(book.get("equity_ts", 0.0))
            if equity <= 0 or now - equity_ts > self.cfg.max_target_equity_age_sec:
                if master not in self._logged_stale_books:
                    self._logged_stale_books.add(master)
                    self._log("book_equity_stale", master=master,
                              equity=equity, age_s=int(now - equity_ts))
                continue
            self._logged_stale_books.discard(master)
            scale = scale_for_address(our_equity, equity, self.cfg)
            for addr, acct in book["accounts"].items():
                positions = states.get(addr)
                if positions is None or not acct.get("initialized"):
                    continue
                ledger = book["ledger"].setdefault(addr, {})
                coins = set(ledger) | set(positions)
                for coin in coins:
                    cur = float(positions.get(coin, {}).get("szi", 0.0))
                    if not self._coin_allowed(coin):
                        if coin not in self._ignored_coins:
                            self._ignored_coins.add(coin)
                            self._log("coin_ignored", coin=coin)
                        entry = ledger.get(coin)
                        if entry is None:
                            if cur != 0:
                                ledger[coin] = new_ledger_entry(cur, prebaseline=True)
                        else:
                            entry.update(
                                our_szi=0.0, active=False, blocked=False,
                                prebaseline=True, prev_szi=cur,
                            )
                        continue
                    mid = self.mids.get(coin) or float(
                        self.meta.get(coin, {}).get("mark_px", 0.0)
                    )
                    if mid <= 0:
                        continue
                    entry = ledger.get(coin)
                    if entry is None:
                        if cur == 0:
                            continue
                        entry = new_ledger_entry(0.0, prebaseline=False)
                        ledger[coin] = entry
                    prev = float(entry.get("prev_szi", 0.0))
                    if prev == cur:
                        continue
                    delta, reason = update_ledger(
                        entry, cur, mid, scale, equity, self.cfg, now
                    )
                    if reason is not None:
                        self._cycle_signals.append(
                            {
                                "ts": int(now),
                                "master": master,
                                "addr": addr,
                                "coin": coin,
                                "prev_szi": prev,
                                "target_szi": cur,
                                "copy_delta": delta,
                                "reason": reason,
                                "target_notional": abs(cur) * mid,
                                "book_equity": equity,
                                "copied": 0,
                            }
                        )
                        if delta != 0:
                            side = "LONG" if cur > 0 else "SHORT"
                            self._say(
                                f"signal {reason:>22s} {coin:<10s} {side:<5s} "
                                f"target={cur:+.6g} copy_delta={delta:+.6g} "
                                f"book={master[:10]}"
                            )
                        self._log(
                            "signal", master=master, addr=addr, coin=coin,
                            prev_szi=prev, target_szi=cur, copy_delta=delta,
                            reason=reason, target_notional=abs(cur) * mid,
                            book_equity=equity,
                        )
                    if (
                        cur == 0.0
                        and float(entry.get("our_szi", 0.0)) == 0.0
                        and not entry.get("active")
                        and not entry.get("blocked")
                    ):
                        ledger.pop(coin, None)

    # -------------------------------------------------------------------- equity
    def refresh_equities(self, force: bool = False) -> None:
        now = time.time()
        if not force and now - self.equity_ts < self.cfg.equity_refresh_sec:
            return
        if not self.mids:
            self.refresh_mids()
        if self.spot_meta is None:
            self.refresh_spot_meta()
        if not self.dex_names:
            self.refresh_dex_names()
        if not self.mids or self.spot_meta is None:
            self._fail("equity refresh skipped: missing mids/spotMeta")
            return
        px_map = build_spot_price_map(self.mids, self.spot_meta)
        tasks: list[tuple[str, str, dict[str, Any]]] = []
        for master in self.active_masters:
            book = self.state["books"].get(master)
            if not book:
                continue
            for addr in book["accounts"]:
                tasks.append((master, addr, book))

        results: dict[str, dict[str, Any]] = {}
        rest_tasks: list[tuple[str, str]] = []
        for master, addr, _ in tasks:
            cached = self._stream_equity(addr, px_map)
            if cached is None:
                rest_tasks.append((master, addr))
            else:
                results[addr] = cached

        if rest_tasks:
            with ThreadPoolExecutor(max_workers=6) as pool:
                futures = {
                    pool.submit(self._account_equity, addr, px_map): (master, addr)
                    for master, addr in rest_tasks
                }
                for future in as_completed(futures):
                    master, addr = futures[future]
                    try:
                        results[addr] = future.result()
                    except Exception as exc:  # noqa: BLE001
                        self._fail(f"equity failed for {addr}", exc)
                        results[addr] = {"error": repr(exc)}

        by_book: dict[str, list[dict[str, Any]]] = {}
        for master, addr, _ in tasks:
            by_book.setdefault(master, []).append(results[addr])
        for master, parts in by_book.items():
            if any("error" in part for part in parts):
                self._log("book_equity_failed", master=master,
                          errors=[p["error"] for p in parts if "error" in p][:3])
                continue
            total = sum(float(part["total"]) for part in parts)
            book = self.state["books"][master]
            book["equity"] = total
            book["equity_ts"] = int(now)
            book["equity_detail"] = parts
        self.equity_ts = now
        self.state["equity_ts"] = int(now)
        self._log("equity_refreshed", books=len(by_book))

    def _stream_equity(self, addr: str, px_map: dict[str, float]) -> dict[str, Any] | None:
        if self.stream is None or not self.stream.connected():
            return None
        perp_by_dex = self.stream.perp_by_dex(addr)
        balances = self.stream.spot_balances(addr)
        if perp_by_dex is None or balances is None:
            return None
        spot_total, spot_detail, missing = spot_value({"balances": balances}, px_map)
        perp_total = sum(perp_by_dex.values())
        return {
            "addr": addr,
            "spot": spot_total,
            "perp": perp_total,
            "total": spot_total + perp_total,
            "spot_detail": spot_detail,
            "perp_by_dex": {dex or "main": value for dex, value in perp_by_dex.items()},
            "missing_spot": missing,
        }

    def _account_equity(self, addr: str, px_map: dict[str, float]) -> dict[str, Any]:
        spot_total, spot_detail, missing = spot_value(self.api.spot_state(addr), px_map)
        perp_total = 0.0
        perp_by_dex: dict[str, float] = {}
        for dex in self.dex_names:
            state = self.api.clearinghouse_state(addr, dex)
            value = float(state["marginSummary"]["accountValue"])
            perp_total += value
            perp_by_dex[dex or "main"] = value
        return {
            "addr": addr,
            "spot": spot_total,
            "perp": perp_total,
            "total": spot_total + perp_total,
            "spot_detail": spot_detail,
            "perp_by_dex": perp_by_dex,
            "missing_spot": missing,
        }

    # --------------------------------------------------------------------- paper
    def mark_paper(self) -> tuple[float, float, float, float]:
        marks: dict[str, float] = {}
        for coin, pos in self.broker.positions.items():
            mid = self.mids.get(coin)
            if mid is None:
                mid = float(self.meta.get(coin, {}).get("mark_px", 0.0))
            if mid is None or mid <= 0:
                mid = float(self.marks.get(coin) or pos["avg_entry"])
            marks[coin] = mid
        self.marks = marks
        self.state["marks"] = marks
        self._equity = self.broker.equity(marks)
        self._unrealized = self.broker.unrealized(marks)
        self._gross = self.broker.gross_notional(marks)
        self._net = self.broker.net_notional(marks)
        return self._equity, self._gross, self._net, self._unrealized

    def _halt(self, reason: str, now: float) -> None:
        risk = self.state["risk"]
        if risk.get("halted"):
            return
        risk["halted"] = True
        risk["halt_reason"] = reason
        risk["halted_at"] = int(now)
        risk["flattened"] = False
        self._say(f"RISK HALT: {reason}")
        self._log("halt", reason=reason, equity=self._equity, peak=risk.get("peak_equity"))

    def update_risk(self, now: float | None = None, initial: bool = False) -> None:
        now = now or time.time()
        risk = self.state["risk"]
        equity = self._equity
        today = utc_day(now)
        if not risk.get("day"):
            risk["day"] = today
            risk["day_start_equity"] = equity
        elif risk["day"] != today:
            risk["day"] = today
            risk["day_start_equity"] = equity
        if initial:
            risk["peak_equity"] = max(float(risk.get("peak_equity", equity)), equity)
            return
        risk["peak_equity"] = max(float(risk.get("peak_equity", equity)), equity)
        if equity < 0:
            self._halt("negative_equity", now)
        day_start = float(risk.get("day_start_equity", equity))
        peak = float(risk.get("peak_equity", equity))
        if not risk.get("halted"):
            if day_start > 0 and (day_start - equity) / day_start >= self.cfg.daily_loss_limit_pct:
                self._halt("daily_loss", now)
            elif peak > 0 and (peak - equity) / peak >= self.cfg.max_drawdown_pct:
                self._halt("max_drawdown", now)
        if risk.get("halted") and self.cfg.flatten_on_halt and not risk.get("flattened"):
            self.flatten_all(now)
            risk["flattened"] = True

    def flatten_all(self, now: float | None = None) -> None:
        now = now or time.time()
        closed = 0
        for coin, pos in list(self.broker.positions.items()):
            szi = float(pos["szi"])
            if szi == 0:
                continue
            mid = self.marks.get(coin) or float(pos["avg_entry"])
            fill = self.broker.fill(
                coin, -szi, mid, self.cfg.slippage_bps, self.cfg.taker_fee_bps
            )
            self._record_fill(fill, now, reason="halt_flatten")
            self.state["coin_last_trade"][coin] = int(now)
            closed += 1
        for master in self.active_masters:
            book = self.state["books"].get(master)
            if not book:
                continue
            for coins in book["ledger"].values():
                for entry in coins.values():
                    entry["our_szi"] = 0.0
                    entry["active"] = False
                    entry["blocked"] = True
        self.mark_paper()
        if closed:
            self._say(f"flattened {closed} position(s) on halt")
            self._log("flatten", positions=closed, equity=self._equity)

    def resume(self, now: float | None = None) -> None:
        now = now or time.time()
        risk = self.state["risk"]
        risk["halted"] = False
        risk["halt_reason"] = None
        risk["halted_at"] = 0
        risk["flattened"] = False
        self.mark_paper()
        equity = self._equity
        risk["peak_equity"] = equity
        risk["day_start_equity"] = equity
        risk["day"] = utc_day(now)
        for master in self.active_masters:
            book = self.state["books"].get(master)
            if not book:
                continue
            for addr, acct in book["accounts"].items():
                ledger = {}
                for coin, pos in acct.get("positions", {}).items():
                    ledger[coin] = new_ledger_entry(pos["szi"], prebaseline=True)
                book["ledger"][addr] = ledger
        self.store.save_state(self.state, int(now))
        self._say("resumed: halted flags cleared, ledgers re-baselined")
        self._log("resume", equity=equity)

    # ------------------------------------------------------------------- trading
    def _execution_skip(
        self,
        coin: str,
        reason: str | None,
        desired: float,
        actual: float,
        mid: float,
        now: float,
    ) -> None:
        if not reason:
            return
        self._execution_skips.append(
            {
                "ts": int(now),
                "master": None,
                "addr": None,
                "coin": coin,
                "prev_szi": actual,
                "target_szi": desired,
                "copy_delta": desired - actual,
                "reason": reason,
                "target_notional": abs(desired) * mid,
                "book_equity": self._equity,
                "copied": 0,
            }
        )
        self._log("execution_skip", coin=coin, reason=reason,
                  desired=desired, actual=actual)

    def _rescale_coin_ledgers(self, coin: str, actual_szi: float) -> None:
        entries: list[dict[str, Any]] = []
        total = 0.0
        for master in self.active_masters:
            book = self.state["books"].get(master)
            if not book:
                continue
            for coins in book["ledger"].values():
                entry = coins.get(coin)
                if entry is not None:
                    entries.append(entry)
                    total += float(entry.get("our_szi", 0.0))
        if abs(total) < 1e-12:
            return
        factor = actual_szi / total
        if abs(factor - 1.0) < 1e-12:
            return
        for entry in entries:
            entry["our_szi"] = float(entry.get("our_szi", 0.0)) * factor

    def _block_coin_ledgers(self, coin: str) -> None:
        for master in self.active_masters:
            book = self.state["books"].get(master)
            if not book:
                continue
            for coins in book["ledger"].values():
                entry = coins.get(coin)
                if entry is not None:
                    entry["our_szi"] = 0.0
                    entry["active"] = False
                    entry["blocked"] = True

    def _round_delta(self, delta: float, sz_decimals: int) -> float:
        step = 10.0 ** (-sz_decimals)
        qty = math.floor(abs(delta) / step + 1e-9) * step
        if qty <= 0:
            return 0.0
        return math.copysign(round(qty, sz_decimals), delta)

    def execute_desired(self, now: float | None = None) -> None:
        now = now or time.time()
        if not self.mids_fresh(now):
            self._log("trade_skipped", reason="stale_mids")
            return
        desired = desired_by_coin(self.state["books"], self.active_masters)
        actual_map = {
            coin: float(pos["szi"]) for coin, pos in self.broker.positions.items()
            if float(pos["szi"]) != 0
        }
        coins = set(desired) | set(actual_map)
        if not coins:
            return

        def approx_increase(coin: str) -> bool:
            want = desired.get(coin, 0.0)
            have = actual_map.get(coin, 0.0)
            if have == 0:
                return want != 0
            if want == 0:
                return False
            if (want > 0) != (have > 0):
                return True
            return abs(want) > abs(have)

        order = sorted(coins, key=lambda c: (approx_increase(c), -abs(desired.get(c, 0.0))))
        for coin in order:
            want = float(desired.get(coin, 0.0))
            have = float(self.broker.position(coin)["szi"])
            mid = self.marks.get(coin) or self.mids.get(coin)
            if mid is None or mid <= 0:
                self._execution_skip(coin, "no_mid", want, have, 0.0, now)
                continue
            meta = self.meta.get(coin)
            if not meta:
                self._execution_skip(coin, "unknown_coin", want, have, mid, now)
                continue
            plan, reason = plan_trade(
                coin=coin,
                desired_szi=want,
                actual_szi=have,
                mid=mid,
                equity=self._equity,
                gross_notional=self._gross,
                open_positions=self.broker.open_count(),
                cfg=self.cfg,
                now=now,
                last_trade_ts=float(self.state["coin_last_trade"].get(coin, 0)),
            )
            if plan is None:
                if reason == "max_positions":
                    self._block_coin_ledgers(coin)
                elif reason in (
                    "coin_cap",
                    "gross_cap",
                    "below_min_trade",
                    "below_min_trade_after_cap",
                ):
                    self._rescale_coin_ledgers(coin, have)
                self._execution_skip(coin, reason, want, have, mid, now)
                continue

            desired_plan = float(plan.desired_szi)
            if abs(desired_plan) < 1e-12:
                delta = -have
            else:
                delta = self._round_delta(plan.delta, int(meta["sz_decimals"]))
            if delta == 0:
                self._rescale_coin_ledgers(coin, have)
                self._execution_skip(coin, "below_size_grid", want, have, mid, now)
                continue
            if plan.increase and abs(delta) * mid < self.cfg.min_trade_usd:
                self._rescale_coin_ledgers(coin, have)
                self._execution_skip(coin, "below_min_trade_after_rounding",
                                     want, have, mid, now)
                continue
            fill = self.broker.fill(
                coin, delta, plan.mid, self.cfg.slippage_bps, self.cfg.taker_fee_bps
            )
            self._record_fill(fill, now, reason="copy")
            self.state["coin_last_trade"][coin] = int(now)
            self._traded_coins.add(coin)
            self._rescale_coin_ledgers(coin, float(fill["szi_after"]))
            self.mark_paper()
            self._say(
                f"FILL {coin:<10s} {'BUY' if delta > 0 else 'SELL':<4s} "
                f"{abs(delta):<12.6g} @ {fill['fill_px']:.6g} "
                f"notional=${fill['notional']:,.2f} fee=${fill['fee']:.4f}"
            )

    def _record_fill(self, fill: dict[str, Any], now: float, reason: str) -> None:
        self.store.record_trade(
            {
                "ts": int(now),
                "coin": fill["coin"],
                "side": "BUY" if fill["delta"] > 0 else "SELL",
                "delta": fill["delta"],
                "fill_px": fill["fill_px"],
                "mid": fill["mid"],
                "notional": fill["notional"],
                "fee": fill["fee"],
                "realized": fill["realized"],
                "szi_after": fill["szi_after"],
                "reason": reason,
                "detail": json.dumps(
                    {k: fill[k] for k in ("szi_before", "avg_entry_after", "cash_after")},
                    separators=(",", ":"),
                ),
            }
        )
        self._log("fill", reason=reason, **{k: fill[k] for k in (
            "coin", "delta", "fill_px", "notional", "fee", "realized", "szi_after"
        )})

    def _flush_signals(self) -> None:
        for signal in self._cycle_signals:
            if signal["coin"] in self._traded_coins and abs(signal["copy_delta"]) > 0:
                signal["copied"] = 1
        rows = self._cycle_signals + self._execution_skips
        if rows:
            self.store.record_signals(rows)
        self._cycle_signals = []
        self._execution_skips = []
        self._traded_coins = set()

    # --------------------------------------------------------------------- cycle
    def startup(self) -> None:
        self._say(
            f"HypeCopy paper engine starting: equity=${self.cfg.starting_equity_usd:,.2f} "
            f"tiers={','.join(self.cfg.tiers)} books={len(self.active_masters)}"
        )
        self.refresh_meta(force=True)
        self.refresh_spot_meta(force=True)
        self.refresh_dex_names(force=True)
        self.refresh_mids()
        self.sync_subaccounts()
        if self.stream is not None:
            self._sync_stream_accounts()
            self.stream.start()
        self.refresh_equities(force=True)
        states = self.poll_targets()
        self.startup_reconcile(states)
        # Re-rank now that freshly polled positions are available.
        self._sync_stream_accounts()
        self.mark_paper()
        self.update_risk(initial=True)
        self._persist()
        self._print_status()
        self._log(
            "startup", equity=self._equity, books=len(self.active_masters),
            accounts=sum(len(b["accounts"]) for b in self.state["books"].values()
                         if b.get("active")),
        )
        self._startup_done = True

    def step(self) -> None:
        now = time.time()
        self._cycle_signals = []
        self._execution_skips = []
        self._traded_coins = set()

        resume_request = self.store.get_kv("resume_request")
        if resume_request:
            self.resume(now)
            self.store.delete_kv("resume_request")

        if now - self.subaccount_ts >= self.cfg.subaccount_refresh_sec:
            self.sync_subaccounts(now)
        self.refresh_meta()
        self.refresh_mids()
        if now - self.equity_ts >= self.cfg.equity_refresh_sec:
            self.refresh_equities(now)
        self.refresh_dex_names()

        states = self.poll_targets(now)
        self.process_targets(states, now)

        self.mark_paper()
        self.update_risk(now)
        if not self.state["risk"].get("halted"):
            self.execute_desired(now)
            self.mark_paper()
            self.update_risk(now)

        self._persist()
        self._flush_signals()
        if now - self._last_status >= self.cfg.status_interval_sec:
            self._print_status()
            self._last_status = now

    def _persist(self) -> None:
        now = int(time.time())
        self.state["equity_ts"] = int(self.equity_ts)
        self.state["mids_ts"] = int(self.mids_ts)
        for master in self.active_masters:
            book = self.state["books"].get(master)
            if book:
                book["active"] = True
        self.store.save_state(self.state, now)
        self.store.record_equity(
            now, self._equity, self.broker.cash, self._unrealized,
            self._gross, self._net,
        )

    def _print_status(self) -> None:
        equity = self._equity
        start = float(self.state["paper"].get("start_equity", 0.0))
        pnl_pct = ((equity - start) / start * 100) if start else 0.0
        risk = self.state["risk"]
        halt = risk.get("halt_reason") or ""
        self._say(
            f"equity=${equity:,.2f} pnl={pnl_pct:+.2f}% "
            f"cash=${self.broker.cash:,.2f} gross=${self._gross:,.2f} "
            f"pos={self.broker.open_count()} "
            f"halted={'yes:' + halt if risk.get('halted') else 'no'}"
        )
        for row in self.broker.snapshot(self.marks):
            side = "LONG" if float(row["szi"]) > 0 else "SHORT"
            self._say(
                f"  {side:<5s} {row['coin']:<10s} szi={float(row['szi']):+.8g} "
                f"entry={float(row['avg_entry']):.6g} mark={float(row['mark']):.6g} "
                f"notional=${float(row['notional']):,.2f} upnl=${float(row['upnl']):+,.2f}"
            )
        if self.stream is not None:
            tasks = self._account_tasks()
            ready = sum(
                1 for _, addr, _, _ in tasks
                if self.stream.positions(addr) is not None
            )
            self._say(
                f"  ws: connected={self.stream.connected()} "
                f"tracked={len(self._ws_selected)}/{len(tasks)} "
                f"snapshots={ready}/{len(tasks)}"
            )

    def run_forever(self) -> None:
        def stop(_signum: int, _frame: Any) -> None:
            self._stop = True
            self._say("shutdown signal received")

        signal.signal(signal.SIGINT, stop)
        signal.signal(signal.SIGTERM, stop)
        self.startup()
        try:
            while not self._stop:
                started = time.time()
                try:
                    self.step()
                except Exception:  # noqa: BLE001
                    self._fail("cycle failed\n" + traceback.format_exc())
                    self._log("cycle_error", error=traceback.format_exc())
                elapsed = time.time() - started
                sleep_for = max(0.0, self.cfg.poll_interval_sec - elapsed)
                deadline = time.time() + sleep_for
                while not self._stop and time.time() < deadline:
                    time.sleep(min(0.5, max(0.0, deadline - time.time())))
        finally:
            if self.stream is not None:
                self.stream.stop()
            self._persist()
            self._flush_signals()
            self._say("engine stopped")
            self.store.close()

    def run_once(self) -> None:
        self.startup()
        self.step()
        self._persist()
        self._print_status()
        if self.stream is not None:
            self.stream.stop()
        self.store.close()
