# Hiến pháp Hệ thống Giao dịch Đa-Agent (Zero-Trust Trading Council)
> Áp dụng cho mọi phiên làm việc (Claude Code, Codex CLI, Antigravity IDE/CLI, Python Agents).
> Nguồn nguyên lý kiểm chứng: Trade Lab (`tradecoinunderground.com/trade-lab`), OWASP LLM Top 10 (2025), FIA Automated Trading Risk Controls (2024).

## 1. Triết lý tối thượng: Code tính · Agent phản biện · Con người giữ nút dừng
- **Tài khoản mục tiêu:** KHÓA CỨNG **MT5 DEMO** (`ACCOUNT_TRADE_MODE_DEMO == 0`) ở Mức 0–2. TUYỆT ĐỐI không gửi lệnh tiền thật dưới bất kỳ hình thức nào.
- **Tách quyền (Separation of Duties):** Không một Agent nào được vừa viết chiến lược/đề xuất vừa tự phê duyệt. Mọi chiến lược phải qua **Agent 3 (Ngữ cảnh trắng)**; mọi đề xuất phải qua **Agent 4 (Đối chiếu)**, **Agent 5 (CRO)** và **Tường lửa Code 10 Cổng** (chạy 2 lần).
- **Quyền tối thiểu (Least Privilege):** Không một LLM Agent nào có quyền gọi `order_send`, không được tự tính `lot`, không được sửa `config/**`, `core/**`, `logs/**` hay xóa file `STOP`.

## 2. Quy chuẩn Thực chứng (Luôn luôn — Always)
- **Khung thời gian ưu tiên:** Chỉ phát triển và vận hành chiến lược khung lớn (**H4 / D1 / tái cân bằng tháng**) đã chứng minh chịu được phí thực tế. Cấm tự động hóa chiến lược M5/M15 cơ học nếu chưa chứng minh kỳ vọng dương sau **2× chi phí**.
- **Chống Look-ahead (`shift(1)`):** Chỉ đọc nến đã đóng (`index >= 1`), mọi backtest bắt buộc `target_weights.shift(1)` và phải qua **Future-Change Test** + **Random-Walk Test (20 seeds)**.
- **Độ trễ vĩ mô (Point-in-Time):** Dữ liệu FRED/CPI/NFP/EIA/COT bắt buộc ghép theo `availableAt` / `realtime_start` bằng `merge_asof(..., direction="backward")`.
- **Chi phí thực tế 1× & 2×:** Luôn tính spread theo phiên, trượt giá phân vị p90, hoa hồng và phí swap qua đêm (kể cả swap ×3 tối thứ Tư) + rollover USOIL.
- **Chuẩn thống kê:** Độ lệch chuẩn mẫu bắt buộc `ddof=1`; quy năm `sqrt(252)` cho `XAUUSD / USOIL / FX` và `sqrt(365)` cho `BTCUSD` (chạy 24/7, tách lịch riêng khỏi T2–T6).
- **Tính Lot tất định:** Rủi ro tối đa `0.5% – 1.0%` vốn/lệnh (và `<= 1/4 Kelly`), làm tròn **XUỐNG** (`math.floor`) bước `0.01 lot`. Dưới `0.01` → **TỪ CHỐI LỆNH (`0.0`)**.
  - `XAUUSD`: `1 lot = 100 oz`.
  - `BTCUSD`: chuẩn Lab `1 lot = 1 BTC`.
  - `USOIL`: BẮT BUỘC đọc động `symbol_info("USOIL").trade_contract_size` từ MT5 (100 hoặc 1.000 thùng) — CẤM đoán cứng.
- **Kiểm thử bắt buộc:** Chạy `pytest -q` sau mọi sửa đổi. Không kết thúc phiên khi còn bất kỳ test nào đỏ.
- **Đuôi phản biện 3 dòng:** Mọi báo cáo phân tích văn bản của Agent phải kết thúc bằng:
  1. *Điều chứng minh nhận định sai:* [...]
  2. *3 rủi ro lớn nhất:* [...]
  3. *Đây là phân tích, không phải lệnh.*

## 3. Điều cấm tuyệt đối (Never)
- Không bao giờ tinh chỉnh tham số trên tập Out-of-Sample hoặc giấu tổng số lần thử `m`.
- Không bao giờ xóa hoặc nới lỏng assertion của bài test để làm test báo xanh.
- Không bao giờ đọc `.env`, in API key / token Telegram / mật khẩu MT5 ra chat, stdout hay file log.
- Không bao giờ chèn trường `lot` hoặc `id` vào JSON đề xuất của Agent (vi phạm → bị Firewall chặn ngay).
- Không bao giờ bỏ qua file `STOP`; khi gặp lỗi API 429 3 lần liền hoặc trạng thái khớp `KHONG_RO` phải **Fail-Closed** (tự dựng `STOP`).
