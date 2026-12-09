"""Đọc ảnh phát code siêu tốc bằng RapidOCR (warm-up sẵn) và lọc gạch đỏ bằng OpenCV."""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple

import cv2
import numpy as np

try:
    from rapidocr_onnxruntime import RapidOCR
except ImportError:
    RapidOCR = None


@dataclass
class DetectedCode:
    code: str
    bbox: Tuple[int, int, int, int]
    has_red_line: bool
    red_ratio: float
    confidence: float


class CodeOCRDetector:
    def __init__(
        self,
        code_regex: str = r"\b(TKGM[A-Z0-9]{0,4}-[A-Z0-9]{5,7}-[A-Z0-9]{5,7})\b",
        red_strike_width_ratio: float = 0.28,
        debug_dir: Optional[Path] = None,
    ) -> None:
        if RapidOCR is None:
            raise RuntimeError(
                "Chưa cài rapidocr-onnxruntime. Chạy: pip install rapidocr-onnxruntime"
            )
        self.ocr = RapidOCR()
        self.code_pattern = re.compile(code_regex)
        self.red_strike_width_ratio = red_strike_width_ratio
        self.debug_dir = debug_dir
        if self.debug_dir:
            self.debug_dir.mkdir(parents=True, exist_ok=True)
        # Warm-up model ONNX ngay khi khởi tạo để lần quét ảnh đầu tiên không bị trễ
        dummy = np.zeros((64, 256, 3), dtype=np.uint8)
        try:
            self.ocr(dummy)
        except Exception:
            pass

    @staticmethod
    def _normalize_text(raw: str) -> str:
        text = raw.upper().strip()
        for dash in ("–", "—", "−", "_", "~"):
            text = text.replace(dash, "-")
        text = re.sub(r"\s*-\s*", "-", text)
        text = re.sub(r"^\d{1,2}[\.\)\:\s]+", "", text)
        return text

    @staticmethod
    def _build_red_mask(bgr: np.ndarray) -> np.ndarray:
        hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
        mask1 = cv2.inRange(hsv, np.array([0, 70, 70]), np.array([12, 255, 255]))
        mask2 = cv2.inRange(hsv, np.array([165, 70, 70]), np.array([180, 255, 255]))
        red_mask = cv2.bitwise_or(mask1, mask2)
        kernel = np.ones((2, 3), np.uint8)
        return cv2.dilate(red_mask, kernel, iterations=1)

    def _check_red_strikethrough(
        self, red_mask: np.ndarray, bbox: Tuple[int, int, int, int]
    ) -> Tuple[bool, float]:
        x1, y1, x2, y2 = bbox
        h, w = red_mask.shape[:2]
        x1 = max(0, min(w - 1, x1))
        x2 = max(x1 + 1, min(w, x2))
        y1 = max(0, min(h - 1, y1))
        y2 = max(y1 + 1, min(h, y2))

        bw = x2 - x1
        bh = y2 - y1
        ym1 = y1 + int(bh * 0.18)
        ym2 = max(ym1 + 1, y2 - int(bh * 0.18))

        roi = red_mask[ym1:ym2, x1:x2]
        if roi.size == 0:
            return False, 0.0

        cols_with_red = np.any(roi > 0, axis=0)
        ratio = float(np.sum(cols_with_red)) / float(max(1, bw))
        return ratio >= self.red_strike_width_ratio, ratio

    def analyze_image_bytes(
        self, image_bytes: bytes, debug_name: Optional[str] = None
    ) -> List[DetectedCode]:
        arr = np.frombuffer(image_bytes, dtype=np.uint8)
        bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if bgr is None:
            return []

        # Chỉ phóng to nhẹ khi ảnh quá nhỏ (< 950px) để tối ưu tốc độ OCR
        h, w = bgr.shape[:2]
        if w < 950:
            scale = 1000.0 / float(w)
            bgr = cv2.resize(
                bgr,
                (int(w * scale), int(h * scale)),
                interpolation=cv2.INTER_LINEAR,
            )

        red_mask = self._build_red_mask(bgr)
        ocr_result, _ = self.ocr(bgr)
        if not ocr_result:
            return []

        detected: List[DetectedCode] = []
        seen_codes = set()

        for item in ocr_result:
            box_pts, raw_text, conf = item
            norm_text = self._normalize_text(str(raw_text))
            matches = self.code_pattern.findall(norm_text)
            if not matches:
                continue

            xs = [int(p[0]) for p in box_pts]
            ys = [int(p[1]) for p in box_pts]
            bbox = (min(xs), min(ys), max(xs), max(ys))
            has_red, red_ratio = self._check_red_strikethrough(red_mask, bbox)

            for code in matches:
                if code in seen_codes:
                    continue
                seen_codes.add(code)
                detected.append(
                    DetectedCode(
                        code=code,
                        bbox=bbox,
                        has_red_line=has_red,
                        red_ratio=red_ratio,
                        confidence=float(conf),
                    )
                )

        if self.debug_dir and debug_name:
            self._save_debug(bgr, detected, debug_name)

        return detected

    def _save_debug(
        self, bgr: np.ndarray, detected: List[DetectedCode], debug_name: str
    ) -> None:
        vis = bgr.copy()
        for item in detected:
            x1, y1, x2, y2 = item.bbox
            color = (0, 0, 255) if item.has_red_line else (0, 255, 0)
            label = f"{'USED' if item.has_red_line else 'OK'} ({item.red_ratio:.2f})"
            cv2.rectangle(vis, (x1, y1), (x2, y2), color, 2)
            cv2.putText(
                vis,
                label,
                (x1, max(15, y1 - 5)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.5,
                color,
                1,
            )
        cv2.imwrite(str(self.debug_dir / debug_name), vis)


"""Quản lý trạng thái code đã nhập và giới hạn tối đa N code / tài khoản / đợt."""

import asyncio
import json
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Set


class CodeStateManager:
    def __init__(
        self,
        state_file: Path,
        max_codes_per_account: int = 2,
    ) -> None:
        self.state_file = Path(state_file)
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.max_codes_per_account = max_codes_per_account
        self._lock = asyncio.Lock()
        self.dead_codes: Set[str] = set()
        self.claimed_codes: Dict[str, dict] = {}
        self.drop_account_counts: Dict[str, Dict[str, int]] = {}
        self.load()

    def load(self) -> None:
        if not self.state_file.exists():
            return
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            self.dead_codes = set(data.get("dead_codes", []))
            self.claimed_codes = data.get("claimed_codes", {})
            self.drop_account_counts = data.get("drop_account_counts", {})
        except Exception:
            pass

    def _save_sync(self) -> None:
        dead_list = list(self.dead_codes)[-2500:]
        payload = {
            "dead_codes": dead_list,
            "claimed_codes": self.claimed_codes,
            "drop_account_counts": self.drop_account_counts,
        }
        self.state_file.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    async def is_code_available(self, code: str) -> bool:
        async with self._lock:
            return code not in self.dead_codes and code not in self.claimed_codes

    async def mark_code_inflight(self, code: str) -> bool:
        async with self._lock:
            if code in self.dead_codes or code in self.claimed_codes:
                return False
            self.dead_codes.add(code)
            return True

    async def release_code_if_transient(self, code: str) -> None:
        async with self._lock:
            if code not in self.claimed_codes:
                self.dead_codes.discard(code)

    async def can_account_claim(self, drop_id: int, account_name: str) -> bool:
        async with self._lock:
            count = self.drop_account_counts.get(str(drop_id), {}).get(account_name, 0)
            return count < self.max_codes_per_account

    async def record_success(
        self,
        drop_id: int,
        account_name: str,
        code: str,
        amount: str,
        balance: str,
        game_id: str,
    ) -> int:
        async with self._lock:
            self.dead_codes.add(code)
            self.claimed_codes[code] = {
                "account": account_name,
                "drop_id": drop_id,
                "amount": amount,
                "balance": balance,
                "game_id": game_id,
                "time": datetime.now().isoformat(timespec="seconds"),
            }
            drop_key = str(drop_id)
            if drop_key not in self.drop_account_counts:
                self.drop_account_counts[drop_key] = {}
            current = self.drop_account_counts[drop_key].get(account_name, 0) + 1
            self.drop_account_counts[drop_key][account_name] = current
            self._save_sync()
            return current

    async def record_dead(self, code: str) -> None:
        async with self._lock:
            self.dead_codes.add(code)
            self._save_sync()

    async def mark_account_done_for_drop(self, drop_id: int, account_name: str) -> None:
        async with self._lock:
            drop_key = str(drop_id)
            if drop_key not in self.drop_account_counts:
                self.drop_account_counts[drop_key] = {}
            self.drop_account_counts[drop_key][account_name] = self.max_codes_per_account
            self._save_sync()

    def recent_claims(self, limit: int = 10) -> List[dict]:
        items = list(self.claimed_codes.items())[-limit:]
        return [{"code": k, **v} for k, v in reversed(items)]


"""Auto-Code OCR tốc độ cao: không hàng chờ, bắn thẳng song song đa tài khoản."""

import asyncio
import hashlib
import io
import logging
import re
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from telethon import TelegramClient, events
from telethon.errors import FloodWaitError

from bot_engine import SessionManager

logger = logging.getLogger("tkgame.autocode")


def parse_tkgame_code_reply(text: str) -> Tuple[str, dict]:
    if not text:
        return "OTHER", {}

    lower = text.lower()
    if "đổi thưởng thành công" in lower:
        game_id = ""
        code = ""
        amount = ""
        balance = ""
        m_id = re.search(r"ID:\s*([0-9]+)", text)
        if m_id:
            game_id = m_id.group(1)
        m_code = re.search(r"Mã đổi thưởng:\s*\n?\s*([A-Z0-9\-]+)", text, re.IGNORECASE)
        if m_code:
            code = m_code.group(1).strip()
        m_amt = re.search(r"Số tiền nhận:\s*([^\n]+)", text)
        if m_amt:
            amount = m_amt.group(1).strip()
        m_bal = re.search(r"Ví TK:\s*([^\n]+)", text)
        if m_bal:
            balance = m_bal.group(1).strip()
        return "SUCCESS", {
            "game_id": game_id,
            "code": code,
            "amount": amount,
            "balance": balance,
        }

    used_keywords = (
        "đã được sử dụng",
        "đã sử dụng",
        "hết lượt",
        "không tồn tại",
        "không hợp lệ",
        "hết hạn",
        "đã hết",
        "sai mã",
    )
    if any(kw in lower for kw in used_keywords):
        return "USED", {}

    limit_keywords = ("đã nhận", "giới hạn", "tối đa", "lượt hôm nay")
    if any(kw in lower for kw in limit_keywords):
        return "LIMIT", {}

    return "OTHER", {}


class _AccountCodeWorker:
    def __init__(
        self,
        name: str,
        label: str,
        client: TelegramClient,
        state: CodeStateManager,
        cfg: dict,
        notify_cb: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.name = name
        self.label = label
        self.client = client
        self.state = state
        self.cfg = cfg
        self.notify_cb = notify_cb
        self.bot_entity = None
        self._handler_registered = False
        # Hàng chờ phản hồi nhẹ theo thứ tự gửi (FIFO) để bắn liên tiếp không cần đợi
        self._reply_futures: List[asyncio.Future] = []
        self._inflight_lock = asyncio.Lock()

    async def init(self) -> bool:
        bot_id = int(self.cfg.get("bot_id", 8415539106))
        bot_username = self.cfg.get("bot_username", "@tkgame")
        try:
            self.bot_entity = await self.client.get_entity(bot_id)
        except Exception:
            try:
                self.bot_entity = await self.client.get_entity(bot_username)
            except Exception as exc:
                logger.warning("[%s] Không tìm thấy bot %s: %s", self.name, bot_id, exc)
                return False

        if not self._handler_registered:
            self.client.add_event_handler(
                self._on_bot_reply,
                events.NewMessage(chats=self.bot_entity, from_users=self.bot_entity, incoming=True),
            )
            self._handler_registered = True
        return True

    def cleanup(self) -> None:
        if self._handler_registered:
            self.client.remove_event_handler(self._on_bot_reply)
            self._handler_registered = False
        for fut in self._reply_futures:
            if not fut.done():
                fut.cancel()
        self._reply_futures.clear()

    async def _on_bot_reply(self, event) -> None:
        text = event.raw_text or ""
        lower = text.lower()
        if not any(
            kw in lower
            for kw in (
                "đổi thưởng",
                "mã",
                "code",
                "sử dụng",
                "hết lượt",
                "hợp lệ",
                "giới hạn",
                "tồn tại",
            )
        ):
            return
        while self._reply_futures:
            fut = self._reply_futures.pop(0)
            if not fut.done():
                fut.set_result(text)
                break

    async def send_and_wait(self, drop_id: int, code: str) -> str:
        """Gửi thẳng /code tới bot và chờ phản hồi."""
        if not await self.state.can_account_claim(drop_id, self.name):
            return "LIMIT"

        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        cmd_prefix = self.cfg.get("command", "/code")
        cmd_text = f"{cmd_prefix} {code}"

        async with self._inflight_lock:
            self._reply_futures.append(fut)
            try:
                await self.client.send_message(self.bot_entity, cmd_text)
                logger.info("[%s] ⚡ Bắn thẳng: %s", self.name, cmd_text)
            except FloodWaitError as exc:
                if fut in self._reply_futures:
                    self._reply_futures.remove(fut)
                logger.warning("[%s] FloodWait %ss", self.name, exc.seconds)
                await asyncio.sleep(exc.seconds + 0.5)
                return "TRANSIENT"
            except Exception as exc:
                if fut in self._reply_futures:
                    self._reply_futures.remove(fut)
                logger.warning("[%s] Lỗi gửi code: %s", self.name, exc)
                return "TRANSIENT"

        timeout = float(self.cfg.get("bot_reply_timeout_sec", 6.0))
        try:
            reply_text = await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            if fut in self._reply_futures:
                self._reply_futures.remove(fut)
            return "TRANSIENT"

        status, info = parse_tkgame_code_reply(reply_text)
        if status == "SUCCESS":
            actual_code = info.get("code") or code
            max_c = int(self.cfg.get("max_codes_per_account_per_drop", 2))
            count = await self.state.record_success(
                drop_id=drop_id,
                account_name=self.name,
                code=actual_code,
                amount=info.get("amount", ""),
                balance=info.get("balance", ""),
                game_id=info.get("game_id", ""),
            )
            msg = (
                f"🎁 Auto Code Thành Công ({count}/{max_c})\n"
                f"Tài khoản: {self.label} ({self.name})\n"
                f"Mã: {actual_code}\n"
                f"Nhận: {info.get('amount', 'N/A')} | Ví TK: {info.get('balance', 'N/A')}"
            )
            logger.info(msg.replace("\n", " | "))
            if self.notify_cb:
                self.notify_cb(msg)
            return "SUCCESS"

        if status == "LIMIT":
            await self.state.mark_account_done_for_drop(drop_id, self.name)
            return "LIMIT"

        await self.state.record_dead(code)
        return "USED"


class AutoCodeManager:
    """Bắt ảnh kênh -1004461619286, OCR lọc gạch đỏ và bắn thẳng đồng loạt không cần hàng chờ."""

    def __init__(
        self,
        session_mgr: SessionManager,
        cfg: dict,
        state_file: Optional[Path] = None,
        notify_cb: Optional[Callable[[str], None]] = None,
        active_bet_clients: Optional[Callable[[], set]] = None,
    ) -> None:
        self.session_mgr = session_mgr
        self.cfg = cfg or {}
        self.notify_cb = notify_cb
        self.active_bet_clients = active_bet_clients

        data_dir = Path(state_file).parent if state_file else (Path(session_mgr.directory) / "autocode")
        self.state = CodeStateManager(
            state_file or (data_dir / "code_state.json"),
            max_codes_per_account=int(self.cfg.get("max_codes_per_account_per_drop", 2)),
        )
        debug_dir = (data_dir / "debug_images") if self.cfg.get("save_debug_images") else None
        self.detector: Optional[CodeOCRDetector] = None
        self._debug_dir = debug_dir

        self.running = False
        self.workers: Dict[str, _AccountCodeWorker] = {}
        self.listener_clients: List[TelegramClient] = []
        self.channel_entities: Dict[TelegramClient, object] = {}
        self.seen_image_hashes: Dict[int, str] = {}
        self.active_poll_tasks: Dict[int, asyncio.Task] = {}
        self._drop_locks: Dict[int, asyncio.Lock] = {}
        self._code_pattern = re.compile(
            self.cfg.get("code_regex", r"\b(TKGM[A-Z0-9]{0,4}-[A-Z0-9]{5,7}-[A-Z0-9]{5,7})\b")
        )

    def _ensure_detector(self) -> CodeOCRDetector:
        if self.detector is None:
            self.detector = CodeOCRDetector(
                code_regex=self.cfg.get(
                    "code_regex", r"\b(TKGM[A-Z0-9]{0,4}-[A-Z0-9]{5,7}-[A-Z0-9]{5,7})\b"
                ),
                red_strike_width_ratio=float(self.cfg.get("red_strike_width_ratio", 0.28)),
                debug_dir=self._debug_dir,
            )
        return self.detector

    async def start(self) -> Tuple[int, List[str]]:
        if self.running:
            return len(self.workers), []

        self._ensure_detector()
        sessions = sorted(self.session_mgr.list_sessions())
        if not sessions:
            raise RuntimeError("Chưa có tài khoản Telegram nào trong sessions/. Hãy thêm tài khoản trước.")

        errors: List[str] = []
        channel_id = int(self.cfg.get("channel_id", -1004461619286))

        for name in sessions:
            try:
                client = await self.session_mgr.login_with_session_file(name)
                me = await client.get_me()
                label = f"@{me.username}" if getattr(me, "username", None) else (me.first_name or name)
                worker = _AccountCodeWorker(name, label, client, self.state, self.cfg, self.notify_cb)
                if await worker.init():
                    self.workers[name] = worker
                    try:
                        ch = await client.get_entity(channel_id)
                        self.channel_entities[client] = ch
                        self.listener_clients.append(client)
                    except Exception:
                        pass
                else:
                    errors.append(f"{name}: chưa tìm thấy bot @tkgame")
            except Exception as exc:
                errors.append(f"{name}: {type(exc).__name__}")

        if not self.workers:
            raise RuntimeError("Không kết nối được tài khoản Telegram nào cho Auto Code.")

        if not self.listener_clients:
            await self.stop()
            raise RuntimeError(f"Chưa có tài khoản nào tham gia kênh phát code ({channel_id}).")

        # Đăng ký listener trên tối đa 2 tài khoản đầu đã vào kênh để bắt sự kiện nhanh nhất
        for client in self.listener_clients[:2]:
            ch = self.channel_entities[client]
            client.add_event_handler(self._on_new_post, events.NewMessage(chats=ch))
            client.add_event_handler(self._on_edit_post, events.MessageEdited(chats=ch))

        self.running = True
        logger.info(
            "AutoCodeManager (Zero-Queue Turbo) started: %d accounts, %d listeners",
            len(self.workers),
            min(2, len(self.listener_clients)),
        )
        return len(self.workers), errors

    async def stop(self) -> None:
        self.running = False
        for client in self.listener_clients[:2]:
            try:
                client.remove_event_handler(self._on_new_post)
                client.remove_event_handler(self._on_edit_post)
            except Exception:
                pass
        self.listener_clients.clear()
        self.channel_entities.clear()

        for task in list(self.active_poll_tasks.values()):
            task.cancel()
        self.active_poll_tasks.clear()

        in_use_by_bet = self.active_bet_clients() if self.active_bet_clients else set()
        for name, worker in list(self.workers.items()):
            worker.cleanup()
            if worker.client not in in_use_by_bet:
                self.session_mgr.active_clients.pop(name, None)
                try:
                    await worker.client.disconnect()
                except Exception:
                    pass
        self.workers.clear()
        logger.info("AutoCodeManager stopped")

    async def _on_new_post(self, event) -> None:
        if not self.running:
            return
        # Nếu kênh phát code dạng text thì bắt ngay trong 0ms
        if event.raw_text:
            text_codes = self._code_pattern.findall(event.raw_text.upper())
            if text_codes:
                asyncio.create_task(self._blast_codes_direct(event.message.id, list(dict.fromkeys(text_codes))))
        if event.photo:
            await self.handle_channel_photo(event.message, is_edit=False)
            self._ensure_active_poller(event.client, event.message.id)

    async def _on_edit_post(self, event) -> None:
        if self.running and event.photo:
            await self.handle_channel_photo(event.message, is_edit=True)

    def _ensure_active_poller(self, client: TelegramClient, msg_id: int) -> None:
        if msg_id in self.active_poll_tasks and not self.active_poll_tasks[msg_id].done():
            return

        ch = self.channel_entities.get(client)
        if ch is None:
            return

        async def _poll():
            duration = float(self.cfg.get("active_poll_duration_sec", 45))
            interval = float(self.cfg.get("active_poll_interval_sec", 1.2))
            steps = max(1, int(duration / interval))
            for _ in range(steps):
                if not self.running:
                    break
                await asyncio.sleep(interval)
                try:
                    msg = await client.get_messages(ch, ids=msg_id)
                    if msg and msg.photo:
                        await self.handle_channel_photo(msg, is_edit=True)
                except Exception:
                    pass

        self.active_poll_tasks[msg_id] = asyncio.create_task(_poll())

    async def handle_channel_photo(self, message, is_edit: bool) -> None:
        msg_id = message.id
        lock = self._drop_locks.setdefault(msg_id, asyncio.Lock())
        if lock.locked() and is_edit:
            # Nếu đang xử lý ảnh của đúng bài này rồi thì tránh tải chồng chéo
            return

        async with lock:
            buf = io.BytesIO()
            try:
                await message.download_media(file=buf)
            except Exception:
                return
            img_bytes = buf.getvalue()
            if not img_bytes:
                return

            img_hash = hashlib.sha256(img_bytes).hexdigest()
            if self.seen_image_hashes.get(msg_id) == img_hash:
                return
            self.seen_image_hashes[msg_id] = img_hash

            tag = "EDIT" if is_edit else "NEW"
            debug_name = f"msg_{msg_id}_{tag}_{img_hash[:6]}.jpg" if self._debug_dir else None

            detected = await asyncio.to_thread(
                self.detector.analyze_image_bytes, img_bytes, debug_name
            )
            if not detected:
                return

            valid_codes = [d.code for d in detected if not d.has_red_line]
            crossed = sum(1 for d in detected if d.has_red_line)
            logger.info(
                "⚡ OCR [%s] msg #%s: %d mã | 🔴 gạch đỏ: %d | 🟢 còn trống: %d",
                tag, msg_id, len(detected), crossed, len(valid_codes),
            )
            if valid_codes:
                await self._blast_codes_direct(msg_id, valid_codes)

    async def _blast_codes_direct(self, drop_id: int, codes: List[str]) -> None:
        """Bắn thẳng đồng loạt không qua hàng chờ: mỗi tài khoản bắn tối đa 2 mã cùng lúc."""
        fresh_codes: List[str] = []
        for code in codes:
            if await self.state.is_code_available(code):
                fresh_codes.append(code)
        if not fresh_codes:
            return

        eligible_workers = [
            w for w in self.workers.values()
            if await self.state.can_account_claim(drop_id, w.name)
        ]
        if not eligible_workers:
            return

        code_iter_lock = asyncio.Lock()
        code_idx = 0

        async def _next_code() -> Optional[str]:
            nonlocal code_idx
            async with code_iter_lock:
                while code_idx < len(fresh_codes):
                    c = fresh_codes[code_idx]
                    code_idx += 1
                    if await self.state.mark_code_inflight(c):
                        return c
                return None

        async def _worker_burst(worker: _AccountCodeWorker) -> None:
            max_c = int(self.cfg.get("max_codes_per_account_per_drop", 2))
            while self.running and await self.state.can_account_claim(drop_id, worker.name):
                # Lấy đồng thời tối đa số mã còn thiếu (thường là 2 mã) để bắn thẳng luôn
                batch_needed = max_c
                batch: List[str] = []
                for _ in range(batch_needed):
                    c = await _next_code()
                    if c:
                        batch.append(c)
                if not batch:
                    break

                # Bắn song song 2 mã gần như cùng lúc (cách nhau 0.05s)
                async def _fire(c_item: str, delay_idx: int) -> str:
                    if delay_idx > 0:
                        await asyncio.sleep(0.05 * delay_idx)
                    res = await worker.send_and_wait(drop_id, c_item)
                    if res == "TRANSIENT":
                        await self.state.release_code_if_transient(c_item)
                    return res

                results = await asyncio.gather(*(_fire(c, i) for i, c in enumerate(batch)))
                if "LIMIT" in results:
                    break
                # Nếu cả 2 đều SUCCESS thì vòng while tự thoát nhờ can_account_claim() == False
                # Nếu có mã USED thì vòng while tự lấy mã trống tiếp theo bắn bù ngay!

        await asyncio.gather(*(_worker_burst(w) for w in eligible_workers))
