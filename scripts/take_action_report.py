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
import json
import os
import re
import traceback
from datetime import datetime, timedelta, time as dtime

import robinhood_executor as ex
import take_action_engine as eng
import options_flow as oflow
import walls
import smas
import volume_pace as vp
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


def _chg(a, b) -> str:
    """Spot vs prior close: % change with the dollar change next to it (user's request)."""
    if a is None or not b:
        return "—"
    d = a - b
    return f"{(a / b - 1) * 100:+.2f}% · {'+' if d >= 0 else '-'}${abs(d):,.2f}"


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


def trailing_html(st: dict) -> str:
    """Under the prior close (user's request): the last 5 completed sessions' % change (close vs the
    close before it), newest date first."""
    days = st.get("hist_d")
    if days is None:
        return "<div class='trail muted'>5 days: loading</div>"
    if len(days) < 2:
        return ""
    rows = []
    for prev, cur in list(zip(days, days[1:]))[-5:][::-1]:
        ch = (cur["close"] / prev["close"] - 1) * 100 if prev["close"] else 0.0
        cls = "green" if ch > 0 else "red" if ch < 0 else "gray"
        rows.append(f"<tr><td>{cur['d']:%a %b %d}</td><td class='{cls}'>{ch:+.2f}%</td></tr>")
    return f"<table class='trail'>{''.join(rows)}</table>"


def spot_extras(st: dict, row: dict | None, spot: float | None, now: datetime) -> str:
    """Under the spot price (user's requests): the session VWAP (accumulated from the 9:30 open, live), then the
    GAMMA LEVELS table (Dec 23 2026; it replaced the SMA table, which moved under the prior close) and the volume box."""
    out = ""
    if row and row.get("vwap") is not None:
        v = row["vwap"]
        out = f"<div class='sx'>VWAP (session, live) <b>{_money(v)}</b> · spot {_pct(spot, v)}</div>"
    src = gamma_source(st, row, spot)
    out += gamma_status_html({"gamma": src[1]}, spot) if src else ""
    return out + f"<div class='spotbox'>{gamma_html(st, row, spot)}{volume_html(st, row, now)}</div>"


def gamma_source(st: dict, row: dict | None, spot: float | None):
    """(chain rows, engine gamma dict) for the gamma status / levels: the chain the engine used this session; when
    there is none (user, Dec 23 2026: a report restarted after the close showed "waiting for the option chain"), the
    latest saved option-chain snapshot of today (options flow, restored on restart), with zero gamma worked out from
    it by the engine's own formula. Contracts whose gamma Robinhood blanked after hours count 0. None if neither."""
    if not row or not spot:
        return None
    if st.get("chain"):
        return st["chain"], row.get("gamma") or {}
    f = st.get("flow") or {}
    snaps = f.get("snaps") or []
    if not snaps:   # load_flow restores today's snapshots only
        return None
    rows = [{"strike": k[1], "type": k[0], "gamma": v.get("gamma") or 0.0, "oi": v.get("oi") or 0.0}
            for k, v in snaps[-1]["c"].items()]
    if not any(r["gamma"] > 0 and r["oi"] > 0 for r in rows):
        return None
    return rows, eng.compute_gamma_from_chain(spot, rows)


def gamma_status_html(row: dict | None, spot: float | None) -> str:
    """Right under the VWAP (user's request, Dec 23 2026): the current gamma status from the engine (Long Gamma /
    Short Gamma / Gamma Flip Zone) and spot's distance from zero gamma. Information only."""
    g = (row or {}).get("gamma") or {}
    state, zg = g.get("gamma_state"), g.get("zero_gamma_level")
    if not state or not zg or not spot:
        return ""
    cls = {"Long Gamma": "callt", "Short Gamma": "putt"}.get(state, "flipt")
    return (f"<div class='sx gst'>Gamma: <b class='{cls}'>{_e(state)}</b> · zero γ {_money(zg)} "
            f"({'spot ' + ('above' if spot > zg else 'below') if abs(spot / zg - 1) * 100 > 0.005 else 'at it'})</div>")


def gamma_html(st: dict, row: dict | None, spot: float | None) -> str:
    """GAMMA LEVELS (user's request, Dec 23 2026), as a table: Short gamma, Long gamma, Zero gamma (the engine's
    level), then where spot is gravitating to: above zero gamma dealers are long gamma and dampen moves, so price
    tends to pull toward the long-gamma strike; below it they are short gamma and amplify moves, so price can slide
    toward the short-gamma strike; within CHOP_PCT of zero gamma it is the flip zone. Information only; not backtested."""
    src = gamma_source(st, row, spot)
    lv = oflow.gamma_levels(src[0], spot) if src else None
    zg = (src[1] or {}).get("zero_gamma_level") if src else None
    if not lv or not zg or not spot:
        return "<table class='gamt'><tr><td class='muted'>Gamma levels: waiting for the option chain</td></tr></table>"
    def line(name, cls, k):
        return (f"<tr><td class='{cls}'>{name}</td><td><b>{_money(k)}</b></td><td>{_pct(k, spot)}</td></tr>" if k
                else f"<tr><td class='{cls}'>{name}</td><td colspan='2' class='muted'>none</td></tr>")
    if abs(spot / zg - 1) * 100 <= CHOP_PCT:
        to = f"⇄ <b>Zero γ {_money(zg)}</b>: flip zone, pinned / choppy"
    elif spot > zg:
        k = lv["long"] or zg
        to = (f"{'▲' if k > spot else '▼'} <b>Long γ {_money(k)}</b>: above zero γ, dealers dampen moves (pull)"
              if lv["long"] else f"▼ <b>Zero γ {_money(zg)}</b>: above zero γ, no long-γ strike")
    else:
        k = lv["short"] or zg
        to = (f"{'▲' if k > spot else '▼'} <b>Short γ {_money(k)}</b>: below zero γ, dealers amplify moves (slide)"
              if lv["short"] else f"▲ <b>Zero γ {_money(zg)}</b>: below zero γ, no short-γ strike")
    return (f"<table class='gamt'>{line('Short γ', 'putt', lv['short'])}{line('Long γ', 'callt', lv['long'])}"
            f"{line('Zero γ', '', zg)}<tr><td colspan='3' class='gto'><div>Gravitating to {to}</div></td></tr></table>")


def sma_html(st: dict, spot: float | None, now: datetime) -> str:
    """Under the prior close and its 5-day table (user's request, Dec 23 2026; was under the spot): the 10 / 50 /
    200-day SMAs as a table, each with the date last breached (intraday touch-through) and the SMA level that day."""
    days = st.get("hist_d")
    if days is None:
        return "<table class='smat'><tr><td class='muted'>SMAs: loading</td></tr></table>"
    cells = []
    for x in smas.view(days, spot, now.date(), st.get("bars")):
        if "missing" in x:
            cells.append(f"<tr><td>SMA {x['n']}d <b>n/a</b><br><small>only {x['missing']} days</small></td></tr>")
            continue
        d = x["breach_date"]
        when = ("today" if d == now.date() else
                (f"{d:%b %d}" if d.year == now.year else f"{d:%b %d '%y}") if d else "none in 5 yrs")
        at_px = f" @ {_money(x['breach_price'])}" if x["breach_price"] is not None else ""
        arrow = {"above": " ▲", "below": " ▼"}.get(x["side"], "")
        cells.append(f"<tr><td>SMA {x['n']}d <b>{_money(x['sma'])}</b>{arrow}"
                     f"<br><small>breached {when}{at_px}</small></td></tr>")
    return f"<table class='smat'>{''.join(cells)}</table>"


def volume_html(st: dict, row: dict | None, now: datetime) -> str:
    """Under the SMAs, in bold, a few points down (user's request): volume traded since the opening bell, HIGH /
    LOW / FLAT against the usual volume by this time of day (last 20 sessions), and the DMX value."""
    if not row:
        return ""
    p = vp.pace(st.get("hist_h"), st.get("bars"), now.date(), st.get("forming"), now)
    d = row.get("dmx") or {}
    dmx = f"DMX {d['dmx_score']:+d} {_e(d.get('dmx_tier', ''))}" if d.get("dmx_score") is not None else ""
    if not p:
        vol = "Volume since open: waiting for the first 5-min candle"
    elif p["label"] is None:
        vol = f"Volume since open {vp.fmt(p['vol'])} · usual not known yet"
    else:
        cls = {"HIGH": "green", "LOW": "red", "FLAT": "gray"}[p["label"]]
        vol = (f"Volume since open {vp.fmt(p['vol'])}<br><span class='{cls}'>{p['label']}</span> "
               f"{p['ratio']:.2f}x usual by {p['at']:%H:%M}")
    return f"<div class='volx'>{vol}" + (f"<br>{dmx}" if dmx else "") + "</div>"


def trigger_hold(st: dict, row: dict, side: str, holds: dict | None) -> str:
    """Under a call / put trigger, ONLY when that trigger is met (user's request): its Parabolic Climax
    and the holding period in force now. Met = the engine says Buy for that side, a live lock on that
    side, or a 3-Regime trigger on that side whose take-profit is not yet reached."""
    holds = holds or {}
    out = []
    sig = row.get("signal_code")
    t = next((x for x in reversed(_live_locks(st)) if x["side"] == side), None)
    if sig == f"BUY_{side.upper()}" or t:
        climax = t["climax"] if t else row[f"{side}_tp"]
        out.append(f"↳ Climax <b>{_money(climax)}</b>" + (f" · hold {_e(holds['ta'])}" if holds.get("ta") else ""))
    lk = st.get("r3lock")
    if lk and lk["side"] == side and lk["status"] in ("ACTIVE", "REACHED"):
        out.append(f"↳ 3-Regime {lk['at']:%H:%M}: TP <b>{_money(lk['tp'])}</b>"
                   + (" (reached, 2-min hold)" if lk["status"] == "REACHED" else "")
                   + (f" · hold {_e(holds['r3'])}" if holds.get("r3") else ""))
    return "".join(f"<br><small class='th'>{x}</small>" for x in out)


def management_html(st: dict, row: dict, holds: dict | None) -> str:
    """Management Action column (user's request; replaced the Trigger Spot Price column): what to do now for
    this ticker, then the open position (entry, now, take-profit, stop, profit floor, sell-by) when one is held.
    Display only: the trading session makes its own decisions."""
    holds = holds or {}
    lk, sig, r = st.get("r3lock"), row.get("signal_code"), st.get("regime3") or {}
    if row.get("premarket"):   # PRE-MARKET ENGINE (display only)
        lean = "Call" if row["live_spot"] >= row["vwap"] else "Put"
        seen = {"BUY_CALL": "Buy Call", "BUY_PUT": "Buy Put", "REVERSAL_CALL": "Reversal → Call",
                "REVERSAL_PUT": "Reversal → Put", "EXIT_FAST": "Exit Fast"}.get(row.get("prov_signal"))
        return (f"🌅 <b>PRE-MARKET read</b>: leaning {lean} ({'above' if lean == 'Call' else 'below'} pre-market VWAP)"
                + (f" · engine reads {seen}" if seen else "")
                + f"<br><small class='muted'>{row.get('pm_candles', 0)} pre-market candles · display only · "
                f"triggers lock from 9:35, buys from 9:33</small>")
    if lk and lk["status"] == "REACHED":
        ins = (f"🎯 <b>TP {_money(lk['tp'])} reached</b> {lk['reached_at']:%H:%M}: held 2 min, sold by "
               f"{lk['reached_at'] + timedelta(seconds=120):%H:%M:%S}")
    elif lk and lk["status"] == "ACTIVE":
        up = lk["side"] == "call"
        ins = (f"{'🟢' if up else '🔴'} <b>BUY {lk['side'].upper()} {'&gt;' if up else '&lt;'} {_money(lk['trigger'])}</b> "
               f"<small>(3-Regime {lk['at']:%H:%M})</small><br>TP <b>{_money(lk['tp'])}</b>"
               + (f" · hold {_e(holds['r3'])}" if holds.get("r3") else "")
               + ("" if up else "<br><small>stock mode: no short selling (calls only)</small>"))
    elif sig in ("BUY_CALL", "BUY_PUT"):
        side = "call" if sig == "BUY_CALL" else "put"
        t = next((x for x in reversed(_live_locks(st)) if x["side"] == side), None)
        trig, climax = (t["price"], t["climax"]) if t else (row[f"{side}_trigger"], row[f"{side}_tp"])
        ins = (f"{'🟢' if side == 'call' else '🔴'} <b>BUY {side.upper()} {'&gt;' if side == 'call' else '&lt;'} "
               f"{_money(trig)}</b> <small>(Take Action)</small><br>Climax <b>{_money(climax)}</b>"
               + (f" · hold {_e(holds['ta'])}" if holds.get("ta") else ""))
    elif reversal_now(st, row, _row_now(st, row)):
        rv = reversal_now(st, row, _row_now(st, row))
        ins = (f"🔄 <b>REVERSAL {rv['frm'][0]} → {rv['to'][0]}</b> <small>({rv['at']:%H:%M})</small><br>"
               f"no buy until a {rv['to'].lower()} trigger locks")
    elif _live_locks(st):
        t = _live_locks(st)[-1]
        up = t["side"] == "call"
        ins = (f"🔒 <b>READY {t['side'].upper()} {'&gt;' if up else '&lt;'} {_money(t['price'])}</b> "
               f"<small>(locked, valid)</small><br>Climax {_money(t['climax'])} · buy only if the trigger breaks")
    elif str(r.get("state", "")).endswith("Watch"):
        ins = f"🟡 <b>WATCH</b> {_e(r['state'])} · not a buy yet"
    else:
        ins = "⏸️ <b>WAIT</b>: no valid trigger · no new buys"
    try:   # display extra: never breaks the column
        ins += exec_hold_html(st, _row_now(st, row))
    except Exception:
        pass
    pos = st.get("mgmt_pos")
    if pos:
        ins += "<div class='mpos'>" + "<br>".join(_e(x) for x in pos) + "</div>"
    return ins


MGMT_LABEL = {"tp": "TP reached", "buy_call": "BUY CALL", "buy_put": "BUY PUT", "rev_pc": "REVERSAL P→C",
              "rev_cp": "REVERSAL C→P", "ready_call": "READY CALL", "ready_put": "READY PUT", "watch": "WATCH",
              "wait": "WAIT"}


def reversal_now(st: dict, row: dict | None, now: datetime) -> dict | None:
    """REVERSAL SETUP (user, Dec 30 2026: "Reversal P to C or C to P" on the page and the header dots): the engine's own
    Reversal reading now, or a lock invalidated by a reversal candle (close back across VWAP, DMX past ∓35) within
    REVERSAL_SHOW_S. Returns {frm, to, at, kind} ('rev_pc' Put→Call, 'rev_cp' Call→Put) or None. Display only."""
    sig = (row or {}).get("signal_code")
    if sig in ("REVERSAL_CALL", "REVERSAL_PUT") and not (row or {}).get("provisional"):
        frm, to = ("Put", "Call") if sig == "REVERSAL_CALL" else ("Call", "Put")
        seen = st.get("rev_seen")
        if not seen or seen["to"] != to or seen["at"].date() != now.date() \
                or (now - seen["last"]).total_seconds() > REVERSAL_SHOW_S:
            seen = st["rev_seen"] = {"to": to, "at": now, "last": now}
        seen["last"] = now
        return {"frm": frm, "to": to, "at": seen["at"], "kind": "rev_pc" if to == "Call" else "rev_cp", "how": "engine"}
    tracked = st.get("tracked") or []
    last = tracked[-1] if tracked else None
    if (last and last["status"] == "INVALIDATED" and last.get("status_at")
            and 0 <= (now - last["status_at"]).total_seconds() < REVERSAL_SHOW_S):
        frm = last["side"].capitalize()
        to = "Put" if frm == "Call" else "Call"
        return {"frm": frm, "to": to, "at": last["status_at"], "kind": "rev_pc" if to == "Call" else "rev_cp",
                "how": "lock invalidated"}
    return None


def reversal_html(rv: dict | None) -> str:
    if not rv:
        return ""
    return (f"<div class='rev rev-{rv['kind']}'>🔄 <b>Reversal {rv['frm'][0]} → {rv['to'][0]}</b> "
            f"({rv['frm']} to {rv['to']}) {rv['at']:%H:%M}<br><small>{rv['to'].lower()} direction not validated yet: "
            f"no buy until a {rv['to'].lower()} trigger locks</small></div>")


_PAGE_NOW: dict = {"now": None}   # the page's clock, set by render_html (mgmt_kind has no `now` argument)


def _row_now(st: dict, row: dict | None) -> datetime:
    return _PAGE_NOW["now"] or datetime.now(ex.EST)


def mgmt_kind(st: dict, row: dict | None) -> str:
    """The Management Action as one word (same order of checks as management_html), for the header dots."""
    if not row:
        return "wait"
    lk, sig, r = st.get("r3lock"), row.get("signal_code"), st.get("regime3") or {}
    if row.get("premarket"):   # PRE-MARKET ENGINE (display only)
        lean = "Call" if row["live_spot"] >= row["vwap"] else "Put"
        seen = {"BUY_CALL": "Buy Call", "BUY_PUT": "Buy Put", "REVERSAL_CALL": "Reversal → Call",
                "REVERSAL_PUT": "Reversal → Put", "EXIT_FAST": "Exit Fast"}.get(row.get("prov_signal"))
        return (f"🌅 <b>PRE-MARKET read</b>: leaning {lean} ({'above' if lean == 'Call' else 'below'} pre-market VWAP)"
                + (f" · engine reads {seen}" if seen else "")
                + f"<br><small class='muted'>{row.get('pm_candles', 0)} pre-market candles · display only · "
                f"triggers lock from 9:35, buys from 9:33</small>")
    if lk and lk["status"] == "REACHED":
        return "tp"
    if lk and lk["status"] == "ACTIVE":
        return f"buy_{lk['side']}"
    if sig in ("BUY_CALL", "BUY_PUT"):
        return "buy_call" if sig == "BUY_CALL" else "buy_put"
    rv = reversal_now(st, row, _row_now(st, row))
    if rv:
        return rv["kind"]
    if _live_locks(st):
        return f"ready_{_live_locks(st)[-1]['side']}"
    if str(r.get("state", "")).endswith("Watch"):
        return "watch"
    return "wait"


def lock_kind(st: dict) -> str:
    """Setup / lock state for the ticker cell colour (user's request): the newest valid lock, else a setup forming."""
    locks = [t for t in (st.get("call_lock"), st.get("put_lock")) if t]
    if locks:
        return f"{max(locks, key=lambda t: t['at'].timestamp() if t.get('at') else 0.0)['side']}-locked"
    for side in ("call", "put"):
        if st.get(f"{side}_since"):
            return f"{side}-forming"
    return ""


def ticker_cell(sym: str, st: dict) -> str:
    k = lock_kind(st)
    return f"<td id='tk-{_e(sym)}' class='tk{' tk-' + k if k else ''}'><b>{_e(sym)}</b></td>"


def dots_html(tickers, states, trackers: list[dict] | None = None, pre: dict | None = None) -> str:
    """Header strip (user's request): every ticker as a round dot coloured by its Management Action, with its dollar
    change vs the prior close; click = its row."""
    out = []
    for sym in tickers:
        st = states.get(sym) or {}
        row = st.get("row")
        k = mgmt_kind(st, row)
        p = (pre or {}).get(sym) or {}
        spot, pc = (row.get("live_spot"), row.get("prior_close")) if row else (p.get("spot"), p.get("prior_close"))
        chg = ""
        if spot is not None and pc:
            d = spot - pc
            chg = f"<span class='dchg'>{'+' if d >= 0 else '−'}${abs(d):,.2f}</span>"
        out.append(f"<a class='dot m-{k}' href='#tk-{_e(sym)}' title='{_e(sym)}: {MGMT_LABEL[k]}'>{_e(sym)}{chg}</a>")
    legend = " ".join(f"<span class='lg'><i class='m-{k}'></i>{v}</span>" for k, v in MGMT_LABEL.items())
    return (f"<div class='dots'>{''.join(out)}{trackers_html(trackers)}</div><div class='legend'>{legend}"
            "<span class='lg trk-note'>right: market trackers, not traded</span></div>")


TRACK_LABEL = {"VIX": ("VIX", "fear gauge"), "NDX": ("NDX", "Nasdaq-100"), "IEF": ("10Y", "IEF · price ↑ = yield ↓")}


def trackers_html(trackers: list[dict] | None) -> str:
    """Far right of the header dots (user's request): VIX, Nasdaq-100, 10-year (IEF). Tracking only, never traded."""
    if trackers is None:
        return ""
    cells = []
    for t in trackers:
        name, tip = TRACK_LABEL.get(t["sym"], (t["sym"], ""))
        v, p = t.get("value"), t.get("prev")
        if v is None:
            body, cls = "n/a", "gray"
        else:
            num = f"{v:,.0f}" if v >= 1000 else f"{v:,.2f}"
            if p:
                ch = (v / p - 1) * 100
                good = ch < 0 if t["sym"] == "VIX" else ch > 0      # VIX rising = fear = red
                cls = "gray" if abs(ch) < 0.005 else "green" if good else "red"
                body = f"{num}<br><span class='{cls}'>{ch:+.2f}%</span>" + ("<br><small>since open</small>" if t.get("ref") == "open" else "")
            else:
                body, cls = f"{num}<br><span class='gray'>—</span>", "gray"
            if t["sym"] == "IEF" and p:
                body += f"<br><small>yield {'↓' if v > p else '↑' if v < p else '='}</small>"
        cells.append(f"<div class='dot trk' title='{_e(tip)} (tracking only, not traded)'><b>{name}</b>{body}</div>")
    return f"<div class='trks'>{''.join(cells)}</div>"


ALERT_RECENT_S = 300   # only events detected in the last 5 min raise a flash alert


def alerts(tickers, states, now: datetime) -> list[dict]:
    """Flash alerts (user's request): an impending setup (setup forming) or an activated trigger (trigger locked,
    trigger crossed, 3-Regime ACTIVE). Each has a stable id so the page pops it once, then again a minute later."""
    out = []
    def recent(t):
        return t is not None and 0 <= (now - t).total_seconds() <= ALERT_RECENT_S
    for sym in tickers:
        st = states.get(sym) or {}
        for side in ("call", "put"):
            since = st.get(f"{side}_since")
            if since and not st.get(f"{side}_lock") and recent(since):
                out.append({"id": f"{sym}-{side}-forming-{since.isoformat()}", "kind": f"{side}-forming",
                            "text": f"⚠️ {sym}: {side.upper()} setup forming · locks if the {_next_close(now):%H:%M} candle closes with it"})
        for t in _live_locks(st):
            sign = "&gt;" if t["side"] == "call" else "&lt;"
            if recent(t.get("at")):
                out.append({"id": f"{sym}-{t['side']}-lock-{t['at'].isoformat()}", "kind": f"{t['side']}-locked",
                            "text": f"🔒 {sym}: {t['side'].upper()} trigger LOCKED {sign} {_money(t['price'])} · climax {_money(t['climax'])}"})
            if t["status"] == "CROSSED" and recent(t.get("status_at")):
                out.append({"id": f"{sym}-{t['side']}-crossed-{t['status_at'].isoformat()}", "kind": f"{t['side']}-locked",
                            "text": f"⚡ {sym}: {t['side'].upper()} trigger ACTIVATED (crossed {_money(t['price'])}) · climax {_money(t['climax'])}"})
        rv = reversal_now(st, st.get("row"), now)
        if rv and recent(rv["at"]):
            out.append({"id": f"{sym}-rev-{rv['kind']}-{rv['at'].isoformat()}", "kind": f"{rv['to'].lower()}-forming",
                        "text": f"🔄 {sym}: REVERSAL {rv['frm'][0]} → {rv['to'][0]} ({rv['frm']} to {rv['to']}) · "
                                f"{rv['to'].lower()} not validated yet"})
        lk = st.get("r3lock")
        if lk and lk["status"] == "ACTIVE" and recent(lk.get("at")):
            sign = "&gt;" if lk["side"] == "call" else "&lt;"
            out.append({"id": f"{sym}-r3-{lk['side']}-{lk['at'].isoformat()}", "kind": f"{lk['side']}-locked",
                        "text": f"⚡ {sym}: 3-Regime {lk['side'].upper()} ACTIVE {sign} {_money(lk['trigger'])} · TP {_money(lk['tp'])}"})
    return out


ALERT_JS = """
(function(){
  var A=JSON.parse(document.getElementById('alerts').textContent||'[]'),K='ta_alerts_v1',S={},now=Date.now();
  try{S=JSON.parse(localStorage.getItem(K)||'{}')}catch(e){}
  A.forEach(function(a){if(!S[a.id])S[a.id]={t0:now,text:a.text,kind:a.kind}});
  Object.keys(S).forEach(function(id){if(now-S[id].t0>600000)delete S[id]});
  try{localStorage.setItem(K,JSON.stringify(S))}catch(e){}
  var box=document.getElementById('flash');
  function show(a,end){var d=document.createElement('div');d.className='fl fl-'+a.kind;d.innerHTML=a.text;
    box.appendChild(d);setTimeout(function(){d.remove()},Math.max(0,end-Date.now()))}
  Object.keys(S).forEach(function(id){var a=S[id];   // pop 15 s, then again 1 min after the first one ends
    [[a.t0,a.t0+15000],[a.t0+75000,a.t0+90000]].forEach(function(w){
      if(now>=w[0]&&now<w[1])show(a,w[1]);else if(now<w[0])setTimeout(function(){show(a,w[1])},w[0]-now)})})
})();
"""


def _hold_only(st: dict, row: dict, side: str, holds: dict | None) -> str:
    """Section 2: the climax is already in the cell; add only the holding period once triggered."""
    holds = holds or {}
    sig = row.get("signal_code")
    lines = []
    if (sig == f"BUY_{side.upper()}" or any(x["side"] == side for x in _live_locks(st))) and holds.get("ta"):
        lines.append(f"hold {_e(holds['ta'])}")
    lk = st.get("r3lock")
    if lk and lk["side"] == side and lk["status"] in ("ACTIVE", "REACHED") and holds.get("r3"):
        lines.append(f"3-Regime TP {_money(lk['tp'])} · hold {_e(holds['r3'])}")
    return "".join(f"<br><small class='th'>{x}</small>" for x in lines)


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
    """Put/call block under the DMX state (user's format): puts/calls = ratio, the previous reading
    (last check), the change from the opening value, and the volume / open-interest dot (green
    bullish, red bearish, gray no clear lean)."""
    p = st.get("pcr")
    if not p or not p.get("now"):
        return "<div class='pcr'><small class='muted'>Put/Call: waiting for option volume</small></div>"
    n, h, o = p["now"], p.get("hist") or [], p.get("open")
    prev = f"{h[-2][1]:.2f}" if len(h) >= 2 else "-"
    since = f"{n['ratio'] - o['ratio']:+.2f}" if o else "set at 9:35"
    out = [f"<b>Put/Call</b> {_k(n['pv'])}/{_k(n['cv'])} = <b>{n['ratio']:.2f}</b> · last check {prev} · "
           f"from open {since}"]
    v = oflow.voi_read(st, _row_now(st, None))
    if v:   # VOL/OI x IV (user, Dec 31 2026): who bought the heavier side decides the colour, not turnover alone
        base = f"Vol/OI calls {v['call']:.2f} · puts {v['put']:.2f}"
        if not v["heavy"]:
            out.append(f"<small>{base} (even) <span class='vdot gray'>●</span></small>")
        else:
            side = "calls" if v["heavy"] == "call" else "puts"
            ivt = f"{side[:-1]} IV {v['iv'] * 100:+.1f} {v['horizon']}" if v["iv"] is not None else "IV not read yet"
            if v["who"]:
                tip = "bullish" if v["view"] > 0 else "bearish"
                txt = f"traders <b>{'BUYING' if v['who'] == 'bought' else 'SELLING'} {side}</b> ({tip})"
                dot = "green" if v["view"] > 0 else "red"
            else:
                tip, dot = "unclear", "gray"
                txt = "buyer / seller unclear" + (" (IV flat)" if v["iv"] is not None else "")
            out.append(f"<small>{base} · {side} heavier · {ivt} → {txt} "
                       f"<span class='vdot {dot}' title='{tip}'>●</span></small>")
    agree = flow_agree_html(st, v)
    if agree:
        out.append(agree)
    return "<div class='pcr'>" + "<br>".join(out) + "</div>"


def flow_agree_html(st: dict, v: dict | None) -> str:
    """FLOW CHECK (user, Dec 31 2026: "it's about information that agree for decision making"): do the option-flow
    readings point the same way? Directional skew (>= 2 votes), dealer hedging (IV-signed), vol/OI x IV. Display only."""
    sc = sum(x[1] for x in skew.votes(st))
    h = oflow.dealer_hedge(st, _row_now(st, None))
    reads = [("skew", 1 if sc >= 2 else -1 if sc <= -2 else 0),
             ("dealers", {"BUY": 1, "SELL": -1}.get((h or {}).get("dir"), 0)),
             ("vol/OI+IV", (v or {}).get("view", 0))]
    bull = [n for n, x in reads if x > 0]
    bear = [n for n, x in reads if x < 0]
    if not bull and not bear:
        return ""
    if bull and bear:
        return (f"<small><b>Flow check: MIXED</b> · bullish {', '.join(bull)} vs bearish {', '.join(bear)} "
                f"(weaker backing)</small>")
    side, names = ("bullish", bull) if bull else ("bearish", bear)
    return (f"<small><b class='{'callt' if bull else 'putt'}'>Flow check: {side} {len(names)}/3</b> "
            f"({', '.join(names)}{' agree' if len(names) > 1 else ''})</small>")


CHOP_PCT = 0.90   # the engine's own "Gamma Flip Zone": spot within 0.90% of the zero-gamma level


PIN_FROM = dtime(15, 30)    # dealer pin shown from 3:30 PM (user's request)
MAX_PAIN_PCT = 2.0          # max pain shown only while spot is within 2% of it (user's request)
MAX_PAIN_WINDOWS = ((dtime(9, 30), dtime(10, 30)), (dtime(15, 30), dtime(23, 59)))   # first hour + from 3:30 PM
PIN_ALWAYS_FROM = dtime(15, 45)   # from 3:45 PM both stay shown, steady, whatever the distance (user, Dec 23 2026; was 3:56)


def pin_html(st: dict, spot: float | None, now: datetime) -> str:
    """Under the session high / low (user's request): the dealer pin from 15:30; max pain in the first hour
    (9:30-10:30) and from 15:30, only while spot is within MAX_PAIN_PCT of it; from 15:45 both are shown
    steadily whatever the distance (the last reading is kept if a chain fetch misses). Nearest expiry's chain; information only, never a signal."""
    fs = oflow.summary(st, now) or {}
    lp = st.get("last_pin") or {}
    nt = ex.nominal(now).time()   # early-close day: 3:30 / 3:45 rules at 12:30 / 12:45 (user, Dec 24 2026)
    if lp.get("date") == now.date().isoformat() and nt >= PIN_FROM:   # restarted after 15:30: saved pin
        fs = {"pin": fs.get("pin") or lp.get("pin"), "max_pain": fs.get("max_pain") or lp.get("max_pain")}
    if nt >= PIN_ALWAYS_FROM:   # steady from 3:45 PM: a missing reading never blanks a level already shown
        seen = st.setdefault("pin_seen", {})
        if seen.get("date") != now.date().isoformat():
            seen.clear(); seen["date"] = now.date().isoformat()
        for k in ("pin", "max_pain"):
            if fs.get(k):
                seen[k] = fs[k]
        fs = {"pin": seen.get("pin"), "max_pain": seen.get("max_pain")}
    if not fs or spot is None:
        return ""
    out = []
    pin = fs.get("pin")
    if pin and nt >= PIN_FROM:
        out.append(f"📌 Dealer pin <b>{_money(pin)}</b>")   # no % next to it (user's request, Dec 23 2026)
    mp = fs.get("max_pain")
    t = nt
    in_window = any(a <= t <= b for a, b in MAX_PAIN_WINDOWS)
    if mp and (t >= PIN_ALWAYS_FROM or (in_window and abs(mp / spot - 1) * 100 <= MAX_PAIN_PCT)):
        out.append(f"Max pain <b>{_money(mp)}</b>")
    return "".join(f"<div class='pin'>{l}</div>" for l in out)


def last_pin_html(st: dict, spot: float | None, now: datetime) -> str:
    """Before 9:30 (user's request): the previous session's final dealer pin (and max pain) stays shown until the
    next session opens. st['last_pin'] = {'date', 'pin', 'max_pain'} saved by the session from 15:30 on."""
    lp = st.get("last_pin") or {}
    if not lp or now.time() >= dtime(9, 30) or str(lp.get("date")) >= now.date().isoformat():
        return ""
    d = datetime.strptime(str(lp["date"]), "%Y-%m-%d")
    out = []
    if lp.get("pin"):
        out.append(f"📌 Dealer pin <b>{_money(lp['pin'])}</b>")
    if lp.get("max_pain"):
        out.append(f"Max pain <b>{_money(lp['max_pain'])}</b>")
    if not out:
        return ""
    return "".join(f"<div class='pin'>{l}</div>" for l in out) + f"<small>final pin {d:%a %b %d}, until 9:29</small>"


def gamma_map_html(st: dict, row: dict | None, now: datetime) -> str:
    """Under the Supply / Demand Walls (user's request): where an upward squeeze triggers (above the call
    wall), where a downward squeeze triggers (below the put wall), and the chop zone around zero gamma
    (zero gamma +/- CHOP_PCT, the engine's Gamma Flip Zone). Information only, never a signal."""
    if not row:
        return ""
    spot = row["live_spot"]
    fs = oflow.summary(st, now)
    w = (fs or {}).get("walls") or {}
    out = []
    cw, pw = w.get("call"), w.get("put")
    if cw:
        hit = spot is not None and spot > cw
        out.append(f"<b class='callt'>▲ Squeeze up</b> above call wall <b>{_money(cw)}</b> {_pct(cw, spot)}"
                   + (" · <b>IN PLAY</b>" if hit else ""))
    if pw:
        hit = spot is not None and spot < pw
        out.append(f"<b class='putt'>▼ Squeeze down</b> below put wall <b>{_money(pw)}</b> {_pct(pw, spot)}"
                   + (" · <b>IN PLAY</b>" if hit else ""))
    if not (cw or pw):
        out.append("<span class='muted'>call / put walls: waiting for the option chain</span>")
    zg = (row.get("gamma") or {}).get("zero_gamma_level")
    if zg and fs:
        lo, hi = zg * (1 - CHOP_PCT / 100), zg * (1 + CHOP_PCT / 100)
        where = ("spot <b>IN CHOP</b>" if spot is not None and lo <= spot <= hi
                 else "spot above" if spot is not None and spot > hi else "spot below")
        out.append(f"≈ <b>Chop zone</b> {_money(lo)}–{_money(hi)} <small>(zero γ {_money(zg)} ±{CHOP_PCT:.1f}%)</small> · {where}")
    return "<div class='gmap'>" + "<br>".join(out) + "</div>"


def hedge_html(st: dict, row: dict | None, now: datetime) -> str:
    """DEALER HEDGE FLOW (user, Dec 30 2026), under the gamma map: are dealers estimated to be BUYING shares to hedge
    calls they sold (upward pressure) or SELLING shares to hedge puts they sold (downward pressure), since when, and
    whether gamma makes the follow-on hedging add to the move (short gamma) or lean against it (long gamma).
    ESTIMATE (Robinhood gives no trade side; new volume assumed customer-bought); display only, never a signal."""
    h = oflow.dealer_hedge(st, now)
    if not h:
        return "<div class='hedge'><small class='muted'>Dealer hedging: waiting for two option-chain snapshots</small></div>"
    def part(kind, n, wh, iv):   # IV-confirmed (user, Dec 31 2026) or the old assumption (traders bought)
        ivt = f" (IV {iv * 100:+.1f})" if iv is not None and wh else ""
        sold = wh != "sold"   # dealers sold the contracts unless IV says traders sold them
        return f"{kind} {'sold' if sold else 'bought'}{ivt}{'' if wh else ' (assumed)'} → {'buy' if n >= 0 else 'sell'} {_k(abs(n))}"
    split = (part("calls", h["call"], h["who"]["call"], h["civ"]) + " · "
             + part("puts", h["put"], h["who"]["put"], h["piv"]))
    when = f" since <b>{h['start']:%H:%M}</b>" if h["start"] else ""
    if h["dir"] == "BUY":
        head = f"<b class='callt'>⇧ Dealers est. BUYING ~{_k(h['net'])} sh</b> to hedge{when}"
    elif h["dir"] == "SELL":
        head = f"<b class='putt'>⇩ Dealers est. SELLING ~{_k(-h['net'])} sh</b> to hedge{when}"
    else:
        head = f"<b>⇔ Dealer hedging balanced</b>{when}"
    lines = [head, f"<small>last {h['min']:.0f} min: {split}</small>"]
    so = h.get("since_open")
    if so:
        n = oflow.hedge_net(so)
        lines.append(f"<small>since the open: net {'buy' if n >= 0 else 'sell'} {_k(abs(n))} sh</small>")
    zg = ((row or {}).get("gamma") or {}).get("zero_gamma_level")
    spot = (row or {}).get("live_spot")
    if h["dir"] in ("BUY", "SELL") and zg and spot:
        up = h["dir"] == "BUY"
        lo, hi = zg * (1 - CHOP_PCT / 100), zg * (1 + CHOP_PCT / 100)
        side_k = "call" if up else "put"
        if spot < lo and h["who"][side_k] == "bought" and abs(h[side_k]) >= 0.5 * (h["buy"] + h["sell"]):
            # user, Dec 31 2026: "useful signal when dealer is selling put into short gamma" (calls mirror it)
            iv = h["civ"] if up else h["piv"]
            lines.append(f"<b class='{'callt' if up else 'putt'}'>⚠ Dealers SELLING {'calls' if up else 'puts'} into short γ"
                         f"</b> <small>({side_k} IV {iv * 100:+.1f}: traders paying up)</small><br>"
                         f"<b>{'↑ upside squeeze can accelerate' if up else '↓ downside can accelerate'}</b> "
                         f"<small>(below zero γ {_money(zg)}: their hedging chases the move)</small>")
        elif spot < lo:
            lines.append(f"<b>{'↑ further upward' if up else '↓ further downward'} pressure likely</b> "
                         f"<small>(short γ below {_money(zg)}: dealer hedging chases the move)</small>")
        elif spot > hi:
            lines.append(f"<small>{'upward' if up else 'downward'} pressure may be absorbed (long γ above "
                         f"{_money(zg)}: dealers lean against moves)</small>")
        else:
            lines.append(f"<small>{'upward' if up else 'downward'} pressure · in the gamma flip zone (either way)</small>")
    return "<div class='hedge'>" + "<br>".join(lines) + "</div>"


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
        return ["<span class='muted'>waiting for the first option-chain snapshot</span>"] + [""] * 5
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
    return ["<br>".join(pc), prem, dl, hot, walls, iv]


def _flow_spot(st: dict) -> str:
    """Spot price (and change vs the prior close) right under the ticker in section 4, for easy reference (user's request)."""
    row = st.get("row") or {}
    spot = row.get("live_spot")
    if not spot:
        return ""
    chg = f" <small>({_chg(spot, row['prior_close'])})</small>" if row.get("prior_close") else ""
    return f"<br><span class='fspot'>{_money(spot)}</span>{chg}"


def setup_brief(st: dict, now: datetime) -> str:
    """Section 4's last column (user, Dec 30 2026; replaced Flow lean): the ticker's setup now - reversal, valid
    locks, setup forming, 3-Regime ACTIVE / Watch, else no setup."""
    row = st.get("row")
    if not row:
        return "<span class='muted'>waiting for session bars</span>"
    out = []
    rv = reversal_now(st, row, now)
    if rv:
        out.append(reversal_html(rv))
    for t in _live_locks(st):
        up = t["side"] == "call"
        out.append(f"🔒 <b class='{t['side']}t'>{t['side'].upper()} locked {'&gt;' if up else '&lt;'} {_money(t['price'])}</b> "
                   f"{t['at']:%H:%M}<br><small>climax {_money(t['climax'])}"
                   + (" · trigger crossed" if t["status"] == "CROSSED" else "") + "</small>")
    for side in ("call", "put"):
        if st.get(f"{side}_since") and not st.get(f"{side}_lock"):
            out.append(f"⚠️ <b>{side.capitalize()} setup forming</b><br><small>locks if the {_next_close(now):%H:%M} candle "
                       f"closes with it</small>")
    lk, r = st.get("r3lock"), st.get("regime3") or {}
    if lk and lk["status"] == "ACTIVE":
        out.append(f"⚡ <b>3-Regime {lk['side'].upper()} ACTIVE</b> {lk['at']:%H:%M}<br><small>TP {_money(lk['tp'])}</small>")
    elif str(r.get("state", "")).endswith("Watch"):
        out.append(f"🟡 3-Regime {_e(r['state'])}")
    return "<br>".join(out) if out else _no_setup(row)


def _flow(tickers, states, now: datetime | None = None) -> str:
    now = now or _row_now({}, None)
    head = ("Ticker", "Put / Call volume", "Premium traded", "Net delta traded (if bought)",
            "Where contracts are piling in (last 15 min)", "Call wall / Put wall", "At-the-money IV", "Setup now")
    rows = [f"<tr><td><b>{_e(sym)}</b>{_flow_spot(states[sym])}</td>" + "".join(f"<td>{c}</td>" for c in flow_cells(states[sym]))
            + f"<td class='setup4'>{setup_brief(states[sym], now)}</td></tr>"
            for sym in tickers]
    return "<table><tr>" + "".join(f"<th>{h}</th>" for h in head) + "</tr>" + "\n".join(rows) + "</table>"


def walls_html(st: dict, row: dict | None, now: datetime) -> str:
    """Supply / Demand Walls column (user's request; replaced Volume & Supply / Demand Zones):
    numbers only for the nearest level above / below that price has rejected 2+ times in its
    ~3-month hourly history (walls.py): price, distance, rejections since last broken, and today's
    tests."""
    row = row or {}
    hist = st.get("hist_h")
    if not row:
        return "<span class='muted'>waiting for session candles</span>"
    if not hist:
        return "<span class='muted'>loading hourly history</span>"
    w = walls.view(hist, st.get("bars") or [], now.date(), row["live_spot"])
    out = []
    for side, arrow, cls in (("supply", "▲", "putt"), ("demand", "▼", "callt")):
        z = w[side]
        name = side.capitalize()
        if not z:
            out.append(f"<small class='muted'>{arrow} {name}: none rejected {walls.MIN_REJECTS}+ times</small>")
            continue
        td = z["today"]
        now_txt = " · <b>TESTING NOW</b>" if z["testing"] else ""
        today_txt = (f"today {td['tests']} test{'s' if td['tests'] != 1 else ''}: {td['rejects']} rej / {td['breaks']} broke"
                     if td["tests"] else "today 0 tests")
        last = f"{z['last']:%b %d}" if z["last"] else "-"
        out.append(f"<b class='{cls}'>{arrow} {name} {_money(z['price'])}</b> {z['pct']:+.2f}% · "
                   f"{z['dist_atr']:.1f} ATR{now_txt}<br><small>rejected <b>{z['rejects']}x</b> (last {last}) · "
                   f"held {z['held']}/{z['tests']} · {today_txt}</small>")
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

    def fmt(e, day=False):
        txt = f"{_e(e['label'])}{' ' + format(e['date'], '%a %b %d') if day else ''} {e['time']}".rstrip()
        return txt if e.get("verified", True) else f"<span class='muted'>{txt} (unverified)</span>"
    out = []
    if today:
        out.append("<b class='earn'>MACRO TODAY</b>: " + " · ".join(fmt(e) for e in today))
    else:
        out.append("<small>Macro today: no major US releases</small>")
    if later:   # every major release in the next days, not only the next one (user: it seemed stuck on one)
        out.append("<small>Coming up: " + " · ".join(fmt(e, True) for e in later[:6]) + "</small>")
    else:
        out.append("<small>No major US releases in the next 7 days</small>")
    out.append("<small class='muted'>" + ("checked: FRED + 2nd calendar; FOMC: Fed schedule" if macro.get("checked")
               else "2nd calendar unreachable: FRED dates unverified; FOMC: Fed schedule") + "</small>")
    return "<br>".join(out)


def lock_status(st: dict, row: dict, now: datetime) -> str:
    """HTML: locked triggers with their Parabolic Climax, a setup forming, or what is missing."""
    spot, out = row["live_spot"], []
    rv = reversal_now(st, row, now)
    if rv:
        out.append(reversal_html(rv))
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
    return _no_setup(row)


def _no_setup(row: dict) -> str:
    if not row.get("dmx") or row.get("vwap") is None or row.get("live_spot") is None:
        return "No setup"
    spot = row["live_spot"]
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


def _short_why(why: str) -> str:
    """'needs DMX ±60 (now +33), ADX 30 (now 26.7)' -> 'DMX +33/60 · ADX 26.7/30' (user's request: shorter)."""
    out = []
    for part in why.removeprefix("needs ").split(", "):
        m = re.fullmatch(r"(DMX|ADX) ±?([\d.]+) \(now ([+\-\d.]+)\)", part)
        out.append(f"{m[1]} {m[3]}/{m[2]}" if m else part)
    return " · ".join(out)


def regime_html(st: dict) -> str:
    """One compact 3-Regime line under the Algorithmic Action (user's 3-Regime engine, regime_engine.py)."""
    r = st.get("regime3")
    lk = st.get("r3lock")
    if lk:  # user's rule: the take-profit locked when the direction triggered, kept until reached
        icon = "🟢" if lk["side"] == "call" else "🔴"
        trig = f"{'&gt;' if lk['side'] == 'call' else '&lt;'} {_money(lk['trigger'])}"
        if lk["status"] == "ACTIVE":
            body = (f"{icon} <b>{lk['side'].upper()} locked {lk['at']:%H:%M}</b> {trig} · TP locked "
                    f"<b>{_money(lk['tp'])}</b>")
        elif lk["status"] == "REACHED":
            body = (f"🎯 {lk['side'].upper()} TP <b>{_money(lk['tp'])}</b> reached {lk['reached_at']:%H:%M} · "
                    f"2-min extension to {lk['reached_at'] + timedelta(seconds=120):%H:%M:%S}")
        else:
            body = (f"✅ {lk['side'].upper()} TP {_money(lk['tp'])} reached {lk['reached_at']:%H:%M} · "
                    f"after 2 min {_money(lk['done_spot'])}")
        if lk["status"] != "DONE":
            return f"<div class='r3'><small>3-Regime:</small> {body}</div>"
        last = f"<br><small>{body}</small>"
    else:
        last = ""
    if not r:
        return f"<div class='r3'><small>3-Regime:</small>{last}</div>" if last else ""
    state = r["state"]
    if state.startswith("ACTIVE") or state.endswith("Watch"):
        call = "CALL" in state or state.startswith("Call")
        icon = ("🟢" if call else "🔴") if state.startswith("ACTIVE") else "🟡"
        trig = f"{'&gt;' if call else '&lt;'} {_money(r['call_trigger'] if call else r['put_trigger'])}"
        body = (f"{icon} <b>{_e(state.title().replace('Active', 'ACTIVE'))}</b> {trig} · TP "
                f"<b>{_money(r['call_tp'] if call else r['put_tp'])}</b>")
    else:
        body = "⏳ Wait" + (f" <small>({_e(_short_why(r['why']))})</small>" if r.get("why") else "")
    return f"<div class='r3'><small>3-Regime:</small> {body}{last}</div>"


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
    # VALID OR NOTHING (user's rule): ended locks are not shown. A reversal is stated only while it is fresh
    # (until the next candle closes, REVERSAL_SHOW_S); after that it is plain Wait.
    tracked = st.get("tracked") or []
    last = tracked[-1] if tracked else None
    if (last and last["status"] == "INVALIDATED" and last.get("status_at")
            and (now - last["status_at"]).total_seconds() < REVERSAL_SHOW_S):
        frm = last["side"].capitalize()
        to = "Put" if frm == "Call" else "Call"
        return (f"🔄 <b>Reversal Detected ({frm} → {to})</b> {last['status_at']:%H:%M}<br>⏸️ <b>Wait</b>: "
                f"{to.lower()} direction not validated yet", "exit", True)
    lean = "Call" if spot >= row["vwap"] else "Put"
    if row.get("premarket"):
        return (f"⏸️ <b>Wait</b> · pre-market leaning {lean}", "wait", False)
    if row.get("provisional"):   # 9:30-9:35: first candle still forming (display only, nothing locks or trades)
        seen = {"BUY_CALL": "Buy Call", "BUY_PUT": "Buy Put", "REVERSAL_CALL": "Reversal → Call",
                "REVERSAL_PUT": "Reversal → Put", "EXIT_FAST": "Exit Fast"}.get(row.get("prov_signal"))
        return (f"⏸️ <b>Wait</b> · leaning {lean} ({'above' if lean == 'Call' else 'below'} VWAP)<br>"
                f"<small class='muted'>first candle forming{' (from quotes)' if st.get('prov_src') == 'quotes' else ''}"
                f"{' · engine reads ' + seen if seen else ''} · "
                f"triggers lock from 9:35</small>", "wait", False)
    # user's request: short; the projected triggers are already in the Trigger column (climax in section 2)
    return f"⏸️ <b>Wait</b> · leaning {lean} ({'above' if lean == 'Call' else 'below'} VWAP)", "wait", False


REVERSAL_SHOW_S = 300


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


# TIME TO EXECUTE (user, Dec 29 2026; replaces the engine's fixed Execute / Abandon text; DISPLAY ONLY, trading
# decides on its own): for each activated trigger (valid Take Action lock, or 3-Regime ACTIVE on its locked side) the
# time it activated, the execution window (one 5-min candle from the last confirmation, extended at every candle close
# that finds the setup still intact), whether buys are paused now, and the holding period from the last confirmation
# with time left. Gone as soon as the trigger's factors melt (lock ended / 3-Regime no longer ACTIVE on that side).
EXEC_WINDOW_S = 300


def _left(until: datetime, now: datetime) -> str:
    s = int((until - now).total_seconds())
    return f"{s // 60}:{s % 60:02d} left" if s > 0 else "re-checking at the candle close"


def _exec_items(st: dict, now: datetime) -> list[tuple]:
    items = []
    for t in _live_locks(st):
        conf = t["at"]
        if t.get("valid_at"):   # last completed candle that re-checked the setup (candle start + 5 min = its close)
            conf = max(conf, t["valid_at"] + timedelta(seconds=EXEC_WINDOW_S))
        items.append(("Take Action", t["side"], t["at"], conf, t["status"] == "CROSSED", False))
    lk, r = st.get("r3lock"), st.get("regime3") or {}
    if lk and lk["status"] == "ACTIVE" and str(r.get("state", "")).startswith(f"ACTIVE {lk['side'].upper()}"):
        items.append(("3-Regime", lk["side"], lk["at"], now, False, True))   # re-read every poll: intact now
    return items


def exec_hold_html(st: dict, now: datetime) -> str:
    """Hold of an activated trigger, counted from its last confirmation (user, Dec 30 2026: moved from Time to
    Execute to under the Management Action, short: "Hold: opt 5m → 14:30 (2:35 left) · stk 6m → 14:31 (3:35 left)")."""
    import take_action_session as tas   # lazy: the session module imports this one
    out = []
    for name, side, at, conf, crossed, r3 in _exec_items(st, now):
        opt = tas.r3_max_hold(conf) if r3 else tas.max_hold_seconds(conf)
        h = tas.stock_hold(conf)
        hold = ([f"opt {opt // 60}m → {conf + timedelta(seconds=opt):%H:%M} ({_left(conf + timedelta(seconds=opt), now)})"]
                if opt else ["opt TP+2m"])
        if h["close_at"]:
            hold.append(f"stk to {h['close_at']:%H:%M}")
        else:
            end = conf + timedelta(seconds=h["max_hold"])
            hold.append(f"stk {h['max_hold'] // 60}m → {end:%H:%M} ({_left(end, now)})")
        out.append(f"<div class='mhold'>Hold: {' · '.join(hold)}</div>")
    return "".join(out)


def execution_html(st: dict, now: datetime) -> str:
    import take_action_session as tas   # lazy: the session module imports this one
    items = _exec_items(st, now)
    if not items:
        return "<span class='muted'>no active trigger</span>"
    out = []
    for name, side, at, conf, crossed, r3 in items:
        icon = "🟢" if side == "call" else "🔴"
        until = conf + timedelta(seconds=EXEC_WINDOW_S)
        lines = [f"{icon} <b>{_e(name)} {side.upper()}</b> activated <b>{at:%H:%M}</b>"
                 + (" · trigger crossed" if crossed else "")]
        lines.append(f"Execute until <b>{until:%H:%M}</b> ({_left(until, now)})"
                     + (f"<br><small>extended {conf:%H:%M}: setup still intact</small>" if conf > at else ""))
        paused = [k for k, stock in (("opt", False), ("stk", True)) if tas.window_block(now, stock)]
        if paused:
            lines.append(f"<small>{' · '.join(paused)} buys paused</small>")
        out.append("<div class='exi'>" + "<br>".join(lines) + "</div>")
    return "".join(out)


# PROJECTED RANGE COLUMN (user, Dec 30 2026: at 3:30 PM the column did not go back to the 24-hour band; always show the
# 24-hour band, and 11:00-3:30 the remaining-session high / low right above it, sensitive to volume, momentum, dealer
# flow and IV, stalling at major walls unless tailwinds are strong enough to break through). DISPLAY ONLY: the engine's
# own range_high / range_low (Take Action triggers / climax) are unchanged. Not backtested.
TAILWIND_EXPAND = 0.15   # each tailwind widens the statistical half-range by 15%
TAILWINDS_TO_BREAK = 3   # tailwinds needed to break the first wall (then capped at the next one)


def band_24h(row: dict) -> tuple[float, float, float] | None:
    """The engine's 24-hour band (time scale 1.00) around spot NOW, whatever anchor the row was built with."""
    spot, atr5 = row.get("live_spot"), row.get("atr_5")
    if not spot or not atr5:
        return None
    half = round(eng.ATR_MULTIPLIERS.get(str(row.get("ticker", "")).upper(), 0.85) * atr5, 2)
    return round(spot + half, 2), round(spot - half, 2), half


def tailwinds(st: dict, row: dict, now: datetime, side: int) -> list[str]:
    """Forces pushing price toward one side (+1 up, -1 down) now."""
    tw, d = [], row.get("dmx") or {}
    if d.get("dmx_score", 0) * side >= 50 and d.get("adx_expanding"):
        tw.append(f"DMX {d['dmx_score']:+d} · ADX expanding")
    pace = row.get("vol_pace_30m")
    if pace is not None and pace >= 1.2:
        tw.append(f"volume {pace:.1f}x")
    try:
        h = oflow.dealer_hedge(st, now)
    except Exception:
        h = None
    if h and h["dir"] == ("BUY" if side > 0 else "SELL"):
        tw.append(f"dealers {'buying' if side > 0 else 'selling'}")
    zg, spot = (row.get("gamma") or {}).get("zero_gamma_level"), row.get("live_spot")
    if zg and spot and spot < zg * (1 - CHOP_PCT / 100):
        tw.append("short γ")
    return tw


def _headwinds(st: dict, row: dict, now: datetime, side: int) -> list[tuple[float, str]]:
    spot, out = row["live_spot"], []
    try:
        if st.get("hist_h"):
            w = walls.view(st["hist_h"], st.get("bars") or [], now.date(), spot)
            z = w["supply" if side > 0 else "demand"]
            if z:
                out.append((z["price"], "supply" if side > 0 else "demand"))
    except Exception:
        pass
    try:
        fw = ((oflow.summary(st, now) or {}).get("walls") or {}).get("call" if side > 0 else "put")
        if fw:
            out.append((fw, "call wall" if side > 0 else "put wall"))
    except Exception:
        pass
    return sorted([x for x in out if (x[0] - spot) * side > 0], key=lambda x: abs(x[0] - spot))


def remaining_bound(st: dict, row: dict, now: datetime, side: int) -> dict:
    """Statistical remaining half (engine: volume pace, momentum, DMX / ADX, ticker phase, IV, catalyst) widened by the
    tailwinds now, stopped at the first wall unless TAILWINDS_TO_BREAK tailwinds push through (then the next wall)."""
    spot = row["live_spot"]
    stat = row["up_half"] if side > 0 else row["dn_half"]
    tw = tailwinds(st, row, now, side)
    zg = (row.get("gamma") or {}).get("zero_gamma_level")
    damp = bool(zg and spot > zg * (1 + CHOP_PCT / 100))   # long gamma: dealers lean against moves
    n = max(0, len(tw) - (1 if damp else 0))
    half = stat * (1 + TAILWIND_EXPAND * n)
    walls_ = _headwinds(st, row, now, side)
    note, limit = "", None
    if walls_:
        if n >= TAILWINDS_TO_BREAK:
            limit = walls_[1] if len(walls_) > 1 else None
            note = f"breaks {walls_[0][1]} {_money(walls_[0][0])}"
        else:
            limit = walls_[0]
    if limit and abs(limit[0] - spot) < half:
        half = abs(limit[0] - spot)
        note = (note + " · " if note else "") + f"stalls at {limit[1]} {_money(limit[0])}"
    return {"price": round(spot + side * half, 2), "tw": tw, "n": n, "damp": damp, "note": note}


def range_cell(st: dict, row: dict, now: datetime) -> str:
    out = []
    a = anchor_now(now)
    if a["regime"] == "Same-Day Remaining Range" and row.get("up_half") is not None \
            and (row.get("anchor") or {}).get("regime") == "Same-Day Remaining Range":
        up, dn = remaining_bound(st, row, now, 1), remaining_bound(st, row, now, -1)
        # no reason lines under it (user, Dec 31 2026: "Completely remove this text ... It is unnecessary")
        iv = f" · IV {row['iv_atm'] * 100:.0f}%" if row.get("iv_atm") else ""
        out.append(f"<div class='rem'><b>{_money(up['price'])} / {_money(dn['price'])}</b> <small>remaining to "
                   f"{_e(a['window_label'].split('→')[-1].strip())}{iv}</small></div>")
    b = band_24h(row)
    if b:
        out.append(f"<div class='b24'>{_money(b[0])} / {_money(b[1])} <small>24-hour band ±{b[2]:.2f}</small></div>")
    return "".join(out) or f"{_money(row['range_high'])} / {_money(row['range_low'])}"


def _section1(tickers, states, pre, now, hold_text, holds=None) -> str:
    head = ("Ticker", "Prior Close (last 5 days, newest first)", "Live Spot", "Session High–Low", "Session Projected High / Low (Regime)",
            "DMX State &amp; Score / ADX Status &amp; Vol", "Supply / Demand Walls (rejected 2+), Gamma Squeeze / Chop &amp; Directional Skew (since open)",
            "Macro / Corporate Driver",   # Algorithmic Action column hidden (user, Dec 29 2026)
            "Setup / Lock &amp; Parabolic Climax (tracking)", "Management Action (what to do now · your open position)",
            "Time to Execute (activated · window · hold)")
    out = ["<table><tr>" + "".join(f"<th>{h}</th>" for h in head) + "</tr>"]
    for sym in tickers:
        st = states.get(sym) or {}
        row = st.get("row")
        if not row:
            p = pre.get(sym, {})
            spot, pc = p.get("spot"), p.get("prior_close")
            out.append(f"<tr>{ticker_cell(sym, st)}<td>{_money(pc)}{trailing_html(st)}{sma_html(st, spot, now)}</td><td class='spotc'><span class='nw'>{_money(spot)} ({_chg(spot, pc)})</span>"
                       f"{spot_extras(st, None, spot, now)}</td>"
                       f"<td colspan='4'><span class='muted'>{_e(p.get('note', 'waiting for session bars (engine starts after the 9:30 open)'))}</span>"
                       f"{last_pin_html(st, spot, now)}</td>"
                       f"<td class='news'>{driver_cell(st, now)}</td><td colspan='3'></td></tr>")
            continue
        d, g, a = row["dmx"], row["gamma"], row["anchor"]
        status = _status(st, now)
        view, cls, _ = action_view(st, row, now)
        action = view + (f"<br><b>{_e(status)}</b>" if status else "")
        out.append(
            f"<tr class='{cls}'>{ticker_cell(sym, st)}"
            f"<td>{_money(row['prior_close'])}{trailing_html(st)}{sma_html(st, row['live_spot'], now)}</td>"
            f"<td class='spotc'><span class='nw'>{_money(row['live_spot'])} ({_chg(row['live_spot'], row['prior_close'])})</span>"
            f"{spot_extras(st, row, row['live_spot'], now)}</td>"
            f"<td class='shl'>{'<small>pre-market</small><br>' if row.get('premarket') else ''}"
            f"<span class='nw'>{_money(row['session_high'])} –</span><br><span class='nw'>{_money(row['session_low'])}</span>"
            f"{pin_html(st, row['live_spot'], now)}{last_pin_html(st, row['live_spot'], now)}</td>"
            f"<td class='rng'>{range_cell(st, row, now)}</td>"
            f"<td>{d['dmx_score']:+d} {_e(d['dmx_tier'])}<br><small>ADX {_e(d['adx_status'])} · "
            f"Vol {_e(d['vol_level'])} / {_e(d['vol_trend'])}</small>{pcr_html(st)}</td>"
            f"<td class='zones'>{walls_html(st, row, now)}{gamma_map_html(st, row, now)}{hedge_html(st, row, now)}<div class='skewc'>{skew_html(st)}</div></td><td class='news'>{driver_cell(st, now)}</td>"
            f"<td>{lock_status(st, row, now)}</td>"
            f"<td class='mgmt'>{management_html(st, row, holds)}</td>"
            f"<td class='exe'>{execution_html(st, now)}</td></tr>")
    out.append("</table>")
    return "\n".join(out)


def _section2(tickers, states, now, hold_text, holds=None) -> str:
    head = ("Ticker", "Spot", "Session VWAP (accumulated from 9:30, live)", "VWAP Variance vs Spot", "ADX Spot &amp; Directional Status",
            "Setup / Lock Status", "Call Execution Trigger &amp; Climax Exit", "Put Execution Trigger &amp; Climax Exit",
            "Bottom Floor (projected low)", "Ceiling (projected high)", "Target Execution Window")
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
            f"<td>{_trig(row, st, 'call')}<br><small>{_climax(row, st, 'call')}</small>{_hold_only(st, row, 'call', holds)}</td>"
            f"<td>{_trig(row, st, 'put')}<br><small>{_climax(row, st, 'put')}</small>{_hold_only(st, row, 'put', holds)}</td>"
            f"<td>{_money(row['range_low'])}</td><td>{_money(row['range_high'])}</td>"
            f"<td>{_e(a['execute_window'])}</td></tr>")
    out.append("</table>")
    return "\n".join(out)


def _lk(t: dict) -> str:
    """When / how a lock was made: '09:40 candle' (5-min close) or '09:41 1-min momentum'."""
    v = t.get("valid_at")
    return f"{t['candle']:%H:%M} {t.get('how') or 'candle'}" + (f", still valid {v:%H:%M}" if v else "")


STATUS_TXT = {"ACTIVE": "Locked, waiting for the trigger", "CROSSED": "Trigger crossed",
              "CLIMAX": "Parabolic Climax reached", "INVALIDATED": "Invalidated (reversal)",
              "CLEARED": "Cleared", "KILLED": "Killed: DMX and ADX shrinking",
              "EXPIRED": "Ended: setup no longer valid"}


def _tracking(tickers, states) -> str:
    """Only locks that are valid now (user's rule: valid or nothing; ended locks are not listed)."""
    rows = []
    for sym in tickers:
        st = states.get(sym) or {}
        spot = (st.get("row") or {}).get("live_spot")
        for t in st.get("tracked", []):
            if t["status"] not in ("ACTIVE", "CROSSED"):
                continue
            side, up = t["side"], t["side"] == "call"
            when = f" {t['status_at']:%H:%M}" if t.get("status_at") and t["status"] != "ACTIVE" else ""
            best = round((t["best"] - t["spot"]) * (1 if up else -1), 2) + 0.0
            rows.append(
                f"<tr class='{side}'><td><b>{_e(sym)}</b></td><td>{side.upper()}</td><td>{_lk(t)}</td>"
                f"<td>{_money(t['spot'])}</td><td>{'&gt;' if up else '&lt;'} {_money(t['price'])}</td>"
                f"<td><b>{_money(t['climax'])}</b></td><td><b>{_e(STATUS_TXT.get(t['status'], t['status']))}{when}</b></td>"
                f"<td>{best:+.2f}</td><td>{_e(_need(spot, t['climax'], side))}</td></tr>")
    if not rows:
        return "<p class='muted'>No valid trigger lock right now.</p>"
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
/* header dots (Management Action), ticker cell (setup / lock), flash alerts - user's requests */
.hdr{position:fixed;top:0;left:0;right:0;z-index:50;background:#f6f7f9;padding:4px 16px 2px;border-bottom:1px solid #c5cbd6;box-shadow:0 2px 6px rgba(0,0,0,.08)}
.dots{display:flex;flex-wrap:wrap;gap:8px;margin:6px 0 2px}
.dot{width:58px;height:58px;border-radius:50%;display:flex;flex-direction:column;align-items:center;justify-content:center;font-size:11px;line-height:1.2;
  font-weight:700;color:#fff;text-decoration:none;box-shadow:0 1px 3px rgba(0,0,0,.25)}
.m-buy_call{background:#138a36}.m-buy_put{background:#c62828}.m-ready_call{background:#7cc98f;color:#0d3d1b}
.m-ready_put{background:#ef9a9a;color:#5c1010}.m-watch{background:#f2c200;color:#3d3000}.m-tp{background:#7b3fb5}
.m-wait{background:#9aa3b2}
.m-rev_pc{background:#00a3a3}.m-rev_cp{background:#e07b00}
.rev{margin:2px 0}.rev-rev_pc b{color:#008080}.rev-rev_cp b{color:#c06000}
.dchg{font-size:10px;font-weight:700}
.trks{margin-left:auto;display:flex;gap:8px}
.dot.trk{width:66px;height:66px;background:#24324d;flex-direction:column;line-height:1.15;font-size:10.5px;text-align:center}
.trk .green{color:#7ee2a0}.trk .red{color:#ff9a9a}.trk .gray{color:#c9d0dc}.trk small{color:#c9d0dc;font-size:9px}
.trk-note{font-style:italic}
.legend{font-size:11px;color:#5b6475;margin-bottom:6px}.lg{margin-right:10px;white-space:nowrap}
.lg i{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:3px;vertical-align:-1px}
td.tk-call-locked{background:#138a36 !important;color:#fff}td.tk-put-locked{background:#c62828 !important;color:#fff}
td.tk-call-forming{background:#c9efd4 !important}td.tk-put-forming{background:#f9d0d0 !important}
#flash{position:fixed;top:12px;left:50%;transform:translateX(-50%);z-index:100;display:flex;flex-direction:column;gap:6px}
.fl{padding:12px 22px;border-radius:8px;font-size:17px;font-weight:700;color:#fff;box-shadow:0 4px 14px rgba(0,0,0,.35);
  animation:flb 1s ease-in-out infinite alternate;min-width:420px;text-align:center}
.fl-call-locked{background:#138a36}.fl-put-locked{background:#c62828}
.fl-call-forming{background:#e0a100;color:#1d1600}.fl-put-forming{background:#e0a100;color:#1d1600}
@keyframes flb{from{opacity:1}to{opacity:.72}}

body{font-family:Segoe UI,Arial,sans-serif;margin:16px;padding-top:110px;color:#1d2330;background:#f6f7f9}
h1{font-size:20px;margin:0 0 4px} h2{font-size:16px;margin:22px 0 6px}
.meta{color:#5b6475;font-size:13px;margin-bottom:8px}
table{border-collapse:collapse;width:100%;background:#fff;font-size:12.5px}
th,td{border:1px solid #d9dde5;padding:5px 7px;vertical-align:top;text-align:left}
th{background:#eef1f6;font-weight:600;position:sticky;top:var(--hdr,0px);z-index:2;box-shadow:inset 0 -1px #c5cbd6}
/* frozen header (user's request): each table's header sticks while that table is on screen,
   then the next table's header takes over */
small{color:#5b6475} .muted{color:#8a93a3}
.rem{border-bottom:1px dashed #9aa3b2;padding-bottom:3px;margin-bottom:3px}.b24{font-size:9.5pt}
.mhold{font-size:8.5pt;margin-top:2px}
.pgb{display:inline-block;margin:0 0 4px 0;padding:3px 10px;border-radius:4px;font-size:10.5pt;color:#fff}
.pgb span{font-size:8.5pt;opacity:.9;margin-left:6px}.pgb-live{background:#c62828}.pgb-paper{background:#b26a00}
.pgb-report{background:#1f6f3f}
.hedge{margin-top:3pt;padding-top:3pt;border-top:1px dotted #c5cbd6}
.exi+.exi{margin-top:6px;padding-top:6px;border-top:1px dashed #c8ced8}
.err{margin:6px 0;padding:6px 10px;border:2px solid #d33;background:#fff3f3;color:#a00;font-weight:600}
tr.call td:first-child,li.call{border-left:4px solid #1f9d55} tr.put td:first-child,li.put{border-left:4px solid #d64545}
tr.exit td:first-child,li.exit{border-left:4px solid #e08a00}
li{background:#fff;margin:4px 0;padding:6px 8px;list-style:none} ul{padding:0}
.callt{color:#1f9d55}.putt{color:#d64545}
.news{min-width:220px;font-size:12px}.news a{color:#1d4f91;text-decoration:none}.earn{color:#b35c00}
.note{font-size:12px;color:#5b6475;margin-top:18px}
.zones{min-width:260px}
.th{color:#1a5d2b}
.sx{font-size:8pt;margin-top:2pt;white-space:nowrap}
.spotbox{display:inline-block}
.volx{margin-top:8pt;font-weight:700;font-size:10.5pt;line-height:1.25;width:0;min-width:100%;box-sizing:border-box;border:1px solid #ccc;padding:1.5pt 4.5pt;background:#fff;white-space:normal;overflow-wrap:anywhere}
.pin{margin-top:4pt;font-size:10pt;white-space:nowrap}
.fspot{font-weight:bold;white-space:nowrap}
/* Session High-Low column ~half as wide (user's request): shrink to its content, pin / max pain lines wrap */
td.shl{width:1%;min-width:0;padding:5px 4px;font-size:9.5pt}.shl .nw{white-space:nowrap}.shl .pin{white-space:normal;font-size:9pt}
td.spotc{width:1%}.spotc .nw{white-space:nowrap}.spotc .sx{white-space:normal}.spotc .spotbox{display:block}
.spotc .gamt td{white-space:normal}.spotc .gamt td b,.spotc .gamt td:first-child{white-space:nowrap}
.trail{border-collapse:collapse;margin-top:4pt;width:auto}
.trail td{border:1px solid #ccc !important;padding:1pt 4pt;font-size:9.5pt;line-height:1.2;white-space:nowrap;text-align:left}
.trail .green{color:#138a36;font-weight:700}.trail .red{color:#c62828;font-weight:700}.trail .gray{color:#7d8590}
.volx .green{color:#138a36}.volx .red{color:#c62828}.volx .gray{color:#7d8590}
.smat{border-collapse:collapse;margin-top:4pt;width:auto}
.smat td{border:1px solid #ccc !important;padding:1pt 4pt;font-size:9.5pt;line-height:1.2;white-space:nowrap;vertical-align:top;text-align:left}
.smat small{font-size:8pt}
.gamt{border-collapse:collapse;margin-top:4pt;width:100%}
.gamt td{border:1px solid #ccc !important;padding:1pt 4pt;font-size:9.5pt;line-height:1.2;white-space:nowrap;text-align:left}
.gamt td.gto div{white-space:normal;font-size:8.5pt;width:0;min-width:100%}
.gst .callt{color:#138a36}.gst .putt{color:#c62828}.gst .flipt{color:#b26a00}
.gamt .callt{color:#138a36;font-weight:700}.gamt .putt{color:#c62828;font-weight:700}
.r3{margin-top:2pt;padding-top:2pt;border-top:1px dashed #c5cbd6}
.skewc{margin-top:2pt;padding-top:2pt;border-top:1px dashed #c5cbd6}
.mgmt{min-width:150px}
.mpos{margin-top:3pt;padding:2pt 4pt;background:#fff7e0;border-left:3px solid #e0a800;font-size:8.5pt}
.gmap{margin-top:2pt;padding-top:2pt;border-top:1px dotted #c5cbd6;font-size:8.5pt}
.vdot{font-size:12pt;line-height:1}.vdot.green,.skew.green{color:#138a36}.vdot.red,.skew.red{color:#c62828}.vdot.gray,.skew.gray{color:#7d8590}
.pcr{margin-top:2pt;padding-top:2pt;border-top:1px dashed #c5cbd6}

/* THEMES (user's request, Dec 21 2026: too bright on the extended monitor): Light (default) / Dim / Dark, picked with
   the buttons in the header bar and remembered by the browser (localStorage ta_theme) */
.thm{float:right;font-size:11px;color:#5b6475}.thm button{font-size:11px;margin-left:3px;padding:1px 7px;border:1px solid #9aa3b2;
  border-radius:9px;background:transparent;color:inherit;cursor:pointer}.thm button.on{background:#24324d;color:#fff;border-color:#24324d}
html.t-dim body,html.t-dim .hdr{background:#bfc5ce}
html.t-dim table,html.t-dim li,html.t-dim .volx{background:#d9dde3}
html.t-dim th{background:#c8ced7}
html.t-dim th,html.t-dim td{border-color:#a9b0bb}
html.t-dark body,html.t-dark .hdr{background:#14181e;color:#e3e8ef}
html.t-dark .hdr{border-bottom-color:#323a46}
html.t-dark table,html.t-dark li,html.t-dark .volx{background:#1c222a;color:#e3e8ef}
html.t-dark th{background:#262e39;color:#f1f4f8;box-shadow:inset 0 -1px #3a4350}
html.t-dark th,html.t-dark td{border-color:#353e4a}
html.t-dark .trail td,html.t-dark .smat td,html.t-dark .volx{border-color:#465061 !important}
html.t-dark small,html.t-dark .meta,html.t-dark .legend,html.t-dark .note,html.t-dark .thm{color:#aab4c3}
html.t-dark .muted{color:#8995a6}
html.t-dark .callt,html.t-dark .th{color:#4fd67f}html.t-dark .putt{color:#ff7070}
html.t-dark .green,html.t-dark .trail .green,html.t-dark .volx .green,html.t-dark .vdot.green,html.t-dark .skew.green{color:#4fd67f}
html.t-dark .red,html.t-dark .trail .red,html.t-dark .volx .red,html.t-dark .vdot.red,html.t-dark .skew.red{color:#ff7070}
html.t-dark .gray,html.t-dark .trail .gray,html.t-dark .volx .gray,html.t-dark .vdot.gray,html.t-dark .skew.gray{color:#9aa5b5}
html.t-dark .news a{color:#86b8ff}html.t-dark .earn{color:#ffb25c}
html.t-dark .mpos{background:#3a3218;color:#f3e7c4}
html.t-dark td.tk-call-forming{background:#1f4d2f !important}html.t-dark td.tk-put-forming{background:#5a2626 !important}
html.t-dark .r3,html.t-dark .skewc,html.t-dark .pcr,html.t-dark .gmap{border-top-color:#465061}
html.t-dark .dot.trk{box-shadow:0 0 0 1px #5b6677}html.t-dark .thm button{border-color:#5b6677}html.t-dark .thm button.on{background:#e3e8ef;color:#14181e}
"""


THEME_SWITCH = ("<div class='thm'>screen: <button data-t='light'>Light</button><button data-t='dim'>Dim</button>"
                "<button data-t='dark'>Dark</button></div>"
                "<script>(function(){var c=document.documentElement.className.replace('t-','')||'light';"
                "document.querySelectorAll('.thm button').forEach(function(b){if(b.dataset.t===c)b.className='on';"
                "b.onclick=function(){try{localStorage.setItem('ta_theme',b.dataset.t)}catch(e){}"
                "document.documentElement.className='t-'+b.dataset.t;document.querySelectorAll('.thm button')"
                ".forEach(function(x){x.className=x===b?'on':''})}})})()</script>")


def _refresh_in(now: datetime, refresh_s) -> int:
    """Browser reload delay. Before the open a 5-min page would keep the browser on the pre-market page for up to
    5 min after 9:30 (user, Dec 22 2026: volume came late): reload 20 s after 9:30 instead."""
    s = int(refresh_s)
    if now.weekday() < 5 and now.time() < dtime(9, 30):
        to_open = (datetime.combine(now.date(), dtime(9, 30, 20), tzinfo=now.tzinfo) - now).total_seconds()
        s = max(15, min(s, int(to_open)))
    return s


def _every(sec) -> str:
    sec = int(sec)
    return f"{sec // 60} min" if sec >= 60 and sec % 60 == 0 else f"{sec} s"


# PAGE NEVER FREEZES (user, Dec 28-29 2026: page stopped updating at 9:34-9:35 two days running): one ticker's bad
# value used to break the whole page, and the old page stayed up. Each part is now built per ticker on failure: the
# tickers that fail are left out with a visible warning, the rest keep updating, and the full error is kept in
# RENDER_ERRORS for the session to write to logs/report_errors.txt.
RENDER_ERRORS: list[str] = []


def _guard(name: str, fn, tickers, *a, empty=""):
    try:
        return fn(tickers, *a)
    except Exception as e:
        tb = traceback.format_exc()
        good, bad = [], []
        for t in tickers:
            try:
                fn([t], *a)
                good.append(t)
            except Exception:
                bad.append(t)
        RENDER_ERRORS.append(f"{name} [{', '.join(bad) or 'all tickers'}]\n{tb}")
        try:
            out = fn(good, *a) if good else empty
        except Exception:
            out = empty
        if isinstance(empty, str):
            out += (f"<div class='err'>⚠ {_e(name)}: {_e(', '.join(bad) or 'this part')} could not be shown "
                    f"({_e(type(e).__name__)}: {_e(str(e)[:160])}). The rest keeps updating; details in "
                    f"logs/report_errors.txt.</div>")
        return out


def error_page(now: datetime, err: str, refresh_s: int = 30) -> str:
    """Written when the page cannot be built at all, so an old page never sits there looking current."""
    return (f"<!DOCTYPE html><html><head><meta charset='utf-8'><meta http-equiv='refresh' content='{int(refresh_s)}'>"
            f"<title>Report error {now:%H:%M}</title></head><body style='font-family:sans-serif;padding:20px'>"
            f"<h2>Report page could not be built at {now:%I:%M:%S %p} ET</h2><p>The report is still running and retries "
            f"every {int(refresh_s)} s. Error:</p><pre style='white-space:pre-wrap'>{_e(err[-3000:])}</pre>"
            f"<p>Full details: logs/report_errors.txt</p></body></html>")


_HALF_DAY_TEXT = (("3:30 PM", "12:30 PM"), ("3:45 PM", "12:45 PM"), ("3:55 PM", "12:55 PM"), ("4:00 PM", "1:00 PM"))


def anchor_now(now: datetime) -> dict:
    """The engine's anchor (Same-Day Remaining Range 11:00-3:30 PM, else the 24-hour window) for this moment. On an
    early-close day (1:00 PM) the engine reads `ex.nominal` time, so the remaining range runs 11:00 AM-12:30 PM, and
    its labels are rewritten to the real times (user, Dec 29 2026)."""
    a = dict(eng.resolve_dynamic_anchor(ex.nominal(now)))
    if now.date() in ex.EARLY_CLOSES:
        for k, v in a.items():
            if isinstance(v, str):
                for full, half in _HALF_DAY_TEXT:
                    v = v.replace(full, half)
                a[k] = v
    return a


def _page_kind(mode: str) -> tuple[str, str]:
    m = (mode or "").lower()
    if "live" in m:
        return "live", "LIVE SESSION PAGE"
    if "paper" in m:
        return "paper", "PAPER SESSION PAGE"
    return "report", "REPORT ONLY"


def page_banner(mode: str, tickers) -> str:
    """Which page this is, in the header bar (user, Dec 30 2026: the live session's page was mistaken for the report)."""
    kind, label = _page_kind(mode)
    sub = {"live": f"real orders · {', '.join(tickers)} · this is NOT the report window",
           "paper": f"no orders · {', '.join(tickers)} · this is NOT the report window",
           "report": "no trading · all tickers · logs/report.html"}[kind]
    return f"<div class='pgb pgb-{kind}'><b>{'🔴 ' if kind == 'live' else ''}{label}</b> <span>{_e(sub)}</span></div>"


def render_html(tickers, states, now: datetime, mode: str = "report only (no trading)", pre: dict | None = None,
                hold_text: str = "", refresh_s: int = REFRESH_S, holds: dict | None = None,
                trackers: list[dict] | None = None) -> str:
    """Full HTML page. states: per-ticker session state (with 'row' from evaluate_ticker_row)."""
    pre = pre or {}
    RENDER_ERRORS.clear()
    _PAGE_NOW["now"] = now
    anchor = anchor_now(now)
    hold_text = hold_text or "options: by entry time 15 min (before 12:00) / 5 min / 2 min (after 15:30)"
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta http-equiv="refresh" content="{_refresh_in(now, refresh_s)}">
<title>{_e(_page_kind(mode)[1])} · Take Action {now:%H:%M} ET</title><style>{CSS}</style>
<script>try{{document.documentElement.className='t-'+(localStorage.getItem('ta_theme')||'light')}}catch(e){{}}</script></head><body>
<script type="application/json" id="alerts">{json.dumps(_guard('alerts', alerts, tickers, states, now, empty=[])).replace("</", "<\\/")}</script>
<div id="flash"></div>
<h1>Automated Take Action Report</h1>
<div class="hdr" id="hdr">{THEME_SWITCH}{page_banner(mode, tickers)}{_guard('header dots', dots_html, tickers, states, trackers, pre)}</div>
<div class="meta">Updated <b>{now:%a %b %d, %Y %I:%M:%S %p} ET</b> · next refresh in {_every(_refresh_in(now, refresh_s))} ·
data: Robinhood live feed · page v12-31e · anchor: {_e(anchor['regime'])} ({_e(anchor['window_label'])}) · mode: {_e(mode)}</div>
<h2>1. Automated Take Action Report Summary</h2>
{_guard('Section 1', _section1, tickers, states, pre, now, hold_text, holds)}
<h2>2. Live 0DTE Multi-Asset Scalp Matrix</h2>
{_guard('Section 2', _section2, tickers, states, now, hold_text, holds)}
<h2>3. Active Trigger Execution &amp; Parabolic Exit Summary</h2>
{_guard('Section 3', _section3, tickers, states, now, hold_text)}
<h2>4. Options Flow: how contracts are shifting</h2>
{_guard('Options flow', _flow, tickers, states, now)}
<p class='note' style='margin-top:4px'>From Robinhood option-chain snapshots every 2 min (nearest expiry, strikes within 8%
of spot). Volume is the day's running total, so the difference between snapshots is what traded in between. Robinhood
does not say whether a trade was a buy or a sell: "net delta traded" is the share-equivalent direction IF the
contracts were bought. vol/OI above 1 = mostly new positions opened today. Walls = strike with the most open interest +
volume above (calls) / below (puts) spot. Setup now = the ticker's reversal / locks / setup forming / 3-Regime state. Information only: never used for signals.</p>
<h2>Valid trigger locks now (trigger lock → Parabolic Climax)</h2>
{_guard('Trigger locks', _tracking, tickers, states)}
<div class="note">[LOCKED] = trigger locked when a 5-minute candle closed with the setup intact (right side of VWAP,
DMX ±50, ADX expanding), or on 1-minute momentum (paper / report: D+ over D- for calls, D- over D+ for puts, held 3
straight minutes with the gap widening faster each minute, puts 1.5x as fast; ADX 25+ and rising; DMX ±35+ and
growing; volume 1.25x+ and expanding). Its Parabolic Climax is stated then and tracked. DMX and ADX both shrinking
for 2 straight minutes kills a lock (back to Wait). Valid or nothing: every completed 5-minute candle re-checks a lock's setup; still intact = kept
("still valid HH:MM"), otherwise it ends and is no longer shown. A candle closing back across VWAP with DMX
past ∓35 (the engine's reversal test) invalidates it. Projected high / low = spot ± the engine's
ATR band for the current anchor. Corporate driver = Robinhood earnings date and latest headlines (refreshed every 15 min); macro = major US
releases from FRED (once a day; usual release times ET). Information only, never used for signals. Imbalance needs a
data feed Robinhood does not provide. Supply / demand walls: the nearest hourly swing high above / swing low below
price that has been tested and rejected 2+ times in the last ~3 months since it was last broken (zone = ±0.25 hourly
ATR; a close beyond it breaks it); today's tests are counted on 5-minute candles. In a 3-month backtest walls held on
the next test about as often as any price level at the same distance, so no odds are shown.
Gamma map (under the walls): call wall / put wall = strike with the most open interest + volume above / below spot
(nearest expiry); above the call wall dealers who sold those calls must buy shares (upward squeeze), below the put wall
they must sell (downward squeeze); chop zone = zero gamma ±0.9% (the engine's Gamma Flip Zone), where price tends to
chop. Information only, never used for signals.
Hold (under a met trigger, for a buy made now): opt = options, stk = stock; "15m" = Climax or 15 min; "TP+2m" = 3-Regime
take-profit then 2 more minutes; "3-6m" = stock held 3 min, then Climax, out at 6 min; stops always apply (options -30%,
stock -5%); profit floors from 09:50 for buys made 09:33-09:59 (and stock 15:30-15:57).
This page is information only; orders are placed only by a paper or live session.</div>
<script>{ALERT_JS}
(function(){{var h=document.getElementById('hdr');function f(){{document.documentElement.style.setProperty('--hdr',h.offsetHeight+'px');document.body.style.paddingTop=h.offsetHeight+'px'}}
f();window.addEventListener('resize',f);
 // keep the scroll position through the automatic refresh (user's request)
 try{{var y=sessionStorage.getItem('ta_scroll');if(y!==null)window.scrollTo(0,+y)}}catch(e){{}}
 window.addEventListener('beforeunload',function(){{try{{sessionStorage.setItem('ta_scroll',window.scrollY)}}catch(e){{}}}})}})();</script>
</body></html>
"""


def write_report(path: str, page: str) -> str:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(page)
    os.replace(tmp, path)
    return path
