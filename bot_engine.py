"""Động cơ hợp nhất: TKGame & ET88 AutoBet, SyncHub, Soi Cầu, SessionManager, Ledger & AccessKey."""


"""Account-bound, signed codes shared by the two bots."""

import base64
import binascii
import hashlib
import hmac
import os
import re
import secrets
import struct
import time

PREFIX = {1: "AUTO1-", 3: "AUTO3-"}
PAYLOAD = struct.Struct("!BQQ8s")
SHOP_URL = "https://t.me/aovshop_bot?start=autotkgame"


def signing_key():
    value = os.environ.get("AUTO_ACCESS_SECRET", "")
    return bytes.fromhex(value) if re.fullmatch(r"[0-9a-fA-F]{64}", value) else None


def issue(secret, user_id, days, deadline):
    data = PAYLOAD.pack(days, user_id, deadline, secrets.token_bytes(8))
    tag = hmac.digest(secret, data, "sha256")[:16]
    return PREFIX[days] + base64.urlsafe_b64encode(data + tag).decode().rstrip("=")


def verify(secret, code, user_id, now=None):
    if not secret or not re.fullmatch(r"AUTO[13]-[A-Za-z0-9_-]{55}", code):
        return None
    try:
        raw = base64.urlsafe_b64decode(code[6:] + "=")
    except binascii.Error:
        return None
    if base64.urlsafe_b64encode(raw).decode().rstrip("=") != code[6:]:
        return None
    data, tag = raw[:-16], raw[-16:]
    if not hmac.compare_digest(tag, hmac.digest(secret, data, "sha256")[:16]):
        return None
    days, recipient, deadline, _ = PAYLOAD.unpack(data)
    if PREFIX.get(days) != code[:6] or recipient != user_id:
        return None
    if deadline <= (time.time() if now is None else now):
        return None
    return days, hashlib.sha256(raw).digest()


"""Sổ lãi/lỗ và dấu chống gửi lặp lệnh rút."""

import sqlite3
import json


class Ledger:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        with self.db:
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS bets (
                    user_id INTEGER, code TEXT, day TEXT, net INTEGER,
                    PRIMARY KEY (user_id, code)
                )
            """)
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS withdrawals (
                    user_id TEXT PRIMARY KEY, threshold INTEGER NOT NULL
                )
            """)
            columns = self.db.execute("PRAGMA table_info(withdrawals)").fetchall()
            if any(column[1] == "user_id" and column[2].upper() == "INTEGER" for column in columns):
                self.db.execute("ALTER TABLE withdrawals RENAME TO withdrawals_legacy")
                self.db.execute("CREATE TABLE withdrawals (user_id TEXT PRIMARY KEY, threshold INTEGER NOT NULL)")
                self.db.execute("INSERT INTO withdrawals SELECT CAST(user_id AS TEXT), threshold FROM withdrawals_legacy")
                self.db.execute("DROP TABLE withdrawals_legacy")
            self.db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            self.db.execute("""CREATE TABLE IF NOT EXISTS jobs (
                key TEXT PRIMARY KEY, config TEXT NOT NULL, checkpoint TEXT, enabled INTEGER NOT NULL DEFAULT 1
            )""")

    def record(self, user_id, code, day, net):
        with self.db:
            inserted = self.db.execute(
                "INSERT OR IGNORE INTO bets VALUES (?, ?, ?, ?)", (user_id, code, day, net),
            ).rowcount
        return bool(inserted)

    def daily_profit(self, user_id, day):
        return self.db.execute(
            "SELECT COALESCE(SUM(net), 0) FROM bets WHERE user_id = ? AND day = ?", (user_id, day),
        ).fetchone()[0]

    def total(self):
        raw = self.db.execute("SELECT COALESCE(SUM(net), 0) FROM bets").fetchone()[0]
        return raw - int(self.setting("total_baseline", "0"))

    def setting(self, key, default=None):
        row = self.db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default

    def set_setting(self, key, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, str(value)))

    def reset_total(self):
        raw = self.db.execute("SELECT COALESCE(SUM(net), 0) FROM bets").fetchone()[0]
        self.set_setting("total_baseline", raw)

    def save_job(self, key, config, checkpoint):
        with self.db:
            self.db.execute("""INSERT INTO jobs VALUES (?, ?, ?, 1)
                ON CONFLICT(key) DO UPDATE SET config=excluded.config, checkpoint=excluded.checkpoint""",
                (key, json.dumps(config), json.dumps(checkpoint)))

    def enable_job(self, key, enabled=True):
        with self.db:
            self.db.execute("UPDATE jobs SET enabled=? WHERE key=?", (int(enabled), key))

    def jobs(self):
        return [(key, json.loads(config), json.loads(checkpoint) if checkpoint else None)
                for key, config, checkpoint in self.db.execute(
                    "SELECT key, config, checkpoint FROM jobs WHERE enabled=1")]

    def claim_withdrawal(self, user_id, threshold, balance):
        with self.db:
            self.db.execute("DELETE FROM withdrawals WHERE user_id = ? AND threshold > ?", (user_id, balance))
            if balance >= threshold:
                return bool(self.db.execute(
                    "INSERT OR IGNORE INTO withdrawals VALUES (?, ?)", (user_id, threshold),
                ).rowcount)
        return False

    def close(self):
        self.db.close()


"""
Quản lý session Telegram: đăng nhập bằng file .session hoặc số điện thoại + OTP + 2FA.
"""
import asyncio
import os
import re
from getpass import getpass
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
from telethon import TelegramClient
from telethon.errors import (
    SessionPasswordNeededError,
    PhoneCodeInvalidError,
    PhoneCodeExpiredError,
    PhoneNumberInvalidError,
    PasswordHashInvalidError,
    FloodWaitError,
)

logger = logging.getLogger("tkgame.session")

SESSIONS_DIR = Path(os.environ.get("TG_SESSIONS_DIR") or Path(__file__).resolve().parent / "sessions")


class SessionManager:
    """Quản lý đăng nhập và lưu trữ session Telethon."""

    def __init__(self, api_id: int, api_hash: str, directory=SESSIONS_DIR, expected_user=None):
        self.directory = Path(directory)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.expected_user = expected_user
        self.api_id = api_id
        self.api_hash = api_hash
        self.active_clients: dict[str, TelegramClient] = {}

    def _session_path(self, name: str) -> Path:
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", name):
            raise ValueError("Tên session chỉ dùng chữ cái, số, gạch ngang hoặc gạch dưới.")
        return self.directory / f"{name}.session"

    def list_sessions(self) -> list[str]:
        """Liệt kê các file .session có sẵn."""
        return [f.stem for f in self.directory.glob("*.session")]

    async def login_with_session_file(self, name: str) -> TelegramClient:
        """Đăng nhập bằng file .session có sẵn."""
        existing = self.active_clients.get(name)
        if existing:
            if not existing.is_connected():
                await existing.connect()
            return existing
        session_file = self._session_path(name)
        if not session_file.exists():
            raise FileNotFoundError(f"Session file không tồn tại: {session_file}")

        client = TelegramClient(str(session_file), self.api_id, self.api_hash)
        try:
            await client.connect()
            me = await client.get_me()
            if not me or me.bot or (self.expected_user and me.id != self.expected_user):
                raise RuntimeError("Cần một phiên Telegram cá nhân còn hiệu lực.")
        except BaseException:
            await client.disconnect()
            raise
        
        self.active_clients[name] = client
        logger.info(f"Đăng nhập thành công: {me.first_name} (@{me.username}) — session: {name}")
        return client

    async def login_with_phone(
        self,
        name: str,
        phone: str,
        otp_callback=None,
        password_callback=None,
    ) -> TelegramClient:
        """Đăng nhập bằng số điện thoại, nhập OTP và 2FA nếu có.

        Args:
            name: Tên session để lưu.
            phone: Số điện thoại (định dạng quốc tế: +84...).
            otp_callback: Hàm async nhận OTP từ user (có thể dùng input()).
            password_callback: Hàm async nhận mật khẩu 2FA.
        """
        if name in self.active_clients:
            return self.active_clients[name]
        session_file = self._session_path(name)
        created = not session_file.exists()
        client = TelegramClient(str(session_file), self.api_id, self.api_hash, flood_sleep_threshold=0)
        authorized = False
        try:
            await client.connect()
            if not await client.is_user_authorized():
                await client.send_code_request(phone)
                logger.info("Đã yêu cầu mã đăng nhập Telegram.")
                
                # Nhận OTP
                if otp_callback:
                    code = await otp_callback()
                else:
                    code = input("Nhập mã OTP từ Telegram: ").strip()

                try:
                    await client.sign_in(phone, code)
                except SessionPasswordNeededError:
                    # Cần mật khẩu 2FA
                    logger.info("Yêu cầu mật khẩu 2FA.")
                    if password_callback:
                        password = await password_callback()
                    else:
                        password = getpass("Nhập mật khẩu 2FA: ").strip()
                    await client.sign_in(password=password)

            me = await client.get_me()
            if not me or me.bot:
                raise RuntimeError("Cần đăng nhập tài khoản Telegram cá nhân.")
            authorized = True
        except PhoneNumberInvalidError:
            raise RuntimeError("Telegram báo số điện thoại không hợp lệ.") from None
        except PhoneCodeInvalidError:
            raise RuntimeError("Mã đăng nhập không đúng. Dùng /add để thử lại.") from None
        except PhoneCodeExpiredError:
            raise RuntimeError("Mã đăng nhập đã hết hạn. Dùng /add để thử lại.") from None
        except PasswordHashInvalidError:
            raise RuntimeError("Mật khẩu 2FA chưa đúng. Dùng /add để thử lại.") from None
        except FloodWaitError as error:
            raise RuntimeError(f"Telegram yêu cầu chờ {error.seconds} giây.") from None
        finally:
            if not authorized:
                await client.disconnect()
                if created:
                    session_file.unlink(missing_ok=True)

        self.active_clients[name] = client
        logger.info(f"Đăng nhập thành công: {me.first_name} (@{me.username}) — session: {name}")
        return client

    async def login_with_qr(self, name, show_qr):
        path = self._session_path(name)
        if path.exists():
            raise ValueError("Tên phiên đã tồn tại.")
        with TemporaryDirectory(dir=self.directory) as folder:
            temporary = Path(folder) / path.name
            await self._scan_qr(temporary, show_qr)
            temporary.replace(path)

    async def _scan_qr(self, path, show_qr):
        client = TelegramClient(str(path), self.api_id, self.api_hash, flood_sleep_threshold=0)
        try:
            await client.connect()
            qr = await client.qr_login()
            wait = asyncio.create_task(qr.wait())
            try:
                await asyncio.sleep(0)
                await show_qr(qr.url)
                me = await wait
            finally:
                wait.cancel()
                await asyncio.gather(wait, return_exceptions=True)
            if not me or me.bot:
                raise ValueError("Cần đăng nhập tài khoản Telegram cá nhân.")
            if self.expected_user and me.id != self.expected_user:
                await client.log_out()
                raise ValueError("Hãy quét bằng tài khoản đã nhận key.")
        finally:
            await client.disconnect()

    async def logout(self, name: str):
        """Đăng xuất và xóa session."""
        if name in self.active_clients:
            client = self.active_clients.pop(name)
            await client.disconnect()
        session_file = self._session_path(name)
        if session_file.exists():
            session_file.unlink()
            logger.info(f"Đã xóa session: {name}")

    def get_client(self, name: str) -> TelegramClient | None:
        return self.active_clients.get(name)

    async def disconnect_all(self):
        """Ngắt tất cả client đang hoạt động."""
        for name, client in list(self.active_clients.items()):
            await client.disconnect()
            self.active_clients.pop(name, None)
        logger.info("Đã ngắt tất cả session.")


"""
Message Parser cho @tkgame bot.
Parse các loại tin nhắn: bắt đầu phiên, kết quả phiên, thắng/thua, số dư, lỗi.
"""
import re
from typing import Optional, Dict, Any
from dataclasses import dataclass, field
from enum import Enum
import logging

logger = logging.getLogger("tkgame.parser")


class BetSide(Enum):
    TAI = "T"
    XIU = "X"
    CHAN = "C"
    LE = "L"


class RoundStatus(Enum):
    UNKNOWN = "unknown"
    OPEN = "open"        # Đang nhận cược
    CLOSED = "closed"    # Hết nhận cược
    SETTLED = "settled"  # Đã có kết quả


@dataclass
class BetResult:
    """Kết quả 1 lần cược của chính mình."""
    round_id: int
    bet_code: str
    bet_side: str
    bet_amount: int
    user_id: int = 0
    dice: list = field(default_factory=list)
    total: int = 0
    status: str = ""         # "Thắng" hoặc "Thua"
    payout: int = 0
    balance_after: int = 0


@dataclass
class RoundInfo:
    """Thông tin phiên cược hiện tại."""
    round_id: int
    status: RoundStatus = RoundStatus.UNKNOWN
    min_bet: int = 1000
    max_per_user: int = 10_000_000
    max_per_side: int = 50_000_000
    result_dice: list = field(default_factory=list)
    result_total: int = 0
    result_tai_xiu: str = ""
    result_chan_le: str = ""


@dataclass
class AccountInfo:
    """Thông tin tài khoản từ tin nhắn 'Tài khoản'."""
    user_id: int = 0
    balance_tk: int = 0
    balance_wg: int = 0
    vip_level: str = ""
    bet_today: int = 0
    bet_week: int = 0
    total_bet: int = 0
    total_deposit: int = 0
    total_withdraw: int = 0


class MessageParser:
    """Parse các tin nhắn từ @tkgame bot."""

    # --- Patterns ---
    PATTERN_ROUND_OPEN = re.compile(
        r"Bắt đầu nhận cược\s*[•·]\s*Phiên\s*#(\d+).*?"
        r"Min\s*([\d.,]+).*?Max/ng\s*([\d.,]+).*?Max/cửa\s*([\d.,]+)",
        re.DOTALL
    )

    PATTERN_BET_HEADER = re.compile(
        r"⚡\ufe0f?\s*ID[：:]\s*(\d+).*?"
        r"Kỳ[：:]\s*#(\d+).*?"
        r"Kết quả[：:]\s*([\d\s]+)tổng\s*(\d+)",
        re.DOTALL
    )
    PATTERN_BET_ENTRY = re.compile(
        r"Mã cược[：:]\s*(\S+)\s+"
        r"Đặt cược[：:]\s*([TLCX]+)\s+([\d.,]+)\s+"
        r"(?:Kết quả[：:]\s*[\d\s]+tổng\s*\d+\s+)?"
        r"Trạng thái[：:]\s*(Thắng|Thua)(?:[^\S\n]+Trả thưởng[^\S\n]+([\d.,]+))?"
    )
    PATTERN_BET_PAYOUT = re.compile(
        r"Tổng trả thưởng[：:]\s*([\d.,]+).*?"
        r"Ví TK[：:]\s*([\d.,]+)",
        re.DOTALL
    )

    PATTERN_OPPOSITE_BLOCK = re.compile(
        r"Không được cược cửa đối nghịch\..*?đã cược\s*([TLCX]+)"
    )

    PATTERN_NOT_OPEN = re.compile(
        r"Chưa vào kịp\..*?Đợi nhóm đang nhận cược"
    )
    PATTERN_ROUND_CLOSED = re.compile(r"Phiên\s*#(\d+)\s*[—–-]\s*Đã chốt\b")

    PATTERN_ROUND_RESULT = re.compile(
        r"Kết quả phiên\s*#(\d+).*?"
        r"Tổng điểm[：:][^\S\n]*(\d+)?[^\n]*.*?"
        r"Tài/Xỉu[：:]\s*(Tài|Xỉu).*?"
        r"Chẵn/Lẻ[：:]\s*(Chẵn|Lẻ).*?"
        r"Tổng thắng[：:]\s*([\d.,]+).*?"
        r"Tổng thua[：:]\s*([\d.,]+)",
        re.DOTALL
    )

    PATTERN_ACCOUNT = re.compile(
        r"⚡\ufe0f?\s*ID[：:]\s*(\d+).*?"
        r"Ví TK[：:]\s*([\d.,]+).*?"
        r"Ví WG[：:]\s*([\d.,]+).*?"
        r"VIP[：:]\s*(VIP\s*\d+).*?"
        r"Cược hôm nay[：:]\s*([\d.,]+).*?"
        r"Cược tuần này[：:]\s*([\d.,]+).*?"
        r"Tổng cược[：:]\s*([\d.,]+).*?"
        r"Tổng nạp[：:]\s*([\d.,]+).*?"
        r"Tổng rút[：:]\s*([\d.,]+)",
        re.DOTALL
    )

    @staticmethod
    def parse_number(s: str) -> int:
        """Chuỗi '1.000' hoặc '1,000' -> int 1000."""
        return int(s.replace(".", "").replace(",", ""))

    @classmethod
    def is_round_open(cls, text: str) -> Optional[RoundInfo]:
        """Kiểm tra tin nhắn 'Bắt đầu nhận cược'."""
        m = cls.PATTERN_ROUND_OPEN.search(text)
        if not m:
            return None
        return RoundInfo(
            round_id=int(m.group(1)),
            status=RoundStatus.OPEN,
            min_bet=cls.parse_number(m.group(2)),
            max_per_user=cls.parse_number(m.group(3)),
            max_per_side=cls.parse_number(m.group(4)),
        )

    @classmethod
    def bet_results(cls, text: str) -> list[BetResult]:
        text = text.replace("\r\n", "\n")
        header = cls.PATTERN_BET_HEADER.search(text)
        payout = cls.PATTERN_BET_PAYOUT.search(text)
        if not header or not payout:
            return []
        entries = list(cls.PATTERN_BET_ENTRY.finditer(text[:payout.start()]))
        if len(entries) != text[:payout.start()].count("Mã cược"):
            return []
        results = []
        for entry in entries:
            code, side, amount, status, paid = entry.groups()
            if status == "Thắng" and not paid:
                if len(entries) > 1:
                    continue
                paid = payout.group(1)
            results.append(BetResult(
                round_id=int(header.group(2)),
                bet_code=code,
                bet_side=side,
                bet_amount=cls.parse_number(amount),
                user_id=int(header.group(1)),
                dice=[int(d) for d in header.group(3).split()],
                total=int(header.group(4)),
                status=status,
                payout=cls.parse_number(paid or "0"),
                balance_after=cls.parse_number(payout.group(2)),
            ))
        return results

    @classmethod
    def is_opposite_block(cls, text: str) -> Optional[str]:
        """Cấm cược cửa đối nghịch — trả về cửa đã cược trước đó."""
        m = cls.PATTERN_OPPOSITE_BLOCK.search(text)
        if m:
            return m.group(1)
        return None

    @classmethod
    def is_not_open(cls, text: str) -> bool:
        """Chưa có phiên — cần đợi."""
        return bool(cls.PATTERN_NOT_OPEN.search(text))

    @classmethod
    def closed_round_id(cls, text: str) -> Optional[int]:
        match = cls.PATTERN_ROUND_CLOSED.search(text)
        return int(match.group(1)) if match else None

    @classmethod
    def is_round_result(cls, text: str) -> Optional[RoundInfo]:
        """Kết quả phiên công bố trong group."""
        m = cls.PATTERN_ROUND_RESULT.search(text)
        if not m:
            return None
        info = RoundInfo(
            round_id=int(m.group(1)),
            status=RoundStatus.SETTLED,
            result_total=int(m.group(2) or 0),
            result_tai_xiu=m.group(3),
            result_chan_le=m.group(4),
        )
        return info

    @classmethod
    def is_account_info(cls, text: str) -> Optional[AccountInfo]:
        """Parse tin nhắn 'Tài khoản'."""
        m = cls.PATTERN_ACCOUNT.search(text)
        if not m:
            return None
        return AccountInfo(
            user_id=int(m.group(1)),
            balance_tk=cls.parse_number(m.group(2)),
            balance_wg=cls.parse_number(m.group(3)),
            vip_level=m.group(4),
            bet_today=cls.parse_number(m.group(5)),
            bet_week=cls.parse_number(m.group(6)),
            total_bet=cls.parse_number(m.group(7)),
            total_deposit=cls.parse_number(m.group(8)),
            total_withdraw=cls.parse_number(m.group(9)),
        )


"""Định dạng và địa chỉ của các phòng (TKGame và ET88)."""

import re



class BonMuaParser(MessageParser):
    @classmethod
    def is_round_open(cls, text):
        match = re.search(
            r"Xin mời đặt cược phiên XX\s*#(\d+).*?Min\s*:\s*([\d.,]+).*?"
            r"Max mỗi bên\s*:\s*([\d.,]+)", text, re.S | re.I,
        )
        if match:
            maximum = cls.parse_number(match[3])
            return RoundInfo(int(match[1]), RoundStatus.OPEN, cls.parse_number(match[2]), maximum, maximum)

    @classmethod
    def is_account_info(cls, text):
        match = re.search(r"\bID\s*:\s*(\d+).*?Số dư\s*:\s*([\d.,]+)", text, re.S)
        if not match:
            return None
        account = AccountInfo(user_id=int(match[1]), balance_tk=cls.parse_number(match[2]))
        for label, field in (
            ("Cược hôm nay", "bet_today"), ("Cược tuần này", "bet_week"),
            ("Tổng cược", "total_bet"), ("Tổng nạp", "total_deposit"), ("Tổng rút", "total_withdraw"),
        ):
            value = re.search(re.escape(label) + r"\s*:\s*([\d.,]+)", text)
            if value:
                setattr(account, field, cls.parse_number(value[1]))
        return account

    @classmethod
    def bet_results(cls, text):
        match = re.search(
            r"(Thắng|Thua) phiên\s*#(\d+)\s*\nCược\s+(TÀI|XỈU|CHẴN|LẺ)\s*-\s*([\d.,]+)"
            r"\s*\nTiền nhận\s*:\s*([\d.,]+)\s*\nSố dư mới\s*:\s*([\d.,]+)", text, re.I,
        )
        if not match:
            return []
        side = {"TÀI": "T", "XỈU": "X", "CHẴN": "C", "LẺ": "L"}[match[3].upper()]
        return [BetResult(
            round_id=int(match[2]), bet_code=f"round-{match[2]}",
            bet_side=side, bet_amount=cls.parse_number(match[4]), status=match[1].capitalize(),
            payout=cls.parse_number(match[5]), balance_after=cls.parse_number(match[6]),
        )]

    @classmethod
    def is_round_result(cls, text):
        match = re.search(
            r"Kết quả XX phiên\s*#(\d+).*?\b(TÀI|XỈU)\s+(CHẴN|LẺ).*?"
            r"Tổng điểm xúc xắc\s*:\s*(\d+)", text, re.S | re.I,
        )
        if match:
            return RoundInfo(
                int(match[1]), RoundStatus.SETTLED, result_total=int(match[4]),
                result_tai_xiu=match[2].capitalize(), result_chan_le=match[3].capitalize(),
            )

    @classmethod
    def closed_round_id(cls, text):
        match = re.search(r"(?:Đã chốt|Đóng cược|Ngừng nhận cược).*?#(\d+)", text, re.I)
        return int(match[1]) if match else None


PROVIDERS = {
    "tkgame": {
        "label": "TKGame",
        "bot": "@tkgame",
        "group": "@TKGameGroup",
        "parser": MessageParser,
        "account": "Tài khoản",
        "withdraw": "/rut all",
        "history_channel_id": -1003797065862,
        "history_channel_username": "@TKGameTX",
    },
    "et88": {
        "label": "ET88",
        "bot": "@et88_sangame_bot",
        "group": "@chiaselanhmanh",
        "parser": BonMuaParser,
        "account": "Tài Khoản",
        "withdraw": "/rut all",
        "bot_id": 8680702724,
        "announce_id": 8079261788,
        "min_bet": 100,
        "history_channel_id": -1004457987567,
        "history_channel_username": "@phienmoimoingay",
    },
}


"""Đọc lịch sử phiên từ kênh kết quả TKGame (-1003797065862) & ET88 (-1004457987567) và soi cầu có chấm điểm độ tin cậy."""

import logging
import random
import re
from collections import deque
from dataclasses import dataclass
from typing import Deque, Optional, Tuple

logger = logging.getLogger("tkgame.pattern")


@dataclass
class HistoryEntry:
    round_id: int
    tx: str  # "T" hoặc "X"
    cl: str  # "C" hoặc "L"


def parse_history_message(provider_key: str, text: str) -> Optional[HistoryEntry]:
    if not text:
        return None

    if provider_key == "et88":
        m = re.search(
            r"Kết\s*quả\s*phiên\s*#?(\d+).*?\b(TÀI|XỈU)\s+(CHẴN|LẺ)\b",
            text,
            re.I | re.S,
        )
        if m:
            return HistoryEntry(
                round_id=int(m.group(1)),
                tx="T" if m.group(2).upper() == "TÀI" else "X",
                cl="C" if m.group(3).upper() == "CHẴN" else "L",
            )
    else:
        m = re.search(
            r"#(\d+).*?\b(Tài|Xỉu)\b.*?\b(Chẵn|Lẻ)\b",
            text,
            re.I | re.S,
        )
        if m:
            return HistoryEntry(
                round_id=int(m.group(1)),
                tx="T" if m.group(2).lower() == "tài" else "X",
                cl="C" if m.group(3).lower() == "chẵn" else "L",
            )
    return None


class HistoryPatternAnalyzer:
    """Lưu chuỗi lịch sử phiên gần nhất, soi cầu và tính độ tin cậy (0.0 - 1.0)."""

    XIEN_MIN_CONFIDENCE = 0.72

    def __init__(self, provider_key: str, maxlen: int = 80) -> None:
        self.provider_key = provider_key
        self.entries: Deque[HistoryEntry] = deque(maxlen=maxlen)
        self._seen_rounds: set[int] = set()

    def feed_text(self, text: str) -> Optional[HistoryEntry]:
        entry = parse_history_message(self.provider_key, text)
        if not entry or entry.round_id in self._seen_rounds:
            return None
        self._seen_rounds.add(entry.round_id)
        self.entries.append(entry)
        ordered = sorted(self.entries, key=lambda e: e.round_id)
        self.entries = deque(ordered, maxlen=self.entries.maxlen)
        return entry

    def _streak_len(self, seq: list[str]) -> int:
        if not seq:
            return 0
        last = seq[-1]
        cnt = 0
        for item in reversed(seq):
            if item == last:
                cnt += 1
            else:
                break
        return cnt

    def _is_ping_pong(self, seq: list[str], min_len: int = 4) -> bool:
        if len(seq) < min_len:
            return False
        tail = seq[-min_len:]
        return all(tail[i] != tail[i + 1] for i in range(len(tail) - 1))

    def _detect_2_2(self, seq: list[str]) -> Optional[str]:
        if len(seq) < 5:
            return None
        a, b, c, d, e = seq[-5:]
        if a == b and c == d and a != c and e == a:
            return a
        if len(seq) >= 6:
            f = seq[-6]
            if f == a and b == c and d == e and f != b and b != d:
                return "X" if e == "T" else ("T" if e == "X" else ("L" if e == "C" else "C"))
        return None

    @staticmethod
    def _opposite(side: str) -> str:
        return {"T": "X", "X": "T", "C": "L", "L": "C"}[side]

    def _predict_seq(self, seq: list[str], pool: Tuple[str, str]) -> Tuple[str, str, float]:
        """Trả về (cửa, lý_do, độ_tin_cậy)."""
        if len(seq) < 3:
            pick = random.choice(pool)
            return pick, "Chưa đủ lịch sử", 0.35

        last = seq[-1]
        streak = self._streak_len(seq)

        if streak >= 7:
            pick = self._opposite(last)
            return pick, f"Bệt dài x{streak} -> Bẻ {pick}", 0.86
        if streak >= 4:
            return last, f"Cầu Bệt {last} x{streak}", 0.82
        if streak == 3:
            return last, f"Cầu Bệt {last} x3", 0.74

        if self._is_ping_pong(seq, 4):
            pick = self._opposite(last)
            return pick, f"Cầu 1-1 -> {pick}", 0.80

        p22 = self._detect_2_2(seq)
        if p22:
            return p22, f"Cầu 2-2 -> {p22}", 0.76

        window = seq[-16:]
        c0 = window.count(pool[0])
        c1 = window.count(pool[1])
        if abs(c0 - c1) >= 6:
            pick = pool[1] if c0 > c1 else pool[0]
            return pick, f"Lệch {pool[0]}:{c0}/{pool[1]}:{c1} -> {pick}", 0.73
        if abs(c0 - c1) >= 4:
            pick = pool[1] if c0 > c1 else pool[0]
            return pick, f"Hồi quy {pick}", 0.62

        return last, f"Theo nhịp ({last})", 0.45

    def predict(self, mode: str) -> Tuple[Optional[str], str]:
        """Trả về (cửa_chọn hoặc None nếu bỏ qua phiên, lý_do)."""
        tx_seq = [e.tx for e in self.entries]
        cl_seq = [e.cl for e in self.entries]

        if mode == "AUTO_XIEN":
            tx_pick, tx_r, tx_conf = self._predict_seq(tx_seq, ("T", "X"))
            cl_pick, cl_r, cl_conf = self._predict_seq(cl_seq, ("C", "L"))
            min_conf = min(tx_conf, cl_conf)
            if min_conf < self.XIEN_MIN_CONFIDENCE:
                return None, f"Bỏ qua Xiên (tin cậy {min_conf:.0%} < {self.XIEN_MIN_CONFIDENCE:.0%})"
            return f"{tx_pick}{cl_pick}", f"Xiên {tx_pick}{cl_pick} ({min_conf:.0%}: {tx_r} | {cl_r})"

        if mode == "AUTO_ALL":
            tx_pick, tx_r, tx_conf = self._predict_seq(tx_seq, ("T", "X"))
            cl_pick, cl_r, cl_conf = self._predict_seq(cl_seq, ("C", "L"))
            # Chỉ đánh Xiên khi cả hai cửa đều đạt tin cậy rất cao (>= 0.76)
            if min(tx_conf, cl_conf) >= 0.76:
                return f"{tx_pick}{cl_pick}", f"Xiên tin cậy cao ({min(tx_conf, cl_conf):.0%})"
            if cl_conf > tx_conf:
                return cl_pick, f"{cl_r} ({cl_conf:.0%})"
            return tx_pick, f"{tx_r} ({tx_conf:.0%})"

        if mode == "AUTO_CL":
            pick, reason, conf = self._predict_seq(cl_seq, ("C", "L"))
            return pick, f"{reason} ({conf:.0%})"

        pick, reason, conf = self._predict_seq(tx_seq, ("T", "X"))
        return pick, f"{reason} ({conf:.0%})"


"""Đồng bộ lịch sử phiên & tín hiệu mở/kết thúc phiên chung cho tất cả tài khoản theo từng game."""

import asyncio
import logging
from typing import Dict, Set


logger = logging.getLogger("tkgame.sync")


class SharedSyncHub:
    """Chỉ cần 1 tài khoản trong nhóm/kênh lịch sử, toàn bộ tài khoản khác sẽ nhận dữ liệu và cược chung."""

    def __init__(self) -> None:
        self.analyzers: Dict[str, HistoryPatternAnalyzer] = {
            "tkgame": HistoryPatternAnalyzer("tkgame"),
            "et88": HistoryPatternAnalyzer("et88"),
        }
        self.bots: Dict[str, Set[object]] = {"tkgame": set(), "et88": set()}
        self._last_open_id: Dict[str, int] = {}
        self._last_settled_id: Dict[str, int] = {}
        self._last_closed_id: Dict[str, int] = {}

    def get_analyzer(self, provider_key: str) -> HistoryPatternAnalyzer:
        if provider_key not in self.analyzers:
            self.analyzers[provider_key] = HistoryPatternAnalyzer(provider_key)
        return self.analyzers[provider_key]

    def register_bot(self, provider_key: str, bot: object) -> None:
        self.bots.setdefault(provider_key, set()).add(bot)

    def unregister_bot(self, provider_key: str, bot: object) -> None:
        if provider_key in self.bots:
            self.bots[provider_key].discard(bot)

    def feed_history(self, provider_key: str, text: str):
        return self.get_analyzer(provider_key).feed_text(text)

    async def broadcast_round_open(self, provider_key: str, round_info) -> None:
        if self._last_open_id.get(provider_key, -1) >= round_info.round_id:
            return
        self._last_open_id[provider_key] = round_info.round_id
        for bot in list(self.bots.get(provider_key, ())):
            asyncio.create_task(bot._on_shared_round_open(round_info))

    async def broadcast_round_closed(self, provider_key: str, round_id: int) -> None:
        if self._last_closed_id.get(provider_key, -1) >= round_id:
            return
        self._last_closed_id[provider_key] = round_id
        for bot in list(self.bots.get(provider_key, ())):
            asyncio.create_task(bot._on_shared_round_closed(round_id))

    async def broadcast_round_settled(self, provider_key: str, round_info) -> None:
        if self._last_settled_id.get(provider_key, -1) >= round_info.round_id:
            return
        self._last_settled_id[provider_key] = round_info.round_id
        for bot in list(self.bots.get(provider_key, ())):
            asyncio.create_task(bot._on_shared_round_settled(round_info))


"""
TKGame Auto-Bet Bot — Core Logic.
State machine: WAITING -> BETTING -> WAITING hoặc PAUSED.
Martingale: gấp đôi khi thua, về mốc khi thắng.
"""
import asyncio
import logging
import math
import random
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from fractions import Fraction
from typing import Optional, Callable

from telethon import TelegramClient, events
from telethon.tl.types import User


_DEFAULT_SYNC_HUB = SharedSyncHub()

logger = logging.getLogger("tkgame.bot")
TKGAME_TIMEZONE = timezone(timedelta(hours=7))
AI_BET_MODES = {"TX", "CL", "XIEN", "ALL"}
BET_MODES = {
    "T": ("T",), "X": ("X",), "C": ("C",), "L": ("L",),
    "TL": ("TL",), "TC": ("TC",), "XL": ("XL",), "XC": ("XC",),
    "TX": ("T", "X"), "CL": ("C", "L"),
    "XIEN": ("TL", "TC", "XL", "XC"),
    "ALL": ("T", "X", "C", "L", "TL", "TC", "XL", "XC"),
}
GROUP_POLL_SECONDS = 2
MAX_OPEN_AGE = 8


class BotState(Enum):
    WAITING = "waiting"              # Chờ phiên mới mở
    BETTING = "betting"              # Đã gửi lệnh cược, chờ kết quả
    PAUSED = "paused"               # Tạm dừng (stop-loss, manual)
    STOPPED = "stopped"             # Dừng hoàn toàn


@dataclass
class BotSessionState:
    """Trạng thái của 1 session bot."""
    session_name: str
    state: BotState = BotState.WAITING
    current_round: Optional[RoundInfo] = None
    last_bet: Optional[BetResult] = None
    base_bet: int = 1000
    current_bet: int = 1000
    bet_side: str = "X"
    consecutive_losses: int = 0
    consecutive_wins: int = 0
    total_sessions: int = 0
    total_wins: int = 0
    total_losses: int = 0
    total_profit: int = 0
    start_balance: int = 0
    current_balance: int = 0
    daily_profit: int = 0


class AutoBetBot:
    """Bot tự động cược Tài Xỉu trên @tkgame."""

    def __init__(
        self,
        client: TelegramClient,
        session_name: str,
        config: dict,
        on_state_change: Optional[Callable] = None,
        ledger=None,
        report=None,
        account_name=None,
        persistence_key=None,
        sync_hub=None,
    ):
        self.client = client
        self.session_name = session_name
        self.config = config
        self.on_state_change = on_state_change
        self.ledger = ledger
        self.report = report
        self.account_name = account_name or session_name
        self.persistence_key = persistence_key

        provider_key = config.get("provider", "tkgame")
        if provider_key not in PROVIDERS:
            raise ValueError("Phòng cược không hợp lệ.")
        self.provider_key = provider_key
        self.provider = PROVIDERS[provider_key]
        self.parser = self.provider["parser"]
        # Bot target
        self.bot_username = config.get("bot_username", "@tkgame")
        self.bot_id = config.get("bot_id", 8415539106)
        self.group_username = config.get("group_username", "@TKGameGroup")
        self.group_announce_bot_id = config.get("group_announce_bot_id", 8881920706)

        if provider_key != "tkgame":
            self.bot_username = self.provider["bot"]
            self.bot_id = config.get(f"{provider_key}_bot_id", self.provider["bot_id"])
            self.group_username = self.provider["group"]
            self.group_announce_bot_id = config.get(f"{provider_key}_announce_bot_id", self.provider["announce_id"])

        # State
        self.state = BotSessionState(
            session_name=session_name,
            base_bet=config.get("base_bet", 1000),
            current_bet=config.get("base_bet", 1000),
            bet_side=config.get("bet_side", "X"),
        )
        self.state.current_bet = self.state.base_bet

        # Config
        self.martingale_multiplier = Fraction(str(config.get("martingale_multiplier", 2.0)))
        self.net_payout = Fraction(str(config.get("payout_multiplier", 1.95))) - 1
        self.recover_losses = config.get("recover_losses", config.get("recover_at_195", False))
        self.max_when_short = config.get("max_when_short", False)
        self.auto_withdraw_at = config.get("auto_withdraw_at", 0) if self.provider["withdraw"] else 0
        self._streak_loss = 0
        self.max_martingale_steps = config.get("max_martingale_steps", 8)
        self.stop_loss_balance = config.get("stop_loss_balance", 50000)
        self.target_profit = config.get("target_profit", 200000)
        self.max_daily_loss = config.get("max_daily_loss", 500000)
        self.bet_delay = config.get("bet_delay_seconds", 2)
        self.round_check_timeout = config.get("round_check_timeout", 120)
        if (
            self.state.bet_side not in BET_MODES
            or self.state.base_bet <= 0
            or self.martingale_multiplier < 1
            or self.net_payout <= 0
            or self.max_martingale_steps < 0
            or self.stop_loss_balance < 0
            or self.target_profit <= 0
            or self.max_daily_loss <= 0
            or self.auto_withdraw_at < 0
            or (self.auto_withdraw_at > 0 and ledger is None)
            or not math.isfinite(self.bet_delay)
            or self.bet_delay < 0
            or not math.isfinite(self.round_check_timeout)
            or self.round_check_timeout <= 0
        ):
            raise ValueError("Cấu hình mức cược, giới hạn hoặc thời gian không hợp lệ.")

        # Bot entity cache
        self._bot_entity: Optional[User] = None
        self._group_entity = None
        self._history_entity = None
        self.sync_hub = sync_hub or _DEFAULT_SYNC_HUB
        self._pattern_ai = self.sync_hub.get_analyzer(self.provider_key)
        self.last_ai_reason = ""

        # Event handlers registered flag
        self._handlers_registered = False
        self._settlement_timer = None
        self.access_allowed = lambda: True
        self._group_task = None
        self._bet_task = None
        self._pending_side = None
        self._pending_amount = None
        self._bet_reply_cursor = None
        self._last_sent = None
        self.group_error = ""
        self.pause_reason = ""
        self.stop_after_round = False
        self._last_round_id = -1
        self._profit_date = None
        self.provider_state = {}

    async def _prepare_provider(self):
        pass

    def _bet_command(self, side, amount, use_max):
        stake = "max" if use_max else f"{amount:,}".replace(",", ".")
        return f"{side * 2} {stake}"

    async def _send_bet(self, message):
        return await self.client.send_message(self._bot_entity, message)

    def save_state(self):
        if not self.ledger or not self.persistence_key:
            return
        values = {key: value for key, value in vars(self.state).items()
                  if key not in ("state", "current_round", "last_bet")}
        current = self.state.current_round
        checkpoint = {
            "values": values, "state": self.state.state.value,
            "round": {"round_id": current.round_id, "min_bet": current.min_bet,
                      "max_per_user": current.max_per_user, "max_per_side": current.max_per_side} if current else None,
            "side": self._pending_side, "amount": self._pending_amount, "cursor": self._bet_reply_cursor,
            "last_round": self._last_round_id, "last_sent": self._last_sent,
            "streak_loss": self._streak_loss, "stop_after": self.stop_after_round,
            "pause_reason": self.pause_reason,
            "provider_state": self.provider_state,
        }
        self.ledger.save_job(self.persistence_key, self.config, checkpoint)

    async def start(self, checkpoint=None):
        """Khởi động bot, đăng ký event handlers."""
        me = await self.client.get_me()
        if me.bot:
            raise RuntimeError("Chế độ tự cược yêu cầu tài khoản Telegram cá nhân.")
        self._user_id = me.id
        self._ledger_user_id = f"et88:{me.id}" if self.provider_key == "et88" else me.id
        self._bot_entity = await self.client.get_entity(self.bot_username)
        if not self._bot_entity.bot or (self.bot_id is not None and self._bot_entity.id != self.bot_id):
            raise RuntimeError("ID hoặc loại tài khoản của bot đích không khớp cấu hình.")
        self.bot_id = self._bot_entity.id
        self.group_announce_bot_id = self.group_announce_bot_id or self.bot_id
        try:
            self._group_entity = await self.client.get_entity(self.group_username)
        except Exception as exc:
            self._group_entity = None
            logger.warning("[%s] Chưa vào nhóm %s (%s) — sẽ nhận tín hiệu cược chung qua SyncHub.", self.session_name, self.group_username, type(exc).__name__)
        hist_id = provider.get("history_channel_id")
        hist_user = provider.get("history_channel_username")
        for target in (hist_id, hist_user):
            if not target:
                continue
            try:
                self._history_entity = await self.client.get_entity(target)
                hist_msgs = await self.client.get_messages(self._history_entity, limit=35)
                for hm in reversed(hist_msgs):
                    if hm and hm.raw_text:
                        self.sync_hub.feed_history(self.provider_key, hm.raw_text)
                logger.info("[%s] Đã nạp %d phiên lịch sử từ %s", self.session_name, len(self._pattern_ai.entries), target)
                break
            except Exception as exc:
                logger.warning("[%s] Chưa đọc được kênh lịch sử %s (%s)", self.session_name, target, type(exc).__name__)

        self.state.state = BotState.PAUSED
        if checkpoint:
            for key, value in checkpoint["values"].items():
                if key in vars(self.state) and key not in ("state", "current_round", "last_bet", "session_name"):
                    setattr(self.state, key, value)
            self.state.state = BotState(checkpoint["state"])
            self.state.current_round = RoundInfo(**checkpoint["round"]) if checkpoint.get("round") else None
            self._pending_side = checkpoint.get("side")
            self._pending_amount = checkpoint.get("amount")
            self._bet_reply_cursor = checkpoint.get("cursor")
            self._last_round_id = checkpoint.get("last_round", -1)
            self._last_sent = checkpoint.get("last_sent")
            self._streak_loss = checkpoint.get("streak_loss", 0)
            self.stop_after_round = checkpoint.get("stop_after", False)
            self.pause_reason = checkpoint.get("pause_reason", "")
            self.provider_state = checkpoint.get("provider_state", {})
        await self._prepare_provider()
        self._register_handlers()
        self._handlers_registered = True
        try:
            if not checkpoint:
                await self._fetch_balance()
            latest = await self.client.get_messages(self._group_entity, limit=1) if self._group_entity else []
            if self.state.state == BotState.BETTING:
                if not self._bet_reply_cursor:
                    self.state.state = BotState.PAUSED
                    self.pause_reason = "Chưa xác định được trạng thái lệnh trước khi khởi động lại."
                else:
                    await self._poll_bet_reply()
                    if self.state.state == BotState.BETTING:
                        self._settlement_timer = asyncio.get_running_loop().call_later(
                            self.round_check_timeout, self._settlement_timed_out, self.state.current_round)
            elif not checkpoint or self.state.state == BotState.WAITING:
                self.state.state = BotState.WAITING
                if checkpoint:
                    balance = await self._read_balance()
                    if balance is None:
                        raise RuntimeError("Chưa xác minh được số dư sau khi khôi phục.")
                    self.state.current_balance = balance
                if not await self._maybe_withdraw():
                    await self._check_stop_conditions()
            self.save_state()
            self.sync_hub.register_bot(self.provider_key, self)
            self._group_task = asyncio.create_task(self._poll_group(latest[0].id if latest else 0))
        except BaseException:
            await self.stop()
            raise

        logger.info(
            f"[{self.session_name}] Bot khởi động — "
            f"Base bet: {self.state.base_bet:,}đ, "
            f"Side: {self.state.bet_side}, "
            f"Balance: {self.state.current_balance:,}đ"
        )

    def _register_handlers(self):
        """Đăng ký các event handler cho tin nhắn từ bot và group."""

        self.client.add_event_handler(
            self._handle_bot_message,
            events.NewMessage(chats=self._bot_entity, from_users=self._bot_entity, incoming=True),
        )
        if self._history_entity:
            self.client.add_event_handler(
                self._handle_history_message,
                events.NewMessage(chats=self._history_entity, incoming=True),
            )

    async def _handle_history_message(self, event):
        if event.message and event.message.raw_text:
            self.sync_hub.feed_history(self.provider_key, event.message.raw_text)

    async def _handle_bot_message(self, event):
        await self._handle_private_text(event.message.raw_text or "")

    async def _handle_private_text(self, text):
        # 2. Check kết quả cược cá nhân
        results = self.parser.bet_results(text)
        if self.provider_key == "et88":
            for result in results:
                result.user_id = self._user_id
        matches = [
            result for result in results
            if self._pending_side and result.bet_side in (self._pending_side, self._pending_side * 2)
            and result.bet_amount == self._pending_amount
        ]
        if len(matches) > 1 and self.state.state == BotState.BETTING and self.state.current_round:
            result = matches[0]
            if result.round_id == self.state.current_round.round_id and result.user_id == self._user_id:
                self.state.state = BotState.PAUSED
                self.pause_reason = "Có nhiều vé cùng cửa và số tiền. Kiểm tra lịch sử cược."
            return
        bet_result = matches[0] if matches else None
        if bet_result:
            pending = self.state.current_round
            if (
                self.state.state != BotState.BETTING
                or pending is None
                or bet_result.round_id != pending.round_id
                or bet_result.user_id != self._user_id
            ):
                return
            if self._settlement_timer:
                self._settlement_timer.cancel()
            profit = bet_result.payout - bet_result.bet_amount
            try:
                self._refresh_profit_date()
                if self.ledger:
                    self.ledger.record(getattr(self, "_ledger_user_id", self._user_id),
                                       bet_result.bet_code, self._profit_date.isoformat(), profit)
            except sqlite3.Error:
                self.state.state = BotState.PAUSED
                self.pause_reason = "Không ghi được sổ lãi/lỗ. Đã dừng cược."
                return
            self.state.total_profit += profit
            self.state.daily_profit = (
                self.ledger.daily_profit(getattr(self, "_ledger_user_id", self._user_id), self._profit_date.isoformat())
                if self.ledger else self.state.daily_profit + profit)
            self.state.last_bet = bet_result
            self.state.current_balance = bet_result.balance_after

            if bet_result.status == "Thắng":
                self.state.consecutive_wins += 1
                self.state.consecutive_losses = 0
                self._streak_loss = 0
                self.state.total_wins += 1
                self.state.current_bet = self.state.base_bet  # Reset về mốc đầu
                logger.info(
                    f"[{self.session_name}] THẮNG — "
                    f"+{profit:,}đ | Balance: {bet_result.balance_after:,}đ | "
                    f"Reset bet về {self.state.base_bet:,}đ"
                )
            else:
                self.state.current_bet = self._bet_after_loss(bet_result.bet_amount)
                self.state.consecutive_losses += 1
                self.state.consecutive_wins = 0
                self.state.total_losses += 1
                self._streak_loss += bet_result.bet_amount
                if self.state.consecutive_losses > self.max_martingale_steps:
                    # Vượt max steps -> reset
                    logger.warning(
                        f"[{self.session_name}] Vượt {self.max_martingale_steps} steps "
                        f"martingale — reset về base"
                    )
                    self.state.consecutive_losses = 0
                    self._streak_loss = 0

                logger.info(
                    f"[{self.session_name}] THUA — "
                    f"-{bet_result.bet_amount:,}đ | Balance: {bet_result.balance_after:,}đ | "
                    f"Next bet: {self.state.current_bet:,}đ (step {self.state.consecutive_losses})"
                )

            self.state.state = BotState.WAITING
            self.state.current_round = None
            self._pending_side = None
            self._pending_amount = None
            self._bet_reply_cursor = None
            self.state.total_sessions += 1
            if self.report:
                try:
                    total = f"{self.ledger.total():+,} đ" if self.ledger else f"{self.state.total_profit:+,} đ"
                except sqlite3.Error:
                    total = "Chưa đọc được sổ"
                self.report(
                    f"{self.provider['label']} | Phiên #{bet_result.round_id} · {self.account_name}\n"
                    f"{bet_result.bet_side} · {bet_result.status} · Vé {bet_result.bet_amount:,} đ\n\n"
                    f"Lãi/lỗ phiên  {profit:+,} đ\n"
                    f"Lần chạy này  {self.state.total_profit:+,} đ\n"
                    f"Toàn bộ đã ghi  {total}\n"
                    f"Ví TK  {self.state.current_balance:,} đ"
                )
            if not await self._maybe_withdraw():
                await self._check_stop_conditions()
            self.save_state()
            return

        if self.parser.is_opposite_block(text) or self.parser.is_not_open(text):
            if self.state.state == BotState.BETTING:
                self.state.state = BotState.PAUSED
                self.pause_reason = "TKGame từ chối lệnh cược."
                logger.warning("[%s] TKGame từ chối lệnh. Kiểm tra tài khoản trước khi chạy lại.", self.session_name)
            return

        # 5. Check tài khoản info
        acc_info = self.parser.is_account_info(text)
        if acc_info and acc_info.user_id == self._user_id:
            self.state.current_balance = acc_info.balance_tk
            if self.state.state == BotState.WAITING and acc_info.balance_tk <= 0:
                await self._check_stop_conditions()
            logger.info(
                f"[{self.session_name}] TK Balance: {acc_info.balance_tk:,}đ | "
                f"Total bet: {acc_info.total_bet:,}đ | VIP: {acc_info.vip_level}"
            )
            return

    async def _poll_group(self, cursor):
        while True:
            if self._group_entity:
                try:
                    async with asyncio.timeout(8):
                        messages = await self.client.get_messages(self._group_entity, limit=30, min_id=cursor)
                    self.group_error = ""
                    if messages:
                        cursor = messages[0].id
                    for message in reversed(messages):
                        await self._handle_group_message(message)
                except Exception as error:
                    name = type(error).__name__
                    if self.group_error != name:
                        logger.warning("[%s] Chưa đọc được nhóm (%s).", self.session_name, name)
                    self.group_error = name
            if self.state.state == BotState.BETTING and self._bet_reply_cursor:
                try:
                    async with asyncio.timeout(5):
                        await self._poll_bet_reply()
                except Exception as error:
                    logger.debug("[%s] Chưa đọc được phản hồi cược (%s).", self.session_name, type(error).__name__)
            await asyncio.sleep(8 if self.group_error else GROUP_POLL_SECONDS)

    async def _poll_bet_reply(self):
        cursor = self._bet_reply_cursor
        messages = await self.client.get_messages(self._bot_entity, limit=12, min_id=cursor)
        if self._bet_reply_cursor != cursor:
            return
        if messages:
            self._bet_reply_cursor = messages[0].id
        for message in reversed(messages):
            if not message.out and message.sender_id == self.bot_id:
                await self._handle_private_text(message.raw_text or "")

    async def _handle_group_message(self, message):
        if message.sender_id == self.group_announce_bot_id:
            await self._handle_round_message(message.raw_text or "", message.date)


    async def _on_shared_round_open(self, round_info):
        if round_info.round_id <= self._last_round_id:
            return
        self._last_round_id = round_info.round_id
        if self.state.state != BotState.WAITING:
            return
        self.state.current_round = round_info
        self.save_state()
        await asyncio.sleep(self.bet_delay_seconds)
        if self.state.state == BotState.WAITING and self.state.current_round is round_info:
            await self._place_bet(round_info)

    async def _on_shared_round_closed(self, round_id):
        pass

    async def _on_shared_round_settled(self, round_info):
        pass

    async def _handle_round_message(self, text, posted_at):
        round_info = self.parser.is_round_open(text)
        if round_info:
            if datetime.now(timezone.utc) - posted_at <= timedelta(seconds=MAX_OPEN_AGE):
                await self.sync_hub.broadcast_round_open(self.provider_key, round_info)
            if round_info.round_id <= self._last_round_id:
                return
            self._last_round_id = round_info.round_id
            if (
                self.state.state != BotState.WAITING
                or datetime.now(timezone.utc) - posted_at > timedelta(seconds=MAX_OPEN_AGE)
            ):
                return

            logger.info("[%s] Nhận phiên mở #%s.", self.session_name, round_info.round_id)
            self.state.current_round = round_info
            if self._bet_task and not self._bet_task.done():
                self._bet_task.cancel()
            self._bet_task = asyncio.create_task(self._bet_after_delay(round_info, posted_at))
            return

        round_result = self.parser.is_round_result(text)
        closed_id = round_result.round_id if round_result else self.parser.closed_round_id(text)
        if closed_id is not None:
            self._last_round_id = max(self._last_round_id, closed_id)
            if self.state.state == BotState.WAITING and self.state.current_round is not None:
                if self.state.current_round.round_id <= closed_id:
                    self.state.current_round = None
        if round_result:
            logger.info("[%s] Kết quả phiên #%s: %s", self.session_name,
                        round_result.round_id, round_result.result_tai_xiu)

    async def _bet_after_delay(self, round_info, posted_at):
        deadline = posted_at + timedelta(seconds=self.bet_delay)
        await asyncio.sleep(max(0, (deadline - datetime.now(timezone.utc)).total_seconds()))
        if (
            self.state.state == BotState.WAITING
            and self.state.current_round is round_info
            and self._last_round_id == round_info.round_id
            and datetime.now(timezone.utc) <= deadline + timedelta(seconds=MAX_OPEN_AGE)
        ):
            await self._place_bet(round_info)

    def _bet_after_loss(self, amount):
        if self.state.consecutive_losses >= self.max_martingale_steps:
            return self.state.base_bet
        if self.recover_losses:
            target = math.floor(self.state.base_bet * self.net_payout)
            return math.ceil((self._streak_loss + amount + target) / self.net_payout)
        return math.ceil(amount * self.martingale_multiplier)

    def _needs_max(self):
        stake = self.state.current_bet
        return (
            self.max_when_short
            and self.state.current_balance - stake < self._bet_after_loss(stake)
        )

    async def _place_bet(self, round_info):
        await self._check_stop_conditions()
        if self.state.state != BotState.WAITING:
            return

        use_max = self._needs_max()
        if use_max:
            try:
                async with asyncio.timeout(16):
                    balance = await self._read_balance()
            except TimeoutError:
                balance = None
            except Exception as error:
                logger.warning("[%s] Chưa xác minh được Ví TK cho lệnh max (%s).", self.session_name, type(error).__name__)
                balance = None
            if self.state.state != BotState.WAITING or self.state.current_round is not round_info:
                return
            if balance is None:
                self.state.state = BotState.PAUSED
                self.pause_reason = "Chưa đọc được Ví TK mới để gửi lệnh max."
                return
            self.state.current_balance = balance
            if await self._maybe_withdraw():
                return
            await self._check_stop_conditions()
            if self.state.state != BotState.WAITING:
                return
            use_max = self._needs_max()
        amount = self.state.current_balance if use_max else self.state.current_bet
        if (
            not round_info.min_bet <= amount <= min(round_info.max_per_user, round_info.max_per_side)
            or self.state.current_balance - amount < self.stop_loss_balance
            or self.state.daily_profit - amount < -self.max_daily_loss
        ):
            self.state.state = BotState.PAUSED
            self.pause_reason = "Mức cược vượt giới hạn phiên, ngưỡng Ví TK hoặc mức lỗ ngày."
            logger.warning("[%s] %s", self.session_name, self.pause_reason)
            return

        if self.state.bet_side in AI_BET_MODES:
            ai_map = {"TX": "AUTO_TX", "CL": "AUTO_CL", "XIEN": "AUTO_XIEN", "ALL": "AUTO_ALL"}
            ai_mode = ai_map[self.state.bet_side]
            side, reason = self._pattern_ai.predict(ai_mode)
            self.last_ai_reason = reason
            if side is None:
                logger.info("[%s] Bỏ qua phiên #%s: %s", self.session_name, round_info.round_id, reason)
                self.state.current_round = None
                return
            logger.info("[%s] Chọn %s (%s)", self.session_name, side, reason)
        else:
            side = random.choice(BET_MODES[self.state.bet_side])
            self.last_ai_reason = ""
        self._pending_side = side
        self._pending_amount = amount
        message = self._bet_command(side, amount, use_max)
        if self.persistence_key:
            latest = await self.client.get_messages(self._bot_entity, limit=1)
            self._bet_reply_cursor = latest[0].id if latest else 1
        if self.state.state != BotState.WAITING or (
            self.state.current_round is not None and self.state.current_round is not round_info
        ):
            return
        if not self.access_allowed():
            await self._check_stop_conditions()
            return
        self.state.state = BotState.BETTING
        self.save_state()
        self._settlement_timer = asyncio.get_running_loop().call_later(
            self.round_check_timeout, self._settlement_timed_out, round_info,
        )
        try:
            sent = await self._send_bet(message)
            if self.state.state == BotState.BETTING and self.state.current_round is round_info:
                self._bet_reply_cursor = sent.id
            self._last_sent = (round_info.round_id, message)
            self.save_state()
            logger.info("[%s] Đã gửi cược phiên #%s: %s", self.session_name, round_info.round_id, message)
        except Exception:
            if self.state.state == BotState.BETTING and self.state.current_round is round_info:
                self.state.state = BotState.PAUSED
                self.pause_reason = "Chưa xác nhận được lệnh cược. Kiểm tra lịch sử trước khi chạy lại."
            logger.exception("[%s] Không xác nhận được lệnh cược.", self.session_name)
            self.save_state()

    def _settlement_timed_out(self, round_info):
        if self.state.state == BotState.BETTING and self.state.current_round is round_info:
            self.state.state = BotState.PAUSED
            self.pause_reason = "Chưa nhận kết quả cược. Kiểm tra lịch sử trước khi chạy lại."
            logger.warning("[%s] Chưa nhận kết quả phiên #%s.", self.session_name, round_info.round_id)
            self.save_state()

    async def _fetch_balance(self):
        balance = await self._read_balance()
        if balance is None:
            raise RuntimeError(f"{self.bot_username} chưa trả về số dư mới. Mở bot phòng, bấm Tài khoản rồi thử lại.")
        self.state.start_balance = balance
        self.state.current_balance = balance

    async def _read_balance(self):
        request = await self.client.send_message(self._bot_entity, self.provider["account"])
        account = await self._wait_for_balance(request.id, timeout=6)
        if account is None:
            account = await self._balance_from_button(request.id)
        return account.balance_tk if account else None

    def _account_in(self, message):
        if not message or message.out or message.sender_id != self.bot_id:
            return None
        account = self.parser.is_account_info(message.raw_text or "")
        return account if account and account.user_id == self._user_id else None

    async def _wait_for_balance(self, after_id, timeout, edited=None):
        try:
            async with asyncio.timeout(timeout):
                while True:
                    for message in await self.client.get_messages(self._bot_entity, limit=12, min_id=after_id):
                        account = self._account_in(message)
                        if account:
                            return account
                    if edited:
                        message = await self.client.get_messages(self._bot_entity, ids=edited.id)
                        if message and message.raw_text != edited.raw_text:
                            account = self._account_in(message)
                            if account:
                                return account
                    await asyncio.sleep(1)
        except TimeoutError:
            return None

    async def _balance_from_button(self, after_id):
        async for message in self.client.iter_messages(self._bot_entity, limit=80):
            if message.out or message.sender_id != self.bot_id:
                continue
            for row in message.buttons or ():
                for button in row:
                    if button.text.strip().casefold() == self.provider["account"].casefold() and button.data is not None:
                        try:
                            async with asyncio.timeout(5):
                                await button.click()
                        except TimeoutError:
                            pass
                        return await self._wait_for_balance(after_id, timeout=10, edited=message)
        return None

    def _refresh_profit_date(self):
        today = datetime.now(TKGAME_TIMEZONE).date()
        if self._profit_date != today:
            self.state.daily_profit = self.ledger.daily_profit(getattr(self, "_ledger_user_id", self._user_id), today.isoformat()) if self.ledger else 0
            self._profit_date = today

    async def _maybe_withdraw(self):
        if not self.auto_withdraw_at or not self.access_allowed():
            return False
        balance = self.state.current_balance
        try:
            allowed = self.ledger.claim_withdrawal(getattr(self, "_ledger_user_id", self._user_id), self.auto_withdraw_at, balance)
        except sqlite3.Error:
            self.state.state = BotState.PAUSED
            self.pause_reason = "Không ghi được trạng thái rút. Đã dừng cược."
            return True
        if balance < self.auto_withdraw_at:
            return False
        self.state.state = BotState.PAUSED
        if not allowed:
            self.pause_reason = f"Mốc rút đã được xử lý. Kiểm tra giao dịch tại {self.bot_username}."
            return True
        self.pause_reason = "Đã đạt mốc rút. Đang gửi /rut all."
        try:
            async with asyncio.timeout(8):
                await self.client.send_message(self._bot_entity, self.provider["withdraw"])
        except Exception:
            self.pause_reason = f"Chưa xác nhận gửi được /rut all. Kiểm tra {self.bot_username} trước khi thử lại."
        else:
            self.pause_reason = f"Đã gửi /rut all. Kiểm tra kết quả rút tại {self.bot_username}."
        if self.report:
            self.report(f"Rút theo mốc · {self.account_name}\nVí TK trước lệnh: {balance:,} đ\n{self.pause_reason}")
        return True

    async def _check_stop_conditions(self):
        """Kiểm tra điều kiện dừng cược."""
        if not self.access_allowed():
            self.state.state = BotState.PAUSED
            self.state.current_round = None
            self.pause_reason = "Gói đã hết hạn. Dùng /key để gia hạn rồi bật lại phòng."
            return
        if self.stop_after_round:
            self.state.state = BotState.PAUSED
            self.pause_reason = "Đã chốt tay đang cược và dừng theo yêu cầu."
            return
        # Stop loss theo số dư
        if self.state.current_balance <= 0:
            self.state.state = BotState.PAUSED
            self.pause_reason = "Ví TK đã về 0. Tự cược đã dừng."
            logger.warning("[%s] %s", self.session_name, self.pause_reason)
            if self.on_state_change:
                self.on_state_change(self.session_name, self.state)
            return
        if self.state.current_balance <= self.stop_loss_balance:
            logger.warning(
                f"[{self.session_name}] STOP LOSS: Balance {self.state.current_balance:,}đ "
                f"<= {self.stop_loss_balance:,}đ"
            )
            self.state.state = BotState.PAUSED
            self.pause_reason = "Số dư Ví TK đã chạm ngưỡng dừng."
            if self.on_state_change:
                self.on_state_change(self.session_name, self.state)
            return

        # Target profit
        current_profit = self.state.current_balance - self.state.start_balance
        if current_profit >= self.target_profit and self.state.start_balance > 0:
            logger.info(
                f"[{self.session_name}] TARGET PROFIT: +{current_profit:,}đ "
                f">= {self.target_profit:,}đ"
            )
            self.state.state = BotState.PAUSED
            self.pause_reason = "Đã đạt mục tiêu lợi nhuận."
            if self.on_state_change:
                self.on_state_change(self.session_name, self.state)
            return

        # Max daily loss
        try:
            self._refresh_profit_date()
        except sqlite3.Error:
            self.state.state = BotState.PAUSED
            self.pause_reason = "Không kiểm tra được giới hạn lỗ ngày. Đã dừng cược."
            return
        daily_loss = max(0, -self.state.daily_profit)
        if daily_loss >= self.max_daily_loss:
            logger.warning(
                f"[{self.session_name}] MAX DAILY LOSS: -{daily_loss:,}đ "
                f">= {self.max_daily_loss:,}đ"
            )
            self.state.state = BotState.PAUSED
            self.pause_reason = "Đã chạm giới hạn lỗ trong ngày."
            if self.on_state_change:
                self.on_state_change(self.session_name, self.state)
            return

        # Giới hạn martingale — nếu bet quá lớn so với balance
        if not self.max_when_short and self.state.current_bet > self.state.current_balance:
            logger.warning(
                f"[{self.session_name}] Bet {self.state.current_bet:,}đ > "
                f"Balance {self.state.current_balance:,}đ — PAUSED"
            )
            self.state.state = BotState.PAUSED
            self.pause_reason = "Ví TK không đủ cho mức cược hiện tại."
            if self.on_state_change:
                self.on_state_change(self.session_name, self.state)
            return

    def set_base_bet(self, amount: int):
        """Thay đổi mức cược khởi điểm."""
        if amount <= 0:
            raise ValueError("Mức cược phải lớn hơn 0.")
        if self.state.state == BotState.BETTING:
            raise RuntimeError("Đợi kết quả cược hiện tại trước khi đổi mức cược.")
        self.state.base_bet = amount
        self.state.current_bet = amount
        self.state.consecutive_losses = 0
        self._streak_loss = 0
        self.config["base_bet"] = amount
        self.save_state()
        logger.info(f"[{self.session_name}] Base bet changed to {amount:,}đ")

    def set_bet_side(self, side: str):
        """Thay đổi cửa cược mặc định."""
        if side in BET_MODES:
            self.state.bet_side = side
            logger.info(f"[{self.session_name}] Bet side changed to {side}")

    def get_stats(self) -> dict:
        """Trả về thống kê hiện tại."""
        s = self.state
        return {
            "session": self.account_name,
            "provider": self.provider["label"],
            "state": s.state.value,
            "pause_reason": self.pause_reason,
            "balance": s.current_balance,
            "start_balance": s.start_balance,
            "profit": s.total_profit,
            "base_bet": s.base_bet,
            "current_bet": s.current_bet,
            "bet_side": s.bet_side,
            "martingale_multiplier": float(self.martingale_multiplier),
            "payout_multiplier": float(self.net_payout + 1),
            "recover_losses": self.recover_losses,
            "pending_side": self._pending_side if s.state == BotState.BETTING else None,
            "last_sent": self._last_sent,
            "last_round": self._last_round_id if self._last_round_id >= 0 else None,
            "group_error": self.group_error,
            "consecutive_losses": s.consecutive_losses,
            "total_sessions": s.total_sessions,
            "wins": s.total_wins,
            "losses": s.total_losses,
            "win_rate": f"{s.total_wins / max(s.total_sessions, 1) * 100:.1f}%",
            "current_round": s.current_round.round_id if s.current_round else None,
        }

    async def stop(self):
        """Dừng bot."""
        self.state.state = BotState.STOPPED
        if self._settlement_timer:
            self._settlement_timer.cancel()
        tasks = [task for task in (self._group_task, self._bet_task) if task]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._handlers_registered:
            self.sync_hub.unregister_bot(self.provider_key, self)
        self.client.remove_event_handler(self._handle_bot_message)
        if self._history_entity:
            try:
                self.client.remove_event_handler(self._handle_history_message)
            except Exception:
                pass
            self._handlers_registered = False
        logger.info(f"[{self.session_name}] Bot stopped.")
