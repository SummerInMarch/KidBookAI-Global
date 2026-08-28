import logging
import threading
import uuid
from typing import Callable, Dict

from config import QUEUE_MODE, REDIS_URL, WORKER_CONCURRENCY


logger = logging.getLogger(__name__)


class GenerationQueue:
    def __init__(self, book_service, status_writer: Callable[[str, Dict], None]):
        self.book_service = book_service
        self.status_writer = status_writer
        self._thread_lock = threading.Lock()
        self._active_threads = {}
        # Thread mode is deliberately bounded as well: otherwise a burst of
        # local Mock requests starts one writer per task and SQLite spends most
        # of its time contending for locks.
        self._thread_slots = threading.BoundedSemaphore(WORKER_CONCURRENCY)
        self._running_task_ids = set()
        self._cancelled_task_ids = set()

    def thread_status(self) -> Dict[str, int | str]:
        """Return safe local queue counts without exposing task/user data."""
        with self._thread_lock:
            active = len(self._active_threads)
            running = len(self._running_task_ids)
        return {
            "status": "ok",
            "mode": "thread",
            "queued_jobs": max(0, active - running),
            "active_jobs": running,
            "worker_concurrency": WORKER_CONCURRENCY,
        }

    def enqueue(self, task_id: str, recovery: bool = False) -> Dict[str, int]:
        # A manual retry explicitly re-enables a task removed for refund.
        with self._thread_lock:
            self._cancelled_task_ids.discard(task_id)
        details = self.book_service.queue_details(task_id)
        queued_payload = {
            "task_id": task_id,
            "status": "retrying" if recovery else "queued",
            "progress": 0,
            "step": (
                "检测到生成中断，正在从已有进度继续"
                if recovery
                else f"已进入队列，前面还有 {details['queue_position']} 本"
            ),
            **details,
        }
        self.status_writer(task_id, queued_payload)

        if QUEUE_MODE == "rq":
            try:
                from redis import Redis
                from rq import Queue

                connection = Redis.from_url(REDIS_URL)
                connection.ping()
                queue = Queue("book-generation", connection=connection, default_timeout=7200)
                job_id = f"book-task-{task_id}"
                existing = queue.fetch_job(job_id)
                if existing:
                    status = existing.get_status(refresh=True)
                    status_value = getattr(status, "value", str(status)).lower()
                    if status_value in {"queued", "started", "deferred", "scheduled"}:
                        if not (recovery and status_value == "started"):
                            return details
                        job_id = f"book-recovery-{task_id}-{uuid.uuid4().hex[:8]}"
                    else:
                        existing.delete()
                queue.enqueue(
                    "core.worker_tasks.process_book_task",
                    task_id,
                    recovery,
                    job_id=job_id,
                    result_ttl=86400,
                    failure_ttl=604800,
                )
            except Exception as exc:
                raise RuntimeError(f"Redis/RQ队列不可用：{exc}") from exc
        else:
            prepared = self.book_service.load_prepared(task_id)
            with self._thread_lock:
                current = self._active_threads.get(task_id)
                if current and current.is_alive():
                    return details
            thread = threading.Thread(
                target=self._run_thread_task,
                args=(prepared, recovery),
                daemon=True,
            )
            with self._thread_lock:
                self._active_threads[task_id] = thread
            thread.start()
        return details

    def cancel(self, task_id: str) -> bool:
        """Remove a queued task and prevent it from starting in thread mode."""
        with self._thread_lock:
            self._cancelled_task_ids.add(task_id)

        if QUEUE_MODE != "rq":
            return True
        try:
            from redis import Redis
            from rq import Queue
            from rq.job import Job
            from rq.registry import DeferredJobRegistry, FailedJobRegistry, ScheduledJobRegistry, StartedJobRegistry

            connection = Redis.from_url(REDIS_URL)
            queue = Queue("book-generation", connection=connection)
            job_ids = set(queue.get_job_ids())
            for registry_type in (StartedJobRegistry, DeferredJobRegistry, ScheduledJobRegistry, FailedJobRegistry):
                job_ids.update(registry_type(name=queue.name, connection=connection).get_job_ids())
            for job_id in job_ids:
                job = Job.fetch(job_id, connection=connection)
                if job.args and str(job.args[0]) == task_id:
                    job.cancel()
                    job.delete()
            return True
        except Exception:
            logger.exception("Failed to remove generation task from RQ: task=%s", task_id)
            return False

    def _run_thread_task(self, prepared, recovery: bool) -> None:
        acquired = False
        try:
            with self._thread_lock:
                if prepared.task_id in self._cancelled_task_ids:
                    return
            self._thread_slots.acquire()
            acquired = True
            with self._thread_lock:
                if prepared.task_id in self._cancelled_task_ids:
                    return
                self._running_task_ids.add(prepared.task_id)
            self.book_service.run_generation(
                prepared,
                self.status_writer,
                retry_failed=recovery,
            )
        finally:
            with self._thread_lock:
                self._running_task_ids.discard(prepared.task_id)
                self._active_threads.pop(prepared.task_id, None)
            if acquired:
                self._thread_slots.release()
