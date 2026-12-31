"""Shared fakes for Take Action tests: synthetic market, simulated clock, fake Robinhood."""
import os, sys, tempfile, types
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
os.environ.update(RH_USERNAME="u", RH_PASSWORD="p")

import robinhood_executor as ex
import ta_signals as ta
import take_action_session as tas
tas.PINS_FILE = os.path.join(tempfile.mkdtemp(), 'pins_last.json')   # final pins to a temp file in tests
tas.FLOW_DIR = tempfile.mkdtemp()   # saved option-chain snapshots go to a temp dir in tests

EST = ex.EST
at = lambda h, m, s=0: datetime(2026, 12, 9, h, m, s, tzinfo=EST)   # a Wednesday



class Market:
    """One ticker's 5-min bars: quiet prior days, then a price path from `path(minutes_since_open)`."""
    def __init__(s, sym="TSLA", base=400.0, path=lambda m: 0.0, vol=lambda m: 1_000_000, daily_range=4.0):
        s.sym, s.base, s.path, s.vol = sym, base, path, vol
        s.bars = []   # (begin, open, close, volume)
        import math
        noise = lambda i: 0.25 * math.sin(1.7 * i) + 0.15 * math.sin(0.37 * i)   # deterministic chop
        n = 0
        for d in range(3, 0, -1):          # three choppy prior sessions for indicator warm-up
            t = at(9, 30) - timedelta(days=d)
            px = base
            for i in range(78):
                n += 1
                o, px = px, base + noise(n)
                s.bars.append((t + timedelta(minutes=5 * i), o, px, 1_000_000))
        t = at(9, 30)
        while t < at(16, 0):
            n += 1
            m = (t - at(9, 30)).total_seconds() / 60
            o, px = px, base + path(m + 5) + 0.3 * noise(n)
            s.bars.append((t, o, px, vol(m)))
            t += timedelta(minutes=5)
        s.daily_range = daily_range

    def spot(s, now):
        for b, o, c, v in s.bars:
            if b <= now < b + timedelta(minutes=5):
                return o + (c - o) * (now - b).total_seconds() / 300
        return s.bars[-1][2]

    def intraday_raw(s, now):
        rows = []
        for b, o, c, v in s.bars:
            if b > now:
                break
            rows.append({"begins_at": b.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
                         "open_price": f"{o:.4f}", "close_price": f"{c:.4f}",
                         "high_price": f"{max(o, c) + 0.05 + 0.04 * abs(__import__('math').sin(b.minute)):.4f}",
                         "low_price": f"{min(o, c) - 0.05 - 0.04 * abs(__import__('math').cos(b.minute)):.4f}",
                         "volume": v, "interpolated": False, "symbol": s.sym})
        return rows

    def premarket_raw(s, now):
        """Today's pre-market 5-min candles 8:00-9:25 drifting up 0.5% (only what has started by `now`)."""
        rows, t, px = [], at(8, 0), s.base
        while t < at(9, 30) and t <= now:
            o, px = px, px + s.base * 0.0005
            rows.append({"begins_at": t.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
                         "open_price": f"{o:.4f}", "close_price": f"{px:.4f}", "high_price": f"{px + 0.06:.4f}",
                         "low_price": f"{o - 0.06:.4f}", "volume": 20_000, "interpolated": False, "symbol": s.sym})
            t += timedelta(minutes=5)
        return rows

    def hourly_raw(s, now):
        """30 prior weekdays of hourly candles swinging between base -2% and base +2%: tops near
        +2% and bottoms near -2% are rejected again and again (supply / demand walls)."""
        import math
        rows, d = [], now - timedelta(days=1)
        while len(rows) < 30 * 7:
            if d.weekday() < 5:
                for h in range(7):
                    t = d.replace(hour=9, minute=30, second=0, microsecond=0) + timedelta(hours=h)
                    k = len(rows)
                    c = s.base * (1 + 0.017 * math.sin(k / 2.0))
                    rows.append({"begins_at": t.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
                                 "open_price": f"{c:.4f}", "close_price": f"{c:.4f}",
                                 "high_price": f"{c + s.base * 0.003:.4f}", "low_price": f"{c - s.base * 0.003:.4f}",
                                 "volume": 1e6, "interpolated": False, "symbol": s.sym})
            d -= timedelta(days=1)
        return sorted(rows, key=lambda r: r["begins_at"])

    def daily_raw(s, now):
        rows = []
        for d in range(25, -1, -1):        # includes today's partial bar, which must be ignored
            day = (now - timedelta(days=d)).strftime("%Y-%m-%d")
            c = s.base + (999 if d == 0 else 0)
            rows.append({"begins_at": f"{day}T00:00:00Z", "open_price": str(c), "close_price": str(c),
                         "high_price": str(c + s.daily_range / 2), "low_price": str(c - s.daily_range / 2),
                         "volume": 5e7, "interpolated": False, "symbol": s.sym})
        return rows


class Clock:
    def __init__(s, t): s.t = t
    def now(s): return s.t
    def sleep(s, sec): s.t = s.t + timedelta(seconds=sec)


def fake_rh(mkt: Market, clk: Clock, fills=None, buying_power="5000.00", extrinsic=None):
    """extrinsic(spot, strike) -> time value of a contract (default: flat $1.00)."""
    """fills: list of filled quantities for successive buy/sell orders (default: fully filled)."""
    calls, fills = [], list(fills or [])
    strikes = [round(mkt.base * (1 + k / 100)) for k in range(-10, 11)]
    inst = [{"id": f"{t}{k}", "strike_price": str(k), "type": t, "expiration_date": "2026-12-09",
             "url": f"https://api.robinhood.com/options/instruments/{t}{k}/"} for k in strikes for t in ("call", "put")]
    def opt_quote(i):
        typ, k = ("call", float(i[4:])) if i.startswith("call") else ("put", float(i[3:]))
        intrinsic = max(0.0, (mkt.spot(clk.t) - k) if typ == "call" else (k - mkt.spot(clk.t)))
        mid = intrinsic + (extrinsic(mkt.spot(clk.t), k) if extrinsic else 1.0)
        return [{"bid_price": round(mid - 0.05, 2), "ask_price": round(mid + 0.05, 2)}]
    orders = {}
    def order(name):
        def place(*a, **k):
            calls.append((name, k.get("price"), k.get("quantity")))
            if name in ("order_buy_option_limit", "order_sell_option_limit"):
                oid = f"o{len(orders)}"
                fill = fills.pop(0) if fills else k.get("quantity")
                orders[oid] = {"id": oid, "state": "filled" if fill == k.get("quantity") else "queued",
                               "processed_quantity": str(fill)}
                return {"id": oid}
            return {"id": "x"}
        return place
    def stock_order(name):
        def place(symbol, quantity, limitPrice, **k):
            calls.append((name, limitPrice, quantity))
            oid = f"s{len(orders)}"
            fill = fills.pop(0) if fills else quantity
            orders[oid] = {"id": oid, "state": "filled" if fill == quantity else "queued",
                           "cumulative_quantity": str(fill)}
            return {"id": oid}
        return place
    def cancel(oid):
        calls.append(("cancel_option_order", oid, None))
        orders[oid]["state"] = "cancelled"
    rh = types.SimpleNamespace(
        login=lambda **k: None,
        stocks=types.SimpleNamespace(
            get_quotes=lambda syms: [{"symbol": mkt.sym, "last_trade_price": f"{mkt.spot(clk.t):.4f}",
                                      "bid_price": f"{mkt.spot(clk.t) - 0.01:.4f}",
                                      "ask_price": f"{mkt.spot(clk.t) + 0.01:.4f}"}],
            get_latest_price=lambda t, **k: [mkt.spot(clk.t)],
            get_news=lambda sym: [
                {"title": f"{sym} <b>rallies</b> on delivery numbers", "source": "Reuters", "url": "https://example.com/a",
                 "published_at": (clk.t - timedelta(minutes=35)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")},
                {"title": "Older story", "source": "AP", "url": "javascript:alert(1)",
                 "published_at": (clk.t - timedelta(hours=30)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")},
                {"title": "Oldest story", "source": "AP", "url": "https://example.com/c",
                 "published_at": (clk.t - timedelta(days=5)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")}],
            get_earnings=lambda sym: [{"report": {"date": "2026-10-21", "timing": "pm"}},
                                      {"report": {"date": (clk.t + timedelta(days=1)).strftime("%Y-%m-%d"), "timing": "pm"}},
                                      {"report": {"date": "2027-04-21", "timing": "am"}}],
            get_stock_historicals=lambda syms, interval, span, bounds: (
                mkt.premarket_raw(clk.t) if interval == "5minute" and bounds == "extended" else
                mkt.intraday_raw(clk.t) if interval == "5minute" else mkt.hourly_raw(clk.t) if interval == "hour"
                else mkt.daily_raw(clk.t))),
        options=types.SimpleNamespace(
            get_chains=lambda t: {"expiration_dates": ["2026-12-09", "2026-12-11"]},
            find_tradable_options=lambda t, expirationDate=None, optionType=None: [
                i for i in inst if optionType in (None, i["type"])],
            get_option_market_data_by_id=opt_quote),
        helper=types.SimpleNamespace(request_get=lambda url, kind, payload: [
            {"instrument": u, "gamma": "0.02", "open_interest": 1000 if "call" in u else 800,
             "adjusted_mark_price": "1.50", "delta": "0.50" if "call" in u else "-0.45", "implied_volatility": "0.60",
             # option volume grows through the day; puts grow faster after 12:00 (hedging flow)
             "volume": str(int(50 + 10 * max(0, (clk.t.hour * 60 + clk.t.minute) - 570)) if "call" in u else
                           int(60 + (8 if clk.t.hour < 12 else 14) * max(0, (clk.t.hour * 60 + clk.t.minute) - 570)))}
            for u in payload["instruments"].split(",")]),
        urls=types.SimpleNamespace(marketdata_options_url=lambda: "https://api.robinhood.com/marketdata/options/"),
        orders=types.SimpleNamespace(
            order_buy_option_limit=order("order_buy_option_limit"),
            order_sell_option_limit=order("order_sell_option_limit"),
            cancel_option_order=cancel,
            get_option_order_info=lambda oid: orders[oid],
            cancel_all_option_orders=order("cancel_all_option_orders"),
            get_all_open_option_orders=lambda: [],
            order_buy_limit=stock_order("order_buy_limit"),
            order_sell_limit=stock_order("order_sell_limit"),
            get_stock_order_info=lambda oid: orders[oid],
            cancel_stock_order=cancel),
        profiles=types.SimpleNamespace(load_account_profile=lambda: {"buying_power": buying_power}),
    )
    rh.options.get_open_option_positions = lambda: []
    return rh, calls


def run_session(mkt: Market, start: datetime, fills=None, buying_power="5000.00", tickers=None, extrinsic=None, **kw):
    clk = Clock(start)
    real_time, real_now, real_rh = tas.time, ex._now, ex.rh
    rh, calls = fake_rh(mkt, clk, fills, buying_power, extrinsic)
    kw.setdefault("live", False)
    ex.rh, ex._now, ex._LOGGED_IN = rh, clk.now, False
    tas.time = types.SimpleNamespace(sleep=clk.sleep, time=lambda: clk.t.timestamp())
    lines, d = [], tempfile.mkdtemp()
    try:
        summ = tas.run_take_action(tickers or [mkt.sym], log_dir=d, out=lines.append, poll_s=5, **kw)
    finally:
        tas.time, ex._now, ex.rh = real_time, real_now, real_rh
    return summ, lines, calls


