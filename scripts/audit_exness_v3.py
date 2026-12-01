"""Kiểm toán Thực nghiệm 8 năm (2018-2026) v3 — ĐA KHUNG (H4+D1) × ĐA HỌ (Trend + Connors RSI2 + Pair Z-Score) × 17 MÃ EXNESS THẬT.

Điểm nâng cấp cốt lõi v3:
1. Thêm họ Trend-Aligned Mean Reversion (`connors_rsi2_pullback`) + Statistical Pair Trading (`pair_zscore`).
2. Thêm 2 chế độ thoát mới: `partial_tp_1r` (chốt 50% @ +1.0R + kéo BE + trail + Time-Stop) và `mean_revert_mid` (chốt @ EMA10/SMA20 + BE + Time-Stop).
3. Kiểm định bộ lọc đồng pha `H4 thuận D1` (Zero Look-Ahead +1 day) & Kaufman `ER(20)` Regime Filter.
4. Benchmark Walk-Forward Meta-Labeling (LogisticRegression fit trên IS < 2024, chấm độc lập trên OOS >= 2024).
5. So sánh trực tiếp v2 vs v3 trên cùng 17 mã và cùng chuẩn PASS nghiêm ngặt.
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path
from typing import Any

import MetaTrader5 as mt5
import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from strategies import multi_tf_suite as suite
from strategies import pair_zscore_suite

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

LOCKED_7_SYMBOLS = ["AUDCAD", "AUDNZD", "EURAUD", "EURCAD", "NZDJPY", "NZDUSD", "USDCHF"]


def _simulate_run_v3(
    ohlc: pd.DataFrame,
    sig_df: pd.DataFrame,
    spread_price: float,
    point: float,
    tick_size: float,
    tick_val_loss: float,
    vol_min: float,
    swap_long_pts: float,
    swap_short_pts: float,
    budget_usd: float,
    exit_mode: str = "be_2r",
    tf_name: str = "D1",
    strategy_name: str = "",
    cost_mult: float = 1.0,
    feat_ctx: dict[str, np.ndarray] | None = None,
) -> list[dict[str, Any]]:
    trades: list[dict[str, Any]] = []
    n = len(ohlc)
    if n < 130:
        return trades

    opens = ohlc["open"].values
    highs = ohlc["high"].values
    lows = ohlc["low"].values
    closes = ohlc["close"].values
    dates = pd.to_datetime(ohlc.index, utc=True)
    sides = sig_df["side"].values
    sls = sig_df["sl"].values
    tps = sig_df["tp"].values
    atrs = sig_df["atr14"].values
    mids = sig_df["mid_target"].values if "mid_target" in sig_df.columns else np.full(n, np.nan)

    eff_spread = max(0.0, spread_price) * cost_mult
    slip = 0.25 * eff_spread

    max_hold = None
    if exit_mode == "mean_revert_mid":
        max_hold = 8 if tf_name == "H4" else 5
    elif exit_mode == "partial_tp_1r":
        max_hold = 14 if tf_name == "H4" else 8

    i = 0
    while i < n - 2:
        side = sides[i]
        if side not in ("BUY", "SELL"):
            i += 1
            continue
        sig_close = float(closes[i])
        sig_sl = float(sls[i])
        sig_tp = float(tps[i])
        if not (math.isfinite(sig_sl) and math.isfinite(sig_tp)):
            i += 1
            continue

        entry_idx = i + 1
        raw_open = float(opens[entry_idx])
        r_dist_sig = abs(sig_close - sig_sl)
        if r_dist_sig <= 0:
            i += 1
            continue

        if side == "BUY":
            entry = raw_open + eff_spread + slip
            sl = sig_sl
            if sl >= entry - 0.1 * r_dist_sig:
                i += 1
                continue
            r_init = entry - sl
            tp_ratio = abs(sig_tp - sig_close) / r_dist_sig
            if exit_mode in ("day_trail", "partial_tp_1r"):
                tp = entry + 5.0 * r_init
            elif exit_mode == "mean_revert_mid":
                tp = entry + min(tp_ratio, 1.35) * r_init
            else:
                tp = entry + tp_ratio * r_init
        else:
            entry = raw_open - slip
            sl = sig_sl + eff_spread
            if sl <= entry + 0.1 * r_dist_sig:
                i += 1
                continue
            r_init = sl - entry
            tp_ratio = abs(sig_close - sig_tp) / r_dist_sig
            if exit_mode in ("day_trail", "partial_tp_1r"):
                tp = entry - 5.0 * r_init
            elif exit_mode == "mean_revert_mid":
                tp = entry - min(tp_ratio, 1.35) * r_init
            else:
                tp = entry - tp_ratio * r_init

        min_lot_risk_usd = (r_init / tick_size) * tick_val_loss * vol_min if tick_size > 0 else 999.0
        can_split_lot = min_lot_risk_usd <= (budget_usd * 0.5)

        cur_sl = sl
        be_done = False
        partial_done = False
        rem_frac = 1.0
        realized_raw_r = 0.0
        exit_idx = n - 1
        exit_price = float(closes[-1])
        swap_days = 0
        bars_held = 0
        swap_pts = swap_long_pts if side == "BUY" else swap_short_pts

        for j in range(entry_idx, n):
            hi, lo, cl = float(highs[j]), float(lows[j]), float(closes[j])
            atr_j = float(atrs[j]) if not pd.isna(atrs[j]) else r_init * 0.5
            if j > entry_idx:
                bars_held += 1
            if j > entry_idx and dates[j].date() > dates[j - 1].date():
                day_mult = 3 if dates[j - 1].weekday() == 2 else 1
                swap_days += day_mult

            if side == "BUY":
                if lo <= cur_sl:
                    exit_idx = j
                    exit_price = min(float(opens[j]), cur_sl) - slip
                    break
                if hi >= tp:
                    exit_idx = j
                    exit_price = tp - slip
                    break
                if exit_mode == "be_2r" and not be_done and (hi - entry) >= 2.0 * r_init:
                    new_sl = entry + 0.05 * r_init
                    if new_sl > cur_sl:
                        cur_sl = new_sl
                        be_done = True
                elif exit_mode == "day_trail" and (cl - entry) >= 1.5 * r_init:
                    new_sl = max(entry + 0.05 * r_init, lo - 0.10 * atr_j)
                    if new_sl > cur_sl and new_sl < cl:
                        cur_sl = new_sl
                        be_done = True
                elif exit_mode == "partial_tp_1r":
                    if not partial_done and can_split_lot and (hi - entry) >= 1.0 * r_init:
                        p_px = entry + 1.0 * r_init - slip
                        p_swap = swap_pts * point * swap_days * cost_mult
                        realized_raw_r += 0.5 * ((p_px - entry + p_swap) / r_init)
                        rem_frac = 0.5
                        partial_done = True
                        new_sl = entry + 0.05 * r_init
                        if new_sl > cur_sl:
                            cur_sl = new_sl
                            be_done = True
                    elif not can_split_lot and not be_done and (hi - entry) >= 1.2 * r_init:
                        new_sl = entry + 0.05 * r_init
                        if new_sl > cur_sl:
                            cur_sl = new_sl
                            be_done = True
                    if be_done and (cl - entry) >= 1.5 * r_init:
                        new_sl = max(entry + 0.05 * r_init, lo - 0.10 * atr_j)
                        if new_sl > cur_sl and new_sl < cl:
                            cur_sl = new_sl
                elif exit_mode == "mean_revert_mid":
                    if not be_done and (hi - entry) >= 0.9 * r_init:
                        new_sl = entry + 0.05 * r_init
                        if new_sl > cur_sl:
                            cur_sl = new_sl
                            be_done = True
                    mid_j = float(mids[j]) if not pd.isna(mids[j]) else np.nan
                    r_cl = (cl - entry) / r_init
                    if math.isfinite(mid_j) and cl >= mid_j and r_cl >= 0.15:
                        exit_idx = j
                        exit_price = cl - slip
                        break

                r_close = (cl - entry) / r_init
                if (
                    max_hold is not None
                    and bars_held >= max_hold
                    and not partial_done
                    and -0.35 <= r_close <= 0.45
                ):
                    exit_idx = j
                    exit_price = cl - slip
                    break
            else:
                if (hi + eff_spread) >= cur_sl:
                    exit_idx = j
                    exit_price = max(float(opens[j]) + eff_spread, cur_sl) + slip
                    break
                if (lo + eff_spread) <= tp:
                    exit_idx = j
                    exit_price = tp + slip
                    break
                if exit_mode == "be_2r" and not be_done and (entry - (lo + eff_spread)) >= 2.0 * r_init:
                    new_sl = entry - 0.05 * r_init
                    if new_sl < cur_sl:
                        cur_sl = new_sl
                        be_done = True
                elif exit_mode == "day_trail" and (entry - (cl + eff_spread)) >= 1.5 * r_init:
                    new_sl = min(entry - 0.05 * r_init, hi + eff_spread + 0.10 * atr_j)
                    if new_sl < cur_sl and new_sl > (cl + eff_spread):
                        cur_sl = new_sl
                        be_done = True
                elif exit_mode == "partial_tp_1r":
                    if not partial_done and can_split_lot and (entry - (lo + eff_spread)) >= 1.0 * r_init:
                        p_px = entry - 1.0 * r_init + slip
                        p_swap = swap_pts * point * swap_days * cost_mult
                        realized_raw_r += 0.5 * ((entry - p_px + p_swap) / r_init)
                        rem_frac = 0.5
                        partial_done = True
                        new_sl = entry - 0.05 * r_init
                        if new_sl < cur_sl:
                            cur_sl = new_sl
                            be_done = True
                    elif not can_split_lot and not be_done and (entry - (lo + eff_spread)) >= 1.2 * r_init:
                        new_sl = entry - 0.05 * r_init
                        if new_sl < cur_sl:
                            cur_sl = new_sl
                            be_done = True
                    if be_done and (entry - (cl + eff_spread)) >= 1.5 * r_init:
                        new_sl = min(entry - 0.05 * r_init, hi + eff_spread + 0.10 * atr_j)
                        if new_sl < cur_sl and new_sl > (cl + eff_spread):
                            cur_sl = new_sl
                elif exit_mode == "mean_revert_mid":
                    if not be_done and (entry - (lo + eff_spread)) >= 0.9 * r_init:
                        new_sl = entry - 0.05 * r_init
                        if new_sl < cur_sl:
                            cur_sl = new_sl
                            be_done = True
                    mid_j = float(mids[j]) if not pd.isna(mids[j]) else np.nan
                    r_cl = (entry - (cl + eff_spread)) / r_init
                    if math.isfinite(mid_j) and (cl + eff_spread) <= mid_j and r_cl >= 0.15:
                        exit_idx = j
                        exit_price = cl + eff_spread + slip
                        break

                r_close = (entry - (cl + eff_spread)) / r_init
                if (
                    max_hold is not None
                    and bars_held >= max_hold
                    and not partial_done
                    and -0.35 <= r_close <= 0.45
                ):
                    exit_idx = j
                    exit_price = cl + eff_spread + slip
                    break

        raw_pnl = (exit_price - entry) if side == "BUY" else (entry - exit_price)
        swap_price = swap_pts * point * swap_days * cost_mult
        rem_r = (raw_pnl + swap_price) / r_init
        net_r = realized_raw_r + rem_frac * rem_r

        tr_row: dict[str, Any] = {
            "entry_date": str(dates[entry_idx])[:10],
            "r_net": round(net_r, 4),
            "min_lot_risk_usd": round(min_lot_risk_usd, 2),
        }
        if feat_ctx is not None:
            tr_row["feats"] = {
                "er20": float(feat_ctx["er20"][i]),
                "adx14": float(feat_ctx["adx14"][i]),
                "rsi5": float(feat_ctx["rsi5"][i]),
                "atr_pct": float(feat_ctx["atr_pct"][i]),
                "is_mr": 1.0 if strategy_name in suite.MEAN_REVERSION_STRATEGIES else 0.0,
                "is_h4": 1.0 if tf_name == "H4" else 0.0,
                "hour_utc": float(dates[i].hour) / 24.0,
            }
        trades.append(tr_row)
        i = exit_idx + 1

    return trades


def _summarize(trades: list[dict[str, Any]]) -> dict[str, Any]:
    if not trades:
        return {"n": 0, "total_r": 0.0, "exp_r": 0.0, "pf": 0.0, "wr": 0.0, "mdd_r": 0.0, "med_minlot_usd": 999.0}
    rs = np.array([t["r_net"] for t in trades], dtype=float)
    wins, losses = rs[rs > 0], rs[rs < 0]
    gw = float(wins.sum()) if len(wins) else 0.0
    gl = abs(float(losses.sum())) if len(losses) else 0.0
    pf = gw / gl if gl > 1e-9 else (9.99 if gw > 0 else 0.0)
    eq = np.cumsum(rs)
    peak = np.maximum.accumulate(np.insert(eq, 0, 0.0))[1:]
    mdd = float((eq - peak).min()) if len(eq) else 0.0
    med_risk = float(np.median([t["min_lot_risk_usd"] for t in trades]))
    return {
        "n": len(rs),
        "total_r": round(float(rs.sum()), 2),
        "exp_r": round(float(rs.mean()), 3),
        "pf": round(min(pf, 9.99), 2),
        "wr": round(float((rs > 0).mean()) * 100.0, 1),
        "mdd_r": round(mdd, 2),
        "med_minlot_usd": round(med_risk, 2),
    }


def _meta_labeling_benchmark(trade_samples: list[dict[str, Any]]) -> dict[str, Any]:
    """Chạy Walk-Forward Meta-Labeling (Fit IS < 2024 -> Eval OOS >= 2024)."""
    is_tr = [t for t in trade_samples if t["entry_date"] < "2024-01-01" and "feats" in t]
    oos_tr = [t for t in trade_samples if t["entry_date"] >= "2024-01-01" and "feats" in t]
    if len(is_tr) < 100 or len(oos_tr) < 50:
        return {"ok": False, "reason": "Không đủ mẫu"}

    fkeys = ["er20", "adx14", "rsi5", "atr_pct", "is_mr", "is_h4", "hour_utc"]
    X_is = np.array([[t["feats"][k] for k in fkeys] for t in is_tr], dtype=float)
    y_is = np.array([1 if t["r_net"] > 0 else 0 for t in is_tr], dtype=int)
    X_oos = np.array([[t["feats"][k] for k in fkeys] for t in oos_tr], dtype=float)

    scaler = StandardScaler()
    X_is_s = scaler.fit_transform(np.nan_to_num(X_is, nan=0.0))
    X_oos_s = scaler.transform(np.nan_to_num(X_oos, nan=0.0))

    clf = LogisticRegression(C=0.5, max_iter=500, random_state=42)
    clf.fit(X_is_s, y_is)
    probs = clf.predict_proba(X_oos_s)[:, 1]

    base_s = _summarize(oos_tr)
    res_rows = {"base_oos": base_s}
    for thr in (0.40, 0.45, 0.50):
        kept = [t for t, p in zip(oos_tr, probs) if p >= thr]
        res_rows[f"thr_{thr:.2f}"] = _summarize(kept)
    return {"ok": True, **res_rows}


def main() -> None:
    nguong = json.loads((ROOT / "config" / "nguong.json").read_text(encoding="utf-8-sig"))
    broker_map: dict[str, str] = nguong["ten_ma_broker"]
    cat_map: dict[str, str] = nguong.get("nhom_ma", {})
    default_budget = float(nguong.get("risk_per_trade_usd", 20.0))
    sym_budgets: dict[str, float] = {k: float(v) for k, v in nguong.get("risk_per_trade_usd_by_symbol", {}).items()}

    prev_matrix_raw = {}
    sm_path = ROOT / "config" / "strategy_matrix.json"
    if sm_path.exists():
        prev_matrix_raw = json.loads(sm_path.read_text(encoding="utf-8-sig"))
    prev_meta = prev_matrix_raw.get("symbols_meta", {})

    mt5_ok = bool(mt5.initialize())
    if mt5_ok:
        acc = mt5.account_info()
        if acc is None or acc.trade_mode != mt5.ACCOUNT_TRADE_MODE_DEMO:
            mt5.shutdown()
            raise SystemExit("FAIL-CLOSED: Từ chối chạy kiểm toán vì MT5 không ở chế độ DEMO!")

    typical_spr = {
        "XAUUSD": 0.20, "XAGUSD": 0.025, "USOIL": 0.018, "BTCUSD": 12.0, "ETHUSD": 1.2,
        "EURUSD": 0.00010, "GBPUSD": 0.00014, "USDJPY": 0.014, "AUDUSD": 0.00012,
        "USDCAD": 0.00018, "EURJPY": 0.022, "GBPJPY": 0.030, "EURGBP": 0.00016,
        "AUDJPY": 0.022, "CADJPY": 0.025, "CHFJPY": 0.028, "GBPAUD": 0.00032,
    }

    data_dir = ROOT / "data"
    data_dir.mkdir(exist_ok=True)
    specs_out: dict[str, Any] = dict(prev_meta)
    feeds: dict[str, dict[str, pd.DataFrame]] = {"H4": {}, "D1": {}}

    try:
        # 1. Nạp dữ liệu 8 năm H4 + D1 thật cho 17 mã (MT5 Demo -> cache CSV)
        for sym, b_sym in broker_map.items():
            cat = cat_map.get(sym, "FX")
            info = None
            tick = None
            if mt5_ok:
                mt5.symbol_select(b_sym, True)
                info = mt5.symbol_info(b_sym)
                tick = mt5.symbol_info_tick(b_sym)

            if info is not None and tick is not None:
                live_spr = float(tick.ask - tick.bid)
                spr = min(live_spr, typical_spr.get(sym, live_spr) * 1.5)
                specs_out[sym] = {
                    "broker": b_sym,
                    "category": cat,
                    "digits": int(info.digits),
                    "contract_size": float(info.trade_contract_size),
                    "spread_used": round(spr, int(info.digits)),
                    "swap_long": float(info.swap_long),
                    "swap_short": float(info.swap_short),
                    "volume_min": float(info.volume_min),
                    "point": float(info.point),
                    "tick_size": float(info.trade_tick_size),
                    "tick_val_loss": float(info.trade_tick_value_loss),
                }
            elif sym in specs_out:
                specs_out[sym].setdefault("point", 10 ** (-int(specs_out[sym].get("digits", 5))))
                specs_out[sym].setdefault("tick_size", specs_out[sym]["point"])
                specs_out[sym].setdefault("tick_val_loss", specs_out[sym]["point"] * specs_out[sym].get("contract_size", 100000.0))

            for tf_name, count in (("H4", 15000), ("D1", 2600)):
                df = None
                if mt5_ok:
                    tf_const = mt5.TIMEFRAME_H4 if tf_name == "H4" else mt5.TIMEFRAME_D1
                    rates = mt5.copy_rates_from_pos(b_sym, tf_const, 1, count)
                    if rates is not None and len(rates) >= 400:
                        df = pd.DataFrame(rates)
                        df["time_utc"] = pd.to_datetime(df["time"], unit="s", utc=True)
                        df = df.set_index("time_utc")[["open", "high", "low", "close", "tick_volume"]]
                        df.to_csv(data_dir / f"{sym.lower()}_{tf_name.lower()}_exness_8y.csv")
                if df is None:
                    csv_p = data_dir / f"{sym.lower()}_{tf_name.lower()}_exness_8y.csv"
                    if csv_p.exists():
                        df = pd.read_csv(csv_p, parse_dates=["time_utc"]).set_index("time_utc")
                if df is not None and len(df) >= 400:
                    feeds[tf_name][sym] = df
            print(f"[DATA] {sym:7s} | H4={len(feeds['H4'].get(sym, []))} | D1={len(feeds['D1'].get(sym, []))}", flush=True)
    finally:
        if mt5_ok:
            mt5.shutdown()

    missing = [s for s in broker_map if s not in feeds["H4"] or s not in feeds["D1"]]
    if missing:
        raise SystemExit(f"RE-PLAN REQUIRED: Thiếu dữ liệu lịch sử H4/D1 cho các mã: {missing}")

    # 2. Quét toàn bộ tổ hợp v3 trên 17 mã
    all_rows: list[dict[str, Any]] = []
    meta_trade_pool: list[dict[str, Any]] = []

    for sym in broker_map:
        sp_meta = specs_out[sym]
        spr = float(sp_meta["spread_used"])
        point = float(sp_meta.get("point", 10 ** (-int(sp_meta.get("digits", 5)))))
        tick_size = float(sp_meta.get("tick_size", point))
        tick_val_loss = float(sp_meta.get("tick_val_loss", point * float(sp_meta["contract_size"])))
        vol_min = float(sp_meta.get("volume_min", 0.01))
        swap_long = float(sp_meta.get("swap_long", 0.0))
        swap_short = float(sp_meta.get("swap_short", 0.0))
        budget = sym_budgets.get(sym, default_budget)

        df_d1_sym = feeds["D1"][sym]

        for tf_name in ("H4", "D1"):
            df = feeds[tf_name][sym]
            c_s = df["close"].astype(float)
            feat_ctx = {
                "er20": suite.kaufman_er(c_s, 20).values,
                "adx14": suite._adx(df, 14).values,
                "rsi5": suite._rsi(c_s, 5).values,
                "atr_pct": (suite._atr(df, 14) / c_s.replace(0.0, np.nan)).fillna(0.0).values,
            }

            strats_to_run = list(suite.MULTI_TF_SCANNER_REGISTRY.keys())
            if sym in pair_zscore_suite.PAIR_BASKETS:
                strats_to_run.append("pair_zscore")

            for sname in strats_to_run:
                if tf_name == "D1" and sname == "session_break_h4":
                    continue

                if sname == "pair_zscore":
                    peer_sym = pair_zscore_suite.PAIR_BASKETS[sym]
                    peer_df = feeds[tf_name].get(peer_sym)
                    raw_sig = pair_zscore_suite.pair_zscore_signals(df, peer_df)
                else:
                    raw_sig = suite.MULTI_TF_SCANNER_REGISTRY[sname](df)

                if tf_name == "D1":
                    filter_variants = [(False, False), (False, True)]
                else:
                    if sname in suite.TREND_BREAKOUT_STRATEGIES:
                        filter_variants = [(False, False), (True, False), (True, True)]
                    else:
                        filter_variants = [(False, False), (False, True)]

                if sname in suite.MEAN_REVERSION_STRATEGIES:
                    exit_modes = ("mean_revert_mid", "be_2r")
                else:
                    exit_modes = ("be_2r", "day_trail", "partial_tp_1r")

                for h4_align, er_flt in filter_variants:
                    sig_df = raw_sig
                    if tf_name == "H4" and h4_align:
                        sig_df = suite.align_h4_signals_with_d1(sig_df, df_d1_sym, sname)
                    if er_flt:
                        sig_df = suite.apply_er_regime_filter(sig_df, df, sname)

                    for emode in exit_modes:
                        tr1 = _simulate_run_v3(
                            df, sig_df, spr, point, tick_size, tick_val_loss, vol_min,
                            swap_long, swap_short, budget_usd=budget, exit_mode=emode,
                            tf_name=tf_name, strategy_name=sname, cost_mult=1.0, feat_ctx=feat_ctx,
                        )
                        tr2 = _simulate_run_v3(
                            df, sig_df, spr, point, tick_size, tick_val_loss, vol_min,
                            swap_long, swap_short, budget_usd=budget, exit_mode=emode,
                            tf_name=tf_name, strategy_name=sname, cost_mult=2.0, feat_ctx=None,
                        )
                        tr_is = [t for t in tr1 if t["entry_date"] < "2024-01-01"]
                        tr_oos = [t for t in tr1 if t["entry_date"] >= "2024-01-01"]

                        s1, s2, sis, soos = _summarize(tr1), _summarize(tr2), _summarize(tr_is), _summarize(tr_oos)
                        min_n = 28 if tf_name == "H4" else 18
                        passed = (
                            s1["n"] >= min_n
                            and s1["total_r"] >= 4.0
                            and s1["pf"] >= 1.15
                            and s2["exp_r"] > 0.0
                            and sis["total_r"] > 0.0
                            and soos["total_r"] > 0.0
                        )
                        fits_budget = s1["med_minlot_usd"] <= budget
                        is_v3_feature = (
                            sname in ("connors_rsi2_pullback", "pair_zscore")
                            or emode in ("partial_tp_1r", "mean_revert_mid")
                            or h4_align
                            or er_flt
                        )
                        all_rows.append({
                            "symbol": sym,
                            "timeframe": tf_name,
                            "strategy": sname,
                            "exit_mode": emode,
                            "h4_d1_aligned": h4_align,
                            "er_filtered": er_flt,
                            "is_v3_feature": is_v3_feature,
                            "family": "MR_PAIR" if sname in suite.MEAN_REVERSION_STRATEGIES else "TREND_BREAK",
                            "passed": passed,
                            "fits_budget": fits_budget,
                            "budget_usd": budget,
                            "med_minlot_usd": s1["med_minlot_usd"],
                            "n": s1["n"],
                            "trades_per_yr": round(s1["n"] / 8.0, 1),
                            "total_r": s1["total_r"],
                            "exp_r": s1["exp_r"],
                            "pf": s1["pf"],
                            "wr": s1["wr"],
                            "mdd_r": s1["mdd_r"],
                            "exp_2x": s2["exp_r"],
                            "is_r": sis["total_r"],
                            "oos_r": soos["total_r"],
                            "oos_wr": soos["wr"],
                        })
                        if passed and (not is_v3_feature or sname in ("connors_rsi2_pullback", "pair_zscore") or emode in ("partial_tp_1r", "mean_revert_mid")):
                            meta_trade_pool.extend(tr1)
        print(f"[AUDITED v3] {sym:7s}", flush=True)

    res_df = pd.DataFrame(all_rows)
    res_df.to_csv(ROOT / "reports" / "exness_v3_17sym_audit.csv", index=False)

    passed_v3 = res_df[res_df["passed"]].sort_values(["pf", "total_r"], ascending=False)
    active_syms = sorted(passed_v3["symbol"].unique().tolist())

    # Đọc v2 để đối chiếu công bằng trên đúng 17 mã
    v2_df = pd.read_csv(ROOT / "reports" / "exness_v2_24sym_audit.csv")
    v2_17 = v2_df[v2_df["symbol"].isin(broker_map.keys()) & (v2_df["passed"] == True)]

    # Xây dựng ma trận chọn lọc tối ưu v3 (ưu tiên đa dạng họ + không trùng (tf, strategy))
    matrix: dict[str, list[dict[str, Any]]] = {}
    selected_rows: list[pd.Series] = []
    for sym in broker_map:
        sub = passed_v3[passed_v3["symbol"] == sym]
        picked: list[dict[str, Any]] = []
        seen_tf_strat: set[tuple[str, str]] = set()
        # Ưu tiên giữ cả top-1 Trend/Breakout và top-1 MR/Pair nếu đều PASS, rồi mở rộng thêm các tổ hợp mạnh khác
        for fam in ("TREND_BREAK", "MR_PAIR"):
            fam_sub = sub[sub["family"] == fam]
            if not fam_sub.empty:
                r = fam_sub.iloc[0]
                key = (str(r["timeframe"]), str(r["strategy"]))
                if key not in seen_tf_strat:
                    seen_tf_strat.add(key)
                    selected_rows.append(r)
                    picked.append({
                        "timeframe": str(r["timeframe"]),
                        "strategy": str(r["strategy"]),
                        "exit_mode": str(r["exit_mode"]),
                        "h4_d1_aligned": bool(r["h4_d1_aligned"]),
                        "er_filtered": bool(r["er_filtered"]),
                        "pf": float(r["pf"]),
                        "wr": float(r["wr"]),
                        "total_r": float(r["total_r"]),
                        "is_r": float(r["is_r"]),
                        "oos_r": float(r["oos_r"]),
                        "n": int(r["n"]),
                        "trades_per_yr": float(r["trades_per_yr"]),
                        "med_minlot_usd": float(r["med_minlot_usd"]),
                        "fits_budget": bool(r["fits_budget"]),
                    })
        for _, r in sub.iterrows():
            key = (str(r["timeframe"]), str(r["strategy"]))
            if key not in seen_tf_strat:
                seen_tf_strat.add(key)
                selected_rows.append(r)
                picked.append({
                    "timeframe": str(r["timeframe"]),
                    "strategy": str(r["strategy"]),
                    "exit_mode": str(r["exit_mode"]),
                    "h4_d1_aligned": bool(r["h4_d1_aligned"]),
                    "er_filtered": bool(r["er_filtered"]),
                    "pf": float(r["pf"]),
                    "wr": float(r["wr"]),
                    "total_r": float(r["total_r"]),
                    "is_r": float(r["is_r"]),
                    "oos_r": float(r["oos_r"]),
                    "n": int(r["n"]),
                    "trades_per_yr": float(r["trades_per_yr"]),
                    "med_minlot_usd": float(r["med_minlot_usd"]),
                    "fits_budget": bool(r["fits_budget"]),
                })
        matrix[sym] = picked

    # Giữ nguyên khóa [] cho 7 mã không đạt chuẩn để bảo toàn test_strategy_matrix_locks_unproven_symbols
    for lsym in LOCKED_7_SYMBOLS:
        matrix[lsym] = []

    meta_bench = _meta_labeling_benchmark(meta_trade_pool)

    # Xuất số liệu v2 vs v3
    mr_v2_cnt = int((v2_17["strategy"] == "adx_rsi_reversion").sum()) if not v2_17.empty else 0
    mr_v3_cnt = int((passed_v3["family"] == "MR_PAIR").sum())
    v3_top1 = pd.DataFrame([matrix[s][0] for s in broker_map if matrix.get(s)])
    v2_top1_rows = []
    for s in broker_map:
        sub2 = v2_17[v2_17["symbol"] == s].sort_values(["pf", "total_r"], ascending=False)
        if not sub2.empty:
            v2_top1_rows.append(sub2.iloc[0])
    v2_top1 = pd.DataFrame(v2_top1_rows)

    can_promote_matrix = len(active_syms) >= 14 and len(passed_v3) >= len(v2_17)
    if can_promote_matrix:
        clean_specs_out = {
            k: {sk: sv for sk, sv in v.items() if sk not in ("point", "tick_size", "tick_val_loss")}
            for k, v in specs_out.items()
        }
        sm_path.write_text(
            json.dumps(
                {
                    "version": "3.0.0",
                    "generated_from": "Exness MT5 Demo 8-year real H4+D1 history (17 audited symbols, v3 multi-family + partial/MR + H4-D1 align + ER)",
                    "symbols_meta": clean_specs_out,
                    "approved_matrix": matrix,
                },
                ensure_ascii=False,
                indent=2,
            ) + "\n",
            encoding="utf-8",
        )

    # Tạo báo cáo Markdown so sánh v2 vs v3
    md = [
        "# Báo cáo Kiểm toán Hệ thống v3 — Đợt 1 (17 mã × H4/D1 × 8 năm Exness thật)",
        "",
        "## 1. Bảng đối chiếu Tổng quan: v2 vs v3 (trên cùng 17 mã đạt chuẩn)",
        "",
        "| Chỉ số | Bản v2 (trên 17 mã) | Bản v3 (Đợt 1) | Thay đổi |",
        "| :--- | :---: | :---: | :---: |",
        f"| Số mã ĐẠT CHUẨN mở quét | `{v2_17['symbol'].nunique()} / 17` | `{len(active_syms)} / 17` | `{len(active_syms) - v2_17['symbol'].nunique():+d}` |",
        f"| Tổng tổ hợp ĐẠT CHUẨN (`IS>0 & OOS>0 & 2×phí>0 & PF>=1.15`) | `{len(v2_17)}` | `{len(passed_v3)}` | `{len(passed_v3) - len(v2_17):+d}` |",
        f"| Tổ hợp Mean-Reversion / Pair Trading đạt chuẩn | `{mr_v2_cnt}` | `{mr_v3_cnt}` | `{mr_v3_cnt - mr_v2_cnt:+d}` |",
        f"| Win Rate trung bình (toàn bộ tổ hợp ĐẠT) | `{v2_17['wr'].mean():.2f}%` | `{passed_v3['wr'].mean():.2f}%` | `{passed_v3['wr'].mean() - v2_17['wr'].mean():+.2f}%` |",
        f"| Win Rate trung bình (Top-1 mỗi mã) | `{v2_top1['wr'].mean():.2f}%` | `{v3_top1['wr'].mean():.2f}%` | `{v3_top1['wr'].mean() - v2_top1['wr'].mean():+.2f}%` |",
        f"| Profit Factor trung bình (toàn bộ tổ hợp ĐẠT) | `{v2_17['pf'].mean():.2f}` | `{passed_v3['pf'].mean():.2f}` | `{passed_v3['pf'].mean() - v2_17['pf'].mean():+.2f}` |",
        f"| Profit Factor trung bình (Top-1 mỗi mã) | `{v2_top1['pf'].mean():.2f}` | `{v3_top1['pf'].mean():.2f}` | `{v3_top1['pf'].mean() - v2_top1['pf'].mean():+.2f}` |",
        f"| Tổ hợp vừa ngân sách SL (`$20`, Vàng `$40`) | `{int(v2_17['fits_20usd'].sum())}` | `{int(passed_v3['fits_budget'].sum())}` | `{int(passed_v3['fits_budget'].sum()) - int(v2_17['fits_20usd'].sum()):+d}` |",
        "",
        "## 2. Thống kê theo Chiến lược & Cơ chế Thoát v3 (các tổ hợp ĐẠT CHUẨN)",
        "",
        "| Chiến lược | Exit Mode | Số tổ hợp ĐẠT | WR TB (%) | PF TB | Tổng R TB | OOS R TB |",
        "| :--- | :--- | :---: | :---: | :---: | :---: | :---: |",
    ]
    grp = passed_v3.groupby(["strategy", "exit_mode"]).agg(
        cnt=("symbol", "count"),
        wr=("wr", "mean"),
        pf=("pf", "mean"),
        tot_r=("total_r", "mean"),
        oos_r=("oos_r", "mean"),
    ).reset_index().sort_values(["pf", "wr"], ascending=False)
    for _, g in grp.iterrows():
        md.append(
            f"| `{g['strategy']}` | `{g['exit_mode']}` | `{int(g['cnt'])}` | `{g['wr']:.1f}%` | `{g['pf']:.2f}` | `{g['tot_r']:+.1f}R` | `{g['oos_r']:+.1f}R` |"
        )

    md += [
        "",
        "## 3. Top-1 Tổ hợp Mạnh nhất cho từng mã trong 17 mã (v3)",
        "",
        "| Mã | Khung | Chiến lược | Exit | Lọc v3 | n (/năm) | WR (%) | PF | Tổng R | OOS R | MinLot $ |",
        "| :--- | :---: | :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for sym in broker_map:
        lst = matrix.get(sym, [])
        if not lst:
            md.append(f"| **{sym}** | — | *KHÓA (0 đạt)* | — | — | — | — | — | — | — | — |")
            continue
        top = lst[0]
        flt_txt = []
        if top["h4_d1_aligned"]:
            flt_txt.append("H4=D1")
        if top["er_filtered"]:
            flt_txt.append("ER20")
        flt_s = "+".join(flt_txt) if flt_txt else "Chuẩn"
        md.append(
            f"| **{sym}** | **{top['timeframe']}** | `{top['strategy']}` | `{top['exit_mode']}` | {flt_s} | "
            f"{top['n']} ({top['trades_per_yr']}/y) | {top['wr']:.1f}% | {top['pf']:.2f} | {top['total_r']:+.1f}R | "
            f"{top['oos_r']:+.1f}R | `${top['med_minlot_usd']:.2f}` |"
        )

    md += ["", "## 4. Benchmark Walk-Forward Meta-Labeling (Fit IS < 2024 -> Chấm độc lập OOS >= 2024)", ""]
    if meta_bench.get("ok"):
        md += [
            "| Ngưỡng lọc Meta-Model | Số lệnh OOS | OOS Win Rate | OOS PF | OOS Tổng R |",
            "| :--- | :---: | :---: | :---: | :---: |",
        ]
        for k, label in (
            ("base_oos", "Không lọc (Baseline OOS)"),
            ("thr_0.40", "Lọc Logistic P(win) >= 0.40"),
            ("thr_0.45", "Lọc Logistic P(win) >= 0.45"),
            ("thr_0.50", "Lọc Logistic P(win) >= 0.50"),
        ):
            b = meta_bench[k]
            md.append(f"| {label} | `{b['n']}` | `{b['wr']:.1f}%` | `{b['pf']:.2f}` | `{b['total_r']:+.1f}R` |")
    else:
        md.append(f"- Không chạy được benchmark Meta-Labeling: {meta_bench.get('reason')}")

    md += [
        "",
        f"- **Cập nhật `config/strategy_matrix.json` v3.0.0:** `{'ĐÃ CẬP NHẬT' if can_promote_matrix else 'GIỮ NGUYÊN BẢN CŨ (CẦN REVIEW)'}`",
    ]
    (ROOT / "reports" / "exness_v3_17sym_audit.md").write_text("\n".join(md) + "\n", encoding="utf-8")

    print("\n=== TONG KET KIEM TOAN v3 (DOT 1 - 17 MA) ===", flush=True)
    print(f"Active symbols: {len(active_syms)}/17 | Passed combos: {len(passed_v3)} (v2: {len(v2_17)})", flush=True)
    print(f"Avg WR passed: {passed_v3['wr'].mean():.2f}% (v2: {v2_17['wr'].mean():.2f}%) | Avg PF: {passed_v3['pf'].mean():.2f} (v2: {v2_17['pf'].mean():.2f})", flush=True)
    print(f"MR/Pair combos passed: {mr_v3_cnt} (v2: {mr_v2_cnt}) | Promoted strategy_matrix v3: {can_promote_matrix}", flush=True)


if __name__ == "__main__":
    main()
