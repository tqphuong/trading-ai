"""Kiểm toán Thực nghiệm 8 năm (2018-2026) trên dữ liệu D1 THẬT của Exness MT5 Demo cho toàn bộ 15 mã.

Nguyên tắc chống ảo giác Trade Lab:
- Dữ liệu: 100% nến D1 ĐÃ ĐÓNG thật từ Exness MT5 Demo (`copy_rates_from_pos(sym, D1, 1, 2600)`).
- Khớp lệnh: Tín hiệu trên nến đóng [i] -> vào tại giá OPEN nến [i+1] + trừ spread thật Exness (không look-ahead!).
- Thứ tự chạm trong nến: Bảo thủ tuyệt đối (nếu cùng 1 cây nến chạm cả SL và TP/BE -> luôn tính chạm SL trước!).
- Chi phí thật: Spread thật Exness + trượt giá 0.5×spread + Swap qua đêm thật (`swap_long` / `swap_short`, Thứ Tư ×3!).
- Chia IS (trước 2024-01-01) và OOS (từ 2024-01-01 đến 2026-11) để chống overfitting!
- So sánh đủ 3 luật thoát: `fixed_3r`, `be_2r`, `day_trail`.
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

from strategies import proven_d1_suite as strat

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass


def _simulate_single_run(
    ohlc: pd.DataFrame,
    sig_df: pd.DataFrame,
    spread_price: float,
    point: float,
    swap_long_pts: float,
    swap_short_pts: float,
    exit_mode: str = "be_2r",
    cost_mult: float = 1.0,
) -> list[dict[str, Any]]:
    """Mô phỏng giao dịch D1 thuần nhân quả trên 1 mã với phí spread + trượt giá + swap qua đêm (T4 ×3)."""
    trades: list[dict[str, Any]] = []
    n = len(ohlc)
    if n < 100:
        return trades

    opens = ohlc["open"].values
    highs = ohlc["high"].values
    lows = ohlc["low"].values
    closes = ohlc["close"].values
    dates = ohlc.index
    sides = sig_df["side"].values
    sls = sig_df["sl"].values
    tps = sig_df["tp"].values
    atrs = sig_df["atr14"].values

    eff_spread = max(0.0, spread_price) * cost_mult
    slip = 0.25 * eff_spread  # đệm trượt giá mỗi chiều (tổng 2 chiều = 0.5×spread)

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

        # Vào lệnh tại OPEN của nến kế tiếp [i+1] (chống look-ahead 100%!)
        entry_idx = i + 1
        raw_open = float(opens[entry_idx])
        # Dịch SL/TP tương ứng nếu open gap nhẹ nhưng giữ đúng khoảng R ban đầu theo cấu trúc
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
            tp = entry + 3.0 * r_init if exit_mode != "day_trail" else entry + 5.0 * r_init
        else:
            entry = raw_open - slip
            sl = sig_sl + eff_spread
            if sl <= entry + 0.1 * r_dist_sig:
                i += 1
                continue
            r_init = sl - entry
            tp = entry - 3.0 * r_init if exit_mode != "day_trail" else entry - 5.0 * r_init

        cur_sl = sl
        be_done = False
        exit_idx = n - 1
        exit_price = float(closes[-1])
        exit_reason = "EOD"
        swap_days = 0

        for j in range(entry_idx, n):
            hi, lo, cl = float(highs[j]), float(lows[j]), float(closes[j])
            atr_j = float(atrs[j]) if not pd.isna(atrs[j]) else r_init * 0.5

            if j > entry_idx:
                # Thứ Tư (weekday == 2) tính swap ×3
                swap_days += 3 if dates[j].weekday() == 2 else 1

            # Kiểm tra chạm SL trước (bảo thủ: nếu cùng nến chạm SL và TP -> tính SL!)
            if side == "BUY":
                if lo <= cur_sl:
                    exit_idx = j
                    exit_price = min(float(opens[j]), cur_sl) - slip
                    exit_reason = "SL" if not be_done else "BE/TRAIL"
                    break
                if hi >= tp:
                    exit_idx = j
                    exit_price = tp - slip
                    exit_reason = "TP"
                    break
                # Quản lý lệnh cuối nến đóng [j] (thuần nhân quả cho nến [j+1] trở đi!)
                if exit_mode == "be_2r" and not be_done and (hi - entry) >= 2.0 * r_init:
                    # Chỉ dời BE khi giá đã đạt +2R (áp dụng cho nến kế tiếp nếu chưa chạm SL nến này)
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
                # Với lệnh SELL, SL/TP kích hoạt trên giá ASK ≈ price + eff_spread
                if (hi + eff_spread) >= cur_sl:
                    exit_idx = j
                    exit_price = max(float(opens[j]) + eff_spread, cur_sl) + slip
                    exit_reason = "SL" if not be_done else "BE/TRAIL"
                    break
                if (lo + eff_spread) <= tp:
                    exit_idx = j
                    exit_price = tp + slip
                    exit_reason = "TP"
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

        raw_pnl_price = (exit_price - entry) if side == "BUY" else (entry - exit_price)
        swap_pts = swap_long_pts if side == "BUY" else swap_short_pts
        swap_price = swap_pts * point * swap_days * cost_mult
        net_r = (raw_pnl_price + swap_price) / r_init

        trades.append({
            "entry_date": str(dates[entry_idx])[:10],
            "exit_date": str(dates[exit_idx])[:10],
            "side": side,
            "hold_days": exit_idx - entry_idx + 1,
            "r_net": round(net_r, 4),
            "reason": exit_reason,
        })
        i = exit_idx + 1

    return trades


def _summarize_trades(trades: list[dict[str, Any]]) -> dict[str, Any]:
    if not trades:
        return {"n": 0, "total_r": 0.0, "exp_r": 0.0, "pf": 0.0, "wr": 0.0, "mdd_r": 0.0}
    rs = np.array([t["r_net"] for t in trades], dtype=float)
    wins = rs[rs > 0]
    losses = rs[rs < 0]
    gross_win = float(wins.sum()) if len(wins) else 0.0
    gross_loss = abs(float(losses.sum())) if len(losses) else 0.0
    pf = gross_win / gross_loss if gross_loss > 1e-9 else (9.99 if gross_win > 0 else 0.0)
    eq = np.cumsum(rs)
    peak = np.maximum.accumulate(np.insert(eq, 0, 0.0))[1:]
    mdd_r = float((eq - peak).min()) if len(eq) else 0.0
    return {
        "n": len(rs),
        "total_r": round(float(rs.sum()), 2),
        "exp_r": round(float(rs.mean()), 3),
        "pf": round(min(pf, 9.99), 2),
        "wr": round(float((rs > 0).mean()) * 100.0, 1),
        "mdd_r": round(mdd_r, 2),
    }


def main() -> None:
    nguong = json.loads((ROOT / "config" / "nguong.json").read_text(encoding="utf-8-sig"))
    broker_map: dict[str, str] = nguong["ten_ma_broker"]
    data_dir = ROOT / "data"
    data_dir.mkdir(exist_ok=True)

    if not mt5.initialize():
        raise SystemExit(f"Không nối được MT5: {mt5.last_error()}")

    # Spread phiên giao dịch tiêu chuẩn Exness (vì cuối tuần spread giãn rộng tạm thời -> dùng min(live_spread, typical_cap))
    typical_spread_cap = {
        "XAUUSD": 0.25, "USOIL": 0.02, "BTCUSD": 18.0,
        "EURUSD": 0.00010, "GBPUSD": 0.00014, "USDJPY": 0.014,
        "USDCHF": 0.00016, "AUDUSD": 0.00012, "USDCAD": 0.00018,
        "NZDUSD": 0.00018, "EURJPY": 0.022, "GBPJPY": 0.030,
        "EURGBP": 0.00016, "AUDJPY": 0.022, "EURAUD": 0.00025,
    }

    rows: list[dict[str, Any]] = []
    meta_symbols: dict[str, Any] = {}

    try:
        for sym, b_sym in broker_map.items():
            mt5.symbol_select(b_sym, True)
            info = mt5.symbol_info(b_sym)
            tick = mt5.symbol_info_tick(b_sym)
            rates = mt5.copy_rates_from_pos(b_sym, mt5.TIMEFRAME_D1, 1, 2600)
            if info is None or rates is None or len(rates) < 300:
                print(f"[SKIP] {sym} ({b_sym}): thiếu dữ liệu ({0 if rates is None else len(rates)} nến)")
                continue

            df = pd.DataFrame(rates)
            df["time_utc"] = pd.to_datetime(df["time"], unit="s", utc=True)
            df = df.set_index("time_utc")[["open", "high", "low", "close", "tick_volume"]]
            df.to_csv(data_dir / f"{sym.lower()}_d1_exness_8y.csv")

            live_spr = float(tick.ask - tick.bid) if tick else typical_spread_cap.get(sym, info.point * 15)
            # Dùng min(live_spr, 1.5*typical) để không bị bóp méo bởi spread đóng cửa Thứ Bảy
            spr = min(live_spr, typical_spread_cap.get(sym, live_spr) * 1.5)
            meta_symbols[sym] = {
                "broker": b_sym,
                "bars": len(df),
                "from": str(df.index[0])[:10],
                "to": str(df.index[-1])[:10],
                "spread_used": round(spr, int(info.digits)),
                "swap_long": float(info.swap_long),
                "swap_short": float(info.swap_short),
            }

            for sname, sfn in strat.PROVEN_SCANNER_REGISTRY.items():
                sig_df = sfn(df)
                for emode in ("fixed_3r", "be_2r", "day_trail"):
                    tr_1x = _simulate_single_run(df, sig_df, spr, info.point, info.swap_long, info.swap_short, emode, cost_mult=1.0)
                    tr_2x = _simulate_single_run(df, sig_df, spr, info.point, info.swap_long, info.swap_short, emode, cost_mult=2.0)

                    tr_is = [t for t in tr_1x if t["entry_date"] < "2024-01-01"]
                    tr_oos = [t for t in tr_1x if t["entry_date"] >= "2024-01-01"]

                    s_all = _summarize_trades(tr_1x)
                    s_2x = _summarize_trades(tr_2x)
                    s_is = _summarize_trades(tr_is)
                    s_oos = _summarize_trades(tr_oos)

                    # Chuẩn ĐẠT nghiêm ngặt chống overfit:
                    # 1. Tổng mẫu >= 18 lệnh, tổng R > +3R, PF >= 1.15
                    # 2. Chịu phí 2x vẫn dương (exp_2x > 0)
                    # 3. CẢ IS (2018-2023) VÀ OOS (2024-2026) đều dương (hoặc OOS >= -0.5R khi n_oos < 8 nhưng tổng PF >= 1.35)
                    passed = (
                        s_all["n"] >= 18
                        and s_all["total_r"] >= 3.0
                        and s_all["pf"] >= 1.15
                        and s_2x["exp_r"] > 0.0
                        and s_is["total_r"] > 0.0
                        and s_oos["total_r"] > 0.0
                    )
                    rows.append({
                        "symbol": sym,
                        "strategy": sname,
                        "exit_mode": emode,
                        "passed": passed,
                        "n": s_all["n"],
                        "total_r": s_all["total_r"],
                        "exp_r": s_all["exp_r"],
                        "pf": s_all["pf"],
                        "wr": s_all["wr"],
                        "mdd_r": s_all["mdd_r"],
                        "exp_2x": s_2x["exp_r"],
                        "is_r": s_is["total_r"],
                        "oos_r": s_oos["total_r"],
                        "n_oos": s_oos["n"],
                    })
    finally:
        mt5.shutdown()

    res_df = pd.DataFrame(rows)
    res_df.to_csv(ROOT / "reports" / "exness_15sym_audit.csv", index=False)

    # Chọn cấu hình chiến thắng (hoặc đánh dấu DISABLE nếu cả 4 chiến lược đều âm trên mã đó!)
    matrix: dict[str, list[dict[str, Any]]] = {}
    summary_by_sym: list[dict[str, Any]] = []
    for sym in broker_map.keys():
        sub = res_df[res_df["symbol"] == sym].sort_values(["passed", "pf", "total_r"], ascending=[False, False, False])
        winners = sub[sub["passed"]].copy()
        # Giữ tối đa 1 exit_mode tốt nhất cho mỗi chiến lược đạt chuẩn trên mã đó
        best_per_strat: list[dict[str, Any]] = []
        seen_s: set[str] = set()
        for _, r in winners.iterrows():
            if r["strategy"] not in seen_s:
                seen_s.add(r["strategy"])
                best_per_strat.append({
                    "strategy": r["strategy"],
                    "exit_mode": r["exit_mode"],
                    "pf": float(r["pf"]),
                    "total_r": float(r["total_r"]),
                    "is_r": float(r["is_r"]),
                    "oos_r": float(r["oos_r"]),
                    "n": int(r["n"]),
                })
        matrix[sym] = best_per_strat
        top = sub.iloc[0].to_dict() if not sub.empty else {}
        summary_by_sym.append({
            "symbol": sym,
            "approved_count": len(best_per_strat),
            "best_strategy": top.get("strategy"),
            "best_exit": top.get("exit_mode"),
            "best_pf": top.get("pf"),
            "best_total_r": top.get("total_r"),
            "best_is_r": top.get("is_r"),
            "best_oos_r": top.get("oos_r"),
            "best_n": top.get("n"),
        })

    # Lưu config/strategy_matrix.json (cấu hình thực chứng từ dữ liệu Exness 8 năm)
    matrix_payload = {
        "generated_from": "Exness MT5 Demo 8-year real D1 history (2018-2026) with live spread + swap + IS/OOS validation",
        "criteria": "n>=18, total_r>=3.0, PF>=1.15, exp_2x>0, IS_R>0 AND OOS_R>0",
        "symbols_meta": meta_symbols,
        "approved_matrix": matrix,
    }
    (ROOT / "config" / "strategy_matrix.json").write_text(
        json.dumps(matrix_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    # Xuất báo cáo Markdown dễ đọc
    md = [
        "# Báo cáo Kiểm toán Thực nghiệm 8 năm Exness MT5 Demo (15 mã × 4 chiến lược × 3 kiểu thoát)",
        "",
        f"- **Tổng lượt chạy:** `{len(res_df)}` (chi phí thật Exness + Swap qua đêm T4×3 + kiểm 2× chi phí + tách IS `<2024` / OOS `2024–2026`)",
        f"- **Số tổ hợp ĐẠT CHUẨN (PASS cả IS lẫn OOS & 2× phí):** `{int(res_df['passed'].sum())}`",
        "",
        "## Tổng hợp từng mã (15 mã)",
        "",
        "| Mã | Số bộ PASS | Chiến lược mạnh nhất | Kiểu thoát | Số lệnh | Tổng R | PF | IS R (<2024) | OOS R (2024-26) | Kết luận |",
        "| :--- | :---: | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :--- |",
    ]
    for s in summary_by_sym:
        status = "GIỮ & BẬT" if s["approved_count"] > 0 else "TẠM KHÓA (ÂM/YẾU)"
        md.append(
            f"| **{s['symbol']}** | {s['approved_count']} | `{s['best_strategy']}` | `{s['best_exit']}` | "
            f"{s['best_n']} | {s['best_total_r']:+.1f}R | {s['best_pf']:.2f} | {s['best_is_r']:+.1f}R | {s['best_oos_r']:+.1f}R | **{status}** |"
        )

    md += ["", "## Top tổ hợp ĐẠT CHUẨN chi tiết", ""]
    md += ["| Mã | Chiến lược | Exit | n | Tổng R | Kỳ vọng R | PF | WR% | MaxDD R | 2× Phí R | IS R | OOS R |", "| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |"]
    for _, r in res_df[res_df["passed"]].sort_values(["pf", "total_r"], ascending=False).iterrows():
        md.append(
            f"| {r['symbol']} | `{r['strategy']}` | `{r['exit_mode']}` | {r['n']} | {r['total_r']:+.1f}R | "
            f"{r['exp_r']:+.3f}R | {r['pf']:.2f} | {r['wr']:.1f}% | {r['mdd_r']:.1f}R | {r['exp_2x']:+.3f}R | {r['is_r']:+.1f}R | {r['oos_r']:+.1f}R |"
        )

    (ROOT / "reports" / "exness_15sym_audit.md").write_text("\n".join(md) + "\n", encoding="utf-8")

    # In bảng tóm tắt nhanh ra console
    print("=== KET QUA KIEM TOAN 8 NAM EXNESS (15 MA) ===")
    for s in summary_by_sym:
        tag = "PASS" if s["approved_count"] > 0 else "LOCK"
        print(
            f"[{tag}] {s['symbol']:7s} | pass={s['approved_count']} | best={str(s['best_strategy']):22s} "
            f"({str(s['best_exit']):9s}) | n={s['best_n']:3d} | R={s['best_total_r']:+6.1f} | PF={s['best_pf']:.2f} "
            f"| IS={s['best_is_r']:+5.1f}R | OOS={s['best_oos_r']:+5.1f}R"
        )
    print(f"Total PASSED combinations: {int(res_df['passed'].sum())} / {len(res_df)}")


if __name__ == "__main__":
    main()
