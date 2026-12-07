"""Technical-analysis signal engine (pure functions: no network, no orders).

Starter rules on completed 5-minute bars. Every threshold is a field of `SignalConfig`.

BUY_CALL when ALL hold on the last completed bar:
  ADX(14) >= adx_min            trend is strong enough
  close > session VWAP          buyers in control today
  EMA(9) > EMA(21)              short-term trend up
  +DI > -DI                     directional pressure up
  volume >= vol_mult x avg(20)  participation confirms
BUY_PUT is the mirror image (close < VWAP, EMA9 < EMA21, -DI > +DI).

Levels at signal time (spot = live price): take-profit = spot +/- tp_atr x ATR(14),
invalidation stop = spot -/+ stop_atr x ATR(14).
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

EST = ZoneInfo("America/New_York")
BAR_MINUTES = 5


@dataclass
class SignalConfig:
    adx_len: int = 14
    adx_min: float = 25.0
    ema_fast: int = 9
    ema_slow: int = 21
    vol_avg_len: int = 20
    vol_mult: float = 1.5
    atr_len: int = 14
    tp_atr: float = 1.5
    stop_atr: float = 1.0

    @property
    def warmup_bars(self) -> int:
        # ADX needs ~2x its length to settle; EMAs need their slow length.
        return max(2 * self.adx_len + 1, self.ema_slow + 1, self.vol_avg_len + 1, self.atr_len + 1)


# ---------------------------------------------------------------- bars

def parse_bars(raw: list[dict] | None) -> list[dict]:
    """Robinhood historicals -> [{t, open, high, low, close, volume}] sorted by time, bad rows dropped."""
    bars = []
    for r in raw or []:
        if not r or r.get("interpolated"):
            continue
        try:
            bars.append({
                "t": datetime.fromisoformat(r["begins_at"].replace("Z", "+00:00")).astimezone(EST),
                "open": float(r["open_price"]), "high": float(r["high_price"]),
                "low": float(r["low_price"]), "close": float(r["close_price"]),
                "volume": float(r["volume"]),
            })
        except (KeyError, TypeError, ValueError):
            continue
    bars.sort(key=lambda b: b["t"])
    return bars


def completed_bars(bars: list[dict], now: datetime) -> list[dict]:
    """Drop the bar still forming (its 5 minutes have not finished)."""
    return [b for b in bars if b["t"] + timedelta(minutes=BAR_MINUTES) <= now]


# ---------------------------------------------------------------- indicators

def ema(values: list[float], n: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    if len(values) < n:
        return out
    k = 2 / (n + 1)
    prev = sum(values[:n]) / n
    out[n - 1] = prev
    for i in range(n, len(values)):
        prev = values[i] * k + prev * (1 - k)
        out[i] = prev
    return out


def _wilder(values: list[float], n: int) -> list[float | None]:
    """Wilder's smoothing (RMA), seeded with the simple mean of the first n values."""
    out: list[float | None] = [None] * len(values)
    if len(values) < n:
        return out
    prev = sum(values[:n]) / n
    out[n - 1] = prev
    for i in range(n, len(values)):
        prev = (prev * (n - 1) + values[i]) / n
        out[i] = prev
    return out


def true_ranges(bars: list[dict]) -> list[float]:
    trs = []
    for i, b in enumerate(bars):
        if i == 0:
            trs.append(b["high"] - b["low"])
        else:
            pc = bars[i - 1]["close"]
            trs.append(max(b["high"] - b["low"], abs(b["high"] - pc), abs(b["low"] - pc)))
    return trs


def atr(bars: list[dict], n: int = 14) -> list[float | None]:
    return _wilder(true_ranges(bars), n)


def adx(bars: list[dict], n: int = 14) -> tuple[list, list, list]:
    """Wilder ADX. Returns (adx, plus_di, minus_di) aligned to bars; None until warmed up."""
    size = len(bars)
    none = [None] * size
    if size < 2 * n + 1:
        return none[:], none[:], none[:]
    plus_dm, minus_dm = [0.0], [0.0]
    for i in range(1, size):
        up = bars[i]["high"] - bars[i - 1]["high"]
        down = bars[i - 1]["low"] - bars[i]["low"]
        plus_dm.append(up if up > down and up > 0 else 0.0)
        minus_dm.append(down if down > up and down > 0 else 0.0)
    # Smooth from bar 1 (bar 0 has no prior bar).
    tr_s = _wilder(true_ranges(bars)[1:], n)
    pdm_s = _wilder(plus_dm[1:], n)
    mdm_s = _wilder(minus_dm[1:], n)
    pdi, mdi, dx = none[:], none[:], []
    for j in range(len(tr_s)):
        if tr_s[j] is None:
            dx.append(None)
            continue
        p = 100 * pdm_s[j] / tr_s[j] if tr_s[j] else 0.0
        m = 100 * mdm_s[j] / tr_s[j] if tr_s[j] else 0.0
        pdi[j + 1], mdi[j + 1] = p, m
        dx.append(100 * abs(p - m) / (p + m) if (p + m) else 0.0)
    first = next(i for i, v in enumerate(dx) if v is not None)
    adx_tail = _wilder([v for v in dx[first:]], n)
    adx_out = none[:]
    for k, v in enumerate(adx_tail):
        adx_out[first + k + 1] = v
    return adx_out, pdi, mdi


def session_vwap(bars: list[dict], day) -> float | None:
    """VWAP over the given trading day's bars (typical price x volume)."""
    pv = vol = 0.0
    for b in bars:
        if b["t"].date() == day:
            tp = (b["high"] + b["low"] + b["close"]) / 3
            pv += tp * b["volume"]
            vol += b["volume"]
    return pv / vol if vol else None


# ---------------------------------------------------------------- signal

def evaluate(bars: list[dict], spot: float | None = None, cfg: SignalConfig | None = None) -> dict:
    """Evaluate the starter rules on the LAST bar of `bars` (pass completed bars only).

    Returns {"signal": "BUY_CALL"|"BUY_PUT"|None, "ready": bool, "bar_time", "ind": {...},
             "checks": {"call": {...}, "put": {...}}, "levels": {...} | None, "note": str}.
    """
    cfg = cfg or SignalConfig()
    res = {"signal": None, "ready": False, "bar_time": None, "ind": {}, "checks": {}, "levels": None, "note": ""}
    if len(bars) < cfg.warmup_bars:
        res["note"] = f"warming up: {len(bars)}/{cfg.warmup_bars} bars"
        return res
    last = bars[-1]
    closes = [b["close"] for b in bars]
    adx_v, pdi, mdi = adx(bars, cfg.adx_len)
    e_fast = ema(closes, cfg.ema_fast)[-1]
    e_slow = ema(closes, cfg.ema_slow)[-1]
    atr_v = atr(bars, cfg.atr_len)[-1]
    vwap = session_vwap(bars, last["t"].date())
    prior = [b["volume"] for b in bars[-cfg.vol_avg_len - 1:-1]]
    vol_avg = sum(prior) / len(prior) if prior else 0.0
    vol_ratio = last["volume"] / vol_avg if vol_avg else 0.0

    ind = {"close": last["close"], "vwap": vwap, "ema_fast": e_fast, "ema_slow": e_slow,
           "adx": adx_v[-1], "plus_di": pdi[-1], "minus_di": mdi[-1], "atr": atr_v,
           "volume": last["volume"], "vol_avg": vol_avg, "vol_ratio": vol_ratio}
    if None in (vwap, e_fast, e_slow, adx_v[-1], pdi[-1], mdi[-1], atr_v):
        res.update(ind=ind, note="indicators not ready")
        return res

    trend = adx_v[-1] >= cfg.adx_min
    volume_ok = vol_ratio >= cfg.vol_mult
    call = {"ADX": trend, "VWAP": last["close"] > vwap, "EMA": e_fast > e_slow,
            "DI": pdi[-1] > mdi[-1], "VOL": volume_ok}
    put = {"ADX": trend, "VWAP": last["close"] < vwap, "EMA": e_fast < e_slow,
           "DI": mdi[-1] > pdi[-1], "VOL": volume_ok}
    signal = "BUY_CALL" if all(call.values()) else "BUY_PUT" if all(put.values()) else None

    res.update(ready=True, bar_time=last["t"], ind=ind, checks={"call": call, "put": put}, signal=signal)
    if signal:
        px = spot if spot is not None else last["close"]
        sign = 1 if signal == "BUY_CALL" else -1
        res["levels"] = {"entry_ref": px,
                         "take_profit": round(px + sign * cfg.tp_atr * atr_v, 2),
                         "stop": round(px - sign * cfg.stop_atr * atr_v, 2)}
    return res


def describe(res: dict) -> str:
    """One-line human commentary for an evaluation."""
    if not res["ready"]:
        return res["note"]
    i = res["ind"]
    def marks(c):
        return " ".join(f"{k}{'+' if v else '-'}" for k, v in c.items())
    call_n, put_n = sum(res["checks"]["call"].values()), sum(res["checks"]["put"].values())
    head = (f"close {i['close']:.2f} | VWAP {i['vwap']:.2f} | EMA9/21 {i['ema_fast']:.2f}/{i['ema_slow']:.2f} | "
            f"ADX {i['adx']:.1f} (+DI {i['plus_di']:.1f} / -DI {i['minus_di']:.1f}) | "
            f"vol {i['vol_ratio']:.1f}x avg | ATR {i['atr']:.2f}")
    return f"{head} || CALL {call_n}/5 [{marks(res['checks']['call'])}]  PUT {put_n}/5 [{marks(res['checks']['put'])}]"
