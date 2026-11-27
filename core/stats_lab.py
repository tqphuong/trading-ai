"""Thư viện thống kê định lượng chuẩn Trade Lab (ddof=1, 252 vs 365, CI 95%, PSR, DSR, Bonferroni, Monte Carlo)."""
from __future__ import annotations

import math
import random
import statistics
from statistics import NormalDist
from typing import Iterable

import numpy as np
import pandas as pd
from scipy import stats as scipy_stats

DAYS_TRADITIONAL = 252
DAYS_CRYPTO = 365
_N = NormalDist()


def periods_for_symbol(symbol: str) -> int:
    """Quy chuẩn Trade Lab: BTC/Crypto 24/7 quy năm 365 ngày; Vàng/Dầu/FX quy năm 252 phiên."""
    return DAYS_CRYPTO if symbol.upper().startswith(("BTC", "ETH")) else DAYS_TRADITIONAL


def recovery_gain(drawdown_pct: float) -> float:
    """Toán gỡ lỗ bất đối xứng: g = x / (1 - x)."""
    if not 0.0 <= drawdown_pct < 1.0:
        raise ValueError("drawdown_pct phải nằm trong [0, 1)")
    return drawdown_pct / (1.0 - drawdown_pct)


def breakeven_hit_rate(rr: float, cost_r: float = 0.0) -> float:
    """Tỉ lệ thắng hòa vốn có tính chi phí c (theo đơn vị R)."""
    eff_win = rr - cost_r
    eff_loss = 1.0 + cost_r
    if eff_win <= 0:
        return 1.0
    return eff_loss / (eff_win + eff_loss)


def expectancy_r(win_prob: float, win_r: float, loss_r: float = 1.0, cost_r: float = 0.0) -> float:
    """Kỳ vọng ròng mỗi lệnh: E[R] = p*(W - c) - (1-p)*(L + c) = p*W - (1-p)*L - c."""
    return win_prob * win_r - (1.0 - win_prob) * loss_r - cost_r


def cagr(returns: pd.Series, periods_per_year: int = DAYS_TRADITIONAL) -> float:
    r = returns.dropna()
    if len(r) == 0:
        return 0.0
    growth = float((1.0 + r).prod())
    if growth <= 0:
        return -1.0
    return growth ** (periods_per_year / len(r)) - 1.0


def ann_vol(returns: pd.Series, periods_per_year: int = DAYS_TRADITIONAL) -> float:
    r = returns.dropna()
    return float(r.std(ddof=1) * math.sqrt(periods_per_year)) if len(r) > 1 else 0.0


def sharpe(returns: pd.Series, rf: float = 0.0, periods_per_year: int = DAYS_TRADITIONAL) -> float:
    r = returns.dropna()
    if len(r) < 2:
        return 0.0
    ex = r - rf / periods_per_year
    sd = float(ex.std(ddof=1))
    return float(ex.mean() / sd * math.sqrt(periods_per_year)) if sd > 0 else 0.0


def sortino(returns: pd.Series, mar: float = 0.0, periods_per_year: int = DAYS_TRADITIONAL) -> float:
    r = returns.dropna()
    if len(r) < 2:
        return 0.0
    ex = r - mar / periods_per_year
    down = np.minimum(ex.values, 0.0)
    dd = float(np.sqrt(np.mean(down**2)))
    return float(ex.mean() / dd * math.sqrt(periods_per_year)) if dd > 0 else 0.0


def equity_curve(returns: pd.Series) -> pd.Series:
    return (1.0 + returns.fillna(0.0)).cumprod()


def max_drawdown(returns: pd.Series) -> float:
    eq = equity_curve(returns)
    if len(eq) == 0:
        return 0.0
    dd = eq / eq.cummax() - 1.0
    return float(dd.min())


def calmar(returns: pd.Series, periods_per_year: int = DAYS_TRADITIONAL) -> float:
    mdd = abs(max_drawdown(returns))
    return cagr(returns, periods_per_year) / mdd if mdd > 0 else 0.0


def var_cvar(returns: pd.Series, alpha: float = 0.95) -> tuple[float, float]:
    """Historical VaR và Expected Shortfall (CVaR) 1 kỳ (trả số dương biểu thị mức lỗ)."""
    r = returns.dropna()
    if len(r) == 0:
        return 0.0, 0.0
    q = float(np.quantile(r, 1.0 - alpha))
    tail = r[r <= q]
    return -q, -float(tail.mean()) if len(tail) else -q


def confidence_interval_95(values: Iterable[float]) -> dict[str, float]:
    """Tính trung bình mẫu, độ lệch chuẩn mẫu (ddof=1), SE, t-stat và khoảng tin cậy 95% theo phân phối Student-t."""
    xs = [float(x) for x in values]
    n = len(xs)
    if n < 2:
        return {"n": n, "mean": xs[0] if n == 1 else 0.0, "sd": 0.0, "se": 0.0, "t_stat": 0.0, "ci_low": 0.0, "ci_high": 0.0, "p_value": 1.0}
    mean_v = statistics.fmean(xs)
    sd_v = statistics.stdev(xs)  # ddof=1
    se_v = sd_v / math.sqrt(n)
    if sd_v == 0.0:
        return {"n": n, "mean": mean_v, "sd": 0.0, "se": 0.0, "t_stat": 0.0, "ci_low": mean_v, "ci_high": mean_v, "p_value": 1.0}
    t_stat = mean_v / se_v
    t_crit = float(scipy_stats.t.ppf(0.975, df=n - 1))
    p_val = float(2.0 * (1.0 - scipy_stats.t.cdf(abs(t_stat), df=n - 1)))
    margin = t_crit * se_v
    return {
        "n": n,
        "mean": mean_v,
        "sd": sd_v,
        "se": se_v,
        "t_stat": t_stat,
        "ci_low": mean_v - margin,
        "ci_high": mean_v + margin,
        "p_value": p_val,
    }


def multiple_testing_fp(trials_m: int, alpha: float = 0.05) -> float:
    """Xác suất dính ít nhất 1 dương giả khi thử m biến thể độc lập: 1 - (1 - alpha)^m."""
    if trials_m <= 0:
        return 0.0
    return 1.0 - (1.0 - alpha) ** trials_m


def bonferroni_alpha(trials_m: int, alpha: float = 0.05) -> float:
    return alpha / max(1, trials_m)


def probabilistic_sharpe(
    returns: pd.Series, sr_star: float = 0.0, periods_per_year: int = DAYS_TRADITIONAL
) -> float:
    """Probabilistic Sharpe Ratio (Bailey & López de Prado) có điều chỉnh skewness và kurtosis."""
    x = returns.dropna()
    n = len(x)
    if n < 5 or float(x.std(ddof=1)) == 0.0:
        return 0.5
    sr_per = float(x.mean() / x.std(ddof=1))
    sr_star_per = sr_star / math.sqrt(periods_per_year)
    skew = float(x.skew())
    kurt = float(x.kurt() + 3.0)  # pandas kurt() là excess kurtosis
    denom = math.sqrt(max(1e-12, 1.0 - skew * sr_per + ((kurt - 1.0) / 4.0) * (sr_per**2)))
    z = (sr_per - sr_star_per) * math.sqrt(n - 1) / denom
    return float(_N.cdf(z))


def deflated_sharpe(
    returns: pd.Series,
    trials_m: int = 1,
    sr_std_across_trials: float = 0.5,
    periods_per_year: int = DAYS_TRADITIONAL,
) -> float:
    """Deflated Sharpe Ratio (DSR): PSR so với ngưỡng Sharpe kỳ vọng cao nhất sinh ra thuần do ăn may sau m lần thử."""
    if trials_m <= 1:
        return probabilistic_sharpe(returns, sr_star=0.0, periods_per_year=periods_per_year)
    gamma = 0.5772156649  # hằng số Euler-Mascheroni
    z1 = _N.inv_cdf(1.0 - 1.0 / trials_m)
    z2 = _N.inv_cdf(1.0 - 1.0 / (trials_m * math.e))
    sr_max_lucky = sr_std_across_trials * ((1.0 - gamma) * z1 + gamma * z2)
    return probabilistic_sharpe(returns, sr_star=sr_max_lucky, periods_per_year=periods_per_year)


def rolling_trade_sharpe(r_values: list[float], window: int = 20) -> list[tuple[int, float, float] | None]:
    """Sharpe theo lệnh cuốn chiếu trên N lệnh gần nhất (ddof=1). Chỉ dùng đọc kèm trong bảng Drift."""
    out: list[tuple[int, float, float] | None] = []
    for i in range(len(r_values)):
        w = r_values[max(0, i - window + 1) : i + 1]
        if len(w) < window:
            out.append(None)
            continue
        sd = statistics.stdev(w)
        if sd == 0.0:
            out.append(None)
            continue
        sr = statistics.fmean(w) / sd
        out.append((len(w), sr, sr * math.sqrt(len(w))))
    return out


def brier_score(probs: Iterable[float], outcomes: Iterable[int]) -> float:
    """Đo độ hiệu chỉnh xác suất (calibration) của Agent: 0 là hoàn hảo, 0.25 là đoán 50/50."""
    pairs = list(zip(probs, outcomes))
    if not pairs:
        return 0.25
    return sum((float(p) - float(y)) ** 2 for p, y in pairs) / len(pairs)


def monte_carlo_drawdown(
    p_tp: float,
    win_r: float = 2.0,
    cost_r: float = 0.1,
    risk_pcts: Iterable[float] = (0.005, 0.01, 0.02),
    n_paths: int = 2000,
    n_trades: int = 200,
    seed: int = 20261123,
) -> dict[float, dict[str, float]]:
    """Mô phỏng Monte Carlo phân phối sụt vốn từ đỉnh (seed cố định để tái lập 100%)."""
    rng = random.Random(seed)
    risks = list(risk_pcts)
    results = {r: [] for r in risks}
    for _ in range(n_paths):
        seq = [rng.random() < p_tp for _ in range(n_trades)]
        for r in risks:
            g_win = 1.0 + r * (win_r - cost_r)
            g_loss = 1.0 - r * (1.0 + cost_r)
            eq = peak = low = 1.0
            mdd = 0.0
            for won in seq:
                eq *= g_win if won else g_loss
                if eq > peak:
                    peak = eq
                else:
                    mdd = max(mdd, 1.0 - eq / peak)
                low = min(low, eq)
            results[r].append((mdd, low))

    summary: dict[float, dict[str, float]] = {}
    for r, items in results.items():
        n = len(items)
        summary[r] = {
            "p_dd_ge_10": sum(s >= 0.10 for s, _ in items) / n,
            "p_dd_ge_15": sum(s >= 0.15 for s, _ in items) / n,
            "p_dd_ge_20": sum(s >= 0.20 for s, _ in items) / n,
            "p_ruin_50": sum(lo <= 0.50 for _, lo in items) / n,
            "median_mdd": statistics.median(s for s, _ in items),
        }
    return summary


def summary_metrics(
    returns: pd.Series, periods_per_year: int = DAYS_TRADITIONAL, trials_m: int = 1
) -> pd.Series:
    v, es = var_cvar(returns, alpha=0.95)
    sr = sharpe(returns, periods_per_year=periods_per_year)
    years = len(returns.dropna()) / periods_per_year if periods_per_year > 0 else 0.0
    return pd.Series({
        "CAGR": cagr(returns, periods_per_year),
        "Volatility": ann_vol(returns, periods_per_year),
        "Sharpe": sr,
        "Sortino": sortino(returns, periods_per_year=periods_per_year),
        "Max drawdown": max_drawdown(returns),
        "Calmar": calmar(returns, periods_per_year),
        "VaR 95%": v,
        "CVaR 95%": es,
        "t-stat (SR*sqrt(T))": sr * math.sqrt(max(years, 0.0)),
        "PSR (SR>0)": probabilistic_sharpe(returns, sr_star=0.0, periods_per_year=periods_per_year),
        "DSR (m trials)": deflated_sharpe(returns, trials_m=trials_m, periods_per_year=periods_per_year),
    })
