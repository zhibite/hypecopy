"""CLI: python -m cli {run,once,status,resume,reset} --config FILE."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from pathlib import Path

from config import Config
from engine import Engine, iso_utc
from store import Store


def _cmd_status(cfg: Config) -> None:
    store = Store(cfg.resolve(cfg.state_path))
    state = store.load_state()
    store.close()
    if state is None:
        print("no state yet; run `python -m cli run` first")
        return
    paper = state["paper"]
    marks = state.get("marks", {})
    positions = paper.get("positions", {})
    unrealized = 0.0
    gross = 0.0
    for coin, pos in positions.items():
        mark = float(marks.get(coin, pos["avg_entry"]))
        szi = float(pos["szi"])
        unrealized += (mark - float(pos["avg_entry"])) * szi
        gross += abs(szi) * mark
    equity = float(paper["cash"]) + unrealized
    start = float(paper["start_equity"])
    print(f"HypeCopy paper  state={cfg.resolve(cfg.state_path)}")
    print(
        f"equity=${equity:,.2f}  cash=${float(paper['cash']):,.2f}  "
        f"unrealized=${unrealized:+,.2f}  gross=${gross:,.2f}  "
        f"pnl={((equity - start) / start * 100 if start else 0):+.2f}%"
    )
    risk = state["risk"]
    print(
        f"risk: halted={risk.get('halted')} reason={risk.get('halt_reason') or '-'} "
        f"peak=${float(risk.get('peak_equity', 0)):,.2f}"
    )
    if not positions:
        print("positions: none")
    for coin, pos in sorted(positions.items()):
        mark = float(marks.get(coin, pos["avg_entry"]))
        szi = float(pos["szi"])
        side = "LONG" if szi > 0 else "SHORT"
        print(
            f"  {side:<5s} {coin:<10s} szi={szi:+.8g} entry={float(pos['avg_entry']):.6g} "
            f"mark={mark:.6g} notional=${abs(szi) * mark:,.2f} "
            f"upnl=${(mark - float(pos['avg_entry'])) * szi:+,.2f}"
        )
    active = [b for b in state["books"].values() if b.get("active")]
    print(f"books: {len(active)} active / {len(state['books'])} saved")
    for master, book in state["books"].items():
        if not book.get("active"):
            continue
        age = int(time.time()) - int(book.get("equity_ts", 0))
        print(
            f"  {master}  {book.get('label', '')[:44]:<44s} "
            f"equity=${float(book.get('equity', 0)):,.0f}  equity_age={age}s  "
            f"accounts={len(book.get('accounts', {}))}"
        )


def _cmd_resume(cfg: Config) -> None:
    engine = Engine(cfg)
    engine.resume()
    engine.store.close()


def _cmd_reset(cfg: Config, yes: bool) -> None:
    path = cfg.resolve(cfg.state_path)
    if not path.exists():
        print(f"{path} does not exist; nothing to reset")
        return
    if not yes:
        print(f"refusing to delete {path}; re-run with --yes")
        return
    backup = path.with_suffix(path.suffix + f".bak.{int(time.time())}")
    shutil.move(str(path), str(backup))
    for suffix in ("-wal", "-shm"):
        side = Path(str(path) + suffix)
        if side.exists():
            side.unlink()
    print(f"backed up to {backup}")
    print("next run will start a fresh paper account")


def _cmd_scout(cfg: Config, days: int | None, equity: float | None,
               tiers: str, addresses: str) -> None:
    import scout

    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001 - older Windows consoles may refuse
            pass
    tier_list = [t.strip() for t in (tiers or "").split(",") if t.strip()]
    candidates = scout.load_watchlist(cfg, tier_list or cfg.tiers)
    candidates += scout.custom_candidates(scout.parse_addresses(addresses))
    if not candidates:
        print("no candidates: watchlist is empty and --addresses had no 0x address")
        return

    def progress(status: dict) -> None:
        if status.get("finished_at") and not status.get("running"):
            return
        print(
            f"[scout] {status.get('done', 0)}/{status.get('total', 0)} "
            f"{status.get('current') or ''}",
            file=sys.stderr, flush=True,
        )

    status = scout.run_scout(cfg, candidates, days, equity, progress=progress)
    if status.get("error"):
        print(f"scout error: {status['error']}")
        return
    conn = scout.connect(cfg)
    try:
        rows = conn.execute(
            "SELECT addr, label, score, status, error, metrics_json"
            " FROM results ORDER BY score DESC, updated_at DESC"
        ).fetchall()
    finally:
        conn.close()
    print(f"{'score':>8} {'return':>9} {'maxDD':>9} {'liq':>4} {'copies':>7}  wallet")
    for row in rows:
        try:
            metrics = json.loads(row["metrics_json"] or "{}")
        except ValueError:
            metrics = {}
        flags = ",".join(metrics.get("flags") or [])
        label = (row["label"] or "")[:34]
        print(
            f"{float(row['score']):>8.2f} {float(metrics.get('return_pct') or 0):>8.2f}% "
            f"{float(metrics.get('max_drawdown_pct') or 0):>8.2f}% "
            f"{int(metrics.get('liquidations') or 0):>4d} "
            f"{int(metrics.get('copies') or 0):>7d}  {row['addr'][:10]}… {label} {flags}"
        )
    print(f"\nscout db: {scout.db_path(cfg)}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="hypecopy")
    parser.add_argument("command", choices=["run", "once", "status", "resume", "reset", "scout"])
    parser.add_argument("--config", default="config.paper.json")
    parser.add_argument("--yes", action="store_true")
    parser.add_argument("--days", type=int, default=None)
    parser.add_argument("--equity", type=float, default=None)
    parser.add_argument("--tiers", default="")
    parser.add_argument("--addresses", default="")
    args = parser.parse_args(argv)

    cfg = Config.load(args.config)
    if args.command == "run":
        Engine(cfg).run_forever()
    elif args.command == "once":
        Engine(cfg).run_once()
    elif args.command == "status":
        _cmd_status(cfg)
    elif args.command == "resume":
        _cmd_resume(cfg)
        print(f"resumed at {iso_utc()}")
    elif args.command == "reset":
        _cmd_reset(cfg, args.yes)
    elif args.command == "scout":
        _cmd_scout(cfg, args.days, args.equity, args.tiers, args.addresses)


if __name__ == "__main__":
    main()
