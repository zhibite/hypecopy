"""FastAPI dashboard for the HypeCopy paper account.

Server-rendered Jinja templates, Chinese UI, cookie sessions. The app reads
the SQLite file written by the bot and never executes trades.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
import urllib.parse
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from config import Config
import scout

from . import auth, queries

WEB_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = WEB_DIR / "templates"
STATIC_DIR = WEB_DIR / "static"

app = FastAPI(title="HypeCopy Paper", docs_url=None, redoc_url=None, openapi_url=None)
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


# ---------------------------------------------------------------------------
# Filters
# ---------------------------------------------------------------------------

def _num(value: Any, digits: int = 2) -> str:
    try:
        return f"{float(value):,.{digits}f}"
    except (TypeError, ValueError):
        return "--"


def _qty(value: Any) -> str:
    try:
        return f"{float(value):,.8g}"
    except (TypeError, ValueError):
        return "--"


def _money(value: Any, digits: int = 2) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "--"
    sign = "-" if number < 0 else ""
    return f"{sign}${abs(number):,.{digits}f}"


def _signed_money(value: Any, digits: int = 2) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "--"
    return f"{'+' if number >= 0 else '-'}${abs(number):,.{digits}f}"


def _pct(value: Any, digits: int = 2) -> str:
    try:
        return f"{100 * float(value):.{digits}f}%"
    except (TypeError, ValueError):
        return "--"


def _price(value: Any) -> str:
    try:
        number = float(value)
        if abs(number) >= 1000:
            return f"{number:,.2f}"
        if abs(number) >= 1:
            return f"{number:,.4f}"
        return f"{number:,.6f}"
    except (TypeError, ValueError):
        return "--"


def _dt_bj(ts: Any) -> str:
    if not ts:
        return "--"
    try:
        return datetime.fromtimestamp(int(ts), queries.BJ).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError):
        return "--"


def _date_bj(ts: Any) -> str:
    if not ts:
        return "--"
    try:
        return datetime.fromtimestamp(int(ts), queries.BJ).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OSError):
        return "--"


def _short_addr(value: Any) -> str:
    text = str(value or "")
    return text[:6] + "…" + text[-4:] if len(text) > 12 else text


def _short_title(value: Any, length: int = 48) -> str:
    text = str(value or "")
    return text if len(text) <= length else text[: length - 1] + "…"


def _side_cn(value: Any) -> str:
    return {"LONG": "多", "SHORT": "空", "BUY": "买入", "SELL": "卖出"}.get(
        str(value or "").upper(), str(value or "--")
    )


REASON_CN = {
    "copy": "跟单成交",
    "halt_flatten": "熔断强平",
    "daily_loss": "日亏损超限",
    "max_drawdown": "最大回撤超限",
    "negative_equity": "权益为负",
    "open": "新开仓",
    "add": "加仓",
    "reduce": "减仓",
    "close": "平仓",
    "flip": "反手",
    "flip_close": "反手平旧仓",
    "flip_open": "反手开新仓",
    "activate": "新仓达阈值",
    "add_from_baseline": "存量仓加仓",
    "open_ignored_small": "新仓低于阈值",
    "add_ignored_small": "加仓低于阈值",
    "activate_ignored_small": "仍低于阈值",
    "reduce_ignored_prebaseline": "存量减仓(未跟)",
    "close_ignored_prebaseline": "存量平仓(未跟)",
    "flip_ignored_small": "反手低于阈值",
    "blocked": "已屏蔽",
    "unblock": "解除屏蔽",
    "below_min_trade": "低于最小下单额",
    "below_min_trade_after_cap": "限额后低于最小额",
    "below_min_trade_after_rounding": "取整后低于最小额",
    "cooldown": "冷却中",
    "max_positions": "持仓数上限",
    "coin_cap": "单币上限",
    "gross_cap": "总敞口上限",
    "no_mid": "无价格",
    "unknown_coin": "未知币种",
    "below_size_grid": "低于数量精度",
    "stale_mids": "行情过期",
}


def _reason_cn(value: Any) -> str:
    if value is None or value == "":
        return "已跟单"
    return REASON_CN.get(str(value), str(value))


SCOUT_REASON_CN = {
    "max_positions": "持仓数上限",
    "coin_cap": "单币上限",
    "gross_cap": "总敞口上限",
    "below_min_trade": "低于最小下单额",
    "below_min_trade_after_cap": "限额后低于最小额",
    "below_min_trade_after_rounding": "取整后低于最小额",
    "below_size_grid": "低于数量精度",
    "margin_room": "保证金不足",
    "cooldown": "冷却中",
    "no_mid": "无价格",
    "unknown_coin": "未知币种",
    "no_action": "无动作",
    "open_ignored_small": "新仓低于信号阈值",
    "add_ignored_small": "加仓低于信号阈值",
    "activate_ignored_small": "仓位仍低于阈值",
    "reduce_ignored_prebaseline": "存量减仓（未跟）",
    "close_ignored_prebaseline": "存量平仓（未跟）",
    "flip_ignored_small": "反手低于信号阈值",
    "blocked": "已屏蔽",
}


def _scout_reason_cn(value: Any) -> str:
    return SCOUT_REASON_CN.get(str(value or ""), str(value or ""))


SCOUT_FLAG_CN = {
    "liquidated": "模拟强平",
    "too_few_trades": "样本不足",
    "no_fills": "窗口内无成交",
    "inactive": "近 7 天不活跃",
    "no_candles": "缺 K 线",
    "dropped_fills": "部分成交缺 startPosition",
    "equity_depleted": "模拟权益耗尽",
    "error": "回放失败",
}


def _scout_flag_cn(value: Any) -> str:
    return SCOUT_FLAG_CN.get(str(value or ""), str(value or ""))


def _score_class(value: Any) -> str:
    try:
        score = float(value)
    except (TypeError, ValueError):
        return "muted"
    if score >= 0:
        return "green"
    if score <= -150:
        return "red"
    return "orange"


SCOUT_ACTION_CN = {
    "open": "开仓",
    "add": "加仓",
    "reduce": "减仓",
    "close": "平仓",
    "flip": "反手",
    "liquidation": "强平",
}


def _scout_action_cn(value: Any) -> str:
    return SCOUT_ACTION_CN.get(str(value or ""), str(value or ""))


templates.env.filters.update({
    "num": _num,
    "qty": _qty,
    "money": _money,
    "signed_money": _signed_money,
    "pct": _pct,
    "price": _price,
    "dt_bj": _dt_bj,
    "date_bj": _date_bj,
    "short_addr": _short_addr,
    "short_title": _short_title,
    "side_cn": _side_cn,
    "reason_cn": _reason_cn,
    "scout_reason_cn": _scout_reason_cn,
    "scout_flag_cn": _scout_flag_cn,
    "scout_action_cn": _scout_action_cn,
    "score_class": _score_class,
})


def _asset_version() -> str:
    digest = hashlib.md5()
    for name in ("style.css", "app.js"):
        path = STATIC_DIR / name
        if path.exists():
            digest.update(path.read_bytes())
    return digest.hexdigest()[:10] or "1"


ASSET_VERSION = _asset_version()


@app.middleware("http")
async def _headers(request: Request, call_next):  # type: ignore[no-untyped-def]
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    if request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
    return response


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _load_cfg() -> dict[str, Any] | None:
    try:
        return json.loads(queries.CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


def _app_config() -> Config | None:
    try:
        return Config.load(str(queries.CONFIG_PATH))
    except Exception:  # noqa: BLE001
        return None


def _bot_online() -> tuple[bool, int | None]:
    conn = queries.connect()
    try:
        heartbeat = queries.kv_int(conn, "bot_heartbeat")
    finally:
        queries.close(conn)
    online = bool(heartbeat and time.time() - heartbeat <= 90)
    return online, heartbeat


def _render(request: Request, name: str, page: str, **ctx: Any) -> HTMLResponse:
    session = auth.current_session(request)
    online, heartbeat = _bot_online()
    context = {
        "request": request,
        "page": page,
        "username": session.user if session else "",
        "now_bj": _dt_bj(int(time.time())),
        "bot_online": online,
        "bot_heartbeat": heartbeat,
        "asset_version": ASSET_VERSION,
        "run_mode": "paper",
    }
    context.update(ctx)
    return templates.TemplateResponse(request=request, name=name, context=context)


def _login_redirect(request: Request) -> RedirectResponse | None:
    if auth.current_session(request) is not None:
        return None
    target = request.url.path
    if request.url.query:
        target += "?" + request.url.query
    return RedirectResponse(
        "/login?next=" + urllib.parse.quote(target), status_code=302
    )


def _parse_date(value: str, end_of_day: bool = False) -> int | None:
    if not value:
        return None
    try:
        moment = datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=queries.BJ)
    except ValueError:
        return None
    if end_of_day:
        moment += timedelta(days=1)
    return int(moment.timestamp())


def _require_api(request: Request) -> None:
    if auth.current_session(request) is None:
        raise HTTPException(status_code=401, detail="需要登录")


def _render_login(request: Request, next_url: str, error: str | None,
                  status_code: int = 200) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={
            "request": request,
            "next": auth.safe_next(next_url),
            "error": error,
            "now_bj": _dt_bj(int(time.time())),
            "asset_version": ASSET_VERSION,
        },
        status_code=status_code,
    )


# ---------------------------------------------------------------------------
# Auth routes
# ---------------------------------------------------------------------------

@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/"):
    if auth.current_session(request) is not None:
        return RedirectResponse(auth.safe_next(next), status_code=302)
    return _render_login(request, next, None)


@app.post("/login")
def login_submit(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    next: str = Form("/"),
):
    ip = auth.client_ip(request)
    if auth.login_blocked(ip):
        return _render_login(
            request, next, "登录失败次数过多，请 5 分钟后再试。", status_code=429
        )
    if not auth.verify_credentials(username, password):
        auth.record_login_failure(ip)
        return _render_login(request, next, "用户名或密码错误。", status_code=401)
    auth.reset_login_failures(ip)
    token = auth.create_session(username)
    response = RedirectResponse(auth.safe_next(next), status_code=302)
    auth.set_session_cookie(response, token, request)
    return response


@app.post("/logout")
def logout(request: Request):
    auth.delete_session(request.cookies.get(auth.SESSION_COOKIE))
    response = RedirectResponse("/login", status_code=302)
    auth.clear_session_cookie(response)
    return response


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    redirect = _login_redirect(request)
    if redirect:
        return redirect
    conn = queries.connect()
    try:
        summary = queries.summary(conn)
        positions = queries.open_positions(conn, limit=25)
        trades = queries.recent_trades(conn, limit=12)
        signals = queries.recent_signals(conn, limit=12)
        books = queries.books_summary(conn)
        skips = queries.signal_summary(conn)
        daily = queries.daily_pnl(conn, days=14)
        equity = queries.equity_series(conn, hours=48)
    finally:
        queries.close(conn)
    return _render(
        request, "dashboard.html", "dashboard", summary=summary,
        positions=positions, trades=trades, signals=signals, books=books,
        skips=skips[:8], daily=daily, equity=equity, cfg=_load_cfg(),
    )


@app.get("/positions", response_class=HTMLResponse)
def positions_page(request: Request):
    redirect = _login_redirect(request)
    if redirect:
        return redirect
    conn = queries.connect()
    try:
        summary = queries.summary(conn)
        positions = queries.open_positions(conn, limit=100)
        ledger = queries.ledger_rows(conn, limit=300)
    finally:
        queries.close(conn)
    return _render(
        request, "positions.html", "positions", summary=summary,
        positions=positions, ledger=ledger, cfg=_load_cfg(),
    )


@app.get("/trades", response_class=HTMLResponse)
def trades_page(request: Request, coin: str = "", side: str = "",
                start: str = "", end: str = "", page: int = 1):
    redirect = _login_redirect(request)
    if redirect:
        return redirect
    side = side.upper() if side.upper() in ("BUY", "SELL") else ""
    conn = queries.connect()
    try:
        data = queries.trades_page(
            conn, coin=coin.strip(), side=side,
            start_ts=_parse_date(start), end_ts=_parse_date(end, end_of_day=True),
            page=page, per_page=50,
        )
    finally:
        queries.close(conn)
    return _render(
        request, "trades.html", "trades", data=data, cfg=_load_cfg(),
        filters={"coin": coin, "side": side, "start": start, "end": end},
    )


@app.get("/signals", response_class=HTMLResponse)
def signals_page(request: Request, coin: str = "", copied: str = "",
                 reason: str = "", page: int = 1):
    redirect = _login_redirect(request)
    if redirect:
        return redirect
    if copied not in ("1", "0"):
        copied = ""
    conn = queries.connect()
    try:
        data = queries.signals_page(
            conn, coin=coin.strip(), copied=copied, reason=reason.strip(),
            page=page, per_page=50,
        )
        summary = queries.signal_summary(conn)
    finally:
        queries.close(conn)
    return _render(
        request, "signals.html", "signals", data=data, summary=summary,
        cfg=_load_cfg(), filters={"coin": coin, "copied": copied, "reason": reason},
    )


@app.get("/targets", response_class=HTMLResponse)
def targets_page(request: Request):
    redirect = _login_redirect(request)
    if redirect:
        return redirect
    conn = queries.connect()
    try:
        books = queries.books_summary(conn)
        targets = queries.target_positions(conn, limit=400)
        summary = queries.summary(conn)
        ledger = queries.ledger_rows(conn, limit=300)
    finally:
        queries.close(conn)
    return _render(
        request, "targets.html", "targets", books=books, targets=targets,
        summary=summary, ledger=ledger, cfg=_load_cfg(),
    )


@app.get("/scout", response_class=HTMLResponse)
def scout_page(request: Request, started: str = "", busy: str = "",
               error: str = ""):
    redirect = _login_redirect(request)
    if redirect:
        return redirect
    session = auth.current_session(request)
    conn = queries.connect_scout()
    try:
        results = queries.scout_results(conn)
        status = queries.scout_status(conn)
    finally:
        queries.close(conn)
    return _render(
        request, "scout.html", "scout", results=results,
        summary=queries.scout_summary(results), status=status,
        cfg=_app_config(), csrf=session.csrf if session else "",
        started=bool(started), busy=bool(busy), error=error,
    )


@app.post("/scout/run")
def scout_run(request: Request, csrf: str = Form(""), source: str = Form("core"),
              window_days: str = Form("30"), sim_equity: str = Form("10000"),
              addresses: str = Form("")):
    session = auth.current_session(request)
    if session is None:
        return RedirectResponse("/login?next=/scout", status_code=302)
    if not secrets.compare_digest(str(csrf or ""), session.csrf):
        raise HTTPException(status_code=400, detail="CSRF 校验失败，请刷新页面重试")
    cfg = _app_config()
    if cfg is None:
        raise HTTPException(status_code=500, detail="配置文件无法加载")
    try:
        days = int(window_days)
        equity = float(sim_equity)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="天数或模拟权益格式不正确")
    days = max(1, min(90, days))
    if equity <= 0:
        raise HTTPException(status_code=400, detail="模拟权益必须大于 0")
    if source not in ("core", "all", "custom"):
        source = "core"
    candidates: list[dict[str, Any]] = []
    if source == "core":
        candidates = scout.load_watchlist(cfg, cfg.tiers)
    elif source == "all":
        candidates = scout.load_watchlist(cfg, ["*"])
    candidates += scout.custom_candidates(scout.parse_addresses(addresses))
    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for row in candidates:
        if row["addr"] in seen:
            continue
        seen.add(row["addr"])
        unique.append(row)
    if not unique:
        return RedirectResponse("/scout?error=no_candidates", status_code=303)
    ok = scout.start_background_run(cfg, unique, days, equity)
    return RedirectResponse(
        "/scout?started=1" if ok else "/scout?busy=1", status_code=303,
    )


@app.get("/scout/{address}", response_class=HTMLResponse)
def scout_detail(request: Request, address: str):
    redirect = _login_redirect(request)
    if redirect:
        return redirect
    addr = address.lower()
    if not re.fullmatch(r"0x[0-9a-f]{40}", addr):
        raise HTTPException(status_code=404, detail="地址格式不正确")
    conn = queries.connect_scout()
    try:
        result = queries.scout_result(conn, addr)
        status = queries.scout_status(conn)
    finally:
        queries.close(conn)
    curve = (result or {}).get("curve") or []
    step = max(1, len(curve) // 120)
    curve_rows = curve[::step][:120]
    if curve and (not curve_rows or curve_rows[-1] != curve[-1]):
        curve_rows.append(curve[-1])
    trades = (result or {}).get("trades") or []
    return _render(
        request, "scout_detail.html", "scout", result=result, address=addr,
        curve=curve, curve_rows=curve_rows, trades=trades[-100:],
        status=status, cfg=_app_config(),
    )


@app.get("/config", response_class=HTMLResponse)
def config_page(request: Request, resume_requested: str = ""):
    redirect = _login_redirect(request)
    if redirect:
        return redirect
    session = auth.current_session(request)
    conn = queries.connect()
    try:
        summary = queries.summary(conn)
    finally:
        queries.close(conn)
    return _render(
        request, "config.html", "config", cfg=_load_cfg() or {},
        config_path=str(queries.CONFIG_PATH), db_path=str(queries.DB_PATH),
        summary=summary, csrf=session.csrf if session else "",
        resume_requested=bool(resume_requested),
    )


@app.post("/actions/resume")
def action_resume(request: Request, csrf: str = Form("")):
    session = auth.current_session(request)
    if session is None:
        return RedirectResponse("/login?next=/config", status_code=302)
    if not secrets.compare_digest(str(csrf or ""), session.csrf):
        raise HTTPException(status_code=400, detail="CSRF 校验失败，请刷新页面重试")
    error = queries.request_resume()
    if error:
        raise HTTPException(status_code=500, detail=f"恢复请求写入失败：{error}")
    return RedirectResponse("/config?resume_requested=1", status_code=303)


# ---------------------------------------------------------------------------
# JSON API
# ---------------------------------------------------------------------------

@app.get("/api/scout/status")
def api_scout_status(request: Request):
    _require_api(request)
    conn = queries.connect_scout()
    try:
        status = queries.scout_status(conn)
    finally:
        queries.close(conn)
    return {
        "status": status,
        "db": str(queries.SCOUT_DB_PATH),
        "db_exists": queries.SCOUT_DB_PATH.exists(),
    }


@app.get("/api/health")
def api_health():
    online, heartbeat = _bot_online()
    return {
        "status": "ok",
        "ts": int(time.time()),
        "bot_online": online,
        "bot_heartbeat": heartbeat,
        "db_exists": queries.DB_PATH.exists(),
    }


@app.get("/api/status")
def api_status(request: Request):
    _require_api(request)
    conn = queries.connect()
    try:
        return queries.summary(conn)
    finally:
        queries.close(conn)


@app.get("/api/equity")
def api_equity(request: Request, hours: int = 48):
    _require_api(request)
    conn = queries.connect()
    try:
        return {"rows": queries.equity_series(conn, hours=hours)}
    finally:
        queries.close(conn)


@app.get("/api/positions")
def api_positions(request: Request):
    _require_api(request)
    conn = queries.connect()
    try:
        return {"rows": queries.open_positions(conn, limit=100)}
    finally:
        queries.close(conn)


@app.get("/api/trades")
def api_trades(request: Request, coin: str = "", side: str = "",
               page: int = 1):
    _require_api(request)
    conn = queries.connect()
    try:
        return queries.trades_page(
            conn, coin=coin, side=side.upper() if side.upper() in ("BUY", "SELL") else "",
            page=page, per_page=100,
        )
    finally:
        queries.close(conn)


@app.get("/api/signals")
def api_signals(request: Request, coin: str = "", copied: str = "",
                reason: str = "", page: int = 1):
    _require_api(request)
    if copied not in ("1", "0"):
        copied = ""
    conn = queries.connect()
    try:
        return queries.signals_page(
            conn, coin=coin, copied=copied, reason=reason, page=page, per_page=100
        )
    finally:
        queries.close(conn)
