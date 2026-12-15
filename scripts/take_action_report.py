"""Displayed Take Action report: a self-refreshing HTML page built from the live engine rows.

    python3 scripts/robinhood_executor.py --report [--tickers TSLA META]   # report only, NO orders

Three sections, like the user's report:
 1. Automated Take Action Report Summary (one row per ticker)
 2. Live 0DTE Multi-Asset Scalp Matrix (VWAP, ADX, triggers + climax exits, floor / ceiling)
 3. Active Trigger Execution & Parabolic Exit Summary (bullets for tickers with something live)

Data comes from Robinhood (quotes, 5-min bars, daily bars, option-chain gamma / open interest).
Earnings and headlines come from Robinhood, the macro calendar from FRED (user's own key). There is
no opening / closing imbalance feed: that cell says so instead of showing invented values. The page reloads itself every REFRESH_S seconds; the program rewrites
it on the same schedule. Writing is atomic (temp file + rename) so a reload never sees half a page.
"""

import html
import os
from datetime import datetime, timedelta

import take_action_engine as eng
import options_flow as oflow
import zones
import skew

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


def _need(price, target, side) -> str:
    """'+1.20% to go' style distance from price to a level in the trade's direction."""
    if not price or target is None:
        return ""
    pct = (target / price - 1) * 100 * (1 if side == "call" else -1)
    return "reached" if pct <= 0 else f"{pct:.2f}% {'up' if side == 'call' else 'down'} to go"


def _next_close(now: datetime) -> datetime:
    return now.replace(second=0, microsecond=0) + timedelta(minutes=5 - now.minute % 5)


TIMING = {"am": "before the open", "pm": "after the close"}


def _age(at: datetime, now: datetime) -> str:
    mins = int((now - at).total_seconds() // 60)
    if mins < 60:
        return f"{max(mins, 0)}m ago"
    if mins < 24 * 60:
        return f"{mins // 60}h ago"
    return f"{at:%b %d}"


def driver_cell(st: dict, now: datetime) -> str:
    """Macro / Corporate Driver: Robinhood earnings date + latest headlines (information only)."""
    info = st.get("info")
    if info is None:
        return "<span class='muted'>loading news…</span>"
    parts = []
    e = info.get("earnings")
    if e:
        days, when = (e["date"] - now.date()).days, TIMING.get(e["timing"], "")
        when = f" ({when})" if when else ""
        if days == 0:
            parts.append(f"<b class='earn'>EARNINGS TODAY</b>{when}")
        elif days < 0:
            parts.append(f"<b>Reported earnings yesterday</b>{when}")
        elif days <= 7:
            parts.append(f"<b class='earn'>Earnings in {days} day{'s' if days > 1 else ''}</b>: {e['date']:%a %b %d}{when}")
        else:
            parts.append(f"Next earnings {e['date']:%a %b %d}{when}")
    elif info.get("earnings_error"):
        parts.append("<span class='muted'>earnings unavailable</span>")
    elif "earnings" in info:
        parts.append("<span class='muted'>no earnings date listed</span>")
    for n in info.get("news") or []:
        title = n["title"] if len(n["title"]) <= 110 else n["title"][:107] + "…"
        link = (f"<a href='{_e(n['url'])}' target='_blank' rel='noopener'>{_e(title)}</a>"
                if n["url"].startswith(("http://", "https://")) else _e(title))
        parts.append(f"{link}<br><small>{_e(n['source'])} · {_age(n['at'], now)}</small>")
    if info.get("news_error"):
        parts.append("<span class='muted'>news unavailable</span>")
    elif "news" in info and not info.get("news"):
        parts.append("<span class='muted'>no recent headlines</span>")
    parts.append(macro_html(info.get("macro"), now))
    return "<br>".join(parts)


def _k(n: float) -> str:
    return f"{n / 1e6:.1f}M" if n >= 1e6 else f"{n / 1e3:.1f}K" if n >= 1e3 else f"{n:.0f}"


def pcr_html(st: dict) -> str:
    """Put/call block under the DMX state (user's request, trimmed): value at the opening bell ->
    now with its change, whether it is steady, continuing or turning, and the volume / open-interest
    dot (green bullish, red bearish, gray no clear lean)."""
    p = st.get("pcr")
    if not p or not p.get("now"):
        return "<div class='pcr'><small class='muted'>Put/Call: waiting for option volume</small></div>"
    n, out = p["now"], []
    tr = oflow.pcr_trend(p)
    if tr:
        o = p["open"]
        since = f"first {o['t']:%H:%M} (late start)" if o.get("late") else "open"
        arrow = {1: "▲", -1: "▼", 0: "▶"}[tr["dir"]]
        state = {"steady": "steady",
                 "continuing": "puts building" if tr["dir"] > 0 else "calls gaining",
                 "turning": "turning up (toward puts)" if tr["dir"] > 0 else "turning down (toward calls)"}[tr["state"]]
        out.append(f"<b>Put/Call</b> {since} {tr['open']:.2f} → <b>{tr['now']:.2f}</b> ({tr['since']:+.2f}) "
                   f"<small>{arrow} {state}, last {oflow.PCR_TURN_MIN} min {tr['recent']:+.2f}</small>")
    else:
        out.append(f"<b>Put/Call {n['ratio']:.2f}</b> <small class='muted'>opening value set at 9:35</small>")
    v = oflow.voi_reading(n)
    if v:
        tip = {"green": "bullish", "red": "bearish", "gray": "no clear lean"}[v["dot"]]
        out.append(f"<small><span class='dot {v['dot']}' title='{tip}'>●</span> Vol/OI calls {v['call']:.2f} · "
                   f"puts {v['put']:.2f} ({tip})</small>")
    return "<div class='pcr'>" + "<br>".join(out) + "</div>"


def skew_html(st: dict) -> str:
    """Directional Skew column (user's request, trimmed): the lean and one line of changes since
    the opening bell."""
    v = skew.votes(st)
    score = sum(x[1] for x in v)
    lab = skew.label(score, len(v))
    cls = "green" if score >= 2 else "red" if score <= -2 else "gray"
    head = f"<b class='skew {cls}'>{_e(lab)}</b>" if v else f"<span class='muted'>{_e(lab)}</span>"
    if not v:
        return head
    return head + "<br><small>since open: " + " · ".join(_e(t) for _, _, t in v) + "</small>"


def _usd(n: float) -> str:
    return "$" + _k(n)


def _sh(n: float) -> str:
    return ("+" if n >= 0 else "−") + _k(abs(n)) + " sh"


def flow_cells(st: dict) -> list[str]:
    """One row of the options-flow table (section 4)."""
    fs = oflow.summary(st, None)
    if fs is None:
        return ["<span class='muted'>waiting for the first option-chain snapshot</span>"] + [""] * 6
    w, so, op, td = fs["window"], fs["since_open"], fs["open"], fs["today"]
    late = " (started late)" if op and op.get("late") else ""
    pc = [f"today <b>{td['pcr']:.2f}</b> <small>(puts {_k(td['pv'])} / calls {_k(td['cv'])})</small>"
          if td["pcr"] is not None else "today n/a"]
    if so and so["pcr"] is not None:
        pc.append(f"since {op['t']:%H:%M}{late} <b>{so['pcr']:.2f}</b>")
    if w and w["pcr"] is not None:
        pc.append(f"last {w['min']:.0f} min <b>{w['pcr']:.2f}</b>")
    prem = (f"calls <b>{_usd(w['cprem'])}</b> / puts <b>{_usd(w['pprem'])}</b> <small>(last {w['min']:.0f} min)</small>"
            if w else "—")
    if so:
        prem += f"<br><small>since {op['t']:%H:%M}: calls {_usd(so['cprem'])} / puts {_usd(so['pprem'])}</small>"
    dl = f"<b>{_sh(w['delta'])}</b> <small>(last {w['min']:.0f} min)</small>" if w else "—"
    if so:
        dl += f"<br><small>since {op['t']:%H:%M}: {_sh(so['delta'])}</small>"
    hot = "—"
    if w and w["hot"]:
        hot = "<br>".join(
            f"${h['strike']:g} {'C' if h['type'] == 'call' else 'P'} +{_k(h['dv'])}"
            f" <small>(vol/OI {h['vol'] / h['oi']:.1f}{', new positions' if h['vol'] > h['oi'] else ''})</small>"
            if h["oi"] > 0 else f"${h['strike']:g} {'C' if h['type'] == 'call' else 'P'} +{_k(h['dv'])} <small>(new strike)</small>"
            for h in w["hot"][:3])
    wl, wo = fs["walls"], fs["walls_open"] or {}
    def wall(side):
        v, o = wl.get(side), wo.get(side)
        if v is None:
            return "n/a"
        moved = f" <small>(open ${o:g})</small>" if o is not None and o != v else ""
        return f"${v:g}{moved}"
    walls = f"call wall {wall('call')}<br>put wall {wall('put')}"
    civ, piv = fs["iv"]
    ocv, opv = fs["iv_open"]
    if civ is None:
        iv = "n/a"
    else:
        iv = f"calls {civ * 100:.1f}% / puts {piv * 100:.1f}%"
        if ocv is not None:
            iv += f"<br><small>since open: calls {(civ - ocv) * 100:+.1f} / puts {(piv - opv) * 100:+.1f} pts</small>"
    return ["<br>".join(pc), prem, dl, hot, walls, iv, f"<b>{_e(fs['lean'])}</b><br><small>as of {fs['t']:%H:%M}</small>"]


def _flow(tickers, states) -> str:
    head = ("Ticker", "Put / Call volume", "Premium traded", "Net delta traded (if bought)",
            "Where contracts are piling in (last 15 min)", "Call wall / Put wall", "At-the-money IV", "Flow lean")
    rows = [f"<tr><td><b>{_e(sym)}</b></td>" + "".join(f"<td>{c}</td>" for c in flow_cells(states[sym])) + "</tr>"
            for sym in tickers]
    return "<table><tr>" + "".join(f"<th>{h}</th>" for h in head) + "</tr>" + "\n".join(rows) + "</table>"


def _odds_txt(o: dict) -> str:
    parts = []
    r = o.get("reach")
    if r:
        parts.append(f"reach in 30 min <b>{100 * r['hit'] / r['n']:.0f}%</b>"
                     + (" <small>(DMX pointing away)</small>" if o["dmx"] == "away" else ""))
    t = o.get("test")
    if t:
        parts.append(f"if tested: breach {100 * t['breach'] / t['n']:.0f}% / reject "
                     f"{100 * t['reject'] / t['n']:.0f}% <small>(n={t['n']})</small>")
    return " · ".join(parts) if parts else "<span class='muted'>odds not calibrated</span>"


def zone_html(st: dict, row: dict | None, now: datetime) -> str:
    """Volume & Supply / Demand Zones column (user's request; replaced the imbalance / skew column):
    volume ratios, the nearest supply zone above and demand zone below, distance, and measured odds
    of reaching / breaching / rejecting them (zones.py, zone_stats.json)."""
    bars, row = st.get("bars"), row or {}
    if not bars or not row:
        return "<span class='muted'>waiting for session candles</span>"
    v = zones.view(bars, now.date(), row["live_spot"], (row.get("dmx") or {}).get("dmx_score", 0))
    vr = v["vol"]
    out = [("RVOL <b>" + (f"{vr['rvol']:.1f}x" if vr["rvol"] is not None else "n/a") + "</b> <small>(today vs the "
            f"prior {zones.PRIOR_DAYS} days by this time)</small> · last candle <b>"
            + (f"{vr['bar']:.1f}x" if vr["bar"] is not None else "n/a") + "</b> <small>its 20-candle avg</small>")]
    for side, arrow, cls in (("supply", "▲", "putt"), ("demand", "▼", "callt")):
        z = v["zones"].get(side)
        if not z:
            out.append(f"<small class='muted'>{arrow} no {side} zone {'above' if side == 'supply' else 'below'} "
                       f"in the last {zones.PRIOR_DAYS} days</small>")
            continue
        dist = f" ({z['dist_atr']:.1f} ATR)" if z["dist_atr"] is not None else ""
        out.append(f"<b class='{cls}'>{arrow} {side.capitalize()} {_money(z['price'])}</b> "
                   f"<small>{_e(zones.KIND_TEXT[z['kind']])}</small> · {z['pct']:+.2f}%{dist}"
                   f"<br><small>{_odds_txt(z['odds'])}</small>")
    meta = zones.load_stats().get("meta")
    if meta:
        out.append(f"<small class='muted'>odds measured on {meta['from']} to {meta['to']} 5-min history, "
                   f"{len(meta['tickers'])} tickers. Reach odds held up out of sample; breach vs reject has been "
                   f"close to a coin flip at every zone type.</small>")
    return "<br>".join(out)


def macro_html(macro: dict | None, now: datetime) -> str:
    """FRED macro calendar lines: today's major releases, then the next one (information only)."""
    if macro is None:
        return "<small class='muted'>macro calendar loading…</small>"
    if macro.get("error") == "no key":
        return "<small class='muted'>Macro calendar: add FRED_API_KEY to .env</small>"
    if macro.get("error"):
        return "<small class='muted'>macro calendar unavailable</small>"
    events = macro.get("events") or []
    today = [e for e in events if e["date"] == now.date()]
    later = [e for e in events if e["date"] > now.date()]
    out = []
    if today:
        out.append("<b class='earn'>MACRO TODAY</b>: " + " · ".join(f"{_e(e['label'])} {e['time']}" for e in today))
    else:
        out.append("<small>Macro today: no major US releases</small>")
    if later:
        n = later[0]
        out.append(f"<small>Next macro: {_e(n['label'])} {n['date']:%a %b %d} {n['time']}</small>")
    return "<br>".join(out)


def lock_status(st: dict, row: dict, now: datetime) -> str:
    """HTML: locked triggers with their Parabolic Climax, a setup forming, or what is missing."""
    spot, out = row["live_spot"], []
    for side in ("call", "put"):
        t = st.get(f"{side}_lock")
        if not t:
            continue
        sign = "&gt;" if side == "call" else "&lt;"
        state = "trigger crossed " + f"{t['status_at']:%H:%M}" if t.get("status") == "CROSSED" else _need(spot, t["price"], side)
        out.append(f"<b class='{side}t'>{side.upper()} LOCKED {sign} {_money(t['price'])}</b> ({_lk(t)})"
                   f"<br>Parabolic Climax <b>{_money(t['climax'])}</b><br><small>trigger: {_e(state)} · climax: "
                   f"{_e(_need(spot, t['climax'], side))}</small>")
    for side in ("call", "put"):
        if st.get(f"{side}_since") and not st.get(f"{side}_lock"):
            out.append(f"<b>{side.capitalize()} setup forming</b><br><small>locks if the {_next_close(now):%H:%M} candle "
                       f"closes with it</small>")
    if out:
        return "<br>".join(out)
    d, side = row["dmx"], "call" if spot >= row["vwap"] else "put"
    need = []
    if side == "call" and d["dmx_score"] < 50:
        need.append(f"DMX ≥ +50 (now {d['dmx_score']:+d})")
    if side == "put" and d["dmx_score"] > -50:
        need.append(f"DMX ≤ −50 (now {d['dmx_score']:+d})")
    if not d["adx_expanding"]:
        need.append("ADX expanding (now regressing)")
    return (f"No setup<br><small>{side} side ({'above' if side == 'call' else 'below'} VWAP); needs "
            f"{_e(', '.join(need) or 'a candle close')}</small>")


def _live_locks(st: dict) -> list[dict]:
    return [t for t in st.get("tracked", []) if t["status"] in ("ACTIVE", "CROSSED")]


def action_view(st: dict, row: dict, now: datetime) -> tuple[str, str, bool]:
    """Algorithmic Action cell (user's rules): a locked trigger is shown with its Parabolic Climax
    instead of Wait; an explicit reversal is stated WITHOUT a climax until the new direction locks
    its own trigger; Wait only when there is no trigger (none yet, climax done, cleared) or after
    an invalidation. Returns (html, row class, worth listing in section 3)."""
    sig, spot = row["signal_code"], row["live_spot"]
    live = _live_locks(st)
    if sig in ("BUY_CALL", "BUY_PUT"):
        side = "call" if sig == "BUY_CALL" else "put"
        t = next((x for x in reversed(live) if x["side"] == side), None)
        trig = t["price"] if t else row[f"{side}_trigger"]
        climax = t["climax"] if t else row[f"{side}_tp"]
        return (f"{'🟢' if side == 'call' else '🔴'} <b>Buy {side.capitalize()} {'&gt;' if side == 'call' else '&lt;'} "
                f"{_money(trig)}</b><br>↳ Parabolic Climax <b>{_money(climax)}</b> "
                f"{'(stated at lock, ' + _lk(t) + ')' if t else '(projected)'}", side, True)
    if sig in ("REVERSAL_CALL", "REVERSAL_PUT"):
        frm, to = ("Put", "Call") if sig == "REVERSAL_CALL" else ("Call", "Put")
        return (f"🔄 <b>Reversal Detected ({frm} → {to})</b><br>↳ {to} direction not validated yet: its Parabolic "
                f"Climax is stated once a {to.lower()} trigger locks", "exit", True)
    if sig == "EXIT_FAST":
        return _e(_plain(row["action_md"])), "exit", True
    if live:
        parts = []
        for t in live:
            side, up = t["side"], t["side"] == "call"
            state = (f"trigger crossed {t['status_at']:%H:%M}; Buy needs DMX/ADX still strong"
                     if t["status"] == "CROSSED" else f"trigger {_need(spot, t['price'], side)}")
            parts.append(f"🔒 <b>{side.capitalize()} trigger locked {'&gt;' if up else '&lt;'} {_money(t['price'])}</b> "
                         f"({_lk(t)})<br>↳ Parabolic Climax <b>{_money(t['climax'])}</b> (tracking) · "
                         f"<small>{_e(state)}</small>")
        return "<br>".join(parts), live[-1]["side"], True
    tracked = st.get("tracked") or []
    last = tracked[-1] if tracked else None
    if last and last["status"] == "INVALIDATED":
        frm = last["side"].capitalize()
        to = "Put" if frm == "Call" else "Call"
        return (f"🔄 <b>Reversal Detected ({frm} → {to})</b> {last['status_at']:%H:%M}<br>↳ {frm.lower()} lock "
                f"{_money(last['price'])} invalidated<br>⏸️ <b>Wait</b>: {to.lower()} direction not validated; its "
                f"Parabolic Climax is stated once a {to.lower()} trigger locks", "exit", True)
    lean = "Call" if spot >= row["vwap"] else "Put"
    projected = (f"<br>↳ <small>Projected if it locks now (not locked):</small><br>&nbsp;&nbsp;Call &gt; "
                 f"{_money(row['call_trigger'])} → Parabolic Climax {_money(row['call_tp'])}<br>&nbsp;&nbsp;Put &lt; "
                 f"{_money(row['put_trigger'])} → Parabolic Climax {_money(row['put_tp'])}")
    if last and last["status"] == "CLIMAX":
        return (f"✅ <b>{last['side'].capitalize()} setup reached its Parabolic Climax {_money(last['climax'])}</b> "
                f"{last['status_at']:%H:%M}<br>⏸️ <b>Wait</b> for the next trigger lock (leaning {lean}){projected}"
                f"{_last_lock(last)}", "wait", False)
    return (f"⏸️ <b>Wait</b>: no trigger locked (leaning {lean}, {'above' if lean == 'Call' else 'below'} VWAP)"
            f"{projected}{_last_lock(last)}", "wait", False)


def _last_lock(t: dict | None) -> str:
    """The day's most recent lock, kept on screen after it ended (user's request)."""
    if not t:
        return ""
    up = t["side"] == "call"
    when = f" {t['status_at']:%H:%M}" if t.get("status_at") else ""
    return (f"<br><small>Last lock today: {t['side'].capitalize()} {'&gt;' if up else '&lt;'} {_money(t['price'])} "
            f"({_lk(t)}) → Parabolic Climax {_money(t['climax'])} · "
            f"{_e(STATUS_TXT.get(t['status'], t['status']))}{when}"
            f"{' (' + _e(t['note']) + ')' if t.get('note') else ''}</small>")


def _climax(row: dict, st: dict, side: str) -> str:
    t = st.get(f"{side}_lock")
    return (f"Climax exit {_money(t['climax'])} (stated at lock)" if t
            else f"Climax exit {_money(row[side + '_tp'])} (projected)")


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
            "DMX State &amp; Score / ADX Status &amp; Vol", "Volume &amp; Supply / Demand Zones",
            "Directional Skew (since open)",
            "Macro / Corporate Driver", "Algorithmic Action &amp; Gamma Regime",
            "Setup / Lock &amp; Parabolic Climax (tracking)", "Trigger Spot Price (Call &gt; / Put &lt;)", "Time Expectation (Execute / Abandon)", "Holding Period")
    out = ["<table><tr>" + "".join(f"<th>{h}</th>" for h in head) + "</tr>"]
    for sym in tickers:
        st = states.get(sym) or {}
        row = st.get("row")
        if not row:
            p = pre.get(sym, {})
            spot, pc = p.get("spot"), p.get("prior_close")
            out.append(f"<tr><td><b>{_e(sym)}</b></td><td>{_money(pc)}</td><td>{_money(spot)} ({_pct(spot, pc)})</td>"
                       f"<td colspan='5' class='muted'>{_e(p.get('note', 'waiting for session bars (engine starts after the 9:30 open)'))}</td>"
                       f"<td class='news'>{driver_cell(st, now)}</td><td colspan='5'></td></tr>")
            continue
        d, g, a = row["dmx"], row["gamma"], row["anchor"]
        status = _status(st, now)
        view, cls, _ = action_view(st, row, now)
        action = view + (f"<br><b>{_e(status)}</b>" if status else "")
        out.append(
            f"<tr class='{cls}'><td><b>{_e(sym)}</b></td>"
            f"<td>{_money(row['prior_close'])}</td>"
            f"<td>{_money(row['live_spot'])} ({_pct(row['live_spot'], row['prior_close'])})</td>"
            f"<td>{_money(row['session_high'])} – {_money(row['session_low'])}</td>"
            f"<td>{_money(row['range_high'])} / {_money(row['range_low'])}<br><small>{_e(a['regime'])} · "
            f"time scale {a['time_scale']:.2f} · band ±{row['half_band']:.2f}</small></td>"
            f"<td>{d['dmx_score']:+d} {_e(d['dmx_tier'])}<br><small>ADX {_e(d['adx_status'])} · "
            f"Vol {_e(d['vol_level'])} / {_e(d['vol_trend'])}</small>{pcr_html(st)}</td>"
            f"<td class='zones'>{zone_html(st, row, now)}</td><td class='skewc'>{skew_html(st)}</td><td class='news'>{driver_cell(st, now)}</td>"
            f"<td>{action}<br><small>{_e(g['gamma_state'])} · zero gamma {_money(g['zero_gamma_level'])} "
            f"({g['distance_pct']:+.2f}%)</small></td>"
            f"<td>{lock_status(st, row, now)}</td>"
            f"<td>Call {_trig(row, st, 'call')}<br>Put {_trig(row, st, 'put')}</td>"
            f"<td>{_e(a['execute_window'])}<br><small>Abandon: {_e(a['abandon_rule'])}</small></td>"
            f"<td>{_e(hold_text)}</td></tr>")
    out.append("</table>")
    return "\n".join(out)


def _section2(tickers, states, now, hold_text) -> str:
    head = ("Ticker", "Spot", "9:30 AM Session Anchor VWAP", "VWAP Variance vs Spot", "ADX Spot &amp; Directional Status",
            "Setup / Lock Status", "Call Execution Trigger &amp; Climax Exit", "Put Execution Trigger &amp; Climax Exit",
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
            f"<tr class='{action_view(st, row, now)[1]}'><td><b>{_e(sym)}</b></td><td>{_money(spot)}</td>"
            f"<td>{_money(vwap)}</td><td>{spot - vwap:+.2f} ({_pct(spot, vwap)}) "
            f"{'above' if spot >= vwap else 'below'}</td>"
            f"<td>{_e(d['adx_status'])}<br><small>{direction}</small></td><td>{lock_status(st, row, now)}</td>"
            f"<td>{_trig(row, st, 'call')}<br><small>{_climax(row, st, 'call')}</small></td>"
            f"<td>{_trig(row, st, 'put')}<br><small>{_climax(row, st, 'put')}</small></td>"
            f"<td>{_money(row['range_low'])}</td><td>{_money(row['range_high'])}</td>"
            f"<td>{_e(a['execute_window'])}<br><small>{_e(hold_text)}</small></td></tr>")
    out.append("</table>")
    return "\n".join(out)


def _lk(t: dict) -> str:
    """When / how a lock was made: '09:40 candle' (5-min close) or '09:41 1-min momentum'."""
    return f"{t['candle']:%H:%M} {t.get('how') or 'candle'}"


STATUS_TXT = {"ACTIVE": "Locked, waiting for the trigger", "CROSSED": "Trigger crossed",
              "CLIMAX": "Parabolic Climax reached", "INVALIDATED": "Invalidated (reversal)",
              "CLEARED": "Cleared", "KILLED": "Killed: DMX and ADX shrinking"}


def _tracking(tickers, states) -> str:
    rows = []
    for sym in tickers:
        st = states.get(sym) or {}
        spot = (st.get("row") or {}).get("live_spot")
        for t in st.get("tracked", []):
            side, up = t["side"], t["side"] == "call"
            when = f" {t['status_at']:%H:%M}" if t.get("status_at") and t["status"] != "ACTIVE" else ""
            best = round((t["best"] - t["spot"]) * (1 if up else -1), 2) + 0.0
            live = t["status"] in ("ACTIVE", "CROSSED")
            rows.append(
                f"<tr class='{side}'><td><b>{_e(sym)}</b></td><td>{side.upper()}</td><td>{_lk(t)}</td>"
                f"<td>{_money(t['spot'])}</td><td>{'&gt;' if up else '&lt;'} {_money(t['price'])}</td>"
                f"<td><b>{_money(t['climax'])}</b></td><td><b>{_e(STATUS_TXT.get(t['status'], t['status']))}{when}</b>"
                f"{'<br><small>' + _e(t['note']) + '</small>' if t.get('note') else ''}</td>"
                f"<td>{best:+.2f}</td><td>{_e(_need(spot, t['climax'], side)) if live else '—'}</td></tr>")
    if not rows:
        return "<p class='muted'>No trigger has locked today yet.</p>"
    head = ("Ticker", "Side", "Locked on", "Spot at lock", "Locked trigger", "Parabolic Climax (stated at lock)",
            "Status", "Best move since lock", "Climax distance now")
    return ("<table><tr>" + "".join(f"<th>{h}</th>" for h in head) + "</tr>" + "\n".join(rows) + "</table>")


def _section3(tickers, states, now, hold_text) -> str:
    items = []
    for sym in tickers:
        st = states.get(sym) or {}
        row = st.get("row")
        if not row:
            continue
        view, cls, active = action_view(st, row, now)
        status = _status(st, now)
        if not active and not status:
            continue
        items.append(f"<li class='{cls}'><b>{_e(sym)}</b> (spot {_money(row['live_spot'])}): {view.replace('<br>', ' ')}"
                     f"<br><small>Holding: {_e(hold_text)} · abandon: {_e(row['anchor']['abandon_rule'])}</small>"
                     f"{'<br><b>' + _e(status) + '</b>' if status else ''}</li>")
    if not items:
        return "<p class='muted'>No active triggers: every ticker is on Wait (no trigger locked).</p>"
    return "<ul>" + "\n".join(items) + "</ul>"


CSS = """
body{font-family:Segoe UI,Arial,sans-serif;margin:16px;color:#1d2330;background:#f6f7f9}
h1{font-size:20px;margin:0 0 4px} h2{font-size:16px;margin:22px 0 6px}
.meta{color:#5b6475;font-size:13px;margin-bottom:8px}
table{border-collapse:collapse;width:100%;background:#fff;font-size:12.5px}
th,td{border:1px solid #d9dde5;padding:5px 7px;vertical-align:top;text-align:left}
th{background:#eef1f6;font-weight:600;position:sticky;top:0;z-index:2;box-shadow:inset 0 -1px #c5cbd6}
/* frozen header (user's request): each table's header sticks while that table is on screen,
   then the next table's header takes over */
small{color:#5b6475} .muted{color:#8a93a3}
tr.call td:first-child,li.call{border-left:4px solid #1f9d55} tr.put td:first-child,li.put{border-left:4px solid #d64545}
tr.exit td:first-child,li.exit{border-left:4px solid #e08a00}
li{background:#fff;margin:4px 0;padding:6px 8px;list-style:none} ul{padding:0}
.callt{color:#1f9d55}.putt{color:#d64545}
.news{min-width:220px;font-size:12px}.news a{color:#1d4f91;text-decoration:none}.earn{color:#b35c00}
.note{font-size:12px;color:#5b6475;margin-top:18px}
.zones{min-width:260px}
.skewc{min-width:200px}
.dot{font-size:13pt;line-height:1}.dot.green,.skew.green{color:#138a36}.dot.red,.skew.red{color:#c62828}.dot.gray,.skew.gray{color:#7d8590}
.pcr{margin-top:2pt;padding-top:2pt;border-top:1px dashed #c5cbd6}
"""


def _every(sec) -> str:
    sec = int(sec)
    return f"{sec // 60} min" if sec >= 60 and sec % 60 == 0 else f"{sec} s"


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
<div class="meta">Updated <b>{now:%a %b %d, %Y %I:%M:%S %p} ET</b> · next refresh in {_every(refresh_s)} ·
data: Robinhood live feed · anchor: {_e(anchor['regime'])} ({_e(anchor['window_label'])}) · mode: {_e(mode)}</div>
<h2>1. Automated Take Action Report Summary</h2>
{_section1(tickers, states, pre, now, hold_text)}
<h2>2. Live 0DTE Multi-Asset Scalp Matrix</h2>
{_section2(tickers, states, now, hold_text)}
<h2>3. Active Trigger Execution &amp; Parabolic Exit Summary</h2>
{_section3(tickers, states, now, hold_text)}
<h2>4. Options Flow: how contracts are shifting</h2>
{_flow(tickers, states)}
<p class='note' style='margin-top:4px'>From Robinhood option-chain snapshots every 2 min (nearest expiry, strikes within 8%
of spot). Volume is the day's running total, so the difference between snapshots is what traded in between. Robinhood
does not say whether a trade was a buy or a sell: "net delta traded" is the share-equivalent direction IF the
contracts were bought. vol/OI above 1 = mostly new positions opened today. Walls = strike with the most open interest +
volume above (calls) / below (puts) spot. Flow lean needs the last-15-min put/call ratio, premium and net delta to
agree. Information only: never used for signals.</p>
<h2>Tracked setups today (trigger lock → Parabolic Climax)</h2>
{_tracking(tickers, states)}
<div class="note">[LOCKED] = trigger locked when a 5-minute candle closed with the setup intact (right side of VWAP,
DMX ±50, ADX expanding), or on 1-minute momentum (paper / report: D+ over D- for calls, D- over D+ for puts, held 3
straight minutes with the gap widening faster each minute, puts 1.5x as fast; ADX 25+ and rising; DMX ±35+ and
growing; volume 1.25x+ and expanding). Its Parabolic Climax is stated then and tracked. DMX and ADX both shrinking
for 2 straight minutes kills a lock (back to Wait). A candle closing back across VWAP with DMX
past ∓35 (the engine's reversal test) invalidates it. Projected high / low = spot ± the engine's
ATR band for the current anchor. Corporate driver = Robinhood earnings date and latest headlines (refreshed every 15 min); macro = major US
releases from FRED (once a day; usual release times ET). Information only, never used for signals. Imbalance needs a
data feed Robinhood does not provide. Supply / demand zones: prior-day high / low / close, opening range,
prior-days high / low, today's high / low and high-volume price nodes; RVOL = today's volume vs the prior days by this
time. Reach / breach / reject odds are counted from months of 5-minute history with the same zone code (breach = a
close 0.15% beyond the zone, reject = a close 0.5 ATR back, within 30 min); they are past frequencies, not promises.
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
