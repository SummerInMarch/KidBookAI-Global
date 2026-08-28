"""Scheduled minimisation of personal data and generated child media."""

from __future__ import annotations

import threading
import logging
import json
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List

from sqlalchemy import delete, select

from config import (
    PRIVACY_CHAT_RETENTION_DAYS,
    PRIVACY_CLEANUP_ENABLED,
    PRIVACY_CLEANUP_INTERVAL_SECONDS,
    PRIVACY_CLONE_AUDIO_RETENTION_DAYS,
    PRIVACY_PHYSICAL_ORDER_DATA_RETENTION_DAYS,
    PRIVACY_VOICE_PLAYBACK_RETENTION_DAYS,
    PDF_DOWNLOAD_RETENTION_HOURS,
)
from .datastore import Asset, BookTask, ChatMessage, ChatSession, Order, VoiceCloneRequest
from .privacy_files import chat_artifact_paths, remove_managed_paths, task_artifact_paths


logger = logging.getLogger(__name__)


class PrivacyRetentionService:
    """Removes files first-class from the data model, not just from the disk.

    Paid-order amount, payment reference, and timestamps remain intact.  Only
    child/profile inputs, generated media, raw clone audio, and stale chats are
    removed according to the configured retention policy.
    """

    def __init__(self, db):
        self.db = db

    def run_once(self, now: datetime | None = None) -> Dict[str, int]:
        # Database columns are currently naive UTC, so keep comparisons naive
        # while avoiding deprecated utcnow().
        now = now or datetime.now(timezone.utc).replace(tzinfo=None)
        result = {
            "expired_books": 0, "removed_files": 0, "expired_chats": 0,
            "expired_clone_audio": 0, "expired_download_pdfs": 0,
            "redacted_physical_orders": 0, "expired_voice_playback": 0,
        }
        file_paths = self._expire_download_pdfs(now, result)
        result["expired_books"] += self._expire_books(now)
        file_paths.extend(self._expire_clone_audio(now, result))
        self._expire_chats(now, result)
        self._redact_old_physical_orders(now, result)
        result["expired_voice_playback"] = self.db.purge_voice_playback_before(
            now - timedelta(days=PRIVACY_VOICE_PLAYBACK_RETENTION_DAYS)
        )
        removal = remove_managed_paths(file_paths)
        result["removed_files"] = removal["removed_files"] + removal["removed_directories"]
        if any(value for key, value in result.items() if key != "removed_files"):
            self.db.record_audit_event("privacy", "retention_cleanup", details=result)
        return result

    def _expire_download_pdfs(self, now: datetime, result: Dict[str, int]) -> List[str]:
        """Remove only PDFs built on demand; retained original page images remain."""
        cutoff = now - timedelta(hours=PDF_DOWNLOAD_RETENTION_HOURS)
        file_paths: List[str] = []
        with self.db.session_scope() as session:
            rows = session.scalars(
                select(Asset).where(Asset.asset_type == "pdf", Asset.created_at < cutoff)
            ).all()
            for asset in rows:
                try:
                    metadata = json.loads(asset.metadata_json or "{}")
                except (TypeError, ValueError):
                    metadata = {}
                if metadata.get("source") != "on_demand":
                    continue
                task = session.scalar(select(BookTask).where(BookTask.task_id == asset.task_id))
                if task and task.output_pdf_path == asset.path:
                    task.output_pdf_path = ""
                file_paths.append(asset.path)
                session.delete(asset)
                result["expired_download_pdfs"] += 1
        return file_paths

    def _expire_books(self, now: datetime) -> int:
        """Enforce elapsed self-service cleanup windows, never age-based expiry."""
        from .book_retention import BookRetentionService

        return BookRetentionService(self.db).run_scheduled_cleanup(now)["expired_books"]

    def _expire_chats(self, now: datetime, result: Dict[str, int]) -> None:
        cutoff = now - timedelta(days=PRIVACY_CHAT_RETENTION_DAYS)
        with self.db.session_scope() as session:
            rows = session.scalars(select(ChatSession).where(ChatSession.updated_at < cutoff)).all()
            for chat in rows:
                remove_managed_paths(chat_artifact_paths(chat.session_id))
                session.execute(delete(ChatMessage).where(ChatMessage.chat_session_id == chat.id))
                session.delete(chat)
                result["expired_chats"] += 1

    def _expire_clone_audio(self, now: datetime, result: Dict[str, int]) -> List[str]:
        cutoff = now - timedelta(days=PRIVACY_CLONE_AUDIO_RETENTION_DAYS)
        file_paths: List[str] = []
        terminal_states = ("active", "pending_confirm", "failed", "cancelled")
        with self.db.session_scope() as session:
            rows = session.scalars(
                select(VoiceCloneRequest).where(
                    VoiceCloneRequest.status.in_(terminal_states),
                    VoiceCloneRequest.created_at < cutoff,
                    VoiceCloneRequest.audio_path != "",
                )
            ).all()
            for row in rows:
                file_paths.append(row.audio_path)
                row.audio_path = ""
                result["expired_clone_audio"] += 1
        return file_paths

    def _redact_old_physical_orders(self, now: datetime, result: Dict[str, int]) -> None:
        cutoff = now - timedelta(days=PRIVACY_PHYSICAL_ORDER_DATA_RETENTION_DAYS)
        terminal_states = ("completed", "shipped", "cancelled", "refunded", "pending_refund")
        with self.db.session_scope() as session:
            rows = session.scalars(
                select(Order).where(
                    Order.edition == "physical", Order.created_at < cutoff,
                    Order.status.in_(terminal_states),
                )
            ).all()
            for order in rows:
                if not (order.draft_json or order.metadata_json or order.tracking_number):
                    continue
                order.draft_json = "{}"
                order.metadata_json = "{}"
                order.tracking_company = ""
                order.tracking_number = ""
                result["redacted_physical_orders"] += 1

class PrivacyRetentionMonitor:
    def __init__(
        self, service: PrivacyRetentionService,
        interval_seconds: int = PRIVACY_CLEANUP_INTERVAL_SECONDS,
        enabled: bool = PRIVACY_CLEANUP_ENABLED,
    ):
        self.service = service
        self.interval_seconds = interval_seconds
        self.enabled = enabled
        self._stop = threading.Event()
        self._thread = None
        self._last_run_at = ""
        self._last_error = ""
        self._is_leader = False
        self._lock_file = None

    def snapshot(self) -> Dict[str, object]:
        return {
            "status": "ok" if not self._last_error else "degraded",
            "enabled": self.enabled,
            "running": bool(self._thread and self._thread.is_alive()),
            "leader": self._is_leader,
            "last_run_at": self._last_run_at,
            "last_error": self._last_error,
        }

    def start(self):
        if not self.enabled or (self._thread and self._thread.is_alive()):
            return self._thread
        self._thread = threading.Thread(target=self._run, name="privacy-retention", daemon=True)
        self._thread.start()
        return self._thread

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)

    def _run(self) -> None:
        """Run as the one lock holder; standby workers take over after exit."""
        try:
            import fcntl

            self._lock_file = open("/tmp/kidbookai-privacy-retention.lock", "a+", encoding="utf-8")
            while not self._stop.is_set():
                try:
                    fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self._is_leader = True
                except BlockingIOError:
                    self._is_leader = False
                    self._stop.wait(min(30, self.interval_seconds))
                    continue
                try:
                    self.service.run_once()
                    self._last_run_at = datetime.now(timezone.utc).isoformat()
                    self._last_error = ""
                except Exception as exc:
                    self._last_error = type(exc).__name__
                    logger.exception("privacy retention cleanup failed")
                self._stop.wait(self.interval_seconds)
        finally:
            self._is_leader = False
            if self._lock_file:
                self._lock_file.close()
                self._lock_file = None
