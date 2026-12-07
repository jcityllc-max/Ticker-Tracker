# Ticker-Tracker

Automated 0DTE options scalping on Robinhood. Two ways to get trade signals:

- **Technical signals (primary, paper only so far):** `scripts/ta_signals.py` pulls nothing itself;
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
python3 scripts/robinhood_executor.py --paper --watch TSLA SPY   # signal-driven paper trading, NO orders
python3 scripts/robinhood_executor.py --paper --watch TSLA --nearest-expiry --max-hold 600 --max-trades 3
python3 scripts/robinhood_executor.py --paper            # paper trading from the commands file, NO orders
python3 scripts/robinhood_executor.py --dry-run          # read-only one-shot snapshot: logs in, quotes, places NO orders
python3 scripts/robinhood_executor.py --dry-run --tickers SPY QQQ --qty 1 --commands signals/latest_commands.json
python3 scripts/robinhood_executor.py --live             # REAL orders
python3 scripts/robinhood_executor.py                    # no flag: runs as an MCP server for an MCP client
```

Run `python3 tests/test_executor.py` after any change to the executor; it must print `33/33 passed`
(update `TOTAL` when adding tests). Add a test to the fake-Robinhood harness for any new order path.

## Rules for Claude

- **Never run `--live`, call a tool with `dry_run=False`, or call `emergency_flatten_all`** unless the
  user explicitly asks for that exact action in the current message. The user is testing in paper
  mode first and has not approved live trading. Default to `--paper` / `--dry-run`.
- The technical-signal engine is **paper only**: `--watch` is refused without `--paper`. Do not
  wire it into live order placement until the user approves that after reviewing paper results.
- Strategy thresholds are the user's starter choices (all in `SignalConfig`): ADX(14) >= 25,
  close vs session VWAP, EMA 9 vs 21, +DI vs -DI, volume >= 1.5x 20-bar average, TP 1.5x ATR(14),
  stop 1x ATR(14), 5-minute bars. Don't change them without being asked; propose changes instead.
- **Never commit or print credentials.** Login comes from env vars `RH_USERNAME`, `RH_PASSWORD`,
  `RH_TOTP_SECRET` (see `.env.example`). `.env`, `*.pickle` session files, and the generated
  `signals/latest_commands.json` are gitignored. Ask the user to enter secrets through a secure
  form or their own environment, never in chat.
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
- No entries outside 9:30-16:00 ET weekdays (`market_open`; holidays not modelled).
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
- Robinhood has no option market orders via robin_stocks; everything is a `gfd` limit order.

## Code style

- Python 3.10+ (`X | None` types, `zoneinfo`). All market times are `America/New_York` (`EST`).
- Tunables are module-level constants at the top of the executor.
- MCP tools return strings: JSON (`indent=2`) for results, `[TAG | RH] message` for short statuses.
- Diagnostics go to stderr via `_log`; stdout is reserved for results (and MCP stdio).
- Use `_now()` (not `datetime.now`) for the current time so tests can control the clock.
- Tests: `tests/test_executor.py` is a plain script with a fake Robinhood (`FakeRH`) and a
  simulated clock for paper mode; no pytest needed.

## Commands file format

See `signals/latest_commands.example.json`: `abandon_cutoff_est` (ISO time; no offset = Eastern)
and `commands[]` with `ticker`, `action` (`BUY_CALL` / `BUY_PUT` / anything else is skipped),
`trigger_price`, `take_profit_climax`, `abandon_invalid_price`, optional `max_hold_seconds` (default 360).
