"""Saved-book quota, member-expiry reminders, and self-service cleanup."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List

from sqlalchemy import select

from config import BOOK_RETENTION_SELECTION_DAYS
from .datastore import Asset, BookRetentionSelection, BookTask, Membership, Order, UserNotification
from .privacy_files import remove_managed_paths, task_artifact_paths
from .time_utils import CHINA_TIMEZONE, utc_now


class BookRetentionService:
    """Apply the same count-based saved-book policy to every client channel."""

    def __init__(self, db):
        self.db = db

    def get_state(self, user_id: int, now: datetime | None = None) -> Dict[str, Any]:
        now = now or utc_now()
        state = self.evaluate_user(user_id, now=now, auto_cleanup=False)
        with self.db.session_scope() as session:
            notices = session.scalars(
                select(UserNotification)
                .where(UserNotification.user_id == user_id, UserNotification.resolved_at.is_(None))
                .order_by(UserNotification.created_at.desc())
            ).all()
            state["notifications"] = [
                {
                    "id": notice.id,
                    "category": notice.category,
                    "title": notice.title,
                    "message": notice.message,
                    "created_at": notice.created_at.isoformat() if notice.created_at else None,
                }
                for notice in notices
            ]
        return state

    def evaluate_user(
        self, user_id: int, now: datetime | None = None, auto_cleanup: bool = False
    ) -> Dict[str, Any]:
        """Create a selection window when needed and optionally enforce elapsed windows."""
        from user import EntitlementService

        now = now or utc_now()
        policy = EntitlementService(self.db).get_book_retention_policy(user_id, now=now)
        self._record_membership_reminder(user_id, now)
        file_paths: List[str] = []
        removed = 0
        with self.db.session_scope() as session:
            tasks = self._active_tasks(session, user_id)
            excess = max(0, len(tasks) - policy["max_books"])
            selection = session.scalar(
                select(BookRetentionSelection).where(BookRetentionSelection.user_id == user_id)
            )
            if excess <= 0:
                if selection and selection.status == "pending":
                    selection.status = "cancelled"
                    selection.updated_at = now
                    self._resolve_selection_notification(session, user_id)
                state_selection = None
            elif selection and selection.status == "pending" and selection.deadline_at and selection.deadline_at <= now and auto_cleanup:
                selected = tasks[policy["max_books"]:]
                file_paths.extend(self._expire_tasks(session, selected))
                removed = len(selected)
                selection.status = "auto_cleaned"
                selection.updated_at = now
                self._resolve_selection_notification(session, user_id)
                state_selection = None
            elif selection and selection.status == "pending":
                selection.source_level = policy["source_level"]
                selection.quota = policy["max_books"]
                selection.required_delete_count = excess
                selection.updated_at = now
                state_selection = self._selection_dict(selection)
            else:
                if selection:
                    selection.source_level = policy["source_level"]
                    selection.quota = policy["max_books"]
                    selection.required_delete_count = excess
                    selection.status = "pending"
                    selection.deadline_at = now + timedelta(days=BOOK_RETENTION_SELECTION_DAYS)
                    selection.selected_task_ids_json = "[]"
                    selection.updated_at = now
                else:
                    selection = BookRetentionSelection(
                        user_id=user_id,
                        source_level=policy["source_level"],
                        quota=policy["max_books"],
                        required_delete_count=excess,
                        status="pending",
                        deadline_at=now + timedelta(days=BOOK_RETENTION_SELECTION_DAYS),
                    )
                    session.add(selection)
                    session.flush()
                self._create_notification(
                    session,
                    user_id,
                    f"book-retention-selection:{selection.id}",
                    "book_retention_selection",
                    "请选择要清理的绘本",
                    f"当前可保存 {policy['max_books']} 本，超出 {excess} 本。请在 3 天内选择要删除的绘本；逾期将自动清理最早的绘本。",
                )
                state_selection = self._selection_dict(selection)
        if file_paths:
            remove_managed_paths(file_paths)
        return {
            "policy": policy,
            "book_count": max(0, self._active_task_count(user_id)),
            "selection": state_selection,
            "auto_cleaned": removed,
        }

    def run_scheduled_cleanup(self, now: datetime | None = None) -> Dict[str, int]:
        """Run expiry reminders and any selection deadline that has elapsed."""
        now = now or utc_now()
        with self.db.session_scope() as session:
            user_ids = list(session.scalars(
                select(BookTask.user_id).where(BookTask.status.in_(("done", "completed"))).distinct()
            ))
            selection_ids = list(session.scalars(
                select(BookRetentionSelection.user_id).where(BookRetentionSelection.status == "pending").distinct()
            ))
            membership_ids = list(session.scalars(
                select(Membership.user_id).where(Membership.level.in_(("vip", "vip_daily", "svip"))).distinct()
            ))
        cleaned = 0
        for user_id in set(user_ids + selection_ids + membership_ids):
            state = self.evaluate_user(int(user_id), now=now, auto_cleanup=True)
            cleaned += int(state.get("auto_cleaned", 0))
        return {"expired_books": cleaned}

    def delete_selected_books(self, user_id: int, task_ids: Iterable[str], now: datetime | None = None) -> Dict[str, Any]:
        """Delete the exact number of user-selected excess books immediately."""
        now = now or utc_now()
        selected_ids = {str(task_id).strip() for task_id in task_ids if str(task_id).strip()}
        if not selected_ids:
            raise ValueError("请先勾选要删除的绘本")
        file_paths: List[str] = []
        with self.db.session_scope() as session:
            selection = session.scalar(
                select(BookRetentionSelection).where(
                    BookRetentionSelection.user_id == user_id,
                    BookRetentionSelection.status == "pending",
                )
            )
            if not selection:
                raise ValueError("当前没有待处理的绘本清理提醒")
            required = max(1, int(selection.required_delete_count))
            if len(selected_ids) != required:
                raise ValueError(f"请恰好勾选 {required} 本要删除的绘本")
            tasks = [
                task for task in self._active_tasks(session, user_id)
                if task.task_id in selected_ids
            ]
            if len(tasks) != required:
                raise ValueError("所选绘本不存在或已不可删除，请刷新后重试")
            file_paths.extend(self._expire_tasks(session, tasks))
            selection.selected_task_ids_json = json.dumps(sorted(selected_ids), ensure_ascii=False)
            selection.status = "completed"
            selection.updated_at = now
            self._resolve_selection_notification(session, user_id)
        removal = remove_managed_paths(file_paths)
        return {
            "deleted_count": len(tasks),
            "removed_files": removal["removed_files"] + removal["removed_directories"],
        }

    @staticmethod
    def _active_tasks(session, user_id: int) -> List[BookTask]:
        return list(session.scalars(
            select(BookTask)
            .where(BookTask.user_id == user_id, BookTask.status.in_(("done", "completed")))
            .order_by(BookTask.finished_at.desc(), BookTask.created_at.desc(), BookTask.id.desc())
        ))

    def _active_task_count(self, user_id: int) -> int:
        with self.db.session_scope() as session:
            return len(self._active_tasks(session, user_id))

    @staticmethod
    def _selection_dict(selection: BookRetentionSelection) -> Dict[str, Any]:
        return {
            "id": selection.id,
            "quota": selection.quota,
            "required_delete_count": selection.required_delete_count,
            "deadline_at": selection.deadline_at.isoformat() if selection.deadline_at else None,
            "source_level": selection.source_level,
        }

    def _expire_tasks(self, session, tasks: Iterable[BookTask]) -> List[str]:
        file_paths: List[str] = []
        for task in tasks:
            if task.output_pdf_path:
                file_paths.append(task.output_pdf_path)
            if task.print_pdf_path:
                file_paths.append(task.print_pdf_path)
            file_paths.extend(task_artifact_paths(task.task_id))
            for asset in session.scalars(select(Asset).where(Asset.task_id == task.task_id)).all():
                file_paths.append(asset.path)
                session.delete(asset)
            task.input_json = "{}"
            task.checkpoint_json = "{}"
            task.output_pdf_path = ""
            task.print_pdf_path = ""
            task.error_message = ""
            task.status = "expired"
            if task.order_id:
                order = session.get(Order, task.order_id)
                if order and order.edition != "physical":
                    order.draft_json = "{}"
                    order.metadata_json = "{}"
        return file_paths

    def _record_membership_reminder(self, user_id: int, now: datetime) -> None:
        membership = self.db.get_membership(user_id)
        raw_level = str(membership.get("raw_level") or "normal")
        expires_at = membership.get("expires_at")
        if raw_level not in {"vip", "vip_daily", "svip"} or not expires_at:
            return
        expiry_date = expires_at.replace(tzinfo=timezone.utc).astimezone(CHINA_TIMEZONE).date()
        today = now.replace(tzinfo=timezone.utc).astimezone(CHINA_TIMEZONE).date()
        offset = (expiry_date - today).days
        with self.db.session_scope() as session:
            prefix = f"membership-expiry:{user_id}:{expires_at.isoformat()}:"
            if offset not in {3, 1, 0}:
                for row in session.scalars(
                    select(UserNotification).where(
                        UserNotification.notification_key.like(f"{prefix}%"),
                        UserNotification.resolved_at.is_(None),
                    )
                ).all():
                    row.resolved_at = now
                return
            labels = {3: "3 天后", 1: "明天", 0: "今天"}
            self._create_notification(
                session,
                user_id,
                f"{prefix}{offset}",
                "membership_expiring",
                f"会员将于{labels[offset]}到期",
                "到期后语音等会员功能将恢复普通用户权益；绘本容量会按原会员额度额外保留 7 天。建议及时续费或下载需要长期留存的 PDF。",
            )

    @staticmethod
    def _create_notification(session, user_id: int, key: str, category: str, title: str, message: str) -> None:
        existing = session.scalar(select(UserNotification).where(UserNotification.notification_key == key))
        if existing:
            if existing.resolved_at is not None:
                existing.title = title
                existing.message = message
                existing.resolved_at = None
            return
        session.add(UserNotification(
            user_id=user_id,
            notification_key=key,
            category=category,
            title=title,
            message=message,
        ))

    @staticmethod
    def _resolve_selection_notification(session, user_id: int) -> None:
        now = utc_now()
        rows = session.scalars(
            select(UserNotification).where(
                UserNotification.user_id == user_id,
                UserNotification.category == "book_retention_selection",
                UserNotification.resolved_at.is_(None),
            )
        ).all()
        for row in rows:
            row.resolved_at = now
