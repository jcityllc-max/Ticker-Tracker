"""Robinhood 0DTE take-action executor.

Run with no arguments to start the MCP server (for an MCP client such as Claude Desktop).
Run from a terminal against a commands file:

    python3 scripts/robinhood_executor.py --dry-run          # read-only: logs in, quotes, places NO orders
    python3 scripts/robinhood_executor.py --live             # places real orders
    python3 scripts/robinhood_executor.py --dry-run --commands signals/latest_commands.json --tickers SPY QQQ --qty 1

Dry-run does everything a live run does (login, spot price, trigger check, 0DTE contract
lookup, quotes, order prices) except submit or cancel orders.
"""

import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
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

_LOGGED_IN = False


def _log(msg: str) -> None:
    print(f"[{datetime.now(EST):%H:%M:%S}] {msg}", file=sys.stderr, flush=True)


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
    today_str = datetime.now(EST).strftime("%Y-%m-%d")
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
    if abandon_cutoff and datetime.now(EST) >= abandon_cutoff:
        return f"[ABANDONED | RH] {ticker}: past cutoff {abandon_cutoff.isoformat()}, no entry."

    option_type = "call" if action == "BUY_CALL" else "put"
    tag = "DRY-RUN" if dry_run else "LIVE"

    ensure_login()
    spot = get_live_spot(ticker)
    triggered = (action == "BUY_CALL" and spot > trigger_price) or (
        action == "BUY_PUT" and spot < trigger_price
    )
    if not triggered:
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
    exit_reason = "MAX_HOLD_TIMER"
    while True:
        time.sleep(SPOT_POLL_S)
        elapsed = time.time() - entry_ts
        try:
            current_spot = get_live_spot(ticker)
        except Exception as e:  # never let a bad quote strand the position; timer still applies
            _log(f"{ticker} spot fetch failed while holding: {e}")
            if elapsed >= max_hold_seconds:
                break
            continue
        if (action == "BUY_CALL" and current_spot >= take_profit_climax) or (
            action == "BUY_PUT" and current_spot <= take_profit_climax):
            exit_reason = "PARABOLIC_CLIMAX_TP"
            break
        if (action == "BUY_CALL" and current_spot <= abandon_invalid_price) or (
            action == "BUY_PUT" and current_spot >= abandon_invalid_price):
            exit_reason = "INVALIDATION_STOP"
            break
        if elapsed >= max_hold_seconds:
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
    with open(commands_json_path, "r", encoding="utf-8") as f:
        payload = json.load(f)

    abandon_cutoff = datetime.fromisoformat(payload["abandon_cutoff_est"])
    if abandon_cutoff.tzinfo is None:
        abandon_cutoff = abandon_cutoff.replace(tzinfo=EST)
    if datetime.now(EST) >= abandon_cutoff:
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


# ---------------------------------------------------------------- CLI

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="read-only run of the commands file; places no orders")
    mode.add_argument("--live", action="store_true", help="run the commands file and place REAL orders")
    parser.add_argument("--commands", default="signals/latest_commands.json", help="path to commands JSON")
    parser.add_argument("--tickers", nargs="*", help="only these tickers")
    parser.add_argument("--qty", type=int, default=1)
    parser.add_argument("--max-parallel", type=int, default=4)
    args = parser.parse_args(argv)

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
