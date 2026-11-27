"""Test vàng cho tính Lot làm tròn xuống 0.01, USOIL contract_size, Phanh Drawdown 3 nấc, Cluster Heat, IV & Risk Parity."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np

from core import data_audit, portfolio_risk as pr, sizing

POLICY = json.loads((Path(__file__).resolve().parents[1] / "config" / "risk_policy.json").read_text(encoding="utf-8-sig"))


def test_golden_lot_sizing_floor_never_rounds_up():
    # XAUUSD: 10.000 USD, 1% = 100 USD, SL 12 USD, 100 oz -> 0.0833 -> 0.08
    assert sizing.calc_lot_lab(10_000, 0.01, 2650.0, 2638.0, contract_size=100.0) == 0.08
    # USOIL 1000 thùng vs 100 thùng (sai khác đúng 10 lần!)
    assert sizing.calc_lot_lab(10_000, 0.01, 70.0, 68.5, contract_size=1000.0) == 0.06
    assert sizing.calc_lot_lab(10_000, 0.01, 70.0, 68.5, contract_size=100.0) == 0.66
    # BTCUSD: 1 lot = 1 BTC, SL 1500 USD -> 0.0666 -> 0.06
    assert sizing.calc_lot_lab(10_000, 0.01, 65_000.0, 63_500.0, contract_size=1.0) == 0.06
    # Dưới 0.01 lot -> BẮT BUỘC trả 0.0 (từ chối lệnh, tuyệt đối không làm tròn lên 0.01!)
    assert sizing.calc_lot_lab(500, 0.01, 2650.0, 2638.0, contract_size=100.0) == 0.0
    assert sizing.calc_lot_lab(10_000, 0.01, 90_000.0, 78_000.0, contract_size=1.0) == 0.0


def test_golden_broker_lot_from_trade_lab_lesson_23():
    # Ví dụ vàng Bài 23: SL 6 USD/oz, 100 oz/lot (tick 0.01, tick_val 1.0), phí 18 USD/lot -> 618 USD/lot
    lot_ok, risk_ok = sizing.calc_lot_broker(25.0, 6.0, tick_size=0.01, tick_value_loss=1.0, cost_usd_per_lot=18.0)
    assert lot_ok == 0.04
    assert risk_ok == 24.72
    # Ngân sách 5 USD < 6.18 USD (0.01 lot) -> từ chối
    lot_no, risk_no = sizing.calc_lot_broker(5.0, 6.0, tick_size=0.01, tick_value_loss=1.0, cost_usd_per_lot=18.0)
    assert lot_no == 0.0 and risk_no == 0.0


def test_drawdown_brake_3_tiers_and_kelly_cap():
    assert sizing.drawdown_brake_multiplier(0.02) == 1.0
    assert sizing.drawdown_brake_multiplier(0.07) == 0.5
    assert sizing.drawdown_brake_multiplier(0.12) == 0.25
    assert sizing.drawdown_brake_multiplier(0.15) == 0.0
    # Kelly cap: p=0.45, b=2.0 -> full=17.5%, 1/4=4.375%, hard_cap=1.0%
    assert sizing.fractional_kelly_cap(0.45, 2.0, fraction=0.25, hard_cap=0.01) == 0.01


def test_cro_veto_on_cluster_heat_daily_loss_dd_and_iv():
    # 1. Vượt Cluster Heat USD (> 2% khi đã mở EURUSD 1% + GBPUSD 1%, thêm XAUUSD 1% -> 3% > 2%)
    open_pos = [{"symbol": "EURUSD", "risk_pct": 0.01}, {"symbol": "GBPUSD", "risk_pct": 0.01}]
    v_cluster = pr.evaluate_cro_verdict("XAUUSD", "MUA", 2650.0, 2630.0, 10_000, 10_000, 0.0, open_pos, POLICY)
    assert v_cluster.decision == "VETO"
    assert any("Cluster Heat" in r for r in v_cluster.reasons)

    # 2. Vượt lỗ ngày -2%
    v_daily = pr.evaluate_cro_verdict("XAUUSD", "MUA", 2650.0, 2630.0, 9780, 10_000, -0.022, [], POLICY)
    assert v_daily.decision == "VETO"

    # 3. Chạm Drawdown 15%
    v_dd = pr.evaluate_cro_verdict("XAUUSD", "MUA", 2650.0, 2630.0, 8400, 10_000, -0.005, [], POLICY)
    assert v_dd.decision == "VETO"

    # 4. SL quá sát nhiễu quyền chọn GVZ (Expected Move 7d ở 2650, GVZ 18% = 66.06 USD; 0.25*EM = 16.5 USD; đặt SL 5 USD -> VETO!)
    v_iv = pr.evaluate_cro_verdict(
        "XAUUSD", "MUA", 2650.0, 2645.0, 10_000, 10_000, 0.0, [], POLICY, iv_annual=0.18, expected_hold_days=7
    )
    assert v_iv.decision == "VETO"
    assert any("SL quá sát" in r for r in v_iv.reasons)

    # 5. Phanh Drawdown nấc 2 (DD=7%) -> APPROVE_REDUCED với multiplier 0.5
    v_red = pr.evaluate_cro_verdict("XAUUSD", "MUA", 2650.0, 2620.0, 9300, 10_000, -0.005, [], POLICY)
    assert v_red.decision == "APPROVE_REDUCED"
    assert v_red.risk_multiplier == 0.5


def test_risk_parity_equal_contributions_and_expected_move():
    px = data_audit.simulate_tcu_prices(days=600, seed=42)
    cov = pr.shrinkage_covariance(px.pct_change().dropna())
    w = pr.risk_parity_weights(cov)
    rc = pr.risk_contributions(w, cov)
    assert np.allclose(rc.values, np.full(3, 1.0 / 3.0), atol=1e-3)
    # BTC biến động lớn phải có tỷ trọng tiền nhỏ hơn XAUUSD
    assert w["BTCUSD"] < w["XAUUSD"]
    # Expected move 7 ngày tại 2650, IV 18% ~ 66.06 USD
    em = pr.expected_move_iv(2650.0, 0.18, 7)
    assert 65.5 < em < 66.6
