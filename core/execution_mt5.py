"""Lớp kết nối MT5 Demo thật (Fail-Closed, chuẩn digits & filling_mode động) + Paper MT5 Simulator đa vị thế."""
from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .pre_trade_gates import atomic_write_text


@dataclass
class AccountInfo:
    trade_mode: int
    balance: float
    equity: float
    login: int = 9990001
    currency: str = "USD"
    margin: float = 0.0
    margin_free: float | None = None
    leverage: int = 100

    def __post_init__(self) -> None:
        if self.margin_free is None:
            self.margin_free = max(0.0, float(self.equity) - float(self.margin))


@dataclass
class TerminalInfo:
    path: str
    connected: bool = True
    trade_allowed: bool = True
    tradeapi_disabled: bool = False


@dataclass
class SymbolInfo:
    name: str
    trade_contract_size: float
    point: float
    trade_tick_size: float
    trade_tick_value_loss: float
    digits: int = 2
    volume_min: float = 0.01
    volume_step: float = 0.01
    trade_stops_level: int = 0
    filling_mode: int = 7  # bitmask hỗ trợ FOK (1) | IOC (2) | RETURN (4)
    trade_mode: int = 4    # SYMBOL_TRADE_MODE_FULL


@dataclass
class TickInfo:
    bid: float
    ask: float
    time: int


@dataclass
class PositionInfo:
    ticket: int
    symbol: str
    volume: float
    price_open: float
    sl: float
    tp: float
    magic: int
    comment: str
    type: int  # 0=BUY, 1=SELL


@dataclass
class DealInfo:
    ticket: int
    symbol: str
    volume: float
    price: float
    magic: int
    comment: str
    time: int
    profit: float = 0.0
    position_id: int = 0
    entry: int = 0


@dataclass
class OrderResult:
    retcode: int
    comment: str = "Done"
    order: int = 0
    deal: int = 0
    price: float = 0.0


def normalize_price(price: float, info: Any) -> float:
    """Làm tròn giá (price/sl/tp) đúng theo `digits` và bước `point` của broker MT5 để tránh 10015/10016."""
    digits = int(getattr(info, "digits", 2) or 2)
    point = float(getattr(info, "point", 0.0) or 0.0)
    if point > 0:
        snapped = round(price / point) * point
        return round(snapped, digits)
    return round(price, digits)


def resolve_filling_mode(mt5_adapter: Any, info: Any, preferred: str = "RETURN") -> int:
    """Chọn kiểu khớp (FOK/IOC/RETURN) theo bitmask `info.filling_mode` của broker (tránh lỗi 10030)."""
    fok = getattr(mt5_adapter, "ORDER_FILLING_FOK", 0)
    ioc = getattr(mt5_adapter, "ORDER_FILLING_IOC", 1)
    ret = getattr(mt5_adapter, "ORDER_FILLING_RETURN", 2)
    mask = int(getattr(info, "filling_mode", 0) or 0)

    pref_map = {
        "FOK": (1, fok),
        "IOC": (2, ioc),
        "RETURN": (4, ret),
    }
    p_upper = preferred.upper()
    if p_upper in pref_map:
        bit, mode_val = pref_map[p_upper]
        if mask == 0 or (mask & bit):
            return mode_val
    # Fallback theo thứ tự hỗ trợ thật của sàn
    if mask & 2:
        return ioc
    if mask & 1:
        return fok
    return ret


class PaperMT5Adapter:
    """Bộ giả lập MT5 Demo tất định (contract_size, digits, BID/ASK, magic, comment ai-<id>, server-side SL/TP đa mã)."""

    ACCOUNT_TRADE_MODE_DEMO = 0
    ACCOUNT_TRADE_MODE_REAL = 2
    TRADE_ACTION_DEAL = 1
    TRADE_ACTION_SLTP = 6
    ORDER_TYPE_BUY = 0
    ORDER_TYPE_SELL = 1
    ORDER_TIME_GTC = 0
    ORDER_FILLING_FOK = 0
    ORDER_FILLING_IOC = 1
    ORDER_FILLING_RETURN = 2
    TRADE_RETCODE_DONE = 10009

    def __init__(
        self,
        balance: float = 10_000.0,
        terminal_path: str = r"C:\Program Files\MetaTrader 5",
        state_file: Path | None = None,
        is_demo: bool = True,
    ) -> None:
        self.terminal_path = terminal_path
        self.state_file = state_file
        self.account = AccountInfo(
            trade_mode=self.ACCOUNT_TRADE_MODE_DEMO if is_demo else self.ACCOUNT_TRADE_MODE_REAL,
            balance=balance,
            equity=balance,
        )
        self.terminal = TerminalInfo(path=terminal_path, connected=True, trade_allowed=True)
        self.symbols: dict[str, SymbolInfo] = {
            "XAUUSD": SymbolInfo("XAUUSD", 100.0, 0.01, 0.01, 1.0, digits=2, trade_stops_level=10),
            "USOIL": SymbolInfo("USOIL", 100.0, 0.01, 0.01, 1.0, digits=2, trade_stops_level=5),
            "BTCUSD": SymbolInfo("BTCUSD", 1.0, 0.01, 0.01, 0.01, digits=2, trade_stops_level=50),
            "GBPUSD": SymbolInfo("GBPUSD", 100000.0, 0.00001, 0.00001, 1.0, digits=5, trade_stops_level=10),
            "EURUSD": SymbolInfo("EURUSD", 100000.0, 0.00001, 0.00001, 1.0, digits=5, trade_stops_level=10),
        }
        now_ts = int(time.time())
        self.ticks: dict[str, TickInfo] = {
            "XAUUSD": TickInfo(2650.00, 2650.30, now_ts),
            "USOIL": TickInfo(70.00, 70.03, now_ts),
            "BTCUSD": TickInfo(90000.00, 90025.00, now_ts),
            "GBPUSD": TickInfo(1.27000, 1.27015, now_ts),
            "EURUSD": TickInfo(1.08000, 1.08010, now_ts),
        }
        self._positions: list[PositionInfo] = []
        self._deals: list[DealInfo] = []
        self._next_ticket = 100001
        self.order_send_calls = 0
        self.fail_next_order_send_none = False
        if self.state_file and self.state_file.exists():
            self._load_state()

    def initialize(self, path: str | None = None) -> bool:
        return True

    def shutdown(self) -> None:
        self._save_state()

    def last_error(self) -> tuple[int, str]:
        return (0, "OK")

    def account_info(self) -> AccountInfo:
        return self.account

    def terminal_info(self) -> TerminalInfo:
        return self.terminal

    def symbol_select(self, symbol: str, enable: bool = True) -> bool:
        return symbol in self.symbols

    def symbol_info(self, symbol: str) -> SymbolInfo | None:
        return self.symbols.get(symbol)

    def symbol_info_tick(self, symbol: str) -> TickInfo | None:
        return self.ticks.get(symbol)

    def set_tick(self, symbol: str, bid: float, ask: float) -> None:
        self.ticks[symbol] = TickInfo(bid=bid, ask=ask, time=int(time.time()))
        self._update_mtm_and_server_stops(symbol, bid, ask)

    def positions_get(self) -> list[PositionInfo] | None:
        return list(self._positions)

    def history_deals_get(self, date_from: int, date_to: int) -> list[DealInfo] | None:
        return [d for d in self._deals if date_from <= d.time <= date_to]

    def order_check(self, request: dict[str, Any]) -> OrderResult:
        if request.get("symbol") not in self.symbols:
            return OrderResult(retcode=10013, comment="Unknown symbol")
        if float(request.get("volume", 0)) < self.symbols[request["symbol"]].volume_min:
            return OrderResult(retcode=10014, comment="Invalid volume")
        return OrderResult(retcode=0, comment="Done")

    def order_calc_margin(self, action: int, symbol: str, volume: float, price: float) -> float | None:
        info = self.symbols.get(symbol)
        if info is None or volume <= 0 or price <= 0:
            return None
        lev = max(1, int(getattr(self.account, "leverage", 100) or 100))
        notional = float(volume) * float(info.trade_contract_size) * float(price)
        if symbol.upper().startswith("USD"):
            notional = float(volume) * float(info.trade_contract_size)
        return round(notional / lev, 2)

    def order_send(self, request: dict[str, Any]) -> OrderResult | None:
        self.order_send_calls += 1
        if self.fail_next_order_send_none:
            return None
        if request.get("action") == self.TRADE_ACTION_SLTP:
            pos_ticket = int(request.get("position", 0))
            for p in self._positions:
                if p.ticket == pos_ticket:
                    p.sl = float(request.get("sl", p.sl))
                    p.tp = float(request.get("tp", p.tp))
                    self._save_state()
                    return OrderResult(retcode=self.TRADE_RETCODE_DONE, comment="SLTP modified", order=pos_ticket)
            return OrderResult(retcode=10013, comment="Position not found")
        if request.get("action") == self.TRADE_ACTION_DEAL and int(request.get("position", 0) or 0) > 0:
            pos_ticket = int(request["position"])
            for idx, p in enumerate(self._positions):
                if p.ticket == pos_ticket:
                    info = self.symbols[p.symbol]
                    tick = self.ticks[p.symbol]
                    close_vol = round(min(float(request.get("volume", p.volume)), p.volume), 4)
                    if close_vol <= 0:
                        return OrderResult(retcode=10014, comment="Invalid close volume")
                    close_px = tick.bid if p.type == self.ORDER_TYPE_BUY else tick.ask
                    pnl = (
                        (close_px - p.price_open) if p.type == self.ORDER_TYPE_BUY else (p.price_open - close_px)
                    ) * close_vol * info.trade_contract_size
                    self.account.balance = round(self.account.balance + pnl, 2)
                    rem_vol = round(p.volume - close_vol, 4)
                    deal_tk = self._next_ticket
                    self._next_ticket += 1
                    is_partial = rem_vol > 1e-6
                    suffix = "-partial" if is_partial else "-close"
                    self._deals.append(
                        DealInfo(
                            ticket=deal_tk,
                            symbol=p.symbol,
                            volume=close_vol,
                            price=close_px,
                            magic=p.magic,
                            comment=f"{p.comment}{suffix}",
                            time=int(time.time()),
                            profit=round(pnl, 2),
                            position_id=p.ticket,
                            entry=1,
                        )
                    )
                    if is_partial:
                        p.volume = rem_vol
                    else:
                        self._positions.pop(idx)
                    self._update_mtm_and_server_stops(p.symbol, tick.bid, tick.ask)
                    self._save_state()
                    return OrderResult(
                        retcode=self.TRADE_RETCODE_DONE,
                        comment="Partial close" if is_partial else "Position closed",
                        order=pos_ticket,
                        deal=deal_tk,
                        price=close_px,
                    )
            return OrderResult(retcode=10013, comment="Position not found")
        sym = request["symbol"]
        tick = self.ticks[sym]
        is_buy = request["type"] == self.ORDER_TYPE_BUY
        fill_price = tick.ask if is_buy else tick.bid
        ticket = self._next_ticket
        self._next_ticket += 1
        pos = PositionInfo(
            ticket=ticket,
            symbol=sym,
            volume=float(request["volume"]),
            price_open=fill_price,
            sl=float(request["sl"]),
            tp=float(request["tp"]),
            magic=int(request["magic"]),
            comment=str(request.get("comment", "")),
            type=request["type"],
        )
        self._positions.append(pos)
        deal = DealInfo(
            ticket=ticket + 500000,
            symbol=sym,
            volume=pos.volume,
            price=fill_price,
            magic=pos.magic,
            comment=pos.comment,
            time=int(time.time()),
        )
        self._deals.append(deal)
        self._save_state()
        return OrderResult(retcode=self.TRADE_RETCODE_DONE, comment="Done", order=ticket, deal=deal.ticket, price=fill_price)

    def _update_mtm_and_server_stops(self, updated_symbol: str, bid: float, ask: float) -> None:
        still_open: list[PositionInfo] = []
        floating = 0.0
        for p in self._positions:
            info = self.symbols[p.symbol]
            t_cur = self.ticks.get(p.symbol)
            cur_bid = bid if p.symbol == updated_symbol else (t_cur.bid if t_cur else p.price_open)
            cur_ask = ask if p.symbol == updated_symbol else (t_cur.ask if t_cur else p.price_open)
            if p.symbol == updated_symbol:
                if p.type == self.ORDER_TYPE_BUY and (cur_bid <= p.sl or cur_bid >= p.tp):
                    close_px = p.sl if cur_bid <= p.sl else p.tp
                    pnl = (close_px - p.price_open) * p.volume * info.trade_contract_size
                    self.account.balance = round(self.account.balance + pnl, 2)
                    self._deals.append(
                        DealInfo(
                            self._next_ticket, p.symbol, p.volume, close_px, p.magic, p.comment + "-close",
                            int(time.time()), round(pnl, 2), position_id=p.ticket, entry=1,
                        )
                    )
                    self._next_ticket += 1
                    continue
                if p.type == self.ORDER_TYPE_SELL and (cur_ask >= p.sl or cur_ask <= p.tp):
                    close_px = p.sl if cur_ask >= p.sl else p.tp
                    pnl = (p.price_open - close_px) * p.volume * info.trade_contract_size
                    self.account.balance = round(self.account.balance + pnl, 2)
                    self._deals.append(
                        DealInfo(
                            self._next_ticket, p.symbol, p.volume, close_px, p.magic, p.comment + "-close",
                            int(time.time()), round(pnl, 2), position_id=p.ticket, entry=1,
                        )
                    )
                    self._next_ticket += 1
                    continue
            # Cộng lãi/lỗ thả nổi của MỌI vị thế đang mở (kể cả các mã khác updated_symbol)
            if p.type == self.ORDER_TYPE_BUY:
                floating += (cur_bid - p.price_open) * p.volume * info.trade_contract_size
            else:
                floating += (p.price_open - cur_ask) * p.volume * info.trade_contract_size
            still_open.append(p)
        self._positions = still_open
        self.account.equity = round(self.account.balance + floating, 2)

    def _save_state(self) -> None:
        if not self.state_file:
            return
        payload = {
            "account": asdict(self.account),
            "positions": [asdict(p) for p in self._positions],
            "deals": [asdict(d) for d in self._deals[-500:]],
            "next_ticket": self._next_ticket,
        }
        atomic_write_text(self.state_file, json.dumps(payload, ensure_ascii=False, indent=2))

    def _load_state(self) -> None:
        try:
            d = json.loads(self.state_file.read_text(encoding="utf-8"))
            self.account = AccountInfo(**d["account"])
            self._positions = [PositionInfo(**p) for p in d.get("positions", [])]
            self._deals = [DealInfo(**x) for x in d.get("deals", [])]
            self._next_ticket = int(d.get("next_ticket", 100001))
        except Exception:
            pass


class LiveMT5Adapter:
    """Adapter nối trực tiếp MetaTrader5 Windows (KHÓA CỨNG chế độ DEMO theo Hiến pháp Trade Lab)."""

    def __init__(self, expected_terminal_dir: str | None = None) -> None:
        import MetaTrader5 as mt5

        self._mt5 = mt5
        self.expected_terminal_dir = expected_terminal_dir
        self.ACCOUNT_TRADE_MODE_DEMO = mt5.ACCOUNT_TRADE_MODE_DEMO
        self.TRADE_ACTION_DEAL = mt5.TRADE_ACTION_DEAL
        self.TRADE_ACTION_SLTP = mt5.TRADE_ACTION_SLTP
        self.ORDER_TYPE_BUY = mt5.ORDER_TYPE_BUY
        self.ORDER_TYPE_SELL = mt5.ORDER_TYPE_SELL
        self.ORDER_TIME_GTC = mt5.ORDER_TIME_GTC
        self.ORDER_FILLING_FOK = mt5.ORDER_FILLING_FOK
        self.ORDER_FILLING_IOC = mt5.ORDER_FILLING_IOC
        self.ORDER_FILLING_RETURN = mt5.ORDER_FILLING_RETURN
        self.TRADE_RETCODE_DONE = mt5.TRADE_RETCODE_DONE

    def initialize(self, path: str | None = None) -> bool:
        p = (path or os.environ.get("TL_MT5_PATH", "")).strip('"')
        self._last_init_path = p or None
        ok = self._mt5.initialize(p) if p else self._mt5.initialize()
        if not ok:
            return False
        acc = self._mt5.account_info()
        if acc is None or acc.trade_mode != self._mt5.ACCOUNT_TRADE_MODE_DEMO:
            self._mt5.shutdown()
            raise RuntimeError("FAIL-CLOSED: Từ chối kết nối — KHÔNG phải tài khoản MT5 DEMO!")
        if self.expected_terminal_dir:
            term = self._mt5.terminal_info()
            if term is None or Path(term.path).resolve() != Path(self.expected_terminal_dir).resolve():
                self._mt5.shutdown()
                raise RuntimeError("FAIL-CLOSED: Đang nối sai thư mục Terminal MT5 Demo!")
        return True

    def ensure_connected(self) -> bool:
        """Tự động nối lại ống IPC MT5 sau khi Windows Sleep/Wake hoặc Terminal vừa mở lại (vẫn khóa cứng DEMO!)."""
        try:
            term = self._mt5.terminal_info()
            acc = self._mt5.account_info()
            pos = self._mt5.positions_get()
            if (
                term is not None
                and getattr(term, "connected", False)
                and acc is not None
                and acc.trade_mode == self._mt5.ACCOUNT_TRADE_MODE_DEMO
                and pos is not None
            ):
                return True
        except Exception:
            pass
        try:
            self._mt5.shutdown()
        except Exception:
            pass
        return self.initialize(getattr(self, "_last_init_path", None))

    def shutdown(self) -> None:
        self._mt5.shutdown()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._mt5, name)


def send_demo_order_once(
    mt5_adapter: Any,
    broker_symbol: str,
    action: str,
    lot: float,
    sl: float,
    tp: float,
    proposal_id: str,
    config: dict[str, Any],
) -> tuple[str, str]:
    """Đường gửi lệnh DUY NHẤT (phòng vệ chiều sâu: tự xác minh DEMO + chuẩn hóa digits + chọn filling_mode động + gửi 1 lần)."""
    acc = mt5_adapter.account_info()
    if acc is None or getattr(acc, "trade_mode", None) != mt5_adapter.ACCOUNT_TRADE_MODE_DEMO:
        return "TU_CHOI", "FAIL-CLOSED: Tài khoản không phải MT5 DEMO ngay tại tầng gửi lệnh"

    info = mt5_adapter.symbol_info(broker_symbol)
    tick = mt5_adapter.symbol_info_tick(broker_symbol)
    if info is None or tick is None:
        return "TU_CHOI", f"không đọc được symbol_info hoặc tick {broker_symbol}"

    is_buy = action == "MUA"
    raw_price = float(tick.ask if is_buy else tick.bid)
    filling = resolve_filling_mode(mt5_adapter, info, preferred=str(config.get("kieu_khop", "RETURN")))

    request = {
        "action": mt5_adapter.TRADE_ACTION_DEAL,
        "symbol": broker_symbol,
        "volume": float(lot),
        "type": mt5_adapter.ORDER_TYPE_BUY if is_buy else mt5_adapter.ORDER_TYPE_SELL,
        "price": normalize_price(raw_price, info),
        "sl": normalize_price(float(sl), info),
        "tp": normalize_price(float(tp), info),
        "deviation": int(config.get("deviation_point", 20)),
        "magic": int(config["magic"]),
        "comment": f"ai-{proposal_id}",
        "type_time": mt5_adapter.ORDER_TIME_GTC,
        "type_filling": filling,
    }

    chk = mt5_adapter.order_check(request)
    if chk is None or getattr(chk, "retcode", -1) != 0:
        return "TU_CHOI", f"order_check fail: {getattr(chk, 'retcode', None)} {getattr(chk, 'comment', '')}"

    res = mt5_adapter.order_send(request)
    if res is None:
        return "KHONG_RO", f"order_send trả None (mất kết nối/timeout): {mt5_adapter.last_error()}"

    if getattr(res, "retcode", None) == mt5_adapter.TRADE_RETCODE_DONE:
        return "DA_KHOP", f"order={getattr(res, 'order', 0)} deal={getattr(res, 'deal', 0)} price={getattr(res, 'price', 0)}"
    return "TU_CHOI", f"retcode={getattr(res, 'retcode', None)} {getattr(res, 'comment', '')}"


def send_demo_sltp_modify(
    mt5_adapter: Any,
    position: Any,
    new_sl: float,
    new_tp: float | None = None,
) -> tuple[bool, str]:
    """Sửa SL/TP chuẩn Zero-Trust với KHÓA RATCHET 1 CHIỀU:
    - Bắt buộc tài khoản DEMO.
    - CHỈ cho phép dời SL theo hướng GIẢM rủi ro / KHÓA LỜI; CẤM TUYỆT ĐỐI nới rộng SL ra xa hơn!
    - Chuẩn hóa đúng `digits` & `trade_stops_level` của broker.
    """
    acc = mt5_adapter.account_info()
    if acc is None or getattr(acc, "trade_mode", None) != mt5_adapter.ACCOUNT_TRADE_MODE_DEMO:
        return False, "FAIL-CLOSED: Không phải tài khoản MT5 DEMO khi sửa SL/TP"

    sym = str(position.symbol)
    info = mt5_adapter.symbol_info(sym)
    tick = mt5_adapter.symbol_info_tick(sym)
    if info is None or tick is None:
        return False, f"Không đọc được symbol_info/tick cho {sym}"

    norm_sl = normalize_price(float(new_sl), info)
    cur_sl = float(getattr(position, "sl", 0.0) or 0.0)
    cur_tp = float(getattr(position, "tp", 0.0) or 0.0)
    norm_tp = normalize_price(float(new_tp), info) if new_tp is not None else cur_tp

    point = float(getattr(info, "point", 0.0) or 0.0)
    min_dist = float(getattr(info, "trade_stops_level", 0) or 0) * point
    is_buy = int(getattr(position, "type", 0)) == getattr(mt5_adapter, "ORDER_TYPE_BUY", 0)

    # KHÓA RATCHET 1 CHIỀU (bất khả xâm phạm!)
    if is_buy:
        if cur_sl > 0 and norm_sl <= cur_sl + point * 0.5:
            return False, f"RATCHET BLOCK: SL mới ({norm_sl}) không chặt hơn SL cũ ({cur_sl}) cho lệnh MUA"
        if norm_sl >= float(tick.bid) - min_dist:
            return False, f"SL mới ({norm_sl}) chạm/vượt quá giá Bid live ({tick.bid}) hoặc trade_stops_level"
    else:
        if cur_sl > 0 and norm_sl >= cur_sl - point * 0.5:
            return False, f"RATCHET BLOCK: SL mới ({norm_sl}) không chặt hơn SL cũ ({cur_sl}) cho lệnh BÁN"
        if norm_sl <= float(tick.ask) + min_dist:
            return False, f"SL mới ({norm_sl}) chạm/vượt quá giá Ask live ({tick.ask}) hoặc trade_stops_level"

    request = {
        "action": getattr(mt5_adapter, "TRADE_ACTION_SLTP", 6),
        "position": int(position.ticket),
        "symbol": sym,
        "sl": norm_sl,
        "tp": norm_tp,
    }
    res = mt5_adapter.order_send(request)
    if res is None:
        return False, f"SLTP modify trả None: {mt5_adapter.last_error()}"
    if getattr(res, "retcode", None) == getattr(mt5_adapter, "TRADE_RETCODE_DONE", 10009):
        return True, f"ticket={position.ticket} {sym} SL {cur_sl} -> {norm_sl}"
    return False, f"SLTP modify bị từ chối: retcode={getattr(res, 'retcode', None)} {getattr(res, 'comment', '')}"


def send_demo_position_close(
    mt5_adapter: Any,
    position: Any,
    close_volume: float | None = None,
    config: dict[str, Any] | None = None,
    reason: str = "",
) -> tuple[bool, str]:
    """Đóng toàn bộ hoặc đóng 1 phần (Partial TP) một vị thế MT5 DEMO đang mở (Fail-Closed)."""
    acc = mt5_adapter.account_info()
    if acc is None or getattr(acc, "trade_mode", None) != mt5_adapter.ACCOUNT_TRADE_MODE_DEMO:
        return False, "FAIL-CLOSED: Không phải tài khoản MT5 DEMO khi đóng vị thế"

    sym = str(position.symbol)
    info = mt5_adapter.symbol_info(sym)
    tick = mt5_adapter.symbol_info_tick(sym)
    if info is None or tick is None:
        return False, f"Không đọc được symbol_info/tick cho {sym}"

    pos_vol = float(getattr(position, "volume", 0.0) or 0.0)
    vol_min = float(getattr(info, "volume_min", 0.01) or 0.01)
    vol_step = float(getattr(info, "volume_step", 0.01) or 0.01)
    if pos_vol <= 0:
        return False, "Khối lượng vị thế <= 0"

    if close_volume is None or close_volume >= pos_vol - 1e-6:
        vol_to_close = pos_vol
        is_partial = False
    else:
        steps = int((float(close_volume) + 1e-9) // vol_step)
        vol_to_close = round(steps * vol_step, 4)
        rem_vol = round(pos_vol - vol_to_close, 4)
        if vol_to_close < vol_min - 1e-9 or rem_vol < vol_min - 1e-9:
            return False, f"Khối lượng {pos_vol} không đủ chia chốt 1 phần theo volume_min={vol_min}"
        is_partial = True

    is_buy = int(getattr(position, "type", 0)) == getattr(mt5_adapter, "ORDER_TYPE_BUY", 0)
    close_type = mt5_adapter.ORDER_TYPE_SELL if is_buy else mt5_adapter.ORDER_TYPE_BUY
    close_px = normalize_price(float(tick.bid if is_buy else tick.ask), info)
    cfg = config or {}
    filling = resolve_filling_mode(mt5_adapter, info, preferred=str(cfg.get("kieu_khop", "IOC")))

    request = {
        "action": mt5_adapter.TRADE_ACTION_DEAL,
        "position": int(position.ticket),
        "symbol": sym,
        "volume": float(vol_to_close),
        "type": close_type,
        "price": close_px,
        "deviation": int(cfg.get("deviation_point", 20)),
        "magic": int(cfg.get("magic", getattr(position, "magic", 0))),
        "comment": f"ai-cls-{reason[:12]}" if reason else "ai-cls",
        "type_time": getattr(mt5_adapter, "ORDER_TIME_GTC", 0),
        "type_filling": filling,
    }
    res = mt5_adapter.order_send(request)
    if res is None:
        return False, f"Close position trả None: {mt5_adapter.last_error()}"
    if getattr(res, "retcode", None) == getattr(mt5_adapter, "TRADE_RETCODE_DONE", 10009):
        tag = "PARTIAL_CLOSE" if is_partial else "FULL_CLOSE"
        return True, f"{tag} ticket={position.ticket} {sym} vol={vol_to_close} px={close_px}"
    return False, f"Close position bị từ chối: retcode={getattr(res, 'retcode', None)} {getattr(res, 'comment', '')}"
