"""Intraday options flow from Robinhood option-chain snapshots (user's request: see how put and
call contracts are shifting during the session, to help projections). Information only: nothing
here feeds a signal or an order.

Each snapshot holds every fetched contract's cumulative day volume, open interest, mark, delta and
implied volatility. Comparing two snapshots gives what traded in between:
  - put/call volume ratio for today, since the opening value, and for the last FLOW_WINDOW_MIN
  - premium traded into calls vs puts (volume x mark x 100)
  - net delta traded, in share equivalents (volume x delta x 100; call delta > 0, put delta < 0).
    Robinhood does not say whether a trade was a buy or a sell, so this is the direction IF the
    contracts were bought (the usual reading of opening flow)
  - the strikes where volume is piling in, with volume / open interest (> 1 = mostly new positions)
  - call wall / put wall (strike with the most open interest + volume above / below spot) and how
    it moved since the open
  - at-the-money implied volatility for calls and puts, and its change since the open
"""
from __future__ import annotations

from datetime import datetime, time as dtime, timedelta

FLOW_WINDOW_MIN = 15
FLOW_OPEN = dtime(9, 35)      # opening snapshot: first one from 9:35 (5 minutes of volume)
FLOW_LATE = dtime(9, 45)      # a first snapshot after this is labelled as a late start
FLOW_KEEP = 16                # snapshots kept per ticker (with 2-min refreshes: about 30 minutes)
LEAN_PCR = (0.8, 1.25)        # window put/call below / above this = call / put leaning
VOI_EDGE = 1.2                # call vol/OI vs put vol/OI: >= 1.2x bullish (green), <= 1/1.2 bearish (red)


def snapshot(rows: list[dict], spot: float, now: datetime) -> dict | None:
    """rows: fetch_chain_greeks output with 'vol', 'oi', 'mark', 'delta', 'iv'."""
    c = {}
    for r in rows:
        if r.get("vol") is None:
            continue
        c[(r["type"], r["strike"])] = {"vol": r["vol"], "oi": r.get("oi") or 0.0, "mark": r.get("mark"),
                                       "delta": r.get("delta"), "iv": r.get("iv"),
                                       "gamma": r.get("gamma")}
    return {"t": now, "spot": spot, "c": c} if c else None


def update_flow(st: dict, rows: list[dict], spot: float, now: datetime) -> None:
    snap = snapshot(rows, spot, now)
    if snap is None or now.time() < dtime(9, 30):
        return
    f = st.get("flow")
    if not f or f["day"] != now.date():
        f = st["flow"] = {"day": now.date(), "open": None, "snaps": []}
    f["snaps"].append(snap)
    del f["snaps"][:-FLOW_KEEP]
    if f["open"] is None and now.time() >= FLOW_OPEN:
        f["open"] = dict(snap, late=now.time() > FLOW_LATE)


def traded(a: dict, b: dict) -> dict:
    """What traded between snapshot a (older) and b (newer), on the contracts both hold."""
    out = {"cv": 0.0, "pv": 0.0, "cprem": 0.0, "pprem": 0.0, "delta": 0.0, "csh": 0.0, "psh": 0.0, "hot": [], "min": 0.0}
    ivw = {"call": [0.0, 0.0], "put": [0.0, 0.0]}   # volume-weighted IV change of the contracts that traded
    out["min"] = (b["t"] - a["t"]).total_seconds() / 60.0
    for k, nb in b["c"].items():
        na = a["c"].get(k)
        if na is None:
            continue
        dv = max(0.0, nb["vol"] - na["vol"])
        if dv <= 0:
            continue
        kind = "cv" if k[0] == "call" else "pv"
        out[kind] += dv
        if nb["mark"] is not None:
            out["cprem" if k[0] == "call" else "pprem"] += dv * nb["mark"] * 100
        if nb["delta"] is not None:
            out["delta"] += dv * nb["delta"] * 100
            out["csh" if k[0] == "call" else "psh"] += dv * abs(nb["delta"]) * 100   # dealer hedge, shares
        if nb.get("iv") is not None and na.get("iv") is not None:
            ivw[k[0]][0] += dv * (nb["iv"] - na["iv"])
            ivw[k[0]][1] += dv
        out["hot"].append({"type": k[0], "strike": k[1], "dv": dv, "vol": nb["vol"], "oi": nb["oi"]})
    out["hot"].sort(key=lambda h: -h["dv"])
    out["civ"] = ivw["call"][0] / ivw["call"][1] if ivw["call"][1] else None
    out["piv"] = ivw["put"][0] / ivw["put"][1] if ivw["put"][1] else None
    out["pcr"] = out["pv"] / out["cv"] if out["cv"] > 0 else None
    return out


def walls(s: dict) -> dict:
    """Call wall: call strike at/above spot with the most open interest + today's volume; put wall
    mirrors it below spot."""
    out = {}
    for side, ok in (("call", lambda k: k >= s["spot"]), ("put", lambda k: k <= s["spot"])):
        cands = [(v["oi"] + v["vol"], k[1]) for k, v in s["c"].items() if k[0] == side and ok(k[1])]
        out[side] = max(cands)[1] if cands else None
    return out


def max_pain(s: dict) -> float | None:
    """Strike where the open contracts would pay their holders the least at expiry (the fetched strikes
    only, within CHAIN_STRIKE_PCT of spot)."""
    oi = [(k[0], k[1], v["oi"]) for k, v in s["c"].items() if v["oi"] > 0]
    if not oi:
        return None
    def payout(x: float) -> float:
        return sum(n * (max(0.0, x - k) if t == "call" else max(0.0, k - x)) for t, k, n in oi)
    return min(sorted({k for _, k, _ in oi}), key=payout)


def dealer_pin(s: dict) -> float | None:
    """Strike with the most gamma x open interest (calls + puts): where dealer hedging tends to hold
    price into the close."""
    g = {}
    for (t, k), v in s["c"].items():
        if v.get("gamma") and v["oi"] > 0:
            g[k] = g.get(k, 0.0) + v["gamma"] * v["oi"]
    return max(g, key=g.get) if g else None


def atm_iv(s: dict) -> tuple[float | None, float | None]:
    strikes = sorted({k[1] for k in s["c"]}, key=lambda x: abs(x - s["spot"]))
    for k in strikes:
        c, p = s["c"].get(("call", k)), s["c"].get(("put", k))
        if c and p and c["iv"] is not None and p["iv"] is not None:
            return c["iv"], p["iv"]
    return None, None


def day_totals(s: dict) -> dict:
    cv = sum(v["vol"] for k, v in s["c"].items() if k[0] == "call")
    pv = sum(v["vol"] for k, v in s["c"].items() if k[0] == "put")
    return {"cv": cv, "pv": pv, "pcr": pv / cv if cv > 0 else None}


def summary(st: dict, now: datetime) -> dict | None:
    """Everything the report shows for one ticker, or None before the first snapshot."""
    f = st.get("flow")
    if not f or not f["snaps"]:
        return None
    snaps, last, op = f["snaps"], f["snaps"][-1], f.get("open")
    target = last["t"] - timedelta(minutes=FLOW_WINDOW_MIN)
    older = [s for s in snaps[:-1] if s["t"] <= target] or snaps[:-1]
    win = traded(older[-1], last) if older else None
    since = traded(op, last) if op and op is not last else None
    out = {"t": last["t"], "spot": last["spot"], "today": day_totals(last), "window": win, "since_open": since,
           "open": op, "walls": walls(last), "max_pain": max_pain(last), "pin": dealer_pin(last), "walls_open": walls(op) if op else None,
           "iv": atm_iv(last), "iv_open": atm_iv(op) if op else (None, None)}
    out["lean"] = lean(win)
    return out


# DEALER HEDGE FLOW (user, Dec 30 2026: "know when dealers sell calls meaning they must buy shares, and when dealers
# sell puts meaning they must sell shares"). ESTIMATE: Robinhood gives no trade side, so new volume is assumed to be
# customers buying from dealers. Dealers short calls hedge by BUYING call delta x 100 shares per contract; dealers short
# puts hedge by SELLING |put delta| x 100. Information only, never a signal; not backtested (no option-chain history).
HEDGE_SIDE = 0.20   # direction only when one side is >= 60% of the hedging (net >= 20% of the total), else balanced


# WHO STARTED THE TRADE (user, Dec 31 2026: "If that bullish signal were to interact with the prevailing IV it would
# be able to decipher if its the dealer buying or the trader buying ... When IV increases it signal dealer selling"):
# heavy volume with the traded contracts' IV RISING = traders paying up (buying), dealers SELLING them; IV FALLING =
# traders selling, dealers BUYING. IV flat = unclear (the old assumption, traders buying, is kept for the hedge).
IV_SIDE_EDGE = 0.005   # 0.5 volatility points, volume-weighted over the contracts that traded


def who(w: dict | None, side: str) -> str | None:
    """'bought' (traders bought, dealers sold) / 'sold' (traders sold, dealers bought) / None (IV flat or unknown)."""
    d = (w or {}).get("civ" if side == "call" else "piv")
    return None if d is None else "bought" if d >= IV_SIDE_EDGE else "sold" if d <= -IV_SIDE_EDGE else None


def hedge_parts(w: dict) -> tuple[float, float]:
    """Signed dealer share hedging (+ buy / - sell) from calls and from puts. Dealers SHORT calls (traders bought) buy
    shares, LONG calls (traders sold) sell; dealers SHORT puts sell shares, LONG puts buy."""
    c, p = w.get("csh", 0.0), w.get("psh", 0.0)
    return (-c if who(w, "call") == "sold" else c), (p if who(w, "put") == "sold" else -p)


def hedge_net(w: dict) -> float:
    return sum(hedge_parts(w))


def hedge_dir(w: dict | None) -> str | None:
    if not w:
        return None
    tot, net = w.get("csh", 0.0) + w.get("psh", 0.0), hedge_net(w)
    if tot <= 0:
        return None
    return "BUY" if net >= HEDGE_SIDE * tot else "SELL" if net <= -HEDGE_SIDE * tot else "BALANCED"


def dealer_hedge(st: dict, now: datetime) -> dict | None:
    """Last FLOW_WINDOW_MIN window: shares dealers buy (calls sold) / sell (puts sold), net direction, since when that
    direction has held (consecutive snapshot steps), and the total since the opening snapshot."""
    fs = summary(st, now)
    if not fs or not fs.get("window"):
        return None
    w = fs["window"]
    d = hedge_dir(w)
    if d is None:
        return None
    snaps = st["flow"]["snaps"]
    start = None
    for i in range(len(snaps) - 1, 0, -1):
        if snaps[i - 1]["t"].date() != now.date() or hedge_dir(traded(snaps[i - 1], snaps[i])) != d:
            break
        start = snaps[i - 1]["t"]
    c, p = hedge_parts(w)
    return {"dir": d, "call": c, "put": p, "buy": max(c, 0) + max(p, 0), "sell": -min(c, 0) - min(p, 0), "net": c + p,
            "who": {"call": who(w, "call"), "put": who(w, "put")}, "civ": w.get("civ"), "piv": w.get("piv"),
            "min": w["min"], "start": start, "since_open": fs.get("since_open"), "t": fs["t"]}


def voi_read(st: dict, now) -> dict | None:
    """VOL/OI x IV (user, Dec 31 2026): which side is turning over faster (vol/OI) and, from the IV change of that side's
    traded contracts since the opening snapshot (else the latest window), whether traders BOUGHT it (IV up) or SOLD it
    (IV down). Calls bought / puts sold = bullish; puts bought / calls sold = bearish; IV flat = unclear."""
    v = voi_reading((st.get("pcr") or {}).get("now"))
    if not v:
        return None
    fs = summary(st, now)
    w = fs and (fs.get("since_open") or fs.get("window"))
    heavy = None if v["rel"] is None else "call" if v["rel"] >= VOI_EDGE else "put" if v["rel"] <= 1 / VOI_EDGE else None
    out = dict(v, heavy=heavy, who=None, iv=None, view=0, horizon="since open" if fs and fs.get("since_open") else "last window")
    if heavy and w:
        out["who"], out["iv"] = who(w, heavy), w.get("civ" if heavy == "call" else "piv")
        if out["who"]:
            out["view"] = 1 if (heavy == "call") == (out["who"] == "bought") else -1
    return out


def lean(w: dict | None) -> str:
    """Which way the latest window's flow leans: put/call ratio, premium and net delta must agree."""
    if not w or w["pcr"] is None or (w["cv"] + w["pv"]) <= 0:
        return "not enough flow yet"
    calls = w["pcr"] < LEAN_PCR[0] and w["cprem"] > w["pprem"] and w["delta"] > 0
    puts = w["pcr"] > LEAN_PCR[1] and w["pprem"] > w["cprem"] and w["delta"] < 0
    return "Calls (bullish flow)" if calls else "Puts (bearish / hedging flow)" if puts else "Mixed"


def voi_reading(r: dict | None) -> dict | None:
    """Volume / open interest for calls and puts (today's contracts vs positions held overnight).
    Call vol/OI running VOI_EDGE x the put vol/OI = bullish (green), the reverse = bearish (red),
    else gray. Information only."""
    if not r or not r.get("co") or not r.get("po"):
        return None
    c, p = r["cv"] / r["co"], r["pv"] / r["po"]
    rel = c / p if p > 0 else None
    dot = "gray" if rel is None else "green" if rel >= VOI_EDGE else "red" if rel <= 1 / VOI_EDGE else "gray"
    return {"call": c, "put": p, "rel": rel, "dot": dot}


def gamma_levels(rows: list[dict] | None, spot: float | None) -> dict | None:
    """GAMMA LEVELS (user's request, Dec 23 2026): net dealer gamma exposure per strike, same sign convention as the
    engine's zero-gamma math (calls +, puts -, gamma x OI x 100 x spot^2 x 1%). Long gamma = strike with the largest
    positive GEX, short gamma = strike with the most negative GEX. Information only, never a signal; not backtested."""
    if not rows or not spot:
        return None
    gex: dict = {}
    for r in rows:
        g, oi = r.get("gamma") or 0.0, r.get("oi") or 0.0
        sign = 1.0 if str(r.get("type", "")).lower() == "call" else -1.0
        gex[float(r["strike"])] = gex.get(float(r["strike"]), 0.0) + sign * g * oi * 100.0 * spot * spot * 0.01
    if not gex:
        return None
    lg = max(gex, key=gex.get)
    sg = min(gex, key=gex.get)
    return {"long": lg if gex[lg] > 0 else None, "long_gex": gex[lg] if gex[lg] > 0 else None,
            "short": sg if gex[sg] < 0 else None, "short_gex": gex[sg] if gex[sg] < 0 else None}
