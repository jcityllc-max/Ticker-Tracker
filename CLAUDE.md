# Ticker-Tracker

Automated 0DTE options scalping on Robinhood. Three ways to get trade signals:

- **Take Action engine (the user's own strategy, primary, paper only so far):**
  `scripts/take_action_engine.py` is the user's Automated Take Action Report (DMX score, ADX,
  volume velocity, zero-gamma / GEX, 24H vs same-day anchor, Buy / Reversal / Exit Fast / Wait
  state machine) on the 13-ticker `WATCHLIST` (ANT added Dec 21 2026, also in `start_live_stock.bat`). `scripts/take_action_session.py` feeds it
  Robinhood data and paper-trades its actions. The engine file is the user's code: keep edits
  minimal and marked (`TRIGGER LOCK`, `RECONSTRUCTED`). Its pasted copy was cut off at the
  final `Wait` branch, which was rebuilt; ask the user for the real ending if it matters.
- **Starter technical rules (paper only):** `scripts/ta_signals.py` pulls nothing itself;
  `run_signal_paper_session` in the executor fetches 5-minute bars from Robinhood and the rules
  there (ADX / VWAP / EMA9-21 / DI / volume, ATR-based TP and stop) decide `BUY_CALL` / `BUY_PUT`.
- **Commands file:** `signals/latest_commands.json` with fixed trigger / TP / stop levels.

For each signal the executor buys the at-the-money contract expiring today (or the nearest
expiration with `--nearest-expiry`), then exits on take-profit, invalidation stop, or max hold time.

**This code places real-money orders.** Treat every change to order logic as high-risk.

## Commands

```bash
pip install -r requirements.txt                          # robin-stocks, pyotp, mcp<2
python3 tests/test_executor.py                           # offline tests (fake Robinhood, no network/credentials)
python3 tests/test_take_action.py                        # offline tests for the Take Action engine + pipeline
python3 scripts/robinhood_executor.py --paper --take-action      # Take Action engine, full watchlist, NO orders
python3 scripts/robinhood_executor.py --paper --take-action --tickers TSLA META
python3 scripts/robinhood_executor.py --paper --take-action --engine regime      # user's 3-Regime engine drives entries, NO orders
python3 scripts/robinhood_executor.py --live --take-action --engine regime --tickers TSLA   # 3-Regime, REAL orders, each approved on the phone
python3 tests/test_live_take_action.py                   # offline tests for live mode + phone approvals (fakes only)
python3 scripts/robinhood_executor.py --setup-phone      # generate private ntfy topics for phone approvals
python3 scripts/robinhood_executor.py --check-live       # login + account + phone round trip, NO orders
python3 scripts/robinhood_executor.py --check-trackers   # login + what Robinhood returns for the VIX / NDX dots, NO orders
python3 scripts/robinhood_executor.py --live --take-action --tickers TSLA   # REAL orders, each approved on the phone
python3 scripts/robinhood_executor.py --paper --take-action --stock --tickers TSLA   # STOCK mode: shares on call signals, NO orders
python3 scripts/robinhood_executor.py --live --take-action --stock --tickers TSLA    # STOCK mode, REAL share orders
python3 scripts/robinhood_executor.py --report           # REPORT page (logs/report.html) every 30 s 9:30-16:00, every 5 min 8:30-9:30 / 16:00-17:00 ET weekdays, NO orders
python3 scripts/robinhood_executor.py --report --tickers TSLA META --report-every 5 --no-browser
python3 scripts/robinhood_executor.py --paper --watch TSLA SPY   # signal-driven paper trading, NO orders
python3 scripts/robinhood_executor.py --paper --watch TSLA --nearest-expiry --max-hold 600 --max-trades 3
python3 scripts/robinhood_executor.py --paper            # paper trading from the commands file, NO orders
python3 scripts/robinhood_executor.py --dry-run          # read-only one-shot snapshot: logs in, quotes, places NO orders
python3 scripts/robinhood_executor.py --dry-run --tickers SPY QQQ --qty 1 --commands signals/latest_commands.json
python3 scripts/robinhood_executor.py --live             # REAL orders
python3 scripts/robinhood_executor.py                    # no flag: runs as an MCP server for an MCP client
```

Run all three test scripts after any change; they must print `46/46 passed`, `185/185 passed` and
`38/38 passed` (update `TOTAL` when adding tests). The Take Action suites simulate whole trading
days and take several minutes; run them in the background. Add a test to the fake-Robinhood harness for any new order path.

## Rules for Claude

- **Never run `--live`, call a tool with `dry_run=False`, or call `emergency_flatten_all`** unless the
  user explicitly asks for that exact action in the current message. The user is testing in paper
  mode first and has not approved live trading. Default to `--paper` / `--dry-run`.
- The user's guardrail: **explicit human confirmation before any live order.** Implemented as a
  phone prompt (ntfy, `scripts/phone_approval.py`): every live entry waits for Approve with a
  one-time code; no answer within `--approval-timeout` = skipped; Reject / timeout re-arms the
  lock and holds the action 5 min (no re-prompting). Approving an entry also approves its
  automatic exit (an exit that waits for a tap could strand a position). Never weaken this.
  ntfy.sh RATE LIMIT (Dec 23 2026: "ANT not entered. HTTP Error 429" - the approval prompt was refused before it reached
  the phone, no order sent): ntfy allows a burst of ~60 requests then ~1 per 5 s, so `phone_approval` checks replies every
  `REPLY_POLL_S` 5 s (was 2 s), STOP at most every `CMD_EVERY_S` 20 s (the session polls every 5 s), and re-sends a
  notification refused with 429 after `RATE_WAITS` 5 / 10 / 20 s (a 429 is not accepted, so no duplicate), then gives up.
- Live Take Action safety: the buy is always placed at the approved limit, never higher;
  entry window re-checked after approval; buying power checked before prompting; limits
  `--max-trades-day` (default 9, all tickers together), `--max-trades-ticker` (default 3 filled entries per
  ticker per day; user, Dec 30 2026: each of TSLA / SOXL / ANT bought and sold up to 3x a day; `LiveBroker.max_per_ticker` / `ticker_entries`, checked in `entry_block(sym)`), `--max-open` (default 1; user, Dec 30 2026: "It cannot hold more than 1 ticker at
  a time. It must sell first": no other ticker is offered for approval while one is held or awaiting approval;
  `open_syms` + pending entry futures; a stuck exit keeps the ticker held) and `--max-daily-loss` (default
  $100, estimated from limit prices); STOP typed into the reply topic or Ctrl+C stops entries and closes positions this
  session opened (including an order that fills after STOP); exits that cannot fill alert the
  phone, stop new entries and keep retrying. Positions not opened by the session are never touched.
- Live trading requires `RH_ACCOUNT_NUMBER` (the user's dedicated account) and refuses to start
  without it; every order, buying-power and position call passes it via `_acct()`. Never route
  orders to the default account.
- Live start requires typing `LIVE` in an interactive terminal, unless the user opted in to
  unattended start (user's choice): `--auto-start` (only with `--live --take-action`) skips the typed
  prompt ONLY when the user's own `.env` has `LIVE_AUTO_START=yes`, and first sends a phone message
  "Live session auto-started" (if it cannot reach the phone, nothing starts). Used by
  `start_live_stock.bat` from Windows Task Scheduler (weekdays 9:25). The user set the tasks to "Run
  whether user is logged on or not" (no window; Dec 17 2026), so the report task cannot open a browser: the user opens
  logs/report.html. Per-trade phone approval is
  unchanged. Claude must never answer the LIVE prompt, set `LIVE_AUTO_START` or the NTFY variables,
  create the scheduled task, or tap/post approvals on the user's behalf.
- The technical-signal engine (`--watch`) is **paper only**: refused without `--paper`. Do not
  wire it into live order placement until the user approves that after reviewing paper results.
- Strategy thresholds are the user's starter choices (all in `SignalConfig`): ADX(14) >= 25,
  close vs session VWAP, EMA 9 vs 21, +DI vs -DI, volume >= 1.5x 20-bar average, TP 1.5x ATR(14),
  stop 1x ATR(14), 5-minute bars. Don't change them without being asked; propose changes instead.
- **Never commit or print credentials.** Login comes from env vars `RH_USERNAME`, `RH_PASSWORD`,
  `RH_TOTP_SECRET` (plus the optional `FRED_API_KEY`), which `main()` loads from the repo-root `.env` (`load_env_file`; shell values
  win; see `.env.example`). `--setup-phone` writes `NTFY_TOPIC` / `NTFY_REPLY_TOPIC` into `.env`. `.env`, `*.pickle` session files, and the generated
  `signals/latest_commands.json` are gitignored. Ask the user to enter secrets through a secure
  form or their own environment, never in chat.
- NETWORK TIMEOUT (user, Dec 28 2026: report stopped at 09:35:01 and never updated): robin_stocks sends requests with
  no timeout, so `ex._add_request_timeout` patches its SESSION at import: every Robinhood request gives up after
  `REQUEST_TIMEOUT_S` 20 s (the loop logs DATA ... failed and retries). Every urlopen already has a timeout.
  Auto-start prints / sends the time the task actually started ("Task started HH:MM:SS ET"; user: 9:25 alert came 9:37).
- PAGE NEVER FREEZES (user, Dec 28-29 2026: report page stopped updating at 9:34-9:35 two days running; cause not
  reproduced offline): `write_report_page` used to swallow any render error and leave the old page up. Now
  `report._guard` builds each page part (header dots, alerts, sections 1-3, flow, locks); on failure it rebuilds it
  ticker by ticker, leaves the failing tickers out with a red `.err` warning naming them + the error, and collects the
  traceback in `report.RENDER_ERRORS`; the session writes them to `logs/report_errors.txt` + console ("REPORT ERROR",
  same error at most every 10 min, `_report_error`). If the page can't be built at all, `report.error_page` (time +
  error, auto refresh) replaces it. save_flow / save_pins / trackers can no longer block the page write.
- Keep `mcp<2`: the code imports `mcp.server.fastmcp.FastMCP`, which mcp 2.x renamed.

## Order-handling invariants (don't regress these)

- Entry: wait for fill (`ENTRY_FILL_TIMEOUT_S`), cancel the unfilled remainder, and only manage
  the quantity that actually filled. Zero filled → `ENTRY_NOT_FILLED`, no exit orders.
- Exit: sell the exact contract by option id; re-price lower each attempt (`EXIT_STEP`, up to
  `EXIT_MAX_ATTEMPTS`, floor $0.01). If anything is still open, status must be
  `EXIT_INCOMPLETE_POSITION_STILL_OPEN` — never report `COMPLETED` with an open position.
- After a cancel, wait for a terminal order state before trusting `processed_quantity`.
- Missing/zero bid or ask → raise before placing any order.
- Batch: trades run in parallel (`max_parallel`); the abandon cutoff is checked before every entry.
- `emergency_flatten_all` cancels all open option orders, then closes **long** positions only;
  shorts are listed, never sold.
- No entries outside 9:30-16:00 ET weekdays (`market_open`). EXCHANGE CALENDAR (user, Dec 24 2026: half sessions were
  not known): `ex.MARKET_HOLIDAYS` / `ex.EARLY_CLOSES` (1:00 PM) for 2026-2027 from NYSE / ICE's calendar (later years
  unknown - extend each year); `market_open` / `trading_day` / `session_close`. On an early-close day the session's
  close-related rules read `ex.nominal(now)` (`_nt`: real 12:00-13:00 counts as 15:00-16:00), so the 15:57 safety /
  stock close fire at 12:57, 0DTE cutoff 12:28, afternoon buy window 12:31-12:56, hold schedules, stock tiers, pins
  (12:30 / 12:45) and the user's engines (`resolve_dynamic_anchor`, `regime_engine.evaluate` get `nominal`) line up with
  the 13:00 close; `ex.ct` moves close-tied constants for display / loop ends (report ends 14:00). Sessions and the report
  do nothing on holidays. The morning (9:30-12:00) is unchanged.
  ANCHOR (user, Dec 29 2026): the Same-Day Remaining Range is valid 11:00-15:30 (label "11:00 AM → 3:30 PM"; the engine's
  label used to say "→ 4:00 PM Close") and 11:00-12:30 on a half day; always get it via `report.anchor_now(now)`
  (engine on `ex.nominal` time, half-day labels rewritten to real times: 12:30 / 12:45 / 12:55 / 1:00 PM).
- Trigger and exit rules live in `_triggered` / `_exit_reason` and are shared by live and paper
  mode. Change them there, never in one mode only.
- Paper mode (`run_paper_session` and `_paper_*`) must never call an `rh.orders` function; the
  tests assert this. It fills entries at the ask and exits at the bid, also reports P&L at the
  live limit prices, force-closes at 15:58, and writes `logs/paper_<date>.jsonl` (gitignored).
- Signals use completed bars only (`completed_bars` drops the bar still forming), enter only on a
  fresh signal (off on the previous bar), one paper position per ticker at a time, max
  `--max-trades` per ticker per day, no new entries after 15:30 ET.
- Indicator math (Wilder ADX/DI/ATR, EMA, VWAP) was checked against an independent pandas
  implementation; keep it pure (no network) so it stays testable.
- Take Action trigger lock (user's rules): the engine's live call trigger is always above spot,
  so it can never be crossed. `update_locks` evaluates each COMPLETED 5-min candle once: if it
  closes with the call setup intact (close > VWAP, DMX >= 50, ADX expanding) the trigger locks at
  that moment's value (passed back as `locked_call_trigger`) and the Parabolic Climax (`call_tp`
  then) is stated and frozen for tracking (puts mirror). Invalidation: a candle closing back across
  VWAP with DMX at/past -35 / +35 and volume not regressing (`REVERSAL_DMX`, the engine's own
  reversal test). `track_locks` follows every lock in `st["tracked"]`: ACTIVE -> CROSSED (trigger
  crossed) -> CLIMAX (lock released; nothing is bought at the climax) / INVALIDATED. Locks also
  clear when they fire. Locks are KEPT through the 11:00 / 15:30 anchor flips. VALID OR NOTHING (user's rule,
  Dec 17 2026; `_still_valid` in `update_locks`): every completed 5-min candle re-checks each live lock's setup
  (candle lock: right side of VWAP, DMX +/-50, ADX expanding; 1-min momentum lock: DMX +/-35) - intact -> kept,
  trigger stays frozen, `valid_at` refreshed ("still valid HH:MM"); not intact -> EXPIRED -> Wait; the other side
  locks on the same candle if its setup is intact (switch). Ended locks are NOT shown anywhere (no "last lock",
  the tracking table lists only valid locks); a reversal is stated only until the next candle (`REVERSAL_SHOW_S`). 1-MINUTE MOMENTUM + KILL (user's rules; report + paper only via
  `broker.momentum`, LiveBroker keeps the 5-min lock until the user approves): once a minute
  `momentum_step` re-reads ADX / D+ / D- / DMX / volume pace on the 5-min candles INCLUDING the one
  forming (`minute_reading`; Robinhood has no 1-min candles; `fetch_intraday(..., forming)`). Lock
  a call when 3 straight readings have D+ > D- with the gap widening faster each minute (latest
  widening >= `MOM_GAP_SPEED` call 1.0 / put 1.5 DI points: puts 1.5x as fast), ADX >= 25 and
  rising, DMX >= +35 and growing, volume pace >= 1.25x and expanding (`momentum_side`; puts mirror).
  KILL (`kill_note`): DMX shrinking against the lock AND ADX shrinking for `KILL_MINUTES` = 2
  straight minutes ends ANY live lock (status KILLED -> Wait); open positions are not touched.
  `catch_up` replays candles only (no minute readings). Backtest (Dec 1-15 2026, 12 tickers,
  1-min candles from the Robinhood connector): momentum triggers were right on direction only ~43%
  after 15 min and crossed their trigger before the kill 11-17% at every DMX level; the user wants
  ~65% confidence, so DMX was NOT loosened below +35. Re-test before loosening any momentum level. The locked climax is for tracking; a trade's
  exit target is still the engine's `call_tp` / `put_tp` at entry. A fired entry action is held
  `ACTION_HOLD_S` = 5 min (no new entries for that ticker). BUY WINDOWS (user's rules, paper and
  live, `window_block` / `window_text`): options buy 09:33-12:00 and 15:31-15:56 only (pause
  12:01-15:30, `OPTION_BUY_WINDOWS`); stock buys 09:33 until the 15:57 closing sale
  (`STOCK_BUY_WINDOWS`); never 10:55-11:00 (anchor block). Re-checked after phone approval.
  0DTE (user's rule): a contract expiring TODAY is never bought from `ZERO_DTE_BUY_END` 15:28
  (`zero_dte_block`, checked on the chosen contract in paper and live and again after approval), so
  the 15:31-15:56 option window only applies to later expiries. Stock is unaffected.
- Take Action exits (user's rule, replaces `HOLDING_PERIODS` and the earlier "exit immediately on
  Exit Fast" guardrail): exits are not instant. Exit at the Parabolic Climax take-profit; or at
  the stop loss (user's rule): the option's bid falls `STOP_LOSS_PCT` = 30% below the entry
  price (`--stop-loss-pct`; stop price rounded to cents; checked every poll, so the sell can land
  a little past 30%); else at a time limit set by the ENTRY time (`HOLD_SCHEDULE`): 09:30-12:00
  -> 15 min, 12:00-15:30 -> 5 min, 15:31-16:00 -> 2 min. Exit Fast is commentary only and never
  closes a trade. Options 0DTE safety close starts at `ABANDON` 15:57 (reason `SAFETY_CLOSE_3:57`)
  so everything is sold by 15:58 (user's rule).
- Take Action order prices (user's rules): buy only at the bid/ask midpoint (paper assumes the
  midpoint fills; live leaves it unfilled and cancels). Strike = listed strike nearest spot + $5
  for calls / spot - $5 for puts, the offset capped at 2% of spot (`target_strike`,
  `STRIKE_OFFSET`, `STRIKE_OFFSET_MAX_PCT`). At the Parabolic Climax, sell at midpoint + 10% of
  the midpoint-to-ask spread (`climax_sell_price`) for `CLIMAX_WAIT_S` = 60 s, then at the
  midpoint, then the normal stepped-down retries so the position always closes
  (`sell_to_close_climax`; paper simulates the resting order in `PaperBroker.work`, reason
  `PARABOLIC_CLIMAX_TP_MID` when it falls back to the midpoint). Stop loss, time limit, 15:55 and
  STOP exits sell from the bid down so they fill fast. Live P&L uses the average sell limit.
- STOCK mode (`--stock`, user's rules, stock ONLY; options keep their own rules): buys
  `--qty` shares at the ask on call signals only (`STOCK_SIGNALS`; put signals are commentary,
  never short). Exits by ENTRY time (`STOCK_HOLD_SCHEDULE`, `stock_exit_reason`): 09:30-10:00
  Parabolic Climax or 30 min; 10:01-10:30 Climax or 15 min; 10:31-15:30 hold 3 min, then Climax,
  out at 6 min; entered after 15:30: no early exit, sold at `STOCK_CLOSE` 15:57 (closing-imbalance
  data is not available from Robinhood). Stop loss (user's rule, stock only): sell when the share
  price falls `STOCK_STOP_LOSS_PCT` = 5% below entry, at any time (`--stock-stop-loss-pct`);
  options keep 30% on the option bid. Sells start at the bid and step down.
  P&L multiplier 1 (options 100). `StockPaperBroker` / `StockLiveBroker`.
  STOCK PROFIT TIERS (user's rule; paper AND live since Dec 17 2026 - user skipped paper -, `pos["tiers"]` set by
  StockPaperBroker / StockLiveBroker; `stock_tier`, `STOCK_TIER_WINDOWS`, checked in `stock_exit_reason` after the
  stop): the take-profit counts as 100%; floors at 10 / 30 / 50 / 75 / 90% of the way from the buy
  price to the take-profit (ratchet, `STOCK_TIERS`; 10% replaced break even because the user wants
  >= 46% winners); share price falling back under the highest floor -> sell at the bid (`TIER_<n>PCT_OF_TP`). Active from 09:50 for shares bought 09:33-09:59 and
  15:30-15:57 for any shares held. Backtest (3-Regime call signals, Sep 21 - Dec 15, share prices): all
  trades avg +0.019% -> +0.072% per trade; bought 09:33-09:59 -0.026% -> +0.321% (49 tier exits, many at
  break even, so winners 46% -> 33%). With 10% as the lowest floor: all trades 57% winners, +0.100%;
  bought 09:33-09:59 75% winners, +0.301% (halves: 80% / 72% winners). Break-even-free 30-90%: 54% / 59%.
- Displayed report (user's request): `scripts/take_action_report.py` renders the user's three
  sections (Take Action summary, 0DTE scalp matrix, active triggers) as HTML with a 5-min
  `meta refresh`; written atomically. Table headers are sticky (each freezes while its table is on screen; user's request). Each ticker shows its setup / lock status (locked trigger +
  stated Parabolic Climax + distance, setup forming, or what is missing) and a "Valid trigger locks now"
  table lists only locks that are valid now. Algorithmic Action column (user's rules,
  `action_view`): engine Buy -> trigger + climax stated at lock; engine Reversal -> stated with NO
  climax until the new direction locks; a live lock -> "trigger locked" + its climax instead of
  Wait; an invalidated lock -> "Reversal Detected (Call -> Put)" + Wait, no climax; Wait only when
  no trigger is locked, and then shows only the lean (side of VWAP) - the projected trigger / climax lines were
  removed as duplicates of the Trigger column (user's request, Dec 17 2026); the 3-Regime Wait reason is shortened
  (`_short_why`: "DMX +33/60 · ADX 26.7/30"). HOLDING PERIOD (user's request): no separate
  column; under each Call / Put trigger (section 1 `trigger_hold`, section 2 `_hold_only`) and ONLY when that
  side's trigger is met (engine Buy for that side, a live lock on that side, or a 3-Regime `r3lock` on that
  side not yet done): its Parabolic Climax and the holding period in force now (`hold_now` in the session:
  options Take Action / 3-Regime / stock; report-only mode shows both), kept SHORT (user's request): "↳ Climax $x · hold
  opt 15m · stk 30m", "↳ 3-Regime 09:39: TP $x · hold opt TP+2m · stk 30m"; stops and profit floors are in the footer. Section 1 has 11 columns: the ALGORITHMIC ACTION column (action_view /
  regime_html) is HIDDEN from section 1 (user, Dec 29 2026; functions kept). TIME TO EXECUTE column (last; user, Dec 29
  2026; replaced the engine's fixed Execute / Abandon text; display only, never affects trading; `execution_html`): per
  activated trigger (valid Take Action lock, or 3-Regime ACTIVE on its `r3lock` side) the activation time, "Execute
  until" = last confirmation + `EXEC_WINDOW_S` 5 min (last confirmation = the latest candle close whose re-check found
  the setup intact, `valid_at` + 5 min; 3-Regime: now, re-read every poll) with time left and "extended HH:MM", and
  a short "opt buys paused" (`window_block`); "no active trigger" once the factors melt. The HOLD line (opt
  `max_hold_seconds` / `r3_max_hold`, stk `stock_hold`, counted from the last confirmation, end time + time left) sits
  under the MANAGEMENT ACTION instead (user, Dec 30 2026: too long; `exec_hold_html`, `.mhold`: "Hold: opt 5m → 14:30
  (2:35 left) · stk 6m → 14:31 (3:35 left)"). MANAGEMENT ACTION column (user's request, Dec 17 2026; replaced the Trigger Spot Price
  column - display only, trading decides on its own; `management_html`, `.mgmt` / `.mpos`): what to do now (3-Regime
  TP reached -> sold-by time; 3-Regime ACTIVE -> BUY side > trigger, TP, hold; Take Action Buy; valid lock -> READY;
  3-Regime Watch; else WAIT) and, under it, the open position (`position_lines`: entry, now / option bid %, TP, stop,
  profit floor, out-by or 2-min hold). The trading session writes its positions every poll to `logs/positions.json`
  (`write_positions`, never raises); the --report window shows them only if written in the last
  `POSITIONS_FRESH_S` = 120 s (`load_positions`); a session page uses its own `st["position"]`. `trigger_hold` is
  no longer used in section 1 (section 2 keeps `_hold_only`).
  PRIOR CLOSE column (user's request, `trailing_html`, `.trail`): under the prior close, the last 5 completed sessions'
  % change (close vs the close before it, from `st["hist_d"]`), newest date first, green / red. Live Spot shows the % AND dollar change vs the prior
  close (`_chg`: "(+0.40% · +$1.50)"; user's request). UNDER THE
  SPOT PRICE (user's request, `spot_extras`): one `.sx` line with the session VWAP (accumulated from the 9:30
  open, live - the user asked for this; section 2's header now says so) and the 10 / 50 / 200-DAY SMAs
  (`scripts/smas.py`, completed daily closes, ~5 years from `fetch_daily_long` `day`/`5year`, loaded once a
  day by `refresh_info` into `st["hist_d"]`) with above/below and the date last breached = last day whose
  high-low range spanned that day's SMA (user's choice: intraday touch-through; today counts via today's
  5-min candles + spot) and the SMA level then; each SMA in its own small cell, stacked top to bottom (`.smat`, 11.5pt - user asked 45% bigger; user's
  request): "SMA 10d $x ▲" with "breached Nov 25 @ $y" under it. Too little history -> "n/a". MOVED Dec 23 2026 (user's request): the SMA table now sits under the PRIOR CLOSE's 5-day table (`sma_html`,
  `.smat` 9.5pt so the column doesn't widen); the spot cell holds the GAMMA LEVELS table instead (`gamma_html`, `.gamt`,
  `options_flow.gamma_levels` on `st['chain']` = the chain the engine last used): Short γ (most negative net GEX strike),
  Long γ (most positive), Zero γ (engine), then "Gravitating to": above zero γ -> long-γ strike (dealers dampen, pull),
  below -> short-γ strike (dealers amplify, slide), within `CHOP_PCT` 0.90% -> flip zone. Information only, not backtested. GAMMA STATUS right under the VWAP line (user's request, Dec 23 2026; `gamma_status_html`, `.gst`): the engine's Long Gamma / Short Gamma / Gamma Flip Zone + zero γ and spot above / below; hidden until the option chain is in (without one the engine falls back to a flip zone at spot). Both read `gamma_source`: the engine's chain, else (report restarted after the close) today's latest saved option-flow snapshot with zero γ from `eng.compute_gamma_from_chain`. Under the SMAs, bold, 8pt down, in its own
  bordered box as wide as the gamma table, text wrapped inside (user, Dec 23 2026: the old 115% box bled into the next column; `.spotbox` inline-block + `.volx` `width:0;min-width:100%`;
  `volume_html`, `scripts/volume_pace.py`), three lines: "Volume since open 2.25M" / "HIGH 1.80x usual by
  10:45" (today's completed 5-min candles vs the average volume from 9:30 to the same time over the last 20 sessions of
  hourly candles, the current hour pro rata; >= 1.2x HIGH, <= 0.8x LOW, else FLAT) - since Dec 22 2026 the candle still forming counts too (`st['forming']`, usual taken up to now), so it shows from ~9:30:30, and a page written before 9:30 tells the browser to reload 20 s after the open (`_refresh_in`) instead of up to 5 min later (user: volume came too late) and "DMX +45 Bullish". Information only. `--report` (`run_report`) is report-only (`ReportBroker`
  blocks every entry; places NO orders), rewrites the page (and its meta refresh) every
  `REPORT_ACTIVE_S` = 30 s during market hours (`--report-active`, min 15; polls every 15 s) and
  every 5 min before/after (user's request), runs 8:30-17:00 ET on weekdays (`REPORT_START`, user's request), every day until Ctrl+C:
  prior close + pre-market price before 9:30, the full engine (locks evaluated every 30 s) in
  session (started late or after the close, `catch_up` first replays today's completed candles
  silently so every column and the day's lock tracking are filled; nothing is entered), and the
  last session values + after-hours price after 16:00. Paper/live sessions write their own page
  `logs/session_report.html` every `table_every_s` and NEVER `logs/report.html` (user, Dec 30 2026: the live session's
  3-ticker page kept replacing the report; `session_report_target`, `SESSION_PAGE`). PAGE BANNER in the header bar
  (`page_banner`, `.pgb`): red "🔴 LIVE SESSION PAGE · real orders · tickers · this is NOT the report window", amber
  PAPER SESSION PAGE, green "REPORT ONLY · no trading"; the browser tab title starts with the same label. A report
  failure must never stop a session. TRADING ENGINE START (user's rule): a paper / live session started before
  `ENGINE_START` 9:25 ET waits (no login, no trading) until 9:25.
  PRE-MARKET ENGINE (user, Dec 31 2026: "Premarket engine should start before 9.30 open"; report window only,
  DISPLAY ONLY): from REPORT_START 8:30 the report reads 5-min candles every `PREMARKET_REFRESH_S` 60 s plus today's
  pre-market candles (`fetch_premarket`, bounds "extended") and option chains every `PREMARKET_CHAIN_S` 10 min (2 min
  from 9:25), and `premarket_row` runs the user's engine on recent regular candles + today's pre-market candles with the
  pre-market VWAP / high / low (`row['premarket']`, `provisional`: shown as Wait, nothing locks, tracks, alerts, logs or
  trades). Management Action shows "🌅 PRE-MARKET read: leaning Call / Put · engine reads …", the Session High–Low
  cell says "pre-market" (final pin kept under it). The opening rows replace it at 9:30. Paper / live untouched.
  TABLES UP AT 9:30 (user, Dec 23 2026: DMX state / Algorithmic Action came only after 9:35): (1) the report fetches
  5-min candles and option chains from `ENGINE_START` 9:25 (warm-up; chains reused at the open until `CHAIN_REFRESH_S`;
  put/call and flow still start in session); (2) 9:30-9:35, before today's first candle closes, `step` calls
  `provisional_row`: the engine reads the candle still forming for DISPLAY ONLY (`row['provisional']`; a Buy / Reversal
  reading is stored in `prov_signal` and shown as Wait + "first candle forming · engine reads … · triggers lock from 9:35").
  No locks, tracking, momentum, 3-Regime lock, range log, ACTION messages or entries from it, in any mode. If Robinhood has not
  returned today's first candle yet (user, Dec 28 2026: rows still came late), the provisional candle is built from the
  live quotes since 9:30 (`st['qcandle']`, token volume 1 so VWAP = typical price; `prov_src` 'quotes', page says
  "(from quotes)"; volume box keeps waiting). The report prints once a day "OPEN first engine rows on the page at
  HH:MM:SS: n/13 tickers (first candle from Robinhood x, from quotes y)" to diagnose any remaining delay.
  Put/Call block (user's format; `update_pcr` / `pcr_html`): under the DMX state, set 2pt apart
  (`.pcr`), one line: `puts/calls = ratio · last check <previous reading> · from open <change>` on
  today's volume of the fetched chain (nearest expiry, strikes within `CHAIN_STRIKE_PCT`, refreshed
  every `CHAIN_REFRESH_S`). Opening value = first reading from `PCR_OPEN` 9:35 (a later start uses
  its first reading; no late-start text). Plus a vol/OI line (`options_flow.voi_reading`): call
  volume / call OI vs put volume / put OI, heavier side at >= `VOI_EDGE` 1.2x; its colour now comes from WHO TRADED
  (IV x volume, below), never from turnover alone. The user asked to purge late-start text, steady / turning arrows and the
  last-15-min change. Kept after the close.
  OPTIONS FLOW (user's request, `scripts/options_flow.py`, report section 4): chain snapshots every
  `CHAIN_REFRESH_S` = 120 s (`update_flow`; rows carry vol, oi, mark, signed delta via `_num` -
  `ex._price` drops negatives - and IV). Differences between snapshots = what traded: put/call
  today / since the 9:35 opening snapshot / last 15 min, premium into calls vs puts, net delta in
  share equivalents (direction IF bought: Robinhood gives no trade side), hottest strikes with
  vol/OI, call / put walls and their move since the open, ATM IV change, and a flow lean that needs
  ratio, premium and delta to agree. Information only, never used for signals. Today's snapshots and put/call readings are saved on every page write to `logs/flow_<report|session>_<date>.pkl` (`save_flow`) and restored when the report or a session restarts (`load_flow`; user: a restart after an update blanked the walls / skew columns, and Robinhood has no option-chain history); tests point `FLOW_DIR` at a temp dir (take_action_fakes). The after-close snapshot uses `fetch_chain_greeks(..., need_gamma=False)`: contracts whose gamma Robinhood blanked after hours are kept (gamma 0) for flow / put-call; the engine's in-session fetch still drops them. The ticker cell shows the spot price and change vs the prior close under the symbol (`_flow_spot`, `.fspot`; user's request).
  DEALER HEDGE FLOW (user, Dec 30 2026: know when dealers sell calls -> must buy shares, sell puts -> must sell shares;
  `options_flow.dealer_hedge` / `hedge_dir`, `report.hedge_html`, `.hedge`, under the gamma map in the walls column):
  ESTIMATE - Robinhood gives no trade side, new volume assumed customer-bought from dealers. Per snapshot step new call
  volume x delta x 100 = shares dealers BUY (`csh`), new put volume x |delta| x 100 = shares they SELL (`psh`), over the
  flow window (`FLOW_WINDOW_MIN`; before that the latest step). Direction BUY / SELL when one side is >= 60% of the
  hedging (`HEDGE_SIDE` 0.20 net), else balanced; "since HH:MM" = consecutive steps with the same direction; net since
  the opening snapshot; pressure line: spot below zero gamma -/+ CHOP_PCT (short gamma) -> "further up/downward pressure
  likely", above (long gamma) -> "may be absorbed", inside -> flip zone. Display only, never a signal; not backtested.
  WHO TRADED: IV x VOLUME (user, Dec 31 2026: MU showed vol/OI "bullish" next to a bearish skew; "If that bullish
  signal were to interact with the prevailing IV it would be able to decipher if its the dealer buying or the trader
  buying ... When IV increases it signal dealer selling put ... useful when dealer is selling put into short gamma";
  `options_flow.who` / `hedge_parts` / `voi_read`, display only, never a signal, not backtested): `traded` keeps the
  volume-weighted IV change of each side's traded contracts (`civ` / `piv`). IV up >= `IV_SIDE_EDGE` 0.5 pt = traders
  BOUGHT (dealers sold), down = traders SOLD (dealers bought), else unclear (hedge keeps the old "traders bought"
  assumption, shown "(assumed)"). Dealer hedge: dealers short calls buy shares / long calls sell; short puts sell /
  long puts buy. Vol/OI line: heavier side + its IV change since open -> "traders BUYING / SELLING calls|puts"
  (calls bought / puts sold bullish green, puts bought / calls sold bearish red, IV flat gray "unclear"). Hedge block:
  below zero γ - CHOP_PCT with dealers SELLING puts (put IV up, puts >= half the hedging) -> "⚠ Dealers SELLING puts into
  short γ · ↓ downside can accelerate" (calls mirror: upside squeeze). FLOW CHECK line under it (`flow_agree_html`):
  skew (>= 2 votes), dealer hedging, vol/OI x IV -> "bearish 3/3 (… agree)" or "MIXED … (weaker backing)".
  DIRECTIONAL SKEW (user's request, trimmed; `scripts/skew.py`, `skew_html`; shares ONE column with
  the Supply / Demand Walls, under a dashed divider (`.skewc`), to save space - user's request): only the
  bullish / bearish lean label and one line of changes SINCE THE OPENING SNAPSHOT: put/call change,
  net delta, premium calls vs puts, ATM put-call IV gap change (4 votes). No trend window, no gamma
  (in the Algorithmic Action column), no scorecard / hit-rate text. Information only; never used
  for signals (option-chain history is not available to backtest it).
  SUPPLY / DEMAND WALLS column (user's request; replaced the Volume & Supply / Demand Zones column,
  whose zones.py / calibrate_zones.py / zone_stats.json were removed): numbers only, `scripts/walls.py`
  + `walls_html`. History = ~3 months of Robinhood hourly candles (`fetch_hourly`, `hour`/`3month`,
  today excluded), loaded once a day by `refresh_info` into `st["hist_h"]`. Candidates = hourly
  swing highs / lows (`PIVOT` 2 each side) merged within the zone (+/- `WALL_TOL_ATR` 0.25 hourly
  ATR). A test = a run of candles touching the zone; a close beyond it = breach, else rejection. A
  wall needs >= `MIN_REJECTS` 2 rejections since its last breach; a level broken today on 5-min
  candles with price past it is skipped. Shows the nearest supply above / demand below: price,
  % and hourly-ATR distance, rejections (last date), held / tests, today's tests (rej / broke),
  TESTING NOW. Backtest (Sep 21 - Dec 15 2026, 12 tickers): walls held on the next test 69% vs 73%
  for a random price at the same distance, so NO odds are shown. Information only, never a signal.
  GAMMA MAP (user's request, `gamma_map_html`, `.gmap`, between the walls and the skew in the same column):
  "▲ Squeeze up above call wall $x" / "▼ Squeeze down below put wall $y" (walls = options_flow.walls of the latest
  chain snapshot: most OI + volume above / below spot), "IN PLAY" once spot is past a wall; "≈ Chop zone lo–hi" =
  zero gamma ± `CHOP_PCT` 0.90% (the engine's own Gamma Flip Zone) with spot IN CHOP / above / below. Information
  only, never a signal; not backtested (no option-chain history).
  SESSION PROJECTED HIGH / LOW column (user, Dec 30 2026: at 3:30 PM it kept showing the Same-Day Remaining Range;
  `range_cell`, display only - the engine's range_high / range_low, triggers and climax are unchanged): ALWAYS the
  24-hour band (`band_24h`: spot ± ATR_MULTIPLIERS x ATR5, time scale 1.00, recomputed every write so a stale row can't
  leave the remaining range up); 11:00-3:30 (by `anchor_now(now)`, and only from a row built in that window) the
  remaining band above it (`.rem`): the engine's statistical halves (`up_half` / `dn_half`: volume pace, momentum,
  DMX / ADX, ticker phase, IV, catalyst) x (1 + `TAILWIND_EXPAND` 0.15 per tailwind; long gamma above zero γ + CHOP_PCT
  removes one), `tailwinds`: DMX ±50 with ADX expanding, 30-min volume pace >= 1.2x (`row['vol_pace_30m']`, set in
  `step`), dealer hedge flow that way, short gamma; stopped at the nearest wall that way (`_headwinds`: supply / demand
  wall from walls.py, call / put wall from the option flow) unless `TAILWINDS_TO_BREAK` 3 tailwinds push through (then
  capped at the next wall). The cell shows only the remaining high / low ("remaining to 3:30 PM", IV) - no reason lines (user, Dec 31
  2026: removed as unnecessary). Not backtested.
  REVERSAL SETUP (user, Dec 30 2026: "Reversal P to C or C to P"; `reversal_now` / `reversal_html`, display only): the
  engine's own Reversal reading (first seen time kept in `st['rev_seen']`) or a lock invalidated by a reversal candle
  within `REVERSAL_SHOW_S` 5 min -> 'rev_pc' (Put → Call, teal) / 'rev_cp' (Call → Put, orange): header dot + legend
  ("REVERSAL P→C"; `mgmt_kind` after the BUY checks, before READY), Management Action line, top of the Setup / Lock
  column, flash alert, and section 4. SECTION 4's last column is "Setup now" (`setup_brief`: reversal, valid locks,
  setup forming, 3-Regime ACTIVE / Watch, else no setup); the Flow lean column was replaced (user, Dec 30 2026).
  HEADER DOTS / TICKER CELL / FLASH ALERTS (user's requests, Dec 19 2026): under the title a round dot per ticker
  coloured by its Management Action (`mgmt_kind`, same order as `management_html`: TP reached purple, BUY call green /
  put red, READY light green / light red, WATCH yellow, WAIT gray; click jumps to the row; legend under it). Section 1's
  ticker cell is coloured by its setup / lock (`lock_kind` / `ticker_cell`: call locked green, put locked red, setup
  forming light green / light red). Flash alerts (`alerts`, `ALERT_JS`): an impending setup (setup forming) or an
  activated trigger (trigger locked, trigger crossed, 3-Regime ACTIVE) detected in the last `ALERT_RECENT_S` 5 min pops
  at the top for 15 s, then again 1 min after the first ends (page JS + localStorage, so the 30 s refresh doesn't
  restart or lose it; stable alert ids). Display only.
  MARKET TRACKERS (user's request, `trackers_html`, `fetch_trackers` in write_report_page, every `TRACK_EVERY_S` 30 s,
  never raises): dark dots on the far right of the header: VIX and NDX (Robinhood index values,
  `_index_values` tries the `INDEX_URLS` addresses in order and keeps the first that answers with values -
  undocumented, showed n/a on Dec 21 2026 with the first guess; `--check-trackers` prints what each returns - Robinhood has no Nasdaq Composite) and 10Y = IEF (stock quote; Robinhood has no
  Treasury yield; IEF up = yield down). Index quotes have no previous close: Robinhood's daily index history gives it (`_index_prev_closes`, the `INDEX_HIST_URLS` addresses with a `start` 14 days back (`_hist_params`; Robinhood answered 400 'start: This field is required' without one, Dec 21 2026), last non-interpolated daily close before today, once a day; user's choice Dec 21 2026 - FRED dropped for the trackers as unreliable); only if that history can't be reached the dot shows the change since the opening bell (`_open_ref`: first reading at/after 9:30, kept in `logs/index_close.json` under `_open`, labelled "since open"). Last good tracker values are also saved there (`_last`) so restarts never blank a dot. Ticker dots show the dollar
  change vs the prior close (`.dchg`). The vol/OI marker in the DMX column is `.vdot` (small, after the lean text). VIX up = red. A failed read keeps
  the last good value (`_track_cache["last"]`). The dots + legend are a FIXED header bar (`.hdr` position:fixed, body padded by JS; sticky did not hold on the
  user's PC; table headers sit under it
  via `--hdr`), and the page keeps its scroll position through the auto refresh (sessionStorage `ta_scroll`). SCREEN THEMES (user's request, Dec 21 2026: too bright on the extended monitor): Light (default) / Dim / Dark buttons top right of the header bar (`THEME_SWITCH`, `html.t-dim` / `html.t-dark` CSS), remembered per browser (localStorage `ta_theme`). Tracking
  only, never traded or used for signals.
  DEALER PIN / MAX PAIN (user's request, `pin_html`, `.pin`, bottom of the Session High–Low cell; `options_flow.dealer_pin`
  = strike with the most gamma x OI, calls + puts; `options_flow.max_pain` = strike where open contracts pay holders
  least, fetched strikes only (+/- CHAIN_STRIKE_PCT); nearest expiry): dealer pin shown from `PIN_FROM` 15:30; max pain
  in the first hour 9:30-10:30 and from 15:30 (`MAX_PAIN_WINDOWS`), only while spot is within `MAX_PAIN_PCT` 2% of it;
  from `PIN_ALWAYS_FROM` 15:45 (user, Dec 23 2026; was 15:56) both are shown steadily whatever the distance (also after the close; `st['pin_seen']` keeps the last reading so a missed chain fetch never blanks them). Pin / max pain lines show the price only, no % from spot (user's request, Dec 23 2026). Information only, never a signal; not backtested. FINAL PIN OVERNIGHT (user's request, Dec 21 2026): from 15:30 every page write saves each ticker's latest dealer pin / max pain to `logs/pins_last.json` (`save_pins`; the last one written is the final pin); sessions load it (`load_pins` -> `st['last_pin']`) and before 9:30 of a later day the pre-market row shows it (`last_pin_html`, "final pin Mon Dec 21, until 9:29"); tests point `PINS_FILE` at a temp file. The Session High–Low cell is about half its old width (user's request, Dec 21 2026; `td.shl`: high over low, pin lines wrap). Dec 23 2026 (user's request): Session High–Low ~40% narrower again (`td.shl` min-width 0, 9.5pt, pin 9pt) and the Live Spot column shrinks to its first line (`td.spotc` width 1%; spot + % change nowrap, VWAP / gamma status / gamma table / volume box wrap under it).
  Macro / Corporate Driver column (user's request): Robinhood earnings date (`get_earnings`, once
  a day) and the `NEWS_ITEMS` newest headlines (`get_news`, every `NEWS_REFRESH_S` = 15 min) via
  `refresh_info` into `st["info"]`; information only, never used for signals; failures show
  "unavailable". Titles are HTML-escaped and only http(s) links are rendered. Robinhood has no
  MOC / opening-cross imbalance feed (that column became Supply / Demand Walls); NYSE sells real-time
  imbalances only through vendors (e.g. Databento) and offers a free per-symbol HISTORY lookup only. Macro calendar (user's
  request): FRED `fred/releases/dates` with the user's own `FRED_API_KEY` from `.env`
  (`fetch_macro`), once a day for all tickers (retried after 15 min on failure), filtered to the
  major US releases in `MACRO_RELEASES` (FRED gives dates only; times shown are the usual ET
  release times); the column shows today's releases and every major release coming up in the next 7 days ("Coming up: ..."; it looked stuck on jobless claims); results are paged (`MACRO_PAGES`, 1000 rows a page) so a busy week is not cut off. VERIFIED BEFORE SHOWN (user's request, Dec 21 2026: FRED put FOMC and jobless claims on wrong days; `verify_macro`):
  FOMC comes from the Fed's schedule (`FOMC_DECISIONS` built-in, 2027 per the Fed's Nov 12 2026 revision; a date the
  federalreserve.gov calendar page does not list is dropped when the page can be read, `parse_fomc_page` - its HTML parser
  was written blind, not checked against the live page); every other FRED event is shown only if a second calendar
  (`CAL2_URLS`, ForexFactory's weekly JSON, this + next week, US events, `CAL2_TITLES`) has it on the same day, and its
  time is used. Second calendar unreachable -> FRED events shown greyed "(unverified)" and ignored by `catalyst_mult`. The
  column ends with which check ran. Neither host is reachable from Claude's container: untested against the live sites. No key -> "add
  FRED_API_KEY to .env". The key must never appear in a log line, an error or the page (request
  errors are replaced by a generic message). Never show the engine's placeholder driver text
  as if it were data.
- 3-REGIME ENGINE (user's code pasted Dec 16 2026, truncated in export_batch_json): `scripts/regime_engine.py`.
  Regime ranges (TSLA 1-sigma ATM IV from the chain, 0.85 x ATR5 until IV is read; META/MSFT/AVGO/ZS/
  CRWD/MRVL asymmetric 0.65/0.35 x ATR5 by DMX sign; others 0.85 x ATR5), S_t scaling 11:46-15:29, TP
  85% of the range, ACTIVE CALL at DMX >= 60 + ADX >= 30 expanding + spot above the call trigger (puts
  mirror), Watch otherwise, Wait from 15:30 and before 9:35 (no pre-9:35 confidence source). Triggers
  (user's choice) = last completed 5-min candle high / low; no 3x1-min confirmation and no unplug rule
  (user went back to this version). Session: `regime_reading` every poll into `st["regime3"]` (report
  shows it under the Algorithmic Action, `regime_html`, `.r3`); with `--paper --take-action --engine
  regime` (`broker.engine`), `regime_signal` turns ACTIVE CALL / PUT into BUY_CALL / BUY_PUT with the
  3-Regime TP; buy windows, 0DTE cutoff, 30% stop and the 5-min action hold are unchanged. TIME LIMITS by
  ENTRY time (user's rule, theta decay; `R3_HOLD_SCHEDULE` / `r3_max_hold`; `regime_signal` marks the
  row `r3`): 10:00-11:01 -> 15 min, 11:02-12:00 -> 5 min; 09:33-09:59 and afternoon entries have none
  (held until take-profit +2-min extension, 30% stop or the 15:57 close).
  EARLY PROFIT TIERS (user's rule, OPTIONS only; `r3_early_tier`, `R3_TIERS`, `R3_TIER_START`): a regime
  option bought 09:33-09:59 whose climax is not reached by 09:50 ratchets a profit floor from 09:50 -
  each tier the option's profit reaches (break even, +30, +50, +75, +90%) becomes the floor; when the
  bid falls back under the highest floor it sells there (`EARLY_TIER_<n>PCT` / `EARLY_TIER_BREAK_EVEN`;
  paper assumes the stop limit at the floor fills). Below break even no floor yet (30% stop applies).
  Estimate with tiers: 548 trades, 44% winners, avg +2.1% of premium (both halves); 09:33-09:59
  entries 35% winners / +7.1% (tiers 70, stop 38, TP 4).
  TAKE-PROFIT LOCK + 2-MIN EXTENSION (user's rule, `regime_track` / `regime_extension`, `R3_EXTENSION_S`):
  the climax at the moment a direction triggers (ACTIVE) is locked in `st["r3lock"]` and kept until
  price reaches it (later readings don't move it; only the other direction triggering replaces an
  unreached lock); entries use the locked TP; no new entry during the extension. A regime position
  reaching its TP is not sold at once: held 2 min (`pos["ext"]`), protected by a stop limit at the
  option bid seen at the TP (never below the 30% stop); bid under it -> sold at that floor
  (`CLIMAX_TP_FLOOR`), else at 2 min (or 15:57) the bid (`CLIMAX_2MIN_EXTENSION`), i.e. the greatest
  of extension / TP / stop value. Paper assumes the stop limit fills. Report shows the locked TP. LIVE (user
  approved Dec 17 2026, skipping paper: "go straight to live engines, I still approve the trades"):
  `--live --take-action --engine regime` (`LiveBroker.engine`); every entry still needs phone approval and the
  daily trade / loss limits apply; the prompt states the 3-Regime exits; `LiveBroker.enter` uses
  `r3_max_hold` and marks the trade `r3`. Live has no resting stop orders: the 2-min extension floor and the
  early profit floors are watched every poll and, once broken, sold from the bid down (`broker.exit`), so a
  fill can land below the floor. `start_live_stock.bat` runs the 3-Regime engine (user's choice, Dec 17 2026). Backtests (Sep 21 - Dec 15
  2026, 12 tickers): 5-min candle-break version ~10 entries/day, right direction 15 min later 52%,
  TP within 20 min ~1%; stricter variants failed out of sample (17-34%); the 3x1-min confirmation
  version (Dec 1-15, 1-min candles) was 37%; 106 rule / time-window combinations (trend, fade, VWAP,
  opening range, prior-day levels, candle runs, volume spikes) peaked at ~53% held-out; overnight
  3:49 PM -> 9:55 AM holds were ~coin flip and 5% stops gapped through (worst -22.9%).
  Hold-until-TP backtest (same data; option prices ESTIMATED with Black-Scholes, IV from ATR5, no real
  option history): 273 trades, 30% stop 81%, TP 16% (median +89%), close 3%; 17% winners, avg -9% of
  premium. Same model with the 15-min limit: 512 trades, 43% winners, avg ~0%. Stock price alone
  (no stop): TP reached 25% of the time (median 60 min), 78% went >= 0.5% against first.
  Current schedule (same estimate): 454 trades, 37% winners, avg -2% of premium; by entry time
  09:33-09:59 17% winners / -8% (no limit, stop hit 92 of 112), 10:00-11:01 43% / +0.7%, 11:02-12:00 46% / -1.2%.
- REMAINING-DAY RANGE (user's rule, Dec 19 2026, "replace range everywhere" after the impact analysis): ONLY in the
  engine's Same-Day Remaining Range window 11:00-15:30 (before 11:00 / from 15:30 the 24H band is unchanged) the
  Take Action range_high / range_low = spot +/- `remaining_half` per side, placed where price touches ~65% of the time
  before the close (old band was touched 6-9%): z (`REMAINING_Z` by last-30-min volume pace vs usual
  `vp.recent_pace`, 30-min momentum in ATR5 vs that side, DMX toward that side + ADX>=40) x `REMAINING_TICKER_PHASE`
  (per ticker, 11-12 / 12-14 / 14-15:30) x sqrt(minutes left / 390) x ATR5, then x IV pull (ATM IV's own 65% distance,
  sqrt of the ratio, capped 0.8-1.25, NOT backtested) x catalyst (`catalyst_mult`: macro release still ahead before
  the close x1.20, earnings reported this morning / last night x1.15; NOT backtested). Fitted on 12 tickers' 5-min
  candles Sep 21 - Dec 15 2026; held-out halves touched 61% / 69%. Climax (0.88 of the side) and triggers (0.35 of the
  side) follow it, so the Take Action engine's TPs are ~4x closer and triggers near spot in that window (paper and
  live `--take-action` without `--engine regime`). The 3-Regime engine's own range (live task) is NOT changed.
  Every session (report, paper, live) appends the boundaries + inputs once per completed 5-min candle 11:00-15:30 to
  `logs/remaining_<date>.jsonl` (`log_range`, never raises; tests set `RANGE_LOG_DIR` to a temp dir). The user applied
  it Dec 19 2026 and wants a touch-rate analysis after a few weeks (target ~65%; check IV / catalyst separately).
- Robinhood daily bars are stamped 00:00Z: filter them by the stamped date, never by the
  Eastern-converted date (that shifts them a day and counts today's partial bar as yesterday).
- Fetch option-chain market data in batches (`option_market_data_batch`); never one request per
  contract. ATM lookup lists instruments then quotes one contract.
- Robinhood has no option market orders via robin_stocks; everything is a `gfd` limit order.
- Every option limit price goes through `to_tick` / `option_tick_price` (Robinhood rejects prices
  off the contract's tick grid; TSLA: $0.01 under $3.00, $0.05 from $3.00). Ticks come from the
  instrument's `min_ticks` (cached in `_TICKS` by contract lookup; `DEFAULT_TICKS` otherwise).
  Buys and must-fill sells round DOWN (never pay above the approved midpoint); the climax
  premium sell rounds UP (never above the ask).

## Code style

- Python 3.10+ (`X | None` types, `zoneinfo`). All market times are `America/New_York` (`EST`).
- Tunables are module-level constants at the top of the executor.
- MCP tools return strings: JSON (`indent=2`) for results, `[TAG | RH] message` for short statuses.
- Diagnostics go to stderr via `_log`; stdout is reserved for results (and MCP stdio).
- Use `_now()` (not `datetime.now`) for the current time so tests can control the clock.
- Tests: `tests/test_executor.py` and `tests/test_take_action.py` are plain scripts with a fake
  Robinhood and a simulated clock; no pytest needed. Synthetic bars need realistic noise
  (varying highs/lows): perfectly flat bars make ADX start at 100 and always "regress".

## Commands file format

See `signals/latest_commands.example.json`: `abandon_cutoff_est` (ISO time; no offset = Eastern)
and `commands[]` with `ticker`, `action` (`BUY_CALL` / `BUY_PUT` / anything else is skipped),
`trigger_price`, `take_profit_climax`, `abandon_invalid_price`, optional `max_hold_seconds` (default 360).
