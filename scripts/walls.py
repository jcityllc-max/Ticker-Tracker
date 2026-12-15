"""Supply / demand walls (user's request; replaced the Volume & Supply / Demand Zones column):
only levels that price has tested AND rejected two or more times in its history, shown as numbers.

History = hourly candles of the last ~3 months (Robinhood `hour` / `3month`), today excluded.
  - Candidate levels: hourly swing highs (supply) / swing lows (demand): a candle whose high
    (low) is the highest (lowest) of PIVOT candles on each side. Candidates within the zone
    tolerance are merged into one level (their average).
  - Zone tolerance = WALL_TOL_ATR x the hourly ATR(14).
  - A TEST is a run of candles touching the zone (supply: high >= level - tol). It is a BREACH
    if any of them closes beyond the zone (supply: close > level + tol), else a REJECTION.
  - A level counts as a wall only with >= MIN_REJECTS rejections since its last breach (a broken
    level starts over).
Today's 5-minute candles count today's tests the same way. Information only: never a signal.
"""
from __future__ import annotations

from datetime import datetime

PIVOT = 2               # swing high / low: highest / lowest of 2 candles each side
WALL_TOL_ATR = 0.25     # zone half-width, in hourly ATRs
ATR_N = 14
MIN_REJECTS = 2         # user's rule: rejected two or more times


def atr(bars: list[dict], n: int = ATR_N) -> float | None:
    if len(bars) < n + 1:
        return None
    trs = [max(b["high"] - b["low"], abs(b["high"] - a["close"]), abs(b["low"] - a["close"]))
           for a, b in zip(bars[:-1], bars[1:])]
    return sum(trs[-n:]) / n


def hourly(bars5: list[dict]) -> list[dict]:
    """5-minute candles -> hourly candles from 9:30 (for tests / backtests; live reads Robinhood's)."""
    out, cur, key = [], None, None
    for b in bars5:
        t = b["t"]
        mins = t.hour * 60 + t.minute - (9 * 60 + 30)
        k = (t.date(), mins // 60)
        if k != key:
            if cur:
                out.append(cur)
            key, cur = k, dict(b)
        else:
            cur["high"], cur["low"] = max(cur["high"], b["high"]), min(cur["low"], b["low"])
            cur["close"], cur["volume"] = b["close"], cur["volume"] + b["volume"]
    if cur:
        out.append(cur)
    return out


def _pivots(bars: list[dict], side: str) -> list[float]:
    key = "high" if side == "supply" else "low"
    better = max if side == "supply" else min
    out = []
    for i in range(PIVOT, len(bars) - PIVOT):
        win = [b[key] for b in bars[i - PIVOT:i + PIVOT + 1]]
        if bars[i][key] == better(win):
            out.append(bars[i][key])
    return out


def _cluster(xs: list[float], tol: float) -> list[float]:
    out, grp = [], []
    for x in sorted(xs):
        if grp and x - grp[0] > tol:
            out.append(sum(grp) / len(grp))
            grp = []
        grp.append(x)
    if grp:
        out.append(sum(grp) / len(grp))
    return out


def tests(bars: list[dict], side: str, level: float, tol: float) -> list[dict]:
    """Every test of the zone in time order: [{'t', 'end', 'breach'}]."""
    up = side == "supply"
    touch = (lambda b: b["high"] >= level - tol) if up else (lambda b: b["low"] <= level + tol)
    beyond = (lambda b: b["close"] > level + tol) if up else (lambda b: b["close"] < level - tol)
    out, cur = [], None
    for b in bars:
        if touch(b):
            if cur is None:
                cur = {"t": b["t"], "end": b["t"], "breach": False}
            cur["end"] = b["t"]
            cur["breach"] = cur["breach"] or beyond(b)
        elif cur is not None:
            out.append(cur)
            cur = None
    if cur is not None:
        out.append(cur)
    return out


def score(hist: list[dict], side: str, level: float, tol: float) -> dict:
    ts = tests(hist, side, level, tol)
    last_breach = max((i for i, x in enumerate(ts) if x["breach"]), default=-1)
    since = ts[last_breach + 1:]
    rej = [x for x in ts if not x["breach"]]
    return {"price": level, "rejects": len(since), "tests": len(ts), "held": len(rej),
            "last": since[-1]["t"] if since else None, "broken": last_breach >= 0}


def find(hist: list[dict], price: float, today_bars: list[dict] | None = None) -> dict:
    """{'supply': wall | None, 'demand': wall | None, 'tol', 'atr'}: the nearest level above /
    below price with >= MIN_REJECTS rejections since it was last broken. A level broken TODAY
    (a 5-min close beyond it, `today_bars`) with price now past it no longer counts."""
    a = atr(hist)
    out = {"supply": None, "demand": None, "tol": None, "atr": a}
    if not a:
        return out
    tol = WALL_TOL_ATR * a
    out["tol"] = tol
    for side in ("supply", "demand"):
        levels = _cluster(_pivots(hist, side), tol)
        if side == "supply":
            levels = sorted(x for x in levels if x + tol >= price)
        else:
            levels = sorted((x for x in levels if x - tol <= price), reverse=True)
        for lv in levels:
            past = price > lv if side == "supply" else price < lv
            if past and today_bars and any(x["breach"] for x in tests(today_bars, side, lv, tol)):
                continue
            s = score(hist, side, lv, tol)
            if s["rejects"] >= MIN_REJECTS:
                out[side] = s
                break
    return out


def today(bars5: list[dict], day, side: str, wall: dict, tol: float) -> dict:
    """Today's tests of a wall on 5-minute candles: {'tests', 'rejects', 'breaks'}."""
    ts = tests([b for b in bars5 if b["t"].date() == day], side, wall["price"], tol)
    br = sum(x["breach"] for x in ts)
    return {"tests": len(ts), "rejects": len(ts) - br, "breaks": br}


def view(hist: list[dict], bars5: list[dict], day, price: float) -> dict:
    w = find(hist, price, [b for b in bars5 or [] if b["t"].date() == day])
    for side in ("supply", "demand"):
        s = w[side]
        if s:
            s["pct"] = (s["price"] / price - 1) * 100
            s["dist_atr"] = abs(s["price"] - price) / w["atr"]
            s["testing"] = abs(s["price"] - price) <= w["tol"]
            s["today"] = today(bars5 or [], day, side, s, w["tol"])
    return w
