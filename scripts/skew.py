"""Directional Skew column (user's request, trimmed): one bullish / bearish lean from how the
option chain has changed since the opening bell, plus one line of those changes. No trend window,
no gamma (it is in the Algorithmic Action column), no scorecard. Information only: never used for
signals or orders. The chain has no history to backtest, so this is a reading, not a prediction.

Votes since the opening snapshot (+1 bullish / -1 bearish / 0):
  p/c      put/call ratio change (-0.05 / +0.05)
  delta    net delta traded, share equivalents (direction IF the contracts were bought)
  premium  premium traded into calls vs puts (1.2x either way)
  iv gap   put IV minus call IV at the money (puts pricier by 1 pt = hedging demand = bearish)
"""
from __future__ import annotations

import options_flow as oflow

PCR_EDGE = 0.05
PREM_EDGE = 1.2
IV_EDGE = 1.0   # volatility points


def votes(st: dict) -> list[tuple[str, int, str]]:
    """[(name, vote, short text)], since the opening snapshot only."""
    out = []
    p = st.get("pcr") or {}
    if p.get("open") and p.get("now"):
        ch = p["now"]["ratio"] - p["open"]["ratio"]
        out.append(("p/c", 1 if ch <= -PCR_EDGE else -1 if ch >= PCR_EDGE else 0, f"P/C {ch:+.2f}"))
    fs = oflow.summary(st, None)
    if fs is None:
        return out
    so = fs["since_open"]
    if so and (so["cv"] + so["pv"]) > 0:
        d = so["delta"]
        out.append(("delta", 1 if d > 0 else -1 if d < 0 else 0, f"net delta {d / 1e3:+,.0f}K sh"))
        c, q = so["cprem"], so["pprem"]
        v = 1 if c >= PREM_EDGE * q and c > 0 else -1 if q >= PREM_EDGE * c and q > 0 else 0
        out.append(("premium", v, f"premium calls {_usd(c)} / puts {_usd(q)}"))
    (civ, piv), (ocv, opv) = fs["iv"], fs["iv_open"]
    if fs["open"] is not None and None not in (civ, piv, ocv, opv):
        ch = ((piv - civ) - (opv - ocv)) * 100
        out.append(("iv gap", -1 if ch >= IV_EDGE else 1 if ch <= -IV_EDGE else 0, f"put-call IV gap {ch:+.1f} pts"))
    return out


def label(score: int, n: int) -> str:
    if n == 0:
        return "waiting for the opening snapshot (9:35)"
    side = "Bullish" if score > 0 else "Bearish" if score < 0 else "Neutral"
    strength = "skew" if abs(score) >= 3 else "lean" if abs(score) >= 2 else ""
    return f"{side} {strength}".strip() + f" ({score:+d} of {n})"


def _usd(n: float) -> str:
    a = abs(n)
    return f"${a / 1e6:.1f}M" if a >= 1e6 else f"${a / 1e3:.0f}K" if a >= 1e3 else f"${a:.0f}"
