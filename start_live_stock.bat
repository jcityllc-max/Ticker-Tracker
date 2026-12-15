@echo off
rem Starts LIVE stock trading without typing LIVE (for Windows Task Scheduler, weekdays 9:10 AM).
rem Needs LIVE_AUTO_START=yes in .env. Every buy still waits for Approve on your phone.
rem Edit the tickers / --qty below. Output is added to logs\auto_live.txt.
cd /d "%~dp0"
if not exist logs mkdir logs
py scripts\robinhood_executor.py --live --take-action --stock --auto-start --tickers TSLA --qty 1 >> logs\auto_live.txt 2>&1
