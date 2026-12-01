"""Code Firewall #2: 10 cổng kiểm định tất định trước lệnh (chạy 2 lần), chống trùng SHA-256, chống NaN/Inf và Fail-Closed."""
from __future__ import annotations

import hashlib
import json
import math
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import sizing

ICT = timezone(timedelta(hours=7))

ALLOWED_PROPOSAL_FIELDS = {
    "ma",
    "khung",
    "thoi_diem_utc",
    "hanh_dong",
    "entry",
    "sl",
    "tp",
    "phien_ban_prompt",
    "ly_do_ngan",
    "bang_chung_so",
    "chien_luoc",
}
REQUIRED_PROPOSAL_FIELDS = {"ma", "khung", "thoi_diem_utc", "hanh_dong", "entry", "sl", "tp", "phien_ban_prompt"}
VALID_ACTIONS = {"MUA", "BAN", "DUNG_NGOAI"}


def atomic_write_text(path: Path, content: str) -> None:
    """Ghi file nguyên tử (tmp + os.replace) để không bao giờ hỏng JSON khi mất điện hoặc ghi đồng thời."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def append_stop_reason(stop_file: Path, reason: str) -> None:
    """Ghi lý do STOP theo chế độ nối thêm — KHÔNG ghi đè nguyên nhân gốc và chống lặp dòng trùng liên tiếp."""
    ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
    clean_reason = reason.strip()
    stop_file.parent.mkdir(parents=True, exist_ok=True)
    if stop_file.exists():
        try:
            lines = [ln.strip() for ln in stop_file.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip()]
            if lines:
                last = lines[-1]
                last_reason = last.split("] ", 1)[1].strip() if last.startswith("[") and "] " in last else last
                if last_reason == clean_reason:
                    return  # Đã ghi nguyên nhân giống hệt ở dòng cuối -> không spam lặp mỗi 5 phút
        except OSError:
            pass
    with stop_file.open("a", encoding="utf-8") as f:
        f.write(f"[{ts}] {clean_reason}\n")


def strict_json_loads(raw_text: str) -> Any:
    """Parse JSON nghiêm ngặt: TỪ CHỐI NaN, Infinity, -Infinity (chống lỗ hổng so sánh NaN trong Python)."""
    def _reject_const(val: str) -> Any:
        raise ValueError(f"Giá trị số JSON không hợp lệ: {val}")

    return json.loads(raw_text, parse_constant=_reject_const)


def make_proposal_id(proposal: dict[str, Any]) -> str:
    """ID 8 ký tự băm SHA-256 do CODE tự sinh — Agent không chọn ID.
    Nếu có `bang_chung_so.last_closed_bar` (chuẩn D1/H4), băm theo nến đóng để chạy lặp 24/7 luôn giữ nguyên ID (Idempotency).
    """
    evidence = proposal.get("bang_chung_so")
    bar_key = (
        evidence.get("last_closed_bar")
        if isinstance(evidence, dict) and evidence.get("last_closed_bar")
        else proposal.get("thoi_diem_utc")
    )
    parts = [
        str(proposal.get("ma")),
        str(proposal.get("khung")),
        str(bar_key),
        str(proposal.get("hanh_dong")),
        str(proposal.get("phien_ban_prompt")),
    ]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:8]


def _is_finite_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def validate_proposal_schema(
    proposal: Any, allowed_symbols: set[str]
) -> tuple[bool, list[str]]:
    """Kiểm tra schema chặt: cấm trường lạ (đặc biệt 'lot' và 'id'), cấm NaN/Inf, kiểm mã, kiểm hướng SL/TP."""
    errors: list[str] = []
    if not isinstance(proposal, dict):
        return False, ["đề xuất không phải đối tượng JSON"]

    extra = sorted(set(proposal.keys()) - ALLOWED_PROPOSAL_FIELDS)
    if extra:
        errors.append(f"trường không cho phép: {extra}")

    missing = sorted(REQUIRED_PROPOSAL_FIELDS - set(proposal.keys()))
    if missing:
        errors.append(f"thiếu trường bắt buộc: {missing}")

    if errors:
        return False, errors

    ma = proposal.get("ma")
    if ma not in allowed_symbols:
        errors.append(f"mã ngoài danh sách cho phép: {ma}")

    action = proposal.get("hanh_dong")
    if action not in VALID_ACTIONS:
        errors.append(f"hanh_dong không hợp lệ: {action}")
        return False, errors

    entry, sl, tp = proposal.get("entry"), proposal.get("sl"), proposal.get("tp")
    if action == "DUNG_NGOAI":
        if entry is not None or sl is not None or tp is not None:
            errors.append("DUNG_NGOAI bắt buộc entry, sl, tp phải là null")
        return len(errors) == 0, errors

    if not _is_finite_number(entry) or not _is_finite_number(sl):
        errors.append("thiếu entry hoặc SL dạng số hữu hạn")
        return False, errors
    if not _is_finite_number(tp):
        errors.append("thiếu TP dạng số hữu hạn")
        return False, errors

    e_f, s_f, t_f = float(entry), float(sl), float(tp)
    if e_f <= 0 or s_f <= 0 or t_f <= 0:
        errors.append("entry, SL, TP phải > 0")
    if action == "MUA":
        if s_f >= e_f:
            errors.append("MUA nhưng SL >= entry (SL sai phía)")
        if t_f <= e_f:
            errors.append("MUA nhưng TP <= entry (TP sai phía)")
    elif action == "BAN":
        if s_f <= e_f:
            errors.append("BAN nhưng SL <= entry (SL sai phía)")
        if t_f >= e_f:
            errors.append("BAN nhưng TP >= entry (TP sai phía)")

    return len(errors) == 0, errors


def _in_vn_time_windows(now_ict: datetime, windows: list[list[str]]) -> bool:
    for pair in windows:
        if len(pair) != 2:
            continue
        start_s, end_s = pair
        try:
            if len(start_s) == 5:  # "HH:MM" hàng ngày (hỗ trợ cả khung vắt qua nửa đêm VD 23:30-00:30)
                hh1, mm1 = map(int, start_s.split(":"))
                hh2, mm2 = map(int, end_s.split(":"))
                t_now = now_ict.hour * 60 + now_ict.minute
                t1, t2 = hh1 * 60 + mm1, hh2 * 60 + mm2
                if t1 <= t2:
                    if t1 <= t_now <= t2:
                        return True
                else:
                    if t_now >= t1 or t_now <= t2:
                        return True
            else:
                b1 = datetime.strptime(start_s, "%Y-%m-%d %H:%M").replace(tzinfo=ICT)
                b2 = datetime.strptime(end_s, "%Y-%m-%d %H:%M").replace(tzinfo=ICT)
                if b1 <= now_ict <= b2:
                    return True
        except ValueError:
            continue
    return False


def get_or_init_day_start_equity(
    equity_now: float,
    state_file: Path,
    now_ict: datetime | None = None,
    stop_file: Path | None = None,
) -> float:
    """Lưu nguyên tử equity đầu ngày (giờ VN). FAIL-CLOSED nếu file state bị hỏng (không tự reset xóa lỗ ngày!)."""
    today = (now_ict or datetime.now(ICT)).date().isoformat()
    if state_file.exists():
        try:
            d = strict_json_loads(state_file.read_text(encoding="utf-8"))
            if not isinstance(d, dict) or not _is_finite_number(d.get("equity")) or float(d["equity"]) <= 0:
                raise ValueError("cấu trúc equity_dau_ngay.json không hợp lệ")
            if d.get("ngay") == today:
                return float(d["equity"])
        except (OSError, ValueError) as exc:
            if stop_file is not None:
                append_stop_reason(stop_file, f"FAIL-CLOSED: {state_file.name} bị hỏng ({exc})")
            raise RuntimeError(f"FAIL-CLOSED: {state_file} bị hỏng — từ chối tự reset lỗ ngày") from exc
    atomic_write_text(state_file, json.dumps({"ngay": today, "equity": float(equity_now)}, ensure_ascii=False))
    return float(equity_now)


@dataclass
class GateCheckResult:
    passed: bool
    reasons: list[str] = field(default_factory=list)
    lot: float = 0.0
    risk_usd: float = 0.0
    broker_symbol: str | None = None
    live_price: float | None = None
    live_spread: float | None = None


def run_ten_pre_trade_gates(
    proposal: dict[str, Any],
    mt5_adapter: Any,
    config: dict[str, Any],
    orders_sent_today: int,
    cro_risk_multiplier: float = 1.0,
    equity_day_file: Path = Path("logs/equity_dau_ngay.json"),
    news_windows_ict: list[list[str]] | None = None,
    now_utc: datetime | None = None,
    stop_file: Path | None = None,
    max_tick_age_sec: int | None = None,
) -> GateCheckResult:
    """10 Cổng kiểm định tất định chuẩn Trade Lab (Bài 18) — 1 cổng không đạt là CHẶN (Fail-Closed)."""
    reasons: list[str] = []
    ref_utc = now_utc or datetime.now(timezone.utc)
    ref_ict = ref_utc.astimezone(ICT)

    # Cổng 1: Tài khoản DEMO bắt buộc + đơn vị tiền tệ USD (Fail-Closed nếu không đọc được)
    acc = mt5_adapter.account_info()
    term = mt5_adapter.terminal_info()
    if acc is None or getattr(acc, "trade_mode", None) != mt5_adapter.ACCOUNT_TRADE_MODE_DEMO:
        return GateCheckResult(False, ["[Cổng 1] Không xác nhận được tài khoản MT5 DEMO"])
    currency = str(getattr(acc, "currency", "USD") or "USD").upper()
    if currency != "USD":
        return GateCheckResult(False, [f"[Cổng 1] Tiền tệ tài khoản {currency} != USD (chưa cấu hình tỷ giá quy đổi)"])

    # Cổng 2: Terminal đang kết nối, bật AutoTrading & không bật cờ chặn Python API
    if term is None or not getattr(term, "connected", False):
        return GateCheckResult(False, ["[Cổng 2] Terminal MT5 không kết nối máy chủ"])
    if not getattr(term, "trade_allowed", False):
        reasons.append("[Cổng 2] Nút AutoTrading / Algo Trading đang tắt")
    if getattr(term, "tradeapi_disabled", False):
        reasons.append("[Cổng 2] MT5 đang bật Disable automatic trading through external Python API")

    # Cổng 3: Schema hợp lệ (cấm 'lot'/'id'/NaN/Inf) & đề xuất còn tươi
    allowed_syms = set(config.get("ten_ma_broker", {}).keys())
    ok_schema, schema_errs = validate_proposal_schema(proposal, allowed_syms)
    if not ok_schema:
        return GateCheckResult(False, [f"[Cổng 3] {e}" for e in schema_errs])

    if proposal["hanh_dong"] == "DUNG_NGOAI":
        return GateCheckResult(False, ["[Cổng 3] Đề xuất là DUNG_NGOAI"])

    try:
        prop_dt = datetime.fromisoformat(str(proposal["thoi_diem_utc"]).replace("Z", "+00:00"))
        if prop_dt.tzinfo is None:
            prop_dt = prop_dt.replace(tzinfo=timezone.utc)
        age_min = (ref_utc - prop_dt).total_seconds() / 60.0
    except (TypeError, ValueError):
        age_min = None

    max_age = float(config.get("tuoi_de_xuat_toi_da_phut", 30))
    if age_min is None or age_min < -2.0 or age_min > max_age:
        return GateCheckResult(False, [f"[Cổng 3] thoi_diem_utc thiếu, sai dạng hoặc quá cũ ({age_min} phút)"])

    # Cổng 4: Đủ ngưỡng cấu hình cho mã + thông số hợp đồng live + tick còn tươi
    ma = proposal["ma"]
    chieu = proposal["hanh_dong"]
    entry = float(proposal["entry"])
    sl = float(proposal["sl"])
    tp = float(proposal["tp"])
    ma_broker = config.get("ten_ma_broker", {}).get(ma)
    tran_lot = config.get("tran_lot", {}).get(ma)
    tran_spread = config.get("tran_spread_gia", {}).get(ma)
    lech_toi_da = config.get("lech_gia_toi_da", {}).get(ma)
    if None in (ma_broker, tran_lot, tran_spread, lech_toi_da):
        return GateCheckResult(False, [f"[Cổng 4] config thiếu ngưỡng an toàn cho mã {ma}"])

    mt5_adapter.symbol_select(ma_broker, True)
    info = mt5_adapter.symbol_info(ma_broker)
    tick = mt5_adapter.symbol_info_tick(ma_broker)
    if info is None or tick is None:
        return GateCheckResult(False, [f"[Cổng 4] Không đọc được symbol_info hoặc tick cho {ma_broker}"])

    sym_trade_mode = getattr(info, "trade_mode", 4)
    if sym_trade_mode is not None and int(sym_trade_mode) == 0:  # SYMBOL_TRADE_MODE_DISABLED
        return GateCheckResult(False, [f"[Cổng 4] Mã {ma_broker} đang bị khóa giao dịch trên máy chủ"])

    if max_tick_age_sec is not None and getattr(tick, "time", None):
        tick_age = abs(time.time() - float(tick.time))
        if tick_age > max_tick_age_sec:
            reasons.append(f"[Cổng 4] Tick giá của {ma_broker} quá cũ ({tick_age:.0f}s > {max_tick_age_sec}s)")

    contract_size = float(getattr(info, "trade_contract_size", 0.0) or 0.0)
    if ma in set(config.get("require_live_contract_size", ["USOIL"])) and contract_size <= 0:
        return GateCheckResult(False, [f"[Cổng 4] Thiếu trade_contract_size thực tế từ MT5 cho {ma}"])
    if contract_size <= 0:
        contract_size = float(config.get("contract_size_fallback", {}).get(ma, 0.0))
    if contract_size <= 0:
        return GateCheckResult(False, [f"[Cổng 4] contract_size <= 0 cho {ma}"])

    # Cổng 5: Spread live
    live_spread = float(tick.ask) - float(tick.bid)
    if not math.isfinite(live_spread) or live_spread < 0 or live_spread > float(tran_spread):
        reasons.append(f"[Cổng 5] Spread {live_spread:.5f} vượt trần {tran_spread}")

    # Cổng 6: Giá chạy lệch khỏi entry & SL/TP đều đúng phía + vượt trade_stops_level của broker
    live_price = float(tick.ask) if chieu == "MUA" else float(tick.bid)
    if not math.isfinite(live_price) or live_price <= 0:
        return GateCheckResult(False, ["[Cổng 6] Giá live không hợp lệ"])
    if abs(live_price - entry) > float(lech_toi_da):
        reasons.append(f"[Cổng 6] Giá live {live_price} đã chạy xa entry {entry} (> {lech_toi_da})")
    if (chieu == "MUA" and sl >= live_price) or (chieu == "BAN" and sl <= live_price):
        return GateCheckResult(False, reasons + ["[Cổng 6] SL sai phía so với giá live hiện tại"])
    if (chieu == "MUA" and tp <= live_price) or (chieu == "BAN" and tp >= live_price):
        return GateCheckResult(False, reasons + ["[Cổng 6] TP sai phía so với giá live hiện tại"])
    min_stop_dist = float(getattr(info, "trade_stops_level", 0) or 0) * float(getattr(info, "point", 0.0) or 0.0)
    if abs(live_price - sl) < min_stop_dist:
        reasons.append(f"[Cổng 6] SL gần hơn trade_stops_level tối thiểu ({min_stop_dist})")
    if abs(tp - live_price) < min_stop_dist:
        reasons.append(f"[Cổng 6] TP gần hơn trade_stops_level tối thiểu ({min_stop_dist})")

    # Cổng 7: Số vị thế mở mang magic của hệ thống (lỗi đọc -> KHÔNG coi là 0!)
    positions = mt5_adapter.positions_get()
    if positions is None:
        return GateCheckResult(False, reasons + ["[Cổng 7] Fail-Closed: không đọc được danh sách vị thế MT5"])
    magic = int(config["magic"])
    open_cnt = sum(1 for p in positions if getattr(p, "magic", None) == magic)
    if open_cnt >= int(config.get("so_vi_the_toi_da", 1)):
        reasons.append(f"[Cổng 7] Đã có {open_cnt} vị thế mở của hệ thống (trần {config['so_vi_the_toi_da']})")

    # Cổng 8: Trần lỗ trong ngày (-2% so với equity đầu ngày giờ VN — tính trên Bankroll thực nếu dùng fixed_usd)
    try:
        day_start_eq = get_or_init_day_start_equity(
            float(acc.equity), equity_day_file, now_ict=ref_ict, stop_file=stop_file
        )
    except RuntimeError as exc:
        return GateCheckResult(False, reasons + [f"[Cổng 8] {exc}"])

    max_daily_loss = float(config.get("tran_lo_ngay_phan_tram", 2.0)) / 100.0
    is_fixed_mode = str(config.get("risk_mode", "pct_equity")).lower() == "fixed_usd"
    bankroll_cfg = float(config.get("virtual_bankroll_usd", 0.0)) if is_fixed_mode else 0.0
    loss_denom = max(day_start_eq, bankroll_cfg) if is_fixed_mode and bankroll_cfg > 0 else day_start_eq
    if loss_denom > 0 and (day_start_eq - float(acc.equity)) >= loss_denom * max_daily_loss:
        reasons.append(f"[Cổng 8] Chạm trần lỗ ngày -{max_daily_loss:.1%} (trên ${loss_denom:,.0f}): chặn lệnh mới đến hết ngày")

    # Cổng 9: Khung giờ tránh tin & khung giờ giãn spread đổi ngày (04:00-06:00 VN)
    combined_news = list(config.get("khung_tranh_tin_ict", [])) + list(news_windows_ict or [])
    if _in_vn_time_windows(ref_ict, combined_news):
        reasons.append("[Cổng 9] Đang trong khung giờ tránh tin đỏ (CPI/NFP/FOMC/EIA)")
    if not ma.upper().startswith(("BTC", "ETH")) and _in_vn_time_windows(
        ref_ict, config.get("khung_gian_spread_vn", [["04:00", "06:00"]])
    ):
        reasons.append("[Cổng 9] Đang trong khung giờ chuyển ngày giãn spread (04:00-06:00 VN)")

    # Cổng 10: Trần số lệnh/ngày, Tính lot bảo thủ 2 cách (hỗ trợ Fixed USD $20 + Collateral Cap) & Free Margin Guard!
    if orders_sent_today >= int(config.get("tran_lenh_moi_ngay", 3)):
        reasons.append(f"[Cổng 10] Đã đủ trần {config['tran_lenh_moi_ngay']} lệnh trong ngày")

    if cro_risk_multiplier <= 0.0:
        reasons.append("[Cổng 10] CRO risk_multiplier <= 0 (VETO)")
        return GateCheckResult(False, reasons, broker_symbol=ma_broker, live_price=live_price, live_spread=live_spread)

    risk_budget_usd, eff_bankroll, budget_err = sizing.resolve_risk_budget(
        broker_equity_usd=float(acc.equity),
        broker_balance_usd=float(acc.balance),
        config=config,
        cro_risk_multiplier=cro_risk_multiplier,
        symbol=ma,
    )
    if budget_err:
        return GateCheckResult(False, reasons + [f"[Cổng 10] {budget_err}"], broker_symbol=ma_broker, live_price=live_price, live_spread=live_spread)

    tick_size = float(getattr(info, "trade_tick_size", 0.0) or getattr(info, "point", 0.01))
    tick_val_loss = float(getattr(info, "trade_tick_value_loss", 0.0) or (tick_size * contract_size))
    vol_step = float(getattr(info, "volume_step", 0.01) or 0.01)
    vol_min = float(getattr(info, "volume_min", 0.01) or 0.01)
    spread_cost_usd_per_lot = (max(0.0, live_spread) / tick_size) * tick_val_loss if tick_size > 0 else 0.0
    cur_prof = str(getattr(info, "currency_profit", "") or "").upper()
    cur_base = str(getattr(info, "currency_base", "") or "").upper()
    if cur_prof == "USD" or (not cur_prof and not ma.upper().startswith("USD")):
        quote_to_usd = 1.0
    elif cur_base == "USD" or ma.upper().startswith("USD"):
        quote_to_usd = 1.0 / max(min(live_price, sl), 1e-9)
    else:
        quote_to_usd = tick_val_loss / max(tick_size * contract_size, 1e-12)

    try:
        lot, risk_usd = sizing.calc_dual_conservative_lot(
            equity_usd=eff_bankroll,
            risk_pct=risk_budget_usd / max(eff_bankroll, 1.0),
            entry_live=live_price,
            stop=sl,
            contract_size=contract_size,
            tick_size=tick_size,
            tick_value_loss=tick_val_loss,
            max_lot_cap=float(tran_lot),
            volume_step=vol_step,
            volume_min=vol_min,
            cost_usd_per_lot=spread_cost_usd_per_lot,
            quote_to_usd=quote_to_usd,
            risk_usd_override=risk_budget_usd,
        )
    except ValueError as exc:
        return GateCheckResult(False, reasons + [f"[Cổng 10] Lỗi tính lot: {exc}"])

    if lot < vol_min or lot <= 0.0:
        reasons.append(f"[Cổng 10] Lot tính ra ({lot}) dưới mức tối thiểu {vol_min} (ngân sách ${risk_budget_usd:.2f} không đủ)")
    else:
        # Cổng 10b — Margin Guard (Cực kỳ quan trọng khi chạy vốn ký quỹ thấp $500!)
        free_margin = getattr(acc, "margin_free", None)
        if free_margin is not None and hasattr(mt5_adapter, "order_calc_margin"):
            o_type = mt5_adapter.ORDER_TYPE_BUY if chieu == "MUA" else mt5_adapter.ORDER_TYPE_SELL
            req_margin = mt5_adapter.order_calc_margin(o_type, ma_broker, lot, live_price)
            mult_m = float(config.get("min_free_margin_multiplier", 2.0))
            if req_margin is not None and float(free_margin) < float(req_margin) * mult_m + risk_usd:
                reasons.append(
                    f"[Cổng 10] Không đủ Free Margin (${float(free_margin):.2f} < {mult_m:.1f}×margin ${float(req_margin):.2f} + SL ${risk_usd:.2f})"
                )

    if reasons:
        return GateCheckResult(
            False, reasons, lot=0.0, risk_usd=0.0, broker_symbol=ma_broker, live_price=live_price, live_spread=live_spread
        )

    return GateCheckResult(
        True, [], lot=lot, risk_usd=risk_usd, broker_symbol=ma_broker, live_price=live_price, live_spread=live_spread
    )
