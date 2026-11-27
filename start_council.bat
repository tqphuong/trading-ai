@echo off
cd /d D:\trading-ai
echo [TCU ZERO-TRUST COUNCIL] Running pytest verification...
.\.venv\Scripts\python -m pytest -q
if errorlevel 1 (
    echo [ERROR] Pytest failed! Refusing to start council daemon.
    pause
    exit /b 1
)
echo [TCU ZERO-TRUST COUNCIL] Starting continuous 24/7 Council Daemon (auto MT5 Demo / Live Shadow)...
.\.venv\Scripts\python -m council.run_daemon --mode auto --interval 300
