"""Robinhood 0DTE take-action executor.

Run with no arguments to start the MCP server (for an MCP client such as Claude Desktop).
Run from a terminal against a commands file:

    python3 scripts/robinhood_executor.py --dry-run          # read-only: logs in, quotes, places NO orders
    python3 scripts/robinhood_executor.py --paper --take-action      # your Take Action engine on the 12-ticker watchlist, NO orders
    python3 scripts/robinhood_executor.py --setup-phone              # create the private ntfy topics for phone approvals
    python3 scripts/robinhood_executor.py --check-live               # login + account + phone round trip, NO orders
    python3 scripts/robinhood_executor.py --live --take-action --tickers TSLA   # REAL orders, each approved on your phone
    python3 scripts/robinhood_executor.py --report       # report page every 30 s in market hours (5 min outside), 8:30 AM-5 PM ET, NO orders
    python3 scripts/robinhood_executor.py --paper --watch TSLA SPY   # starter-rules paper trading (ADX/VWAP/EMA/volume), NO orders
    python3 scripts/robinhood_executor.py --paper            # paper trading from a commands file, NO orders
    python3 scripts/robinhood_executor.py --live             # places real orders
    python3 scripts/robinhood_executor.py --dry-run --commands signals/latest_commands.json --tickers SPY QQQ --qty 1

Dry-run does everything a live run does (login, spot price, trigger check, 0DTE contract
lookup, quotes, order prices) except submit or cancel orders, then exits (one snapshot).

Paper mode never calls any order function. It watches the commands until the cutoff / market
close, simulates entry at the ask and exit at the bid using live quotes, prints running
commentary, writes logs/paper_<date>.jsonl, and ends with a P&L summary.
"""

import argparse
from pathlib import Path
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

import pyotp
import robin_stocks.robinhood as rh

# NETWORK TIMEOUT (user, Dec 28 2026: report page stopped at 09:35:01 and never updated): robin_stocks sends every
# request without a timeout, so one stalled connection froze the whole loop. Every Robinhood request now gives up after
# REQUEST_TIMEOUT_S; the caller's error handling logs it and the next poll retries.
REQUEST_TIMEOUT_S = 20


def _add_request_timeout(sess, seconds: float = REQUEST_TIMEOUT_S) -> None:
    if getattr(sess, "_tt_timeout", False):
        return
    orig = sess.request

    def request(method, url, *a, **kw):
        if kw.get("timeout") is None:
            kw["timeout"] = seconds
        return orig(method, url, *a, **kw)

    sess.request = request
    sess._tt_timeout = True


try:
    from robin_stocks.robinhood import helper as _rh_helper
    _add_request_timeout(_rh_helper.SESSION)
except Exception:   # never block startup over this
    pass
from mcp.server.fastmcp import FastMCP  # requires mcp<2

import ta_signals as ta

EST = ZoneInfo("America/New_York")
mcp = FastMCP("robinhood-0dte-take-action")

# Order handling tunables
ENTRY_FILL_TIMEOUT_S = 10      # how long to wait for the entry limit to fill before cancelling
EXIT_FILL_TIMEOUT_S = 5        # how long to wait on each exit attempt before re-pricing
EXIT_MAX_ATTEMPTS = 6          # exit re-price attempts before giving up and reporting loudly
EXIT_STEP = 0.05               # each re-priced exit attempt goes this much further below the bid
POLL_S = 1                     # order-status polling interval
SPOT_POLL_S = 2                # spot polling interval while holding
TERMINAL_STATES = {"filled", "cancelled", "rejected", "failed"}
MARKET_OPEN = dtime(9, 30)     # regular options session, Eastern
MARKET_CLOSE = dtime(16, 0)
PAPER_FORCE_EXIT = dtime(15, 58)   # paper mode closes anything still held at this time

_LOGGED_IN = False


def _log(msg: str) -> None:
    print(f"[{datetime.now(EST):%H:%M:%S}] {msg}", file=sys.stderr, flush=True)


def _now() -> datetime:
    return datetime.now(EST)


# EXCHANGE CALENDAR (user, Dec 24 2026: "this system does not seem to know half session days like today").
# NYSE holidays and 1:00 PM early closes per NYSE / ICE's published calendar (2026-2027). Dates beyond these years
# are NOT known: they behave as normal days, so extend these sets each year.
MARKET_HOLIDAYS = {
    date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 4, 3), date(2026, 5, 25), date(2026, 6, 19),
    date(2026, 7, 3), date(2026, 9, 7), date(2026, 11, 26), date(2026, 12, 25),
    date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15), date(2027, 3, 26), date(2027, 5, 31), date(2027, 6, 18),
    date(2027, 7, 5), date(2027, 9, 6), date(2027, 11, 25), date(2027, 12, 24),
}
EARLY_CLOSES = {date(2026, 11, 27), date(2026, 12, 24), date(2027, 11, 26)}   # close at 1:00 PM ET
EARLY_CLOSE = dtime(13, 0)
_EARLY_SHIFT = timedelta(hours=3)   # 16:00 -> 13:00


def trading_day(d) -> bool:
    return d.weekday() < 5 and d not in MARKET_HOLIDAYS


def session_close(d) -> dtime:
    return EARLY_CLOSE if d in EARLY_CLOSES else MARKET_CLOSE


def ct(t: dtime, d) -> dtime:
    """A time tied to the close (3:00 PM or later on a normal day), moved for an early-close day: 15:57 -> 12:57,
    15:30 -> 12:30, 17:00 -> 14:00. Earlier times (9:33, 11:00, 12:00) are unchanged."""
    if d in EARLY_CLOSES and t >= dtime(15, 0):
        return (datetime.combine(d, t) - _EARLY_SHIFT).time()
    return t


def nominal(now: datetime) -> datetime:
    """For the user's engines, which assume a 4:00 PM close: on an early-close day the last hour (12:00-13:00) is read
    as 15:00-16:00, so their 'last 30 minutes' / 'minutes to the close' logic lines up with the real close."""
    if now.date() in EARLY_CLOSES and now.time() >= dtime(12, 0):
        return now + _EARLY_SHIFT
    return now


def market_open(now: datetime | None = None) -> bool:
    """Regular session 9:30 ET to the close (4:00 PM, 1:00 PM on early-close days), exchange holidays excluded."""
    now = now or _now()
    return trading_day(now.date()) and MARKET_OPEN <= now.time() < session_close(now.date())


def _triggered(action: str, spot: float, trigger_price: float) -> bool:
    return (action == "BUY_CALL" and spot > trigger_price) or (action == "BUY_PUT" and spot < trigger_price)


def _exit_reason(action: str, spot: float | None, take_profit: float, invalidation: float,
                 elapsed: float, max_hold_seconds: float) -> str | None:
    """Shared exit rule for live and paper. spot=None (quote failed) -> only the timer applies."""
    if spot is not None:
        if (action == "BUY_CALL" and spot >= take_profit) or (action == "BUY_PUT" and spot <= take_profit):
            return "PARABOLIC_CLIMAX_TP"
        if (action == "BUY_CALL" and spot <= invalidation) or (action == "BUY_PUT" and spot >= invalidation):
            return "INVALIDATION_STOP"
    if elapsed >= max_hold_seconds:
        return "MAX_HOLD_TIMER"
    return None


ACCOUNT_NUMBER: str | None = None   # RH_ACCOUNT_NUMBER: trade this account, not the default one


def _acct() -> dict:
    """account_number kwarg for robin_stocks calls (empty = Robinhood's default account)."""
    return {"account_number": ACCOUNT_NUMBER} if ACCOUNT_NUMBER else {}


def ensure_login() -> None:
    global _LOGGED_IN
    if _LOGGED_IN:
        return
    username = os.getenv("RH_USERNAME", "")
    password = os.getenv("RH_PASSWORD", "")
    totp_secret = os.getenv("RH_TOTP_SECRET", "")
    if not username or not password:
        raise RuntimeError(f"Missing RH_USERNAME or RH_PASSWORD: fill them in {ENV_PATH} "
                           "(copy .env.example to .env).")
    global ACCOUNT_NUMBER
    ACCOUNT_NUMBER = os.getenv("RH_ACCOUNT_NUMBER", "").strip() or None
    totp = pyotp.TOTP(totp_secret).now() if totp_secret else None
    rh.login(username=username, password=password, mfa_code=totp, store_session=True)
    _LOGGED_IN = True


# ---------------------------------------------------------------- market data

def _price(value) -> float | None:
    """Parse a Robinhood price field; None/empty/zero/garbage -> None."""
    try:
        p = float(value)
    except (TypeError, ValueError):
        return None
    return p if p > 0 else None


def get_live_spot(ticker: str) -> float:
    prices = rh.stocks.get_latest_price(ticker, includeExtendedHours=True)
    spot = _price(prices[0]) if prices else None
    if spot is None:
        raise RuntimeError(f"Unable to retrieve live spot price for {ticker}")
    return spot


def get_option_quote(option_id: str) -> dict:
    """Bid/ask for one contract. Raises if either side is missing."""
    data = rh.options.get_option_market_data_by_id(option_id)
    row = data[0] if data else {}
    bid, ask = _price(row.get("bid_price")), _price(row.get("ask_price"))
    if bid is None or ask is None:
        raise RuntimeError(f"No usable quote for option {option_id} (bid={row.get('bid_price')}, ask={row.get('ask_price')})")
    return {"bid": round(bid, 2), "ask": round(ask, 2)}


# Robinhood rejects option limit prices off the contract's tick grid (TSLA: $0.01 under $3.00,
# $0.05 from $3.00). Each instrument reports its own min_ticks; this default is the usual rule.
DEFAULT_TICKS = {"below_tick": 0.01, "above_tick": 0.05, "cutoff_price": 3.00}
_TICKS: dict[str, dict] = {}   # option id -> min_ticks, filled when a contract is looked up


def _parse_ticks(raw) -> dict:
    try:
        t = {k: float(raw[k]) for k in ("below_tick", "above_tick", "cutoff_price")}
        return t if t["below_tick"] > 0 and t["above_tick"] > 0 else dict(DEFAULT_TICKS)
    except (KeyError, TypeError, ValueError):
        return dict(DEFAULT_TICKS)


def to_tick(price: float, direction: str = "down", ticks: dict | None = None) -> float:
    """Round a limit price onto the tick grid. Buys round down (never pay more than intended);
    sells that must fill round down; premium sells round up. Never below one tick."""
    t = ticks or DEFAULT_TICKS
    d = Decimal(str(round(price, 6)))
    tick = Decimal(str(t["below_tick"] if d < Decimal(str(t["cutoff_price"])) else t["above_tick"]))
    q = (d / tick).to_integral_value(ROUND_FLOOR if direction == "down" else ROUND_CEILING) * tick
    return max(float(q), float(t["below_tick"]))


def option_tick_price(option_id: str, price: float, direction: str = "down") -> float:
    return to_tick(price, direction, _TICKS.get(option_id))


def nearest_expiration(ticker: str) -> str:
    """Earliest listed expiration on or after today (YYYY-MM-DD)."""
    today_str = _now().strftime("%Y-%m-%d")
    chain = rh.options.get_chains(ticker) or {}
    dates = sorted(d for d in chain.get("expiration_dates", []) if d >= today_str)
    if not dates:
        raise RuntimeError(f"No option expirations listed for {ticker}")
    return dates[0]


def option_instruments(ticker: str, expiration: str, option_type: str | None = None) -> list[dict]:
    """Tradable option instruments for one expiration (one paginated request, no market data)."""
    rows = rh.options.find_tradable_options(ticker, expirationDate=expiration, optionType=option_type) or []
    return [r for r in rows if r and _price(r.get("strike_price")) is not None and r.get("expiration_date", expiration) == expiration]


def option_market_data_batch(instrument_urls: list[str], chunk: int = 40) -> list[dict]:
    """Market data (quotes, greeks, open interest) for many contracts, `chunk` per request."""
    out = []
    for i in range(0, len(instrument_urls), chunk):
        part = instrument_urls[i:i + chunk]
        rows = rh.helper.request_get(rh.urls.marketdata_options_url(), "results", {"instruments": ",".join(part)})
        out.extend(r for r in (rows or []) if r)
    return out


def find_0dte_atm_option(ticker: str, option_type: str, spot: float, nearest: bool = False,
                         target_strike: float | None = None) -> dict:
    """Contract expiring today whose strike is nearest `target_strike` (default: spot, i.e. ATM).
    nearest=True: use the earliest expiration on/after today.

    Lists the instruments once and quotes only the chosen contract (not the whole chain)."""
    expiration = nearest_expiration(ticker) if nearest else _now().strftime("%Y-%m-%d")
    chains = option_instruments(ticker, expiration, option_type.lower())
    if not chains:
        what = "nearest-expiry" if nearest else "0DTE"
        raise RuntimeError(f"No {what} {option_type} contracts found for {ticker} on {expiration}")

    target = spot if target_strike is None else target_strike
    closest = min(chains, key=lambda c: abs(float(c["strike_price"]) - target))
    quote = get_option_quote(closest["id"])
    ticks = _TICKS[closest["id"]] = _parse_ticks(closest.get("min_ticks"))
    return {
        "id": closest["id"],
        "strike": float(closest["strike_price"]),
        "expiration": expiration,
        "type": option_type.lower(),
        "mid": to_tick((quote["bid"] + quote["ask"]) / 2, "down", ticks),  # buy limit: never above the midpoint
        "ticks": ticks,
        **quote,
    }


# ---------------------------------------------------------------- order handling

def _check_submitted(order: dict, what: str) -> str:
    if not isinstance(order, dict) or not order.get("id"):
        raise RuntimeError(f"{what} order was not accepted by Robinhood: {order}")
    return order["id"]


def _filled_qty(info: dict) -> int:
    try:
        return int(float(info.get("processed_quantity") or 0))
    except (TypeError, ValueError):
        return 0


def wait_for_order(order_id: str, timeout_s: float) -> dict:
    """Poll until the order reaches a terminal state or the timeout passes. Returns latest order info."""
    deadline = time.time() + timeout_s
    info = rh.orders.get_option_order_info(order_id) or {}
    while info.get("state") not in TERMINAL_STATES and time.time() < deadline:
        time.sleep(POLL_S)
        info = rh.orders.get_option_order_info(order_id) or info
    return info


def cancel_and_settle(order_id: str) -> dict:
    """Cancel an order and wait until Robinhood confirms a terminal state, so the filled qty is final."""
    rh.orders.cancel_option_order(order_id)
    info = wait_for_order(order_id, timeout_s=15)
    if info.get("state") not in TERMINAL_STATES:
        raise RuntimeError(f"Order {order_id} did not confirm cancellation (state={info.get('state')}).")
    return info


def sell_to_close_with_retries(symbol: str, option_id: str, expiration: str, strike: float,
                               option_type: str, qty: int, first_offset: float) -> dict:
    """Sell `qty` contracts to close, re-pricing lower on each unfilled attempt.

    Returns {"sold", "remaining", "order_ids", "last_limit", "avg_limit"} (avg_limit: average limit
    price of the contracts sold, a floor on the real average fill).
    """
    remaining, sold, order_ids, limit, proceeds = qty, 0, [], 0.0, 0.0
    for attempt in range(EXIT_MAX_ATTEMPTS):
        if remaining <= 0:
            break
        try:
            bid = get_option_quote(option_id)["bid"]
        except RuntimeError:
            bid = 0.0  # no bid: go straight to the floor price
        limit = option_tick_price(option_id, bid - first_offset - EXIT_STEP * attempt, "down")
        order = rh.orders.order_sell_option_limit(**_acct(),
            positionEffect="close", creditOrDebit="credit", price=limit, symbol=symbol,
            quantity=remaining, expirationDate=expiration, strike=strike,
            optionType=option_type, timeInForce="gfd",
        )
        try:
            oid = _check_submitted(order, "Exit")
        except RuntimeError as e:
            _log(f"{symbol} exit attempt {attempt + 1} rejected: {e}")
            time.sleep(POLL_S)
            continue
        order_ids.append(oid)
        info = wait_for_order(oid, EXIT_FILL_TIMEOUT_S)
        if info.get("state") != "filled":
            info = cancel_and_settle(oid)
        filled = _filled_qty(info)
        sold += filled
        remaining -= filled
        proceeds += filled * limit
        _log(f"{symbol} exit attempt {attempt + 1} @ ${limit:.2f}: filled {filled}, remaining {remaining}")
    return {"sold": sold, "remaining": remaining, "order_ids": order_ids, "last_limit": limit,
            "avg_limit": round(proceeds / sold, 4) if sold else 0.0}


# ---------------------------------------------------------------- stock orders

def get_stock_quote(symbol: str) -> dict:
    """Bid/ask for a stock. Raises if either side is missing."""
    q = (rh.stocks.get_quotes([symbol]) or [{}])[0] or {}
    bid, ask = _price(q.get("bid_price")), _price(q.get("ask_price"))
    if not bid or not ask:
        raise RuntimeError(f"No usable quote for {symbol} (bid={q.get('bid_price')}, ask={q.get('ask_price')})")
    return {"bid": round(bid, 2), "ask": round(ask, 2)}


def _stock_filled_qty(info: dict) -> int:
    try:
        return int(float(info.get("cumulative_quantity") or 0))
    except (TypeError, ValueError):
        return 0


def wait_for_stock_order(order_id: str, timeout_s: float) -> dict:
    deadline = time.time() + timeout_s
    info = rh.orders.get_stock_order_info(order_id) or {}
    while info.get("state") not in TERMINAL_STATES and time.time() < deadline:
        time.sleep(POLL_S)
        info = rh.orders.get_stock_order_info(order_id) or info
    return info


def cancel_and_settle_stock(order_id: str) -> dict:
    rh.orders.cancel_stock_order(order_id)
    info = wait_for_stock_order(order_id, timeout_s=15)
    if info.get("state") not in TERMINAL_STATES:
        raise RuntimeError(f"Stock order {order_id} did not confirm cancellation (state={info.get('state')}).")
    return info


def buy_stock_limit(symbol: str, qty: int, limit: float) -> dict:
    """Buy at `limit` (never higher), wait for the fill, cancel the rest. Returns {held, order_id}."""
    order = rh.orders.order_buy_limit(symbol, qty, round(limit, 2), timeInForce="gfd", **_acct())
    oid = _check_submitted(order, "Entry")
    info = wait_for_stock_order(oid, ENTRY_FILL_TIMEOUT_S)
    if info.get("state") != "filled":
        info = cancel_and_settle_stock(oid)
    return {"held": _stock_filled_qty(info), "order_id": oid}


def sell_stock_with_retries(symbol: str, qty: int, first_offset: float = 0.0, step: float = 0.02) -> dict:
    """Sell `qty` shares starting at the bid, re-pricing `step` lower each unfilled attempt.
    Same result shape as sell_to_close_with_retries."""
    remaining, sold, order_ids, limit, proceeds = qty, 0, [], 0.0, 0.0
    for attempt in range(EXIT_MAX_ATTEMPTS):
        if remaining <= 0:
            break
        try:
            bid = get_stock_quote(symbol)["bid"]
        except RuntimeError:
            time.sleep(POLL_S)
            continue  # no price to sell at: try again (never sells blind)
        limit = max(0.01, round(bid - first_offset - step * attempt, 2))
        order = rh.orders.order_sell_limit(symbol, remaining, limit, timeInForce="gfd", **_acct())
        try:
            oid = _check_submitted(order, "Exit")
        except RuntimeError as e:
            _log(f"{symbol} stock exit attempt {attempt + 1} rejected: {e}")
            time.sleep(POLL_S)
            continue
        order_ids.append(oid)
        info = wait_for_stock_order(oid, EXIT_FILL_TIMEOUT_S)
        if info.get("state") != "filled":
            info = cancel_and_settle_stock(oid)
        filled = _stock_filled_qty(info)
        sold += filled
        remaining -= filled
        proceeds += filled * limit
        _log(f"{symbol} stock exit attempt {attempt + 1} @ ${limit:.2f}: filled {filled}, remaining {remaining}")
    return {"sold": sold, "remaining": remaining, "order_ids": order_ids, "last_limit": limit,
            "avg_limit": round(proceeds / sold, 4) if sold else 0.0}


CLIMAX_PREMIUM = 0.10     # sell at midpoint + 10% of the midpoint-to-ask spread
CLIMAX_WAIT_S = 60        # ...for up to 60 s, then at the midpoint


def climax_sell_price(bid: float, ask: float, premium: float = CLIMAX_PREMIUM, ticks: dict | None = None) -> float:
    """Midpoint + 10% of the midpoint-to-ask spread, rounded UP onto the tick grid."""
    mid = (bid + ask) / 2
    return to_tick(mid + premium * (ask - mid), "up", ticks)


def mid_sell_price(bid: float, ask: float, ticks: dict | None = None) -> float:
    """Midpoint, rounded DOWN onto the tick grid so the close fills."""
    return to_tick((bid + ask) / 2, "down", ticks)


def sell_to_close_climax(symbol: str, option_id: str, expiration: str, strike: float,
                         option_type: str, qty: int, wait_s: float | None = None) -> dict:
    """Parabolic Climax exit (user's rule): limit at midpoint + 10% of the midpoint-to-ask spread,
    held up to `wait_s`; anything unfilled is re-offered at the midpoint; anything still unfilled
    falls back to sell_to_close_with_retries so the position is never left open."""
    wait_s = CLIMAX_WAIT_S if wait_s is None else wait_s
    remaining, sold, order_ids, proceeds, limit = qty, 0, [], 0.0, 0.0
    for stage in ("premium", "mid"):
        if remaining <= 0:
            break
        try:
            q = get_option_quote(option_id)
        except RuntimeError as e:
            _log(f"{symbol} climax exit: no quote ({e}); falling back")
            break
        ticks = _TICKS.get(option_id)
        limit = (climax_sell_price(q["bid"], q["ask"], ticks=ticks) if stage == "premium"
                 else mid_sell_price(q["bid"], q["ask"], ticks))
        order = rh.orders.order_sell_option_limit(**_acct(),
            positionEffect="close", creditOrDebit="credit", price=limit, symbol=symbol,
            quantity=remaining, expirationDate=expiration, strike=strike,
            optionType=option_type, timeInForce="gfd",
        )
        try:
            oid = _check_submitted(order, "Exit")
        except RuntimeError as e:
            _log(f"{symbol} climax exit ({stage}) rejected: {e}")
            continue
        order_ids.append(oid)
        info = wait_for_order(oid, wait_s if stage == "premium" else EXIT_FILL_TIMEOUT_S)
        if info.get("state") != "filled":
            info = cancel_and_settle(oid)
        filled = _filled_qty(info)
        sold += filled
        remaining -= filled
        proceeds += filled * limit
        _log(f"{symbol} climax exit ({stage}) @ ${limit:.2f}: filled {filled}, remaining {remaining}")
    if remaining > 0:
        rest = sell_to_close_with_retries(symbol, option_id, expiration, strike, option_type, remaining, 0.02)
        sold += rest["sold"]
        remaining = rest["remaining"]
        order_ids += rest["order_ids"]
        proceeds += rest["sold"] * rest["avg_limit"]
        limit = rest["last_limit"]
    return {"sold": sold, "remaining": remaining, "order_ids": order_ids, "last_limit": limit,
            "avg_limit": round(proceeds / sold, 4) if sold else 0.0}


# ---------------------------------------------------------------- tools

def _scalp(ticker: str, action: str, trigger_price: float, take_profit_climax: float,
           abandon_invalid_price: float, max_hold_seconds: int, qty: int, dry_run: bool,
           abandon_cutoff: datetime | None = None) -> str:
    action = action.upper()
    if action not in ("BUY_CALL", "BUY_PUT"):
        return f"[REJECTED] Invalid action '{action}'. Must be BUY_CALL or BUY_PUT."
    if qty < 1:
        return f"[REJECTED] qty must be >= 1 (got {qty})."
    if abandon_cutoff and _now() >= abandon_cutoff:
        return f"[ABANDONED | RH] {ticker}: past cutoff {abandon_cutoff.isoformat()}, no entry."

    option_type = "call" if action == "BUY_CALL" else "put"
    tag = "DRY-RUN" if dry_run else "LIVE"

    if not market_open():
        return f"[MARKET CLOSED | RH {tag}] {ticker}: no entries outside 9:30-16:00 ET weekdays."

    ensure_login()
    spot = get_live_spot(ticker)
    if not _triggered(action, spot, trigger_price):
        return f"[PENDING | RH {tag}] {ticker} spot ${spot:.2f} has not crossed trigger ${trigger_price:.2f}."

    opt = find_0dte_atm_option(ticker, option_type, spot)
    entry_limit = to_tick(opt["ask"] + 0.02, "down", opt.get("ticks"))
    contract = f"{opt['expiration']} ${opt['strike']} {opt['type'].upper()}"

    if dry_run:
        return json.dumps({
            "status": "DRY_RUN_WOULD_ENTER", "ticker": ticker, "action": action, "contract": contract,
            "qty": qty, "spot": spot, "bid": opt["bid"], "ask": opt["ask"], "entry_limit": entry_limit,
            "take_profit_climax": take_profit_climax, "abandon_invalid_price": abandon_invalid_price,
            "max_hold_seconds": max_hold_seconds,
        }, indent=2)

    # --- entry: submit, wait for fill, cancel any unfilled remainder
    entry_order = rh.orders.order_buy_option_limit(**_acct(),
        positionEffect="open", creditOrDebit="debit", price=entry_limit, symbol=ticker,
        quantity=qty, expirationDate=opt["expiration"], strike=opt["strike"],
        optionType=opt["type"], timeInForce="gfd",
    )
    entry_id = _check_submitted(entry_order, "Entry")
    info = wait_for_order(entry_id, ENTRY_FILL_TIMEOUT_S)
    if info.get("state") != "filled":
        info = cancel_and_settle(entry_id)
    held = _filled_qty(info)
    if held == 0:
        return json.dumps({"status": "ENTRY_NOT_FILLED", "ticker": ticker, "contract": contract,
                           "entry_limit": entry_limit, "entry_order_id": entry_id,
                           "entry_state": info.get("state")}, indent=2)
    _log(f"{ticker} entered {held}/{qty} {contract} @ <= ${entry_limit:.2f}")

    # --- hold: watch spot for TP / stop / timer (timer counts from the fill)
    entry_ts = time.time()
    current_spot = spot
    while True:
        time.sleep(SPOT_POLL_S)
        elapsed = time.time() - entry_ts
        try:
            current_spot = get_live_spot(ticker)
            polled = current_spot
        except Exception as e:  # never let a bad quote strand the position; timer still applies
            _log(f"{ticker} spot fetch failed while holding: {e}")
            polled = None
        exit_reason = _exit_reason(action, polled, take_profit_climax, abandon_invalid_price,
                                   elapsed, max_hold_seconds)
        if exit_reason:
            break

    # --- exit: same contract (by id), re-priced until filled or attempts run out
    exit_res = sell_to_close_with_retries(
        ticker, opt["id"], opt["expiration"], opt["strike"], opt["type"], held, first_offset=0.02
    )
    status = "COMPLETED" if exit_res["remaining"] == 0 else "EXIT_INCOMPLETE_POSITION_STILL_OPEN"
    if exit_res["remaining"]:
        _log(f"!!! {ticker}: {exit_res['remaining']} contract(s) of {contract} still open. Close manually or run emergency_flatten_all.")

    return json.dumps({
        "status": status, "ticker": ticker, "contract": contract,
        "qty_requested": qty, "qty_entered": held, "qty_exited": exit_res["sold"],
        "qty_still_open": exit_res["remaining"],
        "entry_spot": spot, "entry_limit": entry_limit, "entry_order_id": entry_id,
        "exit_reason": exit_reason, "exit_spot": current_spot,
        "last_exit_limit": exit_res["last_limit"], "exit_order_ids": exit_res["order_ids"],
    }, indent=2)


@mcp.tool()
def execute_single_0dte_scalp(
    ticker: str,
    action: str,
    trigger_price: float,
    take_profit_climax: float,
    abandon_invalid_price: float,
    max_hold_seconds: int = 360,
    qty: int = 1,
    dry_run: bool = True,
) -> str:
    """
    Validates trigger price and executes a 0DTE ATM option scalp on Robinhood
    with automated Parabolic Climax take-profit, invalidation stop, and max hold timer.
    action must be 'BUY_CALL' or 'BUY_PUT'. dry_run=True logs in and quotes but places no orders.
    """
    try:
        return _scalp(ticker.upper(), action, trigger_price, take_profit_climax,
                      abandon_invalid_price, max_hold_seconds, qty, dry_run)
    except Exception as e:
        return f"[ERROR | RH] {ticker}: {e}"


def load_commands(path: str) -> tuple[dict, datetime]:
    with open(path, "r", encoding="utf-8") as f:
        payload = json.load(f)
    cutoff = datetime.fromisoformat(payload["abandon_cutoff_est"])
    if cutoff.tzinfo is None:
        cutoff = cutoff.replace(tzinfo=EST)
    return payload, cutoff


@mcp.tool()
def arm_take_action_batch(
    commands_json_path: str = "signals/latest_commands.json",
    tickers_filter: list[str] | None = None,
    qty: int = 1,
    dry_run: bool = True,
    max_parallel: int = 4,
) -> str:
    """
    Reads the JSON command payload generated by the Automated Take Action Report
    and processes all active BUY_CALL / BUY_PUT commands before abandon_cutoff_est.
    Commands run in parallel (up to max_parallel), so one held trade does not delay the others.
    """
    payload, abandon_cutoff = load_commands(commands_json_path)
    if _now() >= abandon_cutoff:
        return f"[ABANDONED BATCH] Current time is past cutoff {abandon_cutoff.isoformat()}."

    wanted = {t.upper() for t in tickers_filter} if tickers_filter else None
    results, jobs = [], []
    for cmd in payload.get("commands", []):
        ticker = cmd["ticker"].upper()
        if wanted and ticker not in wanted:
            continue
        if cmd["action"] not in ("BUY_CALL", "BUY_PUT"):
            results.append(f"[SKIP] {ticker}: {cmd['action']}")
            continue
        jobs.append((ticker, cmd))

    if jobs:
        ensure_login()  # once, before threads start

    def run(job):
        ticker, cmd = job
        try:
            return _scalp(
                ticker=ticker, action=cmd["action"],
                trigger_price=float(cmd["trigger_price"]),
                take_profit_climax=float(cmd["take_profit_climax"]),
                abandon_invalid_price=float(cmd["abandon_invalid_price"]),
                max_hold_seconds=int(cmd.get("max_hold_seconds", 360)),
                qty=qty, dry_run=dry_run, abandon_cutoff=abandon_cutoff,
            )
        except Exception as e:
            return f"[ERROR | RH] {ticker}: {e}"

    with ThreadPoolExecutor(max_workers=max(1, min(max_parallel, len(jobs) or 1))) as pool:
        results.extend(pool.map(run, jobs))  # map keeps command order in the output

    return "\n".join(results) if results else "[NO ACTIVE COMMANDS] No matching triggers found."


@mcp.tool()
def check_robinhood_positions() -> str:
    """Returns open Robinhood option positions and current account buying power."""
    ensure_login()
    profile = rh.profiles.load_account_profile(**_acct())
    positions = rh.options.get_open_option_positions(**_acct()) or []
    summary = [
        {
            "symbol": p.get("chain_symbol"),
            "type": p.get("type"),
            "qty": p.get("quantity"),
            "average_price": p.get("average_price"),
        }
        for p in positions
    ]
    return json.dumps({"buying_power": profile.get("buying_power"), "open_option_positions": summary}, indent=2)


@mcp.tool()
def emergency_flatten_all(dry_run: bool = False) -> str:
    """Cancels all open option orders, then sells to close every LONG option position
    (starting at Bid - $0.03, re-pricing lower until filled). Short positions are NOT touched
    and are listed for manual handling."""
    ensure_login()

    open_orders = rh.orders.get_all_open_option_orders(**_acct()) or []
    if open_orders and not dry_run:
        if ACCOUNT_NUMBER:  # cancel_all_option_orders has no account filter: cancel this account's one by one
            for o in open_orders:
                rh.orders.cancel_option_order(o["id"])
        else:
            rh.orders.cancel_all_option_orders()
        time.sleep(2)  # let cancellations settle before selling

    positions = rh.options.get_open_option_positions(**_acct()) or []
    closed, skipped_short, failed = [], [], []
    for p in positions:
        qty = int(float(p.get("quantity") or 0))
        if qty <= 0:
            continue
        symbol = p.get("chain_symbol")
        if p.get("type") != "long":
            skipped_short.append({"symbol": symbol, "qty": qty, "type": p.get("type"), "option_id": p.get("option_id")})
            continue
        opt_id = p.get("option_id")
        try:
            inst = rh.options.get_option_instrument_data_by_id(opt_id)
            if dry_run:
                closed.append({"symbol": symbol, "qty": qty, "would_sell": f"{inst['expiration_date']} ${inst['strike_price']} {inst['type'].upper()}"})
                continue
            res = sell_to_close_with_retries(
                symbol, opt_id, inst["expiration_date"], float(inst["strike_price"]),
                inst["type"], qty, first_offset=0.03,
            )
            entry = {"symbol": symbol, "qty": qty, **res}
            (closed if res["remaining"] == 0 else failed).append(entry)
        except Exception as e:
            failed.append({"symbol": symbol, "qty": qty, "error": str(e)})

    return json.dumps({
        "dry_run": dry_run,
        "open_orders_cancelled": len(open_orders) if not dry_run else 0,
        "open_orders_found": len(open_orders),
        "flattened": closed,
        "NOT_FLAT_needs_attention": failed,
        "short_positions_not_touched": skipped_short,
    }, indent=2)


# ---------------------------------------------------------------- paper trading (NO orders)

PAPER_MAX_QUOTE_FAILS = 5   # consecutive contract/quote failures before giving up on a command


def run_paper_session(commands_json_path: str = "signals/latest_commands.json",
                      tickers_filter: list[str] | None = None, qty: int = 1,
                      poll_s: float = 2.0, heartbeat_s: float = 60.0,
                      log_dir: str = "logs", out=print) -> dict:
    """Watch the commands with live market data and simulate each trade. Never places orders.

    Simulated fills: entry at the ask, exit at the bid (what a marketable limit would get).
    The summary also shows P&L at the limit prices the live script would send
    (ask + $0.02 in, bid - $0.02 out) as a worse case. Each command trades at most once.
    """
    payload, cutoff = load_commands(commands_json_path)
    wanted = {t.upper() for t in tickers_filter} if tickers_filter else None

    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, f"paper_{_now():%Y-%m-%d}.jsonl")
    log_f = open(log_path, "a", encoding="utf-8")

    def say(ticker: str, event: str, msg: str, **data) -> None:
        now = _now()
        out(f"{now:%H:%M:%S}  {ticker:<5} {event:<12} {msg}")
        log_f.write(json.dumps({"ts": now.isoformat(), "ticker": ticker, "event": event, "msg": msg, **data}) + "\n")
        log_f.flush()

    trades = []
    for cmd in payload.get("commands", []):
        ticker = cmd["ticker"].upper()
        if wanted and ticker not in wanted:
            continue
        if cmd["action"] not in ("BUY_CALL", "BUY_PUT"):
            say(ticker, "SKIP", f"action {cmd['action']} is not a trade")
            continue
        trades.append({
            "ticker": ticker, "action": cmd["action"],
            "option_type": "call" if cmd["action"] == "BUY_CALL" else "put",
            "trigger": float(cmd["trigger_price"]), "tp": float(cmd["take_profit_climax"]),
            "stop": float(cmd["abandon_invalid_price"]),
            "max_hold": int(cmd.get("max_hold_seconds", 360)),
            "state": "WATCHING", "fails": 0, "spot": None,
        })

    say("-", "START", f"PAPER session, no orders will be placed | {len(trades)} trade(s) | "
        f"qty {qty} | cutoff {cutoff:%H:%M} ET | log {log_path}")
    for t in trades:
        side = ">" if t["action"] == "BUY_CALL" else "<"
        say(t["ticker"], "ARMED", f"{t['action']} when spot {side} {t['trigger']:.2f} | TP {t['tp']:.2f} | "
            f"stop {t['stop']:.2f} | max hold {t['max_hold']}s")
    if trades:
        ensure_login()

    waiting_announced = False
    last_hb = 0.0
    try:
        while any(t["state"] in ("WATCHING", "HOLDING") for t in trades):
            now = _now()
            holding = [t for t in trades if t["state"] == "HOLDING"]

            if not market_open(now) and not holding:
                if not trading_day(now.date()) or now.time() >= session_close(now.date()):
                    for t in trades:
                        if t["state"] == "WATCHING":
                            t["state"] = "NO_ENTRY"
                            say(t["ticker"], "NO ENTRY", "market closed before trigger")
                    break
                if not waiting_announced:
                    say("-", "WAITING", "market opens 09:30 ET; triggers are not checked before then")
                    waiting_announced = True
                time.sleep(poll_s)
                continue

            for t in trades:
                if t["state"] == "WATCHING":
                    _paper_watch(t, now, cutoff, qty, say)
                elif t["state"] == "HOLDING":
                    _paper_hold(t, now, qty, say)

            if now.timestamp() - last_hb >= heartbeat_s:
                last_hb = now.timestamp()
                _paper_heartbeat(trades, now, say)
            time.sleep(poll_s)
    except KeyboardInterrupt:
        say("-", "STOPPED", "interrupted by user; open paper trades are marked unclosed")
        for t in trades:
            if t["state"] == "HOLDING":
                t["state"] = "UNCLOSED"

    summary = _paper_summary(trades, qty)
    say("-", "SUMMARY", summary["headline"], summary=summary)
    for line in summary["lines"]:
        out("    " + line)
    log_f.close()
    return summary


def _paper_watch(t: dict, now: datetime, cutoff: datetime, qty: int, say) -> None:
    if now >= cutoff:
        t["state"] = "ABANDONED"
        say(t["ticker"], "ABANDONED", f"cutoff {cutoff:%H:%M} passed before trigger {t['trigger']:.2f} was crossed")
        return
    try:
        t["spot"] = get_live_spot(t["ticker"])
    except Exception as e:
        say(t["ticker"], "DATA", f"spot unavailable: {e}")
        return
    if not _triggered(t["action"], t["spot"], t["trigger"]):
        return
    _paper_enter(t, now, qty, say, max_fails=PAPER_MAX_QUOTE_FAILS)


def _paper_enter(t: dict, now: datetime, qty: int, say, max_fails: int) -> bool:
    """Simulate buying the ATM contract at the ask. Returns True if the paper trade is now HOLDING."""
    try:
        opt = find_0dte_atm_option(t["ticker"], t["option_type"], t["spot"], nearest=t.get("nearest", False))
    except Exception as e:
        t["fails"] += 1
        if t["fails"] >= max_fails:
            t["state"] = "NO_ENTRY"
            say(t["ticker"], "NO ENTRY", f"signal/trigger at {t['spot']:.2f} but no usable contract: {e}")
        else:
            say(t["ticker"], "DATA", f"triggered at {t['spot']:.2f} but contract lookup failed ({e}); retrying")
        return False
    t.update(state="HOLDING", opt=opt, entry_spot=t["spot"], entry_ts=now.timestamp(),
             entry_fill=opt["ask"], entry_limit=to_tick(opt["ask"] + 0.02, "down", opt.get("ticks")), fails=0)
    contract = f"{opt['expiration']} ${opt['strike']:g} {opt['type'].upper()}"
    t["contract"] = contract
    say(t["ticker"], "ENTRY (SIM)",
        (f"{t['action']} signal at spot {t['spot']:.2f}" if t.get("source") == "signal"
         else f"spot {t['spot']:.2f} crossed {t['trigger']:.2f}") + f" -> would BUY {qty} {contract} | "
        f"bid {opt['bid']:.2f} / ask {opt['ask']:.2f} | live limit would be {t['entry_limit']:.2f} | "
        f"cost ${opt['ask'] * 100 * qty:,.2f}", contract=contract, bid=opt["bid"], ask=opt["ask"])
    return True


def _paper_hold(t: dict, now: datetime, qty: int, say) -> None:
    elapsed = now.timestamp() - t["entry_ts"]
    try:
        t["spot"] = spot = get_live_spot(t["ticker"])
    except Exception as e:
        say(t["ticker"], "DATA", f"spot unavailable while holding: {e}")
        spot = None
    reason = _exit_reason(t["action"], spot, t["tp"], t["stop"], elapsed, t["max_hold"])
    if not reason and now.time() >= ct(PAPER_FORCE_EXIT, now.date()):
        reason = "MARKET_CLOSE"
    if not reason:
        return
    try:
        bid = get_option_quote(t["opt"]["id"])["bid"]
    except Exception as e:
        t["fails"] += 1
        if t["fails"] < PAPER_MAX_QUOTE_FAILS:
            say(t["ticker"], "DATA", f"{reason}: no option quote ({e}); retrying")
            return
        bid = 0.0
        say(t["ticker"], "DATA", f"{reason}: no option quote after {t['fails']} tries; booking exit at $0.00")
    t.update(state="CLOSED", exit_reason=reason, exit_spot=spot, exit_fill=bid,
             exit_limit=option_tick_price(t["opt"]["id"], bid - 0.02, "down"), held_s=int(elapsed))
    pnl = (bid - t["entry_fill"]) * 100 * qty
    pct = (bid / t["entry_fill"] - 1) * 100 if t["entry_fill"] else 0.0
    t["pnl"] = pnl
    spot_txt = f"spot {spot:.2f}" if spot is not None else "spot n/a"
    say(t["ticker"], "EXIT (SIM)",
        f"{reason} | {spot_txt} after {int(elapsed)}s -> would SELL {qty} {t['contract']} at bid {bid:.2f} "
        f"(bought {t['entry_fill']:.2f}) | P&L {pnl:+,.2f} ({pct:+.0f}%)",
        reason=reason, exit_bid=bid, pnl=round(pnl, 2))


def _paper_heartbeat(trades: list[dict], now: datetime, say) -> None:
    for t in trades:
        if t["state"] == "WATCHING" and t["spot"] is not None:
            gap = (t["trigger"] - t["spot"]) if t["action"] == "BUY_CALL" else (t["spot"] - t["trigger"])
            say(t["ticker"], "WATCHING", f"spot {t['spot']:.2f} | trigger {t['trigger']:.2f} ({gap:.2f} away)")
        elif t["state"] == "HOLDING":
            elapsed = int(now.timestamp() - t["entry_ts"])
            try:
                mark = f"bid now {get_option_quote(t['opt']['id'])['bid']:.2f} (bought {t['entry_fill']:.2f})"
            except Exception:
                mark = "option quote n/a"
            spot = f"{t['spot']:.2f}" if t["spot"] is not None else "n/a"
            say(t["ticker"], "HOLDING", f"{t['contract']} | spot {spot} | TP {t['tp']:.2f} / stop {t['stop']:.2f} | "
                f"{elapsed}s of {t['max_hold']}s | {mark}")


def _paper_summary(trades: list[dict], qty: int) -> dict:
    closed = [t for t in trades if t["state"] == "CLOSED"]
    pnl = sum(t["pnl"] for t in closed)
    worse = sum((t["exit_limit"] - t["entry_limit"]) * (1 if t.get("kind") == "stock" else 100) * t.get("qty", qty)
                for t in closed)
    wins = sum(1 for t in closed if t["pnl"] > 0)
    lines = []
    for t in trades:
        if t["state"] == "CLOSED":
            lines.append(f"{t['ticker']:<5} {t['contract']:<26} {t['exit_reason']:<20} held {t['held_s']:>4}s  "
                         f"in {t['entry_fill']:.2f} out {t['exit_fill']:.2f}  P&L {t['pnl']:+,.2f}")
        else:
            lines.append(f"{t['ticker']:<5} {t['action']:<26} {t['state']}")
    headline = (f"{len(closed)} simulated trade(s), {wins} winner(s) | P&L at bid/ask {pnl:+,.2f} | "
                f"at live limit prices {worse:+,.2f} | assumes instant fills, real results will be worse")
    return {"headline": headline, "lines": lines, "trades_closed": len(closed), "winners": wins,
            "pnl": round(pnl, 2), "pnl_at_limits": round(worse, 2),
            "states": {t["ticker"] + ":" + t["action"]: t["state"] for t in trades},
            "trades": [{k: t.get(k) for k in ("ticker", "action", "state", "contract", "exit_reason", "pnl")} for t in trades]}


# ---------------------------------------------------------------- signal-driven paper trading (NO orders)

BAR_POLL_S = 20   # how often to re-pull 5-minute bars (a new bar completes every 5 minutes)


def fetch_bars(ticker: str, now: datetime) -> list[dict]:
    """Completed regular-session 5-minute bars for the past week (warm-up for ADX/EMA)."""
    raw = rh.stocks.get_stock_historicals(ticker, interval="5minute", span="week", bounds="regular")
    return ta.completed_bars(ta.parse_bars([r for r in (raw or []) if r and r.get("symbol", ticker) == ticker]), now)


def run_signal_paper_session(tickers: list[str], qty: int = 1, max_hold_seconds: int = 360,
                             nearest: bool = False, max_trades_per_ticker: int = 3,
                             entry_cutoff: dtime = dtime(15, 30), cfg: "ta.SignalConfig | None" = None,
                             poll_s: float = 2.0, heartbeat_s: float = 60.0,
                             log_dir: str = "logs", out=print) -> dict:
    """Scan tickers with live data, generate BUY_CALL/BUY_PUT signals from the technical rules in
    ta_signals.py, and simulate each trade. Never places orders.

    Each completed 5-minute bar prints an ANALYSIS line per ticker. A signal enters only when it is
    fresh (it was not already on for the previous bar), the ticker is flat, it is before
    `entry_cutoff`, and the ticker has traded fewer than `max_trades_per_ticker` times.
    """
    cfg = cfg or ta.SignalConfig()
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, f"paper_signals_{_now():%Y-%m-%d}.jsonl")
    log_f = open(log_path, "a", encoding="utf-8")

    def say(ticker: str, event: str, msg: str, **data) -> None:
        now = _now()
        out(f"{now:%H:%M:%S}  {ticker:<5} {event:<12} {msg}")
        log_f.write(json.dumps({"ts": now.isoformat(), "ticker": ticker, "event": event, "msg": msg, **data},
                               default=str) + "\n")
        log_f.flush()

    watch = {t.upper(): {"last_bar": None, "last_signal": None, "last_fetch": 0.0, "n": 0, "holding": None}
             for t in tickers}
    trades: list[dict] = []
    say("-", "START", f"SIGNAL PAPER session, no orders will be placed | watching {', '.join(watch)} | qty {qty} | "
        f"max hold {max_hold_seconds}s | entries until {entry_cutoff:%H:%M} ET | "
        f"{'nearest' if nearest else '0DTE'} expiry | log {log_path}")
    say("-", "RULES", f"5-min bars: ADX({cfg.adx_len})>={cfg.adx_min:g}, close vs VWAP, EMA{cfg.ema_fast}/{cfg.ema_slow}, "
        f"+DI/-DI, volume>={cfg.vol_mult:g}x avg({cfg.vol_avg_len}) | TP {cfg.tp_atr:g}xATR, stop {cfg.stop_atr:g}xATR")
    ensure_login()

    waiting_announced = False
    last_hb = 0.0
    try:
        while True:
            now = _now()
            holding = [w["holding"] for w in watch.values() if w["holding"]]
            if not market_open(now) and not holding:
                if not trading_day(now.date()) or now.time() >= session_close(now.date()):
                    say("-", "CLOSED", "market closed; ending session")
                    break
                if not waiting_announced:
                    say("-", "WAITING", "market opens 09:30 ET; scanning starts then")
                    waiting_announced = True
                time.sleep(poll_s)
                continue

            for ticker, w in watch.items():
                if w["holding"]:
                    _paper_hold(w["holding"], now, qty, say)
                    if w["holding"]["state"] != "HOLDING":
                        w["holding"] = None

                if now.timestamp() - w["last_fetch"] < BAR_POLL_S:
                    continue
                w["last_fetch"] = now.timestamp()
                try:
                    bars = fetch_bars(ticker, now)
                except Exception as e:
                    say(ticker, "DATA", f"bars unavailable: {e}")
                    continue
                if not bars or bars[-1]["t"] == w["last_bar"]:
                    continue
                w["last_bar"] = bars[-1]["t"]
                res = ta.evaluate(bars, cfg=cfg)
                sig = res["signal"]
                say(ticker, "ANALYSIS", f"bar {bars[-1]['t']:%H:%M} | {ta.describe(res)}"
                    + (f" => {sig}" if sig else ""), ind=res["ind"], signal=sig)

                fresh = sig is not None and sig != w["last_signal"]
                w["last_signal"] = sig
                if not fresh:
                    continue
                if w["holding"]:
                    say(ticker, "SIGNAL", f"{sig} ignored: already holding a paper position")
                    continue
                if now.time() >= entry_cutoff:
                    say(ticker, "SIGNAL", f"{sig} ignored: past entry cutoff {entry_cutoff:%H:%M}")
                    continue
                if w["n"] >= max_trades_per_ticker:
                    say(ticker, "SIGNAL", f"{sig} ignored: {max_trades_per_ticker} trade(s) already today")
                    continue
                try:
                    spot = get_live_spot(ticker)
                except Exception as e:
                    say(ticker, "DATA", f"{sig} signal but spot unavailable: {e}")
                    continue
                res = ta.evaluate(bars, spot=spot, cfg=cfg)  # levels from the live price
                lv = res["levels"]
                t = {"ticker": ticker, "action": sig, "option_type": "call" if sig == "BUY_CALL" else "put",
                     "trigger": spot, "tp": lv["take_profit"], "stop": lv["stop"], "max_hold": max_hold_seconds,
                     "state": "WATCHING", "fails": 0, "spot": spot, "nearest": nearest, "source": "signal"}
                say(ticker, "SIGNAL", f"{sig} at spot {spot:.2f} | TP {t['tp']:.2f} | stop {t['stop']:.2f} "
                    f"(ATR {res['ind']['atr']:.2f})", levels=lv)
                trades.append(t)
                w["n"] += 1
                if _paper_enter(t, now, qty, say, max_fails=1):
                    w["holding"] = t

            if now.timestamp() - last_hb >= heartbeat_s:
                last_hb = now.timestamp()
                _paper_heartbeat([w["holding"] for w in watch.values() if w["holding"]], now, say)
            time.sleep(poll_s)
    except KeyboardInterrupt:
        say("-", "STOPPED", "interrupted by user; open paper trades are marked unclosed")
        for t in trades:
            if t["state"] == "HOLDING":
                t["state"] = "UNCLOSED"

    summary = _paper_summary(trades, qty)
    say("-", "SUMMARY", summary["headline"], summary=summary)
    for line in summary["lines"]:
        out("    " + line)
    log_f.close()
    return summary


# ---------------------------------------------------------------- CLI

ENV_PATH = Path(__file__).resolve().parent.parent / ".env"   # repo-root .env (gitignored)
ENV_TEMPLATE = """# Private settings for Ticker-Tracker. Never share or commit this file.
RH_USERNAME=
RH_PASSWORD=
RH_TOTP_SECRET=
"""


def load_env_file(path: Path | None = None) -> list[str]:
    """Load KEY=VALUE lines from .env into os.environ (values already set in the shell win).
    Returns the names loaded (never the values)."""
    path = Path(path or ENV_PATH)
    if not path.is_file():
        return []
    loaded = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.removeprefix("export ").strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        if key and val and key not in os.environ:
            os.environ[key] = val
            loaded.append(key)
    return loaded


def save_env_values(values: dict, path: Path | None = None) -> Path:
    """Set KEY=VALUE lines in .env (replacing existing keys, creating the file if needed)."""
    path = Path(path or ENV_PATH)
    lines = path.read_text(encoding="utf-8-sig").splitlines() if path.is_file() else ENV_TEMPLATE.splitlines()
    done = set()
    for i, line in enumerate(lines):
        key = line.split("=", 1)[0].removeprefix("export ").strip()
        if key in values:
            lines[i], _ = f"{key}={values[key]}", done.add(key)
    lines += [f"{k}={v}" for k, v in values.items() if k not in done]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _setup_phone() -> int:
    import phone_approval
    topic, reply = phone_approval.new_topic_names()
    env = save_env_values({"NTFY_TOPIC": topic, "NTFY_REPLY_TOPIC": reply})
    print(f"""Phone approval setup (ntfy)
1. Install the free "ntfy" app on your phone (App Store / Google Play).
2. In the app tap +, subscribe to topic:   {topic}
3. Tap + again, subscribe to topic:        {reply}   (here you can type STOP to halt trading)
4. Both names were saved in {env} (keep them private: anyone who knows
   them can see and answer your prompts). Running --setup-phone again makes new ones.
5. Test it (places NO orders):  python3 scripts/robinhood_executor.py --check-live
""")
    return 0


def _check_live() -> int:
    """Read-only readiness check: login, account, phone approval round trip."""
    import phone_approval
    ok = True
    try:
        ensure_login()
        profile = rh.profiles.load_account_profile(**_acct()) or {}
        positions = rh.options.get_open_option_positions(**_acct()) or []
        acct = ACCOUNT_NUMBER or profile.get("account_number") or "?"
        print(f"[ok] Robinhood login | account ...{str(acct)[-4:]}"
              f"{'' if ACCOUNT_NUMBER else ' (DEFAULT account: set RH_ACCOUNT_NUMBER in .env to use your dedicated one)'}"
              f" | buying power ${_price(profile.get('buying_power')) or 0:,.2f} | open option positions: {len(positions)}")
        print(f"[ok] market data: TSLA spot {get_live_spot('TSLA'):.2f}")
    except Exception as e:
        ok = False
        print(f"[FAIL] Robinhood: {e}")
    try:
        approver = phone_approval.PhoneApprover.from_env()
        print("Sending a TEST approval to your phone. Tap Approve within 60s...")
        result = approver.request("TEST: approve to confirm setup", "This is a test. No order will be placed.", 60)
        print(f"[{'ok' if result == 'APPROVED' else 'FAIL'}] phone approval: {result}")
        ok = ok and result == "APPROVED"
    except Exception as e:
        ok = False
        print(f"[FAIL] phone: {e} (run --setup-phone)")
    print("READY for a live test." if ok else "NOT ready: fix the items marked FAIL.")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    load_env_file()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="read-only run of the commands file; places no orders")
    mode.add_argument("--live", action="store_true", help="run the commands file and place REAL orders")
    mode.add_argument("--paper", action="store_true",
                      help="paper trading: watch all day with live data, simulate fills, place NO orders")
    parser.add_argument("--commands", default="signals/latest_commands.json", help="path to commands JSON")
    parser.add_argument("--tickers", nargs="*", help="only these tickers")
    parser.add_argument("--qty", type=int, default=1)
    parser.add_argument("--max-parallel", type=int, default=4)
    parser.add_argument("--poll", type=float, default=2.0, help="paper mode: seconds between price checks")
    parser.add_argument("--heartbeat", type=float, default=60.0, help="paper mode: seconds between status lines")
    parser.add_argument("--watch", nargs="+", metavar="TICKER",
                        help="paper mode: generate signals from live technicals for these tickers (no commands file)")
    parser.add_argument("--max-hold", type=int, default=360, help="--watch: max seconds to hold a paper trade")
    parser.add_argument("--max-trades", type=int, default=3, help="--watch: max paper trades per ticker per day")
    parser.add_argument("--nearest-expiry", action="store_true",
                        help="--watch: use the nearest expiration when the ticker has no 0DTE contracts")
    parser.add_argument("--take-action", action="store_true",
                        help="run the Take Action engine (watchlist, or --tickers); with --paper or --live")
    parser.add_argument("--max-trades-day", type=int, default=9,
                        help="--live --take-action: max entries per day, all tickers together (default 9)")
    parser.add_argument("--max-open", type=int, default=1,
                        help="--live --take-action: max tickers held at once (default 1: sell first, then buy the next)")
    parser.add_argument("--max-trades-ticker", type=int, default=3,
                        help="--live --take-action: max entries per ticker per day (default 3; one position per "
                             "ticker at a time)")
    parser.add_argument("--max-daily-loss", type=float, default=100.0,
                        help="--live --take-action: stop new entries after this estimated loss ($)")
    parser.add_argument("--approval-timeout", type=float, default=60.0,
                        help="--live --take-action: seconds to wait for Approve on the phone")
    parser.add_argument("--stop-loss-pct", type=float, default=30.0,
                        help="--take-action options: exit when the option bid is this %% below entry (default 30)")
    parser.add_argument("--stock-stop-loss-pct", type=float, default=5.0,
                        help="--take-action --stock: exit when the share price is this %% below entry (default 5)")
    parser.add_argument("--engine", choices=("take_action", "regime"), default="take_action",
                        help="--take-action: which engine drives entries (regime = the user's 3-Regime engine; "
                             "live entries still need phone approval)")
    parser.add_argument("--auto-start", action="store_true",
                        help="--live --take-action: start without typing LIVE (for Windows Task Scheduler). Needs "
                             "LIVE_AUTO_START=yes in .env; every buy still needs Approve on the phone")
    parser.add_argument("--stock", action="store_true",
                        help="--take-action: trade SHARES on call signals instead of options (stock exit schedule)")
    parser.add_argument("--report", action="store_true",
                        help="report only, NO orders: three-section Take Action report as a web page, rewritten every "
                             "--report-active seconds during market hours and every --report-every minutes before/after, from "
                             "8:30 AM to 5:00 PM ET on weekdays (watchlist or --tickers)")
    parser.add_argument("--report-every", type=float, default=5.0,
                        help="--report: minutes between updates before 9:30 and after 16:00 (default 5)")
    parser.add_argument("--report-active", type=float, default=30.0,
                        help="--report: seconds between updates 9:30-16:00 (default 30, minimum 15)")
    parser.add_argument("--report-file", default=os.path.join("logs", "report.html"), help="--report: output page")
    parser.add_argument("--no-browser", action="store_true", help="--report: do not open the page in a browser")
    parser.add_argument("--setup-phone", action="store_true", help="generate ntfy topic names for phone approvals")
    parser.add_argument("--check-live", action="store_true",
                        help="log in, show the account, and test a phone approval round trip; places NO orders")
    parser.add_argument("--check-trackers", action="store_true",
                        help="log in and show what Robinhood returns for the VIX / NDX tracker dots; places NO orders")
    args = parser.parse_args(argv)

    if args.check_trackers:
        import take_action_session  # needs pandas/numpy
        return take_action_session.check_trackers()
    if args.setup_phone:
        return _setup_phone()
    if args.check_live:
        return _check_live()
    if args.report:
        if args.live or args.take_action:
            parser.error("--report places no orders; run it on its own (paper/live sessions write logs/report.html too)")
        import take_action_session  # needs pandas/numpy
        take_action_session.run_report(args.tickers, path=args.report_file, every_s=args.report_every * 60,
                                       active_every_s=max(args.report_active, 15.0),
                                       open_browser=not args.no_browser)
        return 0
    if args.take_action and not (args.paper or args.live):
        parser.error("--take-action needs --paper or --live")
    if args.engine != "take_action" and not args.take_action:
        parser.error("--engine regime needs --take-action (with --paper or --live)")
    if args.auto_start and not (args.live and args.take_action):
        parser.error("--auto-start is only for --live --take-action")
    if args.take_action:
        import take_action_session  # needs pandas/numpy
        if args.paper:
            take_action_session.run_take_action_paper(args.tickers, qty=args.qty, poll_s=args.poll,
                                                      stop_loss_pct=args.stop_loss_pct / 100, stock=args.stock,
                                                      stock_stop_loss_pct=args.stock_stop_loss_pct / 100,
                                                      engine=args.engine)
            return 0
        import phone_approval
        try:
            approver = phone_approval.PhoneApprover.from_env()
        except ValueError as e:
            parser.error(f"{e}. Run --setup-phone first.")
        acct = os.getenv("RH_ACCOUNT_NUMBER", "").strip()
        if not acct:
            parser.error("live trading needs RH_ACCOUNT_NUMBER in .env (your dedicated account's number), so orders "
                         "never go to your default account by accident")
        what = f"{args.qty} share(s) per trade, call signals only, stop loss {args.stock_stop_loss_pct:g}%" if args.stock else \
            f"qty {args.qty} | stop loss {args.stop_loss_pct:g}% per trade"
        what += " | 3-Regime engine" if args.engine == "regime" else " | Take Action engine"
        print(f"LIVE TRADING with REAL money in account ...{acct[-4:]}: {', '.join(args.tickers or ['full watchlist'])} | "
              f"{what} | max {args.max_trades_day} trades ({args.max_trades_ticker} per ticker, {args.max_open} held at a time) | stop at est. -${args.max_daily_loss:,.0f}\n"
              f"Every entry needs Approve on your phone. Type STOP in the ntfy reply topic or press Ctrl+C to halt.")
        if args.auto_start:
            started = _now()   # when Windows actually started the task (user, Dec 28 2026: 9:25 task alert came 9:37)
            print(f"Auto-start: task started {started:%a %b %d %H:%M:%S} ET", flush=True)
            # Unattended start (user's choice): the owner opts in by writing LIVE_AUTO_START=yes in
            # their own .env. Per-trade phone approval is unchanged; the phone is told the session
            # started, and if that message cannot be sent nothing starts.
            if os.getenv("LIVE_AUTO_START", "").strip().lower() != "yes":
                print("Not started: --auto-start needs LIVE_AUTO_START=yes in .env (your own opt-in).")
                return 1
            try:
                approver.notify("Live session auto-started",
                                f"REAL money, account ...{acct[-4:]}: {', '.join(args.tickers or ['full watchlist'])} | "
                                f"{what}. Every buy waits for your Approve. Reply STOP to halt. Task started {started:%H:%M:%S} ET.",
                                priority=4)
            except Exception as e:
                print(f"Not started: could not reach your phone ({str(e)[:80]}).")
                return 1
            print(f"Auto-start: LIVE_AUTO_START=yes in .env; phone notified {_now():%H:%M:%S} ET.", flush=True)
        elif not sys.stdin.isatty() or input("Type LIVE to start: ").strip() != "LIVE":
            print("Not started.")
            return 1
        take_action_session.run_take_action(
            args.tickers, qty=args.qty, poll_s=args.poll, live=True, approver=approver,
            max_trades=args.max_trades_day, max_daily_loss=args.max_daily_loss,
            max_per_ticker=args.max_trades_ticker, max_open=args.max_open, approval_timeout=args.approval_timeout, stop_loss_pct=args.stop_loss_pct / 100, stock=args.stock,
            stock_stop_loss_pct=args.stock_stop_loss_pct / 100, engine=args.engine)
        return 0
    if args.watch and not args.paper:
        parser.error("--watch is only available with --paper (signals are not approved for live trading)")
    if args.paper and args.watch:
        run_signal_paper_session(args.watch, qty=args.qty, max_hold_seconds=args.max_hold,
                                 nearest=args.nearest_expiry, max_trades_per_ticker=args.max_trades,
                                 poll_s=args.poll, heartbeat_s=args.heartbeat)
        return 0
    if args.paper:
        run_paper_session(args.commands, args.tickers, args.qty, poll_s=args.poll, heartbeat_s=args.heartbeat)
        return 0
    if not (args.dry_run or args.live):
        mcp.run()  # no mode flag: serve tools to an MCP client
        return 0

    print(arm_take_action_batch(
        commands_json_path=args.commands, tickers_filter=args.tickers, qty=args.qty,
        dry_run=args.dry_run, max_parallel=args.max_parallel,
    ))
    return 0


if __name__ == "__main__":
    sys.exit(main())
