"""Bộ lọc Lịch tin kinh tế vĩ mô cấp 1 (Offline Fail-Safe) cho Cổng 9.

- Tự động phát hiện Non-Farm Payrolls (Thứ Sáu đầu tiên hàng tháng, 12:30 UTC trong DST / 13:30 UTC ngoài DST).
- Đọc thêm lịch FOMC, US CPI, ECB, BoJ từ `config/news_schedule.json`.
- Ánh xạ trực tiếp sang chuỗi giờ VN (`YYYY-MM-DD HH:MM`, UTC+7) tương thích 100% với `pre_trade_gates._in_vn_time_windows`.
- Không bao giờ phụ thuộc mạng hay làm sập vòng lặp 24/7 nếu thiếu file config.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ICT = timezone(timedelta(hours=7))

_SYMBOL_CURRENCIES: dict[str, set[str]] = {
    "XAUUSD": {"USD", "XAU"},
    "XAGUSD": {"USD", "XAG"},
    "USOIL": {"USD", "USOIL"},
    "BTCUSD": {"USD", "BTC"},
    "ETHUSD": {"USD", "ETH"},
    "EURUSD": {"EUR", "USD"},
    "GBPUSD": {"GBP", "USD"},
    "USDJPY": {"USD", "JPY"},
    "AUDUSD": {"AUD", "USD"},
    "USDCAD": {"USD", "CAD"},
    "EURJPY": {"EUR", "JPY"},
    "GBPJPY": {"GBP", "JPY"},
    "EURGBP": {"EUR", "GBP"},
    "AUDJPY": {"AUD", "JPY"},
    "CADJPY": {"CAD", "JPY"},
    "CHFJPY": {"CHF", "JPY"},
    "GBPAUD": {"GBP", "AUD"},
}


def _symbol_currencies(symbol: str) -> set[str]:
    up = symbol.upper()
    if up in _SYMBOL_CURRENCIES:
        return _SYMBOL_CURRENCIES[up]
    if len(up) == 6 and up.isalpha():
        return {up[:3], up[3:]}
    return {"USD"}


def _first_friday_of_month_utc(year: int, month: int) -> datetime:
    d = datetime(year, month, 1, 12, 30, tzinfo=timezone.utc)
    offset = (4 - d.weekday()) % 7  # 4 = Friday
    nfp_dt = d + timedelta(days=offset)
    # Ngoài giờ hè Mỹ (tháng 11–2), NFP ra lúc 13:30 UTC
    if month in (1, 2, 11, 12):
        nfp_dt = nfp_dt.replace(hour=13, minute=30)
    return nfp_dt


def get_active_news_windows_ict(
    ref_utc: datetime,
    config_dir: Path,
    symbol: str,
) -> list[list[str]]:
    """Trả về các khung giờ VN cần né tin đỏ áp dụng cho `symbol` xung quanh `ref_utc`."""
    sched_path = Path(config_dir) / "news_schedule.json"
    if not sched_path.exists():
        return []
    try:
        cfg: dict[str, Any] = json.loads(sched_path.read_text(encoding="utf-8-sig"))
    except Exception:
        return []

    before_min = int(cfg.get("before_minutes", 60))
    after_min = int(cfg.get("after_minutes", 30))
    sym_ccys = _symbol_currencies(symbol)
    ref_u = ref_utc.astimezone(timezone.utc) if ref_utc.tzinfo else ref_utc.replace(tzinfo=timezone.utc)

    windows_ict: list[list[str]] = []

    def _add_if_relevant(ev_dt_utc: datetime, currencies: set[str]) -> None:
        if not (sym_ccys & currencies):
            return
        start_utc = ev_dt_utc - timedelta(minutes=before_min)
        end_utc = ev_dt_utc + timedelta(minutes=after_min)
        # Chỉ đưa các cửa sổ trong +/- 24 giờ quanh ref_utc để giữ nhẹ danh sách
        if abs((ref_u - ev_dt_utc).total_seconds()) <= 86400:
            s_ict = start_utc.astimezone(ICT).strftime("%Y-%m-%d %H:%M")
            e_ict = end_utc.astimezone(ICT).strftime("%Y-%m-%d %H:%M")
            windows_ict.append([s_ict, e_ict])

    if cfg.get("auto_us_nfp", True):
        nfp_dt = _first_friday_of_month_utc(ref_u.year, ref_u.month)
        _add_if_relevant(nfp_dt, {"USD", "XAU", "XAG", "USOIL", "BTC", "ETH"})

    for ev in cfg.get("events_utc", []):
        try:
            ev_dt = datetime.strptime(str(ev["utc"]), "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
            ccys = {str(c).upper() for c in ev.get("currencies", ["USD"])}
            _add_if_relevant(ev_dt, ccys)
        except Exception:
            continue

    return windows_ict
