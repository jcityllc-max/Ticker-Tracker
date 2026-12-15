"""Supply / demand zones, volume ratios and measured breach / reject odds (user's request: a useful
volume ratio, the distance to the nearest major supply and demand zones, and the tendency to breach
or reject them). Information only: nothing here feeds a signal or an order.

Zones come from completed 5-minute candles (several days, regular hours):
  prior-day high / low / close, the 9:30-10:00 opening range, the prior days' high / low (up to 4
  days back), today's high / low so far, and high-volume price nodes (volume profile).
Supply = nearest zone above price, demand = nearest zone below.

The odds are NOT guesses: `calibrate_zones.py` replays months of 5-minute history with this same
code and counts what happened. Live the report looks up the matching situation in
`zone_stats.json`:
  reach   how often price got to a zone within REACH_BARS candles, by distance (in 5-min ATRs)
          and whether DMX points toward the zone
  test    once price touched a zone, how often it BROKE through (closed BREACH_PCT beyond it)
          before it was REJECTED (closed REJECT_ATR x ATR back away), within OUTCOME_BARS candles,
          by zone type, volume (heavy = last candle >= HEAVY_VOL x its 20-candle average) and DMX
"""
from __future__ import annotations

import json
import os
from datetime import time as dtime

PRIOR_DAYS = 4
OR_BARS = 6                      # opening range: the first 6 five-minute candles (9:30-10:00)
NODE_BIN_PCT = 0.0025            # volume-profile bins: 0.25% of price
NODE_TOP = 0.85                  # a node is a local volume peak in the top 15% of bins
MERGE_PCT = 0.001                # zones within 0.1% of each other are one zone
MIN_GAP_PCT = 0.0005             # a zone must be at least 0.05% away to count as above / below
TOUCH_PCT = 0.0005
BREACH_PCT = 0.0015
REJECT_ATR = 0.5
OUTCOME_BARS = 6                 # 30 minutes
REACH_BARS = 6
HEAVY_VOL = 1.5
DMX_TOWARD = 35
REACH_BUCKETS = (0.5, 1.0, 2.0, 3.0)      # distance in 5-min ATRs: <0.5, 0.5-1, 1-2, 2-3, 3+
MIN_N = 30                                 # fewer cases than this -> use the broader group
STATS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "zone_stats.json")

KIND_TEXT = {"pdh": "prior-day high", "pdl": "prior-day low", "pdc": "prior-day close",
             "orh": "opening-range high", "orl": "opening-range low", "wkh": f"{PRIOR_DAYS}-day high",
             "wkl": f"{PRIOR_DAYS}-day low", "hod": "today's high", "lod": "today's low", "hvn": "high-volume node"}
KIND_GROUP = {"pdh": "prior-day", "pdl": "prior-day", "pdc": "prior-close", "orh": "opening-range",
              "orl": "opening-range", "wkh": "multi-day", "wkl": "multi-day", "hod": "today-extreme",
              "lod": "today-extreme", "hvn": "volume-node"}
PRIORITY = ["pdh", "pdl", "wkh", "wkl", "orh", "orl", "pdc", "hod", "lod", "hvn"]


def _days(bars: list[dict]) -> dict:
    out = {}
    for b in bars:
        out.setdefault(b["t"].date(), []).append(b)
    return out


def volume_nodes(bars: list[dict], price: float) -> list[float]:
    """High-volume price nodes: each candle's volume spread evenly over its high-low range in bins of
    NODE_BIN_PCT; local peaks in the top bins."""
    w = price * NODE_BIN_PCT
    if w <= 0:
        return []
    prof: dict[int, float] = {}
    for b in bars:
        lo, hi = int(b["low"] // w), int(b["high"] // w)
        n = hi - lo + 1
        for k in range(lo, hi + 1):
            prof[k] = prof.get(k, 0.0) + b["volume"] / n
    if len(prof) < 5:
        return []
    cut = sorted(prof.values())[int(len(prof) * NODE_TOP)]
    return [(k + 0.5) * w for k, v in prof.items()
            if v >= cut and v >= prof.get(k - 1, 0.0) and v >= prof.get(k + 1, 0.0)]


def levels(bars: list[dict], day) -> list[dict]:
    """All zones for `day` from completed 5-min candles up to now: [{'price', 'kind'}]."""
    by = _days(bars)
    prior = sorted(d for d in by if d < day)[-PRIOR_DAYS:]
    today = by.get(day, [])
    out = []
    if prior:
        p = by[prior[-1]]
        out += [{"price": max(b["high"] for b in p), "kind": "pdh"}, {"price": min(b["low"] for b in p), "kind": "pdl"},
                {"price": p[-1]["close"], "kind": "pdc"}]
        allp = [b for d in prior for b in by[d]]
        out += [{"price": max(b["high"] for b in allp), "kind": "wkh"}, {"price": min(b["low"] for b in allp), "kind": "wkl"}]
    if len(today) >= OR_BARS:
        o = today[:OR_BARS]
        out += [{"price": max(b["high"] for b in o), "kind": "orh"}, {"price": min(b["low"] for b in o), "kind": "orl"}]
    if today:
        out += [{"price": max(b["high"] for b in today), "kind": "hod"}, {"price": min(b["low"] for b in today), "kind": "lod"}]
    ref = (today or bars)[-1]["close"] if (today or bars) else 0.0
    out += [{"price": x, "kind": "hvn"} for x in volume_nodes([b for d in prior for b in by[d]] + today, ref)]
    out.sort(key=lambda z: (z["price"], PRIORITY.index(z["kind"])))
    merged: list[dict] = []
    for z in out:                       # one zone per 0.1%: keep the strongest kind
        if merged and abs(z["price"] / merged[-1]["price"] - 1) <= MERGE_PCT:
            if PRIORITY.index(z["kind"]) < PRIORITY.index(merged[-1]["kind"]):
                merged[-1] = z
            continue
        merged.append(z)
    return merged


def nearest(zs: list[dict], price: float) -> tuple[dict | None, dict | None]:
    """(supply above, demand below)."""
    above = [z for z in zs if z["price"] > price * (1 + MIN_GAP_PCT)]
    below = [z for z in zs if z["price"] < price * (1 - MIN_GAP_PCT)]
    return (min(above, key=lambda z: z["price"]) if above else None,
            max(below, key=lambda z: z["price"]) if below else None)


def atr(bars: list[dict], n: int = 14) -> float | None:
    if len(bars) < n + 1:
        return None
    trs = [max(b["high"] - b["low"], abs(b["high"] - a["close"]), abs(b["low"] - a["close"]))
           for a, b in zip(bars[-n - 1:-1], bars[-n:])]
    return sum(trs) / n


def volume_ratios(bars: list[dict], day) -> dict:
    """rvol: today's volume so far vs the prior days' volume by the same time of day; bar: the last
    completed candle vs its 20-candle average."""
    by = _days(bars)
    today = by.get(day, [])
    out = {"rvol": None, "bar": None}
    if today:
        n = len(today)
        prior = [by[d][:n] for d in sorted(d for d in by if d < day)[-PRIOR_DAYS:] if len(by[d]) >= n]
        if prior:
            avg = sum(sum(b["volume"] for b in p) for p in prior) / len(prior)
            out["rvol"] = sum(b["volume"] for b in today) / avg if avg > 0 else None
    if len(bars) >= 21:
        avg = sum(b["volume"] for b in bars[-21:-1]) / 20
        out["bar"] = bars[-1]["volume"] / avg if avg > 0 else None
    return out


def dmx_dir(dmx: int, side: str) -> str:
    """Does DMX point toward the zone? side 'supply' (above) wants DMX >= +35."""
    s = dmx if side == "supply" else -dmx
    return "toward" if s >= DMX_TOWARD else "away" if s <= -DMX_TOWARD else "neutral"


def reach_bucket(dist_atr: float) -> str:
    for edge in REACH_BUCKETS:
        if dist_atr < edge:
            return f"<{edge:g}"
    return f"{REACH_BUCKETS[-1]:g}+"


# ---------------------------------------------------------------- odds lookup

_STATS: dict | None = None


def load_stats(path: str = STATS_PATH) -> dict:
    global _STATS
    if _STATS is None:
        try:
            with open(path, encoding="utf-8") as f:
                _STATS = json.load(f)
        except (OSError, ValueError):
            _STATS = {}
    return _STATS


def _pick(table: dict, keys: list[str]) -> tuple[dict | None, str]:
    """Most specific group with at least MIN_N cases."""
    for k in keys:
        c = table.get(k)
        if c and c["n"] >= MIN_N:
            return c, k
    return None, ""


def odds(side: str, kind: str, dist_atr: float | None, vol_bar: float | None, dmx: int, stats: dict | None = None) -> dict:
    s = stats if stats is not None else load_stats()
    d = dmx_dir(dmx, side)
    v = "heavy" if (vol_bar or 0) >= HEAVY_VOL else "normal"
    g = KIND_GROUP[kind]
    out = {"dmx": d, "vol": v}
    if dist_atr is not None:
        b = reach_bucket(dist_atr)
        out["reach"], out["reach_key"] = _pick(s.get("reach", {}), [f"{b}|{d}", f"{b}|*"])
    # breach / reject: per zone type only. Splitting by volume or DMX did not hold up out of sample
    # (Sep 21 - Dec 15 2026 calibration: Brier 0.2552 vs 0.2536 for one flat rate), so it is not used.
    out["test"], out["test_key"] = _pick(s.get("test", {}), [f"{g}|*|*", "*|*|*"])
    return out


def view(bars: list[dict], day, price: float, dmx: int, stats: dict | None = None) -> dict:
    """Everything the report shows for one ticker."""
    zs = levels(bars, day)
    a = atr(bars)
    vr = volume_ratios(bars, day)
    sup, dem = nearest(zs, price)
    out = {"vol": vr, "atr": a, "zones": {}}
    for side, z in (("supply", sup), ("demand", dem)):
        if z is None:
            continue
        dist = abs(z["price"] - price)
        da = dist / a if a else None
        out["zones"][side] = dict(z, pct=(z["price"] / price - 1) * 100, dist_atr=da,
                                  odds=odds(side, z["kind"], da, vr["bar"], dmx, stats))
    return out


# ---------------------------------------------------------------- calibration (offline)

def outcome(bars: list[dict], i: int, side: str, zone: float, a: float) -> str:
    """After a touch on candle i: 'breach', 'reject' or 'stall' within OUTCOME_BARS candles of the same day."""
    day = bars[i]["t"].date()
    for b in bars[i:i + OUTCOME_BARS]:
        if b["t"].date() != day:
            break
        if side == "supply":
            if b["close"] > zone * (1 + BREACH_PCT):
                return "breach"
            if b["close"] < zone - REJECT_ATR * a:
                return "reject"
        else:
            if b["close"] < zone * (1 - BREACH_PCT):
                return "breach"
            if b["close"] > zone + REJECT_ATR * a:
                return "reject"
    return "stall"


def reached(bars: list[dict], i: int, side: str, zone: float) -> bool:
    day = bars[i]["t"].date()
    for b in bars[i + 1:i + 1 + REACH_BARS]:
        if b["t"].date() != day:
            return False
        if (b["high"] >= zone * (1 - TOUCH_PCT)) if side == "supply" else (b["low"] <= zone * (1 + TOUCH_PCT)):
            return True
    return False


def calibrate(bars: list[dict], dmx_of, start=dtime(10, 0), end=dtime(15, 25)) -> list[dict]:
    """Replay one ticker's history. dmx_of(i) -> DMX on the candles up to i. Returns raw events."""
    events = []
    by = _days(bars)
    idx = {id(b): i for i, b in enumerate(bars)}
    for day in sorted(by)[PRIOR_DAYS:]:
        for b in by[day]:
            i = idx[id(b)]
            if not (start <= b["t"].time() <= end) or i + 1 >= len(bars):
                continue
            hist = bars[max(0, i - 400):i + 1]
            zs, a = levels(hist, day), atr(hist)
            if not a:
                continue
            price, dmx, vr = b["close"], dmx_of(i), volume_ratios(hist, day)
            sup, dem = nearest(zs, price)
            for side, z in (("supply", sup), ("demand", dem)):
                if z is None:
                    continue
                d = dmx_dir(dmx, side)
                events.append({"type": "reach", "bucket": reach_bucket(abs(z["price"] - price) / a), "dmx": d,
                               "hit": reached(bars, i, side, z["price"]), "day": str(day)})
                nb = bars[i + 1]
                touched = (nb["high"] >= z["price"] * (1 - TOUCH_PCT)) if side == "supply" else \
                          (nb["low"] <= z["price"] * (1 + TOUCH_PCT))
                if touched and nb["t"].date() == day:
                    events.append({"type": "test", "group": KIND_GROUP[z["kind"]],
                                   "vol": "heavy" if (vr["bar"] or 0) >= HEAVY_VOL else "normal", "dmx": d,
                                   "res": outcome(bars, i + 1, side, z["price"], a), "day": str(day)})
    return events


def tabulate(events: list[dict]) -> dict:
    reach: dict = {}
    test: dict = {}
    for e in events:
        if e["type"] == "reach":
            for k in (f"{e['bucket']}|{e['dmx']}", f"{e['bucket']}|*"):
                c = reach.setdefault(k, {"n": 0, "hit": 0})
                c["n"] += 1
                c["hit"] += e["hit"]
        else:
            for k in (f"{e['group']}|{e['vol']}|{e['dmx']}", f"{e['group']}|{e['vol']}|*", f"{e['group']}|*|{e['dmx']}",
                      f"{e['group']}|*|*", "*|*|*"):
                c = test.setdefault(k, {"n": 0, "breach": 0, "reject": 0, "stall": 0})
                c["n"] += 1
                c[e["res"]] += 1
    return {"reach": reach, "test": test}
