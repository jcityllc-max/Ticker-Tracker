from datetime import datetime, time
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd
from mcp.server.fastmcp import FastMCP

# NOTE (Claude): This is the user's Automated Take Action Report engine as pasted on 2026-12-09.
# The paste was cut off inside evaluate_ticker_row's final `else:` branch. Lines marked
# "RECONSTRUCTED" were rebuilt from the earlier version of this engine; lines marked
# "TRIGGER LOCK" were added so locked triggers can be passed in (see take_action_session.py).
# Everything else is unchanged.

mcp = FastMCP("AutomatedTakeActionReport")

EST = ZoneInfo("America/New_York")

WATCHLIST = [
    "META", "TSLA", "AMD", "SOXL", "NVDA", "MU",
    "MSFT", "NBIS", "AVGO", "ZS", "CRWD", "MRVL"
]

# Dynamic 3-Regime Range Engine Multipliers
ATR_MULTIPLIERS = {
    "SOXL": 0.90, "NVDA": 0.90,
    "AMD": 0.88,  "NBIS": 0.88, "AVGO": 0.88,
    "TSLA": 0.85, "MU": 0.85,   "ZS": 0.85, "CRWD": 0.85, "MRVL": 0.85,
    "META": 0.82, "MSFT": 0.82,
}

# Holding Period Profile by Volatility Regime
HOLDING_PERIODS = {
    "AMD": "3–5 min", "SOXL": "3–5 min", "NVDA": "3–5 min",
    "TSLA": "5–7 min", "ZS": "5–7 min",
    "META": "4–6 min", "MU": "4–6 min", "MSFT": "4–6 min",
    "NBIS": "4–6 min", "AVGO": "4–6 min", "CRWD": "4–6 min", "MRVL": "4–6 min",
}


def resolve_dynamic_anchor(now_est: Optional[datetime] = None) -> Dict:
    """
    Implements the Dynamic Session Calculation Anchor:
    - 11:00 AM to 3:30 PM EST -> Same-Day Remaining Range (to 4:00 PM Close)
    - 3:30 PM to 11:00 AM EST (next day) -> Full 24-Hour Anchor Window
    """
    dt = now_est or datetime.now(EST)
    t = dt.time()

    if time(11, 0) <= t < time(15, 30):
        # Decay factor scales remaining range from 11:00 AM (0.68) down toward 3:30 PM (0.28)
        minutes_past_11 = (dt.hour - 11) * 60 + dt.minute
        progress = min(max(minutes_past_11 / 270.0, 0.0), 1.0)
        time_scale = round(0.68 - (0.40 * progress), 2)
        return {
            "regime": "Same-Day Remaining Range",
            "window_label": "11:00 AM → 4:00 PM Close",
            "execute_window": "Now – 3:45 PM (Same-Day Window)",
            "abandon_rule": "At 3:55 PM Close Flip",
            "time_scale": time_scale,
        }
    else:
        return {
            "regime": "24-Hour Anchor Window",
            "window_label": "3:30 PM → 11:00 AM EST",
            "execute_window": "Now – 10:55 AM (24H Window)",
            "abandon_rule": "At 11:00 AM Anchor Flip",
            "time_scale": 1.00,
        }


def compute_dmx_adx_volume(df: pd.DataFrame, period: int = 14) -> Dict:
    """
    Computes DMX State & Score (-100 to +100), Tier (Flat / Weak / Strong),
    ADX Spot & Directional Status, and Volume Level & Velocity.
    """
    high = df["high"]
    low = df["low"]
    close = df["close"]
    vol = df["volume"]

    tr = pd.concat([
        high - low,
        (high - close.shift(1)).abs(),
        (low - close.shift(1)).abs(),
    ], axis=1).max(axis=1)

    up_move = high - high.shift(1)
    down_move = low.shift(1) - low

    plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
    minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)

    atr = tr.ewm(alpha=1 / period, adjust=False).mean()
    plus_di = 100 * (pd.Series(plus_dm, index=df.index).ewm(alpha=1 / period, adjust=False).mean() / atr)
    minus_di = 100 * (pd.Series(minus_dm, index=df.index).ewm(alpha=1 / period, adjust=False).mean() / atr)

    dx = 100 * ((plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan))
    adx_series = dx.ewm(alpha=1 / period, adjust=False).mean()

    adx_now = float(adx_series.iloc[-1])
    adx_prev = float(adx_series.iloc[-2])
    p_di = float(plus_di.iloc[-1])
    m_di = float(minus_di.iloc[-1])

    di_spread = (p_di - m_di) / max((p_di + m_di), 1.0)
    dmx_score = int(np.clip(round(di_spread * min(adx_now * 2.5, 100.0)), -100, 100))

    abs_score = abs(dmx_score)
    dmx_tier = "Strong" if abs_score >= 65 else ("Weak" if abs_score >= 35 else "Flat")

    adx_expanding = adx_now > adx_prev
    dominant_side = "Call" if p_di >= m_di else "Put"
    adx_status = (
        f"{adx_now:.1f} (Expanding in Direction of {dominant_side})"
        if adx_expanding
        else f"{adx_now:.1f} (Regressing Away from {dominant_side})"
    )

    vol_now = float(vol.iloc[-1])
    vol_avg_20 = float(vol.iloc[-21:-1].mean()) if len(vol) > 21 else float(vol.mean())
    vol_prev = float(vol.iloc[-2])

    vol_ratio = vol_now / max(vol_avg_20, 1.0)
    vol_level = "Elevated" if vol_ratio >= 1.25 else ("Normal" if vol_ratio >= 0.80 else "Low")
    vol_trend = (
        "Expanding" if vol_now > vol_prev * 1.08
        else ("Regressing" if vol_now < vol_prev * 0.92 else "Flat")
    )

    return {
        "dmx_score": dmx_score,
        "dmx_tier": dmx_tier,
        "adx_spot": round(adx_now, 1),
        "adx_expanding": adx_expanding,
        "adx_status": adx_status,
        "vol_now_m": round(vol_now / 1e6, 2),
        "vol_level": vol_level,
        "vol_trend": vol_trend,
        # MOMENTUM: raw values added for the session's 1-minute momentum rule (user's request)
        "adx_raw": adx_now, "adx_prev_raw": adx_prev, "plus_di": p_di, "minus_di": m_di,
    }


def compute_gamma_from_chain(spot: float, options_chain: List[Dict]) -> Dict:
    """
    Calculates Net GEX ($) and Zero-Gamma Neutrality Level directly from
    Robinhood options chain rows: [{'strike': float, 'type': 'call'|'put', 'gamma': float, 'oi': int}]
    """
    if not options_chain:
        return {
            "gamma_state": "Gamma Flip Zone",
            "zero_gamma_level": round(spot, 2),
            "distance_dollars": 0.0,
            "distance_pct": 0.0,
        }

    strike_gex: Dict[float, float] = {}
    total_net_gex = 0.0

    for row in options_chain:
        strike = float(row["strike"])
        gamma = float(row.get("gamma", 0.0))
        oi = float(row.get("oi", 0.0))
        sign = 1.0 if row["type"].lower() == "call" else -1.0
        gex = sign * gamma * oi * 100.0 * (spot ** 2) * 0.01
        strike_gex[strike] = strike_gex.get(strike, 0.0) + gex
        total_net_gex += gex

    sorted_strikes = sorted(strike_gex.keys())
    zero_gamma = min(sorted_strikes, key=lambda s: abs(strike_gex[s]))

    # Interpolate exact sign flip if adjacent strikes cross zero
    for i in range(len(sorted_strikes) - 1):
        s1, s2 = sorted_strikes[i], sorted_strikes[i + 1]
        g1, g2 = strike_gex[s1], strike_gex[s2]
        if (g1 <= 0 <= g2) or (g2 <= 0 <= g1):
            denom = abs(g1) + abs(g2)
            zero_gamma = s1 + (s2 - s1) * (abs(g1) / denom) if denom > 0 else s1
            break

    diff_dollars = zero_gamma - spot
    diff_pct = (diff_dollars / spot) * 100.0

    if abs(diff_pct) <= 0.90:
        gamma_state = "Gamma Flip Zone"
    elif spot > zero_gamma and total_net_gex >= 0:
        gamma_state = "Long Gamma"
    else:
        gamma_state = "Short Gamma"

    return {
        "gamma_state": gamma_state,
        "zero_gamma_level": round(zero_gamma, 2),
        "distance_dollars": round(diff_dollars, 2),
        "distance_pct": round(diff_pct, 2),
    }


def evaluate_ticker_row(item: Dict, anchor: Dict) -> Dict:
    """
    Processes one ticker payload and returns structured metrics + Markdown cells.
    """
    symbol = item["ticker"].upper()
    prior_close = float(item["prior_close"])
    spot = float(item["live_spot"])
    sess_high = float(item["session_high"])
    sess_low = float(item["session_low"])
    vwap = float(item["vwap"])
    atr_5 = float(item["atr_5"])
    macro_driver = item.get("macro_driver", "Monitoring FOMC & sector flow.")
    corp_driver = item.get("corp_driver", "Intraday order-book rotation.")
    open_imb = item.get("open_imbalance", "Flat (0.00M)")
    moc_imb = item.get("moc_imbalance", "Pending")
    prior_action = item.get("prior_action")
    exhaustion_spot = item.get("exhaustion_spot")
    active_side = item.get("active_position_side")

    df = pd.DataFrame(item["bars"])
    dmx = compute_dmx_adx_volume(df)
    gamma = compute_gamma_from_chain(spot, item.get("options_chain", []))

    base_mult = ATR_MULTIPLIERS.get(symbol, 0.85)
    eff_mult = round(base_mult * anchor["time_scale"], 2)
    half_band = round(eff_mult * atr_5, 2)
    range_high = round(spot + half_band, 2)
    range_low = round(spot - half_band, 2)

    # Dynamic Call / Put Execution Triggers
    call_trigger = round(max(spot + 0.35 * half_band, vwap + 0.15 * half_band), 2)
    put_trigger = round(min(spot - 0.35 * half_band, vwap - 0.15 * half_band), 2)
    live_call_trigger, live_put_trigger = call_trigger, put_trigger  # TRIGGER LOCK
    if item.get("locked_call_trigger") is not None:                  # TRIGGER LOCK: a locked level
        call_trigger = round(float(item["locked_call_trigger"]), 2)   # replaces the live one, which is
    if item.get("locked_put_trigger") is not None:                   # always beyond spot and so can
        put_trigger = round(float(item["locked_put_trigger"]), 2)     # never be crossed on its own.
    call_tp = round(spot + 0.88 * max(range_high - spot, 0.25), 2)
    put_tp = round(spot - 0.88 * max(spot - range_low, 0.25), 2)

    score = dmx["dmx_score"]
    expanding = dmx["adx_expanding"]
    vol_trend = dmx["vol_trend"]

    # Algorithmic Action State Machine
    if active_side == "Call" and (spot < vwap or (not expanding and score < 20)):
        action_md = f"🚨 **Exit Fast** *(Prior: Buy Call -> Lost VWAP / ADX Regressing)*"
        signal_code = "EXIT_FAST"
    elif active_side == "Put" and (spot > vwap or (not expanding and score > -20)):
        action_md = f"🚨 **Exit Fast** *(Prior: Buy Put -> Reclaimed VWAP / ADX Regressing)*"
        signal_code = "EXIT_FAST"
    elif prior_action == "Buy Put" and spot > vwap and score >= 35 and vol_trend != "Regressing":
        exh = f"${exhaustion_spot:.2f}" if exhaustion_spot else f"${sess_low:.2f}"
        action_md = f"🔄 **Reversal Detected (Put -> Call)**<br>↳ *Exhaustion Spot: **{exh}** | Tends Toward: **Call***"
        signal_code = "REVERSAL_CALL"
    elif prior_action == "Buy Call" and spot < vwap and score <= -35 and vol_trend != "Regressing":
        exh = f"${exhaustion_spot:.2f}" if exhaustion_spot else f"${sess_high:.2f}"
        action_md = f"🔄 **Reversal Detected (Call -> Put)**<br>↳ *Exhaustion Spot: **{exh}** | Tends Toward: **Put***"
        signal_code = "REVERSAL_PUT"
    elif spot >= call_trigger and spot > vwap and score >= 50 and expanding:
        action_md = f"🟢 **Buy Call @ > ${call_trigger:.2f}**<br>↳ *Take Profit @ **${call_tp:.2f}** (Parabolic Climax)*"
        signal_code = "BUY_CALL"
    elif spot <= put_trigger and spot < vwap and score <= -50 and expanding:
        action_md = f"🔴 **Buy Put @ < ${put_trigger:.2f}**<br>↳ *Take Profit @ **${put_tp:.2f}** (Parabolic Climax)*"
        signal_code = "BUY_PUT"
    else:
        delayed = "Call" if spot >= vwap else "Put"
        # RECONSTRUCTED from here to the end of the function (the paste was cut off).
        action_md = (
            f"⏸️ **Wait** *(Delayed: {delayed} | Trapped between Put < ${put_trigger:.2f} "
            f"and Call > ${call_trigger:.2f})*"
        )
        signal_code = "WAIT"

    return {
        "ticker": symbol,
        "prior_close": prior_close,
        "live_spot": spot,
        "session_high": sess_high,
        "session_low": sess_low,
        "vwap": vwap,
        "atr_5": atr_5,
        "anchor": anchor,
        "dmx": dmx,
        "gamma": gamma,
        "eff_mult": eff_mult,
        "half_band": half_band,
        "range_high": range_high,
        "range_low": range_low,
        "call_trigger": call_trigger,
        "put_trigger": put_trigger,
        "live_call_trigger": live_call_trigger,
        "live_put_trigger": live_put_trigger,
        "call_tp": call_tp,
        "put_tp": put_tp,
        "holding_period": HOLDING_PERIODS.get(symbol, "4–6 min"),
        "signal_code": signal_code,
        "action_md": action_md,
        "macro_driver": macro_driver,
        "corp_driver": corp_driver,
        "open_imbalance": open_imb,
        "moc_imbalance": moc_imb,
    }
