@echo off
rem Starts LIVE stock trading (3-Regime engine) without typing LIVE (for Windows Task Scheduler, weekdays 9:25 AM).
rem Needs LIVE_AUTO_START=yes in .env. Every buy still waits for Approve on your phone.
rem Edit the tickers / --qty below. Output is added to logs\auto_live.txt.
cd /d "%~dp0"
if not exist logs mkdir logs
py scripts\robinhood_executor.py --live --take-action --stock --engine regime --auto-start --tickers TSLA SOXL ANT --qty 1 --max-trades-day 9 --max-trades-ticker 3 --max-open 1 >> logs\auto_live.txt 2>&1
