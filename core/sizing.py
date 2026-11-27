"""Tính khối lượng lot tất định chuẩn Trade Lab (làm tròn XUỐNG bước 0.01, đối chiếu 2 cách Lab & Broker, bắt buộc contract_size cho USOIL)."""
from __future__ import annotations

import math

CONTRACT_DEFAULTS = {
    "XAUUSD": 100.0,
    "BTCUSD": 1.0,
    "EURUSD": 100000.0,
    "GBPUSD": 100000.0,
    "AUDUSD": 100000.0,
    "USDJPY": 100000.0,
    "USDCHF": 100000.0,
    "USDCAD": 100000.0,
    # USOIL cố ý KHÔNG có mặc định cứng — bắt buộc đọc từ MT5 symbol_info("USOIL").trade_contract_size!
}


def floor_lot(raw_lot: float, step: float = 0.01, min_lot: float = 0.01) -> float:
    """Làm tròn XUỐNG theo bước `step` (có dung sai số thực 1e-12, không phải làm tròn lên). Trả 0.0 nếu < min_lot."""
    if raw_lot <= 0 or step <= 0 or min_lot <= 0:
        return 0.0
    steps = math.floor(raw_lot / step + 1e-12)
    floored = round(steps * step, 8)
    return floored if floored >= min_lot - 1e-12 else 0.0


def drawdown_brake_multiplier(drawdown_pct: float) -> float:
    """Phanh Drawdown 3 nấc chuẩn Trade Lab: <5%->1.0 | 5-10%->0.5 | 10-15%->0.25 | >=15%->0.0."""
    dd = abs(drawdown_pct)
    if dd >= 0.15:
        return 0.0
    if dd >= 0.10:
        return 0.25
    if dd >= 0.05:
        return 0.50
    return 1.0


def fractional_kelly_cap(
    win_prob: float, payoff_ratio: float, fraction: float = 0.25, hard_cap: float = 0.01
) -> float:
    """Fractional Kelly bị chặn cứng bởi trần an toàn Trade Lab (<= 1% vốn/lệnh)."""
    if payoff_ratio <= 0 or not 0.0 <= win_prob <= 1.0:
        return 0.0
    full_kelly = win_prob - (1.0 - win_prob) / payoff_ratio
    if full_kelly <= 0:
        return 0.0
    return min(hard_cap, full_kelly * fraction)


def calc_lot_lab(
    equity_usd: float,
    risk_pct: float,
    entry: float,
    stop: float,
    contract_size: float,
    cost_price_buffer: float = 0.0,
    step: float = 0.01,
    min_lot: float = 0.01,
    quote_to_usd: float = 1.0,
) -> float:
    """Tính lot theo chuẩn Lab (có cộng vùng đệm chi phí spread/trượt giá và quy đổi quote->USD cho USDJPY/USDCHF/USDCAD)."""
    dist = abs(entry - stop) + max(0.0, cost_price_buffer)
    if equity_usd <= 0 or risk_pct <= 0 or dist <= 0 or contract_size <= 0 or quote_to_usd <= 0:
        return 0.0
    budget = equity_usd * risk_pct
    raw = budget / (dist * contract_size * quote_to_usd)
    return floor_lot(raw, step=step, min_lot=min_lot)


def calc_lot_broker(
    risk_usd: float,
    sl_distance_price: float,
    tick_size: float,
    tick_value_loss: float,
    volume_step: float = 0.01,
    volume_min: float = 0.01,
    cost_usd_per_lot: float = 0.0,
) -> tuple[float, float]:
    """Tính lot theo thông số thực tế từ MT5 symbol_info (tick_size & trade_tick_value_loss).
    Trả về (lot_làm_tròn_xuống, rủi_ro_dự_kiến_USD).
    """
    if risk_usd <= 0 or sl_distance_price <= 0 or tick_size <= 0 or tick_value_loss <= 0:
        raise ValueError("Thông số tính lot theo broker không hợp lệ (<= 0).")
    loss_per_lot = (sl_distance_price / tick_size) * tick_value_loss + max(0.0, cost_usd_per_lot)
    if loss_per_lot <= 0:
        raise ValueError("Lỗ dự kiến mỗi lot <= 0.")
    raw = risk_usd / loss_per_lot
    lot = floor_lot(raw, step=volume_step, min_lot=volume_min)
    actual_risk = round(lot * loss_per_lot, 2) if lot > 0 else 0.0
    return lot, actual_risk


def calc_dual_conservative_lot(
    equity_usd: float,
    risk_pct: float,
    entry_live: float,
    stop: float,
    contract_size: float,
    tick_size: float,
    tick_value_loss: float,
    max_lot_cap: float,
    volume_step: float = 0.01,
    volume_min: float = 0.01,
    cost_usd_per_lot: float = 0.0,
    quote_to_usd: float = 1.0,
) -> tuple[float, float]:
    """Chuẩn Bài 18 Trade Lab: Tính lot bằng CẢ 2 CÁCH (Lab & Broker), lấy min(..., max_lot_cap), làm tròn XUỐNG."""
    lot_lab = calc_lot_lab(
        equity_usd,
        risk_pct,
        entry_live,
        stop,
        contract_size,
        step=volume_step,
        min_lot=volume_min,
        quote_to_usd=quote_to_usd,
    )
    risk_usd = equity_usd * risk_pct
    lot_broker, _ = calc_lot_broker(
        risk_usd=risk_usd,
        sl_distance_price=abs(entry_live - stop),
        tick_size=tick_size,
        tick_value_loss=tick_value_loss,
        volume_step=volume_step,
        volume_min=volume_min,
        cost_usd_per_lot=cost_usd_per_lot,
    )
    chosen = floor_lot(min(lot_lab, lot_broker, max_lot_cap), step=volume_step, min_lot=volume_min)
    if chosen <= 0.0:
        return 0.0, 0.0
    loss_per_lot = (abs(entry_live - stop) / tick_size) * tick_value_loss + max(0.0, cost_usd_per_lot)
    return chosen, round(chosen * loss_per_lot, 2)
