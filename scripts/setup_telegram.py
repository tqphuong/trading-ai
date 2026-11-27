"""Trợ lý cài Telegram Bot an toàn tại máy (không lộ token ra chat):
1. Nhập Bot Token lấy từ @BotFather
2. Tự dò Chat ID cá nhân của bạn sau khi bạn nhắn /start vào bot
3. Lưu vào D:\trading-ai\.env và gửi 1 tin nhắn test [DEMO] để xác nhận
"""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = Path(__file__).resolve().parents[1]
ENV_PATH = ROOT / ".env"


def _api(token: str, method: str, params: dict | None = None) -> dict:
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = urllib.parse.urlencode(params).encode("utf-8") if params else None
    try:
        with urllib.request.urlopen(url, data=data, timeout=20) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"Lỗi Telegram HTTP {exc.code} (kiểm tra lại Bot Token).") from None
    except urllib.error.URLError as exc:
        raise SystemExit(f"Lỗi mạng khi gọi Telegram ({type(exc.reason).__name__}).") from None


def _upsert_env(updates: dict[str, str]) -> None:
    lines = ENV_PATH.read_text(encoding="utf-8").splitlines() if ENV_PATH.exists() else []
    done: set[str] = set()
    out: list[str] = []
    for line in lines:
        replaced = False
        for k, v in updates.items():
            if line.strip().startswith(f"{k}="):
                out.append(f"{k}={v}")
                done.add(k)
                replaced = True
                break
        if not replaced:
            out.append(line)
    for k, v in updates.items():
        if k not in done:
            out.append(f"{k}={v}")
    ENV_PATH.write_text("\n".join(out) + "\n", encoding="utf-8")


def main() -> None:
    print("=== CÀI ĐẶT TELEGRAM BOT CHO TCU ZERO-TRUST COUNCIL ===")
    print("Bước 1: Mở Telegram -> nhắn @BotFather -> gõ /newbot -> lấy Bot Token.")
    token = input("Dán Bot Token vào đây rồi bấm Enter: ").strip()
    if ":" not in token or len(token) < 25:
        raise SystemExit("Token không đúng định dạng (vd: 123456789:AA...).")

    me = _api(token, "getMe")
    if not me.get("ok"):
        raise SystemExit("Telegram từ chối Token.")
    bot_user = me["result"].get("username", "your_bot")
    print(f"Đã xác minh bot: @{bot_user}")

    print(f"\nBước 2: Mở Telegram, tìm @{bot_user} và bấm START (hoặc nhắn 'hi').")
    input("Nhắn xong thì bấm Enter để tự dò Chat ID của bạn...")

    upd = _api(token, "getUpdates")
    items = upd.get("result", [])
    chat_id = None
    for u in reversed(items):
        msg = u.get("message") or u.get("edited_message") or {}
        cid = msg.get("chat", {}).get("id")
        if cid is not None:
            chat_id = str(cid)
            break

    if not chat_id:
        raise SystemExit(f"Chưa thấy tin nhắn nào gửi tới @{bot_user}. Hãy nhắn /start rồi chạy lại script!")

    _upsert_env({"TL_BOT_TOKEN": token, "TL_CHAT_ID": chat_id})
    _api(
        token,
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": "[DEMO] TCU Zero-Trust Council đã nối Telegram thành công!\n3 lệnh điều khiển: /duyet <id> | /huy <id> | /stop",
        },
    )
    print(f"\nXONG! Đã lưu TL_BOT_TOKEN & TL_CHAT_ID={chat_id} vào {ENV_PATH} và gửi tin nhắn test thành công!")
    print("Để bật duyệt lệnh thật trên MT5 Demo (Mức 2): đổi \"muc\": 2 trong config/nguong.json rồi khởi động lại daemon.")


if __name__ == "__main__":
    main()
