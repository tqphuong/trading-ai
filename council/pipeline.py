"""Zero-Trust Multi-Agent Trading Council Pipeline (Post-Audit Hardened v2):
- Deduplication per (symbol, closed_bar) -> chạy 24/7 không sinh lệnh trùng hay báo động giả STOP
- Dual Schedule (T2–T6 hàng hóa/FX vs 24/7 BTCUSD) & ngưỡng stale theo tài sản
- Fail-Closed tuyệt đối cho mọi mức `muc`, corrupt state files, missing contract_size, NaN/Inf
- Kiểm lại CRO + Firewall Lần 2 với thời gian & giá live mới nhất sau bước duyệt Telegram
"""
from __future__ import annotations

import json
import math
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pandas as pd

from core import (
    data_audit,
    drift_monitor,
    execution_mt5,
    news_calendar,
    portfolio_risk,
    position_manager,
    pre_trade_gates,
    reconciler,
    sizing,
    stats_lab,
)
from core.pre_trade_gates import append_stop_reason, atomic_write_text, strict_json_loads
from core.telegram_gate import ApprovalGate, LocalMockApprovalGate, redact_secrets
from strategies import multi_tf_suite as mtf_strat
from strategies import pair_zscore_suite
from strategies import proven_d1_suite as strat


def is_traditional_market_open_utc(now_utc: datetime) -> bool:
    """Lịch T2–T6 cho XAUUSD/USOIL/FX: đóng từ Thứ Sáu 22:00 UTC đến Chủ Nhật 22:00 UTC."""
    wd = now_utc.weekday()  # Mon=0 .. Fri=4, Sat=5, Sun=6
    if wd == 5:
        return False
    if wd == 4 and now_utc.hour >= 22:
        return False
    if wd == 6 and now_utc.hour < 22:
        return False
    return True


def max_stale_hours_for_symbol(symbol: str, now_utc: datetime, timeframe: str = "D1") -> float:
    """Ngưỡng stale tách riêng: BTC/ETH 24/7 vs T2–T6, và khung H4 vs D1."""
    is_crypto = symbol.upper().startswith(("BTC", "ETH"))
    wd = now_utc.weekday()
    if timeframe.upper() == "H4":
        if is_crypto:
            return 12.0
        if wd in (5, 6) or (wd == 0 and now_utc.hour < 8):
            return 64.0
        return 14.0
    if is_crypto:
        return 52.0
    if wd in (0, 5, 6):  # Thứ Hai, Thứ Bảy, Chủ Nhật (qua khoảng nghỉ cuối tuần 48h + nến D1)
        return 108.0
    return 56.0


class ZeroTrustCouncil:
    """Bộ điều phối Hội đồng 7 Agent Độc lập & Kiểm toán Chéo (Zero-Trust)."""

    MODEL_ID = "deterministic-council-v1"
    PROMPT_VERSION = "council-spec-v1#initial"

    def __init__(
        self,
        root_dir: Path,
        mt5_adapter: Any,
        approval_gate: ApprovalGate | None = None,
    ) -> None:
        self.root = Path(root_dir)
        self.mt5 = mt5_adapter
        self.stop_file = self.root / "STOP"
        self.approval = approval_gate or LocalMockApprovalGate(stop_file=self.stop_file)

        self.config_dir = self.root / "config"
        self.logs_dir = self.root / "logs"
        self.state_dir = self.root / "state"
        self.proposals_dir = self.root / "de_xuat"
        self.processed_dir = self.proposals_dir / "da_xu_ly"
        self.reports_dir = self.root / "reports"
        self.journal_dir = self.root / "journal"

        for d in (self.logs_dir, self.state_dir, self.proposals_dir, self.processed_dir, self.reports_dir, self.journal_dir):
            d.mkdir(parents=True, exist_ok=True)

        self.nguong = strict_json_loads((self.config_dir / "nguong.json").read_text(encoding="utf-8-sig"))
        self.risk_policy = strict_json_loads((self.config_dir / "risk_policy.json").read_text(encoding="utf-8-sig"))
        matrix_p = self.config_dir / "strategy_matrix.json"
        if matrix_p.exists():
            try:
                m_raw = strict_json_loads(matrix_p.read_text(encoding="utf-8-sig"))
                self.strategy_matrix: dict[str, list[dict[str, Any]]] | None = m_raw.get("approved_matrix")
                self.symbols_meta: dict[str, dict[str, Any]] = m_raw.get("symbols_meta", {}) or {}
            except Exception:
                self.strategy_matrix = None
                self.symbols_meta = {}
        else:
            self.strategy_matrix = None
            self.symbols_meta = {}

        self.flow_log = self.logs_dir / "luong.jsonl"
        self.hwm_file = self.state_dir / "high_water_mark.json"
        self.last_bar_file = self.state_dir / "last_processed_bar.json"
        self.error_streak_file = self.state_dir / "source_error_streak.json"
        self.pending_file = self.state_dir / "pending_approvals.json"

        # Map ngược tên broker -> mã chuẩn Lab (vd: "EURUSDm" -> "EURUSD") để CRO khớp Cluster Heat chính xác
        self._broker_to_canonical = {
            str(b_sym): str(c_sym) for c_sym, b_sym in self.nguong.get("ten_ma_broker", {}).items()
        }

    # ------------------------------------------------------------------
    # Append-only logging & Atomic State Helpers (Fail-Closed)
    # ------------------------------------------------------------------
    def _log_flow(self, prop_id: str, status: str, detail: str = "") -> None:
        rec = {
            "luc_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "id": prop_id,
            "trang_thai": status,
            "chi_tiet": redact_secrets(detail),
        }
        with self.flow_log.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def _read_flow_log(self) -> list[dict[str, Any]]:
        if not self.flow_log.exists():
            return []
        out = []
        for line in self.flow_log.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
        return out

    def _log_decision_jsonl(
        self,
        proposal: dict[str, Any],
        check_status: str,
        latency_sec: float = 0.05,
        cost_usd: float = 0.0,
        error_msg: str | None = None,
    ) -> None:
        now = datetime.now(timezone.utc)
        fname = self.logs_dir / f"quyet-dinh-{now.strftime('%Y-%m')}.jsonl"
        rec = {
            "t_utc": now.isoformat(timespec="seconds"),
            "t_vn": now.astimezone(pre_trade_gates.ICT).strftime("%Y-%m-%d %H:%M:%S"),
            "mo_hinh": self.MODEL_ID,
            "prompt": self.PROMPT_VERSION,
            "dau_ra": {
                "ma": proposal.get("ma"),
                "hanh_dong": proposal.get("hanh_dong"),
                "ly_do_ngan": redact_secrets(str(proposal.get("ly_do_ngan", ""))),
            },
            "kiem": check_status,
            "tre_giay": {"mo_hinh": round(latency_sec, 4)},
            "chi_phi_usd": cost_usd,
            "loi": redact_secrets(error_msg) if error_msg else None,
        }
        with fname.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def _orders_sent_today(self, now_utc: datetime | None = None) -> int:
        today_vn = (now_utc or datetime.now(timezone.utc)).astimezone(pre_trade_gates.ICT).date()
        count = 0
        for r in self._read_flow_log():
            if r.get("trang_thai") == "GUI":
                try:
                    dt = datetime.fromisoformat(str(r["luc_utc"]).replace("Z", "+00:00")).astimezone(pre_trade_gates.ICT)
                    if dt.date() == today_vn:
                        count += 1
                except ValueError:
                    continue
        return count

    def _get_update_hwm(self, equity_now: float) -> float:
        """Đọc & cập nhật nguyên tử High-Water Mark. FAIL-CLOSED nếu file bị hỏng (không tự reset xóa drawdown!)."""
        hwm = equity_now
        if self.hwm_file.exists():
            try:
                data = strict_json_loads(self.hwm_file.read_text(encoding="utf-8"))
                old = float(data["hwm"])
                if not math.isfinite(old) or old <= 0:
                    raise ValueError("hwm <= 0 hoặc không hữu hạn")
                hwm = max(old, equity_now)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                append_stop_reason(self.stop_file, f"FAIL-CLOSED: {self.hwm_file.name} bị hỏng ({exc})")
                raise RuntimeError("FAIL-CLOSED: high_water_mark.json bị hỏng") from exc
        atomic_write_text(self.hwm_file, json.dumps({"hwm": round(hwm, 2)}, ensure_ascii=False))
        return hwm

    def _load_last_bars(self) -> dict[str, str]:
        if not self.last_bar_file.exists():
            return {}
        try:
            d = strict_json_loads(self.last_bar_file.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def _save_last_bars(self, mapping: dict[str, str]) -> None:
        atomic_write_text(self.last_bar_file, json.dumps(mapping, ensure_ascii=False, indent=2))

    def _update_error_streak(self, increment: bool) -> int:
        streak = 0
        if self.error_streak_file.exists():
            try:
                streak = int(strict_json_loads(self.error_streak_file.read_text(encoding="utf-8")).get("streak", 0))
            except Exception:
                streak = 0
        streak = (streak + 1) if increment else 0
        atomic_write_text(self.error_streak_file, json.dumps({"streak": streak}, ensure_ascii=False))
        return streak

    def _notify(self, text: str) -> None:
        try:
            self.approval.send_message(f"[DEMO] {redact_secrets(text)}")
        except Exception as exc:
            print(f"[Notify warning] {type(exc).__name__}")

    # ------------------------------------------------------------------
    # CYCLE-START ACCOUNT GUARD (HWM + Daily Loss -2% + DD -15% Kill Switch)
    # ------------------------------------------------------------------
    def _enforce_cycle_account_guards(self, ref_utc: datetime) -> tuple[bool, str]:
        acc = self.mt5.account_info()
        if acc is None:
            return False, "Không đọc được account_info MT5"
        eq = float(acc.equity)
        is_fixed = str(self.nguong.get("risk_mode", "pct_equity")).lower() == "fixed_usd"
        bankroll_cfg = float(self.nguong.get("virtual_bankroll_usd", 0.0)) if is_fixed else 0.0
        eff_eq = max(eq, bankroll_cfg) if (is_fixed and bankroll_cfg > 0) else eq
        try:
            hwm = self._get_update_hwm(eff_eq)
            day_eq = pre_trade_gates.get_or_init_day_start_equity(
                eq,
                self.logs_dir / "equity_dau_ngay.json",
                now_ict=ref_utc.astimezone(pre_trade_gates.ICT),
                stop_file=self.stop_file,
            )
        except RuntimeError as exc:
            return False, str(exc)

        daily_limit = float(self.risk_policy.get("daily_loss_kill_switch_pct", 0.02))
        loss_denom = max(day_eq, bankroll_cfg) if (is_fixed and bankroll_cfg > 0) else day_eq
        daily_pnl = (eq - day_eq) / loss_denom if loss_denom > 0 else 0.0
        if daily_pnl <= -abs(daily_limit):
            msg = f"KILL SWITCH ĐẦU CHU KỲ: Lỗ ngày {daily_pnl:.2%} vượt -{daily_limit:.2%} (trên ${loss_denom:,.0f})"
            append_stop_reason(self.stop_file, msg)
            return False, msg

        dd_basis = max(0.0, (hwm - eq) if not is_fixed else (hwm - max(eq, bankroll_cfg + (eq - day_eq))))
        dd = dd_basis / hwm if hwm > 0 else 0.0
        if dd >= 0.15:
            msg = f"KILL SWITCH ĐẦU CHU KỲ: Drawdown {dd:.2%} chạm ngưỡng dừng 15%"
            append_stop_reason(self.stop_file, msg)
            return False, msg

        return True, "OK"

    # ------------------------------------------------------------------
    # AGENT 1: Macro & Data Sentinel (Multi-TF H4+D1 Dual Stale Thresholds + Causal Next-Step EWMA)
    # ------------------------------------------------------------------
    def run_agent1_data_audit(
        self,
        ohlc_map: dict[str, pd.DataFrame],
        now_utc: datetime | None = None,
        max_stale_hours: float | None = None,
        ohlc_h4_map: dict[str, pd.DataFrame] | None = None,
    ) -> dict[str, Any]:
        ref_utc = now_utc or datetime.now(timezone.utc)
        brief: dict[str, Any] = {
            "checked_at_utc": ref_utc.isoformat(timespec="seconds"),
            "trad_market_open": is_traditional_market_open_utc(ref_utc),
            "all_safe": True,
            "symbols": {},
            "symbols_h4": {},
        }
        for sym, df in ohlc_map.items():
            sym_stale = max_stale_hours if max_stale_hours is not None else max_stale_hours_for_symbol(sym, ref_utc, "D1")
            res = data_audit.audit_ohlc_dataframe(df, sym, now_utc=ref_utc, max_stale_hours=sym_stale)
            rets = df["close"].pct_change().dropna()
            ppy = stats_lab.periods_for_symbol(sym)
            curr_vol = round(portfolio_risk.ewma_next_step_vol(rets, lam=0.94, periods_per_year=ppy), 4) if len(rets) else 0.20
            brief["symbols"][sym] = {
                "safe": res.safe,
                "rows": res.rows,
                "last_bar_utc": res.last_bar_utc,
                "stale_hours": res.stale_hours,
                "max_stale_hours": sym_stale,
                "ewma_vol_annual": curr_vol,
                "issues": res.issues,
            }
            if not res.safe:
                brief["all_safe"] = False

        for sym, df4 in (ohlc_h4_map or {}).items():
            h4_stale = max_stale_hours if max_stale_hours is not None else max_stale_hours_for_symbol(sym, ref_utc, "H4")
            res4 = data_audit.audit_ohlc_dataframe(df4, f"{sym}:H4", now_utc=ref_utc, max_stale_hours=h4_stale)
            brief["symbols_h4"][sym] = {
                "safe": res4.safe,
                "rows": res4.rows,
                "last_bar_utc": res4.last_bar_utc,
                "stale_hours": res4.stale_hours,
                "max_stale_hours": h4_stale,
                "issues": res4.issues,
            }

        atomic_write_text(self.state_dir / "market_brief.json", json.dumps(brief, ensure_ascii=False, indent=2))
        return brief

    # ------------------------------------------------------------------
    # FIREWALL #1 (Multi-TF Deterministic Scanner H4+D1) + AGENT 2 (Proposal Generator)
    # ------------------------------------------------------------------
    def run_agent2_scan_proposals(
        self,
        ohlc_map: dict[str, pd.DataFrame],
        market_brief: dict[str, Any],
        now_utc: datetime | None = None,
        skip_already_processed_bars: bool = True,
        ohlc_h4_map: dict[str, pd.DataFrame] | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Quét độc lập trên nến H4 và D1 ĐÃ ĐÓNG (tuân thủ `config/strategy_matrix.json`):
        - Hỗ trợ đa họ: Trend Following, BB Squeeze Breakout, ADX Mean-Reversion, Session H4 Breakout.
        - Khử trùng theo từng cặp `(symbol, timeframe)` -> H4 quét mỗi 4h, D1 quét mỗi 24h không lặp!
        """
        ref_utc = now_utc or datetime.now(timezone.utc)
        ref_ict = ref_utc.astimezone(pre_trade_gates.ICT)
        trad_open = is_traditional_market_open_utc(ref_utc)
        in_rollover_spread = pre_trade_gates._in_vn_time_windows(
            ref_ict, self.nguong.get("khung_gian_spread_vn", [["04:00", "06:00"]])
        )
        last_bars = self._load_last_bars() if skip_already_processed_bars else {}
        updated_bars = dict(last_bars)

        code_signals: list[dict[str, Any]] = []
        proposals: list[dict[str, Any]] = []

        tf_feeds = {"D1": ohlc_map}
        if ohlc_h4_map:
            tf_feeds["H4"] = ohlc_h4_map

        all_syms = sorted(set(ohlc_map.keys()) | set((ohlc_h4_map or {}).keys()))
        for sym in all_syms:
            is_crypto = sym.upper().startswith(("BTC", "ETH"))
            if not is_crypto and (not trad_open or in_rollover_spread):
                continue

            ma_broker = self.nguong.get("ten_ma_broker", {}).get(sym, sym)
            s_info = self.mt5.symbol_info(ma_broker)
            sym_vol = market_brief.get("symbols", {}).get(sym, {}).get("ewma_vol_annual")

            if self.strategy_matrix is not None and sym in self.strategy_matrix:
                approved_specs = self.strategy_matrix[sym]
                if not approved_specs:
                    df_ref = ohlc_map.get(sym) if sym in ohlc_map else (ohlc_h4_map or {}).get(sym)
                    if df_ref is not None and not df_ref.empty:
                        bar_id = str(df_ref.index[-1])
                        if not (skip_already_processed_bars and last_bars.get(sym) == bar_id):
                            proposals.append({
                                "ma": sym,
                                "khung": "D1",
                                "thoi_diem_utc": ref_utc.isoformat(timespec="seconds").replace("+00:00", "Z"),
                                "hanh_dong": "DUNG_NGOAI",
                                "entry": None,
                                "sl": None,
                                "tp": None,
                                "phien_ban_prompt": self.PROMPT_VERSION,
                                "chien_luoc": "locked_by_8y_audit",
                                "ly_do_ngan": f"Tạm khóa {sym}: chưa đạt chuẩn Kiểm toán 8 năm Exness (IS+OOS & PF>=1.15)",
                                "bang_chung_so": {"last_closed_bar": bar_id},
                            })
                            updated_bars[sym] = bar_id
                    continue
                specs_by_tf: dict[str, list[dict[str, Any]]] = {}
                for sp in approved_specs:
                    tf_k = str(sp.get("timeframe", "D1")).upper()
                    sname = str(sp.get("strategy", ""))
                    if tf_k in tf_feeds and (sname in mtf_strat.MULTI_TF_SCANNER_REGISTRY or sname == "pair_zscore"):
                        specs_by_tf.setdefault(tf_k, []).append(
                            {
                                "strategy": sname,
                                "exit_mode": str(sp.get("exit_mode", "be_2r")),
                                "pf": float(sp.get("pf", 1.2) or 1.2),
                                "h4_d1_aligned": bool(sp.get("h4_d1_aligned", False)),
                                "er_filtered": bool(sp.get("er_filtered", False)),
                            }
                        )
            else:
                specs_by_tf = {
                    "D1": [
                        {"strategy": sname, "exit_mode": "be_2r", "pf": 1.2, "h4_d1_aligned": False, "er_filtered": False}
                        for sname in strat.PROVEN_SCANNER_REGISTRY
                    ]
                }

            # Tính xu hướng D1 đã đóng gần nhất để kiểm tra đồng thuận khi chấm Confluence H4
            d1_trend_dir = 0
            df_d1_ref = ohlc_map.get(sym)
            if df_d1_ref is not None and len(df_d1_ref) >= 55:
                ema50_d1 = df_d1_ref["close"].ewm(span=50, adjust=False).mean()
                c_d1_last = float(df_d1_ref["close"].iloc[-1])
                e_d1_last = float(ema50_d1.iloc[-1])
                d1_trend_dir = 1 if c_d1_last > e_d1_last else (-1 if c_d1_last < e_d1_last else 0)

            for tf_name, scan_plan in specs_by_tf.items():
                df = tf_feeds.get(tf_name, {}).get(sym)
                brief_bucket = "symbols_h4" if tf_name == "H4" else "symbols"
                sym_state = market_brief.get(brief_bucket, {}).get(sym, {})
                if df is None or not sym_state.get("safe", False) or len(df) < 85:
                    continue

                bar_id = str(df.index[-1])
                bar_key = sym if tf_name == "D1" else f"{sym}:{tf_name}"
                if skip_already_processed_bars and last_bars.get(bar_key) == bar_id:
                    continue

                # Chốt né đu giá trễ nhịp H4 (sau khi máy mới bật / server restart lệch giờ đóng nến > 45 phút)
                max_h4_delay = float(self.nguong.get("han_tre_nen_h4_phut", 45.0))
                if tf_name == "H4" and max_h4_delay > 0:
                    bar_close_utc = pd.to_datetime(df.index[-1], utc=True) + pd.Timedelta(hours=4)
                    late_min = (ref_utc - bar_close_utc).total_seconds() / 60.0
                    if late_min > max_h4_delay:
                        proposals.append({
                            "ma": sym,
                            "khung": tf_name,
                            "thoi_diem_utc": ref_utc.isoformat(timespec="seconds").replace("+00:00", "Z"),
                            "hanh_dong": "DUNG_NGOAI",
                            "entry": None,
                            "sl": None,
                            "tp": None,
                            "phien_ban_prompt": self.PROMPT_VERSION,
                            "chien_luoc": "stale_bar_skip",
                            "ly_do_ngan": f"Bỏ qua nến H4 đóng {bar_id[:16]} đã trễ {late_min:.0f}p (> {max_h4_delay:.0f}p, né đu giá)",
                            "bang_chung_so": {"last_closed_bar": bar_id, "timeframe": tf_name, "late_min": round(late_min, 1)},
                        })
                        updated_bars[bar_key] = bar_id
                        continue

                er20_last = round(float(mtf_strat.kaufman_er(df["close"], period=20).iloc[-1]), 4)
                candidates: list[dict[str, Any]] = []
                for spec in scan_plan:
                    strat_name = spec["strategy"]
                    exit_mode = spec["exit_mode"]
                    if strat_name == "pair_zscore":
                        peer_sym = pair_zscore_suite.PAIR_BASKETS.get(sym)
                        peer_df = tf_feeds.get(tf_name, {}).get(peer_sym) if peer_sym else None
                        sig_df = pair_zscore_suite.pair_zscore_signals(df, peer_df)
                    elif strat_name in mtf_strat.MULTI_TF_SCANNER_REGISTRY:
                        sig_df = mtf_strat.MULTI_TF_SCANNER_REGISTRY[strat_name](df)
                    else:
                        sig_df = strat.PROVEN_SCANNER_REGISTRY[strat_name](df)

                    if tf_name == "H4" and spec["h4_d1_aligned"] and df_d1_ref is not None:
                        sig_df = mtf_strat.align_h4_signals_with_d1(sig_df, df_d1_ref, strat_name)
                    if spec["er_filtered"]:
                        sig_df = mtf_strat.apply_er_regime_filter(sig_df, df, strat_name)

                    last = sig_df.iloc[-1]
                    side = last.get("side")
                    if side in ("BUY", "SELL"):
                        candidates.append({"spec": spec, "last": last, "side": side})

                fired = False
                if candidates:
                    side_counts = {
                        "BUY": sum(1 for c in candidates if c["side"] == "BUY"),
                        "SELL": sum(1 for c in candidates if c["side"] == "SELL"),
                    }
                    sym_meta = self.symbols_meta.get(sym, {})
                    scored: list[tuple[float, dict[str, Any]]] = []
                    for c_item in candidates:
                        sp = c_item["spec"]
                        s_side = c_item["side"]
                        agree_cnt = side_counts[s_side]
                        sw_pts = float(sym_meta.get("swap_long" if s_side == "BUY" else "swap_short", 0.0) or 0.0)
                        score = float(sp["pf"]) + (0.15 if agree_cnt >= 2 else 0.0) - (
                            0.12 if tf_name == "D1" and sw_pts < -30.0 else 0.0
                        )
                        scored.append((score, {**c_item, "agree_count": agree_cnt, "swap_pts": sw_pts}))
                    scored.sort(key=lambda x: x[0], reverse=True)
                    best = scored[0][1]

                    sp = best["spec"]
                    last = best["last"]
                    strat_name = sp["strategy"]
                    exit_mode = sp["exit_mode"]
                    action = "MUA" if best["side"] == "BUY" else "BAN"
                    agree_cnt = int(best["agree_count"])

                    # Confluence Multiplier (luôn <= 1.0, chỉ giảm nhẹ 0.75 khi H4 đơn lẻ ngược D1)
                    conf_mult = 1.0
                    if (
                        self.strategy_matrix is not None
                        and tf_name == "H4"
                        and not sp["h4_d1_aligned"]
                        and strat_name in mtf_strat.TREND_BREAKOUT_STRATEGIES
                        and agree_cnt == 1
                        and ((action == "MUA" and d1_trend_dir == -1) or (action == "BAN" and d1_trend_dir == 1))
                    ):
                        conf_mult = 0.75

                    raw_entry = float(df["close"].iloc[-1])
                    raw_sl = float(last["sl"])
                    r_dist = abs(raw_entry - raw_sl)
                    if exit_mode in ("day_trail", "partial_tp_1r") and r_dist > 0:
                        raw_tp = (raw_entry + 5.0 * r_dist) if action == "MUA" else (raw_entry - 5.0 * r_dist)
                    elif exit_mode == "mean_revert_mid" and r_dist > 0:
                        base_tp = float(last["tp"])
                        cap_tp = (raw_entry + 1.3 * r_dist) if action == "MUA" else (raw_entry - 1.3 * r_dist)
                        raw_tp = min(base_tp, cap_tp) if action == "MUA" else max(base_tp, cap_tp)
                    else:
                        raw_tp = float(last["tp"])
                    entry = execution_mt5.normalize_price(raw_entry, s_info) if s_info else round(raw_entry, 5)
                    sl = execution_mt5.normalize_price(raw_sl, s_info) if s_info else round(raw_sl, 5)
                    tp = execution_mt5.normalize_price(raw_tp, s_info) if s_info else round(raw_tp, 5)
                    prop = {
                        "ma": sym,
                        "khung": tf_name,
                        "thoi_diem_utc": ref_utc.isoformat(timespec="seconds").replace("+00:00", "Z"),
                        "hanh_dong": action,
                        "entry": entry,
                        "sl": sl,
                        "tp": tp,
                        "phien_ban_prompt": self.PROMPT_VERSION,
                        "chien_luoc": strat_name,
                        "ly_do_ngan": str(last.get("note", ""))[:180],
                        "bang_chung_so": {
                            "last_closed_bar": bar_id,
                            "timeframe": tf_name,
                            "exit_mode": exit_mode,
                            "atr14": round(float(last["atr14"]), 5) if not pd.isna(last["atr14"]) else None,
                            "ewma_vol_annual": sym_vol,
                            "er20": er20_last,
                            "agree_count": agree_cnt,
                            "confluence_mult": conf_mult,
                            "swap_pts": round(float(best["swap_pts"]), 2),
                            "h4_d1_aligned": sp["h4_d1_aligned"],
                            "er_filtered": sp["er_filtered"],
                        },
                    }
                    code_signals.append(prop)
                    proposals.append(prop)
                    fired = True

                if not fired:
                    proposals.append({
                        "ma": sym,
                        "khung": tf_name,
                        "thoi_diem_utc": ref_utc.isoformat(timespec="seconds").replace("+00:00", "Z"),
                        "hanh_dong": "DUNG_NGOAI",
                        "entry": None,
                        "sl": None,
                        "tp": None,
                        "phien_ban_prompt": self.PROMPT_VERSION,
                        "chien_luoc": "none",
                        "ly_do_ngan": f"Chưa đạt điều kiện dòng SO trên nến {tf_name} đóng {bar_id[:16]} cho {sym}",
                        "bang_chung_so": {"last_closed_bar": bar_id, "timeframe": tf_name},
                    })
                updated_bars[bar_key] = bar_id

        if skip_already_processed_bars and updated_bars != last_bars:
            self._save_last_bars(updated_bars)
        return code_signals, proposals

    # ------------------------------------------------------------------
    # HELPER: Evaluate Agent 5 CRO (dùng cho cả Lần 1 và Lần 2 sau duyệt Telegram!)
    # ------------------------------------------------------------------
    def _run_cro_check(
        self,
        dx: dict[str, Any],
        ref_utc: datetime,
        market_brief: dict[str, Any] | None = None,
    ) -> tuple[bool, portfolio_risk.RiskVerdict | None, str]:
        acc = self.mt5.account_info()
        if acc is None:
            return False, None, "Không đọc được thông tin tài khoản MT5 cho CRO"

        is_fixed = str(self.nguong.get("risk_mode", "pct_equity")).lower() == "fixed_usd"
        bankroll_cfg = float(self.nguong.get("virtual_bankroll_usd", 0.0)) if is_fixed else 0.0
        eff_eq = max(float(acc.equity), bankroll_cfg) if (is_fixed and bankroll_cfg > 0) else float(acc.equity)
        try:
            hwm = self._get_update_hwm(eff_eq)
            day_eq = pre_trade_gates.get_or_init_day_start_equity(
                float(acc.equity),
                self.logs_dir / "equity_dau_ngay.json",
                now_ict=ref_utc.astimezone(pre_trade_gates.ICT),
                stop_file=self.stop_file,
            )
        except RuntimeError as exc:
            return False, None, str(exc)

        loss_denom = max(day_eq, bankroll_cfg) if (is_fixed and bankroll_cfg > 0) else day_eq
        daily_pnl_pct = (float(acc.equity) - day_eq) / loss_denom if loss_denom > 0 else 0.0
        positions = self.mt5.positions_get()
        if positions is None:
            return False, None, "Fail-Closed: không đọc được vị thế MT5 cho CRO"

        open_pos_dicts: list[dict[str, Any]] = []
        for p in positions:
            if getattr(p, "magic", None) != int(self.nguong["magic"]):
                continue
            s_info = self.mt5.symbol_info(p.symbol)
            cs = float(getattr(s_info, "trade_contract_size", 0.0) or 0.0) if s_info else 0.0
            if cs <= 0:
                return False, None, f"Fail-Closed CRO: thiếu trade_contract_size hợp lệ cho vị thế mở {p.symbol}"
            if float(getattr(p, "sl", 0.0) or 0.0) <= 0:
                return False, None, f"Fail-Closed CRO: vị thế mở {p.symbol} (ticket {p.ticket}) không có SL bảo vệ!"
            canonical_sym = self._broker_to_canonical.get(str(p.symbol), str(p.symbol))
            t_sz = float(getattr(s_info, "trade_tick_size", 0.0) or getattr(s_info, "point", 0.0) or 0.0)
            t_vl = float(getattr(s_info, "trade_tick_value_loss", 0.0) or 0.0)
            if t_sz > 0 and t_vl > 0:
                r_usd = (abs(float(p.price_open) - float(p.sl)) / t_sz) * t_vl * float(p.volume)
                q2u = t_vl / (t_sz * cs)
            else:
                r_usd = abs(float(p.price_open) - float(p.sl)) * float(p.volume) * cs
                q2u = 1.0
            notional_usd = float(p.price_open) * float(p.volume) * cs * q2u
            open_pos_dicts.append({
                "symbol": canonical_sym,
                "risk_pct": r_usd / max(eff_eq, 1.0),
                "notional_usd": notional_usd,
            })

        # Dùng giá live cho CRO thay vì chỉ giá entry đề xuất
        ma_broker = self.nguong.get("ten_ma_broker", {}).get(dx["ma"], dx["ma"])
        tick = self.mt5.symbol_info_tick(ma_broker)
        eval_entry = float(tick.ask if dx["hanh_dong"] == "MUA" else tick.bid) if tick is not None else float(dx["entry"])
        sym_vol = market_brief.get("symbols", {}).get(dx["ma"], {}).get("ewma_vol_annual") if market_brief else None
        fixed_usd_ov, resolved_bankroll, _ = sizing.resolve_risk_budget(
            float(acc.equity), float(acc.balance), self.nguong, cro_risk_multiplier=1.0, symbol=dx["ma"]
        )
        cro_bankroll = (
            max(float(acc.equity), float(resolved_bankroll) + (float(acc.equity) - day_eq))
            if (is_fixed and resolved_bankroll > 0)
            else None
        )

        cro = portfolio_risk.evaluate_cro_verdict(
            symbol=dx["ma"],
            side=dx["hanh_dong"],
            entry=eval_entry,
            sl=float(dx["sl"]),
            equity_usd=float(acc.equity),
            high_water_mark_usd=hwm,
            daily_pnl_pct=daily_pnl_pct,
            open_positions=open_pos_dicts,
            policy=self.risk_policy,
            realized_vol_annual=sym_vol,
            risk_usd_override=fixed_usd_ov if is_fixed else None,
            bankroll_usd=cro_bankroll,
        )
        if cro.decision == "VETO":
            msg = "Agent 5 CRO VETO: " + "; ".join(cro.reasons)
            if any("KILL SWITCH" in r for r in cro.reasons):
                append_stop_reason(self.stop_file, msg)
            return False, cro, msg
        return True, cro, "OK"

    # ------------------------------------------------------------------
    # HELPERS: Swap Estimate, Pending Approval Queue & Pass-2 Executor
    # ------------------------------------------------------------------
    def _estimate_swap_usd_per_day(self, broker_symbol: str, action: str, lot: float) -> float:
        info = self.mt5.symbol_info(broker_symbol)
        if info is None or lot <= 0:
            return 0.0
        sw_pts = float(getattr(info, "swap_long", 0.0) if action == "MUA" else getattr(info, "swap_short", 0.0))
        point = float(getattr(info, "point", 0.0) or 0.0)
        t_sz = float(getattr(info, "trade_tick_size", 0.0) or point or 0.0)
        t_vl = float(getattr(info, "trade_tick_value_loss", 0.0) or 0.0)
        if sw_pts == 0.0 or point <= 0 or t_sz <= 0 or t_vl <= 0:
            return 0.0
        return round((sw_pts * point / t_sz) * t_vl * lot, 2)

    def _load_pending(self) -> dict[str, dict[str, Any]]:
        if not self.pending_file.exists():
            return {}
        try:
            d = strict_json_loads(self.pending_file.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def _save_pending(self, pending: dict[str, dict[str, Any]]) -> None:
        atomic_write_text(self.pending_file, json.dumps(pending, ensure_ascii=False, indent=2) + "\n")

    def has_pending_approvals(self) -> bool:
        return len(self._load_pending()) > 0

    def _execute_approved_proposal(
        self,
        prop_id: str,
        dx: dict[str, Any],
        lot_approved: float,
        now2_utc: datetime,
        t0: float,
        market_brief: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Chạy CRO Lần 2 + Firewall 10 Cổng Lần 2 + Gửi lệnh MT5 Demo + Đăng ký Position Manager."""
        muc = int(self.nguong.get("muc", 1))
        if self.stop_file.exists():
            self._log_flow(prop_id, "STOP", "có file STOP sau bước duyệt")
            return {"id": prop_id, "status": "STOP"}

        ok_cro2, cro2, cro2_msg = self._run_cro_check(dx, now2_utc, market_brief=market_brief)
        if not ok_cro2 or cro2 is None:
            msg = "kiểm lại CRO lần 2: " + cro2_msg
            self._log_flow(prop_id, "CHAN", msg)
            self._log_decision_jsonl(dx, "chan_lan2", latency_sec=time.perf_counter() - t0, error_msg=msg)
            self._notify(f"{prop_id} bị chặn ({msg})")
            return {"id": prop_id, "status": "CHAN", "reason": msg}

        ev = dx.get("bang_chung_so") if isinstance(dx.get("bang_chung_so"), dict) else {}
        conf_mult = min(1.0, max(0.5, float(ev.get("confluence_mult", 1.0) or 1.0)))
        news_wins2 = (
            news_calendar.get_active_news_windows_ict(now2_utc, self.config_dir, dx["ma"])
            if self.nguong.get("enable_news_calendar", True)
            else []
        )
        g2 = pre_trade_gates.run_ten_pre_trade_gates(
            proposal=dx,
            mt5_adapter=self.mt5,
            config=self.nguong,
            orders_sent_today=self._orders_sent_today(now2_utc),
            cro_risk_multiplier=min(1.0, cro2.risk_multiplier * conf_mult),
            equity_day_file=self.logs_dir / "equity_dau_ngay.json",
            news_windows_ict=news_wins2,
            now_utc=now2_utc,
            stop_file=self.stop_file,
        )
        if not g2.passed:
            msg = "kiểm lại lần 2: " + "; ".join(g2.reasons)
            self._log_flow(prop_id, "CHAN", msg)
            self._log_decision_jsonl(dx, "chan_lan2", latency_sec=time.perf_counter() - t0, error_msg=msg)
            self._notify(f"{prop_id} bị chặn ({msg})")
            return {"id": prop_id, "status": "CHAN", "reason": msg}

        final_lot = min(g2.lot, lot_approved)
        self._log_flow(prop_id, "GUI", f"{g2.broker_symbol} {dx['hanh_dong']} lot {final_lot}")
        exec_status, exec_detail = execution_mt5.send_demo_order_once(
            mt5_adapter=self.mt5,
            broker_symbol=str(g2.broker_symbol),
            action=dx["hanh_dong"],
            lot=final_lot,
            sl=float(dx["sl"]),
            tp=float(dx["tp"]),
            proposal_id=prop_id,
            config=self.nguong,
        )
        self._log_flow(prop_id, exec_status, exec_detail)
        self._log_decision_jsonl(dx, "dat", latency_sec=time.perf_counter() - t0)

        if exec_status == "DA_KHOP":
            # Đăng ký vào Position Manager (`be_2r` / `day_trail`) với R gốc bất biến!
            tk_val = 0
            fill_px = float(g2.live_price or dx["entry"])
            for tok in exec_detail.split():
                if tok.startswith("order="):
                    try:
                        tk_val = int(tok.split("=", 1)[1])
                    except ValueError:
                        pass
                elif tok.startswith("price="):
                    try:
                        fill_px = float(tok.split("=", 1)[1])
                    except ValueError:
                        pass
            if tk_val > 0:
                ev = dx.get("bang_chung_so") if isinstance(dx.get("bang_chung_so"), dict) else {}
                position_manager.register_opened_trade(
                    meta_path=self.state_dir / "trade_meta.json",
                    ticket=tk_val,
                    proposal_id=prop_id,
                    broker_symbol=str(g2.broker_symbol),
                    canonical=str(dx["ma"]),
                    side=str(dx["hanh_dong"]),
                    volume=final_lot,
                    entry=fill_px,
                    sl_initial=float(dx["sl"]),
                    tp_initial=float(dx["tp"]),
                    risk_usd_initial=float(g2.risk_usd),
                    strategy=str(dx.get("chien_luoc", "D1")),
                    exit_mode=str(ev.get("exit_mode", "be_2r")),
                    timeframe=str(dx.get("khung", "D1")),
                )

        ev = dx.get("bang_chung_so") if isinstance(dx.get("bang_chung_so"), dict) else {}
        exit_mode_lbl = str(ev.get("exit_mode", "be_2r"))
        sym_lbl = f"{dx['ma']} ({g2.broker_symbol}) {dx.get('khung', 'D1')} {dx['hanh_dong']}"
        if exec_status == "KHONG_RO":
            append_stop_reason(self.stop_file, f"KHONG_RO ({prop_id}): cần Agent 4 đối soát trước khi xóa STOP")
            self._notify(f"{prop_id} [{sym_lbl}] KHONG_RO (vol {final_lot} · {exec_detail}) -> ĐÃ BẬT STOP. Chạy đối soát trước khi mở lại!")
        elif exec_status == "DA_KHOP":
            ord_tok, deal_tok, px_disp = "", "", str(dx.get("entry", ""))
            for tok in exec_detail.split():
                if tok.startswith("order="):
                    ord_tok = tok
                elif tok.startswith("deal="):
                    deal_tok = tok
                elif tok.startswith("price="):
                    try:
                        px_disp = f"{float(tok.split('=', 1)[1]):.5f}".rstrip("0").rstrip(".")
                    except ValueError:
                        px_disp = tok.split("=", 1)[1]
            self._notify(
                f"KHỚP LỆNH {prop_id} | {sym_lbl}\n"
                f"Vol: {final_lot} lot · Rủi ro: ${g2.risk_usd:.2f}\n"
                f"Giá: {px_disp} · SL: {dx['sl']} · TP: {dx['tp']}\n"
                f"Chiến lược: {dx.get('chien_luoc', 'D1')} ({exit_mode_lbl})\n"
                f"{ord_tok} {deal_tok}".strip()
            )
        else:
            self._notify(f"{prop_id} [{sym_lbl}] {exec_status} (vol {final_lot}): {exec_detail}")

        if muc == 3 and self._orders_sent_today(now2_utc) >= int(self.nguong.get("tran_lenh_moi_ngay", 3)):
            append_stop_reason(self.stop_file, "Mức 3: đạt trần lệnh mỗi ngày — chờ con người rà soát")
            self._notify("Mức 3 đạt trần lệnh trong ngày -> ĐÃ BẬT STOP.")

        return {"id": prop_id, "status": exec_status, "detail": exec_detail, "lot": final_lot}

    def process_pending_approvals(
        self,
        now_utc: datetime | None = None,
        market_brief: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Xử lý hàng đợi duyệt Telegram song song (non-blocking) — KHÔNG bị kẹt chờ 10 phút giữa các mã!"""
        pending = self._load_pending()
        cmds = self.approval.poll_commands()
        if not pending and not cmds:
            return []

        ref_utc = now_utc or datetime.now(timezone.utc)
        results: list[dict[str, Any]] = []
        changed = False

        # 1. Hết hạn các đề xuất quá `expires_at_utc`
        for pid in list(pending.keys()):
            item = pending[pid]
            try:
                exp_dt = datetime.fromisoformat(str(item["expires_at_utc"]).replace("Z", "+00:00"))
            except ValueError:
                exp_dt = ref_utc
            if ref_utc > exp_dt:
                self._log_flow(pid, "HET_HAN", "quá hạn duyệt Telegram (non-blocking)")
                self._log_decision_jsonl(item["proposal"], "duyet_het_han")
                self._notify(f"{pid} ({item['proposal'].get('ma')}) đã HẾT HẠN duyệt.")
                results.append({"id": pid, "status": "HET_HAN"})
                del pending[pid]
                changed = True

        # 2. Xử lý các lệnh /stop, /huy <id>, /duyet <id> vừa nhận
        for cmd_type, target_id in cmds:
            if cmd_type == "STOP":
                for pid in list(pending.keys()):
                    self._log_flow(pid, "STOP", "nhận /stop từ Telegram")
                    results.append({"id": pid, "status": "STOP"})
                    del pending[pid]
                    changed = True
                break
            if not target_id or target_id not in pending:
                continue
            item = pending.pop(target_id)
            changed = True
            dx = item["proposal"]
            if cmd_type == "HUY":
                self._log_flow(target_id, "HUY", "con người hủy qua Telegram")
                self._log_decision_jsonl(dx, "duyet_huy")
                self._notify(f"{target_id} ({dx.get('ma')}) ĐÃ HỦY theo lệnh /huy.")
                results.append({"id": target_id, "status": "HUY"})
            elif cmd_type == "DUYET":
                self._log_flow(target_id, "DUYET")
                res = self._execute_approved_proposal(
                    prop_id=target_id,
                    dx=dx,
                    lot_approved=float(item["lot_approved"]),
                    now2_utc=ref_utc,
                    t0=time.perf_counter(),
                    market_brief=market_brief,
                )
                results.append(res)

        if changed:
            self._save_pending(pending)
        return results

    # ------------------------------------------------------------------
    # CORE PROPOSAL PROCESSOR: Agent 4 -> Agent 5 -> Firewall #2 (10 Gates × 2) -> MT5
    # ------------------------------------------------------------------
    def process_proposal_file(
        self,
        proposal_path: Path,
        code_reference_signals: list[dict[str, Any]] | None = None,
        market_brief: dict[str, Any] | None = None,
        now_utc: datetime | None = None,
        non_blocking_approval: bool = False,
    ) -> dict[str, Any]:
        """Xử lý 1 file JSON trong de_xuat/ qua đủ mọi chốt chặn Zero-Trust (Post-Audit Hardened)."""
        t0 = time.perf_counter()
        ref_utc = now_utc or datetime.now(timezone.utc)

        try:
            dx = strict_json_loads(proposal_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            self._log_flow(f"file-{proposal_path.stem}", "CHAN", f"file JSON không hợp lệ hoặc chứa NaN/Inf ({exc})")
            return {"status": "CHAN", "reason": "file không phải JSON hợp lệ"}

        if not isinstance(dx, dict):
            self._log_flow(f"file-{proposal_path.stem}", "CHAN", "đề xuất không phải đối tượng JSON")
            return {"status": "CHAN", "reason": "đề xuất không phải đối tượng JSON"}

        # Chaos Drill #5: Lỗi nguồn API (429) liên tiếp >= N lần (đếm bền vững không bị cắt ngang bởi mã khác!)
        if "loi" in dx:
            safe_err = redact_secrets(str(dx["loi"]))
            self._log_flow(f"loi-{proposal_path.stem}", "LOI_NGUON", safe_err)
            self._log_decision_jsonl(
                {"ma": "SYSTEM", "hanh_dong": "DUNG_NGOAI", "ly_do_ngan": "Lỗi nguồn dữ liệu hoặc API"},
                "khong_quyet_dinh",
                error_msg=safe_err,
            )
            max_err = int(self.nguong.get("loi_lien_tiep_toi_da", 3))
            streak = self._update_error_streak(increment=True)
            if streak >= max_err:
                append_stop_reason(self.stop_file, f"Nguồn đề xuất lỗi {streak} lần liên tiếp ({safe_err})")
                self._notify(f"Nguồn đề xuất lỗi {streak} lần liên tiếp -> ĐÃ BẬT FILE STOP. SL/TP cũ giữ nguyên ở máy chủ.")
            return {"status": "LOI_NGUON", "reason": safe_err}

        # Có đề xuất không phải lỗi nguồn -> đặt lại bộ đếm chuỗi lỗi API
        self._update_error_streak(increment=False)

        # Băm SHA-256 ID tất định (Idempotency — Chaos Drill #1)
        prop_id = pre_trade_gates.make_proposal_id(dx)
        if any(r.get("id") == prop_id for r in self._read_flow_log()):
            self._log_flow(prop_id, "TRUNG", "id đã xử lý, bỏ qua")
            return {"id": prop_id, "status": "TRUNG", "reason": "đề xuất trùng lặp"}

        self._log_flow(prop_id, "NHAN", proposal_path.name)

        # Kiểm Kill Switch Tầng 1 (File STOP — Chaos Drill #6)
        if self.stop_file.exists():
            self._log_flow(prop_id, "STOP", "đang có file STOP")
            return {"id": prop_id, "status": "STOP", "reason": "có file STOP"}

        # KIỂM SCHEMA TRƯỚC CẢ NHÁNH DUNG_NGOAI (chặn DUNG_NGOAI lén nhét "lot" hay "entry"!)
        allowed_syms = set(self.nguong.get("ten_ma_broker", {}).keys())
        ok_schema, schema_errs = pre_trade_gates.validate_proposal_schema(dx, allowed_syms)
        if not ok_schema:
            msg = "; ".join(schema_errs)
            self._log_flow(prop_id, "CHAN", msg)
            self._log_decision_jsonl(dx, "vi_pham_schema", latency_sec=time.perf_counter() - t0, error_msg=msg)
            self._notify(f"{prop_id} bị chặn (schema): {msg}")
            return {"id": prop_id, "status": "CHAN", "reason": msg}

        if dx.get("hanh_dong") == "DUNG_NGOAI":
            self._log_flow(prop_id, "KHONG_LENH", "agent chọn đứng ngoài")
            self._log_decision_jsonl(dx, "dat", latency_sec=time.perf_counter() - t0)
            return {"id": prop_id, "status": "KHONG_LENH"}

        # AGENT 4 PRE-TRADE PARITY AUDIT
        if code_reference_signals is not None:
            parity = reconciler.reconcile_signal_parity(
                [dx], code_reference_signals, max_missing_allowed=999, max_extra_allowed=0
            )
            if not parity.passed:
                msg = f"Agent 4 Parity VETO: đề xuất không khớp bộ quét code gốc ({parity.discrepancies})"
                self._log_flow(prop_id, "CHAN", msg)
                self._log_decision_jsonl(dx, "chan_parity", latency_sec=time.perf_counter() - t0, error_msg=msg)
                return {"id": prop_id, "status": "CHAN", "reason": msg}

        # AGENT 5 (CRO) LẦN 1
        ok_cro1, cro1, cro1_msg = self._run_cro_check(dx, ref_utc, market_brief=market_brief)
        if not ok_cro1 or cro1 is None:
            self._log_flow(prop_id, "CHAN", cro1_msg)
            self._log_decision_jsonl(dx, "chan_cro", latency_sec=time.perf_counter() - t0, error_msg=cro1_msg)
            self._notify(f"{prop_id} ({dx['ma']} {dx.get('khung', 'D1')} {dx['hanh_dong']}) {cro1_msg}")
            return {"id": prop_id, "status": "CHAN", "reason": cro1_msg}

        # CODE FIREWALL #2 — KIỂM LẦN 1 (10 điều kiện tất định + News Calendar)
        ev1 = dx.get("bang_chung_so") if isinstance(dx.get("bang_chung_so"), dict) else {}
        conf_mult1 = min(1.0, max(0.5, float(ev1.get("confluence_mult", 1.0) or 1.0)))
        news_wins1 = (
            news_calendar.get_active_news_windows_ict(ref_utc, self.config_dir, dx["ma"])
            if self.nguong.get("enable_news_calendar", True)
            else []
        )
        g1 = pre_trade_gates.run_ten_pre_trade_gates(
            proposal=dx,
            mt5_adapter=self.mt5,
            config=self.nguong,
            orders_sent_today=self._orders_sent_today(ref_utc),
            cro_risk_multiplier=min(1.0, cro1.risk_multiplier * conf_mult1),
            equity_day_file=self.logs_dir / "equity_dau_ngay.json",
            news_windows_ict=news_wins1,
            now_utc=ref_utc,
            stop_file=self.stop_file,
        )
        if not g1.passed:
            msg = "; ".join(g1.reasons)
            self._log_flow(prop_id, "CHAN", msg)
            self._log_decision_jsonl(dx, "chan_10gates", latency_sec=time.perf_counter() - t0, error_msg=msg)
            self._notify(f"{prop_id} ({dx['ma']} {dx.get('khung', 'D1')} {dx['hanh_dong']}) bị chặn (Lần 1): {msg}")
            return {"id": prop_id, "status": "CHAN", "reason": msg}

        lot_approved = g1.lot
        muc = int(self.nguong.get("muc", 1))

        # FAIL-CLOSED RÕ RÀNG CHO MỌI GIÁ TRỊ `muc`!
        if muc in (0, 1):
            self._log_flow(
                prop_id,
                "SHADOW_OK",
                f"{g1.broker_symbol} {dx['hanh_dong']} lot={lot_approved} risk=${g1.risk_usd} cro_mult={cro1.risk_multiplier}",
            )
            self._log_decision_jsonl(dx, "dat", latency_sec=time.perf_counter() - t0)
            return {
                "id": prop_id,
                "status": "SHADOW_OK",
                "lot": lot_approved,
                "risk_usd": g1.risk_usd,
                "cro_decision": cro1.decision,
            }
        elif muc == 2:
            timeout_min = int(self.nguong.get("han_duyet_phut", 10))
            ev = dx.get("bang_chung_so") if isinstance(dx.get("bang_chung_so"), dict) else {}
            exit_mode = str(ev.get("exit_mode", "be_2r"))
            swap_day = self._estimate_swap_usd_per_day(str(g1.broker_symbol), dx["hanh_dong"], lot_approved)
            swap_warn = f" · Swap ~${swap_day:+.2f}/đêm (T4 ×3)" if swap_day != 0.0 else " · Swap ~$0/đêm"
            msg_tg = (
                f"Đề xuất {prop_id} ({dx.get('chien_luoc', 'D1')} · {exit_mode})\n"
                f"{dx['ma']} {dx['khung']} {dx['hanh_dong']} · entry {dx['entry']} · SL {dx['sl']} · TP {dx['tp']}\n"
                f"lot {lot_approved} (code tính) · rủi ro ${g1.risk_usd}{swap_warn}\n"
                f"CRO {cro1.decision} ({cro1.risk_multiplier}×) | Lý do: {dx.get('ly_do_ngan', '')}\n"
                f"Hết hạn {timeout_min}p. Gõ /duyet {prop_id} hoặc /huy {prop_id}. Dừng: /stop"
            )
            self._notify(msg_tg)
            self._log_flow(prop_id, "CHO_DUYET")

            if non_blocking_approval:
                pending = self._load_pending()
                pending[prop_id] = {
                    "id": prop_id,
                    "created_utc": ref_utc.isoformat(timespec="seconds"),
                    "expires_at_utc": (ref_utc + timedelta(minutes=timeout_min)).isoformat(timespec="seconds"),
                    "lot_approved": lot_approved,
                    "risk_usd": g1.risk_usd,
                    "swap_usd_day": swap_day,
                    "exit_mode": exit_mode,
                    "proposal": dx,
                }
                self._save_pending(pending)
                return {"id": prop_id, "status": "CHO_DUYET", "lot": lot_approved, "risk_usd": g1.risk_usd}

            t_wait_start = time.perf_counter()
            ans = self.approval.wait_approval(prop_id, timeout_min * 60)
            wait_elapsed = time.perf_counter() - t_wait_start
            self._log_flow(prop_id, ans)
            if ans != "DUYET":
                self._log_decision_jsonl(dx, f"duyet_{ans.lower()}", latency_sec=time.perf_counter() - t0)
                return {"id": prop_id, "status": ans}
        elif muc == 3:
            wait_elapsed = 0.0
        else:
            msg = f"FAIL-CLOSED: Giá trị cấu hình 'muc' không hợp lệ ({muc}, chỉ cho phép 0, 1, 2, 3)"
            self._log_flow(prop_id, "CHAN", msg)
            append_stop_reason(self.stop_file, msg)
            return {"id": prop_id, "status": "CHAN", "reason": msg}

        now2_utc = (ref_utc + timedelta(seconds=wait_elapsed)) if now_utc is not None else datetime.now(timezone.utc)
        return self._execute_approved_proposal(
            prop_id=prop_id,
            dx=dx,
            lot_approved=lot_approved,
            now2_utc=now2_utc,
            t0=t0,
            market_brief=market_brief,
        )

    # ------------------------------------------------------------------
    # FULL CROSS-AUDIT CYCLE (All 7 Agents + Position Manager + Parallel Queue)
    # ------------------------------------------------------------------
    def run_cycle(
        self,
        ohlc_map: dict[str, pd.DataFrame],
        now_utc: datetime | None = None,
        max_stale_hours: float | None = None,
        ohlc_h4_map: dict[str, pd.DataFrame] | None = None,
    ) -> dict[str, Any]:
        ref_utc = now_utc or datetime.now(timezone.utc)
        cycle_id = ref_utc.strftime("%Y%m%dT%H%M%SZ")

        # 0. Kiểm tra bảo vệ tài khoản đầu chu kỳ (HWM, lỗ ngày -2%, DD -15%)
        guard_ok, guard_msg = self._enforce_cycle_account_guards(ref_utc)

        # 1. Agent 1: Data & Macro Sentinel (ngưỡng stale riêng BTC vs T2–T6, cả D1 & H4)
        brief = self.run_agent1_data_audit(ohlc_map, now_utc=ref_utc, max_stale_hours=max_stale_hours, ohlc_h4_map=ohlc_h4_map)

        # 1b. Position Manager (`be_2r` + `day_trail` + `partial_tp_1r` + `mean_revert_mid` + Time-Stop)
        pm_summary = position_manager.sync_and_manage_positions(
            mt5_adapter=self.mt5,
            ohlc_map=ohlc_map,
            nguong=self.nguong,
            state_dir=self.state_dir,
            journal_dir=self.journal_dir,
            strategy_matrix=self.strategy_matrix,
            log_flow_fn=self._log_flow,
            notify_fn=self._notify,
            ohlc_h4_map=ohlc_h4_map,
        )

        # 1c. Xử lý các kèo đang chờ duyệt song song trên Telegram trước
        pending_outcomes = self.process_pending_approvals(now_utc=ref_utc, market_brief=brief)

        # 2. Nếu STOP đang kích hoạt -> KHÔNG sinh thêm hàng loạt đề xuất rác, chỉ chạy Reconcile + Drift!
        outcomes = list(pending_outcomes)
        proposals: list[dict[str, Any]] = []
        if not self.stop_file.exists() and guard_ok:
            code_signals, proposals = self.run_agent2_scan_proposals(
                ohlc_map, brief, now_utc=ref_utc, ohlc_h4_map=ohlc_h4_map
            )
            for idx, prop in enumerate(proposals):
                pfile = self.proposals_dir / f"{cycle_id}_{idx:02d}_{prop['ma']}_{prop.get('khung', 'D1')}.json"
                atomic_write_text(pfile, json.dumps(prop, ensure_ascii=False, indent=2))

            for pfile in sorted(self.proposals_dir.glob("*.json")):
                self.approval.poll_stop()
                res = self.process_proposal_file(
                    pfile,
                    code_reference_signals=code_signals,
                    market_brief=brief,
                    now_utc=ref_utc,
                    non_blocking_approval=True,
                )
                outcomes.append({"file": pfile.name, **res})
                pfile.replace(self.processed_dir / pfile.name)

        # 4. Agent 4: Post-trade 3-way reconciliation
        rec_report = reconciler.reconcile_post_trade_three_way(
            log_path=self.flow_log,
            mt5_adapter=self.mt5,
            magic=int(self.nguong["magic"]),
            stop_file=self.stop_file,
        )

        # 5. Agent 6: Drift & Secret Watchdog (quét cả logs/, reports/ và state/!)
        xau_csv = self.root / "data" / "xauusd_d1_mt5.csv"
        if not xau_csv.exists():
            xau_csv = self.root / "data" / "xauusd_d1_paper.csv"
        drift_rep = drift_monitor.evaluate_weekly_drift(
            logs_dir=self.logs_dir,
            band_config_path=self.config_dir / "dai-binh-thuong.json",
            r_journal_csv=self.journal_dir / "r-lenh.csv",
            xau_d1_csv=xau_csv,
            stop_file=self.stop_file,
            auto_stop_on_breach=True,
            extra_secret_scan_dirs=[self.reports_dir, self.state_dir],
        )

        # 6. Agent 7: Cross-Audit Board Summary
        acc = self.mt5.account_info()
        summary = {
            "cycle_id": cycle_id,
            "timestamp_utc": ref_utc.isoformat(timespec="seconds"),
            "timestamp_vn": ref_utc.astimezone(pre_trade_gates.ICT).strftime("%Y-%m-%d %H:%M:%S +07:00"),
            "autonomy_level": self.nguong.get("muc", 1),
            "account_guard_ok": guard_ok,
            "account_guard_msg": guard_msg,
            "stop_active": self.stop_file.exists(),
            "account": {
                "demo": getattr(acc, "trade_mode", -1) == self.mt5.ACCOUNT_TRADE_MODE_DEMO if acc else False,
                "balance": getattr(acc, "balance", 0.0) if acc else 0.0,
                "equity": getattr(acc, "equity", 0.0) if acc else 0.0,
            },
            "agent1_data_safe": brief["all_safe"],
            "trad_market_open": brief["trad_market_open"],
            "agent2_new_bar_proposals": len(proposals),
            "position_manager": pm_summary,
            "pending_approvals_count": len(self._load_pending()),
            "outcomes": outcomes,
            "agent4_reconcile_ok": rec_report.ok,
            "agent6_drift_status": drift_rep.status,
            "agent6_out_of_band": drift_rep.out_of_band,
            "agent6_secret_leaks": len(drift_rep.secret_leaks),
        }
        atomic_write_text(self.reports_dir / "council_status.json", json.dumps(summary, ensure_ascii=False, indent=2))
        self._write_board_brief(summary, drift_rep)
        return summary

    def _write_board_brief(self, summary: dict[str, Any], drift_rep: drift_monitor.DriftReport) -> None:
        lines = [
            f"# Báo cáo Hội đồng Đa-Agent (Zero-Trust Council) — {summary['timestamp_vn']}",
            "",
            f"- **Mức tự chủ hiện tại:** Mức {summary['autonomy_level']} (`{'DEMO SHADOW' if summary['autonomy_level'] <= 1 else 'DEMO HITL/AUTO'}`)",
            f"- **Trạng thái Kill Switch (`STOP`):** `{'ĐANG KÍCH HOẠT' if summary['stop_active'] else 'AN TOÀN (OFF)'}`",
            f"- **Tài khoản MT5 Demo:** Balance `${summary['account']['balance']:,.2f}` | Equity `${summary['account']['equity']:,.2f}`",
            f"- **Lịch phiên T2–T6:** `{'ĐANG MỞ' if summary['trad_market_open'] else 'NGHỈ CUỐI TUẦN (chỉ chạy BTC 24/7)'}`",
            f"- **Agent 1 (Data Sentinel):** `{'AN TOÀN' if summary['agent1_data_safe'] else 'CẢNH BÁO DỮ LIỆU'}`",
            f"- **Agent 4 (3-Way Reconciler):** `{'KHỚP 100%' if summary['agent4_reconcile_ok'] else 'LỆCH — ĐÃ BẬT STOP'}`",
            f"- **Agent 6 (Drift & Secret Watchdog):** `{drift_rep.status}` | Secret leaks: `{len(drift_rep.secret_leaks)}` | Ngoài dải: `{drift_rep.out_of_band or 'Không'}`",
            "",
            "## Kết quả chu kỳ gần nhất",
        ]
        if summary["outcomes"]:
            for o in summary["outcomes"]:
                lines.append(f"- `{o['file']}` → **{o.get('status')}** {o.get('reason', o.get('detail', ''))}")
        else:
            lines.append("- *(Không có nến đóng D1 mới chưa xử lý hoặc đang nghỉ phiên / STOP)*")
        lines += [
            "",
            "---",
            "1. **Điều gì sẽ chứng minh báo cáo này sai:** Dữ liệu giá đầu vào lệch giờ máy chủ so với UTC thực tế hoặc xuất hiện deal khớp trực tiếp trên MT5 không mang `magic` của hệ thống.",
            "2. **3 rủi ro lớn nhất:** (a) Phí swap qua đêm & rollover CFD chưa trừ đủ trong giả lập paper; (b) Gap giá cuối tuần/tin đỏ xuyên qua mức SL máy chủ; (c) Tương quan giữa XAUUSD–USOIL–BTCUSD hội tụ về +1 trong khủng hoảng thanh khoản.",
            "3. **Đây là phân tích, không phải lệnh.**",
        ]
        atomic_write_text(self.reports_dir / "council_brief.md", "\n".join(lines))
