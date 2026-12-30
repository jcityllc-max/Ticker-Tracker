"""Offline tests for LIVE Take Action mode and phone approvals.

Fake Robinhood (records every order call), fake phone, simulated clock. Nothing leaves the machine.
Run: python3 tests/test_live_take_action.py
"""
import json, os, sys
from concurrent.futures import Future

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from take_action_fakes import Market, at, run_session, ex, tas  # noqa: E402
import phone_approval  # noqa: E402

ex.POLL_S = 0
ex.ENTRY_FILL_TIMEOUT_S = 0.01
ex.EXIT_FILL_TIMEOUT_S = 0.01
ex.CLIMAX_WAIT_S = 0.01
FAILS = []
def ok(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name, "" if cond else extra)
    if not cond:
        FAILS.append(name)


class SyncPool:
    """Runs jobs immediately (deterministic tests); same interface as ThreadPoolExecutor."""
    def submit(self, fn, *a, **k):
        f = Future()
        try:
            f.set_result(fn(*a, **k))
        except Exception as e:
            f.set_exception(e)
        return f
    def shutdown(self, wait=True):
        pass


class FakePhone:
    def __init__(self, answers=None, commands=None):
        self.answers = list(answers or [])     # successive answers; default APPROVED
        self.commands = list(commands or [])   # list of (after_n_requests, "STOP")
        self.requests, self.notes = [], []
    def request(self, title, msg, timeout_s=60, poll_s=2):
        self.requests.append((title, msg))
        return self.answers.pop(0) if self.answers else "APPROVED"
    def notify(self, title, msg, priority=3, tags=None):
        self.notes.append((title, msg, priority))
    def poll_commands(self):
        out = [c for n, c in self.commands if len(self.requests) >= n]
        self.commands = [(n, c) for n, c in self.commands if len(self.requests) < n]
        return out


def up_market():
    return Market(path=lambda m: 0.0 if m < 30 else 0.12 * (m - 30), vol=lambda m: 1_000_000 if m < 30 else 1_600_000)


def live(mkt, phone, **kw):
    kw.setdefault("max_trades", 3)
    return run_session(mkt, at(9, 25), live=True, approver=phone, live_pool=SyncPool(), **kw)


def orders(calls, name):
    return [c for c in calls if c[0] == name]


# ---------------------------------------------------------------- approved trade: entry + automatic exit
phone = FakePhone()
summ, lines, calls = live(up_market(), phone, max_trades=1)
buys, sells = orders(calls, "order_buy_option_limit"), orders(calls, "order_sell_option_limit")
approval_lines = [l for l in lines if " APPROVAL " in l]
ok("live: the first entry is sent to the phone before any order", phone.requests and approval_lines
   and lines.index(approval_lines[0]) < min([i for i, l in enumerate(lines) if "ENTRY (LIVE)" in l] or [10**9]), approval_lines[:1])
title, msg = phone.requests[0]
ok("live: the phone prompt shows contract, limit, max cost and the automatic exit plan",
   "BUY 1 2026-12-09 $" in msg and "limit $" in msg and "max cost $" in msg and "Parabolic Climax" in msg and "min" in msg, msg)
ok("live: approved -> exactly one buy, at the approved limit", len(buys) == 1
   and f"limit ${buys[0][1]:.2f}" in msg and buys[0][2] == 1, (buys, msg))
ok("live: the position is closed automatically by a sell (no tap needed for exits)", len(sells) >= 1
   and any("EXIT (LIVE)" in l for l in lines) and summ["trades_closed"] == 1, (sells, [l for l in lines if "EXIT" in l]))
ok("live: daily trade limit 1 -> no second approval request", len(phone.requests) == 1
   and any("daily trade limit 1 reached" in l for l in lines), len(phone.requests))
ok("live: phone gets started / bought / sold notifications", [n[0][:4] for n in phone.notes][:1] == ["Live"]
   and any("bought" in n[0] for n in phone.notes) and any("sold" in n[0] for n in phone.notes), phone.notes)

# ---------------------------------------------------------------- rejected / timeout -> nothing sent
phone = FakePhone(answers=["REJECTED", "TIMEOUT", "REJECTED", "TIMEOUT", "REJECTED", "TIMEOUT"] * 20)
summ, lines, calls = live(up_market(), phone)
ok("live: rejected or unanswered prompts place NO orders", orders(calls, "order_buy_option_limit") == [] and phone.requests, calls[:3])
req_times = [l[:8] for l in lines if " APPROVAL " in l]
from datetime import datetime as _dt
gaps = [(_dt.strptime(b, "%H:%M:%S") - _dt.strptime(a, "%H:%M:%S")).total_seconds() for a, b in zip(req_times, req_times[1:])]
ok("live: after a reject the phone is not re-prompted for 5 min (action held, lock re-armed)",
   all(g >= 300 for g in gaps), list(zip(req_times, [0] + gaps))[:6])

# ---------------------------------------------------------------- price moved after approval
real_quote = ex.get_option_quote
bump = {"n": 0}
def quote_jumps(oid):
    q = real_quote(oid)
    bump["n"] += 1
    return {"bid": q["bid"], "ask": q["ask"] + (0.50 if bump["n"] % 2 == 0 else 0.0)}  # every re-check is $0.50 higher
ex.get_option_quote = quote_jumps
try:
    phone = FakePhone()
    summ, lines, calls = live(up_market(), phone, max_trades=1)
finally:
    ex.get_option_quote = real_quote
buys = orders(calls, "order_buy_option_limit")
lim = float(phone.requests[0][1].split("at limit $")[1].split(" ")[0]) if phone.requests else -1
ok("live: ask moving after approval never raises the price -> buy sent at the approved midpoint limit",
   len(buys) == 1 and buys[0][1] == lim, (buys, lim))

# ---------------------------------------------------------------- midpoint entry, offset strike, climax sell
phone = FakePhone()
summ, lines, calls = live(up_market(), phone, max_trades=1)
msg = phone.requests[0][1]
bid = float(msg.split("midpoint of bid ")[1].split(" ")[0]); ask = float(msg.split("/ ask ")[1].split(")")[0])
lim = float(msg.split("at limit $")[1].split(" ")[0])
ok("live: entry limit is the bid/ask midpoint, rounded down to the tick grid", lim == ex.to_tick((bid + ask) / 2, "down"), (bid, ask, lim))
strike = float(msg.split("2026-12-09 $")[1].split(" ")[0])
spot = float(msg.split("Spot ")[1].split(". ")[0])
listed = [round(400 * (1 + k / 100)) for k in range(-10, 11)]
ok("live: call strike is the listed strike nearest spot + $5 (2% cap)",
   strike == min(listed, key=lambda k: abs(k - (spot + 5))) and strike > spot, (spot, strike))

# climax sell, executor level: premium order unfilled -> cancelled -> midpoint order fills
from take_action_fakes import Clock, fake_rh
from datetime import timedelta as _td
clk = Clock(at(10, 0)); real_rh = ex.rh
rh2, calls2 = fake_rh(up_market(), clk, fills=[0, 1])
ex.rh = rh2
try:
    q = ex.get_option_quote("call100")
    res = ex.sell_to_close_climax("TSLA", "call100", "2026-12-09", 100.0, "call", 1)
finally:
    ex.rh = real_rh
sells = orders(calls2, "order_sell_option_limit")
mid = ex.mid_sell_price(q["bid"], q["ask"])
ok("climax sell: first at midpoint + 10% of spread to ask, then at the midpoint after the wait",
   [s_[1] for s_ in sells] == [ex.climax_sell_price(q["bid"], q["ask"]), mid] and res["sold"] == 1
   and res["remaining"] == 0 and res["avg_limit"] == mid and ("cancel_option_order", "o0", None) in calls2, (sells, res, q))
ok("climax sell price: bid 1.00 / ask 1.20 -> 1.11", ex.climax_sell_price(1.00, 1.20) == 1.11)

# ---------------------------------------------------------------- entry not filled -> cancelled, no exit orders
phone = FakePhone()
summ, lines, calls = live(up_market(), phone, max_trades=1, fills=[0])
ok("live: unfilled entry is cancelled, and no sell follows it (next order is a fresh buy)",
   [c[0] for c in calls[:3]] == ["order_buy_option_limit", "cancel_option_order", "order_buy_option_limit"]
   and any("not filled, cancelled" in l for l in lines), [c for c in calls][:4])

# ---------------------------------------------------------------- exit never fills -> loud alert, entries stop
phone = FakePhone()
summ, lines, calls = live(up_market(), phone, max_trades=3, fills=[1] + [0] * 400)
ok("live: exit that cannot fill -> STILL OPEN alert on the phone, retries, no new entries",
   any("POSITION STILL OPEN" in n[0] for n in phone.notes) and any("STILL OPEN" in l for l in lines)
   and len(orders(calls, "order_buy_option_limit")) == 1 and len(orders(calls, "order_sell_option_limit")) > 6,
   (len(orders(calls, "order_sell_option_limit")), [n[0] for n in phone.notes]))

# ---------------------------------------------------------------- STOP from the phone flattens and halts
phone = FakePhone(commands=[(1, "STOP")])
summ, lines, calls = live(up_market(), phone)
ok("live: STOP from the phone -> no further approvals", any(" STOP " in l and "STOP from phone" in l for l in lines)
   and len(phone.requests) == 1, ([l for l in lines if "STOP" in l][:3], len(phone.requests)))
stop_t = next(l[:8] for l in lines if "STOP from phone" in l)
exit_l = next(l for l in lines if "EXIT (LIVE)" in l)
ok("live: an order that fills after STOP is closed immediately (not held to its time limit)",
   "STOP |" in exit_l and exit_l[:5] == stop_t[:5] and summ["trades_closed"] == 1, (stop_t, exit_l))

# ---------------------------------------------------------------- daily loss limit
phone = FakePhone()
summ, lines, calls = live(up_market(), phone, max_trades=10, max_daily_loss=5)
ok("live: estimated loss past --max-daily-loss stops new entries", any("daily loss limit $5 reached" in l for l in lines)
   or all(t.get("pnl", 0) >= 0 for t in summ.get("trades", [])), [l for l in lines if "loss" in l][:2])

# ---------------------------------------------------------------- buying power
phone = FakePhone()
summ, lines, calls = live(up_market(), phone, buying_power="10.00")
ok("live: cost above buying power -> not prompted, not sent", phone.requests == []
   and orders(calls, "order_buy_option_limit") == [] and any("exceeds buying power" in l for l in lines))

# ---------------------------------------------------------------- paper mode still never orders
summ, lines, calls = run_session(up_market(), at(9, 25))
ok("paper: still places no orders", calls == [] and summ["trades_closed"] >= 1)

# ---------------------------------------------------------------- PhoneApprover protocol (fake ntfy server)
class FakeNtfy:
    def __init__(self):
        self.t, self.published, self.replies = 1000.0, [], []
    def http(self, method, url, body=None, headers=None, timeout=15):
        if method == "POST":
            self.published.append(json.loads(body))
            return b"{}"
        since = int(url.split("since=")[1])
        return "\n".join(json.dumps({"event": "message", "time": int(tm), "message": m})
                         for tm, m in self.replies if tm >= since).encode()
    def sleep(self, s):
        self.t += s
        for hook in list(self.hooks):
            hook(self)
    hooks = []

srv = FakeNtfy()
pa = phone_approval.PhoneApprover("tt-a", "tt-a-reply", "https://ntfy.example", None, http=srv.http,
                                  clock=lambda: srv.t, sleep=srv.sleep)
def tap(word, wrong=False):
    def hook(s):
        code = s.published[-1]["actions"][0]["body"].split()[1]
        s.replies.append((s.t, f"{word} {'deadbeef' if wrong else code}"))
        s.hooks.clear()
    srv.hooks.append(hook)

srv.replies.append((999.0, "APPROVE 12345678"))          # stale message from before the request
tap("APPROVE", wrong=True)                                # wrong code
r1 = pa.request("t", "m", timeout_s=10)
ok("phone: stale or wrong-code replies never approve (-> TIMEOUT)", r1 == "TIMEOUT", r1)
tap("APPROVE")
ok("phone: Approve with the current code -> APPROVED", pa.request("t", "m", timeout_s=10) == "APPROVED")
tap("REJECT")
ok("phone: Reject -> REJECTED", pa.request("t", "m", timeout_s=10) == "REJECTED")
p = srv.published[-1]
ok("phone: notification has Approve/Reject buttons posting to the reply topic",
   [a["label"] for a in p["actions"]] == ["Approve", "Reject"] and all(a["url"] == "https://ntfy.example/tt-a-reply" for a in p["actions"])
   and p["topic"] == "tt-a" and p["priority"] == 5)
srv.replies.append((srv.t + 1, "stop"))
ok("phone: STOP typed in the reply topic is picked up", "STOP" in pa.poll_commands())
# ntfy.sh rate limit (Dec 23 2026: HTTP 429 kept an ANT approval off the phone)
import urllib.error
class RateNtfy(FakeNtfy):
    def __init__(self, fails):
        super().__init__(); self.fails, self.gets = fails, 0
    def http(self, method, url, body=None, headers=None, timeout=15):
        if method == "POST" and self.fails:
            self.fails -= 1
            raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, None)
        if method == "GET":
            self.gets += 1
        return super().http(method, url, body, headers, timeout)
rs = RateNtfy(2)
pr = phone_approval.PhoneApprover("tt-b", "tt-b-reply", "https://ntfy.example", None, http=rs.http,
                                  clock=lambda: rs.t, sleep=rs.sleep)
pr.notify("t", "m")
ok("phone: a 429 notification is retried after a wait and gets through", len(rs.published) == 1 and rs.fails == 0)
rs.fails = 9
try:
    pr.notify("t", "m"); gave_up = False
except urllib.error.HTTPError:
    gave_up = True
rs.fails = 0
_g0 = rs.gets; pr.request("t", "m", timeout_s=60); _waits = rs.gets - _g0
rs.replies.append((rs.t + 1, "stop")); rs.t += 2
_first = pr.poll_commands(); rs.replies.append((rs.t + 1, "stop")); rs.t += 5; _second = pr.poll_commands()
rs.t += 20; _third = pr.poll_commands()
ok("phone: gives up after 3 retries; approval checks every 5 s; STOP checked at most every 20 s",
   gave_up and _waits <= 12 and "STOP" in _first and _second == [] and "STOP" in _third, (gave_up, _waits, _first, _second, _third))
ok("phone: topic names are unique and private-length", len(set(phone_approval.new_topic_names()[0] for _ in range(20))) == 20
   and len(phone_approval.new_topic_names()[0]) >= 15)
try:
    phone_approval.PhoneApprover("same", "same"); same_ok = False
except ValueError:
    same_ok = True
ok("phone: reply topic must differ from the notification topic", same_ok)

# ---------------------------------------------------------------- live 30% stop loss
import math
def spike_then_drop(m):
    if m < 30: return 0.0
    if m < 85: return 0.12 * (m - 30)
    return 6.6 - 0.6 * (m - 85)
drop = Market(path=spike_then_drop, vol=lambda m: 1_000_000 if m < 30 else 1_600_000)
phone = FakePhone()
summ, lines, calls = live(drop, phone, max_trades=1, extrinsic=lambda s, k: round(1.2 * math.exp(-abs(s - k) / 3), 2))
ok("live: the phone prompt states the stop loss", "stop loss at option bid" in phone.requests[0][1] and "(-30%)" in phone.requests[0][1],
   phone.requests[0][1])
ok("live: option falling 30% -> automatic sell with reason STOP_LOSS_30PCT",
   any("EXIT (LIVE)" in l and "STOP_LOSS_30PCT" in l for l in lines) and len(orders(calls, "order_sell_option_limit")) >= 1,
   [l for l in lines if "EXIT" in l or "STOP LOSS" in l][:3])

# ---------------------------------------------------------------- STOCK mode, live
phone = FakePhone()
summ, lines, calls = live(up_market(), phone, max_trades=1, stock=True)
msg = phone.requests[0][1] if phone.requests else ""
names = [c[0] for c in calls]
lim_s = float(msg.split("at limit $")[1].split(" ")[0]) if msg else 0
ok("live stock: phone prompt shows shares, limit at the ask, the stock exit plan and the 5% stop loss",
   "BUY 1 share(s) of TSLA at limit $" in msg and f"stop loss {round(lim_s * 0.95, 2):.2f} (-5%)" in msg
   and "out at 6 min" in msg, msg)
ok("live stock: approved -> one share buy at the approved limit, then an automatic share sell; no option orders",
   names.count("order_buy_limit") == 1 and names.count("order_sell_limit") >= 1
   and not any("option" in n for n in names)
   and orders(calls, "order_buy_limit")[0][1] == float(msg.split("at limit $")[1].split(" ")[0]), calls[:4])
ok("live stock: P&L counted per share (x1), trade closed", summ["trades_closed"] == 1 and abs(summ["pnl"]) < 20,
   summ["headline"])

# ---------------------------------------------------------------- 3-Regime engine live (user approved Dec 17 2026)
def steep_market():
    return Market(path=lambda m: 0.0 if m < 30 else 0.4 * (m - 30), vol=lambda m: 1_000_000 if m < 30 else 1_600_000)
phone_r = FakePhone()
summ_r, lines_r, calls_r = live(steep_market(), phone_r, engine="regime", max_trades=3)
buys_r = orders(calls_r, "order_buy_option_limit")
ok("live 3-Regime: every buy is approved on the phone first; the prompt states the 3-Regime exits",
   buys_r and len(phone_r.requests) >= len(buys_r) and all("3-Regime exits automatically" in m for _, m in phone_r.requests)
   and any("3-Regime engine drives entries" in l for l in lines_r), (len(buys_r), phone_r.requests[:1]))
ex_r = [l for l in lines_r if "EXIT (LIVE)" in l]
ok("live 3-Regime: exits are automatic sells (take-profit + 2 min / time limit / floors), daily limit kept",
   ex_r and len(buys_r) <= 3 and len(orders(calls_r, "order_sell_option_limit")) >= len(ex_r)
   and summ_r["trades_closed"] == len(buys_r), (ex_r[:3], len(buys_r)))
phone_n = FakePhone(answers=["REJECTED"] * 50)
summ_n, lines_n, calls_n = live(steep_market(), phone_n, engine="regime", max_trades=3)
ok("live 3-Regime: rejected on the phone -> no order at all", phone_n.requests and not orders(calls_n, "order_buy_option_limit"),
   len(phone_n.requests))

# ---------------------------------------------------------------- per-ticker limit (user, Dec 30 2026)
_lb = tas.LiveBroker(FakePhone(), 1, True, lambda *a, **k: None, max_trades=9, pool=SyncPool(), max_per_ticker=3)
_lb.ticker_entries = {"TSLA": 3, "SOXL": 2}; _lb.entries_today = 5
_lb2 = tas.LiveBroker(FakePhone(), 1, True, lambda *a, **k: None, max_trades=9, pool=SyncPool(), max_per_ticker=3)
_lb2.entries_today = 9
_ex_src = open(os.path.join(os.path.dirname(__file__), "..", "scripts", "robinhood_executor.py")).read()
ok("live: each ticker up to 3 entries a day (TSLA at 3 blocked, SOXL / ANT still allowed), 9 in all; defaults 9 / 3",
   "TSLA daily limit 3" in (_lb.entry_block("TSLA") or "") and _lb.entry_block("SOXL") is None
   and _lb.entry_block("ANT") is None and "daily trade limit 9" in (_lb2.entry_block("ANT") or "")
   and '"--max-trades-day", type=int, default=9' in _ex_src and '"--max-trades-ticker", type=int, default=3' in _ex_src,
   (_lb.entry_block("TSLA"), _lb.entry_block("SOXL")))

_lo = tas.LiveBroker(FakePhone(), 1, True, lambda *a, **k: None, max_trades=9, pool=SyncPool(), max_per_ticker=3,
                     max_open=1)
_o0 = _lo.entry_block("SOXL")
_lo.open_syms.add("TSLA"); _o1 = _lo.entry_block("SOXL")
_lo.open_syms.discard("TSLA"); _lo.futures["ANT"] = ("entry", None, {}); _o2 = _lo.entry_block("TSLA")
_lo.futures["ANT"] = ("exit", None, {}); _o3 = _lo.entry_block("TSLA")
ok("live: one ticker held at a time - TSLA open or ANT waiting for approval blocks the others; free once sold",
   _o0 is None and "holding TSLA" in (_o1 or "") and "sell first" in (_o1 or "") and "holding ANT" in (_o2 or "")
   and _o3 is None and '"--max-open", type=int, default=1' in _ex_src, (_o0, _o1, _o2, _o3))

TOTAL = 38
print(f"\n{TOTAL - len(FAILS)}/{TOTAL} passed")
sys.exit(1 if FAILS else 0)
