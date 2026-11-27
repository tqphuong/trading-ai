"""Agent 1 deterministic engine: OHLC quality audit, Point-in-Time macro merge, UTC/DST sync, and market feeds."""
from __future__ import annotations

import json
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

TCU_SYMBOLS = ["XAUUSD", "USOIL", "BTCUSD", "GBPUSD", "EURUSD"]


@dataclass
class DataAuditResult:
    symbol: str
    rows: int
    safe: bool
    issues: list[str] = field(default_factory=list)
    last_bar_utc: str | None = None
    stale_hours: float | None = None


def audit_ohlc_dataframe(
    df: pd.DataFrame,
    symbol: str,
    now_utc: datetime | None = None,
    max_bar_move_pct: float = 0.12,
    max_flat_bars: int = 5,
    max_stale_hours: float | None = 96.0,
) -> DataAuditResult:
    """Kiểm tra chất lượng OHLC chuẩn Trade Lab trước khi nạp vào bất kỳ chiến lược hay backtest nào."""
    issues: list[str] = []
    if df is None or df.empty:
        return DataAuditResult(symbol=symbol, rows=0, safe=False, issues=["DataFrame rỗng hoặc không đọc được"])

    required = {"open", "high", "low", "close"}
    missing = required - set(df.columns)
    if missing:
        return DataAuditResult(
            symbol=symbol, rows=len(df), safe=False, issues=[f"Thiếu cột OHLC bắt buộc: {sorted(missing)}"]
        )

    idx = pd.to_datetime(df.index, utc=True)
    if idx.has_duplicates:
        issues.append(f"Có {int(idx.duplicated().sum())} timestamp bị trùng")
    if not idx.is_monotonic_increasing:
        issues.append("Thứ tự thời gian bị ngược (không tăng dần)")

    for col in ("open", "high", "low", "close"):
        s = pd.to_numeric(df[col], errors="coerce")
        if s.isna().any():
            issues.append(f"Cột {col} có {int(s.isna().sum())} giá trị NaN")
        if (s <= 0).any():
            issues.append(f"Cột {col} có {int((s <= 0).sum())} giá trị <= 0")

    o, h, l, c = df["open"], df["high"], df["low"], df["close"]
    bad_hi = (h < np.maximum(o, c) - 1e-12).sum()
    bad_lo = (l > np.minimum(o, c) + 1e-12).sum()
    if bad_hi > 0 or bad_lo > 0:
        issues.append(f"Vi phạm hình học nến OHLC: high_err={int(bad_hi)}, low_err={int(bad_lo)}")

    # Biến động nến đơn bất thường (cần xác minh tin thật vs lỗi tick/rollover)
    bar_move = (c.pct_change().abs()).dropna()
    spikes = int((bar_move > max_bar_move_pct).sum())
    if spikes > 0:
        issues.append(f"CẢNH BÁO: Có {spikes} nến nhảy giá > {max_bar_move_pct:.0%} (cần đối chiếu nguồn 2 / rollover)")

    # Giá đóng cửa đứng yên lặp >= max_flat_bars liên tiếp
    diffs = c.diff().fillna(1.0)
    flat_run = 0
    max_run = 0
    for val in diffs:
        if val == 0.0:
            flat_run += 1
            max_run = max(max_run, flat_run + 1)
        else:
            flat_run = 0
    if max_run >= max_flat_bars:
        issues.append(f"Giá đóng cửa đứng yên lặp {max_run} nến liên tiếp (>= {max_flat_bars})")

    last_ts = idx[-1].to_pydatetime()
    stale_hours = None
    if max_stale_hours is not None:
        ref = now_utc or datetime.now(timezone.utc)
        stale_hours = round((ref - last_ts).total_seconds() / 3600.0, 2)
        if stale_hours > max_stale_hours:
            issues.append(f"Dữ liệu cũ (stale): nến cuối cách hiện tại {stale_hours} giờ (> {max_stale_hours}h)")

    # Chỉ những lỗi nghiêm trọng (không phải cảnh báo biến động tin thật) mới làm safe=False
    hard_issues = [i for i in issues if not i.startswith("CẢNH BÁO:")]
    return DataAuditResult(
        symbol=symbol,
        rows=len(df),
        safe=len(hard_issues) == 0,
        issues=issues,
        last_bar_utc=last_ts.isoformat(),
        stale_hours=stale_hours,
    )


def merge_macro_point_in_time(
    price_df: pd.DataFrame,
    macro_df: pd.DataFrame,
    available_col: str = "available_at",
    value_cols: list[str] | None = None,
) -> pd.DataFrame:
    """Ghép dữ liệu vĩ mô (FRED/CPI/EIA/COT) theo đúng thời điểm công bố thực (available_at).
    Dùng merge_asof hướng backward — tuyệt đối không ghép theo observation_date để chặn look-ahead bias.
    """
    if available_col not in macro_df.columns:
        raise ValueError(f"Bắt buộc có cột thời điểm công bố thực '{available_col}' (Point-in-Time).")

    left = price_df.copy()
    left["_orig_pos"] = np.arange(len(left))
    left["_ts"] = pd.to_datetime(left.index, utc=True)
    left_sorted = left.sort_values("_ts")

    cols = value_cols or [c for c in macro_df.columns if c != available_col]
    right = macro_df[[available_col] + cols].copy()
    right[available_col] = pd.to_datetime(right[available_col], utc=True)
    right = right.sort_values(available_col)

    merged = pd.merge_asof(
        left_sorted,
        right,
        left_on="_ts",
        right_on=available_col,
        direction="backward",
        allow_exact_matches=True,
    )
    merged = merged.set_index(left_sorted.index).sort_values("_orig_pos")
    return merged.drop(columns=["_orig_pos", "_ts", available_col], errors="ignore")


def align_multi_asset_closes(
    series_map: dict[str, pd.Series],
    reference_symbols: list[str] | None = None,
) -> pd.DataFrame:
    """Đồng bộ giá đóng cửa đa tài sản theo ngày giao dịch chuẩn (T2–T6) mà KHÔNG dùng bfill().
    BTC chạy 24/7 được cắt khớp đúng lịch T2–T6 của Vàng/Dầu khi ghép danh mục, giữ nguyên nhân quả.
    """
    cleaned: dict[str, pd.Series] = {}
    for sym, s in series_map.items():
        ss = s.copy()
        ss.index = pd.to_datetime(ss.index, utc=True).normalize()
        ss = ss[~ss.index.duplicated(keep="last")].sort_index()
        cleaned[sym] = ss.astype(float)

    ref_syms = reference_symbols or [k for k in cleaned if k != "BTCUSD"]
    if ref_syms:
        common_idx = cleaned[ref_syms[0]].index
        for k in ref_syms[1:]:
            common_idx = common_idx.union(cleaned[k].index)
        common_idx = common_idx.sort_values()
    else:
        common_idx = next(iter(cleaned.values())).index

    df = pd.DataFrame(index=common_idx)
    for sym, ss in cleaned.items():
        # Chỉ ffill (giá quá khứ gần nhất), TUYỆT ĐỐI cấm bfill (rò rỉ tương lai)
        df[sym] = ss.reindex(common_idx).ffill()
    return df.dropna()


def load_mt5_csv(path: str | Path, time_col: str = "time_utc") -> pd.DataFrame:
    """Đọc file CSV nến xuất từ MT5 Demo (chuẩn UTC), hỗ trợ cả cột time hoặc time_utc."""
    p = Path(path)
    df = pd.read_csv(p)
    col = time_col if time_col in df.columns else ("time" if "time" in df.columns else df.columns[0])
    df[col] = pd.to_datetime(df[col], utc=True)
    df = df.drop_duplicates(subset=[col]).sort_values(col).set_index(col)
    for c in ("open", "high", "low", "close"):
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    return df


def fetch_binance_public_ohlc(symbol: str = "BTCUSDT", interval: str = "1d", limit: int = 250) -> pd.DataFrame:
    """Đọc nến ĐÃ ĐÓNG công khai từ Binance public REST API (chỉ đọc, không cần API key) cho BTCUSD 24/7."""
    url = f"https://api.binance.com/api/v3/klines?symbol={symbol}&interval={interval}&limit={limit + 1}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = json.loads(resp.read().decode("utf-8"))
    # Chỉ giữ các cây nến có close_time (cột index 6) < hiện tại (chống repaint tuyệt đối!)
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    closed = [k for k in raw if int(k[6]) < now_ms]
    rows = []
    for k in closed:
        rows.append({
            "time_utc": pd.to_datetime(int(k[0]), unit="ms", utc=True),
            "open": float(k[1]),
            "high": float(k[2]),
            "low": float(k[3]),
            "close": float(k[4]),
            "tick_volume": float(k[5]),
        })
    if not rows:
        return pd.DataFrame(columns=["open", "high", "low", "close", "tick_volume"])
    return pd.DataFrame(rows).set_index("time_utc")


def simulate_tcu_prices(
    days: int = 1260,
    seed: int = 42,
    corr: float = 0.25,
    symbols: list[str] | None = None,
) -> pd.DataFrame:
    """Sinh chuỗi giá đóng cửa D1 giả lập cho XAUUSD, USOIL, BTCUSD (phục vụ test offline & Random-Walk)."""
    syms = symbols or ["XAUUSD", "USOIL", "BTCUSD"]
    rng = np.random.default_rng(seed)
    n = len(syms)
    cov = np.full((n, n), corr)
    np.fill_diagonal(cov, 1.0)
    chol = np.linalg.cholesky(cov)

    base_map = {
        "XAUUSD": (2600.0, 0.08, 0.16),
        "USOIL": (72.0, 0.04, 0.34),
        "BTCUSD": (68000.0, 0.18, 0.58),
        "GBPUSD": (1.27, 0.01, 0.09),
        "EURUSD": (1.08, 0.01, 0.08),
    }
    starts = np.array([base_map.get(s, (100.0, 0.05, 0.20))[0] for s in syms])
    drifts = np.array([base_map.get(s, (100.0, 0.05, 0.20))[1] for s in syms]) / 252.0
    vols = np.array([base_map.get(s, (100.0, 0.05, 0.20))[2] for s in syms]) / np.sqrt(252.0)

    z = rng.standard_normal((days, n)) @ chol.T
    log_rets = (drifts - 0.5 * vols**2) + z * vols
    prices = starts * np.exp(np.cumsum(log_rets, axis=0))
    idx = pd.bdate_range("2021-01-04", periods=days, tz="UTC")
    return pd.DataFrame(prices, index=idx, columns=syms)


def simulate_ohlc_from_close(close: pd.Series, vol_scale: float = 0.008, seed: int = 42) -> pd.DataFrame:
    """Dựng bảng OHLC hợp lệ hình học từ chuỗi giá đóng cửa (chỉ dùng cho unit test & stress test offline)."""
    rng = np.random.default_rng(seed)
    c = close.astype(float).values
    o = np.empty_like(c)
    o[0] = c[0]
    o[1:] = c[:-1]
    span = np.abs(rng.normal(0.0, vol_scale, size=len(c))) * c
    h = np.maximum(o, c) + span * rng.uniform(0.2, 1.0, size=len(c))
    l = np.maximum(1e-6, np.minimum(o, c) - span * rng.uniform(0.2, 1.0, size=len(c)))
    return pd.DataFrame(
        {"open": o, "high": h, "low": l, "close": c, "tick_volume": rng.integers(500, 5000, size=len(c))},
        index=close.index,
    )
