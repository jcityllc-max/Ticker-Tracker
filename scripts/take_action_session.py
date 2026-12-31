"""Take Action pipeline: Robinhood data -> take_action_engine -> paper or live trades.

    python3 scripts/robinhood_executor.py --paper --take-action [--tickers TSLA META]   # simulated, no orders
    python3 scripts/robinhood_executor.py --live --take-action  [--tickers TSLA]        # REAL orders, each one
                                                                                        # approved on your phone

Live mode (LiveBroker): every entry is sent to your phone (phone_approval.py) with Approve / Reject.
Nothing reaches Robinhood without Approve; no answer in time = skipped. Approving a trade also
approves its automatic exit (Parabolic Climax or time limit), because an exit that waits for a
tap could leave a position open. Limits: --qty contracts per trade, --max-trades-day entries,
--max-daily-loss (estimated from limit prices) stops new entries. STOP typed into the reply
topic, or Ctrl+C, stops entries and closes positions this session opened.

Per ticker, every poll:
 1. Data: live spot, 5-min bars (completed), session VWAP/high/low, prior close, 5-day ATR
    (daily bars), and the nearest-expiration chain's gamma + open interest by strike
    (refreshed every CHAIN_REFRESH_S) for Zero Gamma / Net GEX.
 2. evaluate_ticker_row() from the user's engine.
 3. TRIGGER LOCK (user's rule): the engine's live call trigger is always above spot, so it can
    never be crossed. When a completed 5-minute candle CLOSES with the call SETUP intact (close >
    VWAP, DMX >= 50, ADX expanding), the call trigger locks at its value then and is passed back
    into the engine; the Parabolic Climax is stated at the same moment and tracked (crossed /
    climax reached / invalidated). A candle closing back below VWAP with DMX <= -35 (the engine's
    reversal test) invalidates the lock. Puts mirror this. Locks also clear when they fire and when
    their climax is reached. They are kept through the 11:00 / 15:30 anchor flips (user's rule).
 4. ACTION HOLD: an entry action (Buy Call / Buy Put / Reversal) stays latched for ACTION_HOLD_S
    (5 min): no new entries for that ticker meanwhile. Exits are never delayed by the latch.
 5. Guardrails / buy windows (user's rules): options buy 09:33-12:00 and 15:31-15:56 only (pause
    12:01-15:30); stock buys 09:33 until the 15:57 closing sale; no entries 10:55-11:00 ET (anchor
    transition) in either mode.
 6. Orders (user's rules): buy only at the midpoint of bid/ask; strike nearest spot + $5 (calls)
    or spot - $5 (puts), capped at 2% of spot. At the Parabolic Climax, sell at midpoint + 10% of
    the midpoint-to-ask spread for up to 60 s, then at the midpoint (then stepped down so it closes).
    Stop-loss / time-limit / STOP exits sell from the bid down so they fill.
 7. Exits (user's rule): exits are NOT instant. A trade exits when spot reaches the
    Parabolic Climax take-profit, when the option's bid falls STOP_LOSS_PCT (30%) below the entry
    price (stop loss), or when its time limit runs out, set by the ENTRY time:
    09:30-12:00 -> 15 min, 12:00-15:30 -> 5 min, 15:31-16:00 -> 2 min. Exit Fast from the engine
    is reported in the commentary but does not close the trade. Options: 0DTE safety close starts
    15:57 so everything is sold by 15:58 (user's rule).
"""

import json
import os
import re
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, time as dtime, timezone

import robinhood_executor as ex
import ta_signals as ta
import take_action_engine as eng
import take_action_report as report
import options_flow as flow
import regime_engine as rg
import smas
import volume_pace as vp

# 1-MINUTE MOMENTUM rule (user's request; report + paper only, live keeps the 5-min candle lock).
# Once a minute the engine's ADX / D+ / D- / DMX are re-read on Robinhood's 5-min candles INCLUDING
# the one still forming (Robinhood has no 1-min candles). A call locks when, on 3 straight minute
# readings, D+ stays above D- with the gap widening faster each minute (latest widening >=
# MOM_GAP_SPEED), ADX >= MOM_ADX_MIN and rising, DMX >= +MOM_DMX_MIN and growing, and volume high
# (forming candle's pace >= MOM_VOL_RATIO x the 20-candle average) and expanding. Puts mirror it with
# D- over D+ and the gap widening 1.5x as fast. KILL: DMX shrinking (against the lock) AND ADX
# shrinking for KILL_MINUTES straight minutes ends any lock (5-min or momentum) -> Wait.
MOM_ADX_MIN = 25.0
MOM_DMX_MIN = 35
MOM_VOL_RATIO = 1.25
MOM_GAP_SPEED = {"call": 1.0, "put": 1.5}   # D+/D- gap widening, DI points per minute (puts 1.5x)
MOM_MINUTES = 3
KILL_MINUTES = 2
REVERSAL_DMX = 35           # a lock is invalidated by a candle closing past VWAP with DMX at -35 / +35
ACTION_HOLD_S = 300         # a fired entry action stays latched this long
ANCHOR_BLOCK = (dtime(10, 55), dtime(11, 0))
# Buy windows (user's rules), [start, end): options 09:33-12:00 and 15:31-15:56 (pause 12:01-15:30,
# must sell by 15:58); stock 09:33 until the 15:57 closing sale. The 10:55-11:00 anchor block applies too.
OPTION_BUY_WINDOWS = ((dtime(9, 33), dtime(12, 1)), (dtime(15, 31), dtime(15, 57)))
ABANDON = dtime(15, 57)     # options 0DTE safety close: sells start 15:57 so all is out by 15:58
ZERO_DTE_BUY_END = dtime(15, 28)   # user's rule: a contract expiring TODAY is never bought from 15:28 on
R3_EXTENSION_S = 120   # 3-Regime (user's rule): once the locked take-profit is reached, hold 2 min for extension
# 3-Regime time limits by ENTRY time (user's rule, theta decay): 10:00-11:01 -> 15 min, 11:02-12:00 -> 5 min;
# other entries (09:33-09:59, afternoon) have no time limit: held until take-profit, 30% stop or 15:57
R3_HOLD_SCHEDULE = ((dtime(10, 0), None), (dtime(11, 2), 15 * 60), (dtime(12, 1), 5 * 60))


# 3-Regime early-entry profit tiers (user's rule): a trade bought 09:33-09:59 whose Parabolic Climax is
# not reached by 09:50 takes the highest of 90% / 75% / 50% / 30% profit or break even
R3_EARLY_END, R3_TIER_START = dtime(10, 0), dtime(9, 50)
R3_TIERS = (0.90, 0.75, 0.50, 0.30, 0.0)


def r3_early_tier(pos: dict, bid: float | None, now: datetime) -> tuple[str, float] | None:
    """From 09:50, for a 3-Regime trade bought before 10:00: each tier the option's profit reaches
    becomes the floor (ratchet: 0% break even, 30, 50, 75, 90%); when the bid falls back under the
    highest floor reached, sell there (paper assumes the stop limit at the floor fills). Below
    break even no floor is set yet (the 30% stop still applies). Returns (reason, price) or None."""
    if not pos.get("r3") or pos["entry_at"].time() >= R3_EARLY_END or now.time() < R3_TIER_START or bid is None:
        return None
    gain = bid / pos["entry_fill"] - 1 if pos["entry_fill"] else 0.0
    top = next((t for t in R3_TIERS if gain >= t), None)
    if top is not None and (pos.get("tier") is None or top > pos["tier"]):
        pos["tier"] = top
    tier = pos.get("tier")
    if tier is not None and gain < tier:
        return (f"EARLY_TIER_{int(round(tier * 100))}PCT" if tier else "EARLY_TIER_BREAK_EVEN",
                round(pos["entry_fill"] * (1 + tier), 2))
    return None


def _mins_to_close(now: datetime) -> float:
    c = ex.session_close(now.date())
    return (c.hour * 60 + c.minute) - (now.hour * 60 + now.minute + now.second / 60)


def _nt(now: datetime) -> dtime:
    """Clock time for the session's close-related rules: on an early-close day (1:00 PM) the last hour reads as
    15:00-16:00, so 3:57 / 3:30 / 3:28 rules fire at 12:57 / 12:30 / 12:28 (`ex.nominal`; user, Dec 24 2026)."""
    return ex.nominal(now).time()


def r3_max_hold(entry_at: datetime) -> int | None:
    for end, secs in R3_HOLD_SCHEDULE:
        if _nt(entry_at) < end:
            return secs
    return None
                                   # (the 15:31-15:56 window is for later expiries only; stock unaffected)
STOP_LOSS_PCT = 0.30        # exit when the option's bid falls 30% below the entry price (user's rule)
STRIKE_OFFSET = 5.0         # calls: strike nearest spot + $5, puts: spot - $5 (user's rule) ...
STRIKE_OFFSET_MAX_PCT = 0.02  # ... but never more than 2% of the stock price away
# Max hold when the Parabolic Climax is not reached, by entry time (user's rule):
HOLD_SCHEDULE = ((dtime(12, 0), 15 * 60),   # opening bell to noon
                 (dtime(15, 31), 5 * 60),   # noon to 3:30 PM
                 (dtime(23, 59), 2 * 60))   # 3:31 PM to the close
CHAIN_REFRESH_S = 120     # option chain (gamma, put/call, options flow) every 2 min
PCR_OPEN = dtime(9, 35)     # put/call ratio "opening bell" value: first reading from 9:35
PCR_LATE = dtime(9, 45)     # a first reading after this is labelled as a late start
PCR_HIST_KEEP = 40          # put/call readings kept (the report shows the previous one as 'last check')
NEWS_REFRESH_S = 900        # Robinhood news headlines per ticker, refreshed every 15 min (report only)
NEWS_ITEMS = 2
# Macro calendar (user's request): FRED release dates with the user's own free key (FRED_API_KEY in
# .env), fetched once a day (retried every NEWS_REFRESH_S after a failure). Information only.
FRED_URL = "https://api.stlouisfed.org/fred/releases/dates"
MACRO_DAYS_AHEAD = 7
# (text in FRED's release name, label shown, usual release time ET; FRED gives dates, not times)
MACRO_RELEASES = [
    ("FOMC", "FOMC rate decision", "2:00 PM"),
    ("Consumer Price Index", "CPI inflation", "8:30 AM"),
    ("Employment Situation", "Jobs report", "8:30 AM"),
    ("Personal Income and Outlays", "PCE inflation", "8:30 AM"),
    ("Producer Price Index", "PPI inflation", "8:30 AM"),
    ("Gross Domestic Product", "GDP", "8:30 AM"),
    ("Advance Monthly Sales for Retail", "Retail sales", "8:30 AM"),
    ("Unemployment Insurance Weekly Claims", "Jobless claims", "8:30 AM"),
    ("New Residential Construction", "Housing starts", "8:30 AM"),
    ("Industrial Production", "Industrial production", "9:15 AM"),
    ("Job Openings and Labor Turnover", "JOLTS job openings", "10:00 AM"),
    ("Surveys of Consumers", "Consumer sentiment", "10:00 AM"),
]
CHAIN_STRIKE_PCT = 0.08     # strikes within +/-8% of spot feed the GEX calculation
BAR_REFRESH_S = 20
QUOTE_CANDLE_UNTIL = dtime(9, 45)   # first candle from live quotes only in the opening minutes (Robinhood lags ~1 min)
MIN_BARS = 30
EXIT_QUOTE_RETRIES = 5

ENTRY_SIGNALS = {"BUY_CALL": "call", "BUY_PUT": "put", "REVERSAL_CALL": "call", "REVERSAL_PUT": "put"}

# ---- STOCK mode (user's rules; options keep the rules above, which follow the report)
STOCK_SIGNALS = ("BUY_CALL", "REVERSAL_CALL")   # call signals only: buy shares; put signals are commentary
STOCK_CLOSE = dtime(15, 57)                     # positions entered after 15:30 are sold at 15:57
STOCK_BUY_WINDOWS = ((dtime(9, 33), STOCK_CLOSE),)   # stock buys 09:33 until the 15:57 closing sale
STOCK_STOP_LOSS_PCT = 0.05                      # sell when the share price falls 5% below entry (any time)
# by ENTRY time: (entered before, min hold s, max hold s); Parabolic Climax exits only after min hold
STOCK_HOLD_SCHEDULE = ((dtime(10, 1), 0, 30 * 60),        # 09:30-10:00: climax or 30 min
                       (dtime(10, 31), 0, 15 * 60),       # 10:01-10:30: climax or 15 min
                       (dtime(15, 31), 3 * 60, 6 * 60))   # 10:31-15:30: 3-6 min (climax after 3, out at 6)


def stock_hold(entry_at: datetime) -> dict:
    """Hold rule for a stock position by entry time. After 15:30: no early exits, sold at 15:57."""
    t = _nt(entry_at)
    for before, lo, hi in STOCK_HOLD_SCHEDULE:
        if t < before:
            return {"min_hold": lo, "max_hold": hi, "close_at": None}
    return {"min_hold": None, "max_hold": None, "close_at": ex.ct(STOCK_CLOSE, entry_at.date())}


# STOCK profit tiers (user's rule; paper stock only until approved for live, `pos["tiers"]`): the take-profit
# counts as 100%; floors at 10, 30, 50, 75, 90% of the way from the buy price to the take-profit.
# Active from 09:50 for shares bought 09:33-09:59, and 15:30-15:57 for any shares still held.
STOCK_TIER_WINDOWS = ((dtime(9, 50), dtime(10, 0)), (dtime(15, 30), dtime(15, 57)))
# lowest floor 10% of the way, not break even (user wants >= 46% winners; break-even sales are not wins)
STOCK_TIERS = (0.90, 0.75, 0.50, 0.30, 0.10)


def stock_tier(pos: dict, spot: float, now: datetime) -> str | None:
    """Ratchet: each tier reached becomes the floor; price falling back under the highest floor
    -> sell (reason). Below 10% of the way no floor yet (the 5% stop still applies)."""
    if not pos.get("tiers") or pos["tp"] <= pos["entry_fill"]:
        return None
    t = _nt(now)
    early = pos["entry_at"].time() < dtime(10, 0) and t >= STOCK_TIER_WINDOWS[0][0]
    late = STOCK_TIER_WINDOWS[1][0] <= t < STOCK_TIER_WINDOWS[1][1]
    if not (early or late):
        return None
    frac = (spot - pos["entry_fill"]) / (pos["tp"] - pos["entry_fill"])
    top = next((x for x in STOCK_TIERS if frac >= x), None)
    if top is not None and (pos.get("tier") is None or top > pos["tier"]):
        pos["tier"] = top
    if pos.get("tier") is not None and frac < pos["tier"]:
        return f"TIER_{int(round(pos['tier'] * 100))}PCT_OF_TP"
    return None


def stock_exit_reason(pos: dict, spot: float, now: datetime) -> str | None:
    held = (now - pos["entry_at"]).total_seconds()
    if _nt(now) >= STOCK_CLOSE:   # 12:57 on an early-close day
        return "CLOSE_3:57"
    if pos.get("stop") and spot <= pos["stop"]:
        return f"STOP_LOSS_{int(round(pos['stop_pct'] * 100))}PCT"
    tier = stock_tier(pos, spot, now)
    if tier:
        return tier
    if pos["close_at"]:  # entered after 15:30: only the 15:57 sale
        return None
    if spot >= pos["tp"] and held >= pos["min_hold"]:
        return "PARABOLIC_CLIMAX_TP"
    if held >= pos["max_hold"]:
        return f"TIME_LIMIT_{pos['max_hold'] // 60}MIN"
    return None


def stock_plan(h: dict, tp: float) -> str:
    if h["close_at"]:
        return f"hold to {h['close_at']:%H:%M} (entered after 15:30)"
    if h["min_hold"]:
        return f"Parabolic Climax {tp:.2f} after {h['min_hold'] // 60} min, else out at {h['max_hold'] // 60} min"
    return f"Parabolic Climax {tp:.2f} or after {h['max_hold'] // 60} min"


# ---------------------------------------------------------------- helpers

def max_hold_seconds(entry_at: datetime) -> int:
    """Time limit for a trade that has not reached the Parabolic Climax, by its entry time."""
    for before, seconds in HOLD_SCHEDULE:
        if _nt(entry_at) < before:
            return seconds
    return HOLD_SCHEDULE[-1][1]


def target_strike(spot: float, side: str) -> float:
    """Strike to buy: spot + $5 for calls, spot - $5 for puts, capped at 2% of spot."""
    offset = min(STRIKE_OFFSET, STRIKE_OFFSET_MAX_PCT * spot)
    return spot + offset if side == "call" else spot - offset


def plain(md: str) -> str:
    """Engine markdown cell -> one plain line."""
    s = md.replace("<br>↳", " |").replace("**", "").replace("*", "")
    return re.sub(r"\s+", " ", s).strip()


def window_text(stock: bool, d=None) -> str:
    """The buy windows as text; with a date, in that day's real times (early-close day: 15:31 -> 12:31)."""
    wins = STOCK_BUY_WINDOWS if stock else OPTION_BUY_WINDOWS
    if d is not None:
        wins = tuple((ex.ct(a, d), ex.ct(b, d)) for a, b in wins)
    last = lambda t: (datetime.combine(datetime(2000, 1, 1).date(), t) - timedelta(minutes=1)).time()
    return " and ".join(f"{a:%H:%M}-{last(b):%H:%M}" for a, b in wins)


def zero_dte_block(opt: dict, now: datetime) -> str | None:
    """User's rule: no buying a contract that expires today from 15:28 on."""
    if str(opt.get("expiration")) == now.strftime("%Y-%m-%d") and _nt(now) >= ZERO_DTE_BUY_END:
        return f"0DTE contract: no buys from {ex.ct(ZERO_DTE_BUY_END, now.date()):%H:%M}"
    return None


def window_block(now: datetime, stock: bool) -> str | None:
    """Why no buy may be placed now (user's buy windows + the 11:00 anchor block), or None."""
    if in_anchor_block(now):
        return "11:00 anchor transition window (10:55-11:00)"
    wins = STOCK_BUY_WINDOWS if stock else OPTION_BUY_WINDOWS
    if any(a <= _nt(now) < b for a, b in wins):
        return None
    return f"outside the {'stock' if stock else 'option'} buy window ({window_text(stock, now.date())})"


def in_anchor_block(now: datetime) -> bool:
    return ANCHOR_BLOCK[0] <= now.time() < ANCHOR_BLOCK[1]


def _group(raw: list | None) -> dict[str, list]:
    out: dict[str, list] = {}
    for r in raw or []:
        if r and r.get("symbol"):
            out.setdefault(r["symbol"].upper(), []).append(r)
    return out


# ---------------------------------------------------------------- data

def fetch_spots(tickers: list[str], extended: bool = False) -> dict[str, float]:
    """Last trade per ticker; extended=True prefers the pre-/after-market price when there is one."""
    quotes = ex.rh.stocks.get_quotes(tickers) or []
    out = {}
    for q in quotes:
        if q and q.get("symbol"):
            p = (extended and ex._price(q.get("last_extended_hours_trade_price"))) or ex._price(q.get("last_trade_price"))
            if p is not None:
                out[q["symbol"].upper()] = p
    return out


# Market trackers (user's request): shown as dots on the far right of the report header, never traded.
# Robinhood has VIX and the Nasdaq-100 (NDX) as indexes; it has no Nasdaq Composite and no Treasury yield, so the
# 10-year is tracked with IEF (7-10 yr Treasury ETF: price up = yields down).
TRACK_INDEXES = (("VIX", "3b912aa2-88f9-4682-8ae3-e39520bdf4db"), ("NDX", "50c298f7-27a8-44a1-b049-ec153cf2892f"))
TRACK_STOCKS = ("IEF",)
TRACK_EVERY_S = 30
TRACK_FILE = os.path.join("logs", "index_close.json")   # last index value per day -> tomorrow's prior close
_track_cache: dict = {"at": 0.0, "data": None}


def _index_prev(sym: str, value: float, today, path: str) -> float | None:
    """Robinhood's index quote has no previous close: keep each day's last value and use the previous day's."""
    try:
        with open(path, encoding="utf-8") as f:
            book = json.load(f)
    except Exception:
        book = {}
    e = book.get(sym) or {}
    if e.get("date") and e["date"] < today.isoformat():
        e = {"prev_close": e.get("last"), "prev_date": e["date"]}
    e.update(date=today.isoformat(), last=value)
    book[sym] = e
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(book, f)
        os.replace(path + ".tmp", path)
    except Exception:
        pass
    return e.get("prev_close")


def _index_rows(obj) -> list[dict]:
    """Every dict with an instrument_id and a value anywhere in the response (its exact shape is not documented)."""
    if isinstance(obj, dict):
        if (obj.get("instrument_id") or obj.get("symbol")) and "value" in obj:
            return [obj]
        return [r for v in obj.values() for r in _index_rows(v)]
    if isinstance(obj, list):
        return [r for v in obj for r in _index_rows(v)]
    return []


# Robinhood does not document its index market-data address; these are tried in order and the first that
# answers with values is kept (`--check-trackers` prints what each one returns).
_RH = "https://api.robinhood.com/"
INDEX_URLS = (
    ("marketdata/indexes/values/v1/", "ids"),
    ("marketdata/indexes/values/v1/", "symbols"),
    ("marketdata/indexes/v1/values/", "ids"),
    ("marketdata/indexes/values/", "ids"),
    ("marketdata/indexes/", "ids"),
)
_index_url: dict = {"i": None}


def _index_try(path: str, key: str):
    ids = ",".join(i for _, i in TRACK_INDEXES) if key == "ids" else ",".join(s for s, _ in TRACK_INDEXES)
    r = ex.rh.helper.SESSION.get(_RH + path, params={key: ids}, timeout=10)   # direct: robin_stocks prints failures
    return r


def _index_values() -> dict:
    """{instrument_id: value} from the first index address that answers with values."""
    order = list(range(len(INDEX_URLS)))
    if _index_url["i"] is not None:
        order.remove(_index_url["i"]); order.insert(0, _index_url["i"])
    for i in order:
        try:
            r = _index_try(*INDEX_URLS[i])
            if r.status_code != 200:
                continue
            rows = _index_rows(r.json())
            by_sym = {s: iid for s, iid in TRACK_INDEXES}
            vals = {(row.get("instrument_id") if row.get("instrument_id") in by_sym.values()
                     else by_sym.get(str(row.get("symbol", "")).upper(), row.get("instrument_id"))): ex._price(row.get("value"))
                    for row in rows}
            if any(v for v in vals.values()):
                _index_url["i"] = i
                return vals
        except Exception:
            continue
    return {}


def check_trackers() -> int:
    """--check-trackers: log in and show what each index address returns (market data only, no account data)."""
    ex.ensure_login()
    for path, key in INDEX_URLS:
        try:
            r = _index_try(path, key)
            print(f"{path} ?{key}= -> HTTP {r.status_code}: {r.text[:300]}")
        except Exception as e:
            print(f"{path} ?{key}= -> {type(e).__name__}: {str(e)[:120]}")
    print("values used:", _index_values() or "none")
    for path, extra in INDEX_HIST_URLS:
        try:
            r = _hist_try(path, extra)
            print(f"{path} {extra} -> HTTP {r.status_code}: {r.text[:400]}")
        except Exception as e:
            print(f"{path} -> {type(e).__name__}: {str(e)[:120]}")
    print("previous closes used:", _index_prev_closes(ex._now()) or "none (dots use the change since the open)")
    return 0


INDEX_HIST_URLS = (   # Robinhood daily index history (undocumented; tried in order, first that answers kept). Dec 21 2026 on the
    # user's PC: historicals/v1/ answers 400 "start: This field is required" without a start, so a start is sent
    ("marketdata/indexes/historicals/v1/", {"interval": "day", "start": "{start}"}),
    ("marketdata/indexes/historicals/v1/", {"interval": "day", "start": "{start}", "end": "{end}"}),
    ("marketdata/indexes/historicals/v1/", {"interval": "day", "start": "{start_date}"}),
    ("marketdata/indexes/historicals/v1/", {"interval": "day", "bounds": "regular", "start": "{start}"}),
)
INDEX_HIST_DAYS = 14   # history asked for: two weeks covers long holiday gaps
_index_hist_url: dict = {"i": None}


def _hist_params(extra: dict, now: datetime) -> dict:
    start = (now - timedelta(days=INDEX_HIST_DAYS)).astimezone(timezone.utc)
    fill = {"{start}": start.strftime("%Y-%m-%dT00:00:00Z"), "{start_date}": start.strftime("%Y-%m-%d"),
            "{end}": now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    return {k: fill.get(v, v) for k, v in extra.items()}


def _hist_try(path: str, extra: dict, now: datetime | None = None):
    ids = ",".join(i for _, i in TRACK_INDEXES)
    params = dict(_hist_params(extra, now or ex._now()), ids=ids)
    return ex.rh.helper.SESSION.get(_RH + path, params=params, timeout=10)


def _closes_from_hist(obj, today) -> dict:
    """{instrument_id: close} = the last real (not interpolated) daily bar before today."""
    out = {}
    def walk(o):
        if isinstance(o, dict):
            if isinstance(o.get("bars"), list) and (o.get("instrument_id") or o.get("symbol")):
                iid = o.get("instrument_id") or dict(TRACK_INDEXES).get(str(o.get("symbol", "")).upper())
                best = None
                for b in o["bars"]:
                    d = str(b.get("begins_at", ""))[:10]
                    v = ex._price(b.get("close_value") or b.get("close_price") or b.get("close"))
                    if b.get("interpolated") or not v or d >= today.isoformat():
                        continue
                    if best is None or d > best[0]:
                        best = (d, v)
                if best and iid:
                    out[iid] = best[1]
                return
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(obj)
    return out


def _index_prev_closes(now: datetime) -> dict:
    """{'VIX': close, 'NDX': close} of the previous session from Robinhood's daily index history; once a day
    (retried every 15 min until it answers). {} if unreachable (the dots then use the change since the open)."""
    c = _track_cache.setdefault("hist", {"day": None, "at": 0.0, "vals": {}})
    if c["day"] == now.date() or now.timestamp() - c["at"] < NEWS_REFRESH_S:
        return c["vals"]
    c["at"] = now.timestamp()
    order = list(range(len(INDEX_HIST_URLS)))
    if _index_hist_url["i"] is not None:
        order.remove(_index_hist_url["i"]); order.insert(0, _index_hist_url["i"])
    for i in order:
        try:
            r = _hist_try(*INDEX_HIST_URLS[i], now=now)
            if r.status_code != 200:
                continue
            by_id = _closes_from_hist(r.json(), now.date())
            vals = {sym: by_id[iid] for sym, iid in TRACK_INDEXES if iid in by_id}
            if vals:
                _index_hist_url["i"] = i
                c.update(day=now.date(), vals=vals)
                return vals
        except Exception:
            continue
    return c["vals"]


def _open_ref(sym: str, value: float, now: datetime, path: str) -> float | None:
    """Fallback reference: the first reading at or after 9:30 today (kept in the index file)."""
    try:
        with open(path, encoding="utf-8") as f:
            book = json.load(f)
    except Exception:
        book = {}
    e = (book.get("_open") or {}).get(sym)
    if e and e.get("date") == now.date().isoformat():
        return e.get("value")
    if now.time() >= dtime(9, 30) and value:
        book.setdefault("_open", {})[sym] = {"date": now.date().isoformat(), "value": value}
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            with open(path + ".tmp", "w", encoding="utf-8") as f:
                json.dump(book, f)
            os.replace(path + ".tmp", path)
        except Exception:
            pass
        return value
    return None


def fetch_trackers(now: datetime, path: str | None = None) -> list[dict]:
    """[{sym, value, prev}] for VIX, NDX (Robinhood index values) and IEF (stock quote). Never raises;
    refreshed at most every TRACK_EVERY_S."""
    path = path or TRACK_FILE
    if _track_cache["data"] is not None and now.timestamp() - _track_cache["at"] < TRACK_EVERY_S:
        return _track_cache["data"]
    out = []
    try:
        vals = _index_values()
        closes = _index_prev_closes(now)
        for sym, iid in TRACK_INDEXES:
            v = vals.get(iid)
            if closes.get(sym):
                out.append({"sym": sym, "value": v, "prev": closes[sym], "ref": "close"})
            else:   # user: the change since the opening bell only when the history can't be reached
                out.append({"sym": sym, "value": v, "prev": _open_ref(sym, v, now, path) if v else None, "ref": "open"})
    except Exception:
        out = [{"sym": sym, "value": None, "prev": None} for sym, _ in TRACK_INDEXES]
    try:
        q = {(r or {}).get("symbol", "").upper(): r for r in (ex.rh.stocks.get_quotes(list(TRACK_STOCKS)) or [])}
        for sym in TRACK_STOCKS:
            r = q.get(sym) or {}
            v = ex._price(r.get("last_extended_hours_trade_price")) or ex._price(r.get("last_trade_price"))
            out.append({"sym": sym, "value": v, "prev": ex._price(r.get("adjusted_previous_close") or r.get("previous_close"))})
    except Exception:
        out += [{"sym": sym, "value": None, "prev": None} for sym in TRACK_STOCKS]
    # keep each tracker's last good value so a failed read never blanks the dot (user: "should be permanent"),
    # also across restarts (saved next to the index closes)
    last = _track_cache.setdefault("last", {})
    if not last:
        try:
            with open(path, encoding="utf-8") as f:
                last.update((json.load(f).get("_last") or {}))
        except Exception:
            pass
    for t in out:
        if t.get("value") is not None:
            last[t["sym"]] = dict(t)
        elif t["sym"] in last:
            t.update(value=last[t["sym"]]["value"], prev=t.get("prev") or last[t["sym"]].get("prev"),
                     ref=t.get("ref") or last[t["sym"]].get("ref"))
    try:
        with open(path, encoding="utf-8") as f:
            book = json.load(f)
    except Exception:
        book = {}
    try:
        book["_last"] = last
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(book, f)
        os.replace(path + ".tmp", path)
    except Exception:
        pass
    _track_cache.update(at=now.timestamp(), data=out)
    return out


def fetch_intraday(tickers: list[str], now: datetime, forming: dict | None = None) -> dict[str, list[dict]]:
    """Completed 5-min candles per ticker. With `forming`, also fills it with each ticker's candle
    still forming (or None) for the 1-minute momentum readings."""
    raw = ex.rh.stocks.get_stock_historicals(tickers, interval="5minute", span="week", bounds="regular")
    out = {}
    for sym, rows in _group(raw).items():
        bars = ta.parse_bars(rows)
        out[sym] = ta.completed_bars(bars, now)
        if forming is not None:
            live = [b for b in bars if b["t"] <= now < b["t"] + timedelta(minutes=5)]
            forming[sym] = live[-1] if live else None
    return out


PREMARKET_REFRESH_S = 60    # pre-market candles / bars re-read every minute before 9:25
PREMARKET_CHAIN_S = 600     # option chain every 10 min before 9:25 (gamma levels for the pre-market read)


def fetch_premarket(tickers: list[str], now: datetime) -> dict[str, list[dict]]:
    """Today's completed PRE-MARKET 5-min candles per ticker (extended hours, before 9:30)."""
    raw = ex.rh.stocks.get_stock_historicals(tickers, interval="5minute", span="week", bounds="extended")
    return {sym: [b for b in ta.completed_bars(ta.parse_bars(rows), now)
                  if b["t"].date() == now.date() and b["t"].time() < ex.MARKET_OPEN]
            for sym, rows in _group(raw).items()}


def premarket_row(sym: str, st: dict, now: datetime, spot: float, bars: list[dict], pm: list[dict], daily: dict,
                  chain: list[dict]) -> bool:
    """PRE-MARKET ENGINE (user, Dec 31 2026: "Premarket engine should start before 9.30 open"): from 8:30 the report
    runs the user's engine on the recent regular-session candles plus today's pre-market candles, with the pre-market
    VWAP / high / low, for DISPLAY ONLY (report window only; `row['premarket']` + `provisional`: signal shown as Wait,
    nothing locks, tracks, alerts, logs or trades). Replaced at 9:30 by the opening rows."""
    pm = [b for b in pm if b.get("volume")]
    if not pm:
        return False
    vwap = ta.session_vwap(pm, now.date())
    if vwap is None:
        return False
    allb = [b for b in bars if b["t"].date() < now.date()] + pm
    item = {
        "ticker": sym, "prior_close": daily["prior_close"], "live_spot": spot,
        "session_high": max([b["high"] for b in pm] + [spot]), "session_low": min([b["low"] for b in pm] + [spot]),
        "vwap": vwap, "atr_5": daily["atr_5"],
        "bars": [{k: b[k] for k in ("high", "low", "close", "volume")} for b in allb],
        "options_chain": chain, "prior_action": None, "exhaustion_spot": None, "active_position_side": None,
        "locked_call_trigger": None, "locked_put_trigger": None, "minutes_left": _mins_to_close(now),
        "vol_pace_30m": None, "iv_atm": remaining_iv(st, now), "catalyst_mult": catalyst_mult(st, now)[0], "mom_30m": None,
    }
    row = eng.evaluate_ticker_row(item, report.anchor_now(now))
    row.update(provisional=True, premarket=True, prov_signal=row["signal_code"], pm_candles=len(pm))
    row["signal_code"] = "WAIT"
    st["row"] = row
    st["chain"] = chain
    return True


def fetch_hourly(tickers: list[str], now: datetime) -> dict[str, list[dict]]:
    """~3 months of hourly candles per ticker, today excluded (supply / demand walls)."""
    raw = ex.rh.stocks.get_stock_historicals(tickers, interval="hour", span="3month", bounds="regular")
    return {sym: [b for b in ta.parse_bars(rows) if b["t"].date() < now.date()] for sym, rows in _group(raw).items()}


def fetch_daily_long(tickers: list[str], now: datetime) -> dict[str, list[dict]]:
    """~5 years of completed daily candles per ticker for the 10 / 50 / 200-day SMAs (smas.py)."""
    raw = ex.rh.stocks.get_stock_historicals(tickers, interval="day", span="5year", bounds="regular")
    return {sym: smas.parse_daily(rows, now.date()) for sym, rows in _group(raw).items()}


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


def _num(value) -> float | None:
    """A signed number (put delta is negative), or None."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def fetch_chain_greeks(ticker: str, spot: float, need_gamma: bool = True) -> tuple[str, list[dict]]:
    """Nearest expiration's strikes near spot: [{'strike','type','gamma','oi'}] for the engine.
    need_gamma=False (after the close, flow / put-call only): contracts whose gamma Robinhood has blanked are kept
    with gamma 0 (user, Dec 21 2026: after a restart some tickers never got their after-close snapshot)."""
    expiration = ex.nearest_expiration(ticker)
    inst = [i for i in ex.option_instruments(ticker, expiration)
            if abs(float(i["strike_price"]) / spot - 1) <= CHAIN_STRIKE_PCT and i.get("url")]
    by_url = {i["url"]: i for i in inst}
    rows = []
    for md in ex.option_market_data_batch(list(by_url)):
        i = by_url.get(md.get("instrument"))
        gamma, oi = ex._price(md.get("gamma")), md.get("open_interest")
        if i is None or oi in (None, "") or (gamma is None and need_gamma):
            continue
        gamma = gamma or 0.0
        vol = md.get("volume")
        rows.append({"strike": float(i["strike_price"]), "type": i["type"], "gamma": gamma, "oi": float(oi),
                     "vol": float(vol) if vol not in (None, "") else None,
                     "mark": ex._price(md.get("adjusted_mark_price") or md.get("mark_price")),
                     "delta": _num(md.get("delta")), "iv": ex._price(md.get("implied_volatility"))})
    return expiration, rows


def pcr_reading(rows: list[dict]) -> dict | None:
    """Put/call ratio of today's contract volume (and open interest) on the strikes fetched."""
    if not rows or all(r.get("vol") is None for r in rows):
        return None
    rows = [dict(r, vol=r.get("vol") or 0.0) for r in rows]   # a contract with no volume field = none traded
    pv = sum(r["vol"] for r in rows if r["type"] == "put")
    cv = sum(r["vol"] for r in rows if r["type"] == "call")
    po = sum(r["oi"] for r in rows if r["type"] == "put")
    co = sum(r["oi"] for r in rows if r["type"] == "call")
    if cv <= 0 or pv <= 0:
        return None
    return {"ratio": pv / cv, "pv": pv, "cv": cv, "po": po, "co": co, "oi_ratio": po / co if co > 0 else None}


def update_pcr(st: dict, rows: list[dict], now: datetime) -> None:
    """PUT/CALL RATIO (user's request): track today's ratio and its change from the opening bell.
    The opening value is the first reading from PCR_OPEN (9:35, after 5 minutes of volume); a
    report started later uses its first reading and says so."""
    r = pcr_reading(rows)
    if r is None or now.time() < ex.MARKET_OPEN or now.weekday() >= 5:
        return   # after the close the day's final volumes still count
    r["t"] = now
    p = st.get("pcr")
    if not p or p["day"] != now.date():
        p = st["pcr"] = {"day": now.date(), "open": None, "now": None, "hist": []}
    p["now"] = r
    h = p.setdefault("hist", [])
    h.append((now, r["ratio"]))
    del h[:-PCR_HIST_KEEP]
    if p["open"] is None and now.time() >= PCR_OPEN:
        p["open"] = dict(r, late=now.time() > PCR_LATE)


def _when(raw) -> datetime | None:
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).astimezone(ex.EST)
    except (TypeError, ValueError):
        return None


def fetch_news(sym: str, n: int = NEWS_ITEMS) -> list[dict]:
    """Latest Robinhood news headlines for a ticker: [{'title','source','url','at'}], newest first."""
    items = []
    for r in ex.rh.stocks.get_news(sym) or []:
        at = _when(r.get("published_at"))
        if r and r.get("title") and at:
            items.append({"title": r["title"].strip(), "source": r.get("source") or "", "url": r.get("url") or "", "at": at})
    return sorted(items, key=lambda x: x["at"], reverse=True)[:n]


def fetch_earnings(sym: str, today) -> dict | None:
    """Next (or just-reported) earnings from Robinhood: {'date', 'timing' 'am'/'pm'/''}."""
    dates = []
    for r in ex.rh.stocks.get_earnings(sym) or []:
        rep = (r or {}).get("report") or {}
        try:
            d = datetime.strptime(str(rep.get("date"))[:10], "%Y-%m-%d").date()
        except ValueError:
            continue
        dates.append({"date": d, "timing": (rep.get("timing") or "").lower()})
    if not dates:
        return None
    upcoming = [d for d in dates if d["date"] >= today - timedelta(days=1)]
    return min(upcoming, key=lambda d: d["date"]) if upcoming else None


def _http_get_json(url: str, params: dict) -> dict:
    import requests  # installed with robin_stocks
    r = requests.get(url, params=params, timeout=10)
    if r.status_code != 200:
        raise RuntimeError(f"FRED HTTP {r.status_code}")  # never include the URL: it holds the key
    return r.json()


MACRO_PAGES = 5


def fetch_macro(today, key: str, get=None) -> list[dict]:
    """Major US macro releases from FRED, today through MACRO_DAYS_AHEAD days:
    [{'date', 'label', 'time'}], soonest first. Raises on failure with a message free of the key."""
    get = get or _http_get_json
    params = {"api_key": key, "file_type": "json", "realtime_start": f"{today:%Y-%m-%d}",
              "realtime_end": f"{today + timedelta(days=MACRO_DAYS_AHEAD):%Y-%m-%d}",
              "include_release_dates_with_no_data": "true", "order_by": "release_date",
              "sort_order": "asc", "limit": 1000}
    rows = []
    for page in range(MACRO_PAGES):   # FRED caps a page at 1000 rows: a week of all releases can be more, so page through
        try:
            data = get(FRED_URL, dict(params, offset=page * 1000))
        except Exception as e:  # a library error can echo the request URL (with the key): drop its text
            raise RuntimeError(str(e) if str(e).startswith("FRED HTTP") else f"FRED request failed ({type(e).__name__})") from None
        got = (data or {}).get("release_dates") or []
        rows += got
        if len(got) < 1000:
            break
    events, seen = [], set()
    for r in rows:
        name = str(r.get("release_name") or "")
        try:
            d = datetime.strptime(str(r.get("date"))[:10], "%Y-%m-%d").date()
        except ValueError:
            continue
        for needle, label, when in MACRO_RELEASES:
            if needle.lower() in name.lower() and (d, label) not in seen and d >= today:
                seen.add((d, label))
                events.append({"date": d, "label": label, "time": when})
                break
    order = {lbl: i for i, (_, lbl, _) in enumerate(MACRO_RELEASES)}
    return sorted(events, key=lambda e: (e["date"], datetime.strptime(e["time"], "%I:%M %p").time(), order[e["label"]]))


# ---- Macro check (user's request, Dec 21 2026: "verified online or through multiple sources before publishing").
# FRED's release-date list put FOMC and jobless claims on the wrong days. A FRED event is now shown as fact only when
# a second, independent calendar has the same release on the same day; the time shown comes from that calendar.
# FOMC comes from the Fed's own schedule instead (built-in table, cross-checked with federalreserve.gov when reachable).
FOMC_DECISIONS = (   # last day of each scheduled meeting = statement 2:00 PM ET (Fed calendar; 2027 per the Nov 12 2026 revision)
    "2026-01-28", "2026-03-18", "2026-04-29", "2026-06-17", "2026-07-29", "2026-09-16", "2026-10-28", "2026-12-09",
    "2027-01-27", "2027-03-17", "2027-04-28", "2027-06-09", "2027-07-28", "2027-09-15", "2027-11-17",
)
FOMC_URL = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
CAL2_URLS = ("https://nfs.faireconomy.media/ff_calendar_thisweek.json",
             "https://nfs.faireconomy.media/ff_calendar_nextweek.json")
CAL2_TITLES = (   # (text in the second calendar's US event title, our label)
    ("Federal Funds Rate", "FOMC rate decision"), ("Core CPI", "CPI inflation"), ("CPI m/m", "CPI inflation"),
    ("Non-Farm Employment", "Jobs report"), ("PCE Price", "PCE inflation"), ("PPI m/m", "PPI inflation"),
    ("GDP", "GDP"), ("Retail Sales", "Retail sales"), ("Unemployment Claims", "Jobless claims"),
    ("Housing Starts", "Housing starts"), ("Industrial Production", "Industrial production"),
    ("JOLTS", "JOLTS job openings"), ("Consumer Sentiment", "Consumer sentiment"),
)
_MONTHS = {m: i for i, m in enumerate(("january", "february", "march", "april", "may", "june", "july", "august",
                                       "september", "october", "november", "december"), 1)}


def _http_get_text(url: str) -> str:
    import requests
    r = requests.get(url, timeout=10, headers={"User-Agent": "Mozilla/5.0 (ticker-tracker report)"})
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}")
    return r.text


def parse_fomc_page(html: str) -> set:
    """Decision days (last meeting day) from the Fed's calendar page; empty set if it can't be read."""
    out = set()
    parts = re.split(r"(\d{4})\s+FOMC\s+Meetings", html)
    for i in range(1, len(parts) - 1, 2):
        year, body = int(parts[i]), parts[i + 1]
        for mon, days in re.findall(r"fomc-meeting__month[^>]*>\s*(?:<[^>]+>\s*)*([A-Za-z/]+)(?:\s*<[^>]+>)*\s*"
                                    r"</div>\s*<div[^>]*fomc-meeting__date[^>]*>\s*([0-9]+(?:-[0-9]+)?)", body):
            name = mon.split("/")[-1].lower()
            m = next((v for k, v in _MONTHS.items() if k.startswith(name[:3])), None)
            if m:
                try:
                    out.add(datetime(year, m, int(days.split("-")[-1])).date())
                except ValueError:
                    pass
    return out


def fomc_events(today, get_text=None) -> tuple[list[dict], bool]:
    """FOMC decisions in the next MACRO_DAYS_AHEAD days from the built-in Fed schedule; if federalreserve.gov
    can be read, a date it does not list is dropped. Returns (events, checked_online)."""
    get_text = get_text or _http_get_text
    end = today + timedelta(days=MACRO_DAYS_AHEAD)
    days = [d for d in (datetime.strptime(x, "%Y-%m-%d").date() for x in FOMC_DECISIONS) if today <= d <= end]
    try:
        page = parse_fomc_page(get_text(FOMC_URL))
    except Exception:
        page = set()
    if page:
        days = [d for d in days if d in page]
    return [{"date": d, "label": "FOMC rate decision", "time": "2:00 PM", "verified": True} for d in days], bool(page)


def fetch_cal2(get_text=None) -> list[dict] | None:
    """Second calendar: US events [{'date', 'label', 'time'}] for this week and next; None if unreachable."""
    get_text = get_text or _http_get_text
    out, ok_any = [], False
    for url in CAL2_URLS:
        try:
            rows = json.loads(get_text(url))
            ok_any = True
        except Exception:
            continue
        for r in rows if isinstance(rows, list) else []:
            if str(r.get("country", "")).upper() != "USD":
                continue
            title = str(r.get("title", ""))
            label = next((lbl for needle, lbl in CAL2_TITLES if needle.lower() in title.lower()), None)
            try:
                t = datetime.fromisoformat(str(r.get("date"))).astimezone(ex.EST)
            except Exception:
                continue
            if label:
                out.append({"date": t.date(), "label": label,
                            "time": t.strftime("%I:%M %p").lstrip("0") if (t.hour, t.minute) != (0, 0) else ""})
    return out if ok_any else None


def verify_macro(fred_events: list[dict], today, get_text=None) -> dict:
    """{'events': [...], 'checked': bool}. FOMC from the Fed schedule; every other FRED event kept only if the second
    calendar has it on the same day (its time used); if the second calendar can't be reached, FRED events are kept
    but marked verified=False (shown as unverified)."""
    fomc, _ = fomc_events(today, get_text)
    cal2 = fetch_cal2(get_text)
    events = list(fomc)
    for e in fred_events:
        if e["label"] == "FOMC rate decision":
            continue
        if cal2 is None:
            events.append(dict(e, verified=False))
            continue
        match = [c for c in cal2 if c["label"] == e["label"] and c["date"] == e["date"]]
        if match:
            events.append(dict(e, time=match[0]["time"] or e["time"], verified=True))
    order = {lbl: i for i, (_, lbl, _) in enumerate(MACRO_RELEASES)}
    events.sort(key=lambda e: (e["date"], datetime.strptime(e["time"] or "11:59 PM", "%I:%M %p").time(), order[e["label"]]))
    return {"events": events, "checked": cal2 is not None}


def refresh_info(tickers: list[str], states: dict, now: datetime, info_at: dict, say) -> None:
    """News every NEWS_REFRESH_S, earnings and the FRED macro calendar once a day, into st['info'].
    Never raises."""
    m_day, m_at = info_at.get("macro_day"), info_at.get("macro_at", 0.0)
    if m_day != now.date() and now.timestamp() - m_at >= NEWS_REFRESH_S:
        info_at["macro_at"] = now.timestamp()
        key = os.environ.get("FRED_API_KEY", "").strip()
        if not key:
            info_at["macro"] = {"error": "no key"}
            info_at["macro_day"] = now.date()
        else:
            try:
                info_at["macro"] = verify_macro(fetch_macro(now.date(), key), now.date())
                info_at["macro_day"] = now.date()
            except Exception as e:
                info_at["macro"] = {"error": str(e)[:80]}  # retried after NEWS_REFRESH_S
                say("-", "MACRO", f"macro calendar unavailable: {str(e)[:80]}")
    if info_at.get("walls_day") != now.date() and now.timestamp() - info_at.get("walls_at", 0.0) >= NEWS_REFRESH_S:
        info_at["walls_at"] = now.timestamp()
        try:   # supply / demand walls: hourly history once a day (retried after NEWS_REFRESH_S)
            hist = fetch_hourly(tickers, now)
            for sym in tickers:
                states[sym]["hist_h"] = hist.get(sym) or []
            info_at["walls_day"] = now.date()
        except Exception as e:
            say("-", "WALLS", f"hourly history unavailable: {str(e)[:80]}")
    if info_at.get("sma_day") != now.date() and now.timestamp() - info_at.get("sma_at", 0.0) >= NEWS_REFRESH_S:
        info_at["sma_at"] = now.timestamp()
        try:   # 10 / 50 / 200-day SMAs: daily history once a day (retried after NEWS_REFRESH_S)
            dl = fetch_daily_long(tickers, now)
            for sym in tickers:
                states[sym]["hist_d"] = dl.get(sym) or []
            info_at["sma_day"] = now.date()
        except Exception as e:
            say("-", "SMA", f"daily history unavailable: {str(e)[:80]}")
    for sym in tickers:
        st = states[sym]
        info = st.setdefault("info", {})
        if "macro" in info_at:
            info["macro"] = info_at["macro"]
        if now.timestamp() - info_at.get(("news", sym), 0.0) >= NEWS_REFRESH_S:
            info_at[("news", sym)] = now.timestamp()
            try:
                info["news"], info["news_error"] = fetch_news(sym), None
            except Exception as e:
                info["news_error"] = str(e)[:80]
        if info_at.get(("earn", sym)) != now.date():
            info_at[("earn", sym)] = now.date()
            try:
                info["earnings"], info["earnings_error"] = fetch_earnings(sym, now.date()), None
            except Exception as e:
                info["earnings_error"] = str(e)[:80]


PINS_FILE = os.path.join("logs", "pins_last.json")   # each ticker's final dealer pin / max pain (shown until 9:29 next session)
FLOW_DIR = "logs"   # today's option-chain snapshots (flow / skew / walls / put-call), kept so a restart doesn't lose them
RANGE_LOG_DIR = "logs"   # remaining-day boundaries, one line per ticker per completed 5-min candle (for analysis)


def log_range(sym: str, st: dict, now: datetime, spot: float, last_bar: dict, item: dict, row: dict, anchor: dict) -> None:
    """11:00-15:30: append the remaining-day boundaries and their inputs once per completed candle to
    logs/remaining_<date>.jsonl, so their touch rate can be checked later (user's request). Never raises."""
    try:
        if anchor["regime"] != "Same-Day Remaining Range" or row.get("up_half") is None \
                or st.get("range_logged") == last_bar["t"]:
            return
        st["range_logged"] = last_bar["t"]
        rec = {"t": now.isoformat(), "candle": last_bar["t"].isoformat(), "sym": sym, "spot": spot,
               "high": row["range_high"], "low": row["range_low"], "up": row["up_half"], "dn": row["dn_half"],
               "dmx": row["dmx"]["dmx_score"], "adx": row["dmx"].get("adx_raw"), "pace30": item.get("vol_pace_30m"),
               "mom30": item.get("mom_30m"), "iv": item.get("iv_atm"), "catalyst": item.get("catalyst_mult"),
               "min_left": item.get("minutes_left"), "call_tp": row["call_tp"], "put_tp": row["put_tp"]}
        os.makedirs(RANGE_LOG_DIR, exist_ok=True)
        with open(os.path.join(RANGE_LOG_DIR, f"remaining_{now:%Y-%m-%d}.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
    except Exception:
        pass


def remaining_iv(st: dict, now: datetime) -> float | None:
    """ATM IV (call / put average) of the latest chain snapshot, for the remaining-day range."""
    try:
        fs = flow.summary(st, now)
        c, p = (fs or {}).get("iv") or (None, None)
        vals = [v for v in (c, p) if v]
        return sum(vals) / len(vals) if vals else None
    except Exception:
        return None


def catalyst_mult(st: dict, now: datetime) -> tuple[float, str]:
    """Remaining-day range multiplier for an expected catalyst (user's request; not backtested): a major macro
    release still ahead today before the close, or earnings reported this morning / last night."""
    info = st.get("info") or {}
    mult, notes = 1.0, []
    for e in ((info.get("macro") or {}).get("events") or []):
        try:
            t = datetime.strptime(e["time"], "%I:%M %p").time()
        except (KeyError, ValueError):
            continue
        if e.get("verified") is not False and e.get("date") == now.date() and now.time() < t < ex.session_close(now.date()):
            mult, notes = max(mult, eng.CATALYST_MACRO_AHEAD), notes + [f"{e.get('label', 'macro')} {e['time']}"]
    er = info.get("earnings") or {}
    d, tm = er.get("date"), er.get("timing", "")
    if (d == now.date() and tm == "am") or (d == now.date() - timedelta(days=1) and tm == "pm") \
            or (now.weekday() == 0 and d == now.date() - timedelta(days=3) and tm == "pm"):
        mult, notes = max(mult, eng.CATALYST_EARNINGS_REPORTED), notes + ["earnings reported"]
    return mult, ", ".join(notes)


# ---------------------------------------------------------------- per-ticker state

def _flow_file(now: datetime, kind: str) -> str:
    return os.path.join(FLOW_DIR, f"flow_{kind}_{now:%Y-%m-%d}.pkl")


def save_flow(states: dict, now: datetime, kind: str) -> None:
    """Save today's option-chain snapshots and put/call readings (user: a restart after the update blanked the
    walls / skew columns; Robinhood has no option-chain history to rebuild them). Never raises."""
    import pickle
    try:
        data = {sym: {k: st[k] for k in ("flow", "pcr") if st.get(k) and st[k].get("day") == now.date()}
                for sym, st in states.items()}
        os.makedirs(FLOW_DIR, exist_ok=True)
        tmp = _flow_file(now, kind) + ".tmp"
        with open(tmp, "wb") as f:
            pickle.dump(data, f)
        os.replace(tmp, _flow_file(now, kind))
    except Exception:
        pass


def save_pins(states: dict, now: datetime, path: str | None = None) -> None:
    """From 15:30 (when the dealer pin shows) keep each ticker's latest pin / max pain; the last one written is the
    day's final pin, shown before the next session's open (user's request). Never raises."""
    if _nt(now) < report.PIN_FROM or not ex.trading_day(now.date()):
        return
    path = path or PINS_FILE
    try:
        try:
            with open(path, encoding="utf-8") as f:
                book = json.load(f)
        except Exception:
            book = {}
        changed = False
        for sym, st in states.items():
            fs = flow.summary(st, now)
            if fs and (fs.get("pin") or fs.get("max_pain")):
                book[sym] = {"date": now.date().isoformat(), "pin": fs.get("pin"), "max_pain": fs.get("max_pain")}
                changed = True
        if changed:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            with open(path + ".tmp", "w", encoding="utf-8") as f:
                json.dump(book, f)
            os.replace(path + ".tmp", path)
    except Exception:
        pass


def load_pins(states: dict, path: str | None = None) -> None:
    """Give each ticker its last saved final pin (report shows it only before 9:30 of a later day)."""
    try:
        with open(path or PINS_FILE, encoding="utf-8") as f:
            book = json.load(f)
    except Exception:
        return
    for sym, st in states.items():
        if isinstance(book.get(sym), dict):
            st["last_pin"] = book[sym]


def load_flow(states: dict, now: datetime, kind: str) -> int:
    """Restore today's saved snapshots into fresh states (this program's own file). Returns tickers restored."""
    import pickle
    try:
        with open(_flow_file(now, kind), "rb") as f:
            data = pickle.load(f)
    except Exception:
        return 0
    n = 0
    for sym, saved in (data or {}).items():
        if sym in states and saved:
            for k, v in saved.items():
                if v.get("day") == now.date() and not states[sym].get(k):
                    states[sym][k] = v
            n += 1
    return n


def new_state() -> dict:
    return {"call_since": None, "put_since": None, "call_lock": None, "put_lock": None,
            "latch_sig": None, "latch_until": None, "position": None, "prior_action": None,
            "extreme": None, "regime": None, "last_sig": None, "last_note": None, "row": None,
            "lock_bar": None, "tracked": []}


def _setup(side: str, price: float, vwap: float, dmx: dict) -> bool:
    """The engine's entry setup: right side of VWAP, DMX >= +50 / <= -50, ADX expanding."""
    if side == "call":
        return price > vwap and dmx["dmx_score"] >= 50 and bool(dmx["adx_expanding"])
    return price < vwap and dmx["dmx_score"] <= -50 and bool(dmx["adx_expanding"])


def _still_valid(t: dict, close: float, vwap: float, dmx: dict) -> bool:
    """A live lock's setup still intact on a completed candle (valid-or-nothing rule). A 1-minute momentum
    lock is held to its own lower DMX level (+/-35) instead of the candle lock's +/-50."""
    if t.get("how") == "1-min momentum":
        up = t["side"] == "call"
        return ((close > vwap and dmx["dmx_score"] >= 35) if up else (close < vwap and dmx["dmx_score"] <= -35)) \
            and bool(dmx["adx_expanding"])
    return _setup(t["side"], close, vwap, dmx)


def _reversed(side: str, close: float, vwap: float, dmx: dict) -> bool:
    """Technical reversal against a lock (the engine's own Reversal test): the candle closes on the
    other side of VWAP with DMX at or past -35 (call) / +35 (put) and volume not regressing."""
    if dmx.get("vol_trend") == "Regressing":
        return False
    if side == "call":
        return close < vwap and dmx["dmx_score"] <= -REVERSAL_DMX
    return close > vwap and dmx["dmx_score"] >= REVERSAL_DMX


def update_locks(st: dict, now: datetime, spot: float, bar: dict, vwap: float, dmx: dict, row: dict,
                 say, sym: str) -> None:
    """TRIGGER LOCK (user's rule): the trigger locks when a completed 5-minute candle CLOSES with the
    setup intact. The Parabolic Climax is stated and frozen at the same moment and tracked from
    then on. A lock is invalidated when a completed candle shows a technical reversal."""
    for side in ("call", "put"):  # display only: setup visible now, candle not closed yet
        k = f"{side}_since"
        st[k] = (st[k] or now) if (_setup(side, spot, vwap, dmx) and not st[f"{side}_lock"]) else None
    if bar is None or st.get("lock_bar") == bar["t"]:
        return
    st["lock_bar"] = bar["t"]                       # evaluate each completed candle once
    close, candle = bar["close"], bar["t"] + timedelta(minutes=5)
    for t in st["tracked"]:
        if t["status"] in ("ACTIVE", "CROSSED") and _reversed(t["side"], close, vwap, dmx):
            t.update(status="INVALIDATED", status_at=now,
                     note=f"reversal on the {candle:%H:%M} candle: close {close:.2f} "
                          f"{'below' if t['side'] == 'call' else 'above'} VWAP {vwap:.2f}, DMX {dmx['dmx_score']:+d}")
            if st[f"{t['side']}_lock"] is t:
                st[f"{t['side']}_lock"] = None
            say(sym, "INVALIDATED", f"{t['side'].upper()} lock {t['price']:.2f} / climax {t['climax']:.2f}: {t['note']}")
    # VALID OR NOTHING (user's rule, Dec 17 2026): every completed candle re-checks each live lock's setup
    # (right side of VWAP, DMX +/-50, ADX expanding). Still intact -> the lock stays and its "valid as of" time
    # is refreshed (the trigger price stays frozen so it can still be crossed). Not intact -> the lock ends
    # (EXPIRED -> Wait); if the other side's setup is intact on this candle it locks below (switch).
    for t in st["tracked"]:
        if t["status"] not in ("ACTIVE", "CROSSED") or t["candle"] >= candle:
            continue
        if _still_valid(t, close, vwap, dmx):
            t["valid_at"] = candle
            continue
        t.update(status="EXPIRED", status_at=now,
                 note=f"setup no longer valid on the {candle:%H:%M} candle (close {close:.2f} vs VWAP {vwap:.2f}, "
                      f"DMX {dmx['dmx_score']:+d}, ADX {'expanding' if dmx['adx_expanding'] else 'not expanding'})")
        if st[f"{t['side']}_lock"] is t:
            st[f"{t['side']}_lock"] = None
        say(sym, "EXPIRED", f"{t['side'].upper()} lock {t['price']:.2f} ended: {t['note']}")
    for side in ("call", "put"):
        if st[f"{side}_lock"] or not _setup(side, close, vwap, dmx):
            continue
        price, climax = row[f"live_{side}_trigger"], row[f"{side}_tp"]
        t = {"side": side, "price": price, "climax": climax, "at": now, "candle": candle, "spot": spot,
             "status": "ACTIVE", "status_at": now, "note": "", "best": spot}
        st[f"{side}_lock"] = t
        st["tracked"].append(t)
        sign = ">" if side == "call" else "<"
        say(sym, "LOCKED", f"{side.upper()} trigger locked at {sign} ${price:.2f} on the {candle:%H:%M} candle close "
            f"(close {close:.2f}, VWAP {vwap:.2f}, DMX {dmx['dmx_score']:+d}, ADX expanding) | Parabolic Climax "
            f"${climax:.2f} (tracking)", lock=price, climax=climax)


def track_locks(st: dict, now: datetime, spot: float, sig: str, say, sym: str) -> None:
    """Follow every lock made today: trigger crossed, Parabolic Climax reached (that setup is then
    done and its lock released, so nothing is bought at the climax)."""
    for t in st["tracked"]:
        if t["status"] not in ("ACTIVE", "CROSSED"):
            continue
        up = t["side"] == "call"
        t["best"] = max(t["best"], spot) if up else min(t["best"], spot)
        if (spot >= t["climax"]) if up else (spot <= t["climax"]):
            t.update(status="CLIMAX", status_at=now, note=f"spot {spot:.2f}")
            if st[f"{t['side']}_lock"] is t:
                st[f"{t['side']}_lock"] = None
            say(sym, "CLIMAX", f"{t['side'].upper()} setup locked {t['at']:%H:%M} reached its Parabolic Climax "
                f"${t['climax']:.2f} (spot {spot:.2f}); lock released")
        elif t["status"] == "ACTIVE" and ((spot >= t["price"]) if up else (spot <= t["price"])):
            t.update(status="CROSSED", status_at=now, note=f"engine: {sig}")
            say(sym, "CROSSED", f"{t['side'].upper()} locked trigger ${t['price']:.2f} crossed (spot {spot:.2f}); "
                f"engine says {sig}; tracking Parabolic Climax ${t['climax']:.2f}")


def minute_reading(bars: list[dict], forming: dict | None, spot: float, now: datetime) -> dict | None:
    """One 1-minute reading of the engine's ADX, D+ / D-, DMX and volume pace, on the completed 5-min
    candles plus the one still forming (updated with the live spot)."""
    if len(bars) < MIN_BARS:
        return None
    rows = [{k: b[k] for k in ("high", "low", "close", "volume")} for b in bars]
    if forming:
        rows.append({"high": max(forming["high"], spot), "low": min(forming["low"], spot), "close": spot,
                     "volume": forming["volume"]})
        elapsed = min(max((now - forming["t"]).total_seconds(), 60.0), 300.0)
        pace, prev = forming["volume"] * 300.0 / elapsed, bars[-1]["volume"]
    else:
        pace, prev = bars[-1]["volume"], bars[-2]["volume"]
    d = eng.compute_dmx_adx_volume(eng.pd.DataFrame(rows))
    hist = [b["volume"] for b in bars[-20:]]
    avg = sum(hist) / len(hist) if hist else 0.0
    return {"t": now.replace(second=0, microsecond=0), "adx": d["adx_raw"], "dmx": d["dmx_score"],
            "gap": d["plus_di"] - d["minus_di"], "vol_ratio": pace / avg if avg > 0 else 0.0,
            "vol_up": pace > prev}


def momentum_side(readings: list[dict]) -> tuple[str, str] | None:
    """The user's 1-minute trigger: ('call' | 'put', detail) when the last MOM_MINUTES readings
    qualify, else None."""
    if len(readings) < MOM_MINUTES:
        return None
    r = readings[-MOM_MINUTES:]
    last, prev = r[-1], r[-2]
    for side, sgn in (("call", 1), ("put", -1)):
        g = [sgn * x["gap"] for x in r]
        steps = [b - a for a, b in zip(g, g[1:])]
        if min(g) <= 0 or steps[0] <= 0 or any(b <= a for a, b in zip(steps, steps[1:])):
            continue                         # held 3 minutes, widening faster each minute
        if steps[-1] < MOM_GAP_SPEED[side]:
            continue
        if not (last["adx"] >= MOM_ADX_MIN and last["adx"] > prev["adx"]):
            continue
        if not (sgn * last["dmx"] >= MOM_DMX_MIN and sgn * last["dmx"] > sgn * prev["dmx"]):
            continue
        if not (last["vol_ratio"] >= MOM_VOL_RATIO and last["vol_up"]):
            continue
        di = "D+ over D-" if side == "call" else "D- over D+"
        gaps = "→".join(f"{x:.1f}" for x in g)
        return side, (f"{di} {MOM_MINUTES} min, gap {gaps} (accelerating), ADX {last['adx']:.1f} rising, "
                      f"DMX {last['dmx']:+d} growing, volume {last['vol_ratio']:.1f}x and expanding")
    return None


def kill_note(side: str, readings: list[dict]) -> str | None:
    """KILL (user's rule): DMX shrinking against the lock AND ADX shrinking for KILL_MINUTES straight
    minutes."""
    if len(readings) < KILL_MINUTES + 1:
        return None
    r, sgn = readings[-(KILL_MINUTES + 1):], (1 if side == "call" else -1)
    if all(sgn * b["dmx"] < sgn * a["dmx"] and b["adx"] < a["adx"] for a, b in zip(r, r[1:])):
        dmx = " → ".join(f"{x['dmx']:+d}" for x in r)
        adx = " → ".join(f"{x['adx']:.1f}" for x in r)
        return f"DMX {dmx} and ADX {adx} shrinking {KILL_MINUTES} min"
    return None


def momentum_step(st: dict, now: datetime, spot: float, bars: list[dict], forming: dict | None,
                  row: dict, say, sym: str) -> None:
    """Once a minute: take a reading, kill locks whose DMX and ADX are shrinking, lock on momentum."""
    minute = now.replace(second=0, microsecond=0)
    rd = st.setdefault("mom", [])
    if rd and rd[-1]["t"] == minute:
        return
    if rd and rd[-1]["t"].date() != now.date():
        rd.clear()
    r = minute_reading(bars, forming, spot, now)
    if r is None:
        return
    rd.append(r)
    del rd[:-6]
    for t in st["tracked"]:
        if t["status"] not in ("ACTIVE", "CROSSED"):
            continue
        note = kill_note(t["side"], rd)
        if note:
            t.update(status="KILLED", status_at=now, note=note)
            if st[f"{t['side']}_lock"] is t:
                st[f"{t['side']}_lock"] = None
            say(sym, "KILLED", f"{t['side'].upper()} lock {t['price']:.2f} / climax {t['climax']:.2f}: {note}; back to Wait")
    hit = momentum_side(rd)
    if not hit:
        return
    side, detail = hit
    if st[f"{side}_lock"]:
        return
    price, climax = row[f"live_{side}_trigger"], row[f"{side}_tp"]
    t = {"side": side, "price": price, "climax": climax, "at": now, "candle": minute, "how": "1-min momentum",
         "spot": spot, "status": "ACTIVE", "status_at": now, "note": "", "best": spot}
    st[f"{side}_lock"] = t
    st["tracked"].append(t)
    sign = ">" if side == "call" else "<"
    say(sym, "LOCKED", f"{side.upper()} trigger locked at {sign} ${price:.2f} on 1-min momentum {minute:%H:%M} "
        f"({detail}) | Parabolic Climax ${climax:.2f} (tracking)", lock=price, climax=climax)


def clear_locks(st: dict, side: str | None = None, why: str | None = None) -> None:
    """Release locks. With `why` their tracking ends too (status CLEARED); without it (entry made or
    skipped) the setup stays tracked to its climax or invalidation."""
    for s in ([side] if side else ["call", "put"]):
        if why:
            for t in st["tracked"]:
                if t["side"] == s and t["status"] in ("ACTIVE", "CROSSED"):
                    t.update(status="CLEARED", status_at=None, note=why)
        st[f"{s}_lock"] = None
        st[f"{s}_since"] = None


# ---------------------------------------------------------------- simulated fills

def _sim_enter(sym: str, side: str, sig: str, row: dict, spot: float, now: datetime,
               qty: int, nearest: bool, say) -> dict | None:
    try:
        opt = ex.find_0dte_atm_option(sym, side, spot, nearest=nearest, target_strike=target_strike(spot, side))
    except Exception as e:
        say(sym, "NO ENTRY", f"{sig} at {spot:.2f} but no usable contract: {e}")
        return None
    if zero_dte_block(opt, now):
        say(sym, "NO ENTRY", f"{sig}: {zero_dte_block(opt, now)} ({opt['expiration']})")
        return None
    tp = row["call_tp"] if side == "call" else row["put_tp"]
    contract = f"{opt['expiration']} ${opt['strike']:g} {side.upper()}"
    r3 = bool(row.get("r3"))   # 3-Regime (user's rule): no time limit, hold until the take-profit
    trade = {"ticker": sym, "action": sig, "side": side, "opt": opt, "contract": contract,
             "entry_spot": spot, "entry_at": now, "entry_fill": opt["mid"],
             "entry_limit": opt["mid"], "tp": tp, "max_hold": r3_max_hold(now) if r3 else max_hold_seconds(now),
             "state": "HOLDING", "fails": 0, "qty": qty, "r3": r3}
    if r3 and now.time() < R3_EARLY_END:
        exit_txt = (f"hold until take-profit {tp:.2f} (+2-min extension); not reached by 09:50 -> highest of 90/75/50/30% "
                    f"profit or break even; {int(STOP_LOSS_PCT * 100)}% stop; 15:57 close")
    elif r3 and trade["max_hold"] is None:
        exit_txt = f"hold until take-profit {tp:.2f} (+2-min extension), {int(STOP_LOSS_PCT * 100)}% stop or the 15:57 close"
    elif r3:
        exit_txt = (f"take-profit {tp:.2f} (+2-min extension), {int(STOP_LOSS_PCT * 100)}% stop or after "
                    f"{trade['max_hold'] // 60} min")
    else:
        exit_txt = f"exit at Parabolic Climax {tp:.2f} or after {trade['max_hold'] // 60} min"
    say(sym, "ENTRY (SIM)", f"{plain(row['action_md'])} -> would BUY {qty} {contract} at midpoint {opt['mid']:.2f} "
        f"(bid {opt['bid']:.2f} / ask {opt['ask']:.2f}) | {exit_txt} | cost ${opt['mid'] * 100 * qty:,.2f} | assumes the midpoint fills; "
        f"live mode would ask for your confirmation first",
        contract=contract, bid=opt["bid"], ask=opt["ask"], mid=opt["mid"], tp=tp)
    return trade


def _sim_exit(trade: dict, reason: str, spot: float, now: datetime, qty: int, say,
              price: float | None = None) -> bool:
    try:
        bid = price if price is not None else ex.get_option_quote(trade["opt"]["id"])["bid"]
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
                 exit_limit=bid if price is not None else ex.option_tick_price(trade["opt"]["id"], bid - 0.02, "down"),
                 held_s=held, pnl=pnl)
    say(trade["ticker"], "EXIT (SIM)", f"{reason} | spot {spot:.2f} after {held // 60}:{held % 60:02d} -> would SELL "
        f"{qty} {trade['contract']} at {'limit' if price is not None else 'bid'} {bid:.2f} (bought {trade['entry_fill']:.2f}) | "
        f"P&L {pnl:+,.2f} ({pct:+.0f}%)", reason=reason, pnl=round(pnl, 2))
    return True


def regime_extension(sym: str, st: dict, pos: dict, spot: float, now: datetime, broker, say) -> None:
    """3-Regime exit after the take-profit (user's rule): held 2 minutes, then sold at the greatest of
    the 2-minute extension value and the take-profit / stop value. Paper: a stop limit at the option
    bid seen at the take-profit (never below the 30% stop) sells at that floor if the bid drops under
    it; otherwise the bid when the 2 minutes end (>= the floor). Paper assumes the stop limit fills."""
    w = pos["ext"]
    try:
        bid = ex.get_option_quote(pos["opt"]["id"])["bid"]
    except Exception:
        bid = None
    if bid is not None and bid < w["floor"]:
        price, reason = w["floor"], "CLIMAX_TP_FLOOR"
    elif now >= w["until"] or _nt(now) >= ABANDON:
        if bid is None:
            return
        price, reason = max(bid, w["floor"]), "CLIMAX_2MIN_EXTENSION"
    else:
        return
    if getattr(broker, "live", False):   # live: no resting stop order; sell from the bid down now
        broker.exit(sym, st, pos, reason, spot, now)
        return
    if _sim_exit(pos, reason, spot, now, getattr(broker, "qty", pos.get("qty", 1)), say, price=price):
        st["position"] = None


# ---------------------------------------------------------------- one ticker, one poll

def _on_entered(st: dict, trade: dict, sig: str, side: str, at: datetime) -> None:
    st["position"] = trade
    st["latch_sig"], st["latch_until"] = sig, at + timedelta(seconds=ACTION_HOLD_S)
    st["prior_action"] = "Buy Call" if side == "call" else "Buy Put"
    st["extreme"] = trade["entry_spot"]
    st["last_note"] = None
    if sig.startswith("BUY_"):
        clear_locks(st, side)


def _on_skipped(st: dict, sig: str, side: str, at: datetime) -> None:
    """Entry rejected / not filled: hold the action 5 min (no re-prompting) and re-arm the lock."""
    st["latch_sig"], st["latch_until"] = f"{sig} (skipped)", at + timedelta(seconds=ACTION_HOLD_S)
    st["last_note"] = None
    if sig.startswith("BUY_"):
        clear_locks(st, side)


def regime_reading(sym: str, st: dict, now: datetime, spot: float, bars: list[dict], daily: dict, row: dict) -> dict | None:
    """The user's 3-Regime engine on this poll (regime_engine.py): triggers = last completed 5-min
    candle high / low (user's choice), DMX / ADX from the same completed candles as the main engine,
    zero gamma from the chain, 1-day IV from the ATM options (TSLA's regime 1). Never raises."""
    try:
        trig = rg.candle_triggers(bars)
        if not trig:
            return None
        d = row["dmx"]
        iv = 0.0
        fs = flow.summary(st, now)
        if fs and None not in fs["iv"]:
            iv = (fs["iv"][0] + fs["iv"][1]) / 2
        r = rg.evaluate(rg.TickerInput(sym, spot, trig[0], trig[1], int(d["dmx_score"]), float(d["adx_raw"]),
                                       bool(d["adx_expanding"]), 0.0, float(row["gamma"]["zero_gamma_level"]),
                                       float(daily["atr_5"]), iv), ex.nominal(now))
        if now.time() < dtime(9, 35) and r["state"] == "Wait" and not r["why"].startswith("needs"):
            r["why"] = "pre-9:35 AM: no confidence reading available"
        r["candle"] = bars[-1]["t"]
        return r
    except Exception as e:
        return {"state": "Wait", "why": f"unavailable ({str(e)[:60]})", "error": True}


def regime_track(st: dict, r: dict | None, spot: float, now: datetime, say=None, sym: str = "") -> dict | None:
    """3-Regime take-profit lock (user's rule): the Parabolic Climax at the moment a direction
    triggers (ACTIVE) is locked and kept until price reaches it (REACHED), then the 2-minute
    extension runs (DONE after R3_EXTENSION_S). A new lock starts only when there is none, the old
    one is done, or the OTHER direction triggers. Returns the lock (st["r3lock"])."""
    lk = st.get("r3lock")
    if lk and lk["at"].date() != now.date():
        lk = st["r3lock"] = None
    if lk and lk["status"] == "ACTIVE" and ((spot >= lk["tp"]) if lk["side"] == "call" else (spot <= lk["tp"])):
        lk.update(status="REACHED", reached_at=now, reached_spot=spot)
        if say:
            say(sym, "3-REGIME TP", f"{lk['side'].upper()} take-profit ${lk['tp']:.2f} (locked {lk['at']:%H:%M}) reached "
                f"(spot {spot:.2f}); 2-minute extension until {now + timedelta(seconds=R3_EXTENSION_S):%H:%M:%S}")
    if lk and lk["status"] == "REACHED" and now >= lk["reached_at"] + timedelta(seconds=R3_EXTENSION_S):
        lk.update(status="DONE", done_at=now, done_spot=spot)
    if r and not r.get("error") and r["state"].startswith("ACTIVE"):
        side = "call" if r["state"] == "ACTIVE CALL EXECUTION" else "put"
        if not lk or lk["status"] == "DONE" or (lk["side"] != side and lk["status"] == "ACTIVE"):
            if lk and lk["status"] == "ACTIVE" and say:
                say(sym, "3-REGIME LOCK", f"{lk['side'].upper()} lock replaced: the {side} direction triggered")
            lk = st["r3lock"] = {"side": side, "trigger": r[f"{side}_trigger"], "tp": r[f"{side}_tp"],
                                 "at": now, "status": "ACTIVE"}
            if say:
                say(sym, "3-REGIME LOCK", f"{side.upper()} triggered {'>' if side == 'call' else '<'} "
                    f"${lk['trigger']:.2f}; take-profit locked at ${lk['tp']:.2f} until reached")
    return st.get("r3lock")


def regime_signal(r: dict | None, row: dict, lock: dict | None = None) -> tuple[str, dict]:
    """3-Regime state -> (signal code, row for the entry with the LOCKED 3-Regime climax as take-profit)."""
    if not r or r.get("error") or not r["state"].startswith("ACTIVE"):
        return "WAIT", row
    call = r["state"] == "ACTIVE CALL EXECUTION"
    if lock and lock["side"] == ("call" if call else "put"):
        if lock["status"] != "ACTIVE":
            return "WAIT", row   # take-profit reached: no new entry until the next trigger
        r = dict(r, **{f"{lock['side']}_tp": lock["tp"]})
    md = (f"🟢 **3-Regime ACTIVE CALL** *(> ${r['call_trigger']:.2f})*<br>↳ *Take Profit @ **${r['call_tp']:.2f}***"
          if call else f"🔴 **3-Regime ACTIVE PUT** *(< ${r['put_trigger']:.2f})*<br>↳ *Take Profit @ **${r['put_tp']:.2f}***")
    return ("BUY_CALL" if call else "BUY_PUT"), dict(row, call_tp=r["call_tp"], put_tp=r["put_tp"], action_md=md, r3=True)


def provisional_row(sym: str, st: dict, now: datetime, spot: float, bars: list[dict], daily: dict, chain: list[dict],
                    anchor: dict, forming: dict) -> None:
    """9:30-9:35, before today's first 5-min candle closes (user, Dec 23 2026: DMX state and Algorithmic Action
    appeared only after 9:35; wants every table up at 9:30): the engine reads the candle still forming (updated with
    the live spot) for DISPLAY ONLY. Nothing locks, logs, alerts or trades on it: no update_locks / track_locks /
    momentum / regime lock / entry; a Buy reading is shown as Wait with the engine's lean (`prov_signal` keeps it)."""
    fc = {**forming, "high": max(forming["high"], spot), "low": min(forming["low"], spot), "close": spot}
    allb = bars + [fc]
    vwap = ta.session_vwap(allb, now.date())
    if vwap is None:
        return
    item = {
        "ticker": sym, "prior_close": daily["prior_close"], "live_spot": spot,
        "session_high": fc["high"], "session_low": fc["low"], "vwap": vwap, "atr_5": daily["atr_5"],
        "bars": [{k: b[k] for k in ("high", "low", "close", "volume")} for b in allb],
        "options_chain": chain, "prior_action": None, "exhaustion_spot": None, "active_position_side": None,
        "locked_call_trigger": None, "locked_put_trigger": None,
        "minutes_left": _mins_to_close(now),
        "vol_pace_30m": None, "iv_atm": remaining_iv(st, now), "catalyst_mult": catalyst_mult(st, now)[0], "mom_30m": None,
    }
    row = eng.evaluate_ticker_row(item, anchor)
    row["provisional"] = True
    row["prov_signal"] = row["signal_code"]
    if row["signal_code"] != "WAIT":
        row["signal_code"] = "WAIT"   # not actionable before the first completed candle
    st["row"] = row
    st["bars"] = bars
    st["forming"] = forming
    st["chain"] = chain


def step(sym: str, st: dict, now: datetime, spot: float, bars: list[dict], daily: dict,
         chain: list[dict], broker, say, forming: dict | None = None, momentum: bool | None = None) -> None:
    anchor = report.anchor_now(now)
    if st["regime"] != anchor["regime"]:
        if st["regime"] is not None:
            # user's rule: a lock ends only on a technical reversal, at its climax, or when it fires;
            # the anchor flip (11:00 / 15:30) no longer clears it
            kept = [f"{side} {st[side + '_lock']['price']:.2f}" for side in ("call", "put") if st[side + "_lock"]]
            say(sym, "ANCHOR", f"anchor flip -> {anchor['regime']}; trigger locks kept"
                + (f" ({', '.join(kept)})" if kept else ""))
        st["regime"] = anchor["regime"]

    today = [b for b in bars if b["t"].date() == now.date()]
    if not today and now.time() >= ex.MARKET_OPEN:
        if forming and forming["t"].date() == now.date():
            st["prov_src"] = "candle"
            provisional_row(sym, st, now, spot, bars, daily, chain, anchor, forming)
        elif len(bars) >= MIN_BARS and now.time() < QUOTE_CANDLE_UNTIL:
            # Robinhood has not returned today's first candle yet (user, Dec 28 2026: rows still came late): build it
            # from the live quotes seen since 9:30 (no volume), display only, until a real candle arrives.
            qc = st.get("qcandle")
            if not qc or qc["t"].date() != now.date():
                qc = st["qcandle"] = {"t": datetime.combine(now.date(), ex.MARKET_OPEN, tzinfo=now.tzinfo),
                                      "open": spot, "high": spot, "low": spot, "close": spot, "volume": 1.0}   # token volume: VWAP = typical price
            qc.update(high=max(qc["high"], spot), low=min(qc["low"], spot), close=spot)
            st["prov_src"] = "quotes"
            provisional_row(sym, st, now, spot, bars, daily, chain, anchor, qc)
            st["forming"] = None   # no real volume yet
        return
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
        # REMAINING-DAY RANGE inputs (user's rule): minutes to the close, last 30 min volume pace, 30-min momentum
        "minutes_left": _mins_to_close(now),
        "vol_pace_30m": vp.recent_pace(st.get("hist_h"), today, now.date()),
        "iv_atm": remaining_iv(st, now),
        "catalyst_mult": catalyst_mult(st, now)[0],
        "mom_30m": (spot - today[max(0, len(today) - 6)].get("open", today[max(0, len(today) - 6)]["close"])) / daily["atr_5"] if daily["atr_5"] else None,
    }
    row = eng.evaluate_ticker_row(item, anchor)
    row["vol_pace_30m"] = item["vol_pace_30m"]   # for the report's remaining-range tailwinds (display only)
    st["row"] = row
    log_range(sym, st, now, spot, today[-1], item, row, anchor)
    st["bars"] = bars          # completed 5-min candles, for the supply / demand zone column
    st["chain"] = chain        # latest option chain rows, for the gamma levels table under the spot
    st["forming"] = forming    # the 5-min candle still forming: volume since open counts it (user: volume came late)
    update_locks(st, now, spot, today[-1], vwap, row["dmx"], row, say, sym)
    track_locks(st, now, spot, row["signal_code"], say, sym)
    if getattr(broker, "momentum", False) if momentum is None else momentum:
        momentum_step(st, now, spot, bars, forming, row, say, sym)

    st["regime3"] = regime_reading(sym, st, now, spot, bars, daily, row)
    use_r3 = getattr(broker, "engine", "take_action") == "regime"
    lock = regime_track(st, st["regime3"], spot, now, say if use_r3 else None, sym)
    sig = row["signal_code"]
    if use_r3:
        # user's 3-Regime engine drives entries (paper / report only); the main engine is commentary
        sig, row = regime_signal(st["regime3"], row, lock)
        if sig != st["last_sig"]:
            st["last_sig"] = sig
            r3 = st["regime3"] or {}
            say(sym, "ACTION", plain(row["action_md"]) if sig != "WAIT" else
                f"3-Regime {r3.get('state', 'Wait')}" + (f": {r3['why']}" if r3.get("why") else ""), signal=sig)
    elif sig != st["last_sig"]:
        st["last_sig"] = sig
        say(sym, "ACTION", plain(row["action_md"]), signal=sig, dmx=row["dmx"], gamma=row["gamma"])

    if st.get("pending"):  # live order or approval in flight for this ticker
        return

    # exits: Parabolic Climax, or the entry-time hold limit. Exit Fast is commentary only.
    if pos and pos.get("kind") == "stock":
        reason = stock_exit_reason(pos, spot, now)
        if reason:
            broker.exit(sym, st, pos, reason, spot, now)
        if st["position"] or st.get("pending"):
            return
        pos = None
    if pos and pos.get("working"):  # paper climax sell order resting (up to 60 s)
        broker.work(sym, st, pos, spot, now)
        return
    if pos and pos.get("ext"):  # 3-Regime: take-profit reached, 2-minute extension running
        regime_extension(sym, st, pos, spot, now, broker, say)
        return
    if pos:
        reason = None
        stop_pct = getattr(broker, "stop_loss_pct", STOP_LOSS_PCT)
        stop_bid = round(pos["entry_fill"] * (1 - stop_pct), 2)
        try:
            bid = ex.get_option_quote(pos["opt"]["id"])["bid"]
        except Exception:
            bid = None  # no quote this poll: stop loss checked again next poll
        pos["last_bid"] = bid
        if ((pos["side"] == "call" and spot >= pos["tp"]) or (pos["side"] == "put" and spot <= pos["tp"])) \
                and getattr(broker, "engine", "take_action") == "regime" and _nt(now) < ABANDON:
            # user's 3-Regime rule: hold 2 more minutes; the take-profit (or stop) value is the floor
            floor = max(bid or 0.0, stop_bid)
            pos["ext"] = {"until": now + timedelta(seconds=R3_EXTENSION_S), "floor": floor, "spot": spot}
            say(sym, "CLIMAX HOLD", f"take-profit {pos['tp']:.2f} reached (spot {spot:.2f}): holding 2 min until "
                f"{pos['ext']['until']:%H:%M:%S}; sold sooner if the option bid falls under {floor:.2f} (take-profit value)")
            return
        tier_before = pos.get("tier")
        early = r3_early_tier(pos, bid, now)
        if pos.get("tier") is not None and pos.get("tier") != tier_before:
            lvl = "break even" if not pos["tier"] else "+%d%%" % round(pos["tier"] * 100)
            say(sym, "PROFIT FLOOR", f"climax not reached by 09:50: option bid {bid:.2f} -> floor {lvl} "
                f"({pos['entry_fill'] * (1 + pos['tier']):.2f})")
        if (pos["side"] == "call" and spot >= pos["tp"]) or (pos["side"] == "put" and spot <= pos["tp"]):
            reason = "PARABOLIC_CLIMAX_TP"
        elif early:
            if getattr(broker, "live", False):   # live: sell from the bid down as soon as the floor breaks
                say(sym, "PROFIT FLOOR", f"option bid {bid:.2f} fell under the floor {early[1]:.2f}; selling")
                broker.exit(sym, st, pos, early[0], spot, now)
            elif _sim_exit(pos, early[0], spot, now, getattr(broker, "qty", pos.get("qty", 1)), say, price=early[1]):
                st["position"] = None
            return
        elif bid is not None and bid <= stop_bid:
            reason = f"STOP_LOSS_{int(round(stop_pct * 100))}PCT"
            say(sym, "STOP LOSS", f"option bid {bid:.2f} <= {stop_bid:.2f} ({int(round(stop_pct * 100))}% below entry "
                f"{pos['entry_fill']:.2f})")
        elif pos["max_hold"] is not None and (now - pos["entry_at"]).total_seconds() >= pos["max_hold"]:
            reason = f"TIME_LIMIT_{pos['max_hold'] // 60}MIN"
        elif _nt(now) >= ABANDON:
            reason = "SAFETY_CLOSE_3:57"
        elif sig == "EXIT_FAST" and not pos.get("exit_fast_noted"):
            pos["exit_fast_noted"] = True
            held = int((now - pos["entry_at"]).total_seconds())
            say(sym, "HOLDING", f"Exit Fast signal at {held // 60}:{held % 60:02d} noted; still holding for "
                f"Parabolic Climax {pos['tp']:.2f}" + (f" or {pos['max_hold'] // 60}-min limit" if pos["max_hold"] else ""))
        if reason:
            broker.exit(sym, st, pos, reason, spot, now)
            if st["position"] or st.get("pending"):
                return

    # entries
    if sig not in ENTRY_SIGNALS or st["position"]:
        return
    if getattr(broker, "stock", False) and sig not in STOCK_SIGNALS:
        note = (sig, "stock")
        if st["last_note"] != note:
            st["last_note"] = note
            say(sym, "SIGNAL", f"{sig}: stock mode buys on call signals only; commentary")
        return
    side = ENTRY_SIGNALS[sig]
    blocked = None
    if st["latch_until"] and now < st["latch_until"]:
        left = int((st["latch_until"] - now).total_seconds())
        blocked = f"holding prior action {st['latch_sig']} ({left // 60}:{left % 60:02d} left)"
    elif window_block(now, getattr(broker, "stock", False)):
        blocked = window_block(now, getattr(broker, "stock", False))
    else:
        blocked = broker.entry_block(sym)
    if blocked:
        note = (sig, blocked.split(" (")[0])
        if st["last_note"] != note:
            st["last_note"] = note
            say(sym, "SIGNAL", f"{sig} not taken: {blocked}")
        return
    broker.enter(sym, st, side, sig, row, spot, now)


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
    if st.get("pending"):
        action = f"PENDING {st['pending']} | {action}"
    return (f"{sym:<5} {r['live_spot']:>9.2f} | DMX {d['dmx_score']:+4d} {d['dmx_tier']:<6} | ADX {d['adx_status']} | "
            f"Vol {d['vol_level']}/{d['vol_trend']} | {g['gamma_state']} 0G {g['zero_gamma_level']:.2f} "
            f"({g['distance_pct']:+.2f}%) | C>{r['call_trigger']:.2f}{lock('call')} P<{r['put_trigger']:.2f}{lock('put')} "
            f"TP {r['call_tp']:.2f}/{r['put_tp']:.2f} | {action}")


def hold_text(now: datetime, stock: bool = False) -> str:
    """The holding rule that applies to an entry made now (user's rules, not the engine's HOLDING_PERIODS)."""
    if stock:
        h = stock_hold(now)
        win = f" (buys {window_text(True)})"
        if h["close_at"]:
            return f"stock{win}: entered after 15:30, sold at {STOCK_CLOSE:%H:%M}; stop -5%"
        if h["min_hold"]:
            return f"stock{win}: {h['min_hold'] // 60}-{h['max_hold'] // 60} min (Climax after {h['min_hold'] // 60}); stop -5%"
        return f"stock{win}: Parabolic Climax or {h['max_hold'] // 60} min; stop -5%"
    return (f"options (buys {window_text(False)}, 0DTE not after {ZERO_DTE_BUY_END:%H:%M}; all sold by 15:58): Parabolic Climax or "
            f"{max_hold_seconds(now) // 60} min; stop -30% on the option")


def _mtime(path: str) -> float | None:
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


SESSION_PAGE = "session_report.html"   # paper / live sessions' own page; logs/report.html is the --report window's


def session_report_target(path: str, own_mtime: float | None = None, fresh_s: float = 120.0) -> str:
    """Where a paper / live session writes its page (user, Dec 30 2026: "why is report showing my live page"): ALWAYS
    its own logs/session_report.html, never the --report window's report.html (it used to take report.html over
    whenever no --report window had written it in the last 2 min)."""
    if os.path.basename(path) == "report.html":
        return os.path.join(os.path.dirname(path) or ".", SESSION_PAGE)
    return path


def hold_now(now: datetime, kind: str, r3: bool = False) -> str:
    """SHORT holding period in force for an entry made NOW (shown under a met trigger in the report; the user
    asked for it short: stops and profit floors are in the page footer, not here)."""
    if kind == "stock":
        h = stock_hold(now)
        return ("stk to %s" % f"{STOCK_CLOSE:%H:%M}" if h["close_at"] else
                f"stk {h['min_hold'] // 60}-{h['max_hold'] // 60}m" if h["min_hold"] else f"stk {h['max_hold'] // 60}m")
    if r3:
        m = r3_max_hold(now)
        return f"opt TP+2m, {m // 60}m max" if m else "opt TP+2m"
    return f"opt {max_hold_seconds(now) // 60}m"


POSITIONS_FILE = "positions.json"   # the trading session's open positions, for the --report window
POSITIONS_FRESH_S = 120             # older than this = the session is not running: not shown


def position_lines(pos: dict, now: datetime, spot: float | None, stop_pct: float = STOP_LOSS_PCT) -> list[str]:
    """Plain-text management lines for one open position (report's Management Action column)."""
    e, qty = pos["entry_fill"], pos.get("qty", 1)
    if pos.get("kind") == "stock":
        pct = (spot / e - 1) * 100 if spot and e else 0.0
        lines = [f"HOLDING {pos['contract']} @ ${e:.2f} since {pos['entry_at']:%H:%M}"
                 + (f" · now ${spot:.2f} ({pct:+.2f}%)" if spot else "")]
        lv = [f"TP ${pos['tp']:.2f}"]
        if pos.get("stop"):
            lv.append(f"stop ${pos['stop']:.2f} (-{pos.get('stop_pct', STOCK_STOP_LOSS_PCT) * 100:g}%)")
        if pos.get("tier") is not None:
            lv.append(f"floor ${e + pos['tier'] * (pos['tp'] - e):.2f} ({int(round(pos['tier'] * 100))}% of the way)")
        lines.append(" · ".join(lv))
        if pos.get("close_at"):
            lines.append(f"sold at {pos['close_at']:%H:%M}")
        elif pos.get("max_hold"):
            end = pos["entry_at"] + timedelta(seconds=pos["max_hold"])
            lines.append((f"TP counts after {pos['min_hold'] // 60} min · " if pos.get("min_hold") else "")
                         + f"out by {end:%H:%M}")
        return lines
    bid = pos.get("last_bid")
    lines = [f"HOLDING {qty} {pos['contract']} @ ${e:.2f} since {pos['entry_at']:%H:%M}"
             + (f" · bid ${bid:.2f} ({(bid / e - 1) * 100:+.0f}%)" if bid is not None and e else "")]
    if pos.get("ext"):
        x = pos["ext"]
        lines.append(f"TP reached: holding until {x['until']:%H:%M:%S}, sold if the bid falls under ${x['floor']:.2f}")
        return lines
    lv = [f"TP at spot ${pos['tp']:.2f}", f"stop bid ${round(e * (1 - stop_pct), 2):.2f} (-{stop_pct * 100:g}%)"]
    if pos.get("tier") is not None:
        lv.append(f"floor bid ${e * (1 + pos['tier']):.2f} "
                  f"({'break even' if not pos['tier'] else '+%d%%' % round(pos['tier'] * 100)})")
    lines.append(" · ".join(lv))
    lines.append(f"out by {pos['entry_at'] + timedelta(seconds=pos['max_hold']):%H:%M}" if pos.get("max_hold")
                 else "no time limit · sold by 15:57")
    return lines


def _session_positions(tickers, states, now, stop_pct) -> dict:
    out = {}
    for sym in tickers:
        st = states.get(sym) or {}
        if st.get("position"):
            out[sym] = position_lines(st["position"], now, (st.get("row") or {}).get("live_spot"), stop_pct)
        elif st.get("pending"):
            out[sym] = [f"order / approval pending ({st['pending']})"]
    return out


def write_positions(path: str, tickers, states, now: datetime, stop_pct: float = STOP_LOSS_PCT) -> None:
    """Every poll the trading session writes its open positions for the --report window. Never raises."""
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"t": now.isoformat(), "positions": _session_positions(tickers, states, now, stop_pct)}, f)
        os.replace(tmp, path)
    except Exception:
        pass


def load_positions(path: str, now: datetime) -> dict:
    """The trading session's open positions if it wrote them in the last POSITIONS_FRESH_S, else {}."""
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        age = (now - datetime.fromisoformat(d["t"])).total_seconds()
        return d.get("positions") or {} if 0 <= age <= POSITIONS_FRESH_S else {}
    except Exception:
        return {}


def write_report_page(path: str, tickers: list[str], states: dict, now: datetime, mode: str,
                      pre: dict | None = None, stock: bool = False, refresh_s: float = 300.0,
                      positions: dict | None = None, stop_pct: float = STOP_LOSS_PCT) -> str:
    """Write the three-section HTML report (take_action_report.py). Never raises: a report problem
    must not stop a trading session."""
    text = hold_text(now, stock) if stock else f"{hold_text(now)} | {hold_text(now, True)}"
    kinds = ("stock",) if stock else ("options", "stock") if mode.startswith("report") else ("options",)
    holds = {k: " · ".join(hold_now(now, x, k == "r3") for x in kinds) for k in ("ta", "r3")}
    try:   # Management Action column: this session's positions, or (report window) the trading session's file
        pos = positions if positions is not None else _session_positions(tickers, states, now, stop_pct)
        for sym in tickers:
            if sym in states:
                states[sym]["mgmt_pos"] = pos.get(sym)
    except Exception:
        pass
    try:
        trackers = fetch_trackers(now)
    except Exception:
        trackers = None
    for keep in (lambda: save_flow(states, now, "report" if mode.startswith("report") else "session"),
                 lambda: save_pins(states, now)):
        try:
            keep()
        except Exception as e:
            _report_error(path, now, f"saving flow / pins failed: {e}\n{traceback.format_exc()}")
    try:
        page = report.render_html(tickers, states, now, mode, pre, text, int(refresh_s), holds=holds, trackers=trackers)
        for err in report.RENDER_ERRORS:
            _report_error(path, now, err)
    except Exception as e:
        tb = traceback.format_exc()
        _report_error(path, now, f"page could not be built: {e}\n{tb}")
        page = report.error_page(now, tb, refresh_s)
    try:
        return report.write_report(path, page)
    except Exception as e:
        ex._log(f"report not written: {e}")
        return ""


_ERR_SEEN: dict = {}


def _report_error(path: str, now: datetime, err: str) -> None:
    """Console line + logs/report_errors.txt with the full traceback; the same error is written once per
    10 minutes so the file stays readable. Never raises."""
    try:
        key = err.splitlines()[0] + (err.strip().splitlines()[-1] if err.strip() else "")
        if now.timestamp() - _ERR_SEEN.get(key, 0.0) < 600:
            return
        _ERR_SEEN[key] = now.timestamp()
        ex._log(f"REPORT ERROR {now:%H:%M:%S}: {err.strip().splitlines()[0]} | {err.strip().splitlines()[-1]}")
        with open(os.path.join(os.path.dirname(os.path.abspath(path)), "report_errors.txt"), "a", encoding="utf-8") as f:
            f.write(f"===== {now:%Y-%m-%d %H:%M:%S} ET\n{err.rstrip()}\n")
    except Exception:
        pass


# ---------------------------------------------------------------- brokers

class PaperBroker:
    """Simulated fills; never calls Robinhood order functions."""
    live = False
    momentum = True   # 1-minute momentum trigger + kill rule (user's request: report + paper first)

    def __init__(self, qty: int, nearest: bool, say):
        self.qty, self.nearest, self.say = qty, nearest, say
        self.trades: list[dict] = []

    def entry_block(self, sym: str | None = None) -> str | None:
        return None

    def enter(self, sym, st, side, sig, row, spot, now) -> None:
        trade = _sim_enter(sym, side, sig, row, spot, now, self.qty, self.nearest, self.say)
        if trade:
            self.trades.append(trade)
            _on_entered(st, trade, sig, side, now)

    def exit(self, sym, st, pos, reason, spot, now) -> None:
        if reason == "PARABOLIC_CLIMAX_TP":
            try:
                q = ex.get_option_quote(pos["opt"]["id"])
            except Exception as e:
                self.say(sym, "DATA", f"climax: no option quote ({e}); retrying")
                return
            limit = ex.climax_sell_price(q["bid"], q["ask"], ticks=pos["opt"].get("ticks"))
            pos["working"] = {"limit": limit, "until": now + timedelta(seconds=ex.CLIMAX_WAIT_S), "spot": spot}
            self.say(sym, "CLIMAX SELL", f"Parabolic Climax {pos['tp']:.2f} reached (spot {spot:.2f}): sell limit "
                     f"{limit:.2f} = midpoint {(q['bid'] + q['ask']) / 2:.2f} + 10% of spread to ask {q['ask']:.2f}; "
                     f"up to {ex.CLIMAX_WAIT_S}s, then midpoint")
            return
        if _sim_exit(pos, reason, spot, now, self.qty, self.say):
            st["position"] = None

    def work(self, sym, st, pos, spot, now) -> None:
        """Simulated resting climax order: fills if the bid reaches the limit, else at the midpoint after 60 s."""
        w = pos["working"]
        try:
            q = ex.get_option_quote(pos["opt"]["id"])
        except Exception:
            q = None
        if q and q["bid"] >= w["limit"]:
            price, reason = w["limit"], "PARABOLIC_CLIMAX_TP"
        elif now >= w["until"]:
            if not q:
                return
            price, reason = ex.mid_sell_price(q["bid"], q["ask"], pos["opt"].get("ticks")), "PARABOLIC_CLIMAX_TP_MID"
        else:
            return
        if _sim_exit(pos, reason, spot, now, self.qty, self.say, price=price):
            st["position"] = None

    def poll(self, states: dict) -> None:
        pass

    def busy(self) -> bool:
        return False

    def shutdown(self, states: dict) -> None:
        for t in self.trades:
            if t["state"] == "HOLDING":
                t["state"] = "UNCLOSED"


class StockPaperBroker(PaperBroker):
    """Simulated SHARE trades on call signals: buy at the ask, sell at the bid. No orders."""
    stock = True

    def enter(self, sym, st, side, sig, row, spot, now) -> None:
        try:
            q = ex.get_stock_quote(sym)
        except Exception as e:
            self.say(sym, "NO ENTRY", f"{sig} at {spot:.2f} but no stock quote: {e}")
            return
        h, tp = stock_hold(now), row["call_tp"]
        pct = getattr(self, "stock_stop_pct", STOCK_STOP_LOSS_PCT)
        stop = round(q["ask"] * (1 - pct), 2)
        trade = {"ticker": sym, "action": sig, "side": "call", "kind": "stock", "contract": f"{self.qty} sh {sym}",
                 "entry_spot": spot, "entry_at": now, "entry_fill": q["ask"], "entry_limit": q["ask"], "tp": tp,
                 "state": "HOLDING", "fails": 0, "qty": self.qty, "stop": stop, "stop_pct": pct, **h,
                 "tiers": True}   # profit tiers (paper and live)
        self.say(sym, "ENTRY (SIM)", f"{plain(row['action_md'])} -> would BUY {self.qty} share(s) at ask {q['ask']:.2f} "
                 f"(bid {q['bid']:.2f}) | exit: {stock_plan(h, tp)}; stop loss {stop:.2f} (-{pct * 100:g}%); "
                 f"profit tiers (10 / 30 / 50 / 75 / 90% of the way to the take-profit) from 09:50 if bought before 10:00 "
                 f"and 15:30-15:57 | cost ${q['ask'] * self.qty:,.2f}",
                 bid=q["bid"], ask=q["ask"], tp=tp)
        self.trades.append(trade)
        _on_entered(st, trade, sig, "call", now)

    def exit(self, sym, st, pos, reason, spot, now) -> None:
        try:
            bid = ex.get_stock_quote(sym)["bid"]
        except Exception as e:
            self.say(sym, "DATA", f"{reason}: no stock quote ({e}); retrying")
            return
        held = int((now - pos["entry_at"]).total_seconds())
        pnl = (bid - pos["entry_fill"]) * pos["qty"]
        pos.update(state="CLOSED", exit_reason=reason, exit_spot=spot, exit_fill=bid, exit_limit=bid, held_s=held,
                   pnl=pnl)
        st["position"] = None
        self.say(sym, "EXIT (SIM)", f"{reason} | after {held // 60}:{held % 60:02d} -> would SELL {pos['qty']} share(s) "
                 f"at bid {bid:.2f} (bought {pos['entry_fill']:.2f}) | P&L {pnl:+,.2f}", reason=reason, pnl=round(pnl, 2))


class ReportBroker(PaperBroker):
    """Report-only: the engine runs exactly as in a session, but nothing is ever entered."""
    def entry_block(self, sym: str | None = None) -> str | None:
        return "report only (no trading)"

    def enter(self, *a, **k) -> None:  # never reached: entry_block always blocks
        raise RuntimeError("ReportBroker never enters trades")


class LiveBroker:
    """Real Robinhood orders. Every entry needs Approve on the phone; exits are automatic."""
    live = True
    momentum = False  # live keeps the 5-min candle lock rules until the user approves the 1-min rule
    mult = 100   # option contract multiplier (1 for shares)

    def __init__(self, approver, qty: int, nearest: bool, say, max_trades: int = 3,
                 max_daily_loss: float = 100.0, approval_timeout: float = 60.0, pool=None,
                 max_per_ticker: int | None = None, max_open: int | None = None):
        self.approver, self.qty, self.nearest, self.say = approver, qty, nearest, say
        # PER-TICKER LIMIT (user, Dec 30 2026: hold all 3 stocks, one position each at a time, each bought + sold up
        # to 3x a day): filled entries per ticker; None = only the session total applies (old behaviour)
        self.max_per_ticker, self.ticker_entries = max_per_ticker, {}
        # ONE AT A TIME (user, Dec 30 2026: "It cannot hold more than 1 ticker at a time. It must sell first"): at most
        # max_open tickers held or waiting for approval at once; None = no cap (old behaviour)
        self.max_open, self.open_syms = max_open, set()
        self.max_trades, self.max_daily_loss, self.approval_timeout = max_trades, max_daily_loss, approval_timeout
        self.pool = pool or ThreadPoolExecutor(max_workers=4)
        self.futures: dict[str, tuple] = {}
        self.trades: list[dict] = []
        self.entries_today = 0
        self.reserved = 0
        self.realized = 0.0
        self.stopped: str | None = None
        self.alerted: set = set()

    def _phone(self, title: str, msg: str, priority: int = 3, tags=None) -> None:
        try:
            self.approver.notify(title, msg, priority=priority, tags=tags)
        except Exception as e:
            self.say("-", "PHONE", f"notification failed: {e}")

    # ---- limits
    def entry_block(self, sym: str | None = None) -> str | None:
        if self.stopped:
            return f"live trading stopped ({self.stopped})"
        if self.entries_today + self.reserved >= self.max_trades:
            return f"daily trade limit {self.max_trades} reached"
        if sym and self.max_per_ticker and self.ticker_entries.get(sym, 0) >= self.max_per_ticker:
            return f"{sym} daily limit {self.max_per_ticker} trades reached"
        if self.max_open:
            busy = set(self.open_syms) | {k for k, v in self.futures.items() if v[0] == "entry"}
            busy.discard(sym)
            if len(busy) >= self.max_open:
                return (f"holding {', '.join(sorted(busy))}: max {self.max_open} position at a time, "
                        f"sell first" if self.max_open == 1 else f"max {self.max_open} positions at a time")
        if self.realized <= -self.max_daily_loss:
            return f"daily loss limit ${self.max_daily_loss:,.0f} reached (est. {self.realized:+,.2f})"
        return None

    def _tk(self, sym) -> str:
        return f" ({sym} {self.ticker_entries.get(sym, 0)}/{self.max_per_ticker})" if self.max_per_ticker else ""

    def busy(self) -> bool:
        return bool(self.futures)

    # ---- entry: stage, ask the phone, then send (in a worker thread)
    def enter(self, sym, st, side, sig, row, spot, now) -> None:
        try:
            opt = ex.find_0dte_atm_option(sym, side, spot, nearest=self.nearest,
                                          target_strike=target_strike(spot, side))
        except Exception as e:
            self.say(sym, "NO ENTRY", f"{sig} at {spot:.2f} but no usable contract: {e}")
            _on_skipped(st, sig, side, now)
            return
        if zero_dte_block(opt, now):
            self.say(sym, "NO ENTRY", f"{sig}: {zero_dte_block(opt, now)} ({opt['expiration']})")
            _on_skipped(st, sig, side, now)
            return
        limit = opt["mid"]  # user's rule: fill only at the midpoint
        cost = limit * 100 * self.qty
        try:
            bp = ex._price(ex.rh.profiles.load_account_profile(**ex._acct()).get("buying_power"))
        except Exception:
            bp = None
        if bp is not None and cost > bp:
            self.say(sym, "NO ENTRY", f"{sig}: cost ${cost:,.2f} exceeds buying power ${bp:,.2f}")
            _on_skipped(st, sig, side, now)
            return
        tp = row["call_tp"] if side == "call" else row["put_tp"]
        r3 = bool(row.get("r3"))   # 3-Regime entry: its own time limits, 2-min extension, early profit floors
        max_hold = r3_max_hold(now) if r3 else max_hold_seconds(now)
        contract = f"{opt['expiration']} ${opt['strike']:g} {side.upper()}"
        spct = getattr(self, 'stop_loss_pct', STOP_LOSS_PCT)
        if r3:
            plan = (f"take-profit {tp:.2f} (locked at the trigger), then held 2 min more; stop loss at option bid "
                    f"{limit * (1 - spct):.2f} (-{int(round(spct * 100))}%); "
                    + (f"time limit {max_hold // 60} min" if max_hold else
                       "no time limit" + ("; from 09:50 profit floors at break even/30/50/75/90%"
                                          if now.time() < R3_EARLY_END else "; sold by 15:58")))
        else:
            plan = None
        title = f"{sym} {sig.replace('_', ' ')}: approve live order?"
        msg = (f"BUY {self.qty} {contract} at limit ${limit:.2f} (midpoint of bid {opt['bid']:.2f} / ask "
               f"{opt['ask']:.2f}), max cost ${cost:,.2f}.\n"
               + (f"Spot {spot:.2f}. 3-Regime exits automatically: {plan}.\n" if r3 else
                  f"Spot {spot:.2f}. Exits automatically at Parabolic Climax {tp:.2f}, stop loss at option bid "
                  f"{limit * (1 - spct):.2f} (-{int(round(spct * 100))}%), or after {max_hold // 60} min.\n")
               + f"Today: {self.entries_today}/{self.max_trades} trades{self._tk(sym)}, est. P&L {self.realized:+,.2f}.")
        self.say(sym, "APPROVAL", f"sent to phone: BUY {self.qty} {contract} limit ${limit:.2f}, max ${cost:,.2f} "
                 f"(expires {int(self.approval_timeout)}s)")
        self.reserved += 1
        st["pending"] = "approval"
        ctx = {"sig": sig, "side": side, "opt": opt, "limit": limit, "tp": tp, "max_hold": max_hold,
               "contract": contract, "spot": spot, "staged_at": now}
        if r3:
            ctx.update(plan=plan, extra={"r3": True})
        self.futures[sym] = ("entry", self.pool.submit(self._entry_job, sym, ctx, title, msg), ctx)

    def _entry_job(self, sym: str, ctx: dict, title: str, msg: str) -> dict:
        decision = self.approver.request(title, msg, timeout_s=self.approval_timeout)
        if decision != "APPROVED":
            return {"status": decision}
        now = ex._now()
        if self.stopped:
            return {"status": "STOPPED"}
        if not ex.market_open(now) or window_block(now, False) or zero_dte_block(ctx["opt"], now):
            return {"status": "OUTSIDE_ENTRY_WINDOW"}
        opt = ctx["opt"]  # always the approved midpoint limit: never pays more than you approved
        order = ex.rh.orders.order_buy_option_limit(**ex._acct(),
            positionEffect="open", creditOrDebit="debit", price=ctx["limit"], symbol=sym,
            quantity=self.qty, expirationDate=opt["expiration"], strike=opt["strike"],
            optionType=opt["type"], timeInForce="gfd")
        oid = ex._check_submitted(order, "Entry")
        info = ex.wait_for_order(oid, ex.ENTRY_FILL_TIMEOUT_S)
        if info.get("state") != "filled":
            info = ex.cancel_and_settle(oid)
        held = ex._filled_qty(info)
        return {"status": "FILLED" if held else "NOT_FILLED", "held": held, "order_id": oid, "at": ex._now()}

    # ---- exit: automatic, re-priced until filled (in a worker thread)
    def exit(self, sym, st, pos, reason, spot, now) -> None:
        st["pending"] = "exit"
        self.futures[sym] = ("exit", self.pool.submit(self._exit_job, pos, reason), {"reason": reason, "spot": spot})

    def work(self, sym, st, pos, spot, now) -> None:
        pass  # live climax orders are worked inside the exit job

    def _exit_job(self, pos: dict, reason: str = "") -> dict:
        o = pos["opt"]
        if reason == "PARABOLIC_CLIMAX_TP":  # midpoint + 10% of spread for 60 s, then midpoint
            return ex.sell_to_close_climax(pos["ticker"], o["id"], o["expiration"], o["strike"], o["type"], pos["qty"])
        return ex.sell_to_close_with_retries(pos["ticker"], o["id"], o["expiration"], o["strike"], o["type"],
                                             pos["qty"], first_offset=0.02)

    # ---- apply finished jobs (main thread)
    def poll(self, states: dict) -> None:
        for cmd in self.approver.poll_commands():
            if cmd == "STOP" and not self.stopped:
                self.stop("STOP from phone", states)
        for sym, (kind, fut, ctx) in list(self.futures.items()):
            if not fut.done():
                continue
            del self.futures[sym]
            st = states[sym]
            st["pending"] = None
            now = ex._now()
            try:
                res = fut.result()
            except Exception as e:
                res = {"status": "ERROR", "error": str(e)}
            if kind == "entry":
                self._apply_entry(sym, st, ctx, res, now)
            else:
                self._apply_exit(sym, st, ctx, res, now)

    def _apply_entry(self, sym, st, ctx, res, now) -> None:
        self.reserved -= 1
        status = res.get("status")
        if status != "FILLED":
            detail = {"REJECTED": "rejected on phone", "TIMEOUT": "no answer, skipped",
                      "PRICE_MOVED": f"ask moved to {res.get('ask')} above approved limit {ctx['limit']:.2f}, not sent",
                      "NOT_FILLED": f"limit {ctx['limit']:.2f} not filled, cancelled",
                      "OUTSIDE_ENTRY_WINDOW": "approved too late (entry window closed), not sent",
                      "STOPPED": "session stopped, not sent"}.get(status, f"error: {res.get('error')}")
            self.say(sym, "NO ENTRY", f"{ctx['sig']} {ctx['contract']}: {detail}", status=status)
            if status in ("NOT_FILLED", "ERROR"):
                self._phone(f"{sym}: not entered", detail, priority=3)
            _on_skipped(st, ctx["sig"], ctx["side"], now)
            return
        self.entries_today += 1
        self.ticker_entries[sym] = self.ticker_entries.get(sym, 0) + 1
        self.open_syms.add(sym)
        trade = {"ticker": sym, "action": ctx["sig"], "side": ctx["side"], "opt": ctx["opt"],
                 "contract": ctx["contract"], "qty": res["held"], "entry_spot": ctx["spot"],
                 "entry_at": res["at"], "entry_fill": ctx["limit"], "entry_limit": ctx["limit"],
                 "tp": ctx["tp"], "max_hold": ctx["max_hold"], "state": "HOLDING", "fails": 0,
                 "entry_order_id": res["order_id"], **ctx.get("extra", {})}
        self.trades.append(trade)
        _on_entered(st, trade, ctx["sig"], ctx["side"], res["at"])
        plan = ctx.get("plan") or f"Parabolic Climax {ctx['tp']:.2f} or after {ctx['max_hold'] // 60} min"
        self.say(sym, "ENTRY (LIVE)", f"BOUGHT {res['held']} {ctx['contract']} at <= ${ctx['limit']:.2f} | exit: "
                 f"{plan} | order {res['order_id']}")
        self._phone(f"{sym}: bought {res['held']} {ctx['contract']}",
                    f"At <= ${ctx['limit']:.2f}. Auto-exit: {plan}.", tags=["white_check_mark"])
        if self.stopped:  # STOP arrived while this order was in flight: close it right away
            self.say(sym, "STOP", f"filled after stop ({self.stopped}); closing immediately")
            self.exit(sym, st, trade, "STOP", ctx["spot"], now)

    def _apply_exit(self, sym, st, ctx, res, now) -> None:
        pos = st["position"]
        if res.get("status") == "ERROR":
            self.say(sym, "ERROR", f"exit failed: {res.get('error')}; will retry")
            self._alert_open(sym, pos, f"exit error: {res.get('error')}")
            return
        sold, remaining = res["sold"], res["remaining"]
        sold_at = res.get("avg_limit") or res["last_limit"]
        pnl = (sold_at - pos["entry_limit"]) * self.mult * sold if sold else 0.0
        self.realized += pnl
        if remaining:
            pos["qty"] = remaining
            self.say(sym, "EXIT (LIVE)", f"{ctx['reason']}: sold {sold}, {remaining} STILL OPEN; retrying")
            self._alert_open(sym, pos, f"{remaining} contract(s) still open after exit attempts")
            return
        held = int((now - pos["entry_at"]).total_seconds())
        pos.update(state="CLOSED", exit_reason=ctx["reason"], exit_spot=ctx["spot"], exit_fill=sold_at,
                   exit_limit=sold_at, held_s=held, pnl=pnl, exit_order_ids=res["order_ids"])
        st["position"] = None
        self.open_syms.discard(sym)
        self.say(sym, "EXIT (LIVE)", f"{ctx['reason']} | SOLD {sold} {pos['contract']} at avg >= ${sold_at:.2f} "
                 f"after {held // 60}:{held % 60:02d} | est. P&L {pnl:+,.2f} | day {self.realized:+,.2f}")
        self._phone(f"{sym}: sold {pos['contract']}", f"{ctx['reason']}, est. P&L {pnl:+,.2f} (day {self.realized:+,.2f})",
                    tags=["moneybag"])
        if self.realized <= -self.max_daily_loss:
            self._phone("Daily loss limit reached", f"Est. {self.realized:+,.2f}. No new entries today.", priority=4)

    def _alert_open(self, sym, pos, why) -> None:
        self.stopped = self.stopped or f"{sym} position not closed"
        key = (sym, pos.get("entry_order_id"))
        if key not in self.alerted:
            self.alerted.add(key)
            self._phone(f"{sym}: POSITION STILL OPEN", f"{pos.get('contract')}: {why}. Retrying; check Robinhood. "
                        f"New entries stopped.", priority=5, tags=["warning"])

    def stop(self, why: str, states: dict) -> None:
        self.stopped = why
        self.say("-", "STOP", f"{why}: no new entries; closing positions this session opened")
        self._phone("Trading stopped", f"{why}. Closing open positions.", priority=4)
        now = ex._now()
        for sym, st in states.items():
            if st["position"] and not st.get("pending"):
                self.exit(sym, st, st["position"], "STOP", st["row"]["live_spot"] if st.get("row") else 0.0, now)

    def shutdown(self, states: dict) -> None:
        """Ctrl+C / end: finish in-flight jobs, then close anything still open (synchronously)."""
        self.stopped = self.stopped or "session ended"
        if self.futures:
            self.say("-", "STOP", "waiting for in-flight approvals/orders to finish (up to the approval timeout)")
        for sym, (kind, fut, ctx) in list(self.futures.items()):
            try:
                fut.result(timeout=self.approval_timeout + 60)
            except Exception:
                pass
        self.poll(states)
        for sym, st in states.items():
            pos = st["position"]
            if not pos:
                continue
            self.say(sym, "STOP", f"closing {pos['qty']} {pos['contract']} before exit")
            try:
                res = self._exit_job(pos)
                self._apply_exit(sym, st, {"reason": "SHUTDOWN", "spot": 0.0}, res, ex._now())
            except Exception as e:
                self._alert_open(sym, pos, f"shutdown close failed: {e}")
        self.pool.shutdown(wait=False)


class StockLiveBroker(LiveBroker):
    """Real SHARE orders on call signals. Every entry needs Approve on the phone; exits are automatic."""
    stock = True
    mult = 1

    def enter(self, sym, st, side, sig, row, spot, now) -> None:
        try:
            q = ex.get_stock_quote(sym)
        except Exception as e:
            self.say(sym, "NO ENTRY", f"{sig} at {spot:.2f} but no stock quote: {e}")
            _on_skipped(st, sig, side, now)
            return
        limit = q["ask"]   # marketable limit at the ask; never sent higher than this approved price
        cost = limit * self.qty
        try:
            bp = ex._price(ex.rh.profiles.load_account_profile(**ex._acct()).get("buying_power"))
        except Exception:
            bp = None
        if bp is not None and cost > bp:
            self.say(sym, "NO ENTRY", f"{sig}: cost ${cost:,.2f} exceeds buying power ${bp:,.2f}")
            _on_skipped(st, sig, side, now)
            return
        h, tp = stock_hold(now), row["call_tp"]
        pct = getattr(self, "stock_stop_pct", STOCK_STOP_LOSS_PCT)
        stop = round(limit * (1 - pct), 2)
        plan = (f"{stock_plan(h, tp)}; stop loss {stop:.2f} (-{pct * 100:g}%); profit floors at 10/30/50/75/90% "
                f"of the way to the take-profit (from 09:50 if bought before 10:00, and 15:30-15:57)")
        contract = f"{self.qty} sh {sym}"
        title = f"{sym} {sig.replace('_', ' ')}: approve live STOCK order?"
        msg = (f"BUY {self.qty} share(s) of {sym} at limit ${limit:.2f} (bid {q['bid']:.2f} / ask {q['ask']:.2f}), "
               f"max cost ${cost:,.2f}.\nSpot {spot:.2f}. Exits automatically: {plan}.\n"
               f"Today: {self.entries_today}/{self.max_trades} trades{self._tk(sym)}, est. P&L {self.realized:+,.2f}.")
        self.say(sym, "APPROVAL", f"sent to phone: BUY {contract} limit ${limit:.2f}, max ${cost:,.2f} "
                 f"(expires {int(self.approval_timeout)}s)")
        self.reserved += 1
        st["pending"] = "approval"
        ctx = {"sig": sig, "side": "call", "opt": None, "limit": limit, "tp": tp, "max_hold": h["max_hold"] or 0,
               "contract": contract, "spot": spot, "staged_at": now, "plan": plan,
               "extra": {"kind": "stock", "stop": stop, "stop_pct": pct, **h, "tiers": True}}
        self.futures[sym] = ("entry", self.pool.submit(self._entry_job, sym, ctx, title, msg), ctx)

    def _entry_job(self, sym: str, ctx: dict, title: str, msg: str) -> dict:
        decision = self.approver.request(title, msg, timeout_s=self.approval_timeout)
        if decision != "APPROVED":
            return {"status": decision}
        now = ex._now()
        if self.stopped:
            return {"status": "STOPPED"}
        if not ex.market_open(now) or window_block(now, True):
            return {"status": "OUTSIDE_ENTRY_WINDOW"}
        res = ex.buy_stock_limit(sym, self.qty, ctx["limit"])
        return {"status": "FILLED" if res["held"] else "NOT_FILLED", "held": res["held"],
                "order_id": res["order_id"], "at": ex._now()}

    def _exit_job(self, pos: dict, reason: str = "") -> dict:
        return ex.sell_stock_with_retries(pos["ticker"], pos["qty"])


# ---------------------------------------------------------------- session

def account_snapshot() -> dict:
    """Buying power and open option positions (read-only)."""
    profile = ex.rh.profiles.load_account_profile(**ex._acct()) or {}
    positions = ex.rh.options.get_open_option_positions(**ex._acct()) or []
    return {"buying_power": ex._price(profile.get("buying_power")),
            "open_option_positions": [{"symbol": p.get("chain_symbol"), "type": p.get("type"),
                                       "qty": p.get("quantity")} for p in positions if p]}


def run_take_action(tickers: list[str] | None = None, qty: int = 1, nearest: bool = True,
                    poll_s: float = 5.0, table_every_s: float = 300.0, log_dir: str = "logs",
                    out=print, live: bool = False, approver=None, max_trades: int = 3,
                    max_daily_loss: float = 100.0, approval_timeout: float = 60.0, live_pool=None,
                    stop_loss_pct: float = STOP_LOSS_PCT, stock: bool = False,
                    stock_stop_loss_pct: float = STOCK_STOP_LOSS_PCT, report_path: str | None = "",
                    engine: str = "take_action", max_per_ticker: int | None = None,
                    max_open: int | None = None) -> dict:
    if engine not in ("take_action", "regime"):
        raise ValueError(f"unknown engine {engine}")
    tickers = [t.upper() for t in (tickers or eng.WATCHLIST)]
    mode = ("live" if live else "paper") + ("_stock" if stock else "")
    if report_path == "":   # user, Dec 30 2026: report.html belongs to the --report window only
        report_path = os.path.join(log_dir, SESSION_PAGE)
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, f"{mode}_take_action_{ex._now():%Y-%m-%d}.jsonl")
    log_f = open(log_path, "a", encoding="utf-8")

    def say(sym: str, event: str, msg: str, **data) -> None:
        now = ex._now()
        out(f"{now:%H:%M:%S}  {sym:<5} {event:<12} {msg}")
        log_f.write(json.dumps({"ts": now.isoformat(), "ticker": sym, "event": event, "msg": msg, **data},
                               default=str) + "\n")
        log_f.flush()

    if live:
        if approver is None:
            raise RuntimeError("live mode needs a phone approver (NTFY_TOPIC / NTFY_REPLY_TOPIC)")
        broker = (StockLiveBroker if stock else LiveBroker)(approver, qty, nearest, say, max_trades, max_daily_loss,
                                                             approval_timeout, live_pool, max_per_ticker, max_open)
        broker.engine = engine   # user approved the 3-Regime engine for live (Dec 17 2026); phone approval unchanged
        say("-", "START", f"TAKE ACTION LIVE session: REAL orders, each entry needs Approve on your phone | "
            f"{', '.join(tickers)} | qty {qty} | max {max_trades} trades/day"
            + (f", {max_per_ticker} per ticker" if max_per_ticker else "")
            + (f", max {max_open} held at a time" if max_open else "") + " | stop after est. loss "
            f"${max_daily_loss:,.0f} | approval timeout {int(approval_timeout)}s | log {log_path}")
    else:
        broker = (StockPaperBroker if stock else PaperBroker)(qty, nearest, say)
        broker.engine = engine
        say("-", "START", f"TAKE ACTION PAPER session, no orders will be placed | {', '.join(tickers)} | qty {qty} | "
            f"{'nearest' if nearest else '0DTE'} expiry | log {log_path}")
    if engine == "regime":
        say("-", "ENGINE", "3-Regime engine drives entries: ACTIVE CALL when price breaks above the last "
            f"completed 5-min candle high with DMX >= +{rg.DMX_MIN}, ADX >= {rg.ADX_MIN:.0f} and expanding "
            "(puts mirror); take-profit = 85% of the regime's projected range. Backtest Sep-Dec 2026: right "
            "direction 15 min later ~52%")
    if stock:
        say("-", "STOCK", f"STOCK mode: buys {qty} share(s) on call signals only (put signals are commentary) | exits "
            f"by entry time: 09:30-10:00 Parabolic Climax or 30 min; 10:01-10:30 Climax or 15 min; 10:31-15:30 hold "
            f"3 min, then Climax, out at 6 min; after 15:30 sold at {STOCK_CLOSE:%H:%M} | stop loss when the share "
            f"price falls {stock_stop_loss_pct * 100:g}% below entry (any time)"
            + " | profit floors at 10/30/50/75/90% of the way to the take-profit: from 09:50 for "
              "shares bought 09:33-09:59, and 15:30-15:57 for any shares held")
    if engine == "regime" and not stock:
        exits = (f"exits (3-Regime): take-profit locked at the trigger, then held 2 min more (floor = take-profit value); "
                 f"time limit by entry: 10:00-11:01 15 min, 11:02-12:00 5 min, none 09:33-09:59 (from 09:50 profit "
                 f"floors at break even/30/50/75/90% of the option) or afternoon; stop loss when the option bid is "
                 f"{int(round(stop_loss_pct * 100))}% below entry; all sold by 15:58")
    elif stock:
        exits = "exits: see STOCK above"
    else:
        exits = (f"exits: Parabolic Climax, else after 15 min (entry before 12:00), 5 min (12:00-15:30), 2 min (15:31+); "
                 f"stop loss when the option bid is {int(round(stop_loss_pct * 100))}% below entry; Exit Fast is commentary only")
    say("-", "RULES", f"trigger locks on a 5-min candle close with the setup intact (Parabolic Climax stated then and tracked; "
        f"invalidated by a reversal candle: close past VWAP, DMX past {REVERSAL_DMX}) | entry action held "
        f"{ACTION_HOLD_S // 60}:00 | buys {window_text(stock)}, never {ANCHOR_BLOCK[0]:%H:%M}-"
        f"{ANCHOR_BLOCK[1]:%H:%M} | {exits}")
    broker.stop_loss_pct = stop_loss_pct
    broker.stock_stop_pct = stock_stop_loss_pct
    now = ex._now()
    if now.weekday() < 5 and now.time() < ENGINE_START:   # user's rule: the engine starts at 9:25 AM ET
        say("-", "WAITING", f"trading engine starts at {ENGINE_START:%H:%M} ET (started {now:%H:%M}); "
            f"run --report for the page from {REPORT_START:%H:%M}")
        try:
            while ex._now().time() < ENGINE_START:
                time.sleep(min(30.0, max(1.0, poll_s)))
        except KeyboardInterrupt:
            say("-", "STOPPED", "interrupted by user before the engine started")
            log_f.close()
            return {"trades": [], "stopped": "before start"}
    ex.ensure_login()
    if live:
        acct = account_snapshot()
        say("-", "ACCOUNT", f"buying power ${acct['buying_power'] or 0:,.2f} | open option positions: "
            f"{acct['open_option_positions'] or 'none'} (positions not opened by this session are never touched)")
        broker._phone("Live session started", f"Watching {', '.join(tickers)}. Max {max_trades} trades"
                      + (f" ({max_per_ticker} per ticker)" if max_per_ticker else "")
                      + (f", {max_open} held at a time" if max_open else "") + ", "
                      f"stop at est. -${max_daily_loss:,.0f}. Type STOP here to halt.", priority=3)

    states = {t: new_state() for t in tickers}
    load_flow(states, ex._now(), "session")
    load_pins(states)
    daily, daily_date, bars, bars_at = {}, None, {}, 0.0
    forming: dict = {}
    chains: dict[str, list] = {}
    chain_at: dict[str, float] = {}
    short_data: set[str] = set()
    waiting_announced = False
    last_table = 0.0
    report_mtime, report_moved = None, False
    info_at: dict = {}
    try:
        while True:
            broker.poll(states)
            now = ex._now()
            holding = any(st["position"] for st in states.values()) or broker.busy()
            if not ex.market_open(now) and not holding:
                if not ex.trading_day(now.date()) or now.time() >= ex.session_close(now.date()):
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
                    bars, bars_at = fetch_intraday(tickers, now, forming), now.timestamp()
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
                        update_pcr(states[sym], chains[sym], now)
                        flow.update_flow(states[sym], chains[sym], spot, now)
                        if not chains[sym]:
                            say(sym, "DATA", f"no gamma/OI rows for {exp}; gamma shown as Flip Zone at spot")
                    except Exception as e:
                        chains.setdefault(sym, [])
                        say(sym, "DATA", f"option chain unavailable: {e}")
                try:
                    step(sym, states[sym], now, spot, bars[sym], daily[sym], chains.get(sym, []), broker, say,
                         forming=forming.get(sym))
                except Exception as e:
                    say(sym, "ERROR", f"evaluation failed: {e}")

            if report_path:
                write_positions(os.path.join(os.path.dirname(report_path) or ".", POSITIONS_FILE), tickers, states,
                                now, getattr(broker, "stop_loss_pct", STOP_LOSS_PCT))
            if now.timestamp() - last_table >= table_every_s:
                last_table = now.timestamp()
                say("-", "REPORT", f"anchor: {report.anchor_now(now)['regime']}")
                for sym in tickers:
                    out("    " + table_line(sym, states[sym], now))
                if report_path:
                    refresh_info(tickers, states, now, info_at, say)
                    target = session_report_target(report_path, report_mtime)
                    if target != report_path and not report_moved:
                        report_moved = True
                        say("-", "REPORT", f"this session's page is {target} (logs/report.html is for the "
                            f"--report window only)")
                    if write_report_page(target, tickers, states, now, f"{mode} session".replace("_", " "),
                                         stock=stock, refresh_s=table_every_s,
                                         stop_pct=getattr(broker, "stop_loss_pct", STOP_LOSS_PCT)) and target == report_path:
                        report_mtime = _mtime(report_path)
            time.sleep(poll_s)
    except KeyboardInterrupt:
        say("-", "STOPPED", "interrupted by user")
    finally:
        broker.shutdown(states)

    summary = ex._paper_summary(broker.trades, qty)
    if live:
        summary["headline"] = summary["headline"].replace("simulated trade(s)", "live trade(s)").replace(
            "assumes instant fills, real results will be worse", "estimated from limit prices; check Robinhood for actual fills")
    say("-", "SUMMARY", summary["headline"], summary=summary)
    for line in summary["lines"]:
        out("    " + line)
    log_f.close()
    return summary


def catch_up(sym: str, st: dict, bars: list[dict], daily: dict, now: datetime, broker) -> int:
    """Replay today's completed candles through the engine (silently) so a report started late, or
    after the close, has every column plus the day's locks and their tracking. Each candle is
    evaluated at its close; its high and low feed the trigger / climax tracking. Returns candles replayed."""
    quiet = lambda *a, **k: None
    today = [b for b in bars if b["t"].date() == now.date()]
    n = 0
    for b in today:
        end_t = b["t"] + timedelta(minutes=5)
        if end_t > now:
            break
        upto = [x for x in bars if x["t"] + timedelta(minutes=5) <= end_t]
        if len(upto) < MIN_BARS:
            continue
        step(sym, st, end_t, b["close"], upto, daily, [], broker, quiet, momentum=False)  # no minute history
        for px in (b["high"], b["low"]):
            track_locks(st, end_t, px, st["last_sig"] or "WAIT", quiet, sym)
        n += 1
    st["last_note"] = None
    return n


REPORT_ACTIVE_S = 30.0     # report page rewritten every 30 s during market hours (user's request)
REPORT_START = dtime(8, 30)   # visible report from 8:30 AM ET (user's request)
ENGINE_START = dtime(9, 25)   # the trading engine never starts before 9:25 AM ET (user's request)
REPORT_END = dtime(17, 0)


def run_report(tickers: list[str] | None = None, path: str = os.path.join("logs", "report.html"),
               every_s: float = 300.0, poll_s: float = 15.0, start: dtime = REPORT_START, end: dtime = REPORT_END,
               days: int | None = None, out=print, open_browser: bool = True,
               active_every_s: float = REPORT_ACTIVE_S) -> str:
    """Report only, NO orders: rewrite the HTML report every `active_every_s` (30 s) during market
    hours 9:30-16:00 and every `every_s` (5 min) before and after, from `start` to `end` ET on
    weekdays, every day (until Ctrl+C, or `days` sessions). Before 9:30 it shows prior close and the
    pre-market price; from the open the full engine (locks and latches evaluated every `poll_s`);
    after 16:00 the last session values with the after-hours price."""
    tickers = [t.upper() for t in (tickers or eng.WATCHLIST)]
    say = lambda sym, event, msg, **d: out(f"{ex._now():%H:%M:%S}  {sym:<5} {event:<12} {msg}")
    broker = ReportBroker(1, True, say)
    ex.ensure_login()
    say("-", "REPORT", f"report only, NO orders | {', '.join(tickers)} | every {active_every_s:g} s during market "
        f"hours, every {every_s / 60:g} min before/after, {start:%H:%M}-{end:%H:%M} ET weekdays | {os.path.abspath(path)}")
    opened, done, said_at = False, 0, 0.0
    try:
        while days is None or done < days:
            now = ex._now()
            if not ex.trading_day(now.date()) or not (start <= now.time() < ex.ct(end, now.date())):
                time.sleep(min(poll_s, 60))   # weekends and exchange holidays: no report
                continue
            day = now.date()
            states = {t: new_state() for t in tickers}
            load_pins(states)
            if load_flow(states, now, "report"):
                say("-", "FLOW", "restored today's option-chain snapshots saved before the restart")
            daily, bars, bars_at, chains, chain_at, last = {}, {}, 0.0, {}, {}, 0.0
            forming: dict = {}
            pm_bars: dict = {}
            pre: dict[str, dict] = {}
            caught: set[str] = set()
            info_at: dict = {}
            first_rows = False
            while True:
                now = ex._now()
                if now.date() != day or now.time() >= ex.ct(end, day):   # 14:00 on an early-close day
                    break
                after = now.time() >= ex.session_close(now.date())
                try:
                    if not daily:
                        daily = fetch_daily(tickers, now)
                    spots = fetch_spots(tickers, extended=not ex.market_open(now))
                    refresh = BAR_REFRESH_S if now.time() >= ENGINE_START else PREMARKET_REFRESH_S
                    if not bars if after else now.timestamp() - bars_at >= refresh:
                        bars, bars_at = fetch_intraday(tickers, now, forming), now.timestamp()
                        if now.time() < ex.MARKET_OPEN:   # PRE-MARKET ENGINE: today's pre-market candles
                            try:
                                pm_bars = fetch_premarket(tickers, now)
                            except Exception as e:
                                say("-", "DATA", f"pre-market candles unavailable: {e}")
                except Exception as e:
                    say("-", "DATA", f"market data request failed: {e}")
                    time.sleep(poll_s)
                    continue
                for sym in tickers:
                    spot = spots.get(sym)
                    d = daily.get(sym)
                    pre[sym] = {"spot": spot, "prior_close": d["prior_close"] if d else None,
                                "note": "pre-market: waiting for today's pre-market candles" if now.time() < ex.MARKET_OPEN
                                else "waiting for enough session bars"}
                    if spot is None or d is None or len(bars.get(sym, [])) < MIN_BARS:
                        continue
                    if now.time() < ex.MARKET_OPEN:
                        # WARM-UP from 9:25 (user, Dec 23 2026: tables must be up at 9:30): option chains are already
                        # loaded at the open (reused until CHAIN_REFRESH_S); put/call and flow start in session as before
                        every = CHAIN_REFRESH_S if now.time() >= ENGINE_START else PREMARKET_CHAIN_S
                        if now.timestamp() - chain_at.get(sym, 0.0) >= every:
                            chain_at[sym] = now.timestamp()
                            try:
                                chains[sym] = fetch_chain_greeks(sym, spot)[1]
                            except Exception as e:
                                chains.setdefault(sym, [])
                                say(sym, "DATA", f"option chain unavailable: {e}")
                        try:
                            premarket_row(sym, states[sym], now, spot, bars[sym], pm_bars.get(sym, []), d,
                                          chains.get(sym, []))
                        except Exception as e:
                            say(sym, "ERROR", f"pre-market evaluation failed: {e}")
                        continue
                    if sym not in caught:   # started late or after the close: rebuild today first
                        caught.add(sym)
                        try:
                            n = catch_up(sym, states[sym], bars[sym], d, now, broker)
                            if n:
                                say(sym, "CATCH-UP", f"replayed {n} of today's candles: {len(states[sym]['tracked'])} "
                                    f"lock(s) today")
                        except Exception as e:
                            say(sym, "ERROR", f"catch-up failed: {e}")
                    if after:   # after the close: keep the last session values, show the after-hours price
                        if states[sym]["row"]:
                            states[sym]["row"]["live_spot"] = spot
                        fl = states[sym].get("flow")
                        if not (fl and fl["day"] == now.date() and fl["snaps"][-1]["t"].time() >= ex.session_close(now.date())) \
                                and now.timestamp() - chain_at.get(sym, 0.0) >= CHAIN_REFRESH_S:
                            chain_at[sym] = now.timestamp()   # one snapshot of the day's final option volumes
                            try:
                                rows = fetch_chain_greeks(sym, states[sym]["row"]["live_spot"] if states[sym]["row"] else spot,
                                                          need_gamma=False)[1]
                                update_pcr(states[sym], rows, now)
                                flow.update_flow(states[sym], rows, spot, now)
                            except Exception as e:
                                say(sym, "DATA", f"option chain unavailable: {e}")
                        continue
                    if now.timestamp() - chain_at.get(sym, 0.0) >= CHAIN_REFRESH_S:
                        chain_at[sym] = now.timestamp()
                        try:
                            chains[sym] = fetch_chain_greeks(sym, spot)[1]
                            update_pcr(states[sym], chains[sym], now)
                            flow.update_flow(states[sym], chains[sym], spot, now)
                        except Exception as e:
                            chains.setdefault(sym, [])
                            say(sym, "DATA", f"option chain unavailable: {e}")
                    try:
                        step(sym, states[sym], now, spot, bars[sym], d, chains.get(sym, []), broker, say,
                             forming=forming.get(sym))
                    except Exception as e:
                        say(sym, "ERROR", f"evaluation failed: {e}")
                interval = active_every_s if ex.market_open(now) else every_s
                if now.timestamp() - last >= interval - 0.5:
                    last = now.timestamp()
                    refresh_info(tickers, states, now, info_at, say)
                    if write_report_page(path, tickers, states, now, "report only (no trading)", pre, refresh_s=interval,
                                         positions=load_positions(os.path.join(os.path.dirname(path) or ".",
                                                                               POSITIONS_FILE), now)):
                        if ex.market_open(now) and not first_rows:
                            n = sum(1 for t in tickers if states[t].get("row"))
                            if n:
                                first_rows = True
                                src = [states[t].get("prov_src") for t in tickers if states[t].get("row")]
                                say("-", "OPEN", f"first engine rows on the page at {now:%H:%M:%S}: {n}/{len(tickers)} "
                                    f"tickers (first candle from Robinhood {src.count('candle')}, from quotes "
                                    f"{src.count('quotes')})")
                        if not said_at or now.timestamp() - said_at >= 300:   # console note at most every 5 min
                            said_at = now.timestamp()
                            say("-", "REPORT", f"updated {path} (every {interval:g} s)")
                        if open_browser and not opened:
                            opened = True
                            try:
                                import webbrowser
                                webbrowser.open("file://" + os.path.abspath(path).replace(os.sep, "/"))
                            except Exception:
                                pass
                time.sleep(poll_s)
            write_report_page(path, tickers, states, ex._now(), "report only (no trading), day ended", pre,
                              refresh_s=every_s)
            done += 1
            say("-", "REPORT", f"{end:%H:%M} reached; next report at {start:%H:%M} ET on the next weekday")
    except KeyboardInterrupt:
        say("-", "STOPPED", "interrupted by user")
    return path


def run_take_action_paper(tickers: list[str] | None = None, qty: int = 1, nearest: bool = True,
                          poll_s: float = 5.0, table_every_s: float = 300.0,
                          log_dir: str = "logs", out=print, stop_loss_pct: float = STOP_LOSS_PCT,
                          stock: bool = False, stock_stop_loss_pct: float = STOCK_STOP_LOSS_PCT,
                          engine: str = "take_action") -> dict:
    return run_take_action(tickers, qty, nearest, poll_s, table_every_s, log_dir, out, live=False,
                           stop_loss_pct=stop_loss_pct, stock=stock, stock_stop_loss_pct=stock_stop_loss_pct,
                           engine=engine)
