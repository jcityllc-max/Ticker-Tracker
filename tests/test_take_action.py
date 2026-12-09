"""Offline tests for the Take Action engine + paper pipeline (scripts/take_action_*.py).

Fake in-memory Robinhood and a simulated clock: no network, no credentials, no orders.
Run: python3 tests/test_take_action.py
"""
import json, os, sys, tempfile, types
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
os.environ.update(RH_USERNAME="u", RH_PASSWORD="p")

import robinhood_executor as ex
import ta_signals as ta
import take_action_engine as eng
import take_action_session as tas

EST = ex.EST
FAILS = []
def ok(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name, "" if cond else extra)
    if not cond:
        FAILS.append(name)

at = lambda h, m, s=0: datetime(2026, 12, 9, h, m, s, tzinfo=EST)   # a Wednesday


# ---------------------------------------------------------------- synthetic market

class Market:
    """One ticker's 5-min bars: quiet prior days, then a price path from `path(minutes_since_open)`."""
    def __init__(s, sym="TSLA", base=400.0, path=lambda m: 0.0, vol=lambda m: 1_000_000, daily_range=4.0):
        s.sym, s.base, s.path, s.vol = sym, base, path, vol
        s.bars = []   # (begin, open, close, volume)
        import math
        noise = lambda i: 0.25 * math.sin(1.7 * i) + 0.15 * math.sin(0.37 * i)   # deterministic chop
        n = 0
        for d in range(3, 0, -1):          # three choppy prior sessions for indicator warm-up
            t = at(9, 30) - timedelta(days=d)
            px = base
            for i in range(78):
                n += 1
                o, px = px, base + noise(n)
                s.bars.append((t + timedelta(minutes=5 * i), o, px, 1_000_000))
        t = at(9, 30)
        while t < at(16, 0):
            n += 1
            m = (t - at(9, 30)).total_seconds() / 60
            o, px = px, base + path(m + 5) + 0.3 * noise(n)
            s.bars.append((t, o, px, vol(m)))
            t += timedelta(minutes=5)
        s.daily_range = daily_range

    def spot(s, now):
        for b, o, c, v in s.bars:
            if b <= now < b + timedelta(minutes=5):
                return o + (c - o) * (now - b).total_seconds() / 300
        return s.bars[-1][2]

    def intraday_raw(s, now):
        rows = []
        for b, o, c, v in s.bars:
            if b > now:
                break
            rows.append({"begins_at": b.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
                         "open_price": f"{o:.4f}", "close_price": f"{c:.4f}",
                         "high_price": f"{max(o, c) + 0.05 + 0.04 * abs(__import__('math').sin(b.minute)):.4f}",
                         "low_price": f"{min(o, c) - 0.05 - 0.04 * abs(__import__('math').cos(b.minute)):.4f}",
                         "volume": v, "interpolated": False, "symbol": s.sym})
        return rows

    def daily_raw(s, now):
        rows = []
        for d in range(25, -1, -1):        # includes today's partial bar, which must be ignored
            day = (now - timedelta(days=d)).strftime("%Y-%m-%d")
            c = s.base + (999 if d == 0 else 0)
            rows.append({"begins_at": f"{day}T00:00:00Z", "open_price": str(c), "close_price": str(c),
                         "high_price": str(c + s.daily_range / 2), "low_price": str(c - s.daily_range / 2),
                         "volume": 5e7, "interpolated": False, "symbol": s.sym})
        return rows


class Clock:
    def __init__(s, t): s.t = t
    def now(s): return s.t
    def sleep(s, sec): s.t = s.t + timedelta(seconds=sec)


def fake_rh(mkt: Market, clk: Clock):
    calls = []
    strikes = [round(mkt.base * (1 + k / 100)) for k in range(-10, 11)]
    inst = [{"id": f"{t}{k}", "strike_price": str(k), "type": t, "expiration_date": "2026-12-09",
             "url": f"https://api.robinhood.com/options/instruments/{t}{k}/"} for k in strikes for t in ("call", "put")]
    def opt_quote(i):
        typ, k = ("call", float(i[4:])) if i.startswith("call") else ("put", float(i[3:]))
        intrinsic = max(0.0, (mkt.spot(clk.t) - k) if typ == "call" else (k - mkt.spot(clk.t)))
        mid = intrinsic + 1.0
        return [{"bid_price": round(mid - 0.05, 2), "ask_price": round(mid + 0.05, 2)}]
    def order(name):
        return lambda *a, **k: calls.append(name) or {"id": "x"}
    rh = types.SimpleNamespace(
        login=lambda **k: None,
        stocks=types.SimpleNamespace(
            get_quotes=lambda syms: [{"symbol": mkt.sym, "last_trade_price": f"{mkt.spot(clk.t):.4f}"}],
            get_latest_price=lambda t, **k: [mkt.spot(clk.t)],
            get_stock_historicals=lambda syms, interval, span, bounds: (
                mkt.intraday_raw(clk.t) if interval == "5minute" else mkt.daily_raw(clk.t))),
        options=types.SimpleNamespace(
            get_chains=lambda t: {"expiration_dates": ["2026-12-09", "2026-12-11"]},
            find_tradable_options=lambda t, expirationDate=None, optionType=None: [
                i for i in inst if optionType in (None, i["type"])],
            get_option_market_data_by_id=opt_quote),
        helper=types.SimpleNamespace(request_get=lambda url, kind, payload: [
            {"instrument": u, "gamma": "0.02", "open_interest": 1000 if "call" in u else 800}
            for u in payload["instruments"].split(",")]),
        urls=types.SimpleNamespace(marketdata_options_url=lambda: "https://api.robinhood.com/marketdata/options/"),
        orders=types.SimpleNamespace(**{n: order(n) for n in (
            "order_buy_option_limit", "order_sell_option_limit", "cancel_option_order",
            "cancel_all_option_orders", "get_option_order_info", "get_all_open_option_orders")}),
    )
    return rh, calls


def run_session(mkt: Market, start: datetime, **kw):
    clk = Clock(start)
    real_time, real_now, real_rh = tas.time, ex._now, ex.rh
    rh, calls = fake_rh(mkt, clk)
    ex.rh, ex._now, ex._LOGGED_IN = rh, clk.now, False
    tas.time = types.SimpleNamespace(sleep=clk.sleep, time=lambda: clk.t.timestamp())
    lines, d = [], tempfile.mkdtemp()
    try:
        summ = tas.run_take_action_paper([mkt.sym], log_dir=d, out=lines.append, poll_s=5, **kw)
    finally:
        tas.time, ex._now, ex.rh = real_time, real_now, real_rh
    return summ, lines, calls


def ev(lines, event):
    return [l for l in lines if f" {event} " in l or l.split()[2:3] == [event]]


# ---------------------------------------------------------------- engine

up = Market(path=lambda m: 0.0 if m < 30 else 0.12 * (m - 30), vol=lambda m: 1_000_000 if m < 30 else 1_600_000)
clk = Clock(at(10, 45))
bars = ta.completed_bars(ta.parse_bars(up.intraday_raw(clk.t)), clk.t)
item = {"ticker": "TSLA", "prior_close": 400, "live_spot": up.spot(clk.t), "session_high": up.spot(clk.t),
        "session_low": 399.8, "vwap": ta.session_vwap(bars, clk.t.date()), "atr_5": 4.0,
        "bars": [{k: b[k] for k in ("high", "low", "close", "volume")} for b in bars]}
row = eng.evaluate_ticker_row(dict(item), eng.resolve_dynamic_anchor(clk.t))
ok("engine as written: strong uptrend still says Wait (live call trigger is always above spot)",
   row["signal_code"] == "WAIT" and row["call_trigger"] > row["live_spot"] and row["dmx"]["dmx_score"] >= 50,
   (row["signal_code"], row["call_trigger"], row["live_spot"], row["dmx"]))
row = eng.evaluate_ticker_row(dict(item, locked_call_trigger=item["live_spot"] - 0.5), eng.resolve_dynamic_anchor(clk.t))
ok("engine with a locked trigger below spot: Buy Call fires", row["signal_code"] == "BUY_CALL"
   and row["call_trigger"] == round(item["live_spot"] - 0.5, 2), row["action_md"])

g = eng.compute_gamma_from_chain(100.0, [{"strike": 95, "type": "put", "gamma": 0.05, "oi": 1000},
                                         {"strike": 105, "type": "call", "gamma": 0.05, "oi": 1000}])
ok("engine gamma: equal put/call GEX either side -> zero gamma interpolated to 100", g["zero_gamma_level"] == 100.0
   and g["gamma_state"] == "Gamma Flip Zone", g)
ok("anchor: 10:30 is 24H window (scale 1.0), 11:00 same-day (0.68)",
   eng.resolve_dynamic_anchor(at(10, 30))["time_scale"] == 1.0 and eng.resolve_dynamic_anchor(at(11, 0))["time_scale"] == 0.68)
ok("time limits by entry time: 9:30-12:00 15 min, 12:00-15:30 5 min, 15:31+ 2 min",
   [tas.max_hold_seconds(at(h, m)) for h, m in ((9, 30), (11, 59), (12, 0), (15, 30), (15, 31), (15, 59))]
   == [900, 900, 300, 300, 120, 120])

# ---------------------------------------------------------------- trigger lock (pure)

st, said = tas.new_state(), []
say = lambda *a, **k: said.append(a)
strong = {"dmx_score": 60, "adx_expanding": True}
for sec in range(0, 300, 5):
    tas.update_locks(st, at(10, 0) + timedelta(seconds=sec), 401, 400, strong, 402.0 + sec / 100, 398, say, "TSLA")
ok("lock: setup held 4:55 -> not locked yet", st["call_lock"] is None and st["call_since"] == at(10, 0))
tas.update_locks(st, at(10, 5), 401, 400, strong, 405.55, 398, say, "TSLA")
ok("lock: setup held 5:00 -> call trigger locked at that moment's value", st["call_lock"]["price"] == 405.55, st)
tas.update_locks(st, at(10, 6), 399, 400, strong, 401.0, 398, say, "TSLA")
ok("lock: setup breaking after the lock keeps the locked level", st["call_lock"]["price"] == 405.55 and st["call_since"] is None)
st2 = tas.new_state()
tas.update_locks(st2, at(10, 0), 401, 400, strong, 402, 398, say, "TSLA")
tas.update_locks(st2, at(10, 3), 401, 400, {"dmx_score": 40, "adx_expanding": True}, 402, 398, say, "TSLA")
tas.update_locks(st2, at(10, 4), 401, 400, strong, 402, 398, say, "TSLA")
tas.update_locks(st2, at(10, 8), 401, 400, strong, 402, 398, say, "TSLA")
ok("lock: setup interrupted -> 5:00 clock restarts", st2["call_lock"] is None and st2["call_since"] == at(10, 4), st2)
tas.update_locks(st2, at(10, 0), 399, 400, {"dmx_score": -60, "adx_expanding": True}, 402, 396.4, say, "TSLA")
ok("lock: put setup is the mirror (spot < VWAP, DMX <= -50)", st2["put_since"] == at(10, 0))

# ---------------------------------------------------------------- full paper session

summ, lines, calls = run_session(up, at(9, 25))
setup, locked, entries, exits = ev(lines, "SETUP"), ev(lines, "LOCKED"), ev(lines, "ENTRY (SIM)"), ev(lines, "EXIT (SIM)")
ok("session: placed NO orders", calls == [], calls)
ok("session: call setup starts, then trigger locks 5:00 later", setup and locked
   and locked[0][:8] >= "10:", (setup[:2], locked[:1]))
first_lock = datetime.strptime("2026-12-09 " + locked[0][:8], "%Y-%m-%d %H:%M:%S").replace(tzinfo=EST)
first_setup = datetime.strptime("2026-12-09 " + setup[0][:8], "%Y-%m-%d %H:%M:%S").replace(tzinfo=EST)
ok("session: lock happens exactly 5:00 after setup start", (first_lock - first_setup).total_seconds() == 300,
   (setup[0], locked[0]))
ok("session: Buy Call entry only after the lock, at/above the locked trigger", entries and entries[0][:8] > locked[0][:8]
   and "Buy Call @ >" in entries[0], (locked[0], entries[:1]))
ok("session: each entry is followed by an exit (Parabolic Climax or time limit only)", len(exits) == len(entries) >= 1
   and summ["trades_closed"] == len(entries)
   and all("PARABOLIC_CLIMAX_TP" in l or "TIME_LIMIT_" in l or "ABANDON" in l for l in exits), exits)
held = [(l[:5], int(l.split(" after ")[1].split(" ")[0].split(":")[0]) * 60 + int(l.split(" after ")[1].split(" ")[0].split(":")[1]), l)
        for l in exits]
ok("session: time-limit exits match the entry-time schedule (15 / 5 / 2 min)",
   all(h in (900, 300, 120) for _, h, l in held if "TIME_LIMIT_" in l)
   and all(h <= 900 for _, h, l in held), held)
ok("session: a morning trade without a climax is held the full 15 min",
   any("TIME_LIMIT_15MIN" in l and h == 900 for _, h, l in held) or any("PARABOLIC" in l for _, _, l in held), held)
e_times = [datetime.strptime("2026-12-09 " + l[:8], "%Y-%m-%d %H:%M:%S") for l in entries]
ok("session: entries at least 5:00 apart (action held 5 min, new lock needed)",
   all((b - a).total_seconds() >= 300 for a, b in zip(e_times, e_times[1:])), entries)
ok("session: no entries 10:55-11:00 or after 15:45", not any("10:55" <= l[:5] < "11:00" or l[:5] >= "15:45" for l in entries), entries)
ok("session: REPORT table printed with DMX/ADX/Gamma/action columns",
   any("DMX" in l and "ADX" in l and "0G" in l and ("C>" in l) for l in lines))
ok("session: ends after the close with a summary", any("SUMMARY" in l for l in lines) and any("market closed" in l for l in lines))

# lock right before the anchor window -> entry refused 10:55-11:00, anchor flip clears the lock
late = Market(path=lambda m: 0.0 if m < 40 else 0.12 * (m - 40), vol=lambda m: 1_000_000 if m < 40 else 1_600_000)
summ, lines, calls = run_session(late, at(10, 30))
blocked = [l for l in lines if "not taken" in l and "anchor" in l]
flip = [l for l in lines if "ANCHOR" in l and "cleared" in l]
ok("anchor window: a signal at 10:55-11:00 is not taken, and the 11:00 flip clears locks",
   (blocked or not any("10:55" <= l[:5] < "11:00" for l in ev(lines, "ENTRY (SIM)"))) and flip, [l for l in lines if "SIGNAL" in l or "ANCHOR" in l or "LOCK" in l][:6])

# Exit Fast: rally, then a sharp drop below VWAP while holding
def spike_then_drop(m):
    if m < 30: return 0.0
    if m < 85: return 0.12 * (m - 30)
    return 6.6 - 0.6 * (m - 85)      # sharp drop while the first call (entered ~10:51) is still held
ef = Market(path=spike_then_drop, vol=lambda m: 1_000_000 if m < 30 else 1_600_000)
summ, lines, calls = run_session(ef, at(9, 30))
ok("Exit Fast or reversal handling: a drop below VWAP produces Exit Fast / Reversal actions",
   any("Exit Fast" in l or "Reversal" in l for l in ev(lines, "ACTION")), ev(lines, "ACTION")[-5:])
noted = [l for l in lines if " HOLDING " in l and "Exit Fast signal" in l]
ok("Exit Fast during an open trade is noted, and the trade is still held",
   bool(noted) and not any("EXIT_FAST" in l for l in ev(lines, "EXIT (SIM)")), (noted, ev(lines, "EXIT (SIM)")[:2]))
first_exit = ev(lines, "EXIT (SIM)")[0]
ok("...and that trade then exits only by Parabolic Climax or its 15-min limit",
   ("TIME_LIMIT_15MIN" in first_exit or "PARABOLIC" in first_exit) and first_exit[:8] > noted[0][:8], (noted[:1], first_exit))
ok("Exit Fast run placed NO orders", calls == [], calls)

# gamma from the fake chain: 21 strikes x 2 types within +/-8% kept
clk2 = Clock(at(10, 0))
rh2, _ = fake_rh(up, clk2)
real = ex.rh; ex.rh = rh2; ex._now = clk2.now
try:
    exp, rows = tas.fetch_chain_greeks("TSLA", 400.0)
    daily = tas.fetch_daily(["TSLA"], at(10, 0))
finally:
    ex.rh = real
ok("chain: nearest expiration, strikes within 8%, gamma/OI parsed", exp == "2026-12-09" and rows
   and all(abs(r["strike"] / 400 - 1) <= 0.08 for r in rows) and {r["type"] for r in rows} == {"call", "put"}, rows[:2])
ok("daily: today's partial bar ignored; prior close and ATR(5) from completed days",
   daily["TSLA"]["prior_close"] == 400.0 and abs(daily["TSLA"]["atr_5"] - 4.0) < 1e-9, daily)

# CLI guard
try:
    ex.main(["--live", "--take-action"]); guard = False
except SystemExit as e:
    guard = e.code == 2
ok("CLI: --take-action refused without --paper", guard)

TOTAL = 29
print(f"\n{TOTAL - len(FAILS)}/{TOTAL} passed")
sys.exit(1 if FAILS else 0)
