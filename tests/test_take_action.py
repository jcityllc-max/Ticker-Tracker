"""Offline tests for the Take Action engine + paper pipeline (scripts/take_action_*.py).

Fake in-memory Robinhood and a simulated clock: no network, no credentials, no orders.
Run: python3 tests/test_take_action.py
"""
import json, os, re, sys, tempfile, types
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
os.environ.update(RH_USERNAME="u", RH_PASSWORD="p")
os.environ.pop("FRED_API_KEY", None)  # report tests run without a macro key

import robinhood_executor as ex
import ta_signals as ta
import take_action_engine as eng
import take_action_session as tas
tas.RANGE_LOG_DIR = tempfile.mkdtemp()   # remaining-day range log goes to a temp dir in tests
tas.TRACK_FILE = os.path.join(tempfile.mkdtemp(), "index_close.json")
import take_action_report as tar_
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from take_action_fakes import Market, Clock, fake_rh, run_session

EST = ex.EST
FAILS = []
def ok(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name, "" if cond else extra)
    if not cond:
        FAILS.append(name)

from take_action_fakes import at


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
strong = {"dmx_score": 60, "adx_expanding": True, "vol_trend": "Elevated"}
row = {"live_call_trigger": 402.5, "live_put_trigger": 397.0, "call_tp": 406.0, "put_tp": 394.0}
bar = lambda h, m, c: {"t": at(h, m), "close": c}
tas.update_locks(st, at(10, 3), 401, bar(9, 55, 399.5), 400, strong, row, say, "TSLA")
ok("lock: setup visible mid-candle but the last candle closed below VWAP -> forming, not locked",
   st["call_lock"] is None and st["call_since"] == at(10, 3))
tas.update_locks(st, at(10, 5), 401, bar(10, 0, 401), 400, strong, row, say, "TSLA")
lk = st["call_lock"]
ok("lock: a 5-min candle closing with the setup intact locks the trigger, climax stated at the same moment",
   lk and lk["price"] == 402.5 and lk["climax"] == 406.0 and lk["candle"] == at(10, 5) and st["tracked"] == [lk]
   and any("Parabolic Climax $406.00 (tracking)" in a[2] for a in said), (st, said[-1:]))
tas.update_locks(st, at(10, 6), 399, bar(10, 0, 401), 400, {"dmx_score": -40, "adx_expanding": True}, row, say, "TSLA")
ok("lock: each candle is evaluated once (same candle again changes nothing)", st["call_lock"] is lk)
tas.update_locks(st, at(10, 10), 402, bar(10, 5, 402), 400, strong, dict(row, live_call_trigger=404.0), say, "TSLA")
ok("lock (valid or nothing): next candle still has the setup -> lock kept, trigger stays frozen, 'still valid' time refreshed",
   st["call_lock"] is lk and lk["price"] == 402.5 and lk["status"] == "ACTIVE" and lk["valid_at"] == at(10, 10)
   and "still valid 10:10" in tar_._lk(lk), lk)
tas.update_locks(st, at(10, 15), 399.5, bar(10, 10, 399.5), 400, {"dmx_score": -20, "adx_expanding": True, "vol_trend": "Elevated"},
                 row, say, "TSLA")
ok("lock (valid or nothing): a candle without the setup (close below VWAP) ends the lock -> Wait (EXPIRED, not a reversal)",
   st["call_lock"] is None and lk["status"] == "EXPIRED" and "no longer valid on the 10:15 candle" in lk["note"]
   and st["put_lock"] is None and any(a[1] == "EXPIRED" for a in said), lk)
st5 = tas.new_state()
tas.update_locks(st5, at(10, 5), 401, bar(10, 0, 401), 400, strong, row, say, "TSLA")
tas.update_locks(st5, at(10, 10), 401, bar(10, 5, 401), 400, dict(strong, adx_expanding=False), row, say, "TSLA")
ok("lock (valid or nothing): ADX no longer expanding on the next candle also ends it",
   st5["call_lock"] is None and st5["tracked"][0]["status"] == "EXPIRED")
st6 = tas.new_state()
tas.update_locks(st6, at(10, 5), 401, bar(10, 0, 401), 400, strong, row, say, "TSLA")
lk6 = st6["call_lock"]
tas.update_locks(st6, at(10, 10), 398, bar(10, 5, 398), 400, {"dmx_score": -60, "adx_expanding": True, "vol_trend": "Elevated"},
                 row, say, "TSLA")
ok("lock: reversal candle invalidates the call lock and the put side locks on the same candle (switch)",
   lk6["status"] == "INVALIDATED" and "reversal" in lk6["note"] and st6["call_lock"] is None
   and st6["put_lock"] and st6["put_lock"]["candle"] == at(10, 10), st6["tracked"])
st2 = tas.new_state()
tas.update_locks(st2, at(10, 5), 401, bar(10, 0, 401), 400, strong, row, say, "TSLA")
tas.track_locks(st2, at(10, 6), 402.6, "BUY_CALL", say, "TSLA")
c1 = st2["call_lock"]["status"]
tas.track_locks(st2, at(10, 8), 406.1, "WAIT", say, "TSLA")
t2 = st2["tracked"][0]
ok("tracking: trigger crossed, then Parabolic Climax reached -> lock released (nothing bought at the climax)",
   c1 == "CROSSED" and t2["status"] == "CLIMAX" and st2["call_lock"] is None and t2["best"] == 406.1, t2)
st3 = tas.new_state()
tas.update_locks(st3, at(10, 5), 399, bar(10, 0, 399), 400, {"dmx_score": -60, "adx_expanding": True}, row, say, "TSLA")
ok("lock: put setup is the mirror (close < VWAP, DMX <= -50), put climax stated",
   st3["put_lock"]["price"] == 397.0 and st3["put_lock"]["climax"] == 394.0 and st3["call_lock"] is None)
tas.clear_locks(st3, why="anchor flip")
ok("lock: clear_locks with a reason ends tracking (CLEARED)", st3["put_lock"] is None and st3["tracked"][0]["status"] == "CLEARED")
st4 = tas.new_state(); st4["regime"] = "24-Hour Anchor Window"
st4["put_lock"] = {"side": "put", "price": 120.27, "climax": 116.76, "candle": at(9, 40), "status": "ACTIVE"}
st4["tracked"].append(st4["put_lock"])
tas.step("NVDA", st4, at(11, 0, 5), 121.0, [], {"prior_close": 125.0, "atr_5": 3.0}, [], tas.ReportBroker(1, True, say), say)
ok("lock: the 11:00 anchor flip keeps an active lock and its climax (user's rule)",
   st4["put_lock"] and st4["put_lock"]["price"] == 120.27 and st4["tracked"][0]["status"] == "ACTIVE"
   and st4["regime"] == "Same-Day Remaining Range")

# ---------------------------------------------------------------- 1-minute momentum rule (user's)
def R(m, gap, adx, dmx, vol=1.5, up=True):
    return {"t": at(10, m), "gap": gap, "adx": adx, "dmx": dmx, "vol_ratio": vol, "vol_up": up}
good_call = [R(0, 4.0, 26.0, 36), R(1, 5.5, 27.0, 40), R(2, 8.0, 28.0, 45)]   # gap +1.5 then +2.5
hit = tas.momentum_side(good_call)
ok("momentum: D+ over D- 3 min, accelerating, ADX/DMX rising, volume high + expanding -> call",
   hit and hit[0] == "call" and "accelerating" in hit[1], hit)
ok("momentum: widening but not accelerating -> no trigger",
   tas.momentum_side([R(0, 4.0, 26, 36), R(1, 6.5, 27, 40), R(2, 8.0, 28, 45)]) is None)
ok("momentum: weak ADX, shrinking DMX, or low / fading volume -> no trigger",
   tas.momentum_side([R(0, 4, 20, 36), R(1, 5.5, 21, 40), R(2, 8, 22, 45)]) is None
   and tas.momentum_side([R(0, 4, 26, 46), R(1, 5.5, 27, 45), R(2, 8, 28, 44)]) is None
   and tas.momentum_side(good_call[:2] + [R(2, 8, 28, 45, vol=1.1)]) is None
   and tas.momentum_side(good_call[:2] + [R(2, 8, 28, 45, up=False)]) is None)
slow_put = [R(0, -4.0, 26, -36), R(1, -4.6, 27, -40), R(2, -5.9, 28, -45)]       # widening +0.6, +1.3
fast_put = [R(0, -4.0, 26, -36), R(1, -4.6, 27, -40), R(2, -6.4, 28, -45)]       # +0.6, +1.8
ok("momentum: puts mirror with D- over D+, and need the gap to widen 1.5x as fast as calls",
   tas.momentum_side(slow_put) is None and (tas.momentum_side(fast_put) or ("",))[0] == "put"
   and (tas.momentum_side([R(0, 4.0, 26, 36), R(1, 4.6, 27, 40), R(2, 5.9, 28, 45)]) or ("",))[0] == "call")
ok("kill: DMX and ADX both shrinking 2 straight minutes kills; one minute or one of them does not",
   tas.kill_note("call", [R(0, 5, 30, 60), R(1, 5, 29, 55), R(2, 5, 28, 50)])
   and tas.kill_note("put", [R(0, -5, 30, -60), R(1, -5, 29, -55), R(2, -5, 28, -50)])
   and not tas.kill_note("call", [R(0, 5, 30, 60), R(1, 5, 31, 55), R(2, 5, 28, 50)])
   and not tas.kill_note("call", [R(0, 5, 30, 50), R(1, 5, 29, 55), R(2, 5, 28, 50)])
   and not tas.kill_note("put", [R(0, -5, 30, 60), R(1, -5, 29, 55), R(2, -5, 28, 50)]))
said_k = []
sk = lambda sym, tag, msg, **kw: said_k.append(f"{tag} {msg}")
stk = tas.new_state()
old5 = {"side": "put", "price": 120.27, "climax": 116.76, "candle": at(9, 40), "status": "ACTIVE", "status_at": at(9, 40),
        "note": "", "spot": 121.0, "best": 121.0}
stk["put_lock"] = old5; stk["tracked"].append(old5)
seq = iter([R(0, -6, 30, -60), R(1, -6, 29, -55), R(2, -6, 28, -50)])
orig_mr = tas.minute_reading
tas.minute_reading = lambda bars, forming, spot, now: dict(next(seq), t=now.replace(second=0, microsecond=0))
row_k = {"live_call_trigger": 122.0, "live_put_trigger": 119.0, "call_tp": 125.0, "put_tp": 115.0}
for m, sec in ((41, 5), (41, 40), (42, 5), (43, 5)):
    tas.momentum_step(stk, at(9, m, sec), 121.0, [], None, row_k, sk, "NVDA")
ok("kill: a 9:40 5-min lock is killed once DMX and ADX shrink 2 straight minutes (one reading per minute)",
   old5["status"] == "KILLED" and stk["put_lock"] is None and old5["status_at"] == at(9, 43, 5)
   and any(l.startswith("KILLED PUT lock 120.27") and "back to Wait" in l for l in said_k), said_k)
stm = tas.new_state()
seq = iter(good_call)
for m in (50, 51, 52):
    tas.momentum_step(stm, at(10, m, 3), 121.0, [], None, row_k, sk, "NVDA")
tas.minute_reading = orig_mr
lk_m = stm["call_lock"]
ok("momentum: a qualifying 3rd minute locks the call trigger with its Parabolic Climax stated",
   lk_m and lk_m["price"] == 122.0 and lk_m["climax"] == 125.0 and lk_m["how"] == "1-min momentum"
   and lk_m["candle"] == at(10, 52) and any("on 1-min momentum 10:52" in l and "Parabolic Climax $125.00" in l
   for l in said_k), said_k[-1:])
fb = [{"t": at(9, 30) + timedelta(minutes=5 * i), "high": 101.0 + (i % 3) * 0.2, "low": 99.5 - (i % 2) * 0.2,
       "close": 100.0 + (i % 4) * 0.1, "volume": 1000.0} for i in range(40)]
form = {"t": fb[-1]["t"] + timedelta(minutes=5), "high": 100.5, "low": 99.9, "close": 100.2, "volume": 900.0}
rdg = tas.minute_reading(fb, form, 100.6, form["t"] + timedelta(minutes=2))
ok("momentum: minute reading uses the forming candle (volume pace projected to 5 min)",
   rdg and abs(rdg["vol_ratio"] - 2.25) < 1e-9 and rdg["vol_up"] and rdg["t"] == form["t"] + timedelta(minutes=2), rdg)
ok("momentum: report + paper only; live keeps the 5-min candle lock", tas.PaperBroker.momentum is True
   and tas.ReportBroker.momentum is True and tas.LiveBroker.momentum is False and tas.StockLiveBroker.momentum is False)

# ---------------------------------------------------------------- put/call ratio (user's request)
import options_flow as of_
cr = lambda pv, cv: [{"type": "put", "vol": pv, "oi": 900.0}, {"type": "call", "vol": cv, "oi": 1000.0}]
ok("pcr: ratio of today's put volume to call volume (plus open-interest ratio); missing volume -> none",
   abs(tas.pcr_reading(cr(800.0, 1000.0))["ratio"] - 0.8) < 1e-9 and abs(tas.pcr_reading(cr(1, 1))["oi_ratio"] - 0.9) < 1e-9
   and tas.pcr_reading([{"type": "put", "vol": None, "oi": 1.0}]) is None and tas.pcr_reading(cr(5.0, 0.0)) is None)
stp = tas.new_state()
tas.update_pcr(stp, cr(300.0, 200.0), at(9, 31))
tas.update_pcr(stp, cr(600.0, 500.0), at(9, 36))
tas.update_pcr(stp, cr(900.0, 1500.0), at(11, 0))
ph = tar_.pcr_html(stp)
ok("pcr: user's format puts/calls = ratio · last check · from open (opening value = first reading from 9:35)",
   stp["pcr"]["open"]["t"] == at(9, 36) and "900/1.5K = <b>0.60</b> · last check 1.20 · from open -0.60" in ph
   and "class='pcr'" in ph and "late start" not in ph and "steady" not in ph and "last 15 min" not in ph, ph)
ok("pcr: calls turning over 1.2x faster than puts is NOT called bullish without IV (user, Dec 31 2026): gray, unclear",
   "class='vdot gray'" in ph and "Vol/OI calls 1.50 · puts 1.00 · calls heavier · IV not read yet → buyer / seller unclear" in ph, ph)
stl = tas.new_state()
tas.update_pcr(stl, cr(500.0, 1000.0), at(13, 0)); tas.update_pcr(stl, cr(900.0, 1000.0), at(13, 5))
pl = tar_.pcr_html(stl)
ok("pcr: a late start uses its first reading as the opening value (no late-start text)",
   "900/1.0K = <b>0.90</b> · last check 0.50 · from open +0.40" in pl and "late" not in pl
   and "class='vdot gray'" in pl, pl)
ok("pcr: one reading only -> no last check yet; before 9:35 -> opening value pending",
   "last check - · from open set at 9:35" in tar_.pcr_html(
       (lambda x: (tas.update_pcr(x, cr(300.0, 200.0), at(9, 31)), x)[1])(tas.new_state())))
ok("pcr: vol/OI dot red when puts trade 1.2x their open interest vs calls (bearish)",
   of_.voi_reading({"cv": 500.0, "co": 1000.0, "pv": 900.0, "po": 900.0})["dot"] == "red"
   and of_.voi_reading({"cv": 1.0, "co": 0.0, "pv": 1.0, "po": 1.0}) is None)
ok("pcr: not tracked outside market hours", (tas.update_pcr(tas.new_state(), cr(1.0, 1.0), at(9, 20)) or True)
   and "pcr" not in (lambda x: (tas.update_pcr(x, cr(1.0, 1.0), at(9, 20)), x)[1])(tas.new_state()))

# ---------------------------------------------------------------- options flow (user's request)
import options_flow as of
def ch(spot, c100, p95, c105=0.0, iv=(0.60, 0.62)):
    return [{"type": "call", "strike": 100.0, "vol": c100, "oi": 500.0, "mark": 2.0, "delta": 0.5, "iv": iv[0]},
            {"type": "put", "strike": 100.0, "vol": 10.0, "oi": 400.0, "mark": 2.0, "delta": -0.5, "iv": iv[1]},
            {"type": "call", "strike": 105.0, "vol": c105, "oi": 3000.0, "mark": 0.5, "delta": 0.2, "iv": 0.55},
            {"type": "put", "strike": 95.0, "vol": p95, "oi": 2500.0, "mark": 0.4, "delta": -0.15, "iv": 0.70}]
stf = tas.new_state()
of.update_flow(stf, ch(100.0, 100.0, 50.0), 100.0, at(9, 31))     # before 9:35: not the opening value
of.update_flow(stf, ch(100.0, 200.0, 80.0), 100.0, at(9, 36))     # opening value
for m, (c, p_) in zip((40, 45, 50, 55), ((300, 90), (400, 100), (900, 120), (1600, 130))):
    of.update_flow(stf, ch(101.0, c, p_, c105=m * 10.0, iv=(0.64, 0.63)), 101.0, at(9, m))
fsum = of.summary(stf, at(9, 55))
w = fsum["window"]
ok("flow: last-15-min window = what traded since the snapshot 15 min earlier (volume differences)",
   fsum["open"]["t"] == at(9, 36) and w["min"] == 15.0 and w["cv"] == (1600 - 300) + (550 - 400) and w["pv"] == 40, w)
ok("flow: premium (volume x mark x 100) and net delta in share equivalents (puts negative)",
   w["cprem"] == 1300 * 2.0 * 100 + 150 * 0.5 * 100 and w["pprem"] == 40 * 0.4 * 100
   and abs(w["delta"] - (1300 * 0.5 * 100 + 150 * 0.2 * 100 - 40 * 0.15 * 100)) < 1e-6, w)
ok("flow: hottest strike first; calls bullish lean when ratio, premium and delta agree",
   w["hot"][0]["strike"] == 100.0 and w["hot"][0]["type"] == "call" and fsum["lean"] == "Calls (bullish flow)", fsum["lean"])
ok("flow: walls (most OI + volume above / below spot), ATM IV and its change since the open",
   fsum["walls"] == {"call": 105.0, "put": 95.0} and fsum["iv"] == (0.64, 0.63) and fsum["iv_open"] == (0.60, 0.62))
ok("flow: puts building with put premium and negative delta lean puts; disagreement is Mixed",
   of.lean({"pcr": 2.0, "cv": 10, "pv": 20, "cprem": 1, "pprem": 5, "delta": -10}) == "Puts (bearish / hedging flow)"
   and of.lean({"pcr": 2.0, "cv": 10, "pv": 20, "cprem": 9, "pprem": 5, "delta": -10}) == "Mixed")
cells = tar_.flow_cells(stf)
ok("flow: report row shows today / since open / last 15 min, premium, delta, hot strikes, walls, IV, lean",
   "today <b>" in cells[0] and "since 09:36 <b>" in cells[0] and "last 15 min <b>" in cells[0]
   and "calls <b>$" in cells[1] and "+" in cells[2] and " sh" in cells[2] and "$100 C +1.3K" in cells[3]
   and "new positions" in cells[3] and "call wall $105" in cells[4] and "+4.0" in cells[5] and len(cells) == 6, cells)
_gm = tar_.gamma_map_html(stf, {"live_spot": 101.0, "gamma": {"zero_gamma_level": 100.5}}, at(9, 55))
_gm2 = tar_.gamma_map_html(stf, {"live_spot": 106.0, "gamma": {"zero_gamma_level": 100.5}}, at(9, 55))
ok("gamma map under the walls: squeeze up above the call wall, squeeze down below the put wall, chop zone = zero gamma +/-0.9%",
   "Squeeze up</b> above call wall <b>$105.00</b>" in _gm and "Squeeze down</b> below put wall <b>$95.00</b>" in _gm
   and "Chop zone</b> $99.60–$101.40" in _gm and "IN CHOP" in _gm and "IN PLAY" not in _gm
   and "IN PLAY" in _gm2 and "spot above" in _gm2
   and "waiting for the option chain" in tar_.gamma_map_html(tas.new_state(), {"live_spot": 1.0, "gamma": {}}, at(9, 55)), (_gm, _gm2))
stl2 = tas.new_state()
of.update_flow(stl2, ch(100.0, 100.0, 50.0), 100.0, at(13, 0))
ok("flow: a late start says so; nothing before 9:30", of.summary(stl2, None)["open"]["late"]
   and (of.update_flow(tas.new_state(), ch(100.0, 1.0, 1.0), 100.0, at(9, 20)) or True)
   and "flow" not in (lambda x: (of.update_flow(x, ch(100.0, 1.0, 1.0), 100.0, at(9, 20)), x)[1])(tas.new_state()))

import skew as sk
tas.update_pcr(stf, cr(1200.0, 1000.0), at(9, 36)); tas.update_pcr(stf, cr(600.0, 1000.0), at(9, 55))
sv = sk.votes(stf)
sh = tar_.skew_html(stf)
ok("skew: since-open votes only (p/c, net delta, premium, put-call IV gap) -> bullish lean label",
   [n for n, _, _ in sv] == ["p/c", "delta", "premium", "iv gap"] and sum(v for _, v, _ in sv) == 4
   and "Bullish skew (+4 of 4)" in sh and "since open: P/C -0.60" in sh and "put-call IV gap -3.0 pts" in sh, sh)
ok("skew: trimmed - no trend window, no gamma, no scorecard; waits for the opening snapshot",
   "last 15" not in sh and "gamma" not in sh.lower() and "right" not in sh and "wall" not in sh
   and "waiting for the opening snapshot" in tar_.skew_html(tas.new_state()), sh)

# ---------------------------------------------------------------- supply / demand walls (user's request)
import walls as wl
def hb(k, h, l, c):
    return {"t": datetime(2026, 11, 2, 9, 30, tzinfo=EST) + timedelta(hours=k), "open": 105.0, "high": h, "low": l,
            "close": c, "volume": 1e6}
HW = [hb(k, 110.0, 104.0, 108.0) if k in (5, 15, 25) else hb(k, 106.0, 100.0, 102.0) if k in (10, 20)
      else hb(k, 106.0, 104.0, 105.0) for k in range(40)]
ww = wl.find(HW, 105.0)
ok("walls: nearest supply above / demand below that price rejected 2+ times (hourly swing levels)",
   ww["supply"]["price"] == 110.0 and ww["supply"]["rejects"] == 3 and ww["demand"]["price"] == 100.0
   and ww["demand"]["rejects"] == 2 and abs(ww["tol"] - 0.25 * ww["atr"]) < 1e-12, ww)
HB = HW + [hb(40, 111.5, 105.0, 111.2)] + [hb(41 + k, 110.2 if k == 2 else 106.0, 104.0, 108.0 if k == 2 else 105.0)
                                         for k in range(5)]
ok("walls: a close through the wall breaks it; rejections count again only after the break",
   wl.find(HB, 105.0)["supply"] is None and wl.score(HB, "supply", 110.0, 0.5)["rejects"] == 1
   and wl.score(HB, "supply", 110.0, 0.5)["broken"])
HO = HW[:12]
ok("walls: one rejection is not a wall", wl.find(HO, 105.0)["supply"] is None, wl.find(HO, 105.0))
d9 = datetime(2026, 12, 9, 9, 30, tzinfo=EST)
b5 = [{"t": d9 + timedelta(minutes=5 * k), "open": 108.0, "high": hi, "low": 107.5, "close": c, "volume": 1e4}
      for k, (hi, c) in enumerate(((109.7, 108.5), (108.6, 108.2), (109.8, 109.0), (110.8, 110.7), (109.0, 108.8)))]
vw = wl.view(HW, b5, d9.date(), 109.6)
ok("walls: today's tests on 5-min candles (rejected vs broke) and 'testing now' within the zone",
   vw["supply"]["today"] == {"tests": 2, "rejects": 1, "breaks": 1} and vw["supply"]["testing"]
   and abs(vw["supply"]["pct"] - (110.0 / 109.6 - 1) * 100) < 1e-9, vw["supply"])
ok("walls: a wall broken today with price now past it is skipped (next wall shown instead)",
   wl.view(HW, b5, d9.date(), 110.7)["supply"] is None and wl.view(HW, b5, d9.date(), 109.9)["supply"]["price"] == 110.0)
stw = tas.new_state(); stw["hist_h"] = HW; stw["bars"] = b5
wh = tar_.walls_html(stw, {"live_spot": 105.0}, d9 + timedelta(minutes=30))
ok("walls: column is numbers only - price, distance, rejections, held / tests, today's tests",
   "▲ Supply $110.00</b> +4.76%" in wh and "rejected <b>3x</b> (last Nov 03)" in wh and "held 3/3" in wh
   and "▼ Demand $100.00</b> -4.76%" in wh and "today 2 tests: 1 rej / 1 broke" in wh and "RVOL" not in wh
   and "loading hourly history" in tar_.walls_html(tas.new_state(), {"live_spot": 1.0}, d9), wh)

# ---------------------------------------------------------------- 3-Regime engine in paper (user's request)
_row = {"call_tp": 1.0, "put_tp": 2.0, "action_md": "x"}
_sg, _rw = tas.regime_signal({"state": "ACTIVE CALL EXECUTION", "call_trigger": 10.0, "put_trigger": 9.0,
                              "call_tp": 12.5, "put_tp": 7.5}, _row)
ok("3-Regime: ACTIVE CALL -> BUY_CALL with the 3-Regime take-profit; Watch / Wait -> no entry",
   _sg == "BUY_CALL" and _rw["call_tp"] == 12.5 and "3-Regime ACTIVE CALL" in _rw["action_md"] and _row["call_tp"] == 1.0
   and tas.regime_signal({"state": "Call Watch"}, _row)[0] == "WAIT" and tas.regime_signal(None, _row)[0] == "WAIT")
summ_r, lines_r, calls_r = run_session(up, at(9, 25), engine="regime")
ent_r = ev(lines_r, "ENTRY (SIM)")
ok("3-Regime paper day: entries come only from 3-Regime ACTIVE signals, inside the buy windows, NO orders",
   calls_r == [] and any("3-Regime engine drives entries" in l for l in lines_r) and ent_r
   and all("3-Regime ACTIVE" in l and ("09:33" <= l[:5] <= "12:00" or "15:31" <= l[:5] <= "15:56") for l in ent_r), ent_r[:3])
# take-profit locked when the direction triggers, kept until reached, then a 2-minute extension (user's rule)
_A = lambda tp, side="CALL": {"state": f"ACTIVE {side} EXECUTION", "call_trigger": 100.0, "put_trigger": 99.0,
                              "call_tp": tp, "put_tp": tp}
st_r = tas.new_state(); t0r = at(10, 0)
lk1 = dict(tas.regime_track(st_r, _A(110.0), 100.5, t0r))
lk2 = tas.regime_track(st_r, _A(115.0), 101.0, t0r + timedelta(minutes=5))
sg_locked = tas.regime_signal(_A(115.0), _row, lk2)
ok("3-Regime lock: take-profit fixed at the trigger moment (110) while later readings move it (115); entries use it",
   lk1["tp"] == 110.0 and lk2["tp"] == 110.0 and lk2["status"] == "ACTIVE" and sg_locked[0] == "BUY_CALL"
   and sg_locked[1]["call_tp"] == 110.0 and "$110.00" in sg_locked[1]["action_md"], (lk1, lk2))
tas.regime_track(st_r, None, 110.2, t0r + timedelta(minutes=8))
reached = dict(st_r["r3lock"])
html_reached = tar_.regime_html(st_r)
during = tas.regime_signal(_A(120.0), _row, tas.regime_track(st_r, _A(120.0), 110.5, t0r + timedelta(minutes=9)))
lk3 = dict(tas.regime_track(st_r, None, 111.0, t0r + timedelta(minutes=10)))
lk4 = tas.regime_track(st_r, _A(120.0), 111.0, t0r + timedelta(minutes=11))
ok("3-Regime lock: reached -> 2-minute extension (no new entry) -> done; the next trigger locks a new take-profit",
   reached["status"] == "REACHED" and during[0] == "WAIT" and lk3["status"] == "DONE" and lk3["done_spot"] == 111.0
   and lk4["status"] == "ACTIVE" and lk4["tp"] == 120.0 and "reached 10:08" in html_reached
   and "2-min extension" in html_reached, (reached, lk3, html_reached))
st_p = tas.new_state()
tas.regime_track(st_p, _A(110.0), 100.5, t0r)
lkp = tas.regime_track(st_p, _A(95.0, "PUT"), 99.0, t0r + timedelta(minutes=5))
ok("3-Regime lock: the other direction triggering replaces an unreached lock; the report shows the locked TP",
   lkp["side"] == "put" and lkp["tp"] == 95.0 and "PUT locked 10:05" in tar_.regime_html(st_p)
   and "TP locked <b>$95.00</b>" in tar_.regime_html(st_p), tar_.regime_html(st_p))
_said = []
_q = {"bid": 2.50, "ask": 2.60}
real_qr = ex.get_option_quote
ex.get_option_quote = lambda oid: dict(_q)
try:
    def _pos():
        return {"ticker": "TSLA", "contract": "C", "opt": {"id": "x"}, "entry_at": t0r, "entry_fill": 1.50,
                "tp": 110.0, "fails": 0, "state": "HOLDING", "side": "call",
                "ext": {"until": t0r + timedelta(minutes=2), "floor": 2.00, "spot": 110.0}}
    _pb = types.SimpleNamespace(qty=1)
    pe = _pos(); ste = {"position": pe}
    tas.regime_extension("TSLA", ste, pe, 110.5, t0r + timedelta(seconds=60), _pb, lambda *a, **k: _said.append(a))
    early = ste["position"] is pe
    tas.regime_extension("TSLA", ste, pe, 111.0, t0r + timedelta(seconds=120), _pb, lambda *a, **k: _said.append(a))
    pf = _pos(); stf = {"position": pf}; _q["bid"] = 1.80
    tas.regime_extension("TSLA", stf, pf, 109.0, t0r + timedelta(seconds=30), _pb, lambda *a, **k: _said.append(a))
finally:
    ex.get_option_quote = real_qr
ok("3-Regime exit: held 2 min, then sold at the greater of the extension value and the take-profit floor",
   early and ste["position"] is None and pe["exit_fill"] == 2.50 and pe["exit_reason"] == "CLIMAX_2MIN_EXTENSION"
   and stf["position"] is None and pf["exit_fill"] == 2.00 and pf["exit_reason"] == "CLIMAX_TP_FLOOR", (pe, pf))

# 09:33-09:59 entries: climax not reached by 09:50 -> highest of 90/75/50/30% profit or break even (ratchet)
def _tp(bids, entry_t=at(9, 40)):
    p = {"r3": True, "entry_at": entry_t, "entry_fill": 1.00}
    out = None
    for i, b in enumerate(bids):
        out = tas.r3_early_tier(p, b, at(9, 45) + timedelta(minutes=i))
        if out:
            break
    return out, p.get("tier")
ok("3-Regime early tiers: nothing before 09:50; then a floor at each tier reached, sold when the bid falls back under it",
   _tp([2.5, 0.9])[0] is None                                  # 09:45 +150%, 09:46 below: before 09:50, no tier
   and _tp([1.0] * 5 + [1.55, 1.80, 1.70])[0] == ("EARLY_TIER_75PCT", 1.75)
   and _tp([1.0] * 5 + [1.35, 1.29])[0] == ("EARLY_TIER_30PCT", 1.30)
   and _tp([1.0] * 5 + [1.95, 1.85])[0] == ("EARLY_TIER_90PCT", 1.90)
   and _tp([1.0] * 5 + [1.10, 0.99])[0] == ("EARLY_TIER_BREAK_EVEN", 1.00)
   and _tp([1.0] * 5 + [1.52, 1.60, 1.51])[0] is None)          # still above the 50% floor
ok("3-Regime early tiers: below break even no floor yet; only trades bought 09:33-09:59; others unaffected",
   _tp([0.8] * 10)[0] is None and _tp([0.8] * 6)[1] is None
   and _tp([1.0] * 5 + [1.35, 1.0], entry_t=at(10, 5))[0] is None
   and tas.r3_early_tier({"entry_at": at(9, 40), "entry_fill": 1.0}, 0.5, at(9, 55)) is None)

# STOCK profit tiers: take-profit = 100%; floors at break even / 30 / 50 / 75 / 90% of the way there
def _st(prices, entry_t=at(9, 40), start=at(9, 48), tiers=True):
    p = {"tiers": tiers, "entry_at": entry_t, "entry_fill": 100.0, "tp": 110.0}
    for i, px in enumerate(prices):
        r = tas.stock_tier(p, px, start + timedelta(minutes=i))
        if r:
            return r, start + timedelta(minutes=i)
    return None, p.get("tier")
ok("stock tiers: from 09:50 for shares bought before 10:00; floor = highest tier (10-90%) of the way to the take-profit",
   _st([109.5, 101.0])[0] is None                                       # 09:48-09:49: not yet
   and _st([100, 100, 107.8, 107.4])[0] == "TIER_75PCT_OF_TP"           # 78% reached, back under 75%
   and _st([100, 100, 103.2, 102.9])[0] == "TIER_30PCT_OF_TP"
   and _st([100, 100, 101.5, 100.9])[0] == "TIER_10PCT_OF_TP"          # lowest floor 10% of the way (not break even)
   and _st([100, 100, 100.5, 99.9])[0] is None
   and _st([100, 100, 105.5, 105.1])[0] is None)                        # still above the 50% floor
ok("stock tiers: 15:30-15:57 for any shares held; not 10:00-15:29 for later buys; paper only (live has no flag)",
   _st([104.0, 102.5], entry_t=at(13, 0), start=at(15, 30))[0] == "TIER_30PCT_OF_TP"
   and _st([104.0, 102.5], entry_t=at(13, 0), start=at(14, 0))[0] is None
   and _st([100, 100, 104.0, 102.5], tiers=False)[0] is None
   and tas.stock_exit_reason({"tiers": True, "entry_at": at(9, 40), "entry_fill": 100.0, "tp": 110.0, "tier": 0.5,
                              "stop": 95.0, "stop_pct": 0.05, "close_at": None, "min_hold": 0, "max_hold": 1800},
                             104.0, at(9, 55)) == "TIER_50PCT_OF_TP")

try:
    tas.run_take_action(["TSLA"], live=True, engine="nope"); bad_r = False
except ValueError:
    bad_r = True
try:
    ex.main(["--live", "--engine", "regime"]); cli_r = False
except SystemExit as e:
    cli_r = e.code == 2
ok("3-Regime: unknown engine refused; --engine needs --take-action (live allowed since the user approved it)",
   bad_r and cli_r)

# ---------------------------------------------------------------- full paper session

summ, lines, calls = run_session(up, at(9, 25))
locked, entries, exits = ev(lines, "LOCKED"), ev(lines, "ENTRY (SIM)"), ev(lines, "EXIT (SIM)")
ok("session: placed NO orders", calls == [], calls)
ok("session: trigger locks on a 5-min candle close, with its Parabolic Climax stated",
   locked and "candle close" in locked[0] and "Parabolic Climax $" in locked[0], locked[:1])
first_lock = datetime.strptime("2026-12-09 " + locked[0][:8], "%Y-%m-%d %H:%M:%S").replace(tzinfo=EST)
ok("session: lock happens on the first poll after a candle closes (within 5 s of a 5-min boundary)",
   first_lock.minute % 5 == 0 and first_lock.second <= 5, locked[0])
ok("session: Buy Call entry only after the lock, at/above the locked trigger", entries and entries[0][:8] > locked[0][:8]
   and "Buy Call @ >" in entries[0], (locked[0], entries[:1]))
ok("session: each entry is followed by an exit (Parabolic Climax or time limit only)", len(exits) == len(entries) >= 1
   and summ["trades_closed"] == len(entries)
   and all("PARABOLIC_CLIMAX_TP" in l or "TIME_LIMIT_" in l or "ABANDON" in l or "STOP_LOSS_" in l for l in exits), exits)
held = [(l[:5], int(l.split(" after ")[1].split(" ")[0].split(":")[0]) * 60 + int(l.split(" after ")[1].split(" ")[0].split(":")[1]), l)
        for l in exits]
ok("session: time-limit exits match the entry-time schedule (15 / 5 / 2 min)",
   all(h in (900, 300, 120) for _, h, l in held if "TIME_LIMIT_" in l)
   # a climax sell reached inside the window rests CLIMAX_WAIT_S at its premium price before the midpoint
   and all(h <= 900 + (ex.CLIMAX_WAIT_S + 30 if "PARABOLIC" in l else 0) for _, h, l in held), held)
ok("session: a morning trade without a climax is held the full 15 min",
   any("TIME_LIMIT_15MIN" in l and h == 900 for _, h, l in held) or any("PARABOLIC" in l for _, _, l in held), held)
e_times = [datetime.strptime("2026-12-09 " + l[:8], "%Y-%m-%d %H:%M:%S") for l in entries]
ok("session: entries at least 5:00 apart (action held 5 min, new lock needed)",
   all((b - a).total_seconds() >= 300 for a, b in zip(e_times, e_times[1:])), entries)
ok("session: option buys only 09:33-12:00 and 15:31-15:56, never 10:55-11:00",
   entries and all(("09:33" <= l[:5] <= "12:00" or "15:31" <= l[:5] <= "15:56") and not ("10:55" <= l[:5] < "11:00")
                   for l in entries), entries)
_d = lambda h, m: datetime(2026, 12, 9, h, m, tzinfo=EST)
_o = {"expiration": "2026-12-09"}
ok("0DTE: a contract expiring today is not bought from 15:28; later expiries keep the 15:31-15:56 window",
   tas.zero_dte_block(_o, _d(15, 27)) is None and tas.zero_dte_block(_o, _d(15, 28))
   and tas.zero_dte_block({"expiration": "2026-12-11"}, _d(15, 40)) is None)
import regime_engine as rg
_ti = lambda spot, dmx, adx, exp=True, sym="NVDA": rg.TickerInput(sym, spot, 101.0, 99.0, dmx, adx, exp, 0.0, 95.0, 4.0)
e1, e2 = rg.evaluate(_ti(101.5, 65, 32), _d(10, 0)), rg.evaluate(_ti(100.5, 65, 32), _d(10, 0))
ok("3-Regime: DMX >= 60, ADX >= 30 expanding -> ACTIVE CALL above the trigger, Call Watch below; TP = 85% to projected high",
   e1["state"] == "ACTIVE CALL EXECUTION" and e2["state"] == "Call Watch" and e1["projected_high"] == round(101.5 + 0.85 * 4.0, 2)
   and e1["call_tp"] == round(101.5 + 0.85 * (e1["projected_high"] - 101.5), 2), (e1, e2))
e3 = rg.evaluate(_ti(98.5, -70, 35), _d(10, 0))
e4 = rg.evaluate(_ti(101.5, 65, 32), _d(15, 35))
e5 = rg.evaluate(_ti(101.5, 65, 32), _d(9, 34))
e6 = rg.evaluate(_ti(101.5, 55, 32), _d(10, 0))
ok("3-Regime: puts mirror; Wait after 15:30; pre-9:35 needs confidence > 65; DMX 55 -> Wait with what is missing",
   e3["state"] == "ACTIVE PUT EXECUTION" and e4["state"] == "Wait" and e5["state"] == "Wait"
   and e6["state"] == "Wait" and "DMX ±60 (now +55)" in e6["why"], (e3["state"], e4, e5["why"], e6["why"]))
e7 = rg.evaluate(_ti(100.0, 65, 32, sym="MSFT"), _d(13, 0))
s7 = rg.compute_time_scaling_factor(_d(13, 0))[0]
ok("3-Regime: regime 2 asymmetric range (bull: +0.65 / -0.35 x ATR5) scaled by S_t after 11:46",
   abs(s7 - (180 / 390) ** 0.5) < 1e-3 and e7["projected_high"] == round(100 + 0.65 * 4.0 * s7, 2)
   and e7["projected_low"] == round(100 - 0.35 * 4.0 * s7, 2) and rg.candle_triggers([{"high": 5.0, "low": 4.0}]) == (5.0, 4.0))
ok("buy windows: options 09:33-12:00 + 15:31-15:56, stock 09:33-15:56; 3:57 safety close (all out by 3:58)",
   tas.window_block(_d(9, 32), False) and not tas.window_block(_d(9, 33), False) and not tas.window_block(_d(12, 0), False)
   and tas.window_block(_d(12, 1), False) and tas.window_block(_d(15, 30), False) and not tas.window_block(_d(15, 31), False)
   and not tas.window_block(_d(15, 56), False) and tas.window_block(_d(15, 57), False)
   and tas.window_block(_d(10, 57), False) and tas.window_block(_d(10, 57), True)
   and tas.window_block(_d(9, 32), True) and not tas.window_block(_d(13, 0), True) and not tas.window_block(_d(15, 56), True)
   and tas.window_block(_d(15, 57), True) and tas.ABANDON == tas.dtime(15, 57)
   and tas.window_text(False) == "09:33-12:00 and 15:31-15:56" and tas.window_text(True) == "09:33-15:56",
   (tas.window_block(_d(12, 1), False), tas.window_text(False)))
ok("session: REPORT table printed with DMX/ADX/Gamma/action columns",
   any("DMX" in l and "ADX" in l and "0G" in l and ("C>" in l) for l in lines))
ok("session: ends after the close with a summary", any("SUMMARY" in l for l in lines) and any("market closed" in l for l in lines))

# lock right before the anchor window -> entry refused 10:55-11:00; the 11:00 flip keeps locks (user's rule)
late = Market(path=lambda m: 0.0 if m < 40 else 0.12 * (m - 40), vol=lambda m: 1_000_000 if m < 40 else 1_600_000)
summ, lines, calls = run_session(late, at(10, 30))
blocked = [l for l in lines if "not taken" in l and "anchor" in l]
flip = [l for l in lines if "ANCHOR" in l and "kept" in l]
ok("anchor window: a signal at 10:55-11:00 is not taken, and the 11:00 flip keeps locks (they end only on reversal, climax or entry)",
   (blocked or not any("10:55" <= l[:5] < "11:00" for l in ev(lines, "ENTRY (SIM)"))) and flip, [l for l in lines if "SIGNAL" in l or "ANCHOR" in l or "LOCK" in l][:6])

# Exit Fast: rally, then a sharp drop below VWAP while holding
def spike_then_drop(m):
    if m < 30: return 0.0
    if m < 80: return 0.12 * (m - 30)
    return 6.0 - 0.6 * (m - 80)      # sharp drop while the first call (entered ~10:44) is still held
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
_saved = (ex.nearest_expiration, ex.option_instruments, ex.option_market_data_batch)
ex.nearest_expiration = lambda t: "2026-12-24"
ex.option_instruments = lambda t, e: [{"strike_price": "100", "type": "call", "url": "u1"}, {"strike_price": "100", "type": "put", "url": "u2"}]
ex.option_market_data_batch = lambda urls: [{"instrument": "u1", "gamma": None, "open_interest": "50", "volume": "9"},
                                            {"instrument": "u2", "gamma": "0.02", "open_interest": "40", "volume": "3"}]
try:
    _g1 = tas.fetch_chain_greeks("AAA", 100.0)[1]; _g2 = tas.fetch_chain_greeks("AAA", 100.0, need_gamma=False)[1]
finally:
    ex.nearest_expiration, ex.option_instruments, ex.option_market_data_batch = _saved
ok("chain after the close: contracts with a blanked gamma still count for flow / put-call (gamma 0), not for the engine",
   [r["type"] for r in _g1] == ["put"] and [(r["type"], r["gamma"], r["vol"]) for r in _g2] == [("call", 0.0, 9.0), ("put", 0.02, 3.0)],
   (_g1, _g2))
ok("daily: today's partial bar ignored; prior close and ATR(5) from completed days",
   daily["TSLA"]["prior_close"] == 400.0 and abs(daily["TSLA"]["atr_5"] - 4.0) < 1e-9, daily)

# CLI guard
try:
    ex.main(["--live", "--take-action"]); guard = False
except SystemExit as e:
    guard = e.code == 2
ok("CLI: --take-action refused without --paper", guard)

# ---------------------------------------------------------------- 30% stop loss on the option
import math
decay = lambda s, k: round(1.2 * math.exp(-abs(s - k) / 3), 2)      # time value shrinks away from the strike
summ, lines, calls = run_session(ef, at(9, 30), extrinsic=decay)
sl = [l for l in ev(lines, "EXIT (SIM)") if "STOP_LOSS_30PCT" in l]
def bought_sold(l):
    return float(l.split("(bought ")[1].split(")")[0]), float(l.split(" at bid ")[1].split(" ")[0])
ok("stop loss: falling option exits at STOP_LOSS_30PCT, before its time limit",
   bool(sl) and int(sl[0].split(" after ")[1].split(":")[0]) < 15, ev(lines, "EXIT (SIM)")[:3])
b, sbid = bought_sold(sl[0]) if sl else (1, 1)
ok("stop loss: exit bid is at or below 70% of the entry price, and only just (first poll past the line)",
   sbid <= round(b * 0.70, 2) and sbid > b * 0.5, (b, sbid, sl[:1]))
ok("stop loss: a STOP LOSS line explains the trigger", any(" STOP LOSS " in l and "30% below entry" in l for l in lines))
ok("stop loss: paper mode still placed NO orders", calls == [], calls)
summ50, lines50, _ = run_session(ef, at(9, 30), extrinsic=decay, stop_loss_pct=0.5)
sl50 = [l for l in ev(lines50, "EXIT (SIM)") if "STOP_LOSS_50PCT" in l]
ok("stop loss: --stop-loss-pct 50 waits for a 50% drop instead",
   not any("STOP_LOSS_30PCT" in l for l in lines50) and (not sl50 or bought_sold(sl50[0])[1] <= round(bought_sold(sl50[0])[0] * 0.5, 2)),
   sl50[:1])

from datetime import timedelta as _td
# ---------------------------------------------------------------- order prices and strike (user's rules)
ok("strike: TSLA 400 call -> spot + $5, put -> spot - $5",
   tas.target_strike(400, "call") == 405 and tas.target_strike(400, "put") == 395)
ok("strike: SOXL-like 30.00 -> capped at 2% (30.60 / 29.40)",
   abs(tas.target_strike(30, "call") - 30.6) < 1e-9 and abs(tas.target_strike(30, "put") - 29.4) < 1e-9)
ok("climax sell price: midpoint + 10% of the midpoint-to-ask spread", ex.climax_sell_price(2.00, 2.40) == 2.22)

steep = Market(path=lambda m: 0.0 if m < 30 else 0.4 * (m - 30), vol=lambda m: 1_000_000 if m < 30 else 1_600_000)
summ, lines, calls = run_session(steep, at(9, 25))
ent = ev(lines, "ENTRY (SIM)")
def mid_ok(l):
    m = float(l.split("at midpoint ")[1].split(" ")[0]); b = float(l.split("(bid ")[1].split(" ")[0])
    a = float(l.split("/ ask ")[1].split(")")[0]); return m == ex.to_tick((b + a) / 2, "down")
ok("paper: every entry is priced at the bid/ask midpoint (rounded down to the tick grid)", ent and all(mid_ok(l) for l in ent), ent[:1])
csell = [i for i, l in enumerate(lines) if " CLIMAX SELL " in l]
ok("paper: Parabolic Climax places a sell at midpoint + 10% (CLIMAX SELL), then exits at that limit",
   csell and "+ 10% of spread" in lines[csell[0]]
   and any("PARABOLIC_CLIMAX_TP" in l and " at limit " in l for l in lines[csell[0]:]) and calls == [], lines[csell[0]] if csell else ent[:2])

summ_rs, lines_rs, calls_rs = run_session(steep, at(9, 25), engine="regime")
hold_rs = ev(lines_rs, "CLIMAX HOLD")
ext_rs = [l for l in lines_rs if "CLIMAX_2MIN_EXTENSION" in l or "CLIMAX_TP_FLOOR" in l]
ok("3-Regime paper day: take-profit reached -> 2-minute hold -> sold by the extension rule, NO orders",
   calls_rs == [] and hold_rs and ext_rs and "PARABOLIC_CLIMAX_TP " not in " ".join(ev(lines_rs, "EXIT (SIM)")),
   (hold_rs[:1], ext_rs[:1], ev(lines_rs, "EXIT (SIM)")[:3]))
ex_rs = ev(lines_rs, "EXIT (SIM)")
ok("3-Regime time limits by entry time: before 10:00 none, 10:00-11:01 15 min, 11:02-12:00 5 min, afternoon none",
   [tas.r3_max_hold(at(h, m)) for h, m in ((9, 40), (9, 59), (10, 0), (11, 1), (11, 2), (12, 0), (15, 35))]
   == [None, None, 900, 900, 300, 300, None])
_ent_rs = ev(lines_rs, "ENTRY (SIM)")
_tl = [l for l in ex_rs if "TIME_LIMIT" in l]
ok("3-Regime paper day: time-limit exits only match the entry-time schedule (15 / 5 min); 09:3x entries hold until take-profit",
   ex_rs and all("TIME_LIMIT_15MIN" in l or "TIME_LIMIT_5MIN" in l for l in _tl)
   and all(("hold until take-profit" in l) == (l[:5] < "10:00") for l in _ent_rs)
   and all("after 5 min" in l for l in _ent_rs if "11:02" <= l[:5] <= "12:00")
   and all("after 15 min" in l for l in _ent_rs if "10:00" <= l[:5] < "11:02"), (_ent_rs[:4], ex_rs[:4]))

# working climax order: bid never reaches the limit -> closes at the midpoint after 60 s
said2 = []
pb = tas.PaperBroker(qty=1, nearest=False, say=lambda *a, **k: said2.append(a))
real_q = ex.get_option_quote
ex.get_option_quote = lambda oid: {"bid": 2.00, "ask": 2.40}
try:
    t0 = at(10, 0)
    pos = {"ticker": "TSLA", "contract": "C", "opt": {"id": "x"}, "entry_at": t0, "entry_fill": 1.50,
           "tp": 410.0, "fails": 0, "state": "HOLDING"}
    st3 = {"position": pos}
    pb.exit("TSLA", st3, pos, "PARABOLIC_CLIMAX_TP", 410.0, t0)
    held_open = st3["position"] is pos and pos["working"]["limit"] == 2.22

    pb.work("TSLA", st3, pos, 410.0, t0 + _td(seconds=30))
    still = st3["position"] is pos
    pb.work("TSLA", st3, pos, 410.0, t0 + _td(seconds=60))
finally:
    ex.get_option_quote = real_q
ok("paper climax: limit 2.22 rests 60 s without a fill, then closes at the midpoint 2.20",
   held_open and still and st3["position"] is None and pos["exit_fill"] == 2.20
   and pos["exit_reason"] == "PARABOLIC_CLIMAX_TP_MID", (pos.get("working"), pos.get("exit_fill"), said2))

# ---------------------------------------------------------------- STOCK mode (user's stock-only rules)
sh = tas.stock_hold
ok("stock hold: 09:30-10:00 climax or 30 min, 10:01-10:30 climax or 15 min, 10:31-15:30 3-6 min, after 15:30 -> 15:57",
   sh(at(9, 45)) == {"min_hold": 0, "max_hold": 1800, "close_at": None}
   and sh(at(10, 0) + timedelta(seconds=59))["max_hold"] == 1800 and sh(at(10, 1))["max_hold"] == 900
   and sh(at(10, 30) + timedelta(seconds=30))["max_hold"] == 900
   and sh(at(10, 31)) == {"min_hold": 180, "max_hold": 360, "close_at": None}
   and sh(at(15, 30) + timedelta(seconds=30))["max_hold"] == 360 and sh(at(15, 31))["close_at"] == tas.STOCK_CLOSE)
def spos(t):
    return {"entry_at": t, "tp": 410.0, "stop": 380.0, "stop_pct": 0.05, **sh(t)}
er = tas.stock_exit_reason
ok("stock exits: morning climax any time; midday climax only after 3 min, out at 6; after 15:30 only at 15:57",
   er(spos(at(9, 40)), 410.0, at(9, 41)) == "PARABOLIC_CLIMAX_TP"
   and er(spos(at(9, 40)), 409.0, at(10, 9, 59)) is None and er(spos(at(9, 40)), 409.0, at(10, 10)) == "TIME_LIMIT_30MIN"
   and er(spos(at(10, 15)), 409.0, at(10, 30)) == "TIME_LIMIT_15MIN"
   and er(spos(at(12, 0)), 411.0, at(12, 2)) is None and er(spos(at(12, 0)), 411.0, at(12, 3)) == "PARABOLIC_CLIMAX_TP"
   and er(spos(at(12, 0)), 400.0, at(12, 6)) == "TIME_LIMIT_6MIN"
   and er(spos(at(15, 35)), 420.0, at(15, 50)) is None and er(spos(at(15, 35)), 400.0, at(15, 57)) == "CLOSE_3:57")

ok("stock stop loss: 5% below entry exits at any time, even before 3 min and after 15:30; 30% stays for options",
   er(spos(at(12, 0)), 380.0, at(12, 1)) == "STOP_LOSS_5PCT" and er(spos(at(12, 0)), 380.01, at(12, 1)) is None
   and er(spos(at(15, 35)), 379.0, at(15, 40)) == "STOP_LOSS_5PCT" and tas.STOCK_STOP_LOSS_PCT == 0.05
   and tas.STOP_LOSS_PCT == 0.30)
summ, lines, calls = run_session(up, at(9, 25), stock=True)
ent, exs = ev(lines, "ENTRY (SIM)"), ev(lines, "EXIT (SIM)")
ok("stock paper: buys shares at the ask on call signals with a 5% stop, places NO orders", ent and calls == []
   and all("share(s) at ask" in l and "Buy Call" in l and "(-5%)" in l for l in ent), (ent[:1], calls[:2]))
crash = Market(path=lambda m: 0.0 if m < 30 else (0.12 * (m - 30) if m < 79 else 0.12 * 49 - 25 * (m - 79)),
               vol=lambda m: 1_000_000 if m < 30 else 1_600_000)
rep_stock = os.path.join(tempfile.mkdtemp(), "session_report.html")
summ_c, lines_c, _ = run_session(crash, at(9, 25), stock=True, report_path=rep_stock)
ok("stock paper: a fast drop after entry exits at STOP_LOSS_5PCT", any("STOP_LOSS_5PCT" in l for l in ev(lines_c, "EXIT (SIM)")),
   ev(lines_c, "EXIT (SIM)")[-3:])
def held_s(l):
    a = l.split(" after ")[1].split(" ")[0].split(":"); return int(a[0]) * 60 + int(a[1])
ok("stock paper: every exit follows the schedule for its entry time; P&L is per share (not x100)",
   len(exs) == len(ent) and all(("TIME_LIMIT_" in l or "PARABOLIC_CLIMAX_TP" in l or "CLOSE_3:57" in l) for l in exs)
   and all(abs(float(l.split("P&L ")[1].split()[0].replace(",", "")) - (float(l.split(" at bid ")[1].split()[0])
           - float(l.split("(bought ")[1].split(")")[0]))) < 0.006 for l in exs)
   and all(held_s(l) <= 1800 for l in exs), (exs[:3], summ["pnl"]))
down = Market(path=lambda m: 0.0 if m < 30 else -0.12 * (m - 30), vol=lambda m: 1_000_000 if m < 30 else 1_600_000)
summ_d, lines_d, calls_d = run_session(down, at(9, 25), stock=True)
ok("stock paper: put signals are commentary only (no short sales, no entries)", not ev(lines_d, "ENTRY (SIM)")
   and calls_d == [] and any("call signals only" in l for l in lines_d), [l for l in lines_d if "SIGNAL" in l][:2])

# ---------------------------------------------------------------- displayed report (--report)

ok("paper/live sessions also write the report page (stock session shows the stock holding rule)",
   os.path.exists(rep_stock) and "Live 0DTE Multi-Asset Scalp Matrix" in open(rep_stock, encoding="utf-8").read()
   and "stock (buys 09:33-15:56)" in open(rep_stock, encoding="utf-8").read())

def run_report_sim(mkt, start, patch=None, **kw):
    clk = Clock(start)
    real_time, real_now, real_rh, real_write = tas.time, ex._now, ex.rh, tas.report.write_report
    rh, calls = fake_rh(mkt, clk)
    if patch:
        patch(rh)
    ex.rh, ex._now, ex._LOGGED_IN = rh, clk.now, False
    tas.time = types.SimpleNamespace(sleep=clk.sleep, time=lambda: clk.t.timestamp())
    pages = []
    def capture(path, page):
        pages.append((clk.t, page))
        return real_write(path, page)
    tas.report.write_report = capture
    path, lines = os.path.join(tempfile.mkdtemp(), "report.html"), []
    try:
        tas.run_report(["TSLA"], path=path, out=lines.append, open_browser=False, poll_s=30, **kw)
    finally:
        tas.time, ex._now, ex.rh, tas.report.write_report = real_time, real_now, real_rh, real_write
    return pages, lines, calls, path

pages, rlines, rcalls, rpath = run_report_sim(up, at(8, 0), days=1)
times = [t for t, _ in pages]
_pm9 = [p for t, p in pages if t == at(9, 0)]
_pm935 = [p for t, p in pages if t == at(9, 35)]
ok("pre-market engine (user, Dec 31 2026): from 8:30 the engine reads today's pre-market candles (display only, no "
   "locks / actions); replaced at the open",
   _pm9 and "PRE-MARKET read" in _pm9[0] and "pre-market candles" in _pm9[0] and "pre-market</small>" in _pm9[0]
   and _pm935 and "PRE-MARKET read" not in _pm935[0]
   and not any((" LOCK" in l or " ACTION " in l) and l[:5] < "09:30" for l in rlines),
   [l for l in rlines if l[:5] < "09:30"][:5])
inside = [t for t in times if at(9, 30) <= t < at(16, 0)]
gap = lambda ts: [(b - a).total_seconds() for a, b in zip(ts, ts[1:])]
pre_t = [t for t in times if t < at(9, 30)]
post_t = [t for t in times if at(16, 0) <= t <= at(16, 59, 59)]
ok("report: written 8:30-17:00 ET only; every 30 s during market hours, every 5 min before 9:30 and after 16:00",
   times and times[0] == at(8, 30) and max(times) <= at(17, 0, 30)
   and all(29 <= g <= 46 for g in gap(inside)) and len(inside) >= 700
   and all(299 <= g <= 316 for g in gap(pre_t)) and all(299 <= g <= 316 for g in gap(post_t)) and len(post_t) >= 10,
   (times[:3], inside[:3], post_t[:3], len(inside), len(post_t)))
ok("report: the page reloads itself every 30 s in market hours, every 5 min outside; three sections on every page",
   all(('content="30"' if at(9, 30) <= t < at(16, 0) else 'content="300"') in p for t, p in pages)
   and all("1. Automated Take Action Report Summary" in p and "2. Live 0DTE Multi-Asset Scalp Matrix" in p
           and "3. Active Trigger Execution" in p for _, p in pages))
ok("report: console notes 'updated' at most every 5 min (not every 30 s)",
   0 < sum("updated" in l for l in rlines) <= 104, sum("updated" in l for l in rlines))
first = pages[0][1]
ok("report: before 9:30 shows prior close and pre-market price, engine not yet running",
   "pre-market" in first and "$400.00" in first and "Buy Call" not in first, first[first.find("<table>"):][:600])
mid = [p for t, p in pages if at(10, 0) <= t <= at(10, 50)]
ok("report: in session shows VWAP, triggers with climax exits, projected floor/ceiling, no invented imbalance/news",
   mid and all("Climax exit $" in p and "VWAP" in p and "Supply / Demand Walls" in p and "Cross Imbalance" not in p
                    and "Monitoring FOMC" not in p
               for p in mid), mid[:1])
ok("report: a locked trigger and the active Buy Call appear in section 3 during the uptrend",
   any("[LOCKED]" in p and "Buy Call &gt;" in p.split("3. Active Trigger")[1] for _, p in pages))
ok("report: setup/lock column states the locked trigger with its Parabolic Climax; tracked setups table lists each lock",
   any("CALL LOCKED &gt;" in p and "Parabolic Climax <b>$" in p for _, p in pages)
   and "Valid trigger locks now" in pages[-1][1]
   and any("Parabolic Climax (stated at lock)" in p and ("Trigger crossed" in p or "Locked, waiting" in p) for _, p in pages))
ok("report: report-only mode places NO orders and opens no position",
   rcalls == [] and not any("ENTRY" in l for l in rlines) and os.path.exists(rpath))
late_pages, late_lines, late_calls, _ = run_report_sim(up, at(16, 30), days=1)
lp = late_pages[0][1] if late_pages else ""
ok("report started AFTER the close: today's candles are replayed, every column filled, the day's locks tracked",
   late_pages and "no session values" not in lp and any(x in lp for x in ("Wait", "Buy", "trigger locked", "Reversal Detected"))
   and "Climax exit $" in lp
   and any("CATCH-UP" in l for l in late_lines) and late_calls == [], (late_lines[:4], lp[lp.find("Tracked"):][:400]))
mid_pages, mid_lines, _, _ = run_report_sim(up, at(13, 0), days=1)
mp = mid_pages[0][1] if mid_pages else ""
_trk = mp[mp.find("Valid trigger locks now"):]
ok("report started mid-day (valid or nothing): ended morning locks are NOT listed, only locks valid now",
   mid_pages and mid_pages[0][0] == at(13, 0) and "Valid trigger locks now" in mp
   and not any(x in _trk for x in ("Cleared", "Parabolic Climax reached", "Invalidated", "Ended:", "Killed")), _trk[:500])
nw = mid_pages[-1][1]
ok("report: Robinhood earnings date and the 2 newest headlines in the driver column (escaped, only http links)",
   "Earnings in 1 day</b>: Thu Dec 10 (after the close)" in nw and "&lt;b&gt;rallies&lt;/b&gt;" in nw
   and "Reuters · " in nw and "Older story" in nw and "Oldest story" not in nw and "javascript:" not in nw
   and "Macro calendar: add FRED_API_KEY to .env" in nw, nw[nw.find("Earnings"):][:300] if "Earnings" in nw else nw[:200])
# holding period moved under the trigger; shown only when that side's trigger is met (user's request)
_H = {"ta": "opt 15m", "r3": "opt TP+2m, 15m max"}
_rw = {"signal_code": "WAIT", "call_tp": 110.0, "put_tp": 90.0}
_s0 = {"tracked": []}
_s1 = {"tracked": [], "r3lock": {"side": "call", "tp": 112.5, "at": at(10, 5), "status": "ACTIVE"}}
_s2 = {"tracked": [{"side": "put", "status": "ACTIVE", "climax": 91.0, "price": 95.0, "candle": at(10, 0)}]}
ok("report: no trigger met -> no climax / holding under the triggers; header has no separate Holding Period column",
   tar_.trigger_hold(_s0, _rw, "call", _H) == "" and tar_.trigger_hold(_s0, _rw, "put", _H) == ""
   and tar_._hold_only(_s0, _rw, "call", _H) == ""
   and "Holding Period" not in tar_.render_html(["X"], {"X": {"row": None}}, at(9, 0), pre={"X": {}}, holds=_H))
ok("report: call trigger met (3-Regime) -> climax + holding under the CALL only; put lock -> under the PUT only",
   "3-Regime 10:05: TP <b>$112.50</b> · hold opt TP+2m, 15m max" in tar_.trigger_hold(_s1, _rw, "call", _H)
   and tar_.trigger_hold(_s1, _rw, "put", _H) == ""
   and "Climax <b>$91.00</b>" in tar_.trigger_hold(_s2, _rw, "put", _H) and "hold opt 15m" in tar_.trigger_hold(_s2, _rw, "put", _H)
   and tar_.trigger_hold(_s2, _rw, "call", _H) == ""
   and "hold opt" in tar_.trigger_hold(_s0, dict(_rw, signal_code="BUY_CALL"), "call", _H))
ok("hold_now: holding in force by entry time (options take action / 3-Regime / stock)",
   tas.hold_now(at(10, 30), "options") == "opt 15m"
   and tas.hold_now(at(11, 30), "options", True) == "opt TP+2m, 5m max"
   and tas.hold_now(at(9, 40), "options", True) == "opt TP+2m"
   and tas.hold_now(at(9, 40), "stock") == "stk 30m" and tas.hold_now(at(11, 0), "stock") == "stk 3-6m"
   and tas.hold_now(at(15, 40), "stock") == "stk to 15:57")

# Management Action column (user's request; replaced Trigger Spot Price): what to do now + the open position
_mrow = {"signal_code": "WAIT", "call_trigger": 110.0, "put_trigger": 90.0, "call_tp": 115.0, "put_tp": 85.0}
_mw = tar_.management_html({"tracked": []}, _mrow, _H)
_mr3 = tar_.management_html({"tracked": [], "r3lock": {"side": "call", "trigger": 108.0, "tp": 112.5, "at": at(10, 5),
                                                         "status": "ACTIVE"}}, _mrow, _H)
_mtp = tar_.management_html({"tracked": [], "r3lock": {"side": "call", "trigger": 108.0, "tp": 112.5, "at": at(10, 5),
                                                         "status": "REACHED", "reached_at": at(10, 20)}}, _mrow, _H)
_mlk = tar_.management_html(_s2, _mrow, _H)
_mta = tar_.management_html(_s0, dict(_mrow, signal_code="BUY_CALL"), _H)
ok("management action: Wait / 3-Regime buy with TP + hold / TP reached sell-by / valid lock ready / Take Action buy",
   "WAIT" in _mw and "no new buys" in _mw
   and "BUY CALL &gt; $108.00" in _mr3 and "TP <b>$112.50</b> · hold opt TP+2m, 15m max" in _mr3
   and "TP $112.50 reached" in _mtp and "sold by 10:22:00" in _mtp
   and "READY PUT &lt; $95.00" in _mlk and "locked, valid" in _mlk
   and "BUY CALL &gt; $110.00" in _mta and "Climax <b>$115.00</b>" in _mta, (_mw, _mr3, _mtp, _mlk, _mta))
_spos = {"kind": "stock", "contract": "1 sh TSLA", "entry_fill": 380.0, "entry_at": at(9, 41), "tp": 390.0, "qty": 1,
         "stop": 361.0, "stop_pct": 0.05, "min_hold": None, "max_hold": 1800, "close_at": None, "tier": 0.3}
_opos = {"contract": "TSLA 12/17 385C", "entry_fill": 2.0, "entry_at": at(10, 5), "tp": 390.0, "qty": 1,
         "max_hold": 900, "last_bid": 2.4, "side": "call"}
_pl_s = tas.position_lines(_spos, at(9, 55), 382.0)
_pl_o = tas.position_lines(_opos, at(10, 10), 386.0)
_pl_x = tas.position_lines(dict(_opos, ext={"until": at(10, 12, 30), "floor": 2.6}), at(10, 11), 390.5)
ok("management action: position lines - stock (now %, TP, stop, profit floor, out by) and option (bid %, stop bid, out by, 2-min hold)",
   _pl_s[0] == "HOLDING 1 sh TSLA @ $380.00 since 09:41 · now $382.00 (+0.53%)"
   and _pl_s[1] == "TP $390.00 · stop $361.00 (-5%) · floor $383.00 (30% of the way)" and _pl_s[2] == "out by 10:11"
   and "bid $2.40 (+20%)" in _pl_o[0] and "stop bid $1.40 (-30%)" in _pl_o[1] and _pl_o[2] == "out by 10:20"
   and "holding until 10:12:30" in _pl_x[1] and "$2.60" in _pl_x[1], (_pl_s, _pl_o, _pl_x))
import tempfile as _tf
_pp = os.path.join(_tf.mkdtemp(), "positions.json")
_pst = {"TSLA": dict(tas.new_state(), position=dict(_spos, side="call"), row={"live_spot": 382.0}), "SOXL": tas.new_state()}
tas.write_positions(_pp, ["TSLA", "SOXL"], _pst, at(9, 55))
_lp1, _lp2 = tas.load_positions(_pp, at(9, 56)), tas.load_positions(_pp, at(9, 58))
_rs = {"TSLA": dict(tas.new_state(), row=None)}
tas.write_report_page(os.path.join(os.path.dirname(_pp), "r.html"), ["TSLA"], _rs, at(9, 56), "report only", positions=_lp1)
ok("management action: the trading session writes its open positions each poll; the report window shows them only while fresh (2 min)",
   list(_lp1) == ["TSLA"] and _lp1["TSLA"][0].startswith("HOLDING 1 sh TSLA") and _lp2 == {}
   and _rs["TSLA"]["mgmt_pos"] == _lp1["TSLA"] and tas.load_positions(_pp + "x", at(9, 56)) == {}, (_lp1, _lp2))

# volume since the opening bell vs the usual by this time of day, and DMX, under the SMAs (user's request)
import volume_pace as vp_
_hh = [{"t": at(10, 30) - timedelta(days=k, hours=1) + timedelta(hours=h), "volume": 1e6} for k in range(1, 26) for h in range(7)]
_vb = [{"t": at(9, 30) + timedelta(minutes=5 * i), "volume": 150000.0} for i in range(15)]
_vp = vp_.pace(_hh, _vb, at(9, 30).date())
_vl = vp_.pace(_hh, [dict(b, volume=50000.0) for b in _vb[:3]], at(9, 30).date())   # 150K by 9:45 vs usual 250K
_vh = tar_.volume_html({"hist_h": _hh, "bars": _vb}, {"dmx": {"dmx_score": 45, "dmx_tier": "Bullish"}}, at(10, 46))
ok("volume since open: 2.25M by 10:45 vs usual 1.25M (1 full hour + a quarter) = HIGH 1.80x; early thin volume = LOW; DMX shown",
   _vp["vol"] == 2.25e6 and abs(_vp["usual"] - 1.25e6) < 1 and _vp["label"] == "HIGH" and _vp["at"] == at(10, 45)
   and _vl["label"] == "LOW" and "Volume since open 2.25M" in _vh and "Volume since open 2.25M<br>" in _vh and "HIGH</span> 1.80x usual by 10:45" in _vh
   and "DMX +45 Bullish" in _vh and vp_.pace(_hh, [], at(9, 30).date()) is None
   and "waiting for the first 5-min candle" in tar_.volume_html({}, {"dmx": {}}, at(9, 31)), (_vp, _vl, _vh))

# trailing 5 sessions' % change under the prior close, newest date first (user's request)
from datetime import date as _date
_td = [{"d": _date(2026, 12, 10) + timedelta(days=i), "high": c, "low": c, "close": c}
       for i, c in enumerate([100.0, 101.0, 99.5, 99.5, 102.0, 103.1, 103.1])]
_th = tar_.trailing_html({"hist_d": _td})
_dates = re.findall(r"Dec (\d\d)", _th)
# REMAINING-DAY RANGE (user's rule): 65%-touch boundaries 11:00-15:30, per ticker / phase, IV and catalyst
_rh = eng.remaining_half
_a = _rh(1, 30, 45, 2.0, 0.3, 240, 16.0, "TSLA", 380.0)          # high volume, momentum + DMX/ADX up -> wide high
_b = _rh(-1, 30, 45, 2.0, 0.3, 240, 16.0, "TSLA", 380.0)         # the low side against them -> narrower
_c = _rh(1, 30, 45, 2.0, 0.3, 60, 16.0, "TSLA", 380.0)           # less time left -> closer
_d = _rh(1, 30, 45, 2.0, 0.3, 240, 16.0, "NBIS", 380.0)          # another ticker's own factor
_ivhi = _rh(1, 0, 20, 1.0, 0.0, 240, 16.0, "TSLA", 380.0, 5.0) / _rh(1, 0, 20, 1.0, 0.0, 240, 16.0, "TSLA", 380.0)
_ivlo = _rh(1, 0, 20, 1.0, 0.0, 240, 16.0, "TSLA", 380.0, 0.01) / _rh(1, 0, 20, 1.0, 0.0, 240, 16.0, "TSLA", 380.0)
_cat = _rh(1, 0, 20, 1.0, 0.0, 240, 16.0, "TSLA", 380.0, None, 1.2) / _rh(1, 0, 20, 1.0, 0.0, 240, 16.0, "TSLA", 380.0)
_now = at(13, 0)
_cm = tas.catalyst_mult({"info": {"macro": {"events": [{"date": _now.date(), "label": "FOMC", "time": "2:00 PM"}]}}}, _now)
_cm2 = tas.catalyst_mult({"info": {"macro": {"events": [{"date": _now.date(), "label": "CPI", "time": "8:30 AM"}]},
                                   "earnings": {"date": _now.date(), "timing": "am"}}}, _now)
_cm3 = tas.catalyst_mult({"info": {"earnings": {"date": _now.date(), "timing": "pm"}}}, _now)
ok("remaining-day range: 65%-touch distances react to volume/momentum/DMX, time left, ticker, IV (capped) and catalyst",
   _a > _b > 0 and _c < _a and abs(_d - _a) > 0.01 and abs(_ivhi - 1.25) < 1e-9 and abs(_ivlo - 0.8) < 1e-9
   and abs(_cat - 1.2) < 1e-9 and _cm[0] == 1.2 and "FOMC" in _cm[1] and _cm2 == (1.15, "earnings reported") and _cm3[0] == 1.0,
   (_a, _b, _c, _d, _ivhi, _ivlo, _cm, _cm2, _cm3))
# remaining-day boundaries logged once per completed candle 11:00-15:30, never before 11:00
_ld = tempfile.mkdtemp(); _old = tas.RANGE_LOG_DIR; tas.RANGE_LOG_DIR = _ld
_bar = {"t": at(12, 0)}
_row = {"up_half": 2.0, "dn_half": 1.5, "range_high": 102.0, "range_low": 98.5, "dmx": {"dmx_score": 30, "adx_raw": 33.0},
        "call_tp": 101.76, "put_tp": 98.68}
_stl = {}
for _ in range(2):
    tas.log_range("TSLA", _stl, at(12, 5, 10), 100.0, _bar, {"vol_pace_30m": 1.3}, _row, {"regime": "Same-Day Remaining Range"})
tas.log_range("TSLA", {}, at(10, 5), 100.0, {"t": at(10, 0)}, {}, _row, {"regime": "24-Hour Anchor Window"})
_lf = os.path.join(_ld, f"remaining_{at(12, 0):%Y-%m-%d}.jsonl")
_lines = open(_lf).read().splitlines() if os.path.exists(_lf) else []
tas.RANGE_LOG_DIR = _old
ok("remaining-day range logged once per candle, only in the 11:00-15:30 window",
   len(_lines) == 1 and json.loads(_lines[0])["up"] == 2.0 and json.loads(_lines[0])["pace30"] == 1.3, _lines)
# header dots by Management Action, ticker cell by setup / lock, flash alerts (user's requests)
_n = at(11, 0)
_lock = {"side": "call", "price": 101.0, "climax": 103.0, "at": at(10, 58), "status": "ACTIVE", "status_at": at(10, 58)}
_sa = {"call_lock": _lock, "tracked": [_lock], "row": {"signal_code": "WAIT"}}
_sb = {"put_since": at(10, 57), "row": {"signal_code": "WAIT"}, "tracked": []}
_old_lock = dict(_lock, at=at(10, 0), status_at=at(10, 0))
_sc = {"call_lock": _old_lock, "tracked": [_old_lock], "row": {"signal_code": "BUY_CALL"}}
_al = tar_.alerts(["AAA", "BBB", "CCC"], {"AAA": _sa, "BBB": _sb, "CCC": _sc}, _n)
_dh = tar_.dots_html(["AAA", "BBB", "CCC"], {"AAA": _sa, "BBB": _sb, "CCC": _sc})
ok("dots coloured by Management Action, ticker cell by lock, alerts for fresh setups / locks only",
   tar_.mgmt_kind(_sa, _sa["row"]) == "ready_call" and tar_.mgmt_kind(_sc, _sc["row"]) == "buy_call"
   and tar_.mgmt_kind(_sb, _sb["row"]) == "wait" and "class='dot m-ready_call' href='#tk-AAA'" in _dh
   and "tk-call-locked" in tar_.ticker_cell("AAA", _sa) and "tk-put-forming" in tar_.ticker_cell("BBB", _sb)
   and "class='tk'" in tar_.ticker_cell("ZZZ", {})
   and [a["kind"] for a in _al] == ["call-locked", "put-forming"] and "LOCKED" in _al[0]["text"]
   and "setup forming" in _al[1]["text"], (_al, _dh))
# market trackers on the far right of the header dots (user's request): VIX / NDX index values, IEF quote
_tf = os.path.join(tempfile.mkdtemp(), "ic.json")
_p1 = tas._index_prev("VIX", 17.0, at(9, 0).date(), _tf)                       # first day: no prior close
_p2 = tas._index_prev("VIX", 17.5, at(9, 0).date(), _tf)                       # same day: still none, last = 17.5
_p3 = tas._index_prev("VIX", 18.0, (at(9, 0) + timedelta(days=1)).date(), _tf)  # next day: prior close = 17.5
_rows = tas._index_rows({"data": {"quotes": [{"instrument_id": "a", "value": "17.47"}]}, "x": [{"instrument_id": "b", "value": "1"}]})
class _R:
    def __init__(self, code, body): self.status_code, self._b = code, body
    def json(self): return self._b
_calls = []
def _fake_try(path, key):
    _calls.append(path)
    return _R(404, {}) if len(_calls) < 3 else _R(200, {"results": [{"symbol": "VIX", "value": "17.47"}]})
_orig_try = tas._index_try; tas._index_try = _fake_try
_iv = tas._index_values(); tas._index_try = _orig_try
ok("index values: tries the addresses in order, keeps the first that answers, maps symbol rows to ids",
   _iv == {tas.TRACK_INDEXES[0][1]: 17.47} and len(_calls) == 3 and tas._index_url["i"] == 2, (_iv, _calls))
tas._index_url["i"] = None
_ot, _orh = tas._index_values, ex.rh
ex.rh = types.SimpleNamespace(stocks=types.SimpleNamespace(get_quotes=lambda syms: []))
tas._track_cache.update(at=0.0, data=None, last={})
tas._index_values = lambda: {tas.TRACK_INDEXES[0][1]: 17.5}
_t1 = tas.fetch_trackers(at(10, 0), path=os.path.join(tempfile.mkdtemp(), "ic.json"))
tas._index_values = lambda: {}
_t2 = tas.fetch_trackers(at(10, 1), path=os.path.join(tempfile.mkdtemp(), "ic.json"))
tas._index_values = _ot; ex.rh = _orh; tas._track_cache.update(at=0.0, data=None, last={})
ok("trackers keep their last good value when a read fails (never blank once seen)",
   _t1[0]["value"] == 17.5 and _t2[0]["value"] == 17.5 and _t2[1]["value"] is None, (_t1, _t2))
_html = tar_.render_html([], {}, at(10, 0), trackers=_t2)
# saved option-chain snapshots survive a restart (user: walls / skew blanked after restarting the report)
_fst = {"AAA": tas.new_state(), "BBB": tas.new_state()}
_fst["AAA"]["flow"] = {"day": at(10, 0).date(), "open": {"t": at(9, 35)}, "snaps": [{"t": at(10, 0), "spot": 1.0, "c": {("call", 5.0): {"vol": 1.0}}}]}
_fst["AAA"]["pcr"] = {"day": at(10, 0).date(), "open": None, "now": None, "hist": []}
_fst["BBB"]["flow"] = {"day": at(9, 0).date() - timedelta(days=1), "open": None, "snaps": []}
tas.save_flow(_fst, at(10, 0), "report")
_new = {"AAA": tas.new_state(), "BBB": tas.new_state(), "CCC": tas.new_state()}
_nr = tas.load_flow(_new, at(15, 0), "report")
_none = tas.load_flow({"AAA": tas.new_state()}, at(15, 0), "session")
ok("options flow: today's chain snapshots are saved and restored after a restart (yesterday's are not)",
   _new["AAA"]["flow"]["snaps"][0]["c"][("call", 5.0)]["vol"] == 1.0 and _new["AAA"]["pcr"]["day"] == at(10, 0).date()
   and not _new["BBB"].get("flow") and _none == 0, (_nr, _new["BBB"].get("flow")))
ok("Session High-Low column narrow (user's requests): high over low, shrinks to its content; Live Spot shrinks to its first line",
   "td.shl{width:1%;min-width:0;" in _html and ".shl .pin{white-space:normal" in _html
   and "td.spotc{width:1%}" in _html, "")
# final dealer pin stays up until 9:29 of the next session (user's request)
_pf = os.path.join(tempfile.mkdtemp(), "pins.json")
_osum = tas.flow.summary
tas.flow.summary = lambda st, now: {"pin": 45.0, "max_pain": 43.0} if st.get("flow") else None
_ps = {"SOXL": dict(tas.new_state(), flow={"x": 1}), "AMD": tas.new_state()}
tas.save_pins(_ps, at(15, 0), _pf); _early = os.path.exists(_pf)
tas.save_pins(_ps, at(15, 59), _pf)
tas.flow.summary = _osum
_ls = {"SOXL": tas.new_state(), "AMD": tas.new_state()}
tas.load_pins(_ls, _pf)
_nd = lambda h, m: at(h, m) + timedelta(days=1)
_lp1 = tar_.last_pin_html(_ls["SOXL"], 44.0, _nd(8, 45)); _lp2 = tar_.last_pin_html(_ls["SOXL"], 44.0, _nd(9, 30))
_lp3 = tar_.last_pin_html(_ls["SOXL"], 44.0, at(16, 30))
_pg = tar_.render_html(["SOXL"], {"SOXL": dict(_ls["SOXL"], row=None)}, _nd(9, 0), pre={"SOXL": {"spot": 44.0, "prior_close": 44.5}})
ok("final dealer pin / max pain (saved from 15:30) shown before the next open until 9:29, then gone",
   not _early and "Dealer pin <b>$45.00</b>" in _lp1 and "Max pain <b>$43.00</b>" in _lp1 and "until 9:29" in _lp1
   and _lp2 == "" and _lp3 == "" and "Dealer pin <b>$45.00</b>" in _pg and "last_pin" not in _ls["AMD"]
   and "Dealer pin <b>$45.00</b>" in tar_.pin_html(_ls["SOXL"], 44.0, at(16, 30)) and tar_.pin_html(_ls["SOXL"], 44.0, at(15, 0)) == "",
   (_lp1, _lp2))
# volume right after the open (user: it came too late): forming candle counted; pre-market page reloads at 9:30:20
import volume_pace as _vp
_fm = {"t": at(9, 30), "volume": 250000.0}
_v0 = _vp.pace([], [], at(9, 31).date(), _fm, at(9, 31))
_v1 = _vp.pace([], [], at(9, 31).date())
ok("volume since open shows from the first minute (forming candle), the page reloads 20 s after the open",
   _v0 and _v0["vol"] == 250000.0 and _v0["at"] == at(9, 31) and _v1 is None
   and tar_._refresh_in(at(9, 28), 300) == 140 and tar_._refresh_in(at(9, 0), 300) == 300
   and tar_._refresh_in(at(10, 0), 30) == 30, (_v0, tar_._refresh_in(at(9, 28), 300)))
# 9:30-9:35 provisional row (user: DMX / Algorithmic Action came after 9:35): display only, nothing locks or trades
_pm = Market("NVDA", 120.0, path=lambda m: 0.08 * m)
_pb = ta.completed_bars(ta.parse_bars(_pm.intraday_raw(at(9, 31, 30))), at(9, 31, 30))
_pall = ta.parse_bars(_pm.intraday_raw(at(9, 31, 30)))
_pf = [b for b in _pall if b["t"] == at(9, 30)][0]
_ps = tas.new_state()
_said = []
tas.step("NVDA", _ps, at(9, 31, 30), _pm.spot(at(9, 31, 30)), _pb, {"prior_close": 120.0, "atr_5": 3.0}, [],
         tas.ReportBroker(1, True, lambda *a, **k: _said.append(a)), lambda *a, **k: _said.append(a), forming=_pf)
_pr = _ps["row"]
_pv = tar_.action_view(_ps, _pr, at(9, 31, 30))[0] if _pr else ""
ok("before the first candle closes the row shows (DMX, action) as display only: Wait, no lock, no trade, no log",
   _pr is not None and _pr.get("provisional") and _pr["signal_code"] == "WAIT" and _pr.get("dmx") is not None
   and not _ps["call_lock"] and not _ps["put_lock"] and not _ps["tracked"] and _ps["position"] is None
   and not _said and "first candle forming" in _pv, (_pr and _pr.get("prov_signal"), _said, _pv))
# GAMMA LEVELS table under the spot (user's request): short / long / zero gamma + where spot gravitates; SMAs under prior close
_gch = [{"strike": 95.0, "type": "put", "gamma": 0.05, "oi": 9000}, {"strike": 100.0, "type": "call", "gamma": 0.04, "oi": 1000},
        {"strike": 100.0, "type": "put", "gamma": 0.04, "oi": 1200}, {"strike": 105.0, "type": "call", "gamma": 0.05, "oi": 8000}]
_glv = of_.gamma_levels(_gch, 103.0)
_gst = {"chain": _gch}
_gup = tar_.gamma_html(_gst, {"gamma": {"zero_gamma_level": 100.2}}, 103.0)
_gdn = tar_.gamma_html(_gst, {"gamma": {"zero_gamma_level": 100.2}}, 97.0)
_gfz = tar_.gamma_html(_gst, {"gamma": {"zero_gamma_level": 100.2}}, 100.5)
_gno = tar_.gamma_html({}, {"gamma": {"zero_gamma_level": 100.2}}, 103.0)
ok("gamma levels: short = most negative GEX strike, long = most positive; gravitating to long above zero γ, "
   "short below, flip zone near it; table order Short / Long / Zero",
   _glv["short"] == 95.0 and _glv["long"] == 105.0 and "Gravitating to ▲ <b>Long γ $105.00" in _gup
   and "Gravitating to ▼ <b>Short γ $95.00" in _gdn and "flip zone" in _gfz and "waiting for the option chain" in _gno
   and _gup.index("Short γ") < _gup.index("Long γ") < _gup.index("Zero γ") < _gup.index("Gravitating"), (_glv, _gup))
_snw = tar_.sma_html({"hist_d": None}, 100.0, at(10, 0))
ok("SMA table moved under the prior close (own function), the spot cell holds the gamma table",
   "SMAs: loading" in _snw and "smat" not in tar_.spot_extras({"hist_d": None}, None, 100.0, at(10, 0))
   and "gamt" in tar_.spot_extras({}, None, 100.0, at(10, 0)), _snw)
_gs1 = tar_.spot_extras({"chain": _gch}, {"vwap": 100.0, "gamma": {"gamma_state": "Long Gamma", "zero_gamma_level": 98.0}}, 101.0, at(10, 0))
_gs2 = tar_.gamma_status_html({"gamma": {"gamma_state": "Short Gamma", "zero_gamma_level": 105.0}}, 101.0)
_pss = {"flow": None, "last_pin": {}}
_pss["pin_seen"] = {"date": at(15, 50).date().isoformat(), "pin": 101.0, "max_pain": 99.0}
ok("gamma status right under the VWAP line; dealer pin / max pain kept steady from 15:45 when a reading misses",
   _gs1.index("VWAP (session") < _gs1.index("Gamma: <b class='callt'>Long Gamma</b>") < _gs1.index("gamt")
   and "Short Gamma" in _gs2 and "spot below" in _gs2
   and "Gamma:" not in tar_.spot_extras({}, {"vwap": 100.0, "gamma": {"gamma_state": "Gamma Flip Zone", "zero_gamma_level": 101.0}}, 101.0, at(10, 0))
   and "Dealer pin <b>$101.00" in tar_.pin_html(_pss, 100.0, at(15, 50)) and "Max pain <b>$99.00" in tar_.pin_html(_pss, 100.0, at(15, 50)),
   (_gs1, tar_.pin_html(_pss, 100.0, at(15, 50))))
# after a restart past the close the engine has no chain: gamma table / status use the saved flow snapshot
_fsnap = of_.snapshot([dict(r, vol=10.0) for r in _gch], 103.0, at(16, 5))
_fst = {"flow": {"day": at(16, 5).date(), "open": None, "snaps": [_fsnap]}}
_fhtml = tar_.spot_extras(_fst, {"vwap": 102.0, "gamma": {"gamma_state": "Gamma Flip Zone", "zero_gamma_level": 103.0}}, 103.0, at(16, 30))
ok("restart after the close: gamma status and levels come from the saved option-chain snapshot",
   "Long γ</td><td><b>$105.00" in _fhtml and "Short γ</td><td><b>$95.00" in _fhtml and "Gamma: <b" in _fhtml
   and "waiting for the option chain" not in _fhtml, _fhtml[:600])
# EXCHANGE CALENDAR (user, Dec 24 2026: half sessions not known): 1:00 PM early close, holidays
_hd = lambda h, m: datetime(2026, 12, 24, h, m, tzinfo=ex.EST)
_xm = lambda h, m: datetime(2026, 12, 25, h, m, tzinfo=ex.EST)
_spos = {"entry_at": _hd(10, 40), "stop": 0.0, "stop_pct": 0.05, "tp": 999.0, "entry_fill": 100.0, "close_at": None,
         "min_hold": 0, "max_hold": 10 ** 6}
ok("half day Dec 24: market open until 13:00 only, safety close / 0DTE / buy windows / hold rules move 3 h earlier; "
   "Dec 25 holiday closed",
   ex.market_open(_hd(12, 59)) and not ex.market_open(_hd(13, 0)) and not ex.market_open(_xm(10, 0))
   and ex.market_open(at(15, 59)) and ex.session_close(_hd(9, 0).date()) == ex.EARLY_CLOSE
   and tas._nt(_hd(12, 57)) >= tas.ABANDON and tas._nt(_hd(12, 56)) < tas.ABANDON and tas._nt(_hd(11, 0)) == ex.dtime(11, 0)
   and tas.stock_exit_reason(_spos, 101.0, _hd(12, 57)) == "CLOSE_3:57" and tas.stock_exit_reason(_spos, 101.0, _hd(12, 50)) is None
   and tas.window_block(_hd(12, 10), False) and not tas.window_block(_hd(12, 40), False) and not tas.window_block(_hd(12, 50), True)
   and tas.window_block(_hd(12, 58), True) == "outside the stock buy window (09:33-12:56)"
   and tas.zero_dte_block({"expiration": "2026-12-24"}, _hd(12, 28)) == "0DTE contract: no buys from 12:28"
   and tas.max_hold_seconds(_hd(12, 40)) == 120 and tas.stock_hold(_hd(12, 40))["close_at"] == ex.dtime(12, 57)
   and tas._mins_to_close(_hd(12, 0)) == 60 and eng.resolve_dynamic_anchor(ex.nominal(_hd(12, 40)))["regime"] != "Same-Day Remaining Range"
   and ex.ct(tas.REPORT_END, _hd(9, 0).date()) == ex.dtime(14, 0) and ex.ct(tas.REPORT_END, at(9, 0).date()) == tas.REPORT_END
   and not ex.trading_day(_xm(9, 0).date()) and ex.trading_day(at(9, 0).date()), "")
# no forming candle from Robinhood yet at 9:30: provisional row from quotes (display only)
_qs = tas.new_state(); _qsaid = []
tas.step("NVDA", _qs, at(9, 30, 20), 120.5, _pb, {"prior_close": 120.0, "atr_5": 3.0}, [],
         tas.ReportBroker(1, True, lambda *a, **k: _qsaid.append(a)), lambda *a, **k: _qsaid.append(a), forming=None)
tas.step("NVDA", _qs, at(9, 30, 50), 121.0, _pb, {"prior_close": 120.0, "atr_5": 3.0}, [],
         tas.ReportBroker(1, True, lambda *a, **k: _qsaid.append(a)), lambda *a, **k: _qsaid.append(a), forming=None)
ok("9:30 without Robinhood's forming candle: row from quotes (open 120.5, high 121), display only",
   _qs["row"] and _qs["row"].get("provisional") and _qs["prov_src"] == "quotes" and _qs["qcandle"]["open"] == 120.5
   and _qs["qcandle"]["high"] == 121.0 and not _qsaid and not _qs["tracked"]
   and "(from quotes)" in tar_.action_view(_qs, _qs["row"], at(9, 30, 50))[0], _qs.get("qcandle"))
# PAGE NEVER FREEZES (user, Dec 29 2026: page stopped at 9:34): a bad value in one ticker leaves the rest on the page
_gs = {"AAA": tas.new_state(), "BBB": tas.new_state()}
_gs["BBB"]["pcr"] = {"day": at(9, 36).date(), "now": {"ratio": None, "pv": 1, "cv": 0}, "open": None, "hist": []}
_gst = {"AAA": {"spot": 10.0, "prior_close": 9.0}, "BBB": {"spot": 20.0, "prior_close": 19.0}}
_good = tar_.render_html(["AAA"], {"AAA": _gs["AAA"]}, at(9, 36), pre=_gst)
for _x in ("AAA", "BBB"):
    _gs[_x]["row"] = None
_orig_status = tar_.trailing_html
tar_.trailing_html = lambda st: (_ for _ in ()).throw(TypeError("boom")) if st is _gs["BBB"] else _orig_status(st)
try:
    _gp = tar_.render_html(["AAA", "BBB"], _gs, at(9, 36), pre=_gst)
    _gerr = list(tar_.RENDER_ERRORS)
finally:
    tar_.trailing_html = _orig_status
_ed = tempfile.mkdtemp()
_orig_render = tar_.render_html
tar_.render_html = lambda *a, **k: (_ for _ in ()).throw(ValueError("page boom"))
try:
    tas.write_report_page(os.path.join(_ed, "report.html"), ["AAA"], {"AAA": _gs["AAA"]}, at(9, 37), "report only",
                          pre=_gst, positions={})
finally:
    tar_.render_html = _orig_render
_fp = open(os.path.join(_ed, "report.html"), encoding="utf-8").read()
_fl = open(os.path.join(_ed, "report_errors.txt"), encoding="utf-8").read()
ok("one ticker's bad data: rest of the page still written with a warning naming it; whole-page failure -> error page "
   "+ logs/report_errors.txt (never a frozen old page)",
   bool(_gerr) and "[BBB]" in _gerr[0] and "TypeError: boom" in _gerr[0] and "Section 1: BBB could not be shown" in _gp
   and "$10.00" in _gp,
   _gerr[:1])
ok("whole-page failure writes an error page with the time and the error, and logs the traceback",
   "could not be built at 09:37:00 AM ET" in _fp and "page boom" in _fp and "ValueError: page boom" in _fl, _fp[:200])
_an = lambda d, h, m: tar_.anchor_now(datetime(2026, 12, d, h, m, tzinfo=ex.EST))
ok("same-day remaining range: 11:00-15:30 on a full day (label 11:00 AM -> 3:30 PM), 11:00-12:30 on the Dec 24 half day "
   "(labels in real times)",
   _an(29, 10, 59)["regime"] == "24-Hour Anchor Window" and _an(29, 11, 0)["regime"] == "Same-Day Remaining Range"
   and _an(29, 15, 29)["regime"] == "Same-Day Remaining Range" and _an(29, 15, 30)["regime"] == "24-Hour Anchor Window"
   and _an(29, 12, 0)["window_label"] == "11:00 AM → 3:30 PM"
   and _an(24, 12, 29)["regime"] == "Same-Day Remaining Range" and _an(24, 12, 30)["regime"] == "24-Hour Anchor Window"
   and _an(24, 11, 30)["window_label"] == "11:00 AM → 12:30 PM" and _an(24, 12, 40)["window_label"] == "12:30 PM → 11:00 AM EST"
   and "12:45 PM" in _an(24, 11, 30)["execute_window"] and "12:55 PM" in _an(24, 11, 30)["abandon_rule"],
   (_an(29, 12, 0), _an(24, 11, 30)))
# DEALER HEDGE FLOW (user, Dec 30 2026): calls sold -> dealers buy shares, puts sold -> dealers sell shares
import options_flow as _of
def _hrows(cv, pv):
    return [{"strike": 100.0, "type": "call", "vol": cv, "oi": 5000, "mark": 1.2, "delta": 0.5, "iv": 0.4, "gamma": 0.05},
            {"strike": 100.0, "type": "put", "vol": pv, "oi": 5000, "mark": 1.1, "delta": -0.5, "iv": 0.4, "gamma": 0.05}]
_hs, _hb = tas.new_state(), tas.new_state()
for _m, _cv, _pv in ((35, 100, 100), (37, 150, 300), (39, 200, 600), (41, 220, 900)):
    _of.update_flow(_hs, _hrows(_cv, _pv), 100.0, at(9, _m))
    _of.update_flow(_hb, _hrows(_pv, _cv), 100.0, at(9, _m))
_hsell = tar_.hedge_html(_hs, {"live_spot": 95.0, "gamma": {"zero_gamma_level": 100.0}}, at(9, 41))
_hbuy = tar_.hedge_html(_hb, {"live_spot": 106.0, "gamma": {"zero_gamma_level": 100.0}}, at(9, 41))
_hwait = tar_.hedge_html(tas.new_state(), None, at(9, 41))
ok("dealer hedge flow: puts sold -> dealers SELLING shares (since when; short gamma -> further downward pressure); calls "
   "sold -> BUYING shares (long gamma -> may be absorbed); waiting before two snapshots",
   "Dealers est. SELLING ~14.0K sh" in _hsell and "since <b>09:35</b>" in _hsell and "further downward pressure likely" in _hsell
   and "Dealers est. BUYING ~14.0K sh" in _hbuy and "upward pressure may be absorbed" in _hbuy
   and "waiting for two option-chain snapshots" in _hwait
   and _of.hedge_dir({"csh": 55.0, "psh": 45.0}) == "BALANCED", (_hsell, _hbuy))

def _ivs(t, cvol, pvol, civ, piv):
    return {"t": t, "spot": 100.0, "c": {
        ("call", 101.0): {"vol": cvol, "oi": 1000, "mark": 1.0, "delta": 0.5, "iv": civ, "gamma": 0.02},
        ("put", 99.0): {"vol": pvol, "oi": 1000, "mark": 1.0, "delta": -0.5, "iv": piv, "gamma": 0.02}}}
_iv0 = _ivs(at(9, 35), 100, 100, 0.60, 0.60)
# MU case: calls heavier on vol/OI but call IV falling -> traders SELLING calls (bearish), not bullish
_ivA = {"flow": {"day": at(10, 0).date(), "open": _iv0, "snaps": [_iv0, _ivs(at(9, 45), 3000, 2000, 0.595, 0.61),
                                                                 _ivs(at(10, 0), 5760, 4480, 0.592, 0.615)]},
        "pcr": {"now": {"ratio": 4480 / 5760, "pv": 4480, "cv": 5760, "po": 1000, "co": 1000}}}
# puts bought with put IV rising, spot below zero gamma -> dealers selling puts into short gamma
_ivB = {"flow": {"day": at(10, 0).date(), "open": _iv0, "snaps": [_iv0, _ivs(at(9, 45), 1000, 1000, 0.60, 0.60),
                                                                 _ivs(at(10, 0), 1200, 3000, 0.60, 0.62)]},
        "pcr": {"now": {"ratio": 2.5, "pv": 3000, "cv": 1200, "po": 1000, "co": 1000}}}
tar_._PAGE_NOW["now"] = at(10, 0)
_vA, _hB = _of.voi_read(_ivA, at(10, 0)), _of.dealer_hedge(_ivB, at(10, 0))
_pA, _pB = tar_.pcr_html(_ivA), tar_.pcr_html(_ivB)
_hhB = tar_.hedge_html(_ivB, {"gamma": {"zero_gamma_level": 110.0}, "live_spot": 100.0}, at(10, 0))
tar_._PAGE_NOW["now"] = None
ok("vol/OI x IV (user, Dec 31 2026): IV change says who traded - calls heavier with call IV down = traders SELLING "
   "calls (bearish); put IV up = dealers selling puts, into short gamma = downside can accelerate; flow check agrees",
   _vA["heavy"] == "call" and _vA["who"] == "sold" and _vA["view"] == -1 and "traders <b>SELLING calls</b> (bearish)" in _pA
   and "vdot red" in _pA and _hB["dir"] == "SELL" and _hB["who"]["put"] == "bought"
   and "Dealers SELLING puts into short γ" in _hhB and "downside can accelerate" in _hhB
   and "puts sold (IV +2.0)" in _hhB and "traders <b>BUYING puts</b> (bearish)" in _pB and "Flow check: bearish" in _pB
   and _of.hedge_dir({"csh": 100.0, "psh": 0.0, "civ": -0.01}) == "SELL", (_vA, _pA, _hhB, _pB))
# REVERSAL SETUP (user, Dec 30 2026): "Reversal P to C or C to P" on the page, header dots, alerts, section 4
_rs = tas.new_state()
_rrow = {"signal_code": "WAIT", "live_spot": 100.0, "vwap": 99.0, "dmx": {"dmx_score": 10, "adx_expanding": True}}
_rs["row"] = _rrow
_rs["tracked"] = [{"side": "call", "price": 101.0, "climax": 103.0, "at": at(10, 0), "candle": at(9, 55),
                   "status": "INVALIDATED", "status_at": at(10, 20), "note": "", "best": 100.0}]
_rv = tar_.reversal_now(_rs, _rrow, at(10, 22))
_rpage = tar_.render_html(["AAA"], {"AAA": _rs}, at(10, 22), pre={"AAA": {"spot": 100.0, "prior_close": 99.0}})
_rold = tar_.reversal_now(_rs, _rrow, at(10, 26))
_rs2 = tas.new_state(); _rrow2 = dict(_rrow, signal_code="REVERSAL_CALL"); _rs2["row"] = _rrow2
_re1 = tar_.reversal_now(_rs2, _rrow2, at(11, 0)); _re2 = tar_.reversal_now(_rs2, _rrow2, at(11, 2))
ok("reversal setup: invalidated call lock -> 'Reversal C → P' (dot, legend, alert, section 4 Setup now) for one candle; "
   "engine Reversal Call -> 'Reversal P → C' keeping its first time",
   _rv and _rv["kind"] == "rev_cp" and "m-rev_cp" in _rpage and "REVERSAL C→P" in _rpage and "Reversal C → P" in _rpage
   and any("REVERSAL C → P" in x["text"] for x in tar_.alerts(["AAA"], {"AAA": _rs}, at(10, 22))) and "Setup now" in _rpage and "Flow lean" not in _rpage and _rold is None
   and _re1["kind"] == "rev_pc" and _re2["at"] == at(11, 0) and tar_.mgmt_kind(_rs2, _rrow2) == "rev_pc", (_rv, _re2))
# PROJECTED RANGE COLUMN (user, Dec 30 2026): 24-hour band always; 11:00-3:30 remaining band above it, walls stop it
# unless 3+ tailwinds break through; display only
_rrw = {"ticker": "TSLA", "live_spot": 100.0, "atr_5": 4.0, "up_half": 1.0, "dn_half": 1.0,
        "anchor": {"regime": "Same-Day Remaining Range"}, "dmx": {"dmx_score": 60, "adx_expanding": True},
        "vol_pace_30m": 1.5, "gamma": {"zero_gamma_level": 103.0}, "range_high": 101, "range_low": 99}
_real_hw, _real_tw = tar_._headwinds, tar_.tailwinds
tar_._headwinds = lambda st, row, now, side: [(100.6, "supply"), (101.8, "call wall")] if side > 0 else []
tar_.tailwinds = lambda st, row, now, side: ["DMX +60", "volume 1.5x"] if side > 0 else []
_rb2 = tar_.remaining_bound({}, _rrw, at(13, 0), 1)
tar_.tailwinds = lambda st, row, now, side: ["DMX +60", "volume 1.5x", "dealers buying"] if side > 0 else []
_rb3 = tar_.remaining_bound({}, _rrw, at(13, 0), 1)
_rdn = tar_.remaining_bound({}, _rrw, at(13, 0), -1)
_rc_in = tar_.range_cell({}, _rrw, at(13, 0)); _rc_out = tar_.range_cell({}, _rrw, at(15, 45))
tar_._headwinds, tar_.tailwinds = _real_hw, _real_tw
ok("projected range: 2 tailwinds stall at the first wall; 3 break it (capped at the next); no tailwind = statistical; "
   "24-hour band always, remaining band only 11:00-3:30",
   _rb2["price"] == 100.6 and "stalls at supply" in _rb2["note"] and _rb3["price"] == 101.45
   and "breaks supply" in _rb3["note"] and _rdn["price"] == 99.0
   and "remaining to 3:30 PM" in _rc_in and "24-hour band ±3.40" in _rc_in and "$103.40 / $96.60" in _rc_in
   and "remaining" not in _rc_out and "24-hour band" in _rc_out and "0 tailwinds" not in _rc_in
   and "▲" not in _rc_in and "▼" not in _rc_in and "$101.45 / $99.00" in _rc_in, (_rb2, _rb3, _rdn, _rc_in))
ok("screen themes (user: too bright on the extended monitor): Light / Dim / Dark buttons, choice remembered by the browser",
   "data-t='dim'" in _html and "data-t='dark'" in _html and "ta_theme" in _html and "html.t-dark body" in _html
   and "html.t-dim body" in _html, _html[:300])
ok("header strip pinned (sticky) and the page keeps its scroll position through the refresh",
   "class=\"hdr\" id=\"hdr\"" in _html and "position:fixed;top:0" in _html and "page v12-31e" in _html and "ta_scroll" in _html
   and "top:var(--hdr,0px)" in _html)
_th2 = tar_.trackers_html([{"sym": "VIX", "value": 18.0, "prev": 17.5}, {"sym": "NDX", "value": 27783.0, "prev": 27500.0},
                           {"sym": "IEF", "value": 95.0, "prev": 95.5}, {"sym": "VIX", "value": None, "prev": None}])
ok("market trackers: index prior close kept from the previous day; VIX up red, NDX up green, IEF down = yield up",
   _p1 is None and _p2 is None and _p3 == 17.5 and [r["instrument_id"] for r in _rows] == ["a", "b"]
   and "<b>VIX</b>18.00<br><span class='red'>+2.86%" in _th2 and "<b>NDX</b>27,783<br><span class='green'>+1.03%" in _th2
   and "yield ↑" in _th2 and "n/a" in _th2 and tar_.trackers_html(None) == "", _th2)
# ticker dots carry the dollar change; VIX / NDX prior close from FRED (VIXCLS / NASDAQ100)
_sd = {"row": {"live_spot": 403.63, "prior_close": 400.0, "signal_code": "WAIT"}}
_dd = tar_.dots_html(["TSLA", "NVDA"], {"TSLA": _sd}, None, {"NVDA": {"spot": 180.0, "prior_close": 181.5}})
class _HR:
    status_code = 200
    def json(self):
        return {"results": [{"instrument_id": tas.TRACK_INDEXES[0][1], "bars": [
            {"begins_at": "2026-12-07T00:00:00Z", "close_value": "17.0"}, {"begins_at": "2026-12-08T00:00:00Z", "close_value": "17.25"},
            {"begins_at": "2026-12-09T00:00:00Z", "close_value": "18.0"}]},
            {"instrument_id": tas.TRACK_INDEXES[1][1], "bars": [
            {"begins_at": "2026-12-07T00:00:00Z", "close_value": "27500.5"},
            {"begins_at": "2026-12-08T00:00:00Z", "close_value": "27400", "interpolated": True}]}]}
_hp = tas._hist_params({"interval": "day", "start": "{start}", "end": "{end}"}, at(10, 0))
ok("index history request carries a start date (Robinhood: 'start: This field is required')",
   _hp == {"interval": "day", "start": "2026-11-25T00:00:00Z", "end": "2026-12-09T15:00:00Z"}, _hp)
_orig_ht = tas._hist_try
tas._hist_try = lambda path, extra, now=None: _HR()
tas._track_cache["hist"] = {"day": None, "at": 0.0, "vals": {}}
_fp = tas._index_prev_closes(at(10, 0))
tas._hist_try = _orig_ht; tas._track_cache["hist"] = {"day": None, "at": 0.0, "vals": {}}
_ob = os.path.join(tempfile.mkdtemp(), "ic.json")
_o1 = tas._open_ref("VIX", 18.4, at(9, 20), _ob); _o2 = tas._open_ref("VIX", 18.5, at(9, 31), _ob)
_o3 = tas._open_ref("VIX", 19.0, at(10, 5), _ob)
ok("ticker dots show the dollar change; Robinhood index history gives VIX / NDX the previous close (today and "
   "interpolated bars skipped); else the first reading from 9:30 is the reference",
   "TSLA<span class='dchg'>+$3.63</span>" in _dd and "NVDA<span class='dchg'>−$1.50</span>" in _dd
   and _fp == {"VIX": 17.25, "NDX": 27500.5} and _o1 is None and _o2 == 18.5 and _o3 == 18.5, (_dd, _fp, _o1, _o2, _o3))
# dealer pin (from 15:30) and max pain (only within 2% of spot) under the session high / low (user's request)
def _pr(t, k, oi, g):
    return {"type": t, "strike": k, "vol": 10.0, "oi": oi, "mark": 1.0, "delta": 0.5, "iv": 0.4, "gamma": g}
_prow = [_pr("call", 100.0, 100, 0.01), _pr("call", 105.0, 5000, 0.08), _pr("call", 110.0, 3000, 0.02),
         _pr("put", 95.0, 4000, 0.03), _pr("put", 100.0, 2000, 0.05), _pr("put", 90.0, 500, 0.01)]
_psnap = of_.snapshot(_prow, 102.0, at(15, 0))
_mp = of_.max_pain(_psnap)
_brute = min([90.0, 95.0, 100.0, 105.0, 110.0], key=lambda x: sum(r["oi"] * (max(0, x - r["strike"]) if r["type"] == "call" else max(0, r["strike"] - x)) for r in _prow))
_pst = {"flow": {"day": at(9, 30).date(), "open": None, "snaps": [_psnap]}}
_p1, _p2 = tar_.pin_html(_pst, 102.0, at(10, 0)), tar_.pin_html(_pst, 102.0, at(15, 31))
_p3 = tar_.pin_html(_pst, 80.0, at(15, 31))
ok("dealer pin = most gamma x OI strike, shown from 15:30; max pain only within 2% of spot",
   of_.dealer_pin(_psnap) == 105.0 and _mp == _brute == 100.0 and "Dealer pin" not in _p1 and "Max pain <b>$100.00" in _p1
   and "Dealer pin <b>$105.00" in _p2 and "Max pain" not in _p3 and "Dealer pin" in _p3, (_mp, _p1, _p2, _p3))
ok("max pain only 9:30-10:30 and from 15:30 (within 2%); from 15:45 both shown steadily whatever the distance",
   "Max pain" not in tar_.pin_html(_pst, 80.0, at(15, 44)) and "Max pain" in tar_.pin_html(_pst, 80.0, at(15, 45)) and
   "Max pain" in tar_.pin_html(_pst, 102.0, at(10, 15)) and "Max pain" not in tar_.pin_html(_pst, 102.0, at(10, 45))
   and "Max pain" not in tar_.pin_html(_pst, 102.0, at(15, 29)) and "Max pain" in tar_.pin_html(_pst, 102.0, at(15, 31))
   and "Max pain" in tar_.pin_html(_pst, 80.0, at(15, 56)) and "Dealer pin" in tar_.pin_html(_pst, 80.0, at(16, 30))
   and "Max pain" in tar_.pin_html(_pst, 80.0, at(16, 30)))
_fs = tar_._flow_spot({"row": {"live_spot": 375.2, "prior_close": 373.7}})
ok("options flow: spot price (and change) right under the ticker", "<span class='fspot'>$375.20</span>" in _fs
   and "+0.40% · +$1.50" in _fs and tar_._flow_spot({}) == "" and "fspot" in tar_._flow(["X"], {"X": {"row": {"live_spot": 5.0}}}), _fs)
ok("live spot: % and dollar change vs prior close", tar_._chg(375.2, 373.7) == "+0.40% · +$1.50"
   and tar_._chg(370.0, 373.7) == "-0.99% · -$3.70" and tar_._chg(None, 1) == "—", tar_._chg(375.2, 373.7))
ok("prior close: last 5 sessions' % change, newest first, colored",
   _dates == ["16", "15", "14", "13", "12"] and "+2.51%" in _th and "-1.49%" in _th and "Dec 11" not in _th
   and "class='red'>-1.49%" in _th and "loading" in tar_.trailing_html({}) and tar_.trailing_html({"hist_d": _td[:1]}) == "", _th)

# 10 / 50 / 200-day SMAs under the spot price, each with the date it was last breached (intraday touch)
import smas as sm_
from datetime import date as _date
_d0 = _date(2026, 1, 1)
_days = [{"d": _d0 + timedelta(days=i), "close": 100.0 + i * 0.1, "high": 100.0 + i * 0.1 + 0.2,
          "low": 100.0 + i * 0.1 - 0.2} for i in range(300)]          # steady uptrend: SMAs far below price
_days[250].update(low=90.0)                                           # one deep dip touches through the 50 / 200
_v = sm_.view(_days, 130.0, _date(2026, 12, 17), [])
_s10 = sum(x["close"] for x in _days[-10:]) / 10
ok("SMAs: 10/50/200-day averages of completed closes; last breach = last day whose range spans that day's SMA",
   abs(_v[0]["sma"] - _s10) < 1e-9 and _v[0]["side"] == "above"
   and _v[1]["breach_date"] == _days[250]["d"] and _v[2]["breach_date"] == _days[250]["d"]
   and abs(_v[2]["breach_price"] - sum(x["close"] for x in _days[50:250]) / 200) < 1e-9, _v)
_v2 = sm_.view(_days, _s10, _date(2026, 12, 17), [])
_short = sm_.view(_days[:30], 100.0, _date(2026, 12, 17), [])
ok("SMAs: today counts when today's range touches the SMA; too little history -> n/a",
   _v2[0]["breach_date"] == _date(2026, 12, 17) and _short[1].get("missing") == 30 and _short[2].get("missing") == 30
   and sm_.parse_daily([{"begins_at": "2026-12-17T00:00:00Z", "high_price": "1", "low_price": "1", "close_price": "1"},
                        {"begins_at": "2026-12-16T00:00:00Z", "high_price": "2", "low_price": "1", "close_price": "1.5"}],
                       _date(2026, 12, 17)) == [{"d": _date(2026, 12, 16), "high": 2.0, "low": 1.0, "close": 1.5}])
ok("report: live session VWAP line under the spot, SMA 10d / 50d / 200d each in its own cell with the breach under it (prior close)",
   "VWAP (session, live) <b>$" in nw and "<table class='smat'><tr><td>SMA 10d <b>$" in nw and "<small>breached " in nw
   and "SMA 200d <b>n/a</b>" in nw and "Session VWAP (accumulated from 9:30, live)" in nw,
   re.sub(r"<[^>]+>", " | ", nw[nw.find("VWAP (session"):])[:400])

# trading engine never starts before 9:25 AM ET; report window from 8:30 (user's request)
_sw, _sl, _sc = run_session(up, at(9, 0))
_wl = [l for l in _sl if " WAITING " in l]
ok("engine: started at 9:00 -> waits until 9:25 before logging in / trading; report window opens at 8:30",
   _wl and "trading engine starts at 09:25" in _wl[0] and tas.ENGINE_START == tas.dtime(9, 25)
   and tas.REPORT_START == tas.dtime(8, 30) and not any(l[:5] < "09:25" and " ENTRY" in l for l in _sl), _wl[:1])
_tmp = tempfile.mkdtemp()
_rp = os.path.join(_tmp, "report.html")
_bl = tar_.page_banner("live stock session", ["TSLA"]); _bp = tar_.page_banner("paper session", ["TSLA"])
_br = tar_.page_banner("report only (no trading)", ["TSLA"])
ok("report file: a paper / live session NEVER writes report.html (always logs/session_report.html); the header says "
   "LIVE SESSION PAGE in red / PAPER SESSION PAGE / REPORT ONLY (user, Dec 30 2026)",
   tas.session_report_target(_rp).endswith("session_report.html")
   and (open(_rp, "w").write("x") or True) and tas.session_report_target(_rp).endswith("session_report.html")
   and "pgb pgb-live" in _bl and "LIVE SESSION PAGE" in _bl and "NOT the report window" in _bl
   and "pgb pgb-paper" in _bp and "pgb pgb-report" in _br and "REPORT ONLY" in _br and "LIVE" not in _br
   and ".pgb-live{background:#c62828}" in tar_.CSS)

def broken(rh):
    rh.stocks.get_news = lambda sym: (_ for _ in ()).throw(RuntimeError("404"))
    rh.stocks.get_earnings = lambda sym: (_ for _ in ()).throw(RuntimeError("404"))
bp, bl, bc, _ = run_report_sim(up, at(15, 50), patch=broken, days=1)
ok("report: a news/earnings failure shows 'unavailable' and the report keeps updating",
   len(bp) >= 3 and "news unavailable" in bp[-1][1] and "earnings unavailable" in bp[-1][1] and bc == [])
import take_action_report as tar
# ---- FRED macro calendar (user's own key; information only)
D = lambda d: f"2026-12-{d:02d}"
fred = {"release_dates": [
    {"release_name": "Consumer Price Index", "date": D(9)},
    {"release_name": "Unemployment Insurance Weekly Claims Report", "date": D(9)},
    {"release_name": "Some Regional Survey", "date": D(9)},
    {"release_name": "Consumer Price Index", "date": D(9)},           # duplicate listing
    {"release_name": "FOMC Press Release", "date": D(10)},
    {"release_name": "Employment Situation", "date": D(8)},           # in the past
    {"release_name": "Job Openings and Labor Turnover Survey", "date": D(11)}]}
seen_params = {}
def fake_get(url, params):
    seen_params.update(params); return fred
mac = tas.fetch_macro(at(9, 0).date(), "SECRETKEY123", get=fake_get)
ok("macro: FRED major releases only, today onward, de-duplicated, sorted, with usual release times",
   [(e["date"].day, e["label"], e["time"]) for e in mac] == [(9, "CPI inflation", "8:30 AM"), (9, "Jobless claims", "8:30 AM"),
   (10, "FOMC rate decision", "2:00 PM"), (11, "JOLTS job openings", "10:00 AM")]
   and seen_params.get("realtime_start") == "2026-12-09" and seen_params.get("realtime_end") == "2026-12-16", mac)
def leaky(url, params):
    raise ConnectionError(f"HTTPSConnectionPool: {url}?api_key={params['api_key']} timed out")
try:
    tas.fetch_macro(at(9, 0).date(), "SECRETKEY123", get=leaky); err = ""
except Exception as e:
    err = str(e)
ok("macro: a failure never echoes the FRED key", err and "SECRETKEY123" not in err and "api_key" not in err, err)
mh = tar.macro_html({"events": mac}, at(9, 0))
ok("macro: driver column shows today's releases and the next one",
   "MACRO TODAY</b>: CPI inflation 8:30 AM · Jobless claims 8:30 AM" in mh
   and "Coming up: FOMC rate decision Thu Dec 10 2:00 PM · JOLTS job openings Fri Dec 11 10:00 AM" in mh, mh)
mh2 = tar.macro_html({"events": mac[2:]}, at(9, 0))
ok("macro: a quiet day says so and still shows the next release",
   "no major US releases" in mh2 and "Coming up: FOMC rate decision" in mh2, mh2)
# macro check (user: verify before publishing): FOMC from the Fed schedule, others need a 2nd calendar on the same day
_fed = ('<h4>2026 FOMC Meetings</h4><div class="fomc-meeting__month col-xs-5"><strong>December</strong></div>'
        '<div class="fomc-meeting__date col-xs-4">8-9</div><h4>2027 FOMC Meetings</h4>'
        '<div class="fomc-meeting__month"><strong>Apr/May</strong></div><div class="fomc-meeting__date">30-1</div>')
_cal = [{"title": "Unemployment Claims", "country": "USD", "date": "2026-12-23T08:30:00-05:00"},
        {"title": "Final GDP q/q", "country": "USD", "date": "2026-12-23T08:30:00-05:00"},
        {"title": "Core PCE Price Index m/m", "country": "USD", "date": "2026-12-23T10:00:00-05:00"},
        {"title": "GDP m/m", "country": "CAD", "date": "2026-12-22T08:30:00-05:00"}]
def _gt(url):
    if "federalreserve" in url:
        return _fed
    if "thisweek" in url:
        return json.dumps(_cal)
    raise RuntimeError("HTTP 404")
from datetime import date as _date
_fr = [{"date": _date(2026, 12, 21), "label": "Jobless claims", "time": "8:30 AM"},
       {"date": _date(2026, 12, 21), "label": "FOMC rate decision", "time": "2:00 PM"},
       {"date": _date(2026, 12, 23), "label": "GDP", "time": "8:30 AM"},
       {"date": _date(2026, 12, 23), "label": "PCE inflation", "time": "8:30 AM"},
       {"date": _date(2026, 12, 23), "label": "Housing starts", "time": "8:30 AM"},
       {"date": _date(2026, 12, 24), "label": "Jobless claims", "time": "8:30 AM"}]
_v = tas.verify_macro(_fr, _date(2026, 12, 21), _gt)
def _offline(url):
    raise RuntimeError("offline")
_vo = tas.verify_macro(_fr, _date(2026, 12, 21), _offline)
_mv = tar.macro_html(_vo, datetime(2026, 12, 21, 9, 0))
_cm = tas.catalyst_mult({"info": {"macro": _vo}}, datetime(2026, 12, 21, 8, 0, tzinfo=tas.ex.EST))
ok("macro check: only releases a 2nd calendar confirms on the same day are shown (its time used); no FOMC this week; "
   "2nd calendar unreachable -> marked unverified and not used for the range catalyst; Fed page parsed",
   [(e["label"], e["date"].day, e["time"]) for e in _v["events"]] == [("GDP", 23, "8:30 AM"), ("PCE inflation", 23, "10:00 AM")]
   and _v["checked"] and not _vo["checked"] and "Jobless claims 8:30 AM (unverified)" in _mv and "FOMC rate" not in _mv
   and _cm == (1.0, "") and tas.parse_fomc_page(_fed) == {_date(2026, 12, 9), _date(2027, 5, 1)}
   and tas.fomc_events(_date(2026, 12, 3), _gt)[0][0]["date"] == _date(2026, 12, 9)
   and tas.fomc_events(_date(2026, 12, 21), _gt)[0] == [], (_v, _mv, _cm))
calls_m, said_m, sts = [], [], {"AAA": tas.new_state(), "BBB": tas.new_state()}
orig_fetch = tas.fetch_macro
def flaky(today, key, get=None):
    calls_m.append(key)
    if len(calls_m) == 1:
        raise RuntimeError("FRED HTTP 500")
    return mac
tas.fetch_macro = flaky
_orig_gt = tas._http_get_text
def _no_net(url):
    raise RuntimeError("offline")
tas._http_get_text = _no_net
os.environ["FRED_API_KEY"] = "SECRETKEY123"
ia = {}
st_say = lambda *a: said_m.append(" ".join(map(str, a)))
for m in (0, 5, 15, 30):
    tas.refresh_info(["AAA", "BBB"], sts, at(9, 15 + m), ia, st_say)
os.environ.pop("FRED_API_KEY"); tas.fetch_macro = orig_fetch; tas._http_get_text = _orig_gt
ok("macro: fetched once for all tickers, retried after 15 min on failure, then once a day",
   len(calls_m) == 2 and sts["AAA"]["info"]["macro"] is sts["BBB"]["info"]["macro"]
   and sorted((e["label"], e["verified"]) for e in sts["AAA"]["info"]["macro"].get("events"))
       == sorted([("FOMC rate decision", True)] + [(e["label"], False) for e in mac if e["label"] != "FOMC rate decision"]) and not any("SECRETKEY123" in l for l in said_m), (calls_m, said_m))
av = lambda st, **r: tar.action_view(st, dict({"signal_code": "WAIT", "live_spot": 668.0, "vwap": 667.0, "call_trigger": 680.0,
    "put_trigger": 664.0, "call_tp": 690.0, "put_tp": 650.0,
    "action_md": "⏸️ **Wait** *(Delayed: Put | Trapped between Put < $664.00 and Call > $680.00)*"}, **r), at(12, 10))[0]
lk = {"side": "put", "price": 664.64, "climax": 657.64, "candle": at(12, 5), "status": "ACTIVE", "status_at": at(12, 5),
      "note": "", "spot": 669.25, "best": 669.25}
v_lock = av({"tracked": [dict(lk)]})
ok("action column: a locked trigger shows its Parabolic Climax instead of Wait",
   "Put trigger locked &lt; $664.64" in v_lock and "Parabolic Climax <b>$657.64</b> (tracking)" in v_lock and "Wait" not in v_lock, v_lock)
v_buy = av({"tracked": [dict(lk, status="CROSSED")]}, signal_code="BUY_PUT", live_spot=663.9)
ok("action column: Buy Put shows the locked trigger and the climax stated at lock (not the live projection)",
   "Buy Put &lt; $664.64" in v_buy and "$657.64" in v_buy and "stated at lock, 12:05 candle" in v_buy and "$650.00" not in v_buy, v_buy)
v_inv = av({"tracked": [dict(lk, side="call", price=681.0, climax=692.0, status="INVALIDATED", status_at=at(12, 20))]})
ok("action column: invalidated lock -> 'Reversal Detected (Call → Put)' + Wait, no climax until the put side locks",
   "Reversal Detected (Call → Put)" in v_inv and "Wait" in v_inv and "$692.00" not in v_inv and "<b>$" not in v_inv, v_inv)
v_rev = av({"tracked": []}, signal_code="REVERSAL_CALL",
           action_md="🔄 **Reversal Detected (Put -> Call)**<br>↳ *Exhaustion Spot: **$650.00** | Tends Toward: **Call***")
ok("action column: engine reversal is stated explicitly without a Parabolic Climax",
   "Reversal Detected (Put → Call)" in v_rev and "$690.00" not in v_rev and "Climax <b>" not in v_rev, v_rev)
v_wait = av({"tracked": [dict(lk, status="CLEARED", status_at=None)]})
ok("action column: Wait only when no trigger is locked", "Wait" in v_wait and "trigger locked &" not in v_wait
   and "leaning Call" in v_wait, v_wait)
v_old = av({"tracked": [dict(lk, side="call", price=681.0, climax=692.0, status="INVALIDATED", status_at=at(12, 0))]})
ok("action column (valid or nothing): an ended lock is not shown; a reversal older than one candle is plain Wait",
   "Last lock" not in v_wait and "$664.64" not in v_wait and "Reversal" not in v_old and "Wait" in v_old
   and "$681.00" not in v_old, (v_wait, v_old))
ok("action column: Wait is short - no projected trigger / climax lines (they are in the Trigger column; user's request)",
   "Projected" not in v_wait and "$680.00" not in v_wait and "$690.00" not in v_wait
   and tar._short_why("needs DMX ±60 (now +33), ADX 30 (now 26.7)") == "DMX +33/60 · ADX 26.7/30", v_wait)
pg = tar.render_html(["<B>"], {"<B>": {"row": None}}, at(12, 0), pre={"<B>": {"spot": 1.0, "prior_close": 2.0}})
ok("report: Put/Call ratio shown under the DMX state with its change from the open",
   "Put/Call" in nw and "class='pcr'" in nw and ("open " in nw or "late start" in nw), nw[nw.find("Put/Call"):][:300])
ok("report: section 4 options flow filled from the chain snapshots",
   "4. Options Flow" in nw and "put wall $" in nw and "last 16 min" in nw and "Net delta traded" in nw, re.sub(r"<[^>]+>", " ", nw[nw.find("4. Options Flow"):])[:900])
ok("report: walls and Directional Skew share one column (skew under the walls); section 1 has 11 columns (Algorithmic Action hidden)",
   "Supply / Demand Walls (rejected 2+), Gamma Squeeze / Chop &amp; Directional Skew (since open)" in nw
   and "class='gmap'" in nw
   and re.search(r"<td class='zones'>(?:(?!</td>).)*<div class='skewc'>", nw, re.S) is not None
   and nw.split("<h2>2.")[0].count("<th>") == 11 and "Management Action (what to do now" in nw and "class='mgmt'" in nw and "class='vdot " in nw, re.sub(r"<[^>]+>", " ", nw[nw.find("skewc"):])[:200])
ok("report: supply / demand walls column filled in a session from the hourly history",
   "Supply / Demand Walls (rejected 2+)" in nw and "rejected <b>" in nw and ("▲ Supply $" in nw or "▼ Demand $" in nw),
   re.sub(r"<[^>]+>", " ", nw[nw.find("class='zones'"):])[:300])
ok("report: Algorithmic Action column hidden (user, Dec 29 2026); Time to Execute column in its place at the end",
   "Algorithmic Action &amp; Gamma Regime" not in nw.split("<h2>2.")[0] and "class='r3'" not in nw.split("<h2>2.")[0]
   and "Time to Execute (activated · window · hold)" in nw and "class='exe'" in nw and "Abandon: At" not in nw.split("<h2>2.")[0])
_xs = tas.new_state()
_xs["tracked"] = [{"side": "call", "price": 101.0, "climax": 103.0, "at": at(10, 42, 10), "candle": at(10, 40),
                   "valid_at": at(10, 45), "status": "ACTIVE", "status_at": at(10, 42), "note": "", "best": 100.0}]
_x1 = tar.execution_html(_xs, at(10, 51))
_xh1 = tar.exec_hold_html(_xs, at(10, 51))
tar._PAGE_NOW["now"] = at(10, 51)
_xm1 = tar.management_html(_xs, {"signal_code": "WAIT", "live_spot": 100.0, "vwap": 99.0}, {})
tar._PAGE_NOW["now"] = None
_xs["tracked"][0]["status"] = "EXPIRED"
_x2 = tar.execution_html(_xs, at(10, 51))
_xs["r3lock"] = {"side": "put", "trigger": 99.0, "tp": 97.0, "at": at(12, 20), "status": "ACTIVE"}
_xs["regime3"] = {"state": "ACTIVE PUT EXECUTION"}
_x3 = tar.execution_html(_xs, at(12, 30))
_xh3 = tar.exec_hold_html(_xs, at(12, 30))
_xs["regime3"] = {"state": "Put Watch"}
_x4 = tar.execution_html(_xs, at(12, 31))
ok("Time to Execute: activated time, window extended while the setup is intact (one candle from the last confirmation), "
   "time left, buys paused note, hold from the last confirmation; gone when the factors melt",
   "activated <b>10:42</b>" in _x1 and "Execute until <b>10:55</b> (4:00 left)" in _x1 and "extended 10:50" in _x1
   and "Hold:" not in _x1 and "opt buys paused" in _x3 and "3-Regime PUT" in _x3 and "no active trigger" in _x2
   and "no active trigger" in _x4 and "Hold: opt 15m → 11:05 (14:00 left) · stk 6m → 10:56" in _xh1
   and "opt TP+2m" in _xh3 and "Hold:" in _xm1 and "extends while" not in _xh1,
   (_x1, _x3))
ok("report: values are HTML-escaped", "&lt;B&gt;" in pg and "<B>" not in pg.split("<body>")[1])
ok("report: table headers freeze while scrolling (sticky, per table)", "position:sticky;top:var(--hdr,0px)" in pg and pg.count("<table>") >= 2)

TOTAL = 185
print(f"\n{TOTAL - len(FAILS)}/{TOTAL} passed")
sys.exit(1 if FAILS else 0)
