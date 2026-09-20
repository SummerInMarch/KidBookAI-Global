"""Background generation and lookup for per-page book narration."""

import json
import logging
import os
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from sqlalchemy import select

from config import (
    PREFERRED_VOICE_MIN_SECONDS,
    PREFERRED_VOICE_MIN_SHARE,
    PREFERRED_VOICE_WINDOW_DAYS,
)
from core.datastore import Asset
from explain import DEFAULT_VOICE, TtsService, is_valid_voice
from user import EntitlementService, get_cloned_voice, is_vip_level

from .reader_service import BookReaderService


logger = logging.getLogger(__name__)
NARRATION_ASSET_TYPE = "page_narration_audio"
NARRATION_AUDIO_VERSION = "full-page-v1"


class BookNarrationService:
    """Prepares page-level narration without truncating the page text."""

    def __init__(self, db, tts_service: TtsService):
        self.db = db
        self.tts_service = tts_service
        self.reader = BookReaderService(db)
        self._inflight: set[tuple[str, int, str]] = set()
        self._lock = threading.Lock()

    def start_default_generation(self, task_id: str, user_id: int) -> None:
        """Queue the default Xiaoxue narration after a book has been generated."""
        task = self.db.get_book_task(task_id)
        if not task or self.tts_service.availability_status() != "available":
            return
        thread = threading.Thread(
            target=self._generate_book_narration,
            args=(task, int(user_id)),
            name=f"book-narration-{task_id[:12]}",
            daemon=True,
        )
        thread.start()

    def get_audio_path(self, task_id: str, page_num: int, voice_id: str) -> str:
        with self.db.session_scope() as session:
            rows = session.scalars(
                select(Asset).where(
                    Asset.task_id == task_id,
                    Asset.asset_type == NARRATION_ASSET_TYPE,
                ).order_by(Asset.id.desc())
            ).all()
        for row in rows:
            metadata = self._metadata(row.metadata_json)
            if (
                int(metadata.get("page_num") or 0) == int(page_num)
                and metadata.get("voice_id") == voice_id
                and metadata.get("audio_version") == NARRATION_AUDIO_VERSION
            ):
                if os.path.isfile(row.path):
                    return row.path
        return ""

    def get_or_start_page(self, task: Dict[str, Any], page_num: int, voice_id: str) -> str:
        existing = self.get_audio_path(task["task_id"], page_num, voice_id)
        if existing or self.tts_service.availability_status() != "available":
            return existing
        key = (task["task_id"], int(page_num), voice_id)
        with self._lock:
            if key in self._inflight:
                return ""
            self._inflight.add(key)
        thread = threading.Thread(
            target=self._generate_page,
            args=(task, int(page_num), voice_id, int(task.get("user_id") or 0), key),
            name=f"page-narration-{task['task_id'][:10]}-{page_num}",
            daemon=True,
        )
        thread.start()
        return ""

    def _generate_book_narration(self, task: Dict[str, Any], user_id: int) -> None:
        """Generate Xiaoxue first, then one proven user-preferred voice."""
        self._generate_book_voice(task, user_id, DEFAULT_VOICE)
        preferred_voice = self._preferred_voice(user_id)
        if preferred_voice and preferred_voice != DEFAULT_VOICE:
            self._generate_book_voice(task, user_id, preferred_voice)

    def _generate_book_voice(self, task: Dict[str, Any], user_id: int, voice_id: str) -> None:
        for page in self.reader.get_page_content(task):
            key = (task["task_id"], int(page["page_num"]), voice_id)
            with self._lock:
                if key in self._inflight:
                    continue
                self._inflight.add(key)
            self._generate_page(task, int(page["page_num"]), voice_id, user_id, key)

    def _preferred_voice(self, user_id: int) -> str:
        """Return one currently allowed voice only when usage shows a clear preference."""
        since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
            days=PREFERRED_VOICE_WINDOW_DAYS
        )
        voice_id = self.db.preferred_voice_for_user(
            user_id,
            since=since,
            minimum_seconds=PREFERRED_VOICE_MIN_SECONDS,
            minimum_share=PREFERRED_VOICE_MIN_SHARE,
        )
        if not voice_id:
            return ""
        entitlements = EntitlementService(self.db)
        if is_valid_voice(voice_id):
            return voice_id if is_vip_level(entitlements.get_for_user(user_id).get("level")) else ""
        cloned = get_cloned_voice(self.db, user_id)
        if (
            entitlements.has(user_id, "voice_clone")
            and cloned.get("status") == "active"
            and voice_id == cloned.get("voice_id")
        ):
            return voice_id
        return ""

    def _generate_page(
        self,
        task: Dict[str, Any],
        page_num: int,
        voice_id: str,
        user_id: int,
        key: tuple[str, int, str],
    ) -> None:
        try:
            if self.get_audio_path(task["task_id"], page_num, voice_id):
                return
            pages = self.reader.get_page_content(task)
            if page_num < 1 or page_num > len(pages):
                return
            text = self._core_narration(pages[page_num - 1].get("text", ""))
            if not text:
                return
            # 页面朗读必须提交完整正文；聊天讲解仍使用 TTS 的短文本默认上限。
            path = self.tts_service.synthesize(
                text, voice_id=voice_id, user_id=user_id, max_chars=None
            )
            self.db.add_asset(
                task["task_id"],
                NARRATION_ASSET_TYPE,
                path,
                metadata={
                    "page_num": page_num,
                    "voice_id": voice_id,
                    "text": text,
                    "audio_version": NARRATION_AUDIO_VERSION,
                },
                retained=True,
            )
            logger.info("绘本逐页朗读已生成 task=%s page=%s", task["task_id"], page_num)
        except Exception:
            logger.exception("绘本逐页朗读生成失败 task=%s page=%s", task["task_id"], page_num)
        finally:
            with self._lock:
                self._inflight.discard(key)

    @staticmethod
    def _core_narration(text: str) -> str:
        # 这里只清理排版空白，不截断页面正文。
        return " ".join(str(text or "").split())

    @staticmethod
    def _metadata(raw: str) -> Dict[str, Any]:
        try:
            value = json.loads(raw or "{}")
            return value if isinstance(value, dict) else {}
        except (TypeError, ValueError):
            return {}
