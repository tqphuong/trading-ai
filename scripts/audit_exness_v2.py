"""Kiểm toán Thực nghiệm 8 năm (2018-2026) v2 — ĐA KHUNG (H4 + D1) × ĐA HỌ CHIẾN LƯỢC × 24 MÃ EXNESS THẬT.

Điểm nâng cấp cốt lõi so với v1:
- Quét 24 mã thanh khoản cao (3 Kim loại/Năng lượng + 2 Crypto + 6 FX Nhóm 1 + 13 FX Nhóm 2/Chéo).
- Test song khung H4 (9.600–12.800 nến) & D1 (2.400–2.600 nến) trên dữ liệu thật Exness MT5.
- Tính swap chính xác theo số lần QUA ĐÊM UTC thật (`dates[j].date() > dates[j-1].date()`, Thứ Tư ×3), không cộng nhầm trên từng cây H4!
- Đo luôn `min_lot_risk_usd` (rủi ro ở `0.01 lot` nhỏ nhất) để kiểm khả năng đánh với **SL cố định $20 / vốn sàn $500**.
- Chuẩn ĐẠT chống overfit: n >= 24 (H4) / >= 18 (D1), Tổng R >= +4R, PF >= 1.15, Chịu 2× phí > 0, CẢ IS (<2024) & OOS (2024–2026) đều dương!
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

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from strategies import multi_tf_suite as suite

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass


ALL_24_SYMBOLS = {
    "XAUUSD": ("XAUUSDm", "Hàng hóa/Crypto"),
    "XAGUSD": ("XAGUSDm", "Hàng hóa/Crypto"),
    "USOIL": ("USOILm", "Hàng hóa/Crypto"),
    "BTCUSD": ("BTCUSDm", "Hàng hóa/Crypto"),
    "ETHUSD": ("ETHUSDm", "Hàng hóa/Crypto"),
    "EURUSD": ("EURUSDm", "FX Nhóm 1"),
    "GBPUSD": ("GBPUSDm", "FX Nhóm 1"),
    "USDJPY": ("USDJPYm", "FX Nhóm 1"),
    "USDCHF": ("USDCHFm", "FX Nhóm 1"),
    "AUDUSD": ("AUDUSDm", "FX Nhóm 1"),
    "USDCAD": ("USDCADm", "FX Nhóm 1"),
    "NZDUSD": ("NZDUSDm", "FX Nhóm 2"),
    "EURJPY": ("EURJPYm", "FX Nhóm 2"),
    "GBPJPY": ("GBPJPYm", "FX Nhóm 2"),
    "EURGBP": ("EURGBPm", "FX Nhóm 2"),
    "AUDJPY": ("AUDJPYm", "FX Nhóm 2"),
    "EURAUD": ("EURAUDm", "FX Nhóm 2"),
    "CADJPY": ("CADJPYm", "FX Nhóm 2"),
    "CHFJPY": ("CHFJPYm", "FX Nhóm 2"),
    "GBPAUD": ("GBPAUDm", "FX Nhóm 2"),
    "EURCAD": ("EURCADm", "FX Nhóm 2"),
    "AUDCAD": ("AUDCADm", "FX Nhóm 2"),
    "NZDJPY": ("NZDJPYm", "FX Nhóm 2"),
    "AUDNZD": ("AUDNZDm", "FX Nhóm 2"),
}


def _simulate_run(
    ohlc: pd.DataFrame,
    sig_df: pd.DataFrame,
    spread_price: float,
    point: float,
    tick_size: float,
    tick_val_loss: float,
    vol_min: float,
    swap_long_pts: float,
    swap_short_pts: float,
    exit_mode: str = "be_2r",
    cost_mult: float = 1.0,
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

    eff_spread = max(0.0, spread_price) * cost_mult
    slip = 0.25 * eff_spread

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
            tp = entry + (5.0 if exit_mode == "day_trail" else tp_ratio) * r_init
        else:
            entry = raw_open - slip
            sl = sig_sl + eff_spread
            if sl <= entry + 0.1 * r_dist_sig:
                i += 1
                continue
            r_init = sl - entry
            tp_ratio = abs(sig_close - sig_tp) / r_dist_sig
            tp = entry - (5.0 if exit_mode == "day_trail" else tp_ratio) * r_init

        cur_sl = sl
        be_done = False
        exit_idx = n - 1
        exit_price = float(closes[-1])
        swap_days = 0

        for j in range(entry_idx, n):
            hi, lo, cl = float(highs[j]), float(lows[j]), float(closes[j])
            atr_j = float(atrs[j]) if not pd.isna(atrs[j]) else r_init * 0.5

            # Chỉ tính swap khi thực sự bước qua ngày UTC mới (chuẩn cả cho H4 lẫn D1!)
            if j > entry_idx and dates[j].date() > dates[j - 1].date():
                swap_days += 3 if dates[j - 1].weekday() == 2 else 1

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

        raw_pnl = (exit_price - entry) if side == "BUY" else (entry - exit_price)
        swap_pts = swap_long_pts if side == "BUY" else swap_short_pts
        swap_price = swap_pts * point * swap_days * cost_mult
        net_r = (raw_pnl + swap_price) / r_init
        min_lot_risk_usd = (r_init / tick_size) * tick_val_loss * vol_min if tick_size > 0 else 999.0

        trades.append({
            "entry_date": str(dates[entry_idx])[:10],
            "r_net": round(net_r, 4),
            "min_lot_risk_usd": round(min_lot_risk_usd, 2),
        })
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


def main() -> None:
    if not mt5.initialize():
        raise SystemExit(f"Không kết nối được MT5: {mt5.last_error()}")

    typical_spr = {
        "XAUUSD": 0.20, "XAGUSD": 0.025, "USOIL": 0.018, "BTCUSD": 12.0, "ETHUSD": 1.2,
        "EURUSD": 0.00010, "GBPUSD": 0.00014, "USDJPY": 0.014, "USDCHF": 0.00016,
        "AUDUSD": 0.00012, "USDCAD": 0.00018, "NZDUSD": 0.00018, "EURJPY": 0.022,
        "GBPJPY": 0.030, "EURGBP": 0.00016, "AUDJPY": 0.022, "EURAUD": 0.00025,
        "CADJPY": 0.025, "CHFJPY": 0.028, "GBPAUD": 0.00032, "EURCAD": 0.00025,
        "AUDCAD": 0.00022, "NZDJPY": 0.025, "AUDNZD": 0.00022,
    }

    all_rows: list[dict[str, Any]] = []
    specs_out: dict[str, Any] = {}
    data_dir = ROOT / "data"
    data_dir.mkdir(exist_ok=True)

    try:
        for sym, (b_sym, cat) in ALL_24_SYMBOLS.items():
            mt5.symbol_select(b_sym, True)
            info = mt5.symbol_info(b_sym)
            tick = mt5.symbol_info_tick(b_sym)
            if info is None or tick is None:
                print(f"[SKIP] {sym}: không đọc được symbol_info/tick", flush=True)
                continue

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
            }

            for tf_name, tf_const, count in (("H4", mt5.TIMEFRAME_H4, 15000), ("D1", mt5.TIMEFRAME_D1, 2600)):
                rates = mt5.copy_rates_from_pos(b_sym, tf_const, 1, count)
                if rates is None or len(rates) < 400:
                    continue
                df = pd.DataFrame(rates)
                df["time_utc"] = pd.to_datetime(df["time"], unit="s", utc=True)
                df = df.set_index("time_utc")[["open", "high", "low", "close", "tick_volume"]]
                if tf_name == "H4":
                    df.to_csv(data_dir / f"{sym.lower()}_h4_exness_8y.csv")

                for sname, sfn in suite.MULTI_TF_SCANNER_REGISTRY.items():
                    if tf_name == "D1" and sname == "session_break_h4":
                        continue
                    sig_df = sfn(df)
                    for emode in ("be_2r", "day_trail"):
                        # Mean reversion không dùng day_trail quá dài (chốt chuẩn tại TP 2R hoặc BE)
                        if sname == "adx_rsi_reversion" and emode == "day_trail":
                            continue
                        tr1 = _simulate_run(
                            df, sig_df, spr, info.point, info.trade_tick_size, info.trade_tick_value_loss,
                            info.volume_min, info.swap_long, info.swap_short, exit_mode=emode, cost_mult=1.0
                        )
                        tr2 = _simulate_run(
                            df, sig_df, spr, info.point, info.trade_tick_size, info.trade_tick_value_loss,
                            info.volume_min, info.swap_long, info.swap_short, exit_mode=emode, cost_mult=2.0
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
                        fits_20 = s1["med_minlot_usd"] <= 20.0
                        all_rows.append({
                            "symbol": sym,
                            "timeframe": tf_name,
                            "strategy": sname,
                            "exit_mode": emode,
                            "passed": passed,
                            "fits_20usd": fits_20,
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
                        })
            print(f"[DONE] {sym:7s} | spr={spr:.5f} | cs={info.trade_contract_size:g}", flush=True)
    finally:
        mt5.shutdown()

    res_df = pd.DataFrame(all_rows)
    res_df.to_csv(ROOT / "reports" / "exness_v2_24sym_audit.csv", index=False)

    passed_df = res_df[res_df["passed"]].sort_values(["pf", "total_r"], ascending=False)
    passed_20 = passed_df[passed_df["fits_20usd"]]

    # Lập config/strategy_matrix.json chuẩn đa-khung H4 + D1 (mỗi mã chọn tối đa 2 rule tốt nhất từ H4 & D1 không trùng họ)
    matrix: dict[str, list[dict[str, Any]]] = {}
    for sym in ALL_24_SYMBOLS:
        sub = passed_df[passed_df["symbol"] == sym]
        picked: list[dict[str, Any]] = []
        seen_tf_strat: set[tuple[str, str]] = set()
        for _, r in sub.iterrows():
            key = (str(r["timeframe"]), str(r["strategy"]))
            if key not in seen_tf_strat:
                seen_tf_strat.add(key)
                picked.append({
                    "timeframe": str(r["timeframe"]),
                    "strategy": str(r["strategy"]),
                    "exit_mode": str(r["exit_mode"]),
                    "pf": float(r["pf"]),
                    "total_r": float(r["total_r"]),
                    "is_r": float(r["is_r"]),
                    "oos_r": float(r["oos_r"]),
                    "n": int(r["n"]),
                    "trades_per_yr": float(r["trades_per_yr"]),
                    "med_minlot_usd": float(r["med_minlot_usd"]),
                    "fits_20usd": bool(r["fits_20usd"]),
                })
        matrix[sym] = picked

    (ROOT / "config" / "strategy_matrix.json").write_text(
        json.dumps(
            {
                "version": "2.0.0",
                "generated_from": "Exness MT5 Demo 8-year real H4+D1 history (24 symbols, 4 strategy families, IS+OOS+2x cost)",
                "symbols_meta": specs_out,
                "approved_matrix": matrix,
            },
            ensure_ascii=False,
            indent=2,
        ) + "\n",
        encoding="utf-8",
    )

    # Báo cáo Markdown
    active_syms = [s for s, lst in matrix.items() if lst]
    est_trades_yr = sum(lst[0]["trades_per_yr"] for lst in matrix.values() if lst)
    md = [
        "# Báo cáo Kiểm toán Hệ thống v2 (24 mã × H4/D1 × 4 Họ Chiến lược trên 8 năm Exness thật)",
        "",
        f"- **Tổng lượt chạy:** `{len(res_df)}` | **Tổ hợp ĐẠT CHUẨN (IS>0 & OOS>0 & 2× phí >0 & PF>=1.15):** `{len(passed_df)}`",
        f"- **Số mã ĐẠT CHUẨN mở quét:** `{len(active_syms)} / {len(ALL_24_SYMBOLS)}` mã | **Vừa túi SL cố định $20:** `{len(passed_20)}` tổ hợp",
        f"- **Tần suất dự kiến (top-1 mỗi mã):** `{est_trades_yr:.1f}` lệnh/năm (`~{est_trades_yr/52:.1f}` lệnh/tuần)",
        "",
        "## Xếp hạng Top Tổ hợp Mạnh nhất (H4 + D1)",
        "",
        "| Mã | Khung | Chiến lược | Exit | n (/năm) | Tổng R | PF | IS R | OOS R | MinLot SL $ | Đạt $20? |",
        "| :--- | :---: | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for _, r in passed_df.head(40).iterrows():
        ok20 = "OK" if r["fits_20usd"] else f"Cần >=${r['med_minlot_usd']:.0f}"
        md.append(
            f"| **{r['symbol']}** | **{r['timeframe']}** | `{r['strategy']}` | `{r['exit_mode']}` | "
            f"{r['n']} ({r['trades_per_yr']}/y) | {r['total_r']:+.1f}R | {r['pf']:.2f} | {r['is_r']:+.1f}R | "
            f"{r['oos_r']:+.1f}R | `${r['med_minlot_usd']:.2f}` | {ok20} |"
        )
    (ROOT / "reports" / "exness_v2_24sym_audit.md").write_text("\n".join(md) + "\n", encoding="utf-8")

    print("\n=== TONG KET KIEM TOAN v2 (H4 + D1 x 24 MA x 4 HO CHIEN LUOC) ===", flush=True)
    print(f"Total runs: {len(res_df)} | PASSED: {len(passed_df)} | Active symbols: {len(active_syms)}/24 | Est trades/wk: {est_trades_yr/52:.2f}", flush=True)
    for sym in ALL_24_SYMBOLS:
        lst = matrix.get(sym, [])
        if lst:
            top = lst[0]
            print(f"[PASS] {sym:7s} ({len(lst):2d} sets) | best={top['timeframe']} {top['strategy']:21s} ({top['exit_mode']}) | n={top['n']} | R={top['total_r']:+5.1f} | PF={top['pf']:.2f} | minLot=${top['med_minlot_usd']:.1f}", flush=True)
        else:
            print(f"[LOCK] {sym:7s} (0 sets passed both IS & OOS)", flush=True)


if __name__ == "__main__":
    main()
