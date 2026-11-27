"""Agent 3 (Adversarial Backtest Auditor — Clean Context): Thực thi đủ 7 Cổng Hủy Diệt (chuẩn 252/365, swap & dynamic warmup)."""
from __future__ import annotations

import csv
import hashlib
import inspect
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import pandas as pd

from core import backtest_engine as bt, stats_lab


@dataclass
class GateResult:
    gate_id: int
    name: str
    status: str  # DAT | KHONG_DAT | CANH_BAO
    evidence: str


@dataclass
class StrategyAuditVerdict:
    strategy_name: str
    code_sha256: str
    audited_at_utc: str
    verdict: str  # TRUST | FIX_REQUIRED | REJECT
    gates: list[GateResult] = field(default_factory=list)
    metrics_1x: dict[str, float] = field(default_factory=dict)
    metrics_2x: dict[str, float] = field(default_factory=dict)
    trials_m: int = 1


def _code_fingerprint(fn: Callable) -> str:
    try:
        src = inspect.getsource(fn)
    except OSError:
        src = repr(fn)
    return hashlib.sha256(src.encode("utf-8")).hexdigest()[:16]


def audit_portfolio_strategy(
    strategy_name: str,
    weight_fn: Callable[..., pd.DataFrame],
    prices: pd.DataFrame,
    param_grid: dict[str, list],
    kills_it_min_wf_sharpe: float = 0.0,
    cost_bps_1x: float = 15.0,
    swap_bps_per_day: float = 0.5,
    trials_m: int = 1,
    periods_per_year: int | None = None,
    registry_csv: Path | None = None,
) -> StrategyAuditVerdict:
    """Chạy đầy đủ 7 Cổng Hủy Diệt chuẩn Trade Lab cho chiến lược danh mục (tự chọn 365 nếu chỉ gồm Crypto 24/7)."""
    gates: list[GateResult] = []
    fp = _code_fingerprint(weight_fn)
    if periods_per_year is None:
        all_crypto = len(prices.columns) > 0 and all(
            stats_lab.periods_for_symbol(str(c)) == stats_lab.DAYS_CRYPTO for c in prices.columns
        )
        ppy = stats_lab.DAYS_CRYPTO if all_crypto else stats_lab.DAYS_TRADITIONAL
    else:
        ppy = periods_per_year

    # Cổng 1: Future-Change Test (shift(1) + nhân quả tuyệt đối)
    ok_fc, msg_fc = bt.future_change_test(prices, weight_fn)
    gates.append(GateResult(1, "Future-Change Test (Chống look-ahead)", "DAT" if ok_fc else "KHONG_DAT", msg_fc))

    # Cổng 2: Random-Walk Sanity Test (20 seeds)
    rw = bt.random_walk_sanity_test(weight_fn, n_seeds=20, days=700, cost_bps=cost_bps_1x)
    gates.append(
        GateResult(
            2,
            "Random-Walk Sanity Test (20 seeds)",
            "DAT" if rw["passed"] else "KHONG_DAT",
            f"Thắng B&H trên nhiễu: {rw['wins_vs_bh']}/20, chênh Sharpe TB={rw['avg_sharpe_diff']:+.3f} -> {rw['verdict']}",
        )
    )

    # Cổng 3: Backtest trung thực 1× và 2× chi phí + phí swap qua đêm
    w = weight_fn(prices)
    res_1x = bt.run_portfolio_backtest(
        prices, w, cost_bps=cost_bps_1x, swap_bps_per_day=swap_bps_per_day, periods_per_year=ppy
    )
    res_2x = bt.run_portfolio_backtest(
        prices, w, cost_bps=cost_bps_1x * 2.0, swap_bps_per_day=swap_bps_per_day * 2.0, periods_per_year=ppy
    )
    st1 = {k: round(float(v), 4) for k, v in res_1x.stats(trials_m=trials_m).items()}
    st2 = {k: round(float(v), 4) for k, v in res_2x.stats(trials_m=trials_m).items()}
    cost_ok = (st1["Sharpe"] - st2["Sharpe"]) < 0.50 and st2["Max drawdown"] > -0.45
    gates.append(
        GateResult(
            3,
            "Stress Chi phí 1× vs 2× + Swap",
            "DAT" if cost_ok else "KHONG_DAT",
            f"1×({cost_bps_1x:.0f}bp): Sharpe={st1['Sharpe']:.2f}, MDD={st1['Max drawdown']:.1%} | 2×: Sharpe={st2['Sharpe']:.2f}, MDD={st2['Max drawdown']:.1%}",
        )
    )

    # Cổng 4: Multiple Testing & Statistical Significance (PSR, DSR, Bonferroni)
    fp_prob = stats_lab.multiple_testing_fp(trials_m, alpha=0.05)
    bonf = stats_lab.bonferroni_alpha(trials_m, alpha=0.05)
    gates.append(
        GateResult(
            4,
            "Kiểm định Đa thử nghiệm (m trials, PSR, DSR)",
            "DAT" if trials_m <= 20 else "CANH_BAO",
            f"m={trials_m}, P(dương giả)={fp_prob:.1%}, Bonferroni={bonf:.4f}, PSR={st2['PSR (SR>0)']:.2f}, DSR={st2['DSR (m trials)']:.2f}",
        )
    )

    # Cổng 5: Purged & Embargoed Walk-Forward (warmup tự động đủ cho max lookback + swap + ppy)
    wf_oos, picks = bt.walk_forward_validate(
        prices,
        weight_fn,
        param_grid,
        train_days=min(360, len(prices) // 2),
        test_days=90,
        embargo_days=10,
        warmup_days=None,
        cost_bps=cost_bps_1x,
        swap_bps_per_day=swap_bps_per_day,
        periods_per_year=ppy,
    )
    wf_sr = stats_lab.sharpe(wf_oos, periods_per_year=ppy) if len(wf_oos) > 10 else 0.0
    gates.append(
        GateResult(
            5,
            "Purged & Embargoed Walk-Forward",
            "DAT" if len(picks) >= 2 and wf_sr >= kills_it_min_wf_sharpe else "CANH_BAO",
            f"OOS windows={len(picks)}, WF Sharpe={wf_sr:+.2f}, MaxDD OOS={stats_lab.max_drawdown(wf_oos):.1%}",
        )
    )

    # Cổng 6: Kiểm tra biên trọng số & không đòn bẩy lậu
    row_sums = w.sum(axis=1)
    bounds_ok = bool(((row_sums >= -1e-9) & (row_sums <= 1.0 + 1e-6)).all()) and not w.isna().any().any()
    gates.append(
        GateResult(
            6,
            "Biên trọng số & Không NaN/Leverage lậu",
            "DAT" if bounds_ok else "KHONG_DAT",
            f"Max sum(w)={float(row_sums.max()):.4f}, Min sum(w)={float(row_sums.min()):.4f}, NaN={int(w.isna().sum().sum())}",
        )
    )

    # Cổng 7: Điều kiện khai tử (`Kills it`)
    kills_ok = ok_fc and bool(rw["passed"]) and bounds_ok and (wf_sr >= kills_it_min_wf_sharpe)
    gates.append(
        GateResult(
            7,
            "Đối chiếu Điều kiện Khai tử (Kills it)",
            "DAT" if kills_ok else "KHONG_DAT",
            f"Ngưỡng WF Sharpe >= {kills_it_min_wf_sharpe:.2f} (đạt {wf_sr:+.2f}); Look-ahead={ok_fc}; RW={rw['passed']}",
        )
    )

    hard_fails = [g for g in gates if g.status == "KHONG_DAT"]
    if any(g.gate_id in (1, 2, 6) and g.status == "KHONG_DAT" for g in gates):
        verdict = "REJECT"
    elif hard_fails:
        verdict = "FIX_REQUIRED"
    else:
        verdict = "TRUST"

    out = StrategyAuditVerdict(
        strategy_name=strategy_name,
        code_sha256=fp,
        audited_at_utc=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        verdict=verdict,
        gates=gates,
        metrics_1x=st1,
        metrics_2x=st2,
        trials_m=trials_m,
    )

    if registry_csv is not None:
        registry_csv.parent.mkdir(parents=True, exist_ok=True)
        exists = registry_csv.exists()
        with registry_csv.open("a", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(
                f,
                fieldnames=[
                    "audited_at_utc", "strategy_name", "code_sha256", "trials_m",
                    "verdict", "sharpe_1x", "sharpe_2x", "mdd_2x", "wf_sharpe",
                ],
            )
            if not exists:
                writer.writeheader()
            writer.writerow({
                "audited_at_utc": out.audited_at_utc,
                "strategy_name": strategy_name,
                "code_sha256": fp,
                "trials_m": trials_m,
                "verdict": verdict,
                "sharpe_1x": st1.get("Sharpe", 0.0),
                "sharpe_2x": st2.get("Sharpe", 0.0),
                "mdd_2x": st2.get("Max drawdown", 0.0),
                "wf_sharpe": round(wf_sr, 4),
            })

    return out
