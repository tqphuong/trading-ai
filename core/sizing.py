"""Tính khối lượng lot tất định chuẩn Trade Lab (làm tròn XUỐNG bước 0.01, đối chiếu 2 cách Lab & Broker, bắt buộc contract_size cho USOIL)."""
from __future__ import annotations

import math

CONTRACT_DEFAULTS = {
    "XAUUSD": 100.0,
    "XAGUSD": 5000.0,
    "BTCUSD": 1.0,
    "ETHUSD": 1.0,
    "EURUSD": 100000.0,
    "GBPUSD": 100000.0,
    "AUDUSD": 100000.0,
    "USDJPY": 100000.0,
    "USDCHF": 100000.0,
    "USDCAD": 100000.0,
    "NZDUSD": 100000.0,
    "EURJPY": 100000.0,
    "GBPJPY": 100000.0,
    "EURGBP": 100000.0,
    "AUDJPY": 100000.0,
    "EURAUD": 100000.0,
    "CADJPY": 100000.0,
    "CHFJPY": 100000.0,
    "GBPAUD": 100000.0,
    "EURCAD": 100000.0,
    "AUDCAD": 100000.0,
    "NZDJPY": 100000.0,
    "AUDNZD": 100000.0,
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


def resolve_risk_budget(
    broker_equity_usd: float,
    broker_balance_usd: float,
    config: dict,
    cro_risk_multiplier: float = 1.0,
    symbol: str | None = None,
) -> tuple[float, float, str | None]:
    """Tính ngân sách rủi ro (USD) và Vốn tham chiếu (Bankroll) theo 2 chế độ:
    - `pct_equity`: % trên min(balance, equity) MT5 (mặc định Trade Lab).
    - `fixed_usd` (Capped Collateral): SL cố định (vd $20/lệnh, hỗ trợ trần riêng theo mã như XAUUSD=$40)
      trên `virtual_bankroll_usd` (vd $2,000), trong khi chỉ cần để $500 trên sàn MT5 để chống rủi ro sàn hack/bùng!
      Vẫn bị khóa cứng bởi trần Hiến pháp: <= 2% Virtual Bankroll VÀ <= `max_collateral_risk_pct`% vốn sàn.
    """
    mult = max(0.0, min(1.0, float(cro_risk_multiplier)))
    mode = str(config.get("risk_mode", "pct_equity")).lower()
    broker_base = min(float(broker_balance_usd), float(broker_equity_usd))
    if broker_base <= 0 or mult <= 0:
        return 0.0, 0.0, "Vốn sàn <= 0 hoặc CRO multiplier <= 0"

    if mode == "fixed_usd":
        by_sym = config.get("risk_per_trade_usd_by_symbol") or {}
        if symbol and str(symbol) in by_sym:
            fixed_usd = float(by_sym[str(symbol)])
        else:
            fixed_usd = float(config.get("risk_per_trade_usd", 0.0))
        bankroll = float(config.get("virtual_bankroll_usd", 0.0))
        if fixed_usd <= 0 or bankroll <= 0:
            return 0.0, 0.0, "Thiếu risk_per_trade_usd hoặc virtual_bankroll_usd > 0 cho chế độ fixed_usd"
        if fixed_usd > bankroll * 0.02 + 1e-9:
            return 0.0, bankroll, f"Vi phạm Hiến pháp: SL ${fixed_usd:.2f} > 2% Tổng vốn thực ${bankroll:,.2f}"
        max_coll_pct = float(config.get("max_collateral_risk_pct", 8.0)) / 100.0
        max_coll_usd = broker_base * max_coll_pct
        budget = min(fixed_usd * mult, max_coll_usd)
        if budget <= 0:
            return 0.0, bankroll, "Vốn ký quỹ sàn quá thấp so với max_collateral_risk_pct"
        return round(budget, 2), bankroll, None

    risk_pct = (float(config.get("rui_ro_toi_da_moi_lenh_phan_tram", 1.0)) / 100.0) * mult
    return round(broker_base * risk_pct, 2), broker_base, None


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
    risk_usd_override: float | None = None,
) -> tuple[float, float]:
    """Chuẩn Bài 18 Trade Lab: Tính lot bằng CẢ 2 CÁCH (Lab & Broker), lấy min(..., max_lot_cap), làm tròn XUỐNG."""
    risk_usd = float(risk_usd_override) if risk_usd_override is not None else float(equity_usd) * float(risk_pct)
    if risk_usd <= 0:
        return 0.0, 0.0
    eff_eq = equity_usd if equity_usd > 0 else risk_usd
    eff_pct = risk_usd / eff_eq
    lot_lab = calc_lot_lab(
        eff_eq,
        eff_pct,
        entry_live,
        stop,
        contract_size,
        step=volume_step,
        min_lot=volume_min,
        quote_to_usd=quote_to_usd,
    )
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
