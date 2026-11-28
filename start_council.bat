@echo off
cd /d D:\trading-ai
echo [TCU ZERO-TRUST COUNCIL] Running pytest verification...
.\.venv\Scripts\python -m pytest -q
if errorlevel 1 (
    echo [ERROR] Pytest failed! Refusing to start council daemon.
    pause
    exit /b 1
)
echo [TCU ZERO-TRUST COUNCIL] Starting continuous 24/7 Council Daemon (MT5 Demo Live)...
.\.venv\Scripts\python -m council.run_daemon --mode mt5-demo --interval 300
if errorlevel 1 (
    echo [CANH BAO] Hay mo MetaTrader 5 (tai khoan DEMO, bat Algo Trading) roi chay lai!
    pause
)
