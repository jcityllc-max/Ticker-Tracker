"""Directional skew from Robinhood options flow (user's request: replaces the imbalance column,
which needs a paid exchange feed). Information only: never used for signals or orders.

A 2-week backtest (Dec 1-15 2026, 12 tickers, 1-min candles) found the price-based clues (price vs
VWAP, DMX, up- vs down-volume) right only 46-50% of the time 15-30 min later, so they are NOT
votes here. The votes come from the option chain, which has no history to backtest: every reading
is scored live (`scoreboard`) and logged (`log_reading`) so its real hit rate can be measured.

Votes (+1 bullish / -1 bearish / 0):
  flow      last-15-min flow lean (put/call ratio, premium and net delta agree; options_flow.lean)
  p/c       put/call ratio change since the opening snapshot (-0.05 / +0.05)
  delta     net delta traded since the open (share equivalents, if bought)
  iv skew   put IV minus call IV at the money vs the open (puts pricier by 1 pt = hedging demand)
  strikes   where new volume is piling in: calls above spot vs puts below spot (last 15 min)
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta

import options_flow as oflow

SKEW_EVERY_MIN = 5          # one scored reading per ticker every 5 minutes
SKEW_HORIZON_MIN = 15       # a reading is checked against the price 15 minutes later
SKEW_MIN_SCORE = 2          # readings at |score| >= 2 count on the scoreboard


def votes(st: dict) -> list[tuple[str, int, str]]:
    fs = oflow.summary(st, None)
    if fs is None:
        return []
    out = []
    w, so, op = fs["window"], fs["since_open"], fs["open"]
    lean = fs["lean"]
    out.append(("flow", 1 if lean.startswith("Calls") else -1 if lean.startswith("Puts") else 0,
                f"last {w['min']:.0f} min flow: {lean}" if w else "flow: not enough snapshots"))
    p = st.get("pcr") or {}
    if p.get("open") and p.get("now"):
        ch = p["now"]["ratio"] - p["open"]["ratio"]
        out.append(("p/c", 1 if ch <= -0.05 else -1 if ch >= 0.05 else 0, f"put/call {ch:+.2f} since the open"))
    if so:
        d = so["delta"]
        out.append(("delta", 1 if d > 0 else -1 if d < 0 else 0, f"net delta since the open {d / 1e3:+.1f}K sh"))
    (civ, piv), (ocv, opv) = fs["iv"], fs["iv_open"]
    if None not in (civ, piv, ocv, opv):
        ch = ((piv - civ) - (opv - ocv)) * 100
        out.append(("iv skew", -1 if ch >= 1 else 1 if ch <= -1 else 0, f"put-call IV gap {ch:+.1f} pts since the open"))
    if w and w["hot"]:
        spot = fs["spot"]
        up = sum(h["dv"] for h in w["hot"][:5] if h["type"] == "call" and h["strike"] >= spot)
        dn = sum(h["dv"] for h in w["hot"][:5] if h["type"] == "put" and h["strike"] <= spot)
        out.append(("strikes", 1 if up > 1.5 * dn else -1 if dn > 1.5 * up else 0,
                    f"new volume: upside calls {up / 1e3:.1f}K vs downside puts {dn / 1e3:.1f}K"))
    return out


def label(score: int, n: int) -> str:
    if n == 0:
        return "waiting for options data"
    side = "Bullish" if score > 0 else "Bearish" if score < 0 else "Neutral"
    strength = "skew" if abs(score) >= 3 else "lean" if abs(score) >= 2 else ""
    return f"{side} {strength}".strip() + f" ({score:+d} of {n})"


def context(st: dict, row: dict | None) -> list[str]:
    """Not votes: what can make a move run or stall."""
    out = []
    g = (row or {}).get("gamma") or {}
    if g.get("gamma_state"):
        out.append(f"{g['gamma_state']} · zero gamma ${g.get('zero_gamma_level', 0):.2f}")
    fs = oflow.summary(st, None)
    if fs:
        spot, wl = fs["spot"], fs["walls"]
        room = [f"{side} wall ${wl[side]:g} ({(wl[side] / spot - 1) * 100:+.1f}%)" for side in ("call", "put") if wl.get(side)]
        if room:
            out.append("room: " + " / ".join(room))
    return out


def record(st: dict, now: datetime, spot: float) -> dict | None:
    """One scored reading per SKEW_EVERY_MIN slot; returns it when a new one was taken."""
    if now.minute % SKEW_EVERY_MIN:
        return None
    slot = now.replace(second=0, microsecond=0)
    h = st.setdefault("skew_hist", [])
    if h and h[-1]["t"].date() != now.date():
        h.clear()
    if h and h[-1]["t"] == slot:
        return None
    v = votes(st)
    if not v:
        return None
    r = {"t": slot, "spot": spot, "score": sum(x[1] for x in v), "votes": {k: s for k, s, _ in v}}
    h.append(r)
    return r


def scoreboard(st: dict) -> tuple[int, int]:
    """(right, counted) today: readings at |score| >= SKEW_MIN_SCORE whose price SKEW_HORIZON_MIN
    minutes later moved the way the skew pointed."""
    h = st.get("skew_hist") or []
    by_t = {r["t"]: r["spot"] for r in h}
    right = n = 0
    for r in h:
        if abs(r["score"]) < SKEW_MIN_SCORE:
            continue
        later = by_t.get(r["t"] + timedelta(minutes=SKEW_HORIZON_MIN))
        if later is None or later == r["spot"]:
            continue
        n += 1
        right += (later > r["spot"]) == (r["score"] > 0)
    return right, n


def log_reading(log_dir: str, sym: str, r: dict) -> None:
    """Append to logs/skew_<date>.jsonl so the hit rate can be measured over weeks. Never raises."""
    try:
        os.makedirs(log_dir, exist_ok=True)
        with open(os.path.join(log_dir, f"skew_{r['t']:%Y-%m-%d}.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps({"t": r["t"].isoformat(), "sym": sym, "spot": r["spot"], "score": r["score"],
                                "votes": r["votes"]}) + "\n")
    except OSError:
        pass
