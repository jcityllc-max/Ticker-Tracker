"""Robinhood 0DTE take-action executor.

Run with no arguments to start the MCP server (for an MCP client such as Claude Desktop).
Run from a terminal against a commands file:

    python3 scripts/robinhood_executor.py --dry-run          # read-only: logs in, quotes, places NO orders
    python3 scripts/robinhood_executor.py --paper            # paper trading: watches all day, simulates fills, NO orders
    python3 scripts/robinhood_executor.py --live             # places real orders
    python3 scripts/robinhood_executor.py --dry-run --commands signals/latest_commands.json --tickers SPY QQQ --qty 1

Dry-run does everything a live run does (login, spot price, trigger check, 0DTE contract
lookup, quotes, order prices) except submit or cancel orders, then exits (one snapshot).

Paper mode never calls any order function. It watches the commands until the cutoff / market
close, simulates entry at the ask and exit at the bid using live quotes, prints running
commentary, writes logs/paper_<date>.jsonl, and ends with a P&L summary.
"""

import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time as dtime
from zoneinfo import ZoneInfo

import pyotp
import robin_stocks.robinhood as rh
from mcp.server.fastmcp import FastMCP  # requires mcp<2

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


def market_open(now: datetime | None = None) -> bool:
    """Regular session, Mon-Fri 9:30-16:00 ET. (Exchange holidays are not modelled.)"""
    now = now or _now()
    return now.weekday() < 5 and MARKET_OPEN <= now.time() < MARKET_CLOSE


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


def ensure_login() -> None:
    global _LOGGED_IN
    if _LOGGED_IN:
        return
    username = os.getenv("RH_USERNAME", "")
    password = os.getenv("RH_PASSWORD", "")
    totp_secret = os.getenv("RH_TOTP_SECRET", "")
    if not username or not password:
        raise RuntimeError("Missing RH_USERNAME or RH_PASSWORD environment variables.")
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


def find_0dte_atm_option(ticker: str, option_type: str, spot: float) -> dict:
    today_str = _now().strftime("%Y-%m-%d")
    chains = rh.options.find_options_by_expiration(
        ticker, expirationDate=today_str, optionType=option_type.lower()
    )
    chains = [c for c in (chains or []) if c and _price(c.get("strike_price")) is not None]
    if not chains:
        raise RuntimeError(f"No 0DTE {option_type} contracts found for {ticker} on {today_str}")

    closest = min(chains, key=lambda c: abs(float(c["strike_price"]) - spot))
    quote = get_option_quote(closest["id"])
    return {
        "id": closest["id"],
        "strike": float(closest["strike_price"]),
        "expiration": today_str,
        "type": option_type.lower(),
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

    Returns {"sold": int, "remaining": int, "order_ids": [...], "last_limit": float}.
    """
    remaining, sold, order_ids, limit = qty, 0, [], 0.0
    for attempt in range(EXIT_MAX_ATTEMPTS):
        if remaining <= 0:
            break
        try:
            bid = get_option_quote(option_id)["bid"]
        except RuntimeError:
            bid = 0.0  # no bid: go straight to the floor price
        limit = max(0.01, round(bid - first_offset - EXIT_STEP * attempt, 2))
        order = rh.orders.order_sell_option_limit(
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
        _log(f"{symbol} exit attempt {attempt + 1} @ ${limit:.2f}: filled {filled}, remaining {remaining}")
    return {"sold": sold, "remaining": remaining, "order_ids": order_ids, "last_limit": limit}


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
    entry_limit = round(opt["ask"] + 0.02, 2)
    contract = f"{opt['expiration']} ${opt['strike']} {opt['type'].upper()}"

    if dry_run:
        return json.dumps({
            "status": "DRY_RUN_WOULD_ENTER", "ticker": ticker, "action": action, "contract": contract,
            "qty": qty, "spot": spot, "bid": opt["bid"], "ask": opt["ask"], "entry_limit": entry_limit,
            "take_profit_climax": take_profit_climax, "abandon_invalid_price": abandon_invalid_price,
            "max_hold_seconds": max_hold_seconds,
        }, indent=2)

    # --- entry: submit, wait for fill, cancel any unfilled remainder
    entry_order = rh.orders.order_buy_option_limit(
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
    profile = rh.profiles.load_account_profile()
    positions = rh.options.get_open_option_positions() or []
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

    open_orders = rh.orders.get_all_open_option_orders() or []
    if open_orders and not dry_run:
        rh.orders.cancel_all_option_orders()
        time.sleep(2)  # let cancellations settle before selling

    positions = rh.options.get_open_option_positions() or []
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
                if now.weekday() >= 5 or now.time() >= MARKET_CLOSE:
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
    try:
        opt = find_0dte_atm_option(t["ticker"], t["option_type"], t["spot"])
    except Exception as e:
        t["fails"] += 1
        if t["fails"] >= PAPER_MAX_QUOTE_FAILS:
            t["state"] = "NO_ENTRY"
            say(t["ticker"], "NO ENTRY", f"triggered but no usable 0DTE contract after {t['fails']} tries: {e}")
        else:
            say(t["ticker"], "DATA", f"triggered at {t['spot']:.2f} but contract lookup failed ({e}); retrying")
        return
    t.update(state="HOLDING", opt=opt, entry_spot=t["spot"], entry_ts=now.timestamp(),
             entry_fill=opt["ask"], entry_limit=round(opt["ask"] + 0.02, 2), fails=0)
    contract = f"{opt['expiration']} ${opt['strike']:g} {opt['type'].upper()}"
    t["contract"] = contract
    say(t["ticker"], "ENTRY (SIM)",
        f"spot {t['spot']:.2f} crossed {t['trigger']:.2f} -> would BUY {qty} {contract} | "
        f"bid {opt['bid']:.2f} / ask {opt['ask']:.2f} | live limit would be {t['entry_limit']:.2f} | "
        f"cost ${opt['ask'] * 100 * qty:,.2f}", contract=contract, bid=opt["bid"], ask=opt["ask"])


def _paper_hold(t: dict, now: datetime, qty: int, say) -> None:
    elapsed = now.timestamp() - t["entry_ts"]
    try:
        t["spot"] = spot = get_live_spot(t["ticker"])
    except Exception as e:
        say(t["ticker"], "DATA", f"spot unavailable while holding: {e}")
        spot = None
    reason = _exit_reason(t["action"], spot, t["tp"], t["stop"], elapsed, t["max_hold"])
    if not reason and now.time() >= PAPER_FORCE_EXIT:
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
             exit_limit=max(0.01, round(bid - 0.02, 2)), held_s=int(elapsed))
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
    worse = sum((t["exit_limit"] - t["entry_limit"]) * 100 * qty for t in closed)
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
            "states": {t["ticker"] + ":" + t["action"]: t["state"] for t in trades}}


# ---------------------------------------------------------------- CLI

def main(argv: list[str] | None = None) -> int:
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
    args = parser.parse_args(argv)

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
