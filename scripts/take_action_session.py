"""Take Action pipeline, PAPER ONLY: Robinhood data -> take_action_engine -> simulated trades.

Never places, stages or cancels orders. Run via:
    python3 scripts/robinhood_executor.py --paper --take-action [--tickers TSLA META]

Per ticker, every poll:
 1. Data: live spot, 5-min bars (completed), session VWAP/high/low, prior close, 5-day ATR
    (daily bars), and the nearest-expiration chain's gamma + open interest by strike
    (refreshed every CHAIN_REFRESH_S) for Zero Gamma / Net GEX.
 2. evaluate_ticker_row() from the user's engine.
 3. TRIGGER LOCK: the engine's live call trigger is always above spot, so it can never be
    crossed. The call SETUP (spot > VWAP, DMX >= 50, ADX expanding) must hold continuously for
    LOCK_AFTER_S (5 min); the call trigger is then locked at its value at that moment and passed
    back into the engine. Puts mirror this. Locks clear when they fire or at the anchor flip.
 4. ACTION HOLD: an entry action (Buy Call / Buy Put / Reversal) stays latched for ACTION_HOLD_S
    (5 min): no new entries for that ticker meanwhile. Exits are never delayed by the latch.
 5. Guardrails: no entries 10:55-11:00 ET (anchor transition) or after 15:45.
 6. Exits (user's rule): exits are NOT instant. A paper trade exits when spot reaches the
    Parabolic Climax take-profit, or when its time limit runs out, set by the ENTRY time:
    09:30-12:00 -> 15 min, 12:00-15:30 -> 5 min, 15:31-16:00 -> 2 min. Exit Fast from the engine
    is reported in the commentary but does not close the trade. 15:55 is a 0DTE safety close.
"""

import json
import os
import re
import time
from datetime import datetime, timedelta, time as dtime

import robinhood_executor as ex
import ta_signals as ta
import take_action_engine as eng

LOCK_AFTER_S = 300          # setup must hold this long before a trigger locks
ACTION_HOLD_S = 300         # a fired entry action stays latched this long
ANCHOR_BLOCK = (dtime(10, 55), dtime(11, 0))
ENTRY_END = dtime(15, 45)   # "Now - 3:45 PM (Same-Day Window)"
ABANDON = dtime(15, 55)     # "At 3:55 PM Close Flip" (0DTE safety close)
# Max hold when the Parabolic Climax is not reached, by entry time (user's rule):
HOLD_SCHEDULE = ((dtime(12, 0), 15 * 60),   # opening bell to noon
                 (dtime(15, 31), 5 * 60),   # noon to 3:30 PM
                 (dtime(23, 59), 2 * 60))   # 3:31 PM to the close
CHAIN_REFRESH_S = 300
CHAIN_STRIKE_PCT = 0.08     # strikes within +/-8% of spot feed the GEX calculation
BAR_REFRESH_S = 20
MIN_BARS = 30
EXIT_QUOTE_RETRIES = 5

ENTRY_SIGNALS = {"BUY_CALL": "call", "BUY_PUT": "put", "REVERSAL_CALL": "call", "REVERSAL_PUT": "put"}


# ---------------------------------------------------------------- helpers

def max_hold_seconds(entry_at: datetime) -> int:
    """Time limit for a trade that has not reached the Parabolic Climax, by its entry time."""
    for before, seconds in HOLD_SCHEDULE:
        if entry_at.time() < before:
            return seconds
    return HOLD_SCHEDULE[-1][1]


def plain(md: str) -> str:
    """Engine markdown cell -> one plain line."""
    s = md.replace("<br>↳", " |").replace("**", "").replace("*", "")
    return re.sub(r"\s+", " ", s).strip()


def in_anchor_block(now: datetime) -> bool:
    return ANCHOR_BLOCK[0] <= now.time() < ANCHOR_BLOCK[1]


def _group(raw: list | None) -> dict[str, list]:
    out: dict[str, list] = {}
    for r in raw or []:
        if r and r.get("symbol"):
            out.setdefault(r["symbol"].upper(), []).append(r)
    return out


# ---------------------------------------------------------------- data

def fetch_spots(tickers: list[str]) -> dict[str, float]:
    quotes = ex.rh.stocks.get_quotes(tickers) or []
    out = {}
    for q in quotes:
        if q and q.get("symbol"):
            p = ex._price(q.get("last_trade_price"))
            if p is not None:
                out[q["symbol"].upper()] = p
    return out


def fetch_intraday(tickers: list[str], now: datetime) -> dict[str, list[dict]]:
    raw = ex.rh.stocks.get_stock_historicals(tickers, interval="5minute", span="week", bounds="regular")
    return {sym: ta.completed_bars(ta.parse_bars(rows), now) for sym, rows in _group(raw).items()}


def fetch_daily(tickers: list[str], now: datetime) -> dict[str, dict]:
    """prior_close and 5-day ATR from completed daily bars (today's bar excluded)."""
    raw = ex.rh.stocks.get_stock_historicals(tickers, interval="day", span="month", bounds="regular")
    out = {}
    today = now.strftime("%Y-%m-%d")
    for sym, rows in _group(raw).items():
        # Daily bars are stamped 00:00Z; converting to Eastern would shift them to the previous
        # day, so filter on the stamped calendar date (today's partial bar is excluded).
        days = ta.parse_bars([r for r in rows if str(r.get("begins_at", ""))[:10] < today])
        atr5 = ta.atr(days, 5)[-1] if len(days) >= 5 else None
        if days and atr5:
            out[sym] = {"prior_close": days[-1]["close"], "atr_5": atr5}
    return out


def fetch_chain_greeks(ticker: str, spot: float) -> tuple[str, list[dict]]:
    """Nearest expiration's strikes near spot: [{'strike','type','gamma','oi'}] for the engine."""
    expiration = ex.nearest_expiration(ticker)
    inst = [i for i in ex.option_instruments(ticker, expiration)
            if abs(float(i["strike_price"]) / spot - 1) <= CHAIN_STRIKE_PCT and i.get("url")]
    by_url = {i["url"]: i for i in inst}
    rows = []
    for md in ex.option_market_data_batch(list(by_url)):
        i = by_url.get(md.get("instrument"))
        gamma, oi = ex._price(md.get("gamma")), md.get("open_interest")
        if i is None or gamma is None or oi in (None, ""):
            continue
        rows.append({"strike": float(i["strike_price"]), "type": i["type"], "gamma": gamma, "oi": float(oi)})
    return expiration, rows


# ---------------------------------------------------------------- per-ticker state

def new_state() -> dict:
    return {"call_since": None, "put_since": None, "call_lock": None, "put_lock": None,
            "latch_sig": None, "latch_until": None, "position": None, "prior_action": None,
            "extreme": None, "regime": None, "last_sig": None, "last_note": None, "row": None}


def update_locks(st: dict, now: datetime, spot: float, vwap: float, dmx: dict,
                 live_call: float, live_put: float, say, sym: str) -> None:
    score, expanding = dmx["dmx_score"], dmx["adx_expanding"]
    setups = (("call", spot > vwap and score >= 50 and expanding, live_call),
              ("put", spot < vwap and score <= -50 and expanding, live_put))
    for side, setup, live in setups:
        since_k, lock_k = f"{side}_since", f"{side}_lock"
        if setup:
            if st[since_k] is None:
                st[since_k] = now
                if st[lock_k] is None:
                    say(sym, "SETUP", f"{side.upper()} setup started (spot vs VWAP, DMX {score:+d}, ADX expanding); "
                        f"trigger locks if it holds {LOCK_AFTER_S // 60}:00")
            if st[lock_k] is None and (now - st[since_k]).total_seconds() >= LOCK_AFTER_S:
                st[lock_k] = {"price": live, "at": now}
                side_txt = ">" if side == "call" else "<"
                say(sym, "LOCKED", f"{side.upper()} trigger locked at {side_txt} ${live:.2f} (setup held "
                    f"{LOCK_AFTER_S // 60}:00, spot {spot:.2f})", lock=live)
        else:
            if st[since_k] is not None and st[lock_k] is None:
                held = int((now - st[since_k]).total_seconds())
                say(sym, "SETUP", f"{side.upper()} setup broke after {held // 60}:{held % 60:02d}; not locked")
            st[since_k] = None


def clear_locks(st: dict, side: str | None = None) -> None:
    for s in ([side] if side else ["call", "put"]):
        st[f"{s}_lock"] = None
        st[f"{s}_since"] = None


# ---------------------------------------------------------------- simulated fills

def _sim_enter(sym: str, side: str, sig: str, row: dict, spot: float, now: datetime,
               qty: int, nearest: bool, say) -> dict | None:
    try:
        opt = ex.find_0dte_atm_option(sym, side, spot, nearest=nearest)
    except Exception as e:
        say(sym, "NO ENTRY", f"{sig} at {spot:.2f} but no usable contract: {e}")
        return None
    tp = row["call_tp"] if side == "call" else row["put_tp"]
    contract = f"{opt['expiration']} ${opt['strike']:g} {side.upper()}"
    trade = {"ticker": sym, "action": sig, "side": side, "opt": opt, "contract": contract,
             "entry_spot": spot, "entry_at": now, "entry_fill": opt["ask"],
             "entry_limit": round(opt["ask"] + 0.02, 2), "tp": tp, "max_hold": max_hold_seconds(now),
             "state": "HOLDING", "fails": 0}
    say(sym, "ENTRY (SIM)", f"{plain(row['action_md'])} -> would BUY {qty} {contract} | bid {opt['bid']:.2f} / "
        f"ask {opt['ask']:.2f} | exit at Parabolic Climax {tp:.2f} or after {trade['max_hold'] // 60} min | "
        f"cost ${opt['ask'] * 100 * qty:,.2f} | live mode would ask for your confirmation first",
        contract=contract, bid=opt["bid"], ask=opt["ask"], tp=tp)
    return trade


def _sim_exit(trade: dict, reason: str, spot: float, now: datetime, qty: int, say) -> bool:
    try:
        bid = ex.get_option_quote(trade["opt"]["id"])["bid"]
    except Exception as e:
        trade["fails"] += 1
        if trade["fails"] < EXIT_QUOTE_RETRIES:
            say(trade["ticker"], "DATA", f"{reason}: no option quote ({e}); retrying")
            return False
        bid = 0.0
        say(trade["ticker"], "DATA", f"{reason}: no option quote after {trade['fails']} tries; booking $0.00")
    held = int((now - trade["entry_at"]).total_seconds())
    pnl = (bid - trade["entry_fill"]) * 100 * qty
    pct = (bid / trade["entry_fill"] - 1) * 100 if trade["entry_fill"] else 0.0
    trade.update(state="CLOSED", exit_reason=reason, exit_spot=spot, exit_fill=bid,
                 exit_limit=max(0.01, round(bid - 0.02, 2)), held_s=held, pnl=pnl)
    say(trade["ticker"], "EXIT (SIM)", f"{reason} | spot {spot:.2f} after {held // 60}:{held % 60:02d} -> would SELL "
        f"{qty} {trade['contract']} at bid {bid:.2f} (bought {trade['entry_fill']:.2f}) | "
        f"P&L {pnl:+,.2f} ({pct:+.0f}%)", reason=reason, pnl=round(pnl, 2))
    return True


# ---------------------------------------------------------------- one ticker, one poll

def step(sym: str, st: dict, now: datetime, spot: float, bars: list[dict], daily: dict,
         chain: list[dict], qty: int, nearest: bool, trades: list, say) -> None:
    anchor = eng.resolve_dynamic_anchor(now)
    if st["regime"] != anchor["regime"]:
        if st["regime"] is not None:
            clear_locks(st)
            say(sym, "ANCHOR", f"anchor flip -> {anchor['regime']}; trigger locks cleared")
        st["regime"] = anchor["regime"]

    today = [b for b in bars if b["t"].date() == now.date()]
    vwap = ta.session_vwap(bars, now.date())
    if not today or vwap is None:
        return
    if st["prior_action"] == "Buy Put":
        st["extreme"] = min(st["extreme"] or spot, spot)
    elif st["prior_action"] == "Buy Call":
        st["extreme"] = max(st["extreme"] or spot, spot)

    pos = st["position"]
    item = {
        "ticker": sym, "prior_close": daily["prior_close"], "live_spot": spot,
        "session_high": max([b["high"] for b in today] + [spot]),
        "session_low": min([b["low"] for b in today] + [spot]),
        "vwap": vwap, "atr_5": daily["atr_5"],
        "bars": [{k: b[k] for k in ("high", "low", "close", "volume")} for b in bars],
        "options_chain": chain, "prior_action": st["prior_action"], "exhaustion_spot": st["extreme"],
        "active_position_side": pos["side"].capitalize() if pos else None,
        "locked_call_trigger": st["call_lock"]["price"] if st["call_lock"] else None,
        "locked_put_trigger": st["put_lock"]["price"] if st["put_lock"] else None,
    }
    row = eng.evaluate_ticker_row(item, anchor)
    st["row"] = row
    update_locks(st, now, spot, vwap, row["dmx"], row["live_call_trigger"], row["live_put_trigger"], say, sym)

    sig = row["signal_code"]
    if sig != st["last_sig"]:
        st["last_sig"] = sig
        say(sym, "ACTION", plain(row["action_md"]), signal=sig, dmx=row["dmx"], gamma=row["gamma"])

    # exits: Parabolic Climax, or the entry-time hold limit. Exit Fast is commentary only.
    if pos:
        reason = None
        if (pos["side"] == "call" and spot >= pos["tp"]) or (pos["side"] == "put" and spot <= pos["tp"]):
            reason = "PARABOLIC_CLIMAX_TP"
        elif (now - pos["entry_at"]).total_seconds() >= pos["max_hold"]:
            reason = f"TIME_LIMIT_{pos['max_hold'] // 60}MIN"
        elif now.time() >= ABANDON:
            reason = "ABANDON_3:55"
        elif sig == "EXIT_FAST" and not pos.get("exit_fast_noted"):
            pos["exit_fast_noted"] = True
            held = int((now - pos["entry_at"]).total_seconds())
            say(sym, "HOLDING", f"Exit Fast signal at {held // 60}:{held % 60:02d} noted; still holding for "
                f"Parabolic Climax {pos['tp']:.2f} or {pos['max_hold'] // 60}-min limit")
        if reason and _sim_exit(pos, reason, spot, now, qty, say):
            st["position"] = None

    # entries
    if sig not in ENTRY_SIGNALS or st["position"]:
        return
    side = ENTRY_SIGNALS[sig]
    blocked = None
    if st["latch_until"] and now < st["latch_until"]:
        left = int((st["latch_until"] - now).total_seconds())
        blocked = f"holding prior action {st['latch_sig']} ({left // 60}:{left % 60:02d} left)"
    elif in_anchor_block(now):
        blocked = "11:00 anchor transition window (10:55-11:00)"
    elif now.time() >= ENTRY_END:
        blocked = f"past {ENTRY_END:%H:%M} entry window"
    if blocked:
        note = (sig, blocked.split(" (")[0])
        if st["last_note"] != note:
            st["last_note"] = note
            say(sym, "SIGNAL", f"{sig} not taken: {blocked}")
        return
    trade = _sim_enter(sym, side, sig, row, spot, now, qty, nearest, say)
    if trade:
        trades.append(trade)
        st["position"] = trade
        st["latch_sig"], st["latch_until"] = sig, now + timedelta(seconds=ACTION_HOLD_S)
        st["prior_action"] = "Buy Call" if side == "call" else "Buy Put"
        st["extreme"] = spot
        st["last_note"] = None
        if sig.startswith("BUY_"):
            clear_locks(st, side)


def table_line(sym: str, st: dict, now: datetime) -> str:
    r = st["row"]
    if not r:
        return f"{sym:<5} (no data yet)"
    d, g = r["dmx"], r["gamma"]
    lock = lambda side: "[L]" if st[f"{side}_lock"] else ""
    action = plain(r["action_md"])
    if st["latch_until"] and now < st["latch_until"]:
        left = int((st["latch_until"] - now).total_seconds())
        action = f"HELD {st['latch_sig']} {left // 60}:{left % 60:02d} | now: {action}"
    if st["position"]:
        p = st["position"]
        action = f"IN {p['side'].upper()} {p['contract']} since {p['entry_at']:%H:%M:%S} | {action}"
    return (f"{sym:<5} {r['live_spot']:>9.2f} | DMX {d['dmx_score']:+4d} {d['dmx_tier']:<6} | ADX {d['adx_status']} | "
            f"Vol {d['vol_level']}/{d['vol_trend']} | {g['gamma_state']} 0G {g['zero_gamma_level']:.2f} "
            f"({g['distance_pct']:+.2f}%) | C>{r['call_trigger']:.2f}{lock('call')} P<{r['put_trigger']:.2f}{lock('put')} "
            f"TP {r['call_tp']:.2f}/{r['put_tp']:.2f} | {action}")


# ---------------------------------------------------------------- session

def run_take_action_paper(tickers: list[str] | None = None, qty: int = 1, nearest: bool = True,
                          poll_s: float = 5.0, table_every_s: float = 300.0,
                          log_dir: str = "logs", out=print) -> dict:
    tickers = [t.upper() for t in (tickers or eng.WATCHLIST)]
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, f"paper_take_action_{ex._now():%Y-%m-%d}.jsonl")
    log_f = open(log_path, "a", encoding="utf-8")

    def say(sym: str, event: str, msg: str, **data) -> None:
        now = ex._now()
        out(f"{now:%H:%M:%S}  {sym:<5} {event:<12} {msg}")
        log_f.write(json.dumps({"ts": now.isoformat(), "ticker": sym, "event": event, "msg": msg, **data},
                               default=str) + "\n")
        log_f.flush()

    say("-", "START", f"TAKE ACTION PAPER session, no orders will be placed | {', '.join(tickers)} | qty {qty} | "
        f"{'nearest' if nearest else '0DTE'} expiry | log {log_path}")
    say("-", "RULES", f"trigger locks after setup holds {LOCK_AFTER_S // 60}:00 | entry action held "
        f"{ACTION_HOLD_S // 60}:00 | no entries {ANCHOR_BLOCK[0]:%H:%M}-{ANCHOR_BLOCK[1]:%H:%M} or after "
        f"{ENTRY_END:%H:%M} | exits: Parabolic Climax, else after 15 min (entry before 12:00), 5 min "
        f"(12:00-15:30), 2 min (15:31+); Exit Fast is commentary only")
    ex.ensure_login()

    states = {t: new_state() for t in tickers}
    trades: list[dict] = []
    daily, daily_date, bars, bars_at = {}, None, {}, 0.0
    chains: dict[str, list] = {}
    chain_at: dict[str, float] = {}
    short_data: set[str] = set()
    waiting_announced = False
    last_table = 0.0
    try:
        while True:
            now = ex._now()
            holding = any(st["position"] for st in states.values())
            if not ex.market_open(now) and not holding:
                if now.weekday() >= 5 or now.time() >= ex.MARKET_CLOSE:
                    say("-", "CLOSED", "market closed; ending session")
                    break
                if not waiting_announced:
                    say("-", "WAITING", "market opens 09:30 ET; scanning starts then")
                    waiting_announced = True
                time.sleep(poll_s)
                continue

            try:
                if daily_date != now.date():
                    daily, daily_date = fetch_daily(tickers, now), now.date()
                if now.timestamp() - bars_at >= BAR_REFRESH_S:
                    bars, bars_at = fetch_intraday(tickers, now), now.timestamp()
                spots = fetch_spots(tickers)
            except Exception as e:
                say("-", "DATA", f"market data request failed: {e}")
                time.sleep(poll_s)
                continue

            for sym in tickers:
                spot = spots.get(sym)
                if spot is None or sym not in daily or len(bars.get(sym, [])) < MIN_BARS:
                    if sym not in short_data:
                        short_data.add(sym)
                        say(sym, "DATA", f"waiting for data (spot {'ok' if spot else 'missing'}, daily "
                            f"{'ok' if sym in daily else 'missing'}, {len(bars.get(sym, []))} bars)")
                    continue
                short_data.discard(sym)
                if now.timestamp() - chain_at.get(sym, 0.0) >= CHAIN_REFRESH_S:
                    chain_at[sym] = now.timestamp()
                    try:
                        exp, chains[sym] = fetch_chain_greeks(sym, spot)
                        if not chains[sym]:
                            say(sym, "DATA", f"no gamma/OI rows for {exp}; gamma shown as Flip Zone at spot")
                    except Exception as e:
                        chains.setdefault(sym, [])
                        say(sym, "DATA", f"option chain unavailable: {e}")
                try:
                    step(sym, states[sym], now, spot, bars[sym], daily[sym], chains.get(sym, []),
                         qty, nearest, trades, say)
                except Exception as e:
                    say(sym, "ERROR", f"evaluation failed: {e}")

            if now.timestamp() - last_table >= table_every_s:
                last_table = now.timestamp()
                say("-", "REPORT", f"anchor: {eng.resolve_dynamic_anchor(now)['regime']}")
                for sym in tickers:
                    out("    " + table_line(sym, states[sym], now))
            time.sleep(poll_s)
    except KeyboardInterrupt:
        say("-", "STOPPED", "interrupted by user; open paper trades are marked unclosed")
        for t in trades:
            if t["state"] == "HOLDING":
                t["state"] = "UNCLOSED"

    summary = ex._paper_summary(trades, qty)
    say("-", "SUMMARY", summary["headline"], summary=summary)
    for line in summary["lines"]:
        out("    " + line)
    log_f.close()
    return summary
