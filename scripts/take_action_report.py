"""Displayed Take Action report: a self-refreshing HTML page built from the live engine rows.

    python3 scripts/robinhood_executor.py --report [--tickers TSLA META]   # report only, NO orders

Three sections, like the user's report:
 1. Automated Take Action Report Summary (one row per ticker)
 2. Live 0DTE Multi-Asset Scalp Matrix (VWAP, ADX, triggers + climax exits, floor / ceiling)
 3. Active Trigger Execution & Parabolic Exit Summary (bullets for tickers with something live)

Data comes from Robinhood (quotes, 5-min bars, daily bars, option-chain gamma / open interest).
Robinhood has no news, macro or opening / closing imbalance feed: those cells say so instead of
showing invented values. The page reloads itself every REFRESH_S seconds; the program rewrites
it on the same schedule. Writing is atomic (temp file + rename) so a reload never sees half a page.
"""

import html
import os
from datetime import datetime

import take_action_engine as eng

REFRESH_S = 300
NO_FEED = "n/a (no Robinhood feed)"
ENTRY_SIGNALS = ("BUY_CALL", "BUY_PUT", "REVERSAL_CALL", "REVERSAL_PUT")


def _e(x) -> str:
    return html.escape(str(x))


def _plain(md: str) -> str:
    return " ".join(md.replace("<br>↳", " |").replace("**", "").replace("*", "").split())


def _money(x) -> str:
    return "—" if x is None else f"${x:,.2f}"


def _pct(a, b) -> str:
    return "—" if a is None or not b else f"{(a / b - 1) * 100:+.2f}%"


def _side_class(sig: str) -> str:
    if sig in ("BUY_CALL", "REVERSAL_CALL"):
        return "call"
    if sig in ("BUY_PUT", "REVERSAL_PUT"):
        return "put"
    if sig == "EXIT_FAST":
        return "exit"
    return "wait"


def _trig(row: dict, st: dict, side: str) -> str:
    price = row[f"{side}_trigger"]
    locked = st.get(f"{side}_lock")
    mark = " <b>[LOCKED]</b>" if locked else ""
    return f"{'&gt;' if side == 'call' else '&lt;'} {_money(price)}{mark}"


def _status(st: dict, now: datetime) -> str:
    """Session state for a ticker: position held, order pending, action latched."""
    bits = []
    pos = st.get("position")
    if pos:
        what = pos.get("contract") or pos.get("symbol") or ""
        bits.append(f"IN {pos['side'].upper()} {what} since {pos['entry_at']:%H:%M}")
    if st.get("pending"):
        bits.append(f"PENDING {st['pending']}")
    if st.get("latch_until") and now < st["latch_until"]:
        left = int((st["latch_until"] - now).total_seconds())
        bits.append(f"held {st['latch_sig']} {left // 60}:{left % 60:02d}")
    return " | ".join(bits)


def _section1(tickers, states, pre, now, hold_text) -> str:
    head = ("Ticker", "Prior Close", "Live Spot", "Session High–Low", "Session Projected High / Low (Regime)",
            "DMX State &amp; Score / ADX Status &amp; Vol", "Cross Imbalance (MOC / Open Cross)",
            "Macro / Corporate Driver", "Algorithmic Action &amp; Gamma Regime",
            "Trigger Spot Price (Call &gt; / Put &lt;)", "Time Expectation (Execute / Abandon)", "Holding Period")
    out = ["<table><tr>" + "".join(f"<th>{h}</th>" for h in head) + "</tr>"]
    for sym in tickers:
        st = states.get(sym) or {}
        row = st.get("row")
        if not row:
            p = pre.get(sym, {})
            spot, pc = p.get("spot"), p.get("prior_close")
            out.append(f"<tr><td><b>{_e(sym)}</b></td><td>{_money(pc)}</td><td>{_money(spot)} ({_pct(spot, pc)})</td>"
                       f"<td colspan='9' class='muted'>{_e(p.get('note', 'waiting for session bars (engine starts after the 9:30 open)'))}</td></tr>")
            continue
        d, g, a = row["dmx"], row["gamma"], row["anchor"]
        sig = row["signal_code"]
        status = _status(st, now)
        action = _e(_plain(row["action_md"])) + (f"<br><b>{_e(status)}</b>" if status else "")
        out.append(
            f"<tr class='{_side_class(sig)}'><td><b>{_e(sym)}</b></td>"
            f"<td>{_money(row['prior_close'])}</td>"
            f"<td>{_money(row['live_spot'])} ({_pct(row['live_spot'], row['prior_close'])})</td>"
            f"<td>{_money(row['session_high'])} – {_money(row['session_low'])}</td>"
            f"<td>{_money(row['range_high'])} / {_money(row['range_low'])}<br><small>{_e(a['regime'])} · "
            f"time scale {a['time_scale']:.2f} · band ±{row['half_band']:.2f}</small></td>"
            f"<td>{d['dmx_score']:+d} {_e(d['dmx_tier'])}<br><small>ADX {_e(d['adx_status'])} · "
            f"Vol {_e(d['vol_level'])} / {_e(d['vol_trend'])}</small></td>"
            f"<td class='muted'>{NO_FEED}</td><td class='muted'>{NO_FEED}</td>"
            f"<td>{action}<br><small>{_e(g['gamma_state'])} · zero gamma {_money(g['zero_gamma_level'])} "
            f"({g['distance_pct']:+.2f}%)</small></td>"
            f"<td>Call {_trig(row, st, 'call')}<br>Put {_trig(row, st, 'put')}</td>"
            f"<td>{_e(a['execute_window'])}<br><small>Abandon: {_e(a['abandon_rule'])}</small></td>"
            f"<td>{_e(hold_text)}</td></tr>")
    out.append("</table>")
    return "\n".join(out)


def _section2(tickers, states, now, hold_text) -> str:
    head = ("Ticker", "Spot", "9:30 AM Session Anchor VWAP", "VWAP Variance vs Spot", "ADX Spot &amp; Directional Status",
            "Call Execution Trigger &amp; Climax Exit", "Put Execution Trigger &amp; Climax Exit",
            "Bottom Floor (projected low)", "Ceiling (projected high)", "Target Execution Window &amp; Holding Period")
    out = ["<table><tr>" + "".join(f"<th>{h}</th>" for h in head) + "</tr>"]
    for sym in tickers:
        st = states.get(sym) or {}
        row = st.get("row")
        if not row:
            out.append(f"<tr><td><b>{_e(sym)}</b></td><td colspan='9' class='muted'>no session data yet</td></tr>")
            continue
        d, a = row["dmx"], row["anchor"]
        spot, vwap = row["live_spot"], row["vwap"]
        direction = "Bullish (+DMX)" if d["dmx_score"] > 0 else "Bearish (−DMX)" if d["dmx_score"] < 0 else "Neutral"
        out.append(
            f"<tr class='{_side_class(row['signal_code'])}'><td><b>{_e(sym)}</b></td><td>{_money(spot)}</td>"
            f"<td>{_money(vwap)}</td><td>{spot - vwap:+.2f} ({_pct(spot, vwap)}) "
            f"{'above' if spot >= vwap else 'below'}</td>"
            f"<td>{_e(d['adx_status'])}<br><small>{direction}</small></td>"
            f"<td>{_trig(row, st, 'call')}<br><small>Climax exit {_money(row['call_tp'])}</small></td>"
            f"<td>{_trig(row, st, 'put')}<br><small>Climax exit {_money(row['put_tp'])}</small></td>"
            f"<td>{_money(row['range_low'])}</td><td>{_money(row['range_high'])}</td>"
            f"<td>{_e(a['execute_window'])}<br><small>{_e(hold_text)}</small></td></tr>")
    out.append("</table>")
    return "\n".join(out)


def _section3(tickers, states, now, hold_text) -> str:
    items = []
    for sym in tickers:
        st = states.get(sym) or {}
        row = st.get("row")
        if not row:
            continue
        sig = row["signal_code"]
        status = _status(st, now)
        locks = [f"{s} trigger locked at {_money(st[f'{s}_lock']['price'])}"
                 for s in ("call", "put") if st.get(f"{s}_lock")]
        if sig not in ENTRY_SIGNALS and sig != "EXIT_FAST" and not status and not locks:
            continue
        cls = _side_class(sig)
        if cls == "call":
            plan = (f"Buy Call above {_money(row['call_trigger'])} → Parabolic Climax exit {_money(row['call_tp'])}; "
                    f"abandon below VWAP {_money(row['vwap'])}")
        elif cls == "put":
            plan = (f"Buy Put below {_money(row['put_trigger'])} → Parabolic Climax exit {_money(row['put_tp'])}; "
                    f"abandon above VWAP {_money(row['vwap'])}")
        else:
            plan = _plain(row["action_md"])
        extra = "; ".join(x for x in [status] + locks if x)
        items.append(f"<li class='{cls}'><b>{_e(sym)}</b> (spot {_money(row['live_spot'])}): {_e(plan)}. "
                     f"Holding: {_e(hold_text)}.{' <b>' + _e(extra) + '</b>' if extra else ''}</li>")
    if not items:
        return "<p class='muted'>No active triggers: every ticker is on Wait (trapped between its put and call triggers).</p>"
    return "<ul>" + "\n".join(items) + "</ul>"


CSS = """
body{font-family:Segoe UI,Arial,sans-serif;margin:16px;color:#1d2330;background:#f6f7f9}
h1{font-size:20px;margin:0 0 4px} h2{font-size:16px;margin:22px 0 6px}
.meta{color:#5b6475;font-size:13px;margin-bottom:8px}
table{border-collapse:collapse;width:100%;background:#fff;font-size:12.5px}
th,td{border:1px solid #d9dde5;padding:5px 7px;vertical-align:top;text-align:left}
th{background:#eef1f6;font-weight:600}
small{color:#5b6475} .muted{color:#8a93a3}
tr.call td:first-child,li.call{border-left:4px solid #1f9d55} tr.put td:first-child,li.put{border-left:4px solid #d64545}
tr.exit td:first-child,li.exit{border-left:4px solid #e08a00}
li{background:#fff;margin:4px 0;padding:6px 8px;list-style:none} ul{padding:0}
.note{font-size:12px;color:#5b6475;margin-top:18px}
"""


def render_html(tickers, states, now: datetime, mode: str = "report only (no trading)", pre: dict | None = None,
                hold_text: str = "", refresh_s: int = REFRESH_S) -> str:
    """Full HTML page. states: per-ticker session state (with 'row' from evaluate_ticker_row)."""
    pre = pre or {}
    anchor = eng.resolve_dynamic_anchor(now)
    hold_text = hold_text or "options: by entry time 15 min (before 12:00) / 5 min / 2 min (after 15:30)"
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta http-equiv="refresh" content="{int(refresh_s)}">
<title>Take Action Report {now:%H:%M} ET</title><style>{CSS}</style></head><body>
<h1>Automated Take Action Report</h1>
<div class="meta">Updated <b>{now:%a %b %d, %Y %I:%M %p} ET</b> · next refresh in {int(refresh_s) // 60} min ·
data: Robinhood live feed · anchor: {_e(anchor['regime'])} ({_e(anchor['window_label'])}) · mode: {_e(mode)}</div>
<h2>1. Automated Take Action Report Summary</h2>
{_section1(tickers, states, pre, now, hold_text)}
<h2>2. Live 0DTE Multi-Asset Scalp Matrix</h2>
{_section2(tickers, states, now, hold_text)}
<h2>3. Active Trigger Execution &amp; Parabolic Exit Summary</h2>
{_section3(tickers, states, now, hold_text)}
<div class="note">[LOCKED] = trigger locked after its setup held 5 min. Projected high / low = spot ± the engine's
ATR band for the current anchor. Imbalance and macro / corporate columns need a data feed Robinhood does not provide.
This page is information only; orders are placed only by a paper or live session.</div>
</body></html>
"""


def write_report(path: str, page: str) -> str:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(page)
    os.replace(tmp, path)
    return path
