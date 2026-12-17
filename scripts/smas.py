"""Daily simple moving averages under the spot price (user's request): 10-, 50- and 200-day SMA of
the daily closes, each with the date it was last breached.

- SMA now = average of the last N COMPLETED daily closes (today's partial day excluded).
- A breach (user's choice: intraday touch-through) = a day whose high-low range spans that
  day's SMA level (the average of the N closes before that day). Today counts when today's
  session range (5-min candles + live spot) spans the current SMA.
- Daily bars are stamped 00:00Z: their date is the stamped calendar date (never converted to
  Eastern, which would shift them a day).
Information only: never a signal.
"""
from __future__ import annotations

from datetime import date

PERIODS = (10, 50, 200)


def parse_daily(rows: list[dict] | None, today: date) -> list[dict]:
    """Robinhood daily historicals -> [{d, high, low, close}] before today, sorted by date."""
    out = []
    for r in rows or []:
        try:
            d = date.fromisoformat(str(r["begins_at"])[:10])
            bar = {"d": d, "high": float(r["high_price"]), "low": float(r["low_price"]),
                   "close": float(r["close_price"])}
        except (KeyError, TypeError, ValueError):
            continue
        if d < today and not r.get("interpolated"):
            out.append(bar)
    out.sort(key=lambda b: b["d"])
    return out


def sma_line(days: list[dict], n: int, spot: float | None, today: date,
             today_high: float | None = None, today_low: float | None = None) -> dict | None:
    """{'n','sma','side','breach_date','breach_price'} or None when fewer than n days exist."""
    if len(days) < n:
        return None
    closes = [b["close"] for b in days]
    sma = sum(closes[-n:]) / n
    side = None if spot is None else ("above" if spot >= sma else "below")
    if today_high is not None and today_low is not None and today_low <= sma <= today_high:
        return {"n": n, "sma": sma, "side": side, "breach_date": today, "breach_price": sma}
    run = sum(closes[-n - 1:-1]) if len(closes) > n else None   # rolling sum of the n closes before day i
    for i in range(len(days) - 1, n - 1, -1):
        level = run / n
        if days[i]["low"] <= level <= days[i]["high"]:
            return {"n": n, "sma": sma, "side": side, "breach_date": days[i]["d"], "breach_price": level}
        run += closes[i - n - 1] - closes[i - 1] if i - n - 1 >= 0 else 0
        if i - n - 1 < 0:
            break
    return {"n": n, "sma": sma, "side": side, "breach_date": None, "breach_price": None}


def view(days: list[dict], spot: float | None, today: date, today_bars: list[dict] | None = None) -> list[dict]:
    """The 10 / 50 / 200-day lines (None entries for periods without enough history)."""
    hi = lo = None
    tb = [b for b in (today_bars or []) if b["t"].date() == today]
    if tb or spot is not None:
        highs = [b["high"] for b in tb] + ([spot] if spot is not None else [])
        lows = [b["low"] for b in tb] + ([spot] if spot is not None else [])
        hi, lo = max(highs), min(lows)
    return [sma_line(days, n, spot, today, hi, lo) or {"n": n, "missing": len(days)} for n in PERIODS]
