import json
import os
import shutil
import threading
import time
import uuid
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from config import (
    AVERAGE_BOOK_SECONDS,
    BASE_DIR,
    DATA_DIR,
    DOWNLOAD_TOKEN_TTL_SECONDS,
    ENABLE_TEST_GENERATION,
    PUBLIC_BASE_URL,
    SECRET_KEY,
    STATUS_REMINDER_SECONDS,
)
from itsdangerous import URLSafeTimedSerializer

from core import AppDatabase, AdminNotificationService, FulfillmentNotificationService
from core.time_utils import utc_now
from core.task_execution import TaskExecutionLease
from feedback import WeComCustomerService
from payment import get_book_price
from .education import normalize_education_config, sanitize_child_profile


StatusWriter = Callable[[str, Dict[str, Any]], None]
logger = logging.getLogger(__name__)


@dataclass
class PreparedGeneration:
    task_id: str
    user_id: int
    child_id: Optional[int]
    order_id: Optional[int]
    child_name: str
    child_age: str
    book_params: Dict[str, Any]
    source: str = ""
    external_user_id: str = ""


class BookGenerationService:
    """内测网页、微信客服和后续小程序共用的绘本业务层。"""

    def __init__(self, db: Optional[AppDatabase] = None):
        self.db = db or AppDatabase()
        self.alerts = AdminNotificationService(self.db)
        self.fulfillment_notifications = FulfillmentNotificationService(self.db)
        self.wecom = WeComCustomerService()
        self.narration_service = None
        self._pdf_locks_guard = threading.Lock()
        self._pdf_locks: Dict[str, threading.Lock] = {}

    def set_narration_service(self, narration_service) -> None:
        """Attach optional TTS pre-generation after dependent services are initialized."""
        self.narration_service = narration_service

    def prepare_internal_chat_generation(
        self,
        session_id: str,
        chat_context: Dict[str, Any],
        page_count: int = 12,
        api_choice: str = "ark",
    ) -> PreparedGeneration:
        if not ENABLE_TEST_GENERATION:
            raise PermissionError("内测生成功能已关闭")
        if not chat_context.get("can_generate", False):
            raise PermissionError("聊天会话尚未确认生成")

        price = get_book_price(page_count)
        child_name = chat_context.get("child_name", "") or "宝贝"
        child_age = chat_context.get("child_age", "")
        chat_history = chat_context.get("chat_history", [])
        photo_paths = chat_context.get("photo_paths", [])[:2]

        user_id = self.db.ensure_user("internal_web", session_id, display_name="internal tester")
        child_id = self.db.create_child(
            user_id,
            name=child_name,
            age=child_age,
            profile={"source_session_id": session_id},
        )
        order_id = self.db.create_order(
            user_id,
            status="paid",
            amount_cents=0,
            provider="internal_test",
            page_count=price.page_count,
            draft=chat_context.get("collected_info", {}),
            metadata={"reason": "internal web test bypass"},
        )
        task_id = self._new_task_id()
        final_photo_paths = self._copy_photos_to_task_dir(photo_paths, task_id)
        book_params = {
            "chat_history": chat_history,
            "child_name": child_name,
            "child_age": child_age,
            "photo_paths": final_photo_paths,
            "photo_path": final_photo_paths[0] if final_photo_paths else None,
            "page_count": price.page_count,
            "api_choice": api_choice,
            "grid_layout": "1x1",
        }
        self.db.add_chat_messages(user_id, "internal_web", session_id, chat_history)
        self.db.create_book_task(
            task_id=task_id,
            user_id=user_id,
            child_id=child_id,
            order_id=order_id,
            source="internal_web",
            page_count=price.page_count,
            api_choice=api_choice,
            input_data={**book_params, "_external_user_id": session_id},
            status="queued",
        )
        return PreparedGeneration(
            task_id,
            user_id,
            child_id,
            order_id,
            child_name,
            child_age,
            book_params,
            "internal_web",
            session_id,
        )

    def create_pending_order(
        self,
        user_source: str,
        external_user_id: str,
        page_count: int,
        edition: str = "electronic",
        binding_type: str = "",
        draft: Optional[Dict[str, Any]] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> int:
        price = get_book_price(page_count, edition=edition, binding_type=binding_type)
        order_metadata = {**(metadata or {}), "source": user_source, "external_user_id": external_user_id}
        if binding_type:
            order_metadata["binding_type"] = binding_type
        user_id = self.db.ensure_user(
            user_source,
            external_user_id,
            display_name=(metadata or {}).get("display_name", ""),
        )
        return self.db.create_order(
            user_id,
            status="pending_payment",
            amount_cents=price.amount_cents,
            provider="wechat_pay",
            page_count=price.page_count,
            edition=edition,
            draft=draft,
            metadata=order_metadata,
        )

    def mark_order_paid(self, order_id: int, provider_trade_no: str = "") -> None:
        self.db.mark_order_paid(order_id, provider_trade_no=provider_trade_no)

    def prepare_paid_generation(
        self,
        user_source: str,
        external_user_id: str,
        order_id: int,
        book_request: Dict[str, Any],
        user_id: Optional[int] = None,
    ) -> PreparedGeneration:
        order = self.db.get_order(order_id)
        if not order or order.get("status") not in {"paid", "submitted", "needs_manual_review"}:
            raise PermissionError("订单支付成功后才能开始生成")

        if user_id is None:
            user_id = self.db.ensure_user(
                user_source,
                external_user_id,
                display_name=book_request.get("display_name", ""),
            )
        if int(order["user_id"]) != user_id:
            raise PermissionError("订单不属于当前用户")

        existing = self.db.get_book_task_by_order(order_id)
        if existing:
            return self._prepared_from_task(existing, external_user_id)

        locked_page_count = int(order["page_count"])
        edition = order.get("edition", "electronic")
        binding_type = str((order.get("metadata") or {}).get("binding_type", "") or "")
        price = get_book_price(locked_page_count, edition=edition, binding_type=binding_type)
        expected_amount_cents = price.amount_cents
        shipping_quote = (order.get("metadata") or {}).get("shipping_quote")
        if edition == "physical" and shipping_quote:
            try:
                product_amount_cents = int(shipping_quote["product_amount_cents"])
                original_shipping_cents = int(shipping_quote["original_shipping_cents"])
                shipping_discount_cents = int(shipping_quote["shipping_discount_cents"])
                shipping_amount_cents = int(shipping_quote["shipping_amount_cents"])
                quoted_total_cents = int(shipping_quote["total_amount_cents"])
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError("订单运费账单不完整") from exc
            if (
                product_amount_cents != price.amount_cents
                or min(original_shipping_cents, shipping_discount_cents, shipping_amount_cents) < 0
                or original_shipping_cents - shipping_discount_cents != shipping_amount_cents
                or product_amount_cents + shipping_amount_cents != quoted_total_cents
            ):
                raise ValueError("订单运费账单金额不一致")
            expected_amount_cents = quoted_total_cents
        locked_amount_cents = int(order["amount_cents"])
        # 兼容已受影响的历史免单：旧逻辑将锁定总价改写为 0，原值保存在审计元数据。
        if order.get("provider") == "free_grant" and locked_amount_cents == 0:
            try:
                locked_amount_cents = int((order.get("metadata") or {}).get("original_amount_cents", 0))
            except (TypeError, ValueError):
                locked_amount_cents = 0
        if expected_amount_cents != locked_amount_cents and order.get("provider") != "internal_test":
            raise ValueError("订单金额与锁定页数不一致")

        merged = {**(order.get("draft") or {}), **book_request}
        book_type = str(merged.get("book_type", "story") or "story").strip().lower()
        if book_type not in {"story", "education"}:
            raise ValueError("Invalid storybook type.")
        education = normalize_education_config(merged.get("education")) if book_type == "education" else None
        child_name = str(merged.get("child_name", "") or ("Little Explorer" if book_type == "education" else "宝贝"))
        child_age = str(merged.get("child_age", ""))
        if book_type == "education" and not child_age:
            child_age = education["age_band"]
        # Legacy gender values remain readable; new Global Web books use optional pronouns.
        child_gender = str(merged.get("child_gender") or merged.get("gender") or "").strip()
        character_pronouns = str(merged.get("character_pronouns") or "").strip()
        auto_generate_title = str(merged.get("title_source") or "").lower() == "deepseek"
        book_title = str(merged.get("book_title") or "").strip()
        if not book_title and not auto_generate_title:
            book_title = f"{child_name}'s Storybook"
        if len(book_title) > 60:
            raise ValueError("绘本名称不能超过60个字")
        requested_child_id = merged.get("child_id")
        child_id = None
        if requested_child_id not in (None, ""):
            try:
                child_id = int(requested_child_id)
            except (TypeError, ValueError):
                raise ValueError("孩子档案无效")
            if not self.db.get_child_for_user(child_id, user_id):
                raise PermissionError("孩子档案不属于当前用户")
        if child_id is None and book_type == "story":
            child_id = self.db.upsert_child(
                user_id,
                name=child_name,
                age=child_age,
                gender=child_gender,
                profile=self.db._child_history_profile(merged),
            )
        if book_type == "education":
            # Re-read selected profile data server-side and keep only the education whitelist.
            safe_profile = sanitize_child_profile(
                self.db.get_child_for_user(child_id, user_id) if child_id else None
            )
            if child_id:
                merged.update(
                    {
                        "child_name": safe_profile["name"],
                        "child_age": safe_profile["age"],
                        "child_gender": safe_profile["gender"],
                        "character_pronouns": safe_profile["character_pronouns"],
                        "child_personality": safe_profile["personality"],
                        "child_hobbies": safe_profile["hobbies"],
                        "favorite_animal": safe_profile["favorite_animal"],
                        "recent_experience": safe_profile["recent_experience"],
                        "mood": safe_profile["mood"],
                        "story_theme": safe_profile["story_theme"],
                        "cultural_setting": safe_profile["cultural_setting"],
                        "topics_to_avoid": safe_profile["topics_to_avoid"],
                    }
                )
            else:
                for field in (
                    "child_name", "child_age", "child_gender", "character_pronouns",
                    "child_personality", "child_hobbies", "favorite_animal",
                    "recent_experience", "mood", "story_theme", "cultural_setting",
                    "topics_to_avoid", "other_info",
                ):
                    merged[field] = ""
            child_name = safe_profile["name"] if child_id else "Little Explorer"
            child_age = safe_profile["age"] if child_id else education["age_band"]
            child_gender = safe_profile["gender"] if child_id else ""
            character_pronouns = safe_profile["character_pronouns"] if child_id else "name"

        task_id = self._new_task_id()
        prepared_ref_image_paths = self._child_cartoon_avatar_paths(child_id, user_id)
        # 已保存的孩子卡通形象是跨端唯一角色参考图；它不能再次被卡通化。
        # 只有档案中尚无卡通形象时，才使用本次上传的原照片作为一次性参考。
        source_photo_paths = [] if prepared_ref_image_paths else list(merged.get("photo_paths") or [])[:2]
        final_photo_paths = self._copy_photos_to_task_dir(
            source_photo_paths,
            task_id,
        )
        book_params = {
            "book_type": book_type,
            "book_title": book_title,
            "auto_generate_title": auto_generate_title,
            "child_name": child_name,
            "child_age": child_age,
            "gender": child_gender,
            "character_pronouns": character_pronouns,
            "other_info": merged.get("other_info", ""),
            "personality": merged.get("child_personality") or merged.get("personality", ""),
            "interests": merged.get("child_hobbies") or merged.get("interests", ""),
            "favorite_animal": merged.get("favorite_animal", ""),
            "values": merged.get("story_theme") or merged.get("values", ""),
            "scene": merged.get("scene", ""),
            "family_members": merged.get("family_members", ""),
            "special_wish": merged.get("supplementary_requirements") or merged.get("special_wish", ""),
            "cultural_setting": merged.get("cultural_setting", ""),
            "topics_to_avoid": merged.get("topics_to_avoid", ""),
            "recent_event": merged.get("recent_experience") or merged.get("recent_event", ""),
            "mood": merged.get("mood", ""),
            "upcoming": merged.get("upcoming", ""),
            "chat_history": merged.get("chat_history", []),
            "photo_paths": final_photo_paths,
            "photo_path": final_photo_paths[0] if final_photo_paths else None,
            "prepared_ref_image_paths": prepared_ref_image_paths,
            "page_count": locked_page_count,
            "api_choice": merged.get("api_choice", "ark"),
            "grid_layout": "1x1",
            "print_ready": edition == "physical",
            "content_language": str((education or {}).get("language") or merged.get("book_language") or "en-us").lower(),
        }
        if education:
            education["uses_child_profile"] = child_id is not None
            book_params["education"] = education
        persisted_task_id = self.db.create_book_task(
            task_id=task_id,
            user_id=user_id,
            child_id=child_id,
            order_id=order_id,
            source=user_source,
            page_count=locked_page_count,
            api_choice=book_params["api_choice"],
            input_data={**book_params, "_external_user_id": external_user_id},
            status="queued",
        )
        # 并发下单窗口内可能已存在同订单任务：复用已入库的任务，避免使用未入库的 task_id。
        if persisted_task_id and persisted_task_id != task_id:
            existing = self.db.get_book_task(persisted_task_id)
            if existing:
                return self._prepared_from_task(existing, external_user_id)
        self.db.update_order(order_id, status="submitted", submitted_at=utc_now(), draft=merged)
        return PreparedGeneration(
            task_id,
            user_id,
            child_id,
            order_id,
            child_name,
            child_age,
            book_params,
            user_source,
            external_user_id,
        )

    def load_prepared(self, task_id: str) -> PreparedGeneration:
        task = self.db.get_book_task(task_id)
        if not task:
            raise KeyError("生成任务不存在")
        return self._prepared_from_task(task, (task.get("input") or {}).get("_external_user_id", ""))

    def start_generation_thread(
        self,
        prepared: PreparedGeneration,
        status_writer: StatusWriter,
        retry_failed: bool = False,
    ):
        thread = threading.Thread(
            target=self.run_generation,
            args=(prepared, status_writer),
            kwargs={"retry_failed": retry_failed},
            daemon=True,
        )
        thread.start()
        return thread

    def run_generation(
        self,
        prepared: PreparedGeneration,
        status_writer: StatusWriter,
        retry_failed: bool = False,
    ) -> Optional[str]:
        lease = TaskExecutionLease(prepared.task_id)
        if not lease.acquire():
            logger.info("任务已有生成进程，跳过重复执行 task=%s", prepared.task_id)
            return None
        try:
            return self._run_generation_with_lease(prepared, status_writer, retry_failed)
        finally:
            lease.release()

    def _run_generation_with_lease(
        self,
        prepared: PreparedGeneration,
        status_writer: StatusWriter,
        retry_failed: bool = False,
    ) -> Optional[str]:
        task_id = prepared.task_id
        child_name = prepared.child_name or "宝贝"
        task = self.db.get_book_task(task_id) or {}
        if self._generation_cancelled(prepared):
            self._write_cancelled_status(task_id, child_name, status_writer)
            return None
        if task.get("status") == "done":
            order = self.db.get_order(prepared.order_id) if prepared.order_id else None
            if not order or order.get("edition") != "physical":
                return str(task.get("output_pdf_path") or "")
            if task.get("print_pdf_path") and os.path.isfile(task["print_pdf_path"]):
                return str(task.get("output_pdf_path") or "")

        if retry_failed:
            self.db.update_book_task(task_id, status="retrying", error_message="", attempt_count=0)
            task["attempt_count"] = 0
        max_attempts = max(1, int(task.get("max_attempts", 3)))
        first_attempt = int(task.get("attempt_count", 0)) + 1
        if prepared.source == "wecom" and prepared.external_user_id:
            self._start_status_reminder(prepared)

        for attempt in range(first_attempt, max_attempts + 1):
            if self._generation_cancelled(prepared):
                self._write_cancelled_status(task_id, child_name, status_writer)
                return None
            self.db.update_book_task(
                task_id,
                status="running" if attempt == 1 else "retrying",
                progress=0,
                step="starting",
                attempt_count=attempt,
                started_at=utc_now(),
            )
            if prepared.order_id:
                if self._generation_cancelled(prepared):
                    self._write_cancelled_status(task_id, child_name, status_writer)
                    return None
                self.db.update_order(prepared.order_id, status="generating")
            status_writer(
                task_id,
                self._status_payload(
                    task_id,
                    "running",
                    0,
                    "正在启动..." if attempt == 1 else f"正在复用已有结果自动恢复（第{attempt - 1}次）...",
                    child_name,
                ),
            )
            try:
                from .generate_book import generate_book

                order = self.db.get_order(prepared.order_id) if prepared.order_id else None
                # 所有已完成绘本均在生成阶段固化电子 PDF，避免下载时临时合成失败。
                generate_pdf = True
                pdf_path = generate_book(
                    task_id=task_id,
                    **prepared.book_params,
                    user_id=str(prepared.user_id),
                    generate_pdf=generate_pdf,
                )
                if self._generation_cancelled(prepared):
                    self._write_cancelled_status(task_id, child_name, status_writer)
                    return None
                if pdf_path is not None:
                    self._persist_generated_book_title(task_id)
                    print_pdf_path = self._read_print_pdf_path(task_id)
                    if order and order.get("edition") == "physical" and not print_pdf_path:
                        raise RuntimeError("physical order is missing its print-ready PDF")
                    if pdf_path and not os.path.isfile(pdf_path):
                        raise RuntimeError("PDF 文件不存在")
                    from .reader_service import BookReaderService
                    reader = BookReaderService(self.db)
                    reader.register_generated_page_images(self.db.get_book_task(task_id) or task)
                    filename = os.path.basename(pdf_path) if pdf_path else ""
                    self.db.update_book_task(
                        task_id,
                        status="done",
                        progress=100,
                        step="done",
                        output_pdf_path=pdf_path,
                        print_pdf_path=print_pdf_path,
                        error_message="",
                        finished_at=utc_now(),
                    )
                    if prepared.order_id:
                        self.db.update_order(prepared.order_id, status="completed")
                        if print_pdf_path:
                            self.db.assign_print_shop_after_print_pdf_ready(prepared.order_id)
                    if pdf_path:
                        self.db.add_asset(task_id, "pdf", pdf_path, metadata={"source": "generation"}, retained=True)
                    if print_pdf_path:
                        self.db.add_asset(task_id, "print_pdf", print_pdf_path, retained=True)
                    if self.narration_service:
                        self.narration_service.start_default_generation(task_id, prepared.user_id)
                    download_url = self.create_download_url(task_id)
                    if prepared.order_id and print_pdf_path:
                        self.fulfillment_notifications.physical_order_ready(
                            prepared.order_id,
                            task_id,
                            self.create_print_download_url(task_id),
                        )
                    status_writer(
                        task_id,
                        {
                            **self._status_payload(task_id, "done", 100, "✅ 生成完成", child_name),
                            "filename": filename,
                            "download_url": download_url,
                            "message": "绘本已生成，可以开始阅读啦；需要 PDF 时可随时下载。",
                        },
                    )
                    if pdf_path:
                        self._notify_customer(prepared, pdf_path, download_url)
                    return pdf_path
                error = "生成流程未返回绘本原图"
            except Exception as exc:
                logger.exception("绘本生成任务失败: task_id=%s attempt=%s", task_id, attempt)
                error = str(exc)

            if self._generation_cancelled(prepared):
                self._write_cancelled_status(task_id, child_name, status_writer)
                return None
            self.db.update_book_task(
                task_id,
                status="retrying" if attempt < max_attempts else "needs_manual_review",
                progress=0,
                step="retrying" if attempt < max_attempts else "needs_manual_review",
                error_message=error,
            )
            if attempt < max_attempts:
                status_writer(
                    task_id,
                    self._status_payload(
                        task_id,
                        "retrying",
                        0,
                        "生成遇到问题，正在复用已完成内容继续处理...",
                        child_name,
                        error,
                    ),
                )
                continue

            if prepared.order_id:
                self.db.update_order(prepared.order_id, status="needs_manual_review")
            self.alerts.generation_failed(
                task_id,
                prepared.order_id,
                prepared.user_id,
                error,
                {"attempt_count": attempt, "child_name": child_name, "source": prepared.source},
            )
            status_writer(
                task_id,
                self._status_payload(
                    task_id,
                    "needs_manual_review",
                    0,
                    "生成未完成，已通知工作人员处理",
                    child_name,
                    "我们已记录问题，后续会重试或退款处理。",
                ),
            )
            return None
        return None

    def _generation_cancelled(self, prepared: PreparedGeneration) -> bool:
        task = self.db.get_book_task(prepared.task_id)
        if task and task.get("status") == "cancelled":
            return True
        if not prepared.order_id:
            return False
        order = self.db.get_order(prepared.order_id)
        return bool(order and order.get("status") == "pending_refund")

    def _write_cancelled_status(self, task_id: str, child_name: str, status_writer: StatusWriter) -> None:
        # pending_refund remains the authoritative terminal order state.
        task = self.db.get_book_task(task_id)
        if task and task.get("status") != "cancelled":
            self.db.update_book_task(
                task_id,
                status="cancelled",
                progress=0,
                step="pending_refund",
                error_message="Order marked pending refund",
            )
        status_writer(
            task_id,
            self._status_payload(task_id, "cancelled", 0, "Order pending refund; generation cancelled", child_name),
        )

    def queue_details(self, task_id: str) -> Dict[str, int]:
        ahead = self.db.count_tasks_ahead(task_id)
        estimate = ahead * AVERAGE_BOOK_SECONDS
        self.db.update_book_task(task_id, queue_position=ahead, estimated_wait_seconds=estimate)
        return {"queue_position": ahead, "estimated_wait_seconds": estimate}

    def create_download_url(self, task_id: str) -> str:
        serializer = URLSafeTimedSerializer(SECRET_KEY, salt="book-download")
        token = serializer.dumps({"task_id": task_id, "file_type": "electronic"})
        return f"{PUBLIC_BASE_URL}/d/{task_id}?token={token}"

    def create_print_download_url(self, task_id: str) -> str:
        serializer = URLSafeTimedSerializer(SECRET_KEY, salt="book-download")
        token = serializer.dumps({"task_id": task_id, "file_type": "print"})
        return f"{PUBLIC_BASE_URL}/print/d/{task_id}?token={token}"

    def validate_download_token(self, task_id: str, token: str, file_type: str = "electronic") -> bool:
        serializer = URLSafeTimedSerializer(SECRET_KEY, salt="book-download")
        try:
            payload = serializer.loads(token, max_age=DOWNLOAD_TOKEN_TTL_SECONDS)
            return payload.get("task_id") == task_id and payload.get("file_type", "electronic") == file_type
        except Exception:
            return False

    def ensure_download_pdf(self, task_id: str) -> str:
        """Create one electronic PDF from retained images only when it is requested."""
        task = self.db.get_book_task(task_id)
        if not task or task.get("status") != "done":
            raise RuntimeError("绘本尚未生成完成")
        existing = str(task.get("output_pdf_path") or "")
        if existing and os.path.isfile(existing):
            return existing

        with self._pdf_locks_guard:
            lock = self._pdf_locks.setdefault(task_id, threading.Lock())
        with lock:
            task = self.db.get_book_task(task_id)
            if not task or task.get("status") != "done":
                raise RuntimeError("绘本尚未生成完成")
            existing = str(task.get("output_pdf_path") or "")
            if existing and os.path.isfile(existing):
                return existing

            input_data = task.get("input") or {}
            if not isinstance(input_data, dict):
                input_data = {}
            child_name = str(input_data.get("child_name") or "宝贝").strip()
            title = str(input_data.get("book_title") or f"{child_name}的绘本").strip()
            grid_layout = str(input_data.get("grid_layout") or "1x1")
            from .generate_book import generate_pdf_from_checkpoint

            pdf_path = generate_pdf_from_checkpoint(task_id, title, grid_layout)
            self.db.update_book_task(task_id, output_pdf_path=pdf_path)
            self.db.add_asset(
                task_id,
                "pdf",
                pdf_path,
                metadata={"source": "on_demand"},
                retained=True,
            )
            return pdf_path

    def _read_print_pdf_path(self, task_id: str) -> str:
        checkpoint_path = os.path.join(DATA_DIR, task_id, "sessions", "checkpoint.json")
        try:
            import json
            with open(checkpoint_path, "r", encoding="utf-8") as source:
                path = str(json.load(source).get("print_pdf_path") or "")
            return path if os.path.isfile(path) else ""
        except (OSError, ValueError, TypeError):
            return ""

    def _persist_generated_book_title(self, task_id: str) -> None:
        """将生成阶段确定的书名写回任务输入，供封面和阅读器统一读取。"""
        checkpoint_path = os.path.join(DATA_DIR, task_id, "sessions", "checkpoint.json")
        try:
            with open(checkpoint_path, "r", encoding="utf-8") as source:
                title = str(json.load(source).get("book_title") or "").strip()[:60]
        except (OSError, ValueError, TypeError):
            return
        if not title:
            return
        task = self.db.get_book_task(task_id) or {}
        input_data = task.get("input") or {}
        if not isinstance(input_data, dict) or input_data.get("book_title") == title:
            return
        updated_input = {**input_data, "book_title": title}
        self.db.update_book_task(task_id, input_data=updated_input)

    def _notify_customer(self, prepared: PreparedGeneration, pdf_path: str, download_url: str) -> None:
        if prepared.source != "wecom" or not prepared.external_user_id:
            return
        self.wecom.send_file(
            prepared.external_user_id,
            pdf_path,
            fallback_url=download_url,
        )

    def _start_status_reminder(self, prepared: PreparedGeneration) -> None:
        def remind_once():
            time.sleep(STATUS_REMINDER_SECONDS)
            task = self.db.get_book_task(prepared.task_id)
            if not task or task.get("status") in {"done", "needs_manual_review", "failed"}:
                return
            status_path = os.path.join(DATA_DIR, "output", "tasks", f"{prepared.task_id}.json")
            step = task.get("step") or "正在生成"
            try:
                if os.path.isfile(status_path):
                    import json

                    with open(status_path, "r", encoding="utf-8") as source:
                        step = json.load(source).get("step") or step
            except (OSError, ValueError):
                pass
            self.wecom.send_text(
                prepared.external_user_id,
                f"我们还在认真制作绘本，目前进度：{step}。请不用着急，完成后会直接把PDF发给您。",
            )

        threading.Thread(target=remind_once, daemon=True).start()

    def _prepared_from_task(self, task: Dict[str, Any], external_user_id: str) -> PreparedGeneration:
        book_params = dict(task.get("input") or {})
        book_params.pop("_external_user_id", None)
        if task.get("order_id"):
            order = self.db.get_order(task["order_id"])
            if order and order.get("edition") == "physical":
                book_params["print_ready"] = True
        return PreparedGeneration(
            task_id=task["task_id"],
            user_id=int(task["user_id"]),
            child_id=task.get("child_id"),
            order_id=task.get("order_id"),
            child_name=str(book_params.get("child_name", "") or "宝贝"),
            child_age=str(book_params.get("child_age", "")),
            book_params=book_params,
            source=str(task.get("source", "")),
            external_user_id=external_user_id,
        )

    # 只接受这些目录下的照片：全部合法上传都落在 DATA_DIR 内。
    # 拒绝任意服务器路径（防止读取服务器任意文件 / 越权读取他人上传路径外的文件）。
    _ALLOWED_PHOTO_ROOTS = None
    _ALLOWED_PHOTO_EXTS = {"png", "jpg", "jpeg", "bmp", "webp"}

    def _photo_roots(self) -> List[str]:
        if self._ALLOWED_PHOTO_ROOTS is None:
            self._ALLOWED_PHOTO_ROOTS = [os.path.abspath(DATA_DIR)]
        return self._ALLOWED_PHOTO_ROOTS

    def _child_cartoon_avatar_paths(self, child_id: Optional[int], user_id: int) -> List[str]:
        """读取已审核、已卡通化的档案头像，作为无需再次转换的角色参考。"""
        if not child_id:
            return []
        child = self.db.get_child_for_user(int(child_id), int(user_id))
        if not child:
            return []
        try:
            profile = json.loads(child.get("profile_json") or "{}")
        except (TypeError, ValueError):
            return []
        avatar = str(profile.get("cartoon_avatar_path", "")) if isinstance(profile, dict) else ""
        if not avatar or not os.path.isfile(avatar) or not self._is_allowed_photo_source(avatar):
            return []
        extension = avatar.rsplit(".", 1)[1].lower() if "." in avatar else ""
        if extension not in self._ALLOWED_PHOTO_EXTS:
            return []
        return [avatar]

    def _is_allowed_photo_source(self, absolute_source: str) -> bool:
        target = os.path.abspath(absolute_source)
        for root in self._photo_roots():
            try:
                if os.path.commonpath([root, target]) == root:
                    return True
            except ValueError:
                # 不同盘符（Windows）会抛 ValueError，视为不在允许目录内。
                continue
        return False

    def _copy_photos_to_task_dir(self, photo_paths: List[str], task_id: str) -> List[str]:
        upload_dir = os.path.join(DATA_DIR, "generated_inputs", task_id, "uploads")
        os.makedirs(upload_dir, exist_ok=True)
        final_paths = []
        for source_path in photo_paths[:2]:
            if not source_path or not isinstance(source_path, str):
                continue
            absolute_source = source_path if os.path.isabs(source_path) else os.path.join(BASE_DIR, source_path)
            if not os.path.isfile(absolute_source):
                continue
            # 白名单校验：只允许 DATA_DIR 下、且扩展名合法的图片。
            if not self._is_allowed_photo_source(absolute_source):
                logger.warning("拒绝非法照片路径（不在允许目录内）: %s", source_path)
                continue
            ext = absolute_source.rsplit(".", 1)[1].lower() if "." in absolute_source else ""
            if ext not in self._ALLOWED_PHOTO_EXTS:
                logger.warning("拒绝非法照片类型: %s", source_path)
                continue
            target_path = os.path.join(upload_dir, f"{len(final_paths)}.{ext}")
            if os.path.abspath(absolute_source) != os.path.abspath(target_path):
                shutil.copy2(absolute_source, target_path)
            rel_path = os.path.relpath(target_path, BASE_DIR).replace("\\", "/")
            final_paths.append(rel_path)
            self.db.add_asset(task_id, "child_photo", target_path, retained=True)
        return final_paths

    @staticmethod
    def _new_task_id() -> str:
        return f"book_{int(time.time())}_{uuid.uuid4().hex[:8]}"

    @staticmethod
    def _status_payload(
        task_id: str,
        status: str,
        progress: int,
        step: str,
        child_name: str,
        message: str = "",
    ) -> Dict[str, Any]:
        payload = {
            "task_id": task_id,
            "status": status,
            "progress": progress,
            "step": step,
            "child_name": child_name,
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        if message:
            payload["message"] = message
        return payload
