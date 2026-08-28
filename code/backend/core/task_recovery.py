import logging
import os
import threading
import time
from datetime import datetime, timezone

from config import (
    DATA_DIR,
    ENABLE_TASK_RECOVERY,
    TASK_RECOVERY_INTERVAL_SECONDS,
    TASK_RECOVERY_STALE_SECONDS,
)
from .task_execution import task_lease_is_active


logger = logging.getLogger(__name__)


class TaskRecoveryMonitor:
    def __init__(
        self,
        db,
        generation_queue,
        interval_seconds: int = TASK_RECOVERY_INTERVAL_SECONDS,
        stale_seconds: int = TASK_RECOVERY_STALE_SECONDS,
        enabled: bool = ENABLE_TASK_RECOVERY,
    ):
        self.db = db
        self.generation_queue = generation_queue
        self.interval_seconds = interval_seconds
        self.stale_seconds = stale_seconds
        self.enabled = enabled
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        if not self.enabled or (self._thread and self._thread.is_alive()):
            return self._thread
        self._thread = threading.Thread(
            target=self._run,
            name="book-task-recovery",
            daemon=True,
        )
        self._thread.start()
        return self._thread

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                recovered = self.scan_once()
                if recovered:
                    logger.warning("已恢复 %s 个中断的绘本生成任务", recovered)
            except Exception:
                logger.exception("绘本任务恢复巡检失败")
            self._stop.wait(self.interval_seconds)

    def scan_once(self) -> int:
        now = time.time()
        recovered = 0
        recovered += self._recover_paid_orders_without_tasks()
        for task in self.db.list_incomplete_book_tasks():
            task_id = task["task_id"]
            if task_lease_is_active(task_id, self.stale_seconds):
                continue
            if now - self._last_activity(task) < self.stale_seconds:
                continue
            try:
                self.generation_queue.enqueue(task_id, recovery=True)
                recovered += 1
                logger.warning("重新加入中断任务 task=%s status=%s", task_id, task.get("status"))
            except Exception:
                logger.exception("中断任务重新入队失败 task=%s", task_id)
        return recovered

    def _recover_paid_orders_without_tasks(self) -> int:
        """补齐支付确认后、建任务前进程中断留下的断裂订单。"""
        if not hasattr(self.db, "list_paid_book_orders_without_tasks"):
            return 0
        recovered = 0
        for order in self.db.list_paid_book_orders_without_tasks():
            try:
                metadata = order.get("metadata") or {}
                prepared = self.generation_queue.book_service.prepare_paid_generation(
                    user_source=str(metadata.get("source") or "web"),
                    external_user_id=str(order.get("user_id") or ""),
                    order_id=order["id"],
                    book_request=order.get("draft") or {},
                    user_id=order.get("user_id"),
                )
                self.generation_queue.enqueue(prepared.task_id, recovery=True)
                recovered += 1
                logger.warning("已补偿已支付无任务订单 order=%s task=%s", order.get("order_no"), prepared.task_id)
            except Exception:
                logger.exception("已支付无任务订单补偿失败 order=%s", order.get("order_no"))
        return recovered

    @staticmethod
    def _last_activity(task) -> float:
        timestamps = []
        updated_at = task.get("updated_at")
        if isinstance(updated_at, datetime):
            if updated_at.tzinfo is None:
                updated_at = updated_at.replace(tzinfo=timezone.utc)
            timestamps.append(updated_at.timestamp())
        status_path = os.path.join(DATA_DIR, "output", "tasks", f"{task['task_id']}.json")
        try:
            timestamps.append(os.path.getmtime(status_path))
        except OSError:
            pass
        return max(timestamps) if timestamps else 0.0
