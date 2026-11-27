"""Kiểm tra nhanh kết nối Terminal MT5 Demo trên máy Windows (chỉ đọc, không gửi lệnh)."""
from __future__ import annotations

import os
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import MetaTrader5 as mt5


def main() -> None:
    path = os.environ.get("TL_MT5_PATH", "").strip('"')
    ok = mt5.initialize(path) if path else mt5.initialize()
    if not ok:
        raise SystemExit(f"Không kết nối được Terminal MT5: {mt5.last_error()}\nHãy cài & mở MetaTrader 5 đăng nhập tài khoản DEMO.")
    try:
        term = mt5.terminal_info()
        acc = mt5.account_info()
        print("Thư mục terminal  :", term.path if term else None)
        print("Kết nối máy chủ   :", term.connected if term else False)
        print("Nút AutoTrading   :", term.trade_allowed if term else False)
        print("tradeapi_disabled :", getattr(term, "tradeapi_disabled", None))
        print("Tài khoản DEMO    :", acc is not None and acc.trade_mode == mt5.ACCOUNT_TRADE_MODE_DEMO)
        if acc:
            print(f"Balance / Equity  : {acc.balance:,.2f} / {acc.equity:,.2f} {acc.currency}")
        import json
        from pathlib import Path

        cfg_p = Path(__file__).resolve().parents[1] / "config" / "nguong.json"
        broker_map = json.loads(cfg_p.read_text(encoding="utf-8-sig")).get("ten_ma_broker", {})
        for sym, b_sym in broker_map.items():
            mt5.symbol_select(b_sym, True)
            info = mt5.symbol_info(b_sym)
            if info:
                print(f"  {sym:7s} -> {b_sym:9s}: contract_size={info.trade_contract_size} | min_lot={info.volume_min} | step={info.volume_step} | digits={info.digits}")
            else:
                print(f"  {sym:7s} -> {b_sym:9s}: KHÔNG TÌM THẤY trong Market Watch")
    finally:
        mt5.shutdown()


if __name__ == "__main__":
    main()
