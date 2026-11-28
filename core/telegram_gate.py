"""Luồng duyệt lệnh Telegram 3 lệnh (/duyet, /huy, /stop) — bọc lỗi chặn rò rỉ token/URL và bộ che bí mật."""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Protocol

from .pre_trade_gates import append_stop_reason

_REDACT_PATTERNS = [
    (re.compile(r"https?://api\.telegram\.org/bot[^/\s]+", re.I), "https://api.telegram.org/bot<REDACTED>"),
    (re.compile(r"(api_key|token|password|secret)=[^&\s]+", re.I), r"\1=<REDACTED>"),
    (re.compile(r"\b\d{8,12}:[A-Za-z0-9_-]{30,}\b"), "<REDACTED_TG_TOKEN>"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"), "<REDACTED_API_KEY>"),
]


def redact_secrets(text: str) -> str:
    """Che toàn bộ URL chứa token bot, API key hoặc secret từ môi trường trước khi ghi log hay gửi cảnh báo."""
    out = str(text)
    for pat, repl in _REDACT_PATTERNS:
        out = pat.sub(repl, out)
    for key_name in ("TL_BOT_TOKEN", "TELEGRAM_BOT_TOKEN", "FRED_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"):
        val = os.environ.get(key_name, "").strip()
        if len(val) >= 8 and "YOUR_" not in val and val in out:
            out = out.replace(val, f"<REDACTED_{key_name}>")
    return out


class ApprovalGate(Protocol):
    def startup_drain(self) -> None: ...
    def send_message(self, text: str) -> None: ...
    def poll_stop(self) -> bool: ...
    def poll_commands(self) -> list[tuple[str, str | None]]: ...
    def wait_approval(self, proposal_id: str, timeout_sec: int) -> str: ...


class TelegramApprovalGate:
    """Long-polling Telegram chuẩn Bài 18 Trade Lab:
    - Khi khởi động: bỏ qua /duyet và /huy cũ nhưng VẪN tôn trọng /stop cũ (nối vào file STOP).
    - Bắt mọi URLError/HTTPError ngay tại lớp gọi và `raise RuntimeError(...) from None` để KHÔNG BAO GIỜ lộ URL/token!
    """

    def __init__(self, stop_file: Path = Path("STOP")) -> None:
        self.stop_file = stop_file
        self._offset: int | None = None

    def _token(self) -> str:
        tok = os.environ.get("TL_BOT_TOKEN", "").strip()
        if not tok:
            raise RuntimeError("Thiếu biến môi trường TL_BOT_TOKEN")
        return tok

    def _chat_id(self) -> str:
        cid = os.environ.get("TL_CHAT_ID", "").strip()
        if not cid:
            raise RuntimeError("Thiếu biến môi trường TL_CHAT_ID")
        return cid

    def _get_updates(self, timeout_sec: int) -> list[dict]:
        params: dict[str, int] = {"timeout": timeout_sec}
        if self._offset is not None:
            params["offset"] = self._offset
        url = f"https://api.telegram.org/bot{self._token()}/getUpdates?{urllib.parse.urlencode(params)}"
        try:
            with urllib.request.urlopen(url, timeout=timeout_sec + 15) as resp:
                data = json.load(resp)
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"Telegram getUpdates HTTP {exc.code}") from None
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Telegram getUpdates network error ({type(exc.reason).__name__})") from None
        if not data.get("ok"):
            raise RuntimeError("Telegram từ chối getUpdates")
        return data.get("result", [])

    def send_message(self, text: str) -> None:
        url = f"https://api.telegram.org/bot{self._token()}/sendMessage"
        safe_text = redact_secrets(text)[:4096]
        body = urllib.parse.urlencode({"chat_id": self._chat_id(), "text": safe_text}).encode("utf-8")
        try:
            with urllib.request.urlopen(url, data=body, timeout=30) as resp:
                data = json.load(resp)
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"Telegram sendMessage HTTP {exc.code}") from None
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Telegram sendMessage network error ({type(exc.reason).__name__})") from None
        if not data.get("ok"):
            raise RuntimeError("Telegram từ chối sendMessage")

    def _extract_owner_cmd(self, update: dict) -> str | None:
        msg = update.get("message") or {}
        if str(msg.get("chat", {}).get("id")) != self._chat_id():
            return None
        return " ".join((msg.get("text") or "").lower().split())

    def startup_drain(self) -> None:
        while True:
            items = self._get_updates(1)
            if not items:
                return
            for u in items:
                self._offset = int(u["update_id"]) + 1
                if self._extract_owner_cmd(u) == "/stop":
                    append_stop_reason(self.stop_file, "/stop cũ từ Telegram lúc khởi động")

    def poll_commands(self) -> list[tuple[str, str | None]]:
        """Poll không chặn (non-blocking) lấy toàn bộ lệnh /stop, /duyet <id>, /huy <id> mới từ Telegram."""
        cmds: list[tuple[str, str | None]] = []
        try:
            items = self._get_updates(1)
        except Exception:
            return cmds
        for u in items:
            self._offset = int(u["update_id"]) + 1
            cmd = self._extract_owner_cmd(u)
            if not cmd:
                continue
            if cmd == "/stop":
                append_stop_reason(self.stop_file, "/stop từ Telegram")
                cmds.append(("STOP", None))
            elif cmd.startswith("/duyet "):
                parts = cmd.split()
                if len(parts) >= 2:
                    cmds.append(("DUYET", parts[1]))
            elif cmd.startswith("/huy "):
                parts = cmd.split()
                if len(parts) >= 2:
                    cmds.append(("HUY", parts[1]))
        return cmds

    def poll_stop(self) -> bool:
        cmds = self.poll_commands()
        if any(c[0] == "STOP" for c in cmds):
            return True
        return self.stop_file.exists()

    def wait_approval(self, proposal_id: str, timeout_sec: int) -> str:
        deadline = time.time() + timeout_sec
        while time.time() < deadline:
            try:
                wait = max(1, min(20, int(deadline - time.time())))
                items = self._get_updates(wait)
            except Exception as exc:
                print(f"[Telegram] Lỗi mạng tạm thời: {type(exc).__name__}")
                time.sleep(5)
                continue
            for u in items:
                self._offset = int(u["update_id"]) + 1
                cmd = self._extract_owner_cmd(u)
                if cmd == "/stop":
                    append_stop_reason(self.stop_file, "/stop từ Telegram")
                    return "STOP"
                if cmd == f"/huy {proposal_id}":
                    return "HUY"
                if cmd == f"/duyet {proposal_id}":
                    return "DUYET"
        return "HET_HAN"


class LocalMockApprovalGate:
    """Gate giả lập cho Chaos Drill, Unit Test và chế độ Shadow/Paper offline."""

    def __init__(
        self,
        responses: list[str] | None = None,
        stop_file: Path = Path("STOP"),
        queued_commands: list[tuple[str, str | None]] | None = None,
    ) -> None:
        self.responses = list(responses or [])
        self.queued_commands = list(queued_commands or [])
        self.stop_file = stop_file
        self.sent_messages: list[str] = []

    def startup_drain(self) -> None:
        pass

    def send_message(self, text: str) -> None:
        self.sent_messages.append(redact_secrets(text))

    def poll_commands(self) -> list[tuple[str, str | None]]:
        out = list(self.queued_commands)
        self.queued_commands.clear()
        for cmd, _ in out:
            if cmd == "STOP":
                append_stop_reason(self.stop_file, "/stop (mock)")
        return out

    def poll_stop(self) -> bool:
        return self.stop_file.exists()

    def wait_approval(self, proposal_id: str, timeout_sec: int) -> str:
        if self.stop_file.exists():
            return "STOP"
        if self.responses:
            ans = self.responses.pop(0)
            if ans == "STOP":
                append_stop_reason(self.stop_file, "/stop (mock)")
            return ans
        return "HET_HAN"
