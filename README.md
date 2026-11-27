# D:\trading-ai — Zero-Trust 7-Agent Trading & Cross-Audit Council (MT5 Demo)

Hệ thống giao dịch định lượng đa-agent độc lập và kiểm toán chéo xây dựng theo toàn bộ nguyên lý thực chứng từ **Trade Lab** (`tradecoinunderground.com/trade-lab`), **OWASP LLM Top 10 (2025)** và **FIA Automated Trading Risk Controls (2024)**.

## Nguyên tắc bất di bất dịch
1. **Chỉ chạy chiến lược khung lớn (D1/H4) đã sống sót qua 8 năm dữ liệu BID/ASK có phí** (`TSMOM Inverse-Vol`, `D1 EMA8/21 Pullback`, `D1 Inside Close`, `D1 Donchian 55/20`, `D1 Ichimoku Cross`). Cấm tự động hóa M5/M15 cơ học.
2. **Tách quyền tuyệt đối (7 Agent độc lập + 2 Tường lửa Python):** Không LLM nào tự đánh giá bài mình viết, không LLM nào tính `lot`, không LLM nào gọi `order_send`.
3. **Fail-Closed & Kill Switch 4 tầng:** Khóa cứng **MT5 DEMO**, 10 cổng kiểm định chạy **2 lần**, làm tròn lot **XUỐNG** bước `0.01`, tự động dựng file `STOP` khi có lỗi nguồn 3 lần, trạng thái `KHONG_RO`, lệnh ngoài luồng, rò rỉ bí mật hoặc Drift ngoài dải.

## Lệnh vận hành nhanh (Windows PowerShell)
```powershell
cd D:\trading-ai

# 1. Chạy toàn bộ test vàng + 7 tình huống Chaos Drill
.\.venv\Scripts\python -m pytest -v

# 2. Kiểm tra kết nối Terminal MT5 Demo (khi đã cài & mở MT5)
.\.venv\Scripts\python scripts\check_mt5_terminal.py

# 3. Chạy 1 chu kỳ kiểm toán + quét tín hiệu ngay
.\.venv\Scripts\python -m council.run_daemon --mode auto --once

# 4. Chạy hệ thống liên tục 24/7 (tự dùng MT5 Demo nếu đang mở, hoặc Paper-MT5 + Live Public Feed)
.\.venv\Scripts\python -m council.run_daemon --mode auto --interval 300
```

## Nâng từ Shadow Mode (Mức 1) lên Duyệt Telegram MT5 Demo (Mức 2)
1. Copy `.env.example` thành `.env`, điền `TL_BOT_TOKEN`, `TL_CHAT_ID` và `TL_MT5_PATH` (đường dẫn tới `terminal64.exe` bản MT5 Demo).
2. Cài MetaTrader 5, đăng nhập tài khoản **DEMO**, bật `Algo Trading` và bỏ tick `Disable automatic trading through the external Python API` trong *Tools → Options → Expert Advisors*.
3. Chạy `scripts\check_mt5_terminal.py` xác nhận `Tài khoản DEMO : True` và kiểm tra `contract_size` của `USOIL`.
4. Sau khi chạy Shadow đủ điều kiện (`reports/council_brief.md` sạch Drift & `0` lỗi), tự tay đổi `"muc": 1` → `"muc": 2` trong `config/nguong.json` và chạy lại `pytest -v`.
