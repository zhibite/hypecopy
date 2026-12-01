"""Configuration loading and validation for the paper copy trader."""

from __future__ import annotations

import json
from dataclasses import dataclass, field, fields
from pathlib import Path


@dataclass
class Config:
    # runtime
    mode: str = "paper"
    starting_equity_usd: float = 1000.0
    poll_interval_sec: float = 20.0
    equity_refresh_sec: float = 300.0
    subaccount_refresh_sec: float = 3600.0
    status_interval_sec: float = 60.0

    # paper execution assumptions
    taker_fee_bps: float = 4.5
    slippage_bps: float = 5.0

    # sizing
    allocation_per_address: float = 0.10
    max_coin_pct: float = 0.20
    max_gross_pct: float = 0.60
    max_positions: int = 5
    min_trade_usd: float = 10.0

    # signal filters
    min_target_notional_usd: float = 20_000.0
    min_signal_pct_of_target_equity: float = 0.01
    min_add_notional_usd: float = 10_000.0
    min_add_pct_of_target_equity: float = 0.002
    min_coin_day_volume_usd: float = 5_000_000.0
    cooldown_sec: float = 120.0

    # risk
    daily_loss_limit_pct: float = 0.05
    max_drawdown_pct: float = 0.20
    flatten_on_halt: bool = True

    # freshness / safety
    max_target_equity_age_sec: float = 900.0
    max_account_stale_sec: float = 600.0
    max_mids_age_sec: float = 90.0

    # universe
    watchlist_path: str = "data/watchlist.json"
    tiers: list[str] = field(default_factory=lambda: ["core"])
    include_discovered_subaccounts: bool = True
    dex: str = ""
    coin_whitelist: list[str] = field(default_factory=list)
    coin_blacklist: list[str] = field(default_factory=list)

    # persistence / network
    state_path: str = "data/paper_state.json"
    log_path: str = "data/paper_events.jsonl"
    api_url: str = "https://api.hyperliquid.xyz/info"
    ws_enabled: bool = False
    ws_url: str = "wss://api.hyperliquid.xyz/ws"
    # Hyperliquid documents at most 10 unique users per IP across user-scoped
    # WebSocket subscriptions.  Accounts beyond this stay on REST polling.
    ws_max_users: int = 10

    # Scout: offline replay of a candidate's fills through this engine's own
    # sizing/risk rules.  The replay runs in the dashboard process and never
    # trades; its only outputs are rows in runtime/scout.db.
    scout_window_days: int = 30
    scout_sim_equity_usd: float = 10_000.0
    scout_candle_interval: str = "1m"
    scout_max_leverage: int = 10
    scout_max_candidates: int = 30
    scout_max_fills_pages: int = 60
    scout_candle_chunk: int = 5000

    # set by load(); not read from the JSON file
    base_dir: str = ""

    @classmethod
    def load(cls, path: str | Path) -> "Config":
        p = Path(path)
        raw = json.loads(p.read_text(encoding="utf-8"))
        known = {f.name for f in fields(cls)} - {"base_dir"}
        unknown = sorted(set(raw) - known)
        if unknown:
            raise ValueError(f"unknown config key(s): {', '.join(unknown)}")
        cfg = cls(**{k: v for k, v in raw.items() if k in known})
        cfg.base_dir = str(p.resolve().parent)
        cfg.validate()
        return cfg

    def resolve(self, path: str) -> Path:
        p = Path(path)
        return p if p.is_absolute() else Path(self.base_dir) / p

    def validate(self) -> None:
        if self.mode != "paper":
            raise ValueError("v1 only supports mode='paper'")
        if self.starting_equity_usd <= 0:
            raise ValueError("starting_equity_usd must be > 0")
        for name in (
            "poll_interval_sec",
            "equity_refresh_sec",
            "subaccount_refresh_sec",
            "status_interval_sec",
            "max_target_equity_age_sec",
            "max_account_stale_sec",
            "max_mids_age_sec",
        ):
            if getattr(self, name) <= 0:
                raise ValueError(f"{name} must be > 0")
        for name in ("allocation_per_address", "max_coin_pct", "max_gross_pct"):
            v = getattr(self, name)
            if not 0 < v <= 1:
                raise ValueError(f"{name} must be in (0, 1]")
        for name in (
            "daily_loss_limit_pct",
            "max_drawdown_pct",
            "min_signal_pct_of_target_equity",
            "min_add_pct_of_target_equity",
        ):
            if not 0 < getattr(self, name) <= 1:
                raise ValueError(f"{name} must be in (0, 1]")
        if self.max_positions < 1:
            raise ValueError("max_positions must be >= 1")
        if not self.tiers:
            raise ValueError("tiers must not be empty")

        # Scout / replay settings
        if not 1 <= int(self.scout_window_days) <= 90:
            raise ValueError("scout_window_days must be in 1..90")
        if float(self.scout_sim_equity_usd) <= 0:
            raise ValueError("scout_sim_equity_usd must be > 0")
        if self.scout_candle_interval not in ("1m", "5m", "15m", "1h"):
            raise ValueError("scout_candle_interval must be one of 1m/5m/15m/1h")
        if not 1 <= int(self.scout_max_leverage) <= 50:
            raise ValueError("scout_max_leverage must be in 1..50")
        if not 1 <= int(self.scout_max_candidates) <= 100:
            raise ValueError("scout_max_candidates must be in 1..100")
        if not 1 <= int(self.scout_max_fills_pages) <= 500:
            raise ValueError("scout_max_fills_pages must be in 1..500")
        if not 100 <= int(self.scout_candle_chunk) <= 5000:
            raise ValueError("scout_candle_chunk must be in 100..5000")
