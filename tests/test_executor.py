"""Offline tests for scripts/robinhood_executor.py.

Uses a fake in-memory Robinhood: no network, no credentials, no orders.
Run: python3 tests/test_executor.py
"""
import json, os, sys, tempfile, time, threading, types
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
os.environ.update(RH_USERNAME="u", RH_PASSWORD="p")
import robinhood_executor as ex

ex.POLL_S = 0; ex.SPOT_POLL_S = 0.01; ex.ENTRY_FILL_TIMEOUT_S = 0.05; ex.EXIT_FILL_TIMEOUT_S = 0.05
from datetime import datetime
IN_HOURS = datetime(2026, 12, 8, 10, 0, tzinfo=ex.EST)  # Tuesday 10:00 ET
ex._now = lambda: IN_HOURS

class FakeRH:
    """Scriptable fake of the robin_stocks calls the executor uses."""
    def __init__(s, spots, bid=1.00, ask=1.10, entry_fill=None, exit_fills=None, positions=None, quote_fn=None):
        s.spots = list(spots); s.bid, s.ask = bid, ask; s.quote_fn = quote_fn; s.last_spot = None
        s.entry_fill = entry_fill            # qty that fills on entry (None = all)
        s.exit_fills = list(exit_fills or [])  # qty filled per exit attempt (default: all)
        s.orders = {}; s.calls = []; s.positions = positions or []; s.lock = threading.Lock()
        s.login = lambda **k: None
        s.stocks = types.SimpleNamespace(get_latest_price=s._spot)
        s.options = types.SimpleNamespace(
            find_tradable_options=lambda *a, **k: [{"id": f"opt{x}", "strike_price": str(x), "type": k.get("optionType") or "call", "url": f"https://api.robinhood.com/options/instruments/opt{x}/"} for x in (598, 600, 602)],
            get_option_market_data_by_id=lambda i: [s.quote_fn(s.last_spot) if s.quote_fn else {"bid_price": s.bid, "ask_price": s.ask}],
            get_open_option_positions=lambda: s.positions,
            get_option_instrument_data_by_id=lambda i: {"expiration_date": "2026-12-07", "strike_price": "600.0", "type": "call"},
        )
        s.orders_ns = types.SimpleNamespace(
            order_buy_option_limit=s._buy, order_sell_option_limit=s._sell,
            get_option_order_info=lambda i: s.orders[i], cancel_option_order=s._cancel,
            get_all_open_option_orders=lambda: [{"id": "stale"}], cancel_all_option_orders=lambda: s.calls.append(("cancel_all",)),
        )
        s.profiles = types.SimpleNamespace(load_account_profile=lambda: {"buying_power": "1000"})
    def _spot(s, t, **k):
        with s.lock:
            s.last_spot = s.spots.pop(0) if len(s.spots) > 1 else s.spots[0]
            return [s.last_spot]
    def _new(s, kind, qty, fill, price):
        with s.lock:
            oid = f"{kind}{len(s.orders)}"
            s.orders[oid] = {"id": oid, "state": "filled" if fill == qty else "queued", "processed_quantity": str(fill), "_q": qty}
            s.calls.append((kind, qty, price)); return {"id": oid}
    def _buy(s, **k):
        return s._new("buy", k["quantity"], k["quantity"] if s.entry_fill is None else s.entry_fill, k["price"])
    def _sell(s, **k):
        f = s.exit_fills.pop(0) if s.exit_fills else k["quantity"]
        return s._new("sell", k["quantity"], min(f, k["quantity"]), k["price"])
    def _cancel(s, oid):
        s.calls.append(("cancel", oid)); s.orders[oid]["state"] = "cancelled"

def use(fake):
    ex.rh = types.SimpleNamespace(login=fake.login, stocks=fake.stocks, options=fake.options,
                                  orders=fake.orders_ns, profiles=fake.profiles)
    ex._LOGGED_IN = False
    return fake

def scalp(**kw):
    a = dict(ticker="SPY", action="BUY_CALL", trigger_price=600, take_profit_climax=603,
             abandon_invalid_price=598, max_hold_seconds=5, qty=1, dry_run=False); a.update(kw)
    r = ex.execute_single_0dte_scalp(**a)
    try: return json.loads(r)
    except Exception: return r

FAILS = []
def ok(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name, extra if not cond else "")
    if not cond: FAILS.append(name)

# 1 entry never fills -> cancelled, no sell
f = use(FakeRH([601], entry_fill=0)); r = scalp()
ok("entry unfilled -> ENTRY_NOT_FILLED, cancelled, no sell", r["status"] == "ENTRY_NOT_FILLED" and ("cancel", "buy0") in f.calls and not any(c[0]=="sell" for c in f.calls), r)
# 2 partial entry -> only filled qty sold
f = use(FakeRH([601, 603.5], entry_fill=1)); r = scalp(qty=3)
ok("partial entry 1/3 -> sells 1", r["qty_entered"] == 1 and [c for c in f.calls if c[0]=="sell"][0][1] == 1 and r["status"]=="COMPLETED", (r, f.calls))
# 3 exit misses once then fills at lower price
f = use(FakeRH([601, 603.5], exit_fills=[0, 1])); r = scalp()
sells = [c for c in f.calls if c[0]=="sell"]
ok("exit re-prices lower and completes", r["status"]=="COMPLETED" and len(sells)==2 and sells[1][2] < sells[0][2] and r["exit_reason"]=="PARABOLIC_CLIMAX_TP", (r, sells))
# 4 exit never fills -> loud incomplete status
f = use(FakeRH([601, 597], exit_fills=[0]*10)); r = scalp()
ok("exit never fills -> EXIT_INCOMPLETE, qty_still_open=1", r["status"].startswith("EXIT_INCOMPLETE") and r["qty_still_open"]==1 and r["exit_reason"]=="INVALIDATION_STOP", r)
# 5 missing ask -> error, no order
f = use(FakeRH([601], ask=None)); r = scalp()
ok("missing ask -> error, no orders", isinstance(r, str) and "No usable quote" in r and not f.calls, r)
# 6 dry run: no orders, real quote data
f = use(FakeRH([601])); r = scalp(dry_run=True)
ok("dry-run quotes but places no orders", r["status"]=="DRY_RUN_WOULD_ENTER" and r["entry_limit"]==1.12 and r["contract"].endswith("$600.0 CALL") and not f.calls, r)
# 7 timer exit
f = use(FakeRH([601, 601.5])); r = scalp(max_hold_seconds=0.1)
ok("max hold timer exit", r["exit_reason"]=="MAX_HOLD_TIMER" and r["status"]=="COMPLETED", r)
# 8 flatten skips shorts, cancels open orders
f = use(FakeRH([600], positions=[{"chain_symbol":"SPY","type":"long","quantity":"2","option_id":"a"},
                                  {"chain_symbol":"QQQ","type":"short","quantity":"1","option_id":"b"}]))
r = json.loads(ex.emergency_flatten_all())
sells = [c for c in f.calls if c[0]=="sell"]
ok("flatten: cancels open orders, sells long only, lists short", ("cancel_all",) in f.calls and len(sells)==1 and sells[0][1]==2 and r["short_positions_not_touched"][0]["symbol"]=="QQQ", (r, f.calls))
# 9 batch runs in parallel + skip + filter
cmds = {"abandon_cutoff_est": "2099-01-01T15:30:00-05:00", "commands": [
    {"ticker": t, "action": "BUY_CALL", "trigger_price": 600, "take_profit_climax": 999, "abandon_invalid_price": 1, "max_hold_seconds": 0.5}
    for t in ("SPY","QQQ","IWM")] + [{"ticker":"DIA","action":"NO_TRADE"}]}
p = os.path.join(tempfile.mkdtemp(), "cmds.json"); json.dump(cmds, open(p, "w"))
f = use(FakeRH([601])); t0 = time.time(); out = ex.arm_take_action_batch(p, dry_run=False); dt = time.time()-t0
ok("batch: 3 trades held 0.5s each finish in parallel (<1.2s)", dt < 1.2 and out.count('"COMPLETED"')==3 and "[SKIP] DIA" in out, (dt, out))
# 10 batch past cutoff
cmds["abandon_cutoff_est"] = "2000-01-01T09:00:00-05:00"; json.dump(cmds, open(p, "w"))
ok("batch past cutoff abandons", ex.arm_take_action_batch(p).startswith("[ABANDONED BATCH]"))
# 11 CLI --dry-run
cmds["abandon_cutoff_est"] = "2099-01-01T15:30:00"; json.dump(cmds, open(p, "w"))  # naive time also accepted
f = use(FakeRH([601])); rc = ex.main(["--dry-run", "--commands", p, "--tickers", "spy"])
ok("CLI --dry-run runs batch, no orders", rc == 0 and not f.calls)


# 12 live guard: no entries outside market hours
ex._now = lambda: datetime(2026, 12, 8, 8, 0, tzinfo=ex.EST)
f = use(FakeRH([601])); r = scalp()
ok("live: pre-market -> MARKET CLOSED, no orders", isinstance(r, str) and r.startswith("[MARKET CLOSED") and not f.calls, r)
ex._now = lambda: IN_HOURS

# ---------------- paper mode, on a simulated clock (sleep advances the clock; nothing really waits)
class Clock:
    def __init__(s, start): s.t = start
    def now(s): return s.t
    def sleep(s, sec):
        from datetime import timedelta
        s.t = s.t + timedelta(seconds=sec)

def paper(fake, commands, start, **kw):
    clk = Clock(start); real_time = ex.time
    ex._now = clk.now; ex.time = types.SimpleNamespace(sleep=clk.sleep, time=lambda: clk.t.timestamp())
    use(fake); lines = []
    d = tempfile.mkdtemp(); path = os.path.join(d, "cmds.json"); json.dump(commands, open(path, "w"))
    try:
        summ = ex.run_paper_session(path, poll_s=2, heartbeat_s=60, log_dir=os.path.join(d, "logs"), out=lines.append, **kw)
    finally:
        ex.time = real_time; ex._now = lambda: IN_HOURS
    log = [json.loads(x) for x in open(os.path.join(d, "logs", os.listdir(os.path.join(d, "logs"))[0]))]
    return summ, lines, log

def cmd(t, a, trig, tp, stop, hold=360): return {"ticker": t, "action": a, "trigger_price": trig, "take_profit_climax": tp, "abandon_invalid_price": stop, "max_hold_seconds": hold}
call_quote = lambda spot: {"bid_price": round(max(0.05, 1.0 + (spot - 600) * 0.5), 2), "ask_price": round(max(0.10, 1.1 + (spot - 600) * 0.5), 2)}
T10 = datetime(2026, 12, 8, 10, 0, tzinfo=ex.EST)

# P1 trigger -> TP, profit, no orders
f = FakeRH([599, 599.5, 600.5, 601, 602, 603.1], quote_fn=call_quote)
summ, lines, log = paper(f, {"abandon_cutoff_est": "2026-12-08T15:30:00", "commands": [cmd("SPY", "BUY_CALL", 600, 603, 598)]}, T10)
ok("paper: trigger -> sim entry -> TP exit with profit", summ["trades_closed"] == 1 and summ["pnl"] > 0 and any("PARABOLIC_CLIMAX_TP" in l for l in lines), lines)
ok("paper: placed NO orders and cancelled nothing", f.calls == [], f.calls)
ok("paper: wrote JSONL log with entry/exit/summary", [e["event"] for e in log if e["event"] in ("ENTRY (SIM)", "EXIT (SIM)", "SUMMARY")] == ["ENTRY (SIM)", "EXIT (SIM)", "SUMMARY"], log)
ok("paper: limit-price P&L is worse than bid/ask P&L", summ["pnl_at_limits"] < summ["pnl"], summ)

# P2 put never triggers -> abandoned at cutoff
f = FakeRH([516], quote_fn=call_quote)
summ, lines, _ = paper(f, {"abandon_cutoff_est": "2026-12-08T10:05:00", "commands": [cmd("QQQ", "BUY_PUT", 515, 512, 516.5)]}, T10)
ok("paper: no trigger -> ABANDONED at cutoff, heartbeat shows distance", summ["states"]["QQQ:BUY_PUT"] == "ABANDONED" and any("WATCHING" in l and "1.00 away" in l for l in lines), lines)

# P3 starts pre-market: waits, then trades after the open
f = FakeRH([601], quote_fn=call_quote)
summ, lines, _ = paper(f, {"abandon_cutoff_est": "2026-12-08T15:30:00", "commands": [cmd("SPY", "BUY_CALL", 600, 999, 1, hold=60)]}, datetime(2026, 12, 8, 9, 29, tzinfo=ex.EST))
entry = next(l for l in lines if "ENTRY (SIM)" in l)
ok("paper: pre-market waits, first entry at/after 09:30", any("WAITING" in l for l in lines) and entry >= "09:30" and summ["states"]["SPY:BUY_CALL"] == "CLOSED", lines)

# P4 still holding near the close -> forced MARKET_CLOSE exit
f = FakeRH([601], quote_fn=call_quote)
summ, lines, _ = paper(f, {"abandon_cutoff_est": "2026-12-08T16:00:00", "commands": [cmd("SPY", "BUY_CALL", 600, 999, 1, hold=99999)]}, datetime(2026, 12, 8, 15, 50, tzinfo=ex.EST))
ok("paper: held into 15:58 -> MARKET_CLOSE exit", any("MARKET_CLOSE" in l for l in lines) and summ["trades_closed"] == 1, lines)

# P5 triggered but no usable quote -> retries then NO_ENTRY
f = FakeRH([601], ask=None)
summ, lines, _ = paper(f, {"abandon_cutoff_est": "2026-12-08T15:30:00", "commands": [cmd("SPY", "BUY_CALL", 600, 603, 598), {"ticker": "DIA", "action": "NO_TRADE"}]}, T10)
ok("paper: missing quotes -> NO_ENTRY after retries; NO_TRADE skipped", summ["states"]["SPY:BUY_CALL"] == "NO_ENTRY" and any("SKIP" in l and "DIA" in l for l in lines) and f.calls == [], lines)


# ---------------- technical signals (ta_signals.py) and signal-driven paper mode
import ta_signals as ta
from datetime import timedelta, timezone

def synth_raw(trend_start, slope, base=600.0, vol_base=1000, vol_trend=2200, days_back=1, end=None):
    """Robinhood-style raw 5-min bars: a quiet prior day, a quiet open, then a steady trend with heavier volume."""
    rows, rnd = [], __import__("random").Random(3)
    day0 = trend_start.replace(hour=9, minute=30) - timedelta(days=days_back)
    def add(t, o, c, v):
        h, l = max(o, c) + 0.05, min(o, c) - 0.05
        rows.append({"begins_at": t.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"), "open_price": f"{o:.4f}",
                     "close_price": f"{c:.4f}", "high_price": f"{h:.4f}", "low_price": f"{l:.4f}",
                     "volume": v, "session": "reg", "interpolated": False, "symbol": "TSLA"})
    px = base
    for i in range(78):  # prior day, choppy
        o = px; px = base + rnd.uniform(-0.3, 0.3); add(day0 + timedelta(minutes=5 * i), o, px, vol_base)
    t = trend_start.replace(hour=9, minute=30)
    while t < (end or trend_start.replace(hour=15, minute=55)):
        o = px
        px = px + slope if t >= trend_start else base + rnd.uniform(-0.3, 0.3)
        add(t, o, px, vol_trend if t >= trend_start else vol_base)
        t += timedelta(minutes=5)
    return rows

up_raw = synth_raw(datetime(2026, 12, 8, 10, 0, tzinfo=ex.EST), +0.6)
dn_raw = synth_raw(datetime(2026, 12, 8, 10, 0, tzinfo=ex.EST), -0.6)
at = lambda h, m: datetime(2026, 12, 8, h, m, tzinfo=ex.EST)

# S1 / S2 rules
bars = ta.completed_bars(ta.parse_bars(up_raw), at(10, 30))
r = ta.evaluate(bars, spot=bars[-1]["close"])
ok("signals: uptrend + volume -> BUY_CALL with TP above / stop below", r["signal"] == "BUY_CALL" and r["levels"]["take_profit"] > r["levels"]["entry_ref"] > r["levels"]["stop"], ta.describe(r))
bars = ta.completed_bars(ta.parse_bars(dn_raw), at(10, 30))
r = ta.evaluate(bars, spot=bars[-1]["close"])
ok("signals: downtrend + volume -> BUY_PUT with TP below / stop above", r["signal"] == "BUY_PUT" and r["levels"]["take_profit"] < r["levels"]["entry_ref"] < r["levels"]["stop"], ta.describe(r))
# S3 quiet market -> no signal; S4 warm-up; S5 forming bar excluded
bars = ta.completed_bars(ta.parse_bars(up_raw), at(9, 55))
r = ta.evaluate(bars)
ok("signals: choppy open -> no signal (ADX low / volume normal)", r["ready"] and r["signal"] is None, ta.describe(r))
r = ta.evaluate(ta.parse_bars(up_raw)[:10])
ok("signals: too few bars -> warming up, no signal", not r["ready"] and r["signal"] is None and "warming up" in r["note"], r)
cb = ta.completed_bars(ta.parse_bars(up_raw), at(10, 52))
ok("signals: bar still forming (10:50) is excluded at 10:52", cb[-1]["t"] == at(10, 45), cb[-1]["t"])

# S6 full signal-driven paper session on a simulated clock
def signal_paper(raw, start, **kw):
    clk = Clock(start); real_time = ex.time
    ex._now = clk.now; ex.time = types.SimpleNamespace(sleep=clk.sleep, time=lambda: clk.t.timestamp())
    parsed = ta.parse_bars(raw)
    def spot_now():
        done = [b for b in parsed if b["t"] <= clk.t]
        return done[-1]["close"] if done else parsed[0]["open"]
    f = FakeRH([0], quote_fn=lambda _s: call_quote(spot_now()))
    use(f)
    ex.rh.stocks = types.SimpleNamespace(
        get_latest_price=lambda t, **k: [spot_now()],
        get_stock_historicals=lambda t, **k: [r for r in raw if datetime.fromisoformat(r["begins_at"].replace("Z", "+00:00")) <= clk.t])
    ex.rh.options.get_chains = lambda t: {"expiration_dates": ["2026-12-11", "2026-12-18"]}
    lines, d = [], tempfile.mkdtemp()
    try:
        summ = ex.run_signal_paper_session(["tsla"], log_dir=d, out=lines.append, poll_s=5, heartbeat_s=300, **kw)
    finally:
        ex.time = real_time; ex._now = lambda: IN_HOURS
    return summ, lines, f

summ, lines, f = signal_paper(up_raw, at(9, 25), max_hold_seconds=600)
sig_lines = [l for l in lines if " SIGNAL " in l]
ok("signal paper: waits for open, prints ANALYSIS each bar", any("WAITING" in l for l in lines) and sum(" ANALYSIS " in l for l in lines) > 50, lines[:6])
ok("signal paper: BUY_CALL signal -> simulated entry and exit", summ["trades_closed"] >= 1 and summ["trades"][0]["action"] == "BUY_CALL" and any("ENTRY (SIM)" in l for l in lines), sig_lines)
ok("signal paper: one entry per fresh signal (no re-entry while signal stays on)", len([l for l in lines if "ENTRY (SIM)" in l]) == 1, sig_lines)
ok("signal paper: placed NO orders", f.calls == [], f.calls)
ok("signal paper: ends after the close", "CLOSED" in lines[-len(summ["lines"]) - 2] or any("market closed" in l for l in lines), lines[-4:])

# S7 no 0DTE contract -> NO ENTRY; with nearest expiry -> trades the nearest listed date
orig = FakeRH.__init__
summ, lines, f = signal_paper(up_raw, at(9, 25), max_hold_seconds=600)
ex_find = ex.find_0dte_atm_option
seen = {}
def no_0dte(t, typ, spot, nearest=False):
    if not nearest: raise RuntimeError(f"No 0DTE {typ} contracts found for {t} on 2026-12-08")
    seen["exp"] = ex.nearest_expiration(t); return {"id": "x", "strike": 640.0, "expiration": seen["exp"], "type": typ, "bid": 1.0, "ask": 1.1}
ex.find_0dte_atm_option = no_0dte
try:
    summ, lines, _ = signal_paper(up_raw, at(9, 25), max_hold_seconds=600)
    ok("signal paper: no 0DTE contract -> NO ENTRY", any("NO ENTRY" in l and "0DTE" in l for l in lines) and summ["trades_closed"] == 0, [l for l in lines if "NO ENTRY" in l or "SIGNAL" in l])
    summ, lines, _ = signal_paper(up_raw, at(9, 25), max_hold_seconds=600, nearest=True)
    ok("signal paper: --nearest-expiry uses earliest listed expiration", seen.get("exp") == "2026-12-11" and summ["trades_closed"] >= 1, seen)
finally:
    ex.find_0dte_atm_option = ex_find

# CLI guard: --watch never runs live
try:
    ex.main(["--live", "--watch", "TSLA"]); guard = False
except SystemExit as e:
    guard = e.code == 2
ok("CLI: --watch is refused without --paper", guard)

# ---------------------------------------------------------------- .env loading
import tempfile as _tf
from pathlib import Path as _P
_d = _P(_tf.mkdtemp()); _env = _d / ".env"
_env.write_text('# comment\nRH_USERNAME=me@example.com\nexport RH_PASSWORD="p=ss word"\nRH_TOTP_SECRET=\nTT_SHELL_WINS=file\n')
for _k in ("RH_USERNAME", "RH_PASSWORD", "RH_TOTP_SECRET"):
    os.environ.pop(_k, None)
os.environ["TT_SHELL_WINS"] = "shell"
_loaded = ex.load_env_file(_env)
ok(".env: loads values (quotes, export, '=' inside), skips blanks, shell values win",
   os.environ.get("RH_USERNAME") == "me@example.com" and os.environ.get("RH_PASSWORD") == "p=ss word"
   and "RH_TOTP_SECRET" not in os.environ and os.environ["TT_SHELL_WINS"] == "shell"
   and sorted(_loaded) == ["RH_PASSWORD", "RH_USERNAME"], _loaded)
for _k in ("RH_USERNAME", "RH_PASSWORD", "TT_SHELL_WINS"):
    os.environ.pop(_k, None)
ex.save_env_values({"NTFY_TOPIC": "a1", "NTFY_REPLY_TOPIC": "b2"}, _env)
ex.save_env_values({"NTFY_TOPIC": "c3"}, _env)
_txt = _env.read_text()
ok(".env: setup writes NTFY topics, replaces on rerun, keeps the login lines",
   "NTFY_TOPIC=c3" in _txt and "a1" not in _txt and "NTFY_REPLY_TOPIC=b2" in _txt
   and 'RH_PASSWORD="p=ss word"' in _txt and _txt.count("NTFY_TOPIC=") == 1, _txt)
_new = _d / "fresh.env"
ex.save_env_values({"NTFY_TOPIC": "x"}, _new)
ok(".env: created from the template when missing", _new.read_text().startswith("# Private settings")
   and "RH_USERNAME=" in _new.read_text() and "NTFY_TOPIC=x" in _new.read_text())

# ---------------------------------------------------------------- option tick grid
tt = ex.to_tick
ok("ticks: under $3 in pennies, from $3 in nickels; buys round down, premium sells round up",
   tt(7.425, "down") == 7.40 and tt(7.44, "up") == 7.45 and tt(2.993, "down") == 2.99 and tt(2.991, "up") == 3.00
   and tt(3.02, "down") == 3.00 and tt(3.00, "up") == 3.00 and tt(76.43, "down") == 76.40 and tt(0.004, "down") == 0.01,
   [tt(7.425), tt(7.44, "up"), tt(2.991, "up"), tt(3.02), tt(0.004)])
penny = {"below_tick": 0.01, "above_tick": 0.01, "cutoff_price": 3.00}
ok("ticks: a contract's own min_ticks win (penny-everywhere contract keeps 7.42)",
   tt(7.425, "down", penny) == 7.42 and ex._parse_ticks({"below_tick": "0.01", "above_tick": "0.05", "cutoff_price": "3.00"})
   == ex.DEFAULT_TICKS and ex._parse_ticks(None) == ex.DEFAULT_TICKS)
ok("ticks: climax sell 7.25/7.60 -> 7.45 (not 7.44), midpoint close -> 7.40 (not 7.43), never above the ask",
   ex.climax_sell_price(7.25, 7.60) == 7.45 and ex.mid_sell_price(7.25, 7.60) == 7.40
   and ex.climax_sell_price(7.55, 7.60) <= 7.60 and ex.climax_sell_price(1.00, 1.20) == 1.11)

_real_rh, _real_now = ex.rh, ex._now
def _rh_with(ticks, bid, ask):
    return types.SimpleNamespace(
        options=types.SimpleNamespace(
            find_tradable_options=lambda *a, **k: [{"id": "tk1", "strike_price": "365", "type": "call",
                                                   "expiration_date": "2026-12-14", "min_ticks": ticks}],
            get_option_market_data_by_id=lambda oid: [{"bid_price": str(bid), "ask_price": str(ask)}]))
try:
    ex._now = lambda: datetime(2026, 12, 14, 12, 0, tzinfo=ex.EST)
    ex.rh = _rh_with({"above_tick": "0.05", "below_tick": "0.01", "cutoff_price": "3.00"}, 7.25, 7.60)
    o1 = ex.find_0dte_atm_option("TSLA", "call", 362.0, target_strike=367.0)
    ex.rh = _rh_with({"above_tick": "0.01", "below_tick": "0.01", "cutoff_price": "3.00"}, 7.25, 7.60)
    o2 = ex.find_0dte_atm_option("TSLA", "call", 362.0, target_strike=367.0)
finally:
    ex.rh, ex._now = _real_rh, _real_now
ok("ticks: contract lookup uses the instrument's min_ticks for the midpoint buy limit (7.40 nickel / 7.42 penny)",
   o1["mid"] == 7.40 and o2["mid"] == 7.42 and o2["ticks"]["above_tick"] == 0.01, (o1, o2))

# ---------------------------------------------------------------- dedicated account routing
seen = {}
def _rec(name):
    def f(*a, **k):
        seen[name] = k.get("account_number"); return {"id": "a1"}
    return f
_real_rh2 = ex.rh
ex.rh = types.SimpleNamespace(
    orders=types.SimpleNamespace(order_buy_limit=_rec("buy"), order_sell_limit=_rec("sell"),
                                 order_sell_option_limit=_rec("opt_sell"),
                                 get_stock_order_info=lambda oid: {"state": "filled", "cumulative_quantity": "1"},
                                 get_option_order_info=lambda oid: {"state": "filled", "processed_quantity": "1"}),
    stocks=types.SimpleNamespace(get_quotes=lambda s: [{"bid_price": "362.10", "ask_price": "362.14"}]),
    options=types.SimpleNamespace(get_option_market_data_by_id=lambda oid: [{"bid_price": "1.00", "ask_price": "1.10"}]))
try:
    ex.ACCOUNT_NUMBER = "568250930"
    b = ex.buy_stock_limit("TSLA", 1, 362.14)
    s1 = ex.sell_stock_with_retries("TSLA", 1)
    ex.sell_to_close_with_retries("TSLA", "o1", "2026-12-14", 365.0, "call", 1, 0.02)
    with_acct = dict(seen); seen.clear()
    ex.ACCOUNT_NUMBER = None
    ex.buy_stock_limit("TSLA", 1, 362.14)
finally:
    ex.rh, ex.ACCOUNT_NUMBER = _real_rh2, None
ok("account: with RH_ACCOUNT_NUMBER every order goes to that account; without it, no account is passed",
   with_acct == {"buy": "568250930", "sell": "568250930", "opt_sell": "568250930"} and seen == {"buy": None}
   and b["held"] == 1 and s1["sold"] == 1 and s1["last_limit"] == 362.10, (with_acct, seen, s1))
_saved = {k: os.environ.pop(k, None) for k in ("RH_ACCOUNT_NUMBER", "NTFY_TOPIC", "NTFY_REPLY_TOPIC")}
os.environ["NTFY_TOPIC"], os.environ["NTFY_REPLY_TOPIC"] = "t-test-a", "t-test-b"
try:
    ex.main(["--live", "--take-action", "--stock", "--tickers", "TSLA"]); refused = False
except SystemExit as e:
    refused = e.code == 2
finally:
    for k in ("NTFY_TOPIC", "NTFY_REPLY_TOPIC"):
        os.environ.pop(k, None)
    for k, v in _saved.items():
        if v is not None:
            os.environ[k] = v
ok("account: live trading refuses to start without RH_ACCOUNT_NUMBER (never the default account by accident)", refused)

# ---------------------------------------------------------------- auto-start (user's choice: Windows Task Scheduler)
import phone_approval as _pa
import take_action_session as _tas
class _FakeApprover:
    def __init__(s, fail=False): s.sent, s.fail = [], fail
    def notify(s, title, message, **k):
        if s.fail:
            raise OSError("offline")
        s.sent.append((title, message))
_runs = []
_saved_env = {k: os.environ.pop(k, None) for k in ("RH_ACCOUNT_NUMBER", "LIVE_AUTO_START")}
_real_from_env, _real_run = _pa.PhoneApprover.from_env, _tas.run_take_action
_tas.run_take_action = lambda *a, **k: _runs.append(k)
def _auto(env_yes, fail=False):
    fa = _FakeApprover(fail)
    _pa.PhoneApprover.from_env = classmethod(lambda cls, **k: fa)
    os.environ["RH_ACCOUNT_NUMBER"] = "568250930"
    if env_yes:
        os.environ["LIVE_AUTO_START"] = "yes"
    else:
        os.environ.pop("LIVE_AUTO_START", None)
    n = len(_runs)
    rc = ex.main(["--live", "--take-action", "--stock", "--tickers", "TSLA", "--auto-start"])
    return rc, len(_runs) > n, fa
try:
    rc0, ran0, fa0 = _auto(False)
    rc1, ran1, fa1 = _auto(True)
    rc2, ran2, fa2 = _auto(True, fail=True)
    try:
        ex.main(["--paper", "--take-action", "--auto-start"]); paper_refused = False
    except SystemExit as e:
        paper_refused = e.code == 2
finally:
    _pa.PhoneApprover.from_env, _tas.run_take_action = _real_from_env, _real_run
    for k in ("RH_ACCOUNT_NUMBER", "LIVE_AUTO_START"):
        os.environ.pop(k, None)
    for k, v in _saved_env.items():
        if v is not None:
            os.environ[k] = v
ok("auto-start: refused unless the owner put LIVE_AUTO_START=yes in .env", rc0 == 1 and not ran0 and not fa0.sent)
ok("auto-start: with the opt-in it starts live without typing LIVE and tells the phone first (approvals unchanged)",
   rc1 == 0 and ran1 and fa1.sent and "auto-started" in fa1.sent[0][0] and "Approve" in fa1.sent[0][1]
   and _runs[-1]["approver"] is fa1 and _runs[-1]["stock"] is True, (rc1, fa1.sent))
ok("auto-start: phone unreachable -> nothing starts; --auto-start is refused outside live take-action",
   rc2 == 1 and not ran2 and paper_refused)

class _Sess:
    def __init__(self): self.calls = []
    def request(self, method, url, *a, **kw): self.calls.append(kw.get("timeout")); return "ok"
_ss = _Sess(); ex._add_request_timeout(_ss); ex._add_request_timeout(_ss)
_ss.request("GET", "u"); _ss.request("GET", "u", timeout=5)
import robin_stocks.robinhood.helper as _rhh
ok("every Robinhood request has a timeout (a stalled connection froze the report at 09:35, Dec 28 2026)",
   _ss.calls == [ex.REQUEST_TIMEOUT_S, 5] and getattr(_rhh.SESSION, "_tt_timeout", False)
   and "Task started" in fa1.sent[0][1], _ss.calls)

TOTAL = 46
print(f"\n{TOTAL - len(FAILS)}/{TOTAL} passed")
sys.exit(1 if FAILS else 0)
