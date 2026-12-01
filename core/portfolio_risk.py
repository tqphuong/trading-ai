"""Tầng 2, 3, 4 & 5 Phòng vệ Rủi ro Danh mục (Agent 5 CRO): EWMA VolTarget, Inverse-Vol, Risk Parity, IV Expected Move, Cluster Heat & Stress-Test."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd
from sklearn.covariance import LedoitWolf


def ewma_volatility(returns: pd.Series, lam: float = 0.94, periods_per_year: int = 252) -> pd.Series:
    """Biến động EWMA 100% nhân quả chuẩn RiskMetrics: sigma_t^2 = lam * sigma_{t-1}^2 + (1-lam) * r_{t-1}^2.
    Khởi tạo thuần nhân quả (không đọc r[1..19] tương lai!).
    """
    r = returns.fillna(0.0).values
    if len(r) == 0:
        return pd.Series(dtype=float, index=returns.index)
    var = np.zeros(len(r), dtype=float)
    var[0] = max(float(r[0] ** 2), 1e-8)
    for t in range(1, len(r)):
        var[t] = lam * var[t - 1] + (1.0 - lam) * (r[t - 1] ** 2)
    return pd.Series(np.sqrt(var) * math.sqrt(periods_per_year), index=returns.index)


def ewma_next_step_vol(returns: pd.Series, lam: float = 0.94, periods_per_year: int = 252) -> float:
    """Dự báo biến động EWMA cho phiên kế tiếp (t+1), CÓ cập nhật cú sốc lợi suất của nến đóng mới nhất r[-1]."""
    r = returns.dropna().values
    if len(r) == 0:
        return 0.0
    var = max(float(r[0] ** 2), 1e-8)
    for val in r[1:]:
        var = lam * var + (1.0 - lam) * float(val**2)
    return math.sqrt(var) * math.sqrt(periods_per_year)


def vol_target_scale(realized_vol: float, target_vol: float = 0.12, max_scale: float = 1.0) -> float:
    """Tầng 3: Tự thu nhỏ quy mô vị thế khi biến động thực tế tăng vọt; không phóng đại quá max_scale."""
    if realized_vol <= 0 or target_vol <= 0:
        return 0.0
    return min(max_scale, target_vol / realized_vol)


def inverse_vol_weights(returns: pd.DataFrame, periods_per_year: int = 252) -> pd.Series:
    """Tầng 2: Phân bổ nghịch đảo biến động — BTC biến động cao nhận tỷ trọng tiền nhỏ hơn Vàng."""
    vol = returns.std(ddof=1) * math.sqrt(periods_per_year)
    inv = 1.0 / vol.replace(0.0, np.nan)
    total = float(inv.sum())
    if total <= 0 or math.isnan(total):
        return pd.Series(0.0, index=returns.columns)
    return (inv / total).fillna(0.0)


def shrinkage_covariance(returns: pd.DataFrame, periods_per_year: int = 252) -> pd.DataFrame:
    """Ma trận hiệp phương sai co cụm Ledoit-Wolf chống nhiễu ước lượng trên chuỗi ngắn."""
    clean = returns.dropna()
    if len(clean) < 10:
        return clean.cov() * periods_per_year
    lw = LedoitWolf().fit(clean.values)
    return pd.DataFrame(lw.covariance_ * periods_per_year, index=clean.columns, columns=clean.columns)


def risk_parity_weights(cov: pd.DataFrame, iters: int = 500) -> pd.Series:
    """Giải lặp Risk Parity: mỗi tài sản đóng góp đúng 1/N tổng phương sai danh mục."""
    n = len(cov)
    if n == 0:
        return pd.Series(dtype=float)
    w = np.ones(n, dtype=float) / n
    c = cov.values.astype(float)
    for _ in range(iters):
        cw = c @ w
        total_var = float(w @ cw)
        if total_var <= 0:
            break
        rc = (w * cw) / total_var
        w = w * np.sqrt((1.0 / n) / np.maximum(rc, 1e-12))
        w = w / w.sum()
    return pd.Series(w, index=cov.index)


def risk_contributions(w: pd.Series, cov: pd.DataFrame) -> pd.Series:
    cw = cov.values @ w.values
    total_var = float(w.values @ cw)
    if total_var <= 0:
        return w * 0.0
    return pd.Series((w.values * cw) / total_var, index=w.index)


def expected_move_iv(price: float, iv_annual: float, calendar_days: int) -> float:
    """Biên độ kỳ vọng 1σ từ chỉ số IV quyền chọn (GVZ Vàng, OVX Dầu, DVOL BTC): P * IV * sqrt(d/365)."""
    if price <= 0 or iv_annual <= 0 or calendar_days <= 0:
        return 0.0
    return price * iv_annual * math.sqrt(calendar_days / 365.0)


@dataclass
class RiskVerdict:
    decision: str  # APPROVE | APPROVE_REDUCED | VETO
    risk_multiplier: float
    portfolio_heat_pct: float
    max_cluster_heat_pct: float
    worst_stress_dd_pct: float
    reasons: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)


def evaluate_cro_verdict(
    symbol: str,
    side: str,
    entry: float,
    sl: float,
    equity_usd: float,
    high_water_mark_usd: float,
    daily_pnl_pct: float,
    open_positions: list[dict[str, Any]],
    policy: dict[str, Any],
    realized_vol_annual: float | None = None,
    iv_annual: float | None = None,
    expected_hold_days: int = 5,
    atr_current: float | None = None,
    risk_usd_override: float | None = None,
    bankroll_usd: float | None = None,
) -> RiskVerdict:
    """Agent 5 (CRO) — Thẩm định rủi ro 5 tầng độc lập trước khi đề xuất được vào Tường lửa #2.
    Hỗ trợ đồng thời chế độ % vốn MT5 và chế độ Vốn Tách Biệt (`risk_usd_override` + `bankroll_usd`).
    """
    reasons: list[str] = []
    risk_basis_usd = max(float(equity_usd), float(bankroll_usd or 0.0))
    if equity_usd <= 0 or high_water_mark_usd <= 0 or risk_basis_usd <= 0:
        return RiskVerdict("VETO", 0.0, 0.0, 0.0, 0.0, ["Equity hoặc High-Water Mark không hợp lệ"])

    # Tầng 1a: Kill Switch lỗ ngày
    daily_limit = float(policy.get("daily_loss_kill_switch_pct", 0.02))
    if daily_pnl_pct <= -abs(daily_limit):
        return RiskVerdict(
            "VETO", 0.0, 0.0, 0.0, 0.0,
            [f"KILL SWITCH: Lỗ ngày {daily_pnl_pct:.2%} vượt ngưỡng -{daily_limit:.2%}"],
        )

    # Tầng 1b: Phanh Drawdown 3 nấc (tính trên risk_basis_usd để hỗ trợ Capped Broker Collateral!)
    dd = max(0.0, (high_water_mark_usd - risk_basis_usd) / high_water_mark_usd)
    dd_mult = 0.0
    dd_tier = "halt"
    for tier in policy.get("drawdown_brake_tiers", []):
        if tier["min_dd"] <= dd < tier["max_dd"]:
            dd_mult = float(tier["multiplier"])
            dd_tier = tier["name"]
            break
    if dd >= 0.15 or dd_mult == 0.0:
        return RiskVerdict(
            "VETO", 0.0, 0.0, 0.0, 0.0,
            [f"KILL SWITCH DRAWDOWN: Sụt vốn {dd:.2%} chạm ngưỡng dừng 15% ({dd_tier})"],
        )

    if risk_usd_override is not None and risk_usd_override > 0:
        base_risk = min(float(risk_usd_override) / risk_basis_usd, float(policy.get("max_risk_pct_hard_cap", 0.01)) * 2.0)
    else:
        base_risk = min(float(policy.get("base_risk_pct", 0.01)), float(policy.get("max_risk_pct_hard_cap", 0.01)))
    mult = dd_mult
    if dd_mult < 1.0:
        reasons.append(f"Phanh Drawdown nấc '{dd_tier}' (DD={dd:.2%}): hạ hệ số rủi ro còn {dd_mult:.2f}×")

    # Tầng 3a: Volatility Targeting (chỉ áp cho chế độ % equity; khi fixed_usd $20, khoảng SL theo ATR đã tự co giãn theo vol!)
    limits = policy.get("portfolio_limits", {})
    if risk_usd_override is None and realized_vol_annual is not None and realized_vol_annual > 0:
        vt = vol_target_scale(
            realized_vol_annual,
            target_vol=float(limits.get("vol_target_annual", 0.12)),
            max_scale=float(limits.get("vol_target_max_scale", 1.0)),
        )
        if vt < 1.0:
            mult *= vt
            reasons.append(f"Volatility Targeting: vol={realized_vol_annual:.1%} -> co thêm {vt:.2f}×")

    # Tầng 3b: Expected Move IV Guard (không đặt SL nhỏ hơn 0.25 * 1σ)
    sl_dist = abs(entry - sl)
    if iv_annual is not None and iv_annual > 0:
        em = expected_move_iv(entry, iv_annual, expected_hold_days)
        min_ratio = float(limits.get("min_sl_to_expected_move_ratio", 0.25))
        if em > 0 and sl_dist < min_ratio * em:
            return RiskVerdict(
                "VETO", 0.0, 0.0, 0.0, 0.0,
                [f"SL quá sát nhiễu IV: |Entry-SL|={sl_dist:.4f} < {min_ratio:.2f} × ExpectedMove({em:.4f})"],
            )

    # Tầng 2: Portfolio Heat & Cluster Heat
    proposed_risk_pct = base_risk * mult
    existing_heat = sum(float(p.get("risk_pct", 0.0)) for p in open_positions)
    total_heat = existing_heat + proposed_risk_pct
    max_port_heat = float(limits.get("max_portfolio_heat_pct", 0.04))
    if total_heat > max_port_heat + 1e-9:
        return RiskVerdict(
            "VETO", 0.0, total_heat, 0.0, 0.0,
            [f"Vượt Portfolio Heat: {total_heat:.2%} > trần {max_port_heat:.2%}"],
        )

    clusters = policy.get("factor_clusters", {})
    max_cluster_heat = float(limits.get("max_cluster_heat_pct", 0.02))
    worst_cluster = 0.0
    for cname, members in clusters.items():
        if symbol in members:
            c_heat = proposed_risk_pct + sum(
                float(p.get("risk_pct", 0.0)) for p in open_positions if p.get("symbol") in members
            )
            worst_cluster = max(worst_cluster, c_heat)
            if c_heat > max_cluster_heat + 1e-9:
                return RiskVerdict(
                    "VETO", 0.0, total_heat, c_heat, 0.0,
                    [f"Vượt Cluster Heat nhóm {cname}: {c_heat:.2%} > trần {max_cluster_heat:.2%}"],
                )

    # Tầng 4: Kiểm trần đòn bẩy hiệu dụng (Effective Leverage <= max_effective_leverage)
    # - Tính trên tổng vốn thực (`risk_basis_usd`), nên $500 trên sàn với $20 SL trên tổng vốn $2,000 không bị chặn nhầm!
    max_lev = float(limits.get("max_effective_leverage", 3.0))
    existing_notional = sum(float(p.get("notional_usd", 0.0)) for p in open_positions)
    est_prop_notional = (risk_basis_usd * proposed_risk_pct) * (entry / max(sl_dist, 1e-9)) if sl_dist > 0 else 0.0
    eff_lev = (existing_notional + est_prop_notional) / risk_basis_usd
    if eff_lev > max_lev + 1e-9:
        remaining_notional = max_lev * risk_basis_usd - existing_notional
        if remaining_notional <= 0.1 * risk_basis_usd or eff_lev > max_lev * 2.0 or est_prop_notional <= 0:
            return RiskVerdict(
                "VETO", 0.0, total_heat, worst_cluster, 0.0,
                [f"Vượt trần đòn bẩy hiệu dụng (Tầng 4): {eff_lev:.2f}× > trần {max_lev:.2f}×"],
            )
        lev_scale = remaining_notional / est_prop_notional
        mult *= lev_scale
        proposed_risk_pct = base_risk * mult
        total_heat = existing_heat + proposed_risk_pct
        reasons.append(f"Co cỡ theo trần đòn bẩy Tầng 4 ({eff_lev:.2f}× -> {max_lev:.2f}×): nhân thêm {lev_scale:.2f}×")

    # Tầng 5: Stress-test 5 kịch bản lịch sử (giả định tương quan kéo về corr_stress & trượt gap qua SL)
    max_stress_allowed = float(policy.get("max_stress_loss_pct_allowed", 0.12))
    worst_stress_dd = 0.0
    worst_scenario = ""
    for sc in policy.get("stress_scenarios", []):
        # Khi gap khủng hoảng xảy ra, lỗ thực tế trên mỗi vị thế ước tính tăng theo hệ số gap_mult
        gap_factor = max(1.0, float(sc.get("atr_mult", 3.0)) / 1.5)
        corr_stress = float(sc.get("corr_stress", 0.90))
        est_loss = total_heat * gap_factor * corr_stress
        if est_loss > worst_stress_dd:
            worst_stress_dd = est_loss
            worst_scenario = sc["name"]

    if worst_stress_dd > max_stress_allowed:
        return RiskVerdict(
            "VETO", 0.0, total_heat, worst_cluster, worst_stress_dd,
            [f"Vỡ Stress-Test ({worst_scenario}): lỗ ước tính {worst_stress_dd:.2%} > trần {max_stress_allowed:.2%}"],
        )

    decision = "APPROVE" if mult >= 0.999 else "APPROVE_REDUCED"
    if not reasons:
        reasons.append("Đạt toàn bộ 5 tầng phòng vệ rủi ro CRO")
    return RiskVerdict(
        decision=decision,
        risk_multiplier=round(mult, 4),
        portfolio_heat_pct=round(total_heat, 5),
        max_cluster_heat_pct=round(worst_cluster, 5),
        worst_stress_dd_pct=round(worst_stress_dd, 5),
        reasons=reasons,
        details={"dd_pct": round(dd, 5), "dd_tier": dd_tier, "worst_scenario": worst_scenario},
    )
