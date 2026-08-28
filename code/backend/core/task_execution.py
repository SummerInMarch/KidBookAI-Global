import json
import logging
import os
import re
import threading
import time
import uuid
from typing import Optional

from config import DATA_DIR, TASK_LEASE_HEARTBEAT_SECONDS, TASK_RECOVERY_STALE_SECONDS


logger = logging.getLogger(__name__)
SAFE_TASK_ID = re.compile(r"^[A-Za-z0-9_-]{1,96}$")


def _lease_path(task_id: str) -> str:
    if not SAFE_TASK_ID.fullmatch(task_id or ""):
        raise ValueError("invalid task id")
    directory = os.path.join(DATA_DIR, "output", "task_leases")
    os.makedirs(directory, exist_ok=True)
    return os.path.join(directory, f"{task_id}.lock")


def task_lease_is_active(task_id: str, stale_seconds: int = TASK_RECOVERY_STALE_SECONDS) -> bool:
    try:
        age = time.time() - os.path.getmtime(_lease_path(task_id))
        return age < stale_seconds
    except OSError:
        return False


class TaskExecutionLease:
    def __init__(
        self,
        task_id: str,
        stale_seconds: int = TASK_RECOVERY_STALE_SECONDS,
        heartbeat_seconds: int = TASK_LEASE_HEARTBEAT_SECONDS,
    ):
        self.task_id = task_id
        self.path = _lease_path(task_id)
        self.stale_seconds = stale_seconds
        self.heartbeat_seconds = heartbeat_seconds
        self.token = uuid.uuid4().hex
        self._stop = threading.Event()
        self._heartbeat: Optional[threading.Thread] = None
        self.acquired = False

    def acquire(self) -> bool:
        for _ in range(2):
            try:
                descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                with os.fdopen(descriptor, "w", encoding="utf-8") as target:
                    json.dump(
                        {"task_id": self.task_id, "token": self.token, "pid": os.getpid()},
                        target,
                    )
                self.acquired = True
                self._heartbeat = threading.Thread(
                    target=self._heartbeat_loop,
                    name=f"task-lease-{self.task_id}",
                    daemon=True,
                )
                self._heartbeat.start()
                return True
            except FileExistsError:
                if task_lease_is_active(self.task_id, self.stale_seconds):
                    return False
                try:
                    os.remove(self.path)
                except FileNotFoundError:
                    pass
                except OSError:
                    return False
        return False

    def _heartbeat_loop(self) -> None:
        while not self._stop.wait(self.heartbeat_seconds):
            try:
                os.utime(self.path, None)
            except OSError:
                logger.warning("任务执行租约心跳写入失败 task=%s", self.task_id)
                return

    def release(self) -> None:
        if not self.acquired:
            return
        self._stop.set()
        if self._heartbeat:
            self._heartbeat.join(timeout=2)
        try:
            with open(self.path, "r", encoding="utf-8") as source:
                owner = json.load(source).get("token")
            if owner == self.token:
                os.remove(self.path)
        except (OSError, ValueError):
            pass
        self.acquired = False

