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
            find_options_by_expiration=lambda *a, **k: [{"id": f"opt{x}", "strike_price": str(x)} for x in (598, 600, 602)],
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

TOTAL = 20
print(f"\n{TOTAL - len(FAILS)}/{TOTAL} passed")
sys.exit(1 if FAILS else 0)
