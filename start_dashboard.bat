@echo off
cd /d D:\trading-ai
echo [TCU ZERO-TRUST COUNCIL] Dang mo Control Dashboard tai http://127.0.0.1:8765 ...
.\.venv\Scripts\python -m dashboard.server --port 8765 --open
