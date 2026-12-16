"""The user's "3-Regime" engine (pasted Dec 16 2026; the paste was cut off inside export_batch_json,
which is not needed here). Kept close to the user's code; additions are marked ADDED.

Rules (user's code):
  - Regime by ticker: TSLA = 1 (1-sigma 1-day IV range), META/MSFT/AVGO/ZS/CRWD/MRVL = 2 (asymmetric
    ATR5 range by DMX sign), the rest = 3 (high beta, +/-0.85 x ATR5).
  - Time scaling S_t: 11:46-15:29 ET = sqrt(minutes to 16:00 / 390), else 1.0.
  - Parabolic Climax take-profit = 85% of the way from spot to the projected high (low).
  - Call: DMX >= +60, ADX >= 30 and expanding. Spot above the call trigger = ACTIVE CALL EXECUTION,
    else Call Watch. Puts mirror (DMX <= -60, spot below the put trigger).
  - Before 09:35 only a Watch, and only with pre-9:35 confidence > 65%. From 15:30: Wait.
ADDED: the paste takes call/put triggers as inputs without saying how they are set. Assumed (user
did not choose): call trigger = HIGH of the last completed 5-minute candle, put trigger = its LOW, so
an execution fires the moment price breaks that candle while the setup holds (no lock wait).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, time
from typing import Literal

RegimeType = Literal["REGIME_1_IV", "REGIME_2_ASYM_DMX", "REGIME_3_HIGH_BETA"]

DMX_MIN = 60
ADX_MIN = 30.0
TP_SHARE = 0.85
PRE_CONF = 65.0


@dataclass
class TickerInput:
    ticker: str
    spot: float
    call_trigger: float
    put_trigger: float
    dmx_score: int
    adx_value: float
    adx_expanding: bool
    pre_935_confidence: float
    gamma_flip: float
    atr5: float
    iv_1d: float = 0.0


def get_ticker_regime(ticker: str) -> RegimeType:
    t = ticker.upper()
    if t == "TSLA":
        return "REGIME_1_IV"
    if t in {"META", "MSFT", "AVGO", "ZS", "CRWD", "MRVL"}:
        return "REGIME_2_ASYM_DMX"
    return "REGIME_3_HIGH_BETA"


def compute_time_scaling_factor(now_est: datetime) -> tuple[float, str]:
    t = now_est.time()
    if time(11, 46) <= t <= time(15, 29):
        close_dt = now_est.replace(hour=16, minute=0, second=0, microsecond=0)
        mins_rem = max(0.0, (close_dt - now_est).total_seconds() / 60.0)
        s_t = round(math.sqrt(mins_rem / 390.0), 4)
        return s_t, f"Rest-of-Session Scaled (S_t = {s_t:.3f})"
    return 1.0, "Full 24-Hr Window (S_t = 1.0)"


def compute_projected_range(data: TickerInput, s_t: float) -> tuple[float, float, str]:
    regime = get_ticker_regime(data.ticker)
    p0 = data.spot
    if regime == "REGIME_1_IV" and data.iv_1d > 0:
        sigma = p0 * (data.iv_1d / math.sqrt(252.0)) * s_t
        return round(p0 + sigma, 2), round(p0 - sigma, 2), f"Regime 1 1σ 1D IV (±${sigma:.2f} | S_t={s_t:.2f})"
    if regime == "REGIME_2_ASYM_DMX":
        up, dn = (0.65, 0.35) if data.dmx_score >= 0 else (0.35, 0.65)
        up, dn = up * data.atr5 * s_t, dn * data.atr5 * s_t
        bias = "Bull DMX" if data.dmx_score >= 0 else "Bear DMX"
        return round(p0 + up, 2), round(p0 - dn, 2), f"Regime 2 {bias} (+${up:.2f} / -${dn:.2f} | S_t={s_t:.2f})"
    # Regime 3, and ADDED: Regime 1 falls back to it while no IV reading is available
    band = 0.85 * data.atr5 * s_t
    label = "Regime 3 High-Beta" if regime != "REGIME_1_IV" else "Regime 1 (no IV yet: 0.85×ATR5)"
    return round(p0 + band, 2), round(p0 - band, 2), f"{label} (±${band:.2f} | S_t={s_t:.2f})"


def evaluate(data: TickerInput, now_est: datetime) -> dict:
    """{'state', 'call_trigger', 'put_trigger', 'call_tp', 'put_tp', 'projected_high', 'projected_low',
    'range_note', 's_t', 'why'} for one ticker now."""
    t = now_est.time()
    s_t, window = compute_time_scaling_factor(now_est)
    hi, lo, note = compute_projected_range(data, s_t)
    call_tp = round(data.spot + TP_SHARE * (hi - data.spot), 2)
    put_tp = round(data.spot - TP_SHARE * (data.spot - lo), 2)
    pre = t < time(9, 35)
    state, why = "Wait", ""
    bull = data.dmx_score >= DMX_MIN and data.adx_value >= ADX_MIN and data.adx_expanding
    bear = data.dmx_score <= -DMX_MIN and data.adx_value >= ADX_MIN and data.adx_expanding
    if time(15, 30) <= t <= time(16, 0):
        why = "post-3:30 PM abandon cutoff"
    elif bull or bear:
        side = "Call" if bull else "Put"
        if pre:
            state = f"{side} Watch" if data.pre_935_confidence > PRE_CONF else "Wait"
            why = "pre-9:35 AM" + ("" if state != "Wait" else f": confidence ≤ {PRE_CONF:.0f}%")
        elif bull and data.spot > data.call_trigger:
            state = "ACTIVE CALL EXECUTION"
        elif bear and data.spot < data.put_trigger:
            state = "ACTIVE PUT EXECUTION"
        else:
            state = f"{side} Watch"
    else:
        need = []
        if abs(data.dmx_score) < DMX_MIN:
            need.append(f"DMX ±{DMX_MIN} (now {data.dmx_score:+d})")
        if data.adx_value < ADX_MIN:
            need.append(f"ADX {ADX_MIN:.0f} (now {data.adx_value:.1f})")
        if not data.adx_expanding:
            need.append("ADX expanding")
        why = "needs " + ", ".join(need)
    return {"state": state, "call_trigger": data.call_trigger, "put_trigger": data.put_trigger,
            "call_tp": call_tp, "put_tp": put_tp, "projected_high": hi, "projected_low": lo,
            "range_note": note, "s_t": s_t, "window": window, "why": why,
            "regime": get_ticker_regime(data.ticker)}


def candle_triggers(bars: list[dict]) -> tuple[float, float] | None:
    """ADDED (assumed trigger rule): last completed 5-min candle's high / low."""
    if not bars:
        return None
    return bars[-1]["high"], bars[-1]["low"]
