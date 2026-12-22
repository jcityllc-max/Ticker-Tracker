"""Volume traded since the opening bell vs the usual volume by the same time of day (user's request).

Usual = average, over the last LOOKBACK_DAYS sessions of hourly candles, of the volume traded from 9:30
up to the same clock time (the hour that time falls in counted pro rata). Pure: no network.
"""
from datetime import datetime, time, timedelta

OPEN, CLOSE = time(9, 30), time(16, 0)
LOOKBACK_DAYS = 20
HIGH, LOW = 1.2, 0.8          # ratio to usual: >= 1.2 HIGH, <= 0.8 LOW, otherwise FLAT (normal)


def usual_by(hist_h: list[dict], t: time, days: int = LOOKBACK_DAYS) -> float | None:
    by_day: dict = {}
    for b in hist_h or []:
        by_day.setdefault(b["t"].date(), []).append(b)
    vals = []
    for d in sorted(by_day)[-days:]:
        bars = by_day[d]
        tz = bars[0]["t"].tzinfo
        cut, close = datetime.combine(d, t, tzinfo=tz), datetime.combine(d, CLOSE, tzinfo=tz)
        tot = 0.0
        for b in bars:
            start = b["t"]
            end = min(start + timedelta(hours=1), close)
            if end <= start:
                continue
            if end <= cut:
                tot += b["volume"]
            elif start < cut:
                tot += b["volume"] * (cut - start).total_seconds() / (end - start).total_seconds()
        if tot > 0:
            vals.append(tot)
    return sum(vals) / len(vals) if vals else None


def pace(hist_h: list[dict], bars: list[dict], today, forming: dict | None = None, now: datetime | None = None) -> dict | None:
    """{vol, usual, ratio, label, at} for today's completed 5-min candles, plus the candle still forming when given
    (user, Dec 22 2026: volume took too long after the open; the usual is then taken up to `now`), or None before any."""
    tb = [b for b in bars or [] if b["t"].date() == today]
    live = forming if forming and forming.get("t") and forming["t"].date() == today and forming.get("volume") else None
    if not tb and not live:
        return None
    at = tb[-1]["t"] + timedelta(minutes=5) if tb else live["t"]
    vol = sum(b["volume"] for b in tb)
    if live and now is not None and now > live["t"]:
        vol += live["volume"]
        at = max(at, min(now, live["t"] + timedelta(minutes=5)))
    usual = usual_by(hist_h, at.time())
    ratio = vol / usual if usual else None
    label = None if ratio is None else "HIGH" if ratio >= HIGH else "LOW" if ratio <= LOW else "FLAT"
    return {"vol": vol, "usual": usual, "ratio": ratio, "label": label, "at": at}


def recent_pace(hist_h: list[dict], bars: list[dict], today, minutes: int = 30) -> float | None:
    """Volume of today's last `minutes` of completed 5-min candles vs the usual for the same clock window."""
    tb = [b for b in bars or [] if b["t"].date() == today]
    if not tb:
        return None
    end = tb[-1]["t"] + timedelta(minutes=5)
    start = max(end - timedelta(minutes=minutes), datetime.combine(today, OPEN, tzinfo=end.tzinfo))
    vol = sum(b["volume"] for b in tb if b["t"] >= start)
    hi, lo = usual_by(hist_h, end.time()), usual_by(hist_h, start.time()) if start.time() > OPEN else 0.0
    usual = None if hi is None or lo is None else hi - lo
    return vol / usual if usual else None


def fmt(v: float) -> str:
    return f"{v / 1e9:.2f}B" if v >= 1e9 else f"{v / 1e6:.2f}M" if v >= 1e6 else f"{v / 1e3:.1f}K" if v >= 1e3 else f"{v:.0f}"
