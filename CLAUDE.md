# Ticker-Tracker

Automated 0DTE options scalping on Robinhood. `scripts/robinhood_executor.py` reads trade
commands produced by the "Automated Take Action Report" (`signals/latest_commands.json`) and,
for each `BUY_CALL` / `BUY_PUT`, buys the at-the-money contract expiring today once spot crosses
the trigger, then exits on take-profit, invalidation stop, or max hold time.

**This code places real-money orders.** Treat every change to order logic as high-risk.

## Commands

```bash
pip install -r requirements.txt                          # robin-stocks, pyotp, mcp<2
python3 tests/test_executor.py                           # offline tests (fake Robinhood, no network/credentials)
python3 scripts/robinhood_executor.py --dry-run          # read-only: logs in, quotes, places NO orders
python3 scripts/robinhood_executor.py --dry-run --tickers SPY QQQ --qty 1 --commands signals/latest_commands.json
python3 scripts/robinhood_executor.py --live             # REAL orders
python3 scripts/robinhood_executor.py                    # no flag: runs as an MCP server for an MCP client
```

Run `python3 tests/test_executor.py` after any change to the executor; it must print `11/11 passed`
(update the count when adding tests). Add a test to the fake-Robinhood harness for any new order path.

## Rules for Claude

- **Never run `--live`, call a tool with `dry_run=False`, or call `emergency_flatten_all`** unless the
  user explicitly asks for that exact action in the current message. Default to `--dry-run`.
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
- Robinhood has no option market orders via robin_stocks; everything is a `gfd` limit order.

## Code style

- Python 3.10+ (`X | None` types, `zoneinfo`). All market times are `America/New_York` (`EST`).
- Tunables are module-level constants at the top of the executor.
- MCP tools return strings: JSON (`indent=2`) for results, `[TAG | RH] message` for short statuses.
- Diagnostics go to stderr via `_log`; stdout is reserved for results (and MCP stdio).

## Commands file format

See `signals/latest_commands.example.json`: `abandon_cutoff_est` (ISO time; no offset = Eastern)
and `commands[]` with `ticker`, `action` (`BUY_CALL` / `BUY_PUT` / anything else is skipped),
`trigger_price`, `take_profit_climax`, `abandon_invalid_price`, optional `max_hold_seconds` (default 360).
