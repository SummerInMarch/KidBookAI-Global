import multiprocessing
import uuid

from redis import Redis
from rq import Queue, Worker

from config import REDIS_URL, WORKER_CONCURRENCY
from book import BookGenerationService
from core import (
    AppDatabase,
    AdminNotificationService,
    GenerationQueue,
    HealthChecker,
    OperationsMonitor,
    PrivacyRetentionMonitor,
    PrivacyRetentionService,
    TaskRecoveryMonitor,
)
from core.worker_tasks import write_task_status
from explain import VoiceClonePurchaseMonitor, VoiceCloneQueue
from explain.clone_service import VoiceCloneService


def run_worker(index: int, worker_run_id: str) -> None:
    connection = Redis.from_url(REDIS_URL)
    worker = Worker(
        [Queue("book-generation", connection=connection)],
        connection=connection,
        # 每次容器启动使用新的名称，避免 Redis 内尚未过期的旧注册让 RQ
        # 拒绝启动，并导致只有部分并发进程实际工作。
        name=f"kidbook-worker-{worker_run_id}-{index}",
    )
    worker.work(with_scheduler=True)


if __name__ == "__main__":
    processes = []
    worker_run_id = uuid.uuid4().hex[:8]
    for worker_index in range(WORKER_CONCURRENCY):
        process = multiprocessing.Process(target=run_worker, args=(worker_index + 1, worker_run_id))
        process.start()
        processes.append(process)
    recovery_db = AppDatabase()
    recovery_db.init_db()
    recovery_queue = GenerationQueue(BookGenerationService(recovery_db), write_task_status)
    recovery_monitor = TaskRecoveryMonitor(recovery_db, recovery_queue)
    operations_monitor = OperationsMonitor(
        recovery_db,
        HealthChecker(recovery_db),
        alert_callback=AdminNotificationService(recovery_db).operational_health_changed,
    )
    privacy_monitor = PrivacyRetentionMonitor(PrivacyRetentionService(recovery_db))
    voice_clone_monitor = VoiceClonePurchaseMonitor(
        recovery_db,
        VoiceCloneQueue(recovery_db, VoiceCloneService()),
        AdminNotificationService(recovery_db),
    )
    recovery_monitor.start()
    operations_monitor.start()
    privacy_monitor.start()
    voice_clone_monitor.start()
    try:
        for process in processes:
            process.join()
    finally:
        recovery_monitor.stop()
        operations_monitor.stop()
        privacy_monitor.stop()
        voice_clone_monitor.stop()
