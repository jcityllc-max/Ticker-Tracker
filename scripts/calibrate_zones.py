"""Build scripts/zone_stats.json (the breach / reject / reach odds the report shows) from months of
5-minute candles. Offline tool: reads JSON files in the Robinhood historicals format
({"data": {"results": [{"symbol", "bars": [{begins_at, open_price, ...}]}]}}).

    python3 scripts/calibrate_zones.py OUT.json FILE [FILE ...] [--split YYYY-MM-DD]

With --split it also prints how odds learned before the split date held up after it (a check that
the numbers are not just noise).
"""
from __future__ import annotations

import json
import sys
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone

import take_action_engine as eng
import ta_signals as ta
import zones


def _one(args):
    sym, bars = args
    def dmx_of(i):
        part = bars[max(0, i - 99):i + 1]
        return eng.compute_dmx_adx_volume(eng.pd.DataFrame(
            [{k: b[k] for k in ("high", "low", "close", "volume")} for b in part]))["dmx_score"] if len(part) >= 30 else 0
    ev = zones.calibrate(bars, dmx_of)
    for e in ev:
        e["sym"] = sym
    return ev


def main(argv):
    out, files, split = argv[0], [], None
    it = iter(argv[1:])
    for a in it:
        if a == "--split":
            split = next(it)
        else:
            files.append(a)
    jobs = []
    for f in files:
        for r in json.load(open(f))["data"]["results"]:
            jobs.append((r["symbol"], ta.parse_bars(r["bars"])))
    with ProcessPoolExecutor() as pool:
        events = [e for ev in pool.map(_one, jobs) for e in ev]
    stats = zones.tabulate(events)
    days = sorted({e["day"] for e in events})
    stats["meta"] = {"from": days[0], "to": days[-1], "tickers": sorted({s for s, _ in jobs}),
                     "built": datetime.now(timezone.utc).strftime("%Y-%m-%d"), "events": len(events)}
    json.dump(stats, open(out, "w"), indent=1, sort_keys=True)
    t = stats["test"]["*|*|*"]
    print(f"{len(events)} events, {days[0]} .. {days[-1]}; all zone tests: n={t['n']} breach "
          f"{100 * t['breach'] / t['n']:.0f}% reject {100 * t['reject'] / t['n']:.0f}% stall {100 * t['stall'] / t['n']:.0f}%")
    for k in sorted(stats["test"]):
        c = stats["test"][k]
        if c["n"] >= zones.MIN_N and k.count("*") >= 1:
            print(f"  test {k:<32} n={c['n']:>5}  breach {100 * c['breach'] / c['n']:3.0f}%  reject {100 * c['reject'] / c['n']:3.0f}%")
    for k in sorted(stats["reach"]):
        c = stats["reach"][k]
        print(f"  reach {k:<14} n={c['n']:>6}  reached in 30 min {100 * c['hit'] / c['n']:3.0f}%")
    if split:
        tr = zones.tabulate([e for e in events if e["day"] < split])
        te = [e for e in events if e["day"] >= split]
        err, n = 0.0, 0
        for e in te:
            if e["type"] != "test":
                continue
            c, _ = zones._pick(tr["test"], [f"{e['group']}|{e['vol']}|{e['dmx']}", f"{e['group']}|{e['vol']}|*",
                                            f"{e['group']}|*|{e['dmx']}", f"{e['group']}|*|*", "*|*|*"])
            p = c["breach"] / c["n"]
            err += (p - (e["res"] == "breach")) ** 2
            n += 1
        base = tr["test"]["*|*|*"]["breach"] / tr["test"]["*|*|*"]["n"]
        base_err = sum((base - (e["res"] == "breach")) ** 2 for e in te if e["type"] == "test") / max(n, 1)
        print(f"out-of-sample (learned before {split}, checked after): {n} tests, Brier {err / max(n, 1):.4f} "
              f"vs {base_err:.4f} for one flat rate (lower = better)")
        for k in sorted(tr["reach"]):
            if k.endswith("|*"):
                a = tr["reach"][k]
                b = [e for e in te if e["type"] == "reach" and e["bucket"] == k.split("|")[0]]
                if b:
                    print(f"  reach {k:<8} before {100 * a['hit'] / a['n']:3.0f}%  after {100 * sum(e['hit'] for e in b) / len(b):3.0f}%"
                          f"  (n={len(b)})")


if __name__ == "__main__":
    main(sys.argv[1:])
