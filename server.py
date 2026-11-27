"""MCP Terminal: a small local web app that shows MT5 charts and sends orders through MT5's MCP server.

Run:  ..\\repo\\.venv\\Scripts\\python.exe server.py      (or start_terminal.cmd)  ->  http://127.0.0.1:8790

Safety:
- listens on 127.0.0.1 only; every POST must carry the header X-MCP-Terminal: 1 and, when the browser sends an
  Origin, come from this app's own origin (stops other web pages from posting orders to it);
- every order is checked here before it leaves: symbol in the terminal, volume inside the symbol's min/max/step and
  the app's own max lot, SL/TP on the right side of the price, pending price on the right side of the market;
- "demo only" is on by default: orders are refused unless MT5 reports a demo account;
- each order request and MT5's answer is appended to ~/.mcp-terminal/journal.jsonl.
"""

from __future__ import annotations

import json
import hashlib
import math
import os
import re
import threading
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP, ROUND_FLOOR
from pathlib import Path
from typing import Any, Literal

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, ConfigDict, field_validator

import mcp_client as mc
from execution_store import ExecutionStore, IntentConflict, fingerprint

HERE = Path(__file__).resolve().parent
PORT = int(os.environ.get("MCP_TERMINAL_PORT", "8790"))
ORIGINS = {f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}"}
HOME = Path(os.environ.get("MCP_TERMINAL_HOME") or Path.home() / ".mcp-terminal")
SETTINGS = HOME / "settings.json"
JOURNAL = HOME / "journal.jsonl"
DEFAULTS = {"url": os.environ.get("MCP_TERMINAL_URL") or mc.DEFAULT_URL, "demo_only": True, "max_volume": 1.0, "magic": 0, "comment": "MCP Terminal"}
TF_MIN = {"M1": 1, "M5": 5, "M15": 15, "M30": 30, "H1": 60, "H4": 240, "D1": 1440, "W1": 10080, "MN1": 43200}
SYMBOL = re.compile(r"^[A-Za-z0-9._#+\-!]{2,32}$")
PENDING = ("buy_limit", "sell_limit", "buy_stop", "sell_stop")

app = FastAPI(title="MCP Terminal", docs_url=None, redoc_url=None)
_client: mc.Client | None = None
_client_lock = threading.Lock()
_execution_lock = threading.RLock()
_journal_lock = threading.Lock()
_spec_cache: dict[str, tuple[float, dict]] = {}
UINT64_MAX = 2**64 - 1
JSON_SAFE_INTEGER_MAX = 2**53 - 1


# --- settings, journal ------------------------------------------------------------------------------

def settings() -> dict:
    try:
        saved = json.loads(SETTINGS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        saved = {}
    return {**DEFAULTS, **{k: v for k, v in saved.items() if k in DEFAULTS}}


def save_settings(values: dict) -> dict:
    merged = {**settings(), **{k: v for k, v in values.items() if k in DEFAULTS and v is not None}}
    HOME.mkdir(parents=True, exist_ok=True)
    temporary = SETTINGS.with_suffix(".tmp")
    temporary.write_text(json.dumps(merged, indent=1, allow_nan=False), encoding="utf-8")
    temporary.replace(SETTINGS)
    return merged


def journal(entry: dict) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    entry = {"time": datetime.now().isoformat(timespec="seconds"), **entry}
    with _journal_lock:
        with JOURNAL.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False, default=str, allow_nan=False) + "\n")


def client() -> mc.Client:
    global _client
    with _client_lock:
        url = mc.check_url(settings()["url"])
        if _client is None or _client.url != url:
            _client = mc.Client(url)
        return _client


def call(name: str, args: dict | None = None) -> Any:
    try:
        return mc.value_of(client().call(name, args))
    except mc.McpError as exc:
        raise HTTPException(503, str(exc)) from None


# --- guard against other web pages -----------------------------------------------------------------

@app.middleware("http")
async def same_origin_posts(request: Request, call_next):
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin")
        if request.headers.get("x-mcp-terminal") != "1" or (origin and origin not in ORIGINS):
            return JSONResponse({"detail": "refused: not from this app"}, status_code=403)
    return await call_next(request)


@app.exception_handler(HTTPException)
async def refused(request: Request, exc: HTTPException):
    """Order requests refused here (before or instead of MT5) go to the journal too, so the app's Journal tab
    shows why a button did nothing."""
    if request.method == "POST" and request.url.path.startswith(("/api/order", "/api/position")):
        journal({"kind": request.url.path.rsplit("/", 1)[-1], "tool": request.url.path, "ok": False,
                 "error": str(exc.detail)[:400]})
    detail = exc.detail if isinstance(exc.detail, dict) else {"detail": exc.detail}
    return JSONResponse(detail, status_code=exc.status_code)


@app.exception_handler(RequestValidationError)
async def bad_body(request: Request, exc: RequestValidationError):
    text = "; ".join(f"{'.'.join(str(x) for x in e.get('loc', ())[1:])}: {e.get('msg')}" for e in exc.errors())[:400]
    if request.url.path.startswith(("/api/order", "/api/position")):
        journal({"kind": request.url.path.rsplit("/", 1)[-1], "tool": request.url.path, "ok": False,
                 "error": "bad request: " + text})
    request_id = exc.body.get("request_id") if isinstance(exc.body, dict) else None
    if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{8,80}", request_id):
        request_id = None
    return JSONResponse({"detail": "bad request: " + text, "execution_state": "rejected", "request_id": request_id,
                         "verified": True, "dispatched": False}, status_code=422)


# --- helpers -----------------------------------------------------------------------------------------

def num(x: Any) -> float | None:
    if isinstance(x, bool):
        return None
    try:
        v = float(x)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def parse_time(raw: Any) -> datetime | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        try:
            return datetime.fromtimestamp(float(raw), UTC).replace(tzinfo=None)
        except (ValueError, OSError, OverflowError):
            return None
    text = str(raw).strip().replace("Z", "")
    if re.match(r"^\d{4}\.\d{2}\.\d{2}", text):
        text = text.replace(".", "-", 2)
    try:
        return datetime.fromisoformat(text.replace(" ", "T"))
    except ValueError:
        return None


def epoch(dt: datetime) -> int:
    """Server wall time as if it were UTC (charts show the broker's clock, like MT5)."""
    return int(dt.replace(tzinfo=UTC).timestamp())


def plain_symbol(symbol: str) -> str:
    if not SYMBOL.match(symbol or ""):
        raise HTTPException(400, "not a symbol name")
    return symbol


def spec(symbol: str, fresh: bool = False) -> dict:
    """Always read the active terminal; never reuse a symbol quote across account switches."""
    symbol = plain_symbol(symbol)
    rows = mc.rows_of(call("get_marketwatch_symbols", {"symbol": symbol}))
    row = next((r for r in rows if str(r.get("symbol") or r.get("name") or "").upper() == symbol.upper()), None)
    if not row:
        raise HTTPException(404, f"{symbol} is not in this terminal")
    return row


def server_now() -> datetime:
    return broker_clock()[0]


def broker_clock() -> tuple[datetime, dict]:
    info = call("get_time_information", {})
    broker = parse_time(info.get("trade_server_last_known_time")) if isinstance(info, dict) else None
    utc = parse_time(info.get("utc_time")) if isinstance(info, dict) else None
    if broker is None or utc is None:
        raise HTTPException(503, "broker_clock_missing: need explicit broker and UTC clocks")
    broker, utc = broker.replace(tzinfo=None), utc.replace(tzinfo=None)
    age = (datetime.now(UTC).replace(tzinfo=None) - utc).total_seconds()
    if not -5 <= age <= 30:
        raise HTTPException(503, "broker_clock_stale: MT5 UTC clock is not current")
    return broker, {"broker_time": broker.isoformat(), "utc_time": utc.isoformat() + "Z",
                    "broker_utc_offset_seconds": int((broker - utc).total_seconds()), "time_domain": "broker_wall_clock"}


def quote_freshness(row: dict, clock: datetime | None = None) -> dict:
    raw = first(row, "update_time", "quote_time", "last_tick_time", "tick_time", "time")
    if raw is None and num(row.get("time_msc")) is not None:
        raw = num(row["time_msc"]) / 1000
    updated = parse_time(raw)
    if updated is None:
        return {"quote_fresh": False, "quote_age_seconds": None, "freshness_reason": "quote_timestamp_missing",
                "time_domain": "broker_wall_clock", "quote_time": None}
    try:
        clock = clock if clock is not None else server_now()
    except HTTPException as exc:
        return {"quote_fresh": False, "quote_age_seconds": None, "freshness_reason": str(exc.detail),
                "time_domain": "broker_wall_clock", "quote_time": updated.isoformat()}
    age = (clock.replace(tzinfo=None) - updated.replace(tzinfo=None)).total_seconds()
    fresh = -5 <= age <= 30
    return {"quote_fresh": fresh, "quote_age_seconds": age, "freshness_reason": None if fresh else "quote_stale",
            "time_domain": "broker_wall_clock", "quote_time": updated.isoformat()}


def require_quote(row: dict) -> tuple[float, float]:
    bid, ask = num(row.get("bid")), num(row.get("ask"))
    if bid is None or ask is None or bid <= 0 or ask <= 0 or ask < bid:
        raise HTTPException(409, "quote_invalid: missing or invalid bid/ask")
    freshness = quote_freshness(row)
    if not freshness["quote_fresh"]:
        raise HTTPException(409, freshness["freshness_reason"])
    row["_quote_deadline_monotonic"] = time.monotonic() + max(0, 30 - freshness["quote_age_seconds"])
    return bid, ask


def account() -> dict:
    info = call("get_trading_account_info", {})
    acc = (info.get("account") if isinstance(info, dict) else None) or {}
    term = (info.get("terminal") if isinstance(info, dict) else None) or {}
    keep = {k: acc.get(k) for k in ("type", "currency", "balance", "equity", "margin", "margin_free", "margin_level",
                                    "profit", "leverage", "server", "company", "trade_allowed")}
    keep["mcp_trade_allowed"] = term.get("mcp_trade_allowed")
    keep["connected"] = term.get("server_connected")
    keep["read_only"] = acc.get("read_only")
    keep["experts_trade_allowed"] = term.get("experts_trade_allowed")
    login, server, kind = acc.get("login"), acc.get("server"), acc.get("type")
    try:
        login_text = ticket_text(login)
    except ValueError:
        login_text = None
    keep["identity"] = fingerprint([login_text, server, kind]) if login_text and isinstance(server, str) and server and isinstance(kind, str) and kind else None
    keep["identity_available"] = keep["identity"] is not None
    keep["observed_at"] = datetime.now(UTC).isoformat()
    return keep


def first(row: dict, *keys: str) -> Any:
    return next((row[k] for k in keys if row.get(k) not in (None, "")), None)


def ticket_text(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError("ticket must be an exact positive decimal integer")
    text = str(value)
    if not re.fullmatch(r"[0-9]{1,20}", text) or not 0 < int(text) <= UINT64_MAX:
        raise ValueError("ticket must be in the MT5 uint64 range")
    return str(int(text))


def ticket_of(row: dict, *keys: str) -> str | None:
    try:
        return ticket_text(first(row, *keys))
    except ValueError:
        return None


def mcp_ticket(value: Any, schema: dict) -> int | str:
    text = ticket_text(value)
    if schema.get("type") == "string":
        return text
    if int(text) > JSON_SAFE_INTEGER_MAX:
        raise HTTPException(409, "ticket_not_exact_in_mcp_schema: terminal numeric schema cannot safely represent this ticket")
    return int(text)


def norm_position(p: dict) -> dict:
    """One open position in this app's shape. MT5's MCP answers position_id / action / stop_loss / take_profit /
    price_last / create_time; other spellings are accepted too."""
    kind = str(first(p, "action", "type") or "").lower()
    return {"ticket": ticket_of(p, "position_id", "ticket", "position", "identifier"), "symbol": p.get("symbol"),
            "type": "buy" if "buy" in kind or kind == "0" else "sell" if "sell" in kind or kind == "1" else "unknown",
            "volume": num(first(p, "volume", "volume_current", "open_volume")),
            "price_open": num(first(p, "price_open", "open_price")),
            "price_current": num(first(p, "price_last", "price_current")),
            "sl": num(first(p, "stop_loss", "sl")), "tp": num(first(p, "take_profit", "tp")),
            "profit": num(p.get("profit")), "swap": num(p.get("swap")),
            "time": first(p, "create_time", "time", "open_time", "time_open"), "comment": p.get("comment")}


def norm_order(o: dict) -> dict:
    kind = str(first(o, "action", "type", "order_type") or "").lower().replace("order_type_", "")
    return {"ticket": ticket_of(o, "order_id", "ticket", "order", "order_ticket", "position_id"), "symbol": o.get("symbol"),
            "type": kind, "volume": num(first(o, "volume", "volume_current", "volume_initial")),
            "price_open": num(first(o, "price_open", "price", "open_price")),
            "sl": num(first(o, "stop_loss", "sl")), "tp": num(first(o, "take_profit", "tp")),
            "time": first(o, "create_time", "time_setup", "time"), "comment": o.get("comment")}


def norm_closed(p: dict) -> dict:
    kind = str(first(p, "type", "action") or "").lower()
    costs = {"commission": num(first(p, "commission", "commissions")), "swap": num(first(p, "swap", "swaps")),
             "fee": num(first(p, "fee", "fees"))}
    profit = num(p.get("profit"))
    explicit_net = num(first(p, "net_profit", "net_pnl"))
    return {"ticket": ticket_of(p, "position_id", "ticket", "position"), "symbol": p.get("symbol"),
            "type": "buy" if "buy" in kind or kind == "0" else "sell" if "sell" in kind or kind == "1" else "unknown",
            "volume": num(first(p, "close_volume", "open_volume", "volume")),
            "open_price": num(first(p, "open_price", "price_open")), "close_price": num(first(p, "close_price", "price_close")),
            "open_time": first(p, "open_time", "time_open"), "close_time": first(p, "close_time", "time_close"),
            "close_reason": p.get("close_reason"), "profit": profit, "comment": p.get("comment"), **costs,
            "sl": num(first(p, "stop_loss", "sl")), "tp": num(first(p, "take_profit", "tp")),
            "costs_complete": all(v is not None for v in costs.values()), "net_profit": explicit_net,
            "net_profit_verified": explicit_net is not None}


def split_open(value: Any) -> tuple[list, list]:
    """(positions, pending orders) from get_trading_open_positions, in this app's shape."""
    if isinstance(value, dict) and ("positions" in value or "orders" in value):
        pos, ords = list(value.get("positions") or []), list(value.get("orders") or [])
    else:
        pos, ords = mc.rows_of(value), []
    return [norm_position(p) for p in pos], [norm_order(o) for o in ords]


# --- order checks ----------------------------------------------------------------------------------

def check_volume(volume: float, row: dict) -> float:
    s = settings()
    vmin, vmax, step = (num(row.get(k)) for k in ("volume_min", "volume_max", "volume_step"))
    if any(v is None or v <= 0 for v in (vmin, vmax, step)) or num(volume) is None:
        raise HTTPException(409, "volume_spec_missing: cannot validate volume")
    if volume <= 0 or volume < vmin - 1e-9:
        raise HTTPException(400, f"volume {volume} is below the symbol's minimum {vmin}")
    if volume > vmax + 1e-9:
        raise HTTPException(400, f"volume {volume} is above the symbol's maximum {vmax}")
    if volume > float(s["max_volume"]) + 1e-9:
        raise HTTPException(400, f"volume {volume} is above this app's max lot {s['max_volume']} (Settings)")
    steps = round((volume - vmin) / step)
    if abs(vmin + steps * step - volume) > step * 1e-3:
        raise HTTPException(400, f"volume must be a multiple of {step} from {vmin}")
    return round(vmin + steps * step, 8)


# --- lot from risk -------------------------------------------------------------------------------------

_rate_cache: dict[tuple[str, str], tuple[float, float, str]] = {}


def _quote_mid(symbol: str) -> float | None:
    """Mid price of a symbol, showing it in Market Watch first when MT5 has it but streams no quote for it."""
    try:
        row = spec(symbol, fresh=True)
    except HTTPException:
        return None
    try:
        bid, ask = require_quote(row)
    except HTTPException:
        return None
    return (bid + ask) / 2 if bid and ask else None


def ccy_rate(src: str, dst: str, suffix: str, depth: int = 0) -> tuple[float, str]:
    """How many `dst` one `src` is worth, from the terminal's own quotes (direct pair, inverse pair, or via USD)."""
    src, dst = (src or "").upper(), (dst or "").upper()
    if not src or not dst:
        raise HTTPException(409, "the symbol or the account has no currency to convert")
    if src == dst:
        return 1.0, "same currency"
    for sfx in dict.fromkeys((suffix, "")):
        for pair, invert in ((f"{src}{dst}{sfx}", False), (f"{dst}{src}{sfx}", True)):
            try:
                bid, ask = require_quote(spec(pair, fresh=True))
            except HTTPException:
                continue
            if bid and ask:
                # Use the adverse conversion side for a loss, not a mid that understates risk.
                rate = 1 / bid if invert else ask
                return rate, pair
    if depth == 0 and "USD" not in (src, dst):
        a, pa = ccy_rate(src, "USD", suffix, 1)
        b, pb = ccy_rate("USD", dst, suffix, 1)
        return a * b, f"{pa} x {pb}"
    raise HTTPException(409, f"cannot price {src} in {dst}: no {src}{dst} or {dst}{src} quote in this terminal")


def money_per_lot_unit(row: dict, acc_ccy: str) -> tuple[float, float, str]:
    """(account money per 1.0 price move per 1 lot, conversion rate, how) = contract size x profit-currency rate."""
    mode = first(row, "trade_calculation_mode", "calculation_mode", "trade_calc_mode")
    supported = {0, 2, 4, 5, 32, "forex", "forex_no_leverage", "cfd",
                 "cfdleverage", "cfd_leverage", "exchange_stocks"}
    normalized = mode.lower().replace("symbol_calc_mode_", "") if isinstance(mode, str) else mode
    if normalized not in supported:
        raise HTTPException(409, "risk_calc_mode_unsupported: use fixed lot; broker profit calculation is not proven for this symbol")
    cs = num(row.get("contract_size") or row.get("trade_contract_size"))
    if not cs or cs <= 0:
        raise HTTPException(409, "the symbol has no contract size: use a fixed lot")
    name, base, prof = str(row.get("symbol") or ""), str(row.get("currency_base") or ""), str(row.get("currency_profit") or "")
    suffix = name[len(base + prof):] if base and name.upper().startswith((base + prof).upper()) else ""
    rate, how = ccy_rate(prof, acc_ccy, suffix)
    return cs * rate, rate, how


class RiskIn(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")
    mode: Literal["percent", "money"]
    value: float = Field(gt=0)


def lot_for_risk(row: dict, entry: float, sl: float | None, risk: RiskIn, acc: dict) -> dict:
    """The largest lot whose loss at SL is within the risk (percent of balance or account money), on the symbol's
    step, between its minimum and both maximums. Raises when the SL is missing or the minimum lot risks too much."""
    if not sl:
        raise HTTPException(400, "risk sizing needs a stop loss")
    balance = num(acc.get("balance")) or 0
    money = balance * risk.value / 100 if risk.mode == "percent" else risk.value
    if risk.mode == "percent" and risk.value > 10:
        raise HTTPException(400, "risk above 10 % of balance per order is refused here")
    if money <= 0:
        raise HTTPException(409, "balance is 0: cannot size by percent")
    per_unit, rate, how = money_per_lot_unit(row, acc.get("currency") or "")
    distance = abs(entry - sl)
    if distance <= 0:
        raise HTTPException(400, "stop loss equals the entry price")
    loss_per_lot = distance * per_unit
    raw = money / loss_per_lot
    vmin, vmax, step = (num(row.get(k)) for k in ("volume_min", "volume_max", "volume_step"))
    if any(v is None or v <= 0 for v in (vmin, vmax, step)):
        raise HTTPException(409, "volume_spec_missing: cannot safely size risk")
    if raw < vmin - 1e-9:
        raise HTTPException(400, f"risk {money:.2f} {acc.get('currency')} is less than the minimum lot {vmin} would "
                                 f"lose at this SL ({vmin * loss_per_lot:.2f}); widen the risk or tighten the SL")
    lots = vmin + math.floor((raw - vmin) / step + 1e-9) * step
    cap = min(vmax, float(settings()["max_volume"]))
    capped = lots > cap + 1e-9
    if cap < vmin:
        raise HTTPException(409, "app max lot is below the symbol minimum")
    cap_steps = math.floor((cap - vmin) / step + 1e-9)
    lots = round(min(lots, vmin + cap_steps * step), 8)
    return {"volume": lots, "raw": raw, "risk_money": money, "loss_at_sl": lots * loss_per_lot,
            "currency": acc.get("currency"), "money_per_point": per_unit * (num(row.get("point")) or 0),
            "rate": rate, "rate_from": how, "capped": capped, "cap": cap, "balance": balance,
            "account_identity": acc.get("identity"), "risk_basis": "price_distance_excluding_commission_slippage",
            "costs_included": False}


_acc_cache: list = [0.0, {}]


def account_cached() -> dict:
    # Kept as a compatibility name: account data must never survive a terminal/account switch.
    return account()


def check_demo(expected_account: str | None = None) -> dict:
    acc = account()
    if settings()["demo_only"] and acc.get("type") != "demo":
        raise HTTPException(403, f"demo only is on, and MT5 reports a {acc.get('type') or 'unknown'} account. "
                                 "Turn it off in Settings only if you mean to trade real money.")
    if not acc.get("identity"):
        raise HTTPException(409, "account_identity_missing: cannot bind a trade to this account")
    if expected_account is not None and acc["identity"] != expected_account:
        raise HTTPException(409, "account_changed: refresh and confirm the intended account")
    if acc.get("connected") is not True:
        raise HTTPException(409, "terminal_disconnected")
    if acc.get("read_only") is not False or acc.get("trade_allowed") is False:
        raise HTTPException(403, "account_trade_permission_unconfirmed: account must explicitly be writable")
    if acc.get("mcp_trade_allowed") is not True or acc.get("experts_trade_allowed") is not True:
        raise HTTPException(403, "MT5 does not allow trading through MCP: enable it in MT5 (AI Assistant / MCP "
                                 "settings > allow trading) and Algo Trading.")
    return acc


def check_levels(side: str, entry_buy: float, entry_sell: float, sl: float | None, tp: float | None, row: dict) -> None:
    """SL below / TP above the price for a buy, the other way for a sell, and at least the stops level away."""
    point = num(row.get("point")) or 0.0
    gap = (num(row.get("trade_stops_level")) or 0) * point
    if side == "buy":
        if sl is not None and not sl < entry_sell - gap:
            raise HTTPException(400, f"SL {sl} must be below {entry_sell - gap:.10g} for a buy")
        if tp is not None and not tp > entry_buy + gap:
            raise HTTPException(400, f"TP {tp} must be above {entry_buy + gap:.10g} for a buy")
    else:
        if sl is not None and not sl > entry_buy + gap:
            raise HTTPException(400, f"SL {sl} must be above {entry_buy + gap:.10g} for a sell")
        if tp is not None and not tp < entry_sell - gap:
            raise HTTPException(400, f"TP {tp} must be below {entry_sell - gap:.10g} for a sell")


def round_price(x: float | None, row: dict) -> float | None:
    if x is None:
        return None
    raw_digits = num(row.get("digits"))
    if raw_digits is None or raw_digits != int(raw_digits) or not 0 <= raw_digits <= 12 or num(x) is None:
        raise HTTPException(409, "price_spec_invalid")
    digits = int(raw_digits)
    tick = num(first(row, "trade_tick_size", "tick_size"))
    if not tick or tick <= 0:
        tick = num(row.get("point"))
    if not tick or tick <= 0:
        raise HTTPException(409, "tick_size_missing")
    value = Decimal(str(x))
    step = Decimal(str(tick))
    snapped = (value / step).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * step
    return float(snapped.quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP))


def fit_args(tool: str, wanted: dict) -> dict:
    """Map supported schema arguments and reject unsupported requests instead of silently dropping them."""
    schema = client().schemas().get(tool) or {}
    props = schema.get("properties") or {}
    args: dict = {}
    for key, value in wanted.items():
        if value is None:
            continue
        name = key if key in props else next((p for p in props if p.lower() == key.lower()), None)
        if name is None and key == "position_ticket":
            name = next((p for p in props if p in ("ticket", "position")), None)
        if name is None and key == "order_ticket":
            name = next((p for p in props if p in ("ticket", "order")), None)
        if name is None and key == "type" and "order_type" in props:
            name = "order_type"
        if name is None:
            raise HTTPException(409, f"unsupported_argument: {tool} does not support '{key}'")
        if key in {"position_ticket", "order_ticket", "ticket"}:
            value = mcp_ticket(value, props[name])
        enum = props[name].get("enum")
        if enum and isinstance(value, str):
            norm = lambda s: re.sub(r"[^a-z]", "", str(s).lower()).replace("ordertype", "")
            value = next((e for e in enum if norm(e) == norm(value)), value)
            if value not in enum:
                raise HTTPException(400, f"{tool}: '{key}' must be one of {enum}")
        args[name] = value
    missing = [r for r in schema.get("required") or [] if r not in args]
    if missing:
        raise HTTPException(400, f"{tool} needs {missing}; the app could not fill them")
    return args


def execution_store() -> ExecutionStore:
    return ExecutionStore(HOME / "execution.sqlite3")


def _same_account(expected: str) -> dict:
    acc = account()
    if not expected or acc.get("identity") != expected:
        raise HTTPException(409, "account_changed: execution evidence belongs to another account")
    return acc


def _request_comment(request_id: str, text: str | None) -> str:
    # Persisted in the intent before dispatch. Broker comments correlate an interrupted request;
    # they do not by themselves prove a fill (account, side, volume and time are checked too).
    tag = "MT" + hashlib.sha256(request_id.encode()).hexdigest()[:16]
    return (tag + " " + _comment(text))[:24]


def _matches_creation(row: dict, payload: dict, ticket: str | None) -> bool:
    before = payload["what"]
    opened = parse_time(first(row, "time", "open_time"))
    start = parse_time(payload.get("broker_started"))
    return (row.get("symbol") == before.get("symbol")
            and str(row.get("type", "")).startswith(before.get("side", "invalid"))
            and num(row.get("volume")) is not None
            and abs(row["volume"] - before["volume"]) < 1e-8
            and row.get("comment") == payload["args"].get("comment")
            and opened is not None and start is not None
            and opened.replace(tzinfo=None) >= start.replace(tzinfo=None) - timedelta(seconds=2)
            and (ticket is None or row.get("ticket") == ticket))


def reconcile_execution(record: dict) -> dict:
    """Read broker evidence only. Missing evidence never authorizes another dispatch."""
    receipt, payload = dict(record["receipt"]), record["payload"]
    if receipt.get("verified") is True or receipt.get("execution_state") == "rejected":
        return receipt
    try:
        _same_account(record["account"])
        positions, orders = split_open(call("get_trading_open_positions", {}))
        kind = payload["what"]["kind"]
        target = payload["what"].get("target")
        known_tickets = receipt.get("tickets") or {}
        creation_ticket = (known_tickets.get("position") or known_tickets.get("position_ticket") or receipt.get("ticket")) if kind == "market" else receipt.get("ticket")
        matched = []
        evidence = None
        # Positive filled ACKs still require exact broker read-back. Netting or partial
        # executions that cannot be uniquely correlated stay unresolved.
        if kind in {"market", "pending"} and receipt.get("execution_state") != "partial":
            candidates = positions if kind == "market" else orders
            matched = [p for p in candidates if _matches_creation(p, payload, creation_ticket)]
            if len(matched) == 1:
                evidence = {"source": "open_positions" if kind == "market" else "open_orders", "row": matched[0]}
        elif kind in {"modify", "modify-order"}:
            candidates = positions if kind == "modify" else orders
            current = next((p for p in candidates if p["ticket"] == target and p["symbol"] == payload["what"]["symbol"]), None)
            expected = payload["what"].get("protection", payload["what"]["changed"])
            if current and all(num(current.get(k)) is not None and abs(current[k] - value) < 1e-9 for k, value in expected.items()):
                evidence = {"source": "open_positions" if kind == "modify" else "open_orders", "row": current}
        if evidence is None and kind in {"market", "close", "delete", "pending"}:
            now = server_now()
            start = parse_time(payload["broker_started"])
            args = {"datetime_from": (start - timedelta(minutes=1)).isoformat(timespec="seconds"),
                    "datetime_to": (now + timedelta(minutes=1)).isoformat(timespec="seconds")}
            if kind in {"market", "close"}:
                closed = [norm_closed(p) for p in mc.rows_of(call("get_trading_history_positions", args))]
                if kind == "market" and receipt.get("execution_state") != "partial":
                    matched = [p for p in closed if _matches_creation(p, payload, creation_ticket)]
                elif kind == "close" and not any(p["ticket"] == target for p in positions):
                    matched = [p for p in closed if p["ticket"] == target and p["symbol"] == payload["what"]["symbol"]
                               and p["volume"] is not None and abs(p["volume"] - payload["what"]["volume"]) < 1e-8
                               and parse_time(p.get("close_time")) is not None
                               and parse_time(p["close_time"]).replace(tzinfo=None) >= start.replace(tzinfo=None) - timedelta(seconds=2)]
                if len(matched) == 1:
                    evidence = {"source": "closed_positions", "row": matched[0]}
            elif kind == "delete" and not any(o["ticket"] == target for o in orders):
                history_rows = mc.rows_of(call("get_trading_history_orders", args))
                matched = [o for o in history_rows if ticket_of(o, "order_id", "ticket", "order") == target
                           and o.get("symbol") == payload["what"]["symbol"]
                           and str(first(o, "state", "status") or "").lower() in {"canceled", "cancelled", "order_state_canceled", "2"}
                           and parse_time(first(o, "time_done", "close_time", "done_time")) is not None
                           and parse_time(first(o, "time_done", "close_time", "done_time")).replace(tzinfo=None) >= start.replace(tzinfo=None) - timedelta(seconds=2)]
                if len(matched) == 1:
                    evidence = {"source": "order_history", "ticket": target, "state": "canceled"}
            if evidence is None and kind in {"market", "pending"}:
                history_rows = mc.rows_of(call("get_trading_history_orders", args))
                order_ticket = known_tickets.get("order") or known_tickets.get("order_ticket") or receipt.get("ticket")
                # An order's identity and a position's identity are different types. Only
                # an explicit broker order->position link can reconcile differing values.
                linked = [o for o in history_rows
                          if order_ticket is not None and ticket_of(o, "order_id", "ticket", "order") == order_ticket
                          and o.get("symbol") == payload["what"]["symbol"]
                          and o.get("comment") == payload["args"].get("comment")
                          and str(first(o, "state", "status") or "").lower() in {"filled", "order_state_filled", "4"}
                          and num(o.get("volume_initial")) == payload["what"]["volume"]
                          and num(o.get("volume_current")) == 0]
                if len(linked) == 1:
                    position_ticket = ticket_of(linked[0], "position_id", "position", "position_ticket")
                    if position_ticket is not None:
                        completed_positions = positions
                        if kind == "pending":
                            completed_positions = positions + [norm_closed(p) for p in mc.rows_of(call("get_trading_history_positions", args))]
                        else:
                            completed_positions = positions + closed
                        exact = [p for p in completed_positions if _matches_creation(p, payload, position_ticket)]
                        if len(exact) == 1:
                            evidence = {"source": "filled_order_and_position", "row": exact[0], "order_ticket": order_ticket,
                                        "position_ticket": position_ticket}
        _same_account(record["account"])
        if evidence:
            protection_ok = True
            if kind in {"market", "pending"}:
                filled_row = evidence.get("row", {})
                protection_ok = all(num(filled_row.get(k)) is not None and abs(filled_row[k] - (payload["args"].get(k) or 0)) < 1e-8
                                    for k in ("sl", "tp"))
            if protection_ok or evidence["source"] == "closed_positions" or evidence.get("row", {}).get("close_time"):
                receipt.update(ok=True, verified=True, execution_state="completed", evidence=evidence,
                               protection_verified=protection_ok,
                               ticket=receipt.get("ticket") or target or evidence.get("row", {}).get("ticket"), reason_code="broker_readback_verified")
            else:
                receipt.update(ok=False, verified=False, execution_state="unknown", fill_verified=True,
                               protection_verified=False, evidence=evidence, reason_code="execution_protection_mismatch")
        else:
            receipt["reason_code"] = "broker_evidence_not_yet_sufficient"
    except (HTTPException, mc.McpError, ValueError, TypeError, KeyError) as exc:
        receipt["reason_code"] = "reconciliation_unavailable"
        receipt["reconciliation_error"] = str(exc.detail if isinstance(exc, HTTPException) else exc)[:300]
    return execution_store().save(record["request_id"], receipt)


def execute_intent(body, kind: str, prepare) -> dict:
    """Reserve exactly once, dispatch at most once, retain uncertain outcomes across restarts."""
    store = execution_store()
    digest = fingerprint({"route": kind, "body": body.model_dump(exclude={"request_id"})})
    with _execution_lock:
        old = store.get(body.request_id)
        if old:
            if old["account"] != body.expected_account or old["fingerprint"] != digest:
                raise HTTPException(409, {"detail": "request_id_conflict", "request_id": body.request_id,
                                          "execution_state": "unknown", "verified": False, "dispatched": None})
            # Return the original receipt without checking whether its position still exists.
            return {**old["receipt"], "replayed": True}
        try:
            acc = check_demo(body.expected_account)
            pending = store.pending(acc["identity"])
            if pending:
                raise HTTPException(409, {"detail": "execution_unresolved", "request_id": body.request_id,
                                          "execution_state": "unknown", "verified": False, "dispatched": False,
                                          "blocking_request_id": pending[0]["request_id"]})
            prepared_at = time.monotonic()
            tool, args, what = prepare(acc)
            started = server_now().isoformat()
            payload = {"tool": tool, "args": args, "what": what, "broker_started": started}
            record, reserved = store.reserve(body.request_id, acc["identity"], digest, payload)
            if not reserved:
                return {**record["receipt"], "replayed": True}
        except HTTPException as exc:
            if isinstance(exc.detail, dict):
                raise
            raise HTTPException(exc.status_code, {"detail": exc.detail, "request_id": body.request_id,
                                                  "execution_state": "rejected", "verified": True, "dispatched": False}) from None
        except IntentConflict as exc:
            raise HTTPException(409, {"detail": str(exc), "request_id": body.request_id,
                                      "execution_state": "unknown", "verified": False, "dispatched": False}) from None
        receipt = dict(record["receipt"])
        receipt.update({k: what[k] for k in ("volume", "sized", "pending_kind") if k in what})
        try:
            check_demo(body.expected_account)  # account and permissions immediately before the only dispatch
            if time.monotonic() > min(prepared_at + 5, what.get("quote_deadline_monotonic", float("inf"))):
                raise HTTPException(409, "prepared_request_expired: quote/risk preflight expired before dispatch")
        except HTTPException as exc:
            return store.save(body.request_id, {**receipt, "execution_state": "rejected", "verified": True,
                                                "dispatched": False, "reason_code": str(exc.detail), "ok": False})
        try:
            result = mc.classify_outcome(client().call(tool, args), tool=tool)
            receipt.update(ok=result["accepted"], execution_state=result["state"], ticket=result["ticket"],
                           reply=result["reply"], retcode=result.get("retcode"), reason_code=result["reason_code"],
                           verified=result["state"] == "rejected", dispatched=True)
            if result.get("tickets"):
                receipt["tickets"] = result["tickets"]
        except mc.McpError as exc:
            uncertain = getattr(exc, "dispatch_uncertain", True)
            receipt.update(ok=False, execution_state="unknown" if uncertain else "rejected", verified=not uncertain,
                           dispatched=uncertain, reason_code=getattr(exc, "reason_code", "transport_error"), reply={"error": str(exc)})
        except Exception:
            # Unexpected decode/protocol errors after dispatch are also ambiguous.
            receipt.update(ok=False, execution_state="unknown", verified=False, dispatched=True,
                           reason_code="unexpected_dispatch_error", reply=None)
        try:
            _same_account(body.expected_account)
        except HTTPException:
            receipt.update(ok=False, execution_state="unknown", verified=False, reason_code="account_changed_during_dispatch")
        receipt = store.save(body.request_id, receipt)
        record["receipt"] = receipt
        receipt = reconcile_execution(record)
        try:
            journal({"tool": tool, "args": args, **what, **receipt})
        except (OSError, ValueError):
            receipt["journal_warning"] = "journal_write_failed; durable execution receipt retained"
        _spec_cache.clear()
        return receipt


@app.get("/api/execution/{request_id}")
def execution_view(request_id: str) -> dict:
    with _execution_lock:
        record = execution_store().get(request_id)
        if record is None:
            raise HTTPException(404, {"detail": "intent_not_found", "request_id": request_id,
                                      "execution_state": "unknown", "verified": False, "dispatched": None})
        _same_account(record["account"])
        return reconcile_execution(record)


# --- API: status, settings, key --------------------------------------------------------------------

class KeyIn(BaseModel):
    key: str = Field(min_length=8, max_length=400)


class SettingsIn(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")
    url: str | None = None
    demo_only: bool | None = None
    max_volume: float | None = Field(default=None, gt=0, le=1000)
    magic: int | None = Field(default=None, ge=0, le=2**31 - 1)
    comment: str | None = Field(default=None, max_length=24)


@app.get("/api/status")
def status() -> dict:
    out: dict = {"key": mc.key_status(), "settings": settings(), "connected": False,
                 "trading_ready": False, "blocked_reason": "connection_unavailable",
                 "execution": {"pending": [], "blocked": False}, "capabilities": {}}
    try:
        c = client()
        out["account"] = account()
        out["server"] = c.server
        out["connected"] = out["account"].get("connected") is True
        schemas = c.schemas()
        out["tools"] = sorted(schemas)
        out["capabilities"] = {name: tool in schemas for name, tool in {
            "market": "trade_send_market_order", "pending": "trade_send_pending_order", "modify": "trade_modify_sl_tp",
            "close": "trade_close_single_position", "delete": "trade_delete_order"}.items()}
        # This adapter does not silently simulate unsupported features.
        out["capabilities"].update(partial_close=False, magic=False, risk_sizing=True,
                                    risk_sizing_scope="supported_linear_contracts_only",
                                    account_binding="actual_login_server_type", durable_idempotency=True)
        if out["account"].get("identity"):
            pending = execution_store().pending(out["account"]["identity"])
            out["execution"] = {"pending": [p["receipt"] for p in pending], "blocked": bool(pending)}
        clock, metadata = broker_clock()
        out["server_time"] = clock.isoformat(timespec="seconds")
        out["clock"] = metadata
        check_demo(out["account"].get("identity"))
        out["blocked_reason"] = "execution_unresolved" if out["execution"]["blocked"] else None
        out["trading_ready"] = out["blocked_reason"] is None
    except HTTPException as exc:
        out["error"] = exc.detail
        out["blocked_reason"] = exc.detail
    except (mc.BadUrl, mc.McpError) as exc:
        out["error"] = str(exc)
        out["blocked_reason"] = str(exc)
    return out


@app.post("/api/key")
def set_key(body: KeyIn) -> dict:
    with _execution_lock:
        try:
            mc.store_token(body.key)
        except ValueError:
            raise HTTPException(400, "invalid MCP key") from None
        if _client:
            _client.reset()
        _spec_cache.clear()
    return status()


class ResetIn(BaseModel):
    all_settings: bool = False       # also max lot, magic, comment and demo only back to their defaults


@app.post("/api/reset")
def reset(body: ResetIn) -> dict:
    """Disconnect from the MT5 MCP server: end the session, delete this app's saved key, server URL back to the
    default. Nothing in MT5 changes (open positions and orders stay); the web app's key is not touched."""
    global _client
    with _execution_lock:
        with _client_lock:
            if _client:
                _client.reset()
            _client = None
        _spec_cache.clear()
        removed = mc.forget_token()
        if body.all_settings:
            save_settings(DEFAULTS)
        else:
            save_settings({"url": DEFAULTS["url"]})
    journal({"kind": "reset", "tool": "/api/reset", "ok": True,
             "reply": {"comment": f"key removed: {removed}; settings reset: {body.all_settings}"}})
    out = {"key_removed": removed, "settings": settings(), "key": mc.key_status()}
    if out["key"]["set"]:
        out["note"] = "MT5_MCP_TOKEN is set in the environment, so a key is still in use until it is unset."
    return out


@app.post("/api/settings")
def set_settings(body: SettingsIn) -> dict:
    values = body.model_dump()
    if values.get("url"):
        try:
            values["url"] = mc.check_url(values["url"])
        except mc.BadUrl as exc:
            raise HTTPException(400, str(exc)) from None
    if values.get("magic") not in (None, 0):
        raise HTTPException(409, "magic_unsupported: this MCP adapter cannot preserve nonzero magic")
    with _execution_lock:
        saved = save_settings(values)
        if _client:
            _client.reset()
        _spec_cache.clear()
    return saved


@app.get("/api/schema/{tool}")
def tool_schema(tool: str) -> dict:
    if tool not in mc.ALLOWED:
        raise HTTPException(404, "not an allowed tool")
    return client().schemas().get(tool) or {}


# --- API: market data ------------------------------------------------------------------------------

def symbol_view(r: dict) -> dict:
    return {"symbol": r.get("symbol") or r.get("name"), "description": r.get("description"),
            "bid": num(r.get("bid")), "ask": num(r.get("ask")), "digits": r.get("digits"), "point": num(r.get("point")),
            "spread": r.get("spread"), "time": first(r, "update_time", "time"), "volume_min": num(r.get("volume_min")),
            "volume_max": num(r.get("volume_max")), "volume_step": num(r.get("volume_step")),
            "contract_size": num(r.get("contract_size") or r.get("trade_contract_size")),
            "stops_level": r.get("trade_stops_level"), "currency_profit": r.get("currency_profit"),
            "change": num(r.get("price_change") or r.get("daily_change")), "trade_mode": r.get("trade_mode"),
            "tick_size": num(first(r, "trade_tick_size", "tick_size")) or num(r.get("point")),
            "calculation_mode": first(r, "trade_calculation_mode", "calculation_mode", "trade_calc_mode")}


@app.get("/api/symbols")
def symbols() -> list:
    rows = mc.rows_of(call("get_marketwatch_symbols", {"limit": 1000}))
    return [symbol_view(r) for r in rows]


@app.get("/api/quote/{symbol}")
def quote(symbol: str) -> dict:
    acc = account()
    row = spec(symbol, fresh=True)
    out = {**symbol_view(row), **quote_freshness(row), "account_identity": acc.get("identity")}
    _same_account(acc.get("identity"))
    return out


@app.get("/api/candles/{symbol}")
def candles(symbol: str, tf: str = "M15", bars: int = 400, since: int | None = None, closed_only: bool = False) -> dict:
    symbol = plain_symbol(symbol)
    if tf not in TF_MIN:
        raise HTTPException(400, f"timeframe must be one of {list(TF_MIN)}")
    bars = max(20, min(int(bars), 3000))
    acc = account()
    now, clock = broker_clock()
    end = now + timedelta(days=1)
    if since:
        start = datetime.fromtimestamp(since, UTC).replace(tzinfo=None) - timedelta(minutes=TF_MIN[tf])
    else:
        span = timedelta(minutes=TF_MIN[tf] * bars * 1.5) + timedelta(days=3 if TF_MIN[tf] < 1440 else 10)
        start = end - span
    reply = call("get_chart_history", {"symbol": symbol, "period": tf,
                                       "datetime_from": start.isoformat(timespec="seconds"),
                                       "datetime_to": end.isoformat(timespec="seconds")})
    out = []
    for r in mc.rows_of(reply):
        t = parse_time(r.get("time"))
        o, h, lo, c = (num(r.get(k)) for k in ("open", "high", "low", "close"))
        if not (t and None not in (o, h, lo, c) and lo <= min(o, c) <= max(o, c) <= h):
            raise HTTPException(502, "malformed_candle: cannot certify this series")
        if t:
            t = t.replace(tzinfo=None)
            if tf == "MN1":
                closed_at = t.replace(year=t.year + (t.month == 12), month=1 if t.month == 12 else t.month + 1, day=1)
            else:
                closed_at = t + timedelta(minutes=TF_MIN[tf])
            closed = closed_at <= now
            if t > now or (closed_only and not closed):
                continue
            out.append({"time": epoch(t), "open": o, "high": h, "low": lo, "close": c,
                        "volume": num(r.get("tick_volume") or r.get("volume")) or 0, "closed": closed,
                        "broker_open_time": t.isoformat(), "broker_close_time": closed_at.isoformat()})
    out.sort(key=lambda b: b["time"])
    dedup = {}
    for bar in out:
        if bar["time"] in dedup and dedup[bar["time"]] != bar:
            raise HTTPException(502, "conflicting_candle_timestamp: refusing ambiguous OHLC")
        dedup[bar["time"]] = bar
    bars_out = list(dedup.values())[-bars:] if not since else list(dedup.values())
    _same_account(acc.get("identity"))
    return {"symbol": symbol, "tf": tf, "bars": bars_out, "account_identity": acc.get("identity"),
            "closed_only": closed_only, "clock": clock, "time_domain": "broker_wall_clock_encoded_as_utc"}


@app.get("/api/account")
def account_view() -> dict:
    return account()


@app.get("/api/open")
def open_trades() -> dict:
    acc = account()
    positions, orders = split_open(call("get_trading_open_positions", {}))
    _same_account(acc.get("identity"))
    return {"positions": positions, "orders": orders, "account_identity": acc.get("identity")}


@app.get("/api/history")
def history(days: int = 7) -> dict:
    acc = account()
    now = server_now()
    args = {"datetime_from": (now - timedelta(days=max(1, min(days, 90)))).isoformat(timespec="seconds"),
            "datetime_to": (now + timedelta(days=1)).isoformat(timespec="seconds")}
    rows = [norm_closed(r) for r in mc.rows_of(call("get_trading_history_positions", args))]
    rows.sort(key=lambda r: str(r.get("close_time") or ""), reverse=True)
    _same_account(acc.get("identity"))
    return {"positions": rows[:300], "account_identity": acc.get("identity"), "count": min(len(rows), 300),
            "available_count": len(rows), "truncated": len(rows) > 300, "has_more": len(rows) > 300,
            "requested_days": max(1, min(days, 90)), "coverage": "broker_reply_for_requested_range"}


@app.get("/api/journal")
def journal_view(limit: int = 100) -> list:
    try:
        lines = JOURNAL.read_text(encoding="utf-8").splitlines()[-max(1, min(limit, 1000)):]
    except OSError:
        return []
    out = []
    for line in reversed(lines):
        try:
            if line.strip():
                out.append(json.loads(line))
        except ValueError:
            out.append({"ok": False, "kind": "journal_integrity", "error": "unreadable journal row"})
    return out


@app.get("/api/diagnostics/{symbol}")
def diagnostics(symbol: str) -> dict:
    """Allowlisted metadata only: never raw account identity, names, tokens or tool replies."""
    raw = call("get_trading_account_info", {})
    row = spec(symbol, fresh=True)
    return {"account_fields": sorted((raw.get("account") or {}).keys()),
            "terminal_fields": sorted((raw.get("terminal") or {}).keys()),
            "symbol_fields": sorted(row.keys()), "clock": broker_clock()[1],
            "quote": quote_freshness(row), "calculation_mode": first(row, "trade_calculation_mode", "calculation_mode"),
            "schema_tools": sorted(client().schemas()), "identity_available": bool(account().get("identity"))}


# --- API: orders -------------------------------------------------------------------------------------

class MutationIn(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")
    request_id: str = Field(min_length=8, max_length=80, pattern=r"^[A-Za-z0-9_.:-]+$")
    expected_account: str = Field(pattern=r"^[a-f0-9]{64}$")


class TicketMutationIn(MutationIn):
    ticket: str

    @field_validator("ticket", mode="before")
    @classmethod
    def exact_ticket(cls, value):
        return ticket_text(value)


class MarketIn(MutationIn):
    symbol: str
    side: Literal["buy", "sell"]
    volume: float | None = Field(default=None, gt=0)      # fixed lot, or
    risk: RiskIn | None = None                            # lot computed here from the risk and the SL at send time
    sl: float | None = Field(default=None, ge=0)
    tp: float | None = Field(default=None, ge=0)
    comment: str | None = Field(default=None, max_length=24)


def order_volume(body: MarketIn, row: dict, entry: float, sl: float | None, acc: dict) -> tuple[float, dict | None]:
    if body.risk is not None and body.volume is not None:
        raise HTTPException(400, "choose a fixed volume or risk sizing, not both")
    if body.risk:
        sized = lot_for_risk(row, entry, sl, body.risk, acc)
        return check_volume(sized["volume"], row), sized
    if not body.volume:
        raise HTTPException(400, "give a volume or a risk")
    return check_volume(body.volume, row), None


class SizeIn(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")
    symbol: str
    side: Literal["buy", "sell"]
    sl: float = Field(gt=0)
    price: float | None = Field(default=None, gt=0)       # pending price; market uses the live ask / bid
    risk: RiskIn


@app.post("/api/size")
def size(body: SizeIn) -> dict:
    """Preview of the lot a risk would give (the order endpoints compute it again when sending)."""
    acc = account()
    row = spec(body.symbol, fresh=True)
    bid, ask = require_quote(row)
    entry = body.price or (ask if body.side == "buy" else bid)
    if not entry:
        raise HTTPException(409, f"{body.symbol} has no live quote")
    sl = round_price(body.sl, row)
    check_levels(body.side, entry, entry, sl, None, row)
    sized = lot_for_risk(row, entry, sl, body.risk, acc)
    _same_account(acc.get("identity"))
    return {"entry": entry, **sized}


class PendingIn(MarketIn):
    """Buy or sell at `price`. Limit or Stop is chosen here from the live quote at send time;
    `kind`, when given, must agree with it."""
    side: Literal["buy", "sell"] | None = None
    kind: Literal["buy_limit", "sell_limit", "buy_stop", "sell_stop"] | None = None
    price: float = Field(gt=0)


def pending_kind(side: str, price: float, bid: float, ask: float) -> str:
    """Buy below the ask = buy_limit, above = buy_stop; sell above the bid = sell_limit, below = sell_stop."""
    ref = ask if side == "buy" else bid
    if price == ref:
        raise HTTPException(400, f"pending price {price} equals the market ({'ask' if side == 'buy' else 'bid'}); "
                                 "move it above or below")
    below = price < ref
    return f"{side}_{'limit' if below == (side == 'buy') else 'stop'}"


class ModifyIn(TicketMutationIn):
    symbol: str
    sl: float | None = Field(default=None, ge=0)
    tp: float | None = Field(default=None, ge=0)


class CloseIn(TicketMutationIn):
    symbol: str
    volume: float | None = Field(default=None, gt=0)


class DeleteIn(TicketMutationIn):
    symbol: str | None = None


def _comment(text: str | None) -> str:
    return (text if text is not None else settings()["comment"])[:24]


@app.post("/api/order/market")
def order_market(body: MarketIn) -> dict:
    def prepare(acc):
        row = spec(body.symbol, fresh=True)
        bid, ask = require_quote(row)
        check_symbol_permission(row, body.side)
        sl, tp = round_price(body.sl, row), round_price(body.tp, row)
        check_levels(body.side, ask, bid, sl or None, tp or None, row)
        volume, sized = order_volume(body, row, ask if body.side == "buy" else bid, sl, acc)
        tool = "trade_send_market_order"
        args = fit_args(tool, {"symbol": row.get("symbol") or body.symbol, "type": body.side,
                              "volume": volume, "sl": sl, "tp": tp,
                              "comment": _request_comment(body.request_id, body.comment), "magic": settings()["magic"] or None})
        return tool, args, {"kind": "market", "symbol": body.symbol, "side": body.side,
                            "bid": bid, "ask": ask, "volume": volume, "sized": sized,
                            "quote_deadline_monotonic": row["_quote_deadline_monotonic"]}
    return execute_intent(body, "market", prepare)


@app.post("/api/order/pending")
def order_pending(body: PendingIn) -> dict:
    def prepare(acc):
        row = spec(body.symbol, fresh=True)
        bid, ask = require_quote(row)
        price = round_price(body.price, row)
        side = body.side or (body.kind.split("_")[0] if body.kind else None)
        if side not in ("buy", "sell"):
            raise HTTPException(400, "side (buy or sell) is required")
        check_symbol_permission(row, side)
        kind = pending_kind(side, price, bid, ask)
        if body.kind and body.kind != kind:
            raise HTTPException(400, "pending kind does not match the requested price and current market")
        gap = (num(row.get("trade_stops_level")) or 0) * (num(row.get("point")) or 0)
        if gap and abs(price - (ask if side == "buy" else bid)) < gap:
            raise HTTPException(400, "pending price is inside the broker stops level")
        sl, tp = round_price(body.sl, row), round_price(body.tp, row)
        check_levels(side, price, price, sl or None, tp or None, row)
        volume, sized = order_volume(body, row, price, sl, acc)
        tool = "trade_send_pending_order"
        args = fit_args(tool, {"symbol": row.get("symbol") or body.symbol, "type": kind,
                              "volume": volume, "price": price, "sl": sl, "tp": tp,
                              "comment": _request_comment(body.request_id, body.comment), "magic": settings()["magic"] or None})
        return tool, args, {"kind": "pending", "pending_kind": kind, "symbol": body.symbol, "side": side,
                            "bid": bid, "ask": ask, "volume": volume, "sized": sized,
                            "quote_deadline_monotonic": row["_quote_deadline_monotonic"]}
    return execute_intent(body, "pending", prepare)


def _find_position(ticket: str) -> dict:
    positions, _ = split_open(call("get_trading_open_positions", {}))
    for p in positions:
        if p["ticket"] == ticket:
            return p
    raise HTTPException(404, f"no open position #{ticket} (it may have closed already)")


@app.post("/api/position/modify")
def position_modify(body: ModifyIn) -> dict:
    """Omitted/null levels KEEP their current values; only explicit zero removes a level."""
    return _modify(body, False)


@app.post("/api/position/close")
def position_close(body: CloseIn) -> dict:
    def prepare(acc):
        if body.volume is not None:
            raise HTTPException(409, "partial_close_unsupported: this adapter only supports full-position close")
        pos = _find_position(body.ticket)
        _target_symbol(body.symbol, pos)
        row = spec(body.symbol, fresh=True)
        require_quote(row)
        tool = "trade_close_single_position"
        args = fit_args(tool, {"symbol": body.symbol, "position_ticket": body.ticket})
        return tool, args, {"kind": "close", "target": body.ticket, "symbol": body.symbol, "volume": pos["volume"],
                            "quote_deadline_monotonic": row["_quote_deadline_monotonic"]}
    return execute_intent(body, "close", prepare)


@app.post("/api/order/modify")
def order_modify(body: ModifyIn) -> dict:
    return _modify(body, True)


@app.post("/api/order/delete")
def order_delete(body: DeleteIn) -> dict:
    def prepare(acc):
        target = _find_order(body.ticket)
        if body.symbol is not None:
            _target_symbol(body.symbol, target)
        tool = "trade_delete_order"
        args = fit_args(tool, {"order_ticket": body.ticket, "symbol": target["symbol"]})
        return tool, args, {"kind": "delete", "target": body.ticket, "symbol": target["symbol"]}
    return execute_intent(body, "delete", prepare)


def check_symbol_permission(row: dict, side: str) -> None:
    mode = row.get("trade_mode")
    mode = str(mode).lower().replace("symbol_trade_mode_", "")
    allowed = {"4", "full"} | ({"1", "longonly", "long_only"} if side == "buy" else {"2", "shortonly", "short_only"})
    if mode not in allowed:
        raise HTTPException(409, "symbol_trade_permission_unconfirmed: symbol cannot open this side")
    if settings()["magic"] != 0:
        raise HTTPException(409, "magic_unsupported")


def _target_symbol(symbol: str, target: dict) -> None:
    if plain_symbol(symbol) != target.get("symbol"):
        raise HTTPException(409, "ticket_symbol_mismatch")


def _find_order(ticket: str) -> dict:
    _, orders = split_open(call("get_trading_open_positions", {}))
    target = next((o for o in orders if o["ticket"] == ticket), None)
    if target is None:
        raise HTTPException(404, "pending order not found")
    return target


def _modify(body: ModifyIn, pending: bool) -> dict:
    def prepare(acc):
        target = _find_order(body.ticket) if pending else _find_position(body.ticket)
        _target_symbol(body.symbol, target)
        row = spec(body.symbol, fresh=True)
        bid, ask = require_quote(row)
        changes = {}
        if any(target.get(k) is None for k in ("sl", "tp")):
            raise HTTPException(409, "target_protection_missing: cannot preserve unknown SL/TP")
        for key in ("sl", "tp"):
            value = getattr(body, key)
            if value is not None:
                value = round_price(value, row)
                if abs(value - target[key]) > 1e-9:
                    changes[key] = value
        if not changes:
            raise HTTPException(400, "no SL/TP change requested; null and omitted fields keep their values")
        if "buy" in target["type"]:
            side = "buy"
        elif "sell" in target["type"]:
            side = "sell"
        else:
            raise HTTPException(409, "target_side_unknown")
        price = target["price_open"] if pending else bid if side == "buy" else ask
        if price is None:
            raise HTTPException(409, "target_price_missing")
        check_levels(side, price, price, changes.get("sl") or None, changes.get("tp") or None, row)
        # Freeze levels are also price distances, not point counts.
        freeze = (num(row.get("trade_freeze_level")) or 0) * (num(row.get("point")) or 0)
        if freeze and any(v and abs(v - price) <= freeze for v in changes.values()):
            raise HTTPException(409, "modify_inside_broker_freeze_level")
        tool = "trade_modify_sl_tp"
        args = fit_args(tool, {"symbol": body.symbol, "order_ticket" if pending else "position_ticket": body.ticket, **changes})
        return tool, args, {"kind": "modify-order" if pending else "modify", "target": body.ticket,
                            "symbol": body.symbol, "changed": changes,
                            "protection": {"sl": changes.get("sl", target["sl"]), "tp": changes.get("tp", target["tp"])},
                            "quote_deadline_monotonic": row["_quote_deadline_monotonic"]}
    return execute_intent(body, "modify-order" if pending else "modify", prepare)


# --- page ----------------------------------------------------------------------------------------------

@app.get("/")
def page() -> FileResponse:
    return FileResponse(HERE / "index.html", headers={"Cache-Control": "no-store"})


from web_security import install_web_security
install_web_security(app, HERE)


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")
