"""Runtime health, low-cardinality request metrics, and outage state alerts."""

from __future__ import annotations

import threading
import time
import json
import logging
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict

from sqlalchemy import text

from config import OPS_MONITOR_ENABLED, OPS_MONITOR_INTERVAL_SECONDS, QUEUE_MODE, REDIS_URL
from .redaction import redact_text


class JsonLogFormatter(logging.Formatter):
    """Minimal JSON formatter for log collectors without a new dependency."""

    def format(self, record):
        payload = {
            "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_text(record.getMessage()),
        }
        if record.exc_info:
            payload["exception"] = redact_text(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False)


@dataclass
class HealthReport:
    status: str
    checked_at: str
    services: Dict[str, Dict[str, Any]]

    def as_dict(self) -> Dict[str, Any]:
        return {"status": self.status, "checked_at": self.checked_at, "services": self.services}


class RequestMetrics:
    """A bounded, intentionally low-cardinality in-process metrics registry."""

    def __init__(self):
        self._lock = threading.Lock()
        self._requests = Counter()
        self._durations_ms = Counter()
        self._started_at = time.time()

    def record_request(self, endpoint: str, method: str, status_code: int, duration_ms: float) -> None:
        # Endpoint comes from Flask's route template, not an arbitrary URL.
        key = (str(endpoint or "unmatched")[:120], str(method).upper()[:10], str(status_code)[:3])
        with self._lock:
            self._requests[key] += 1
            self._durations_ms[key] += max(0, int(duration_ms))

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            rows = []
            for key, count in sorted(self._requests.items()):
                total_ms = self._durations_ms[key]
                rows.append({
                    "endpoint": key[0], "method": key[1], "status": int(key[2]),
                    "count": count, "avg_duration_ms": round(total_ms / max(1, count), 1),
                })
            return {"started_at": datetime.fromtimestamp(self._started_at, timezone.utc).isoformat(), "requests": rows}


class HealthChecker:
    def __init__(
        self,
        db,
        queue_mode: str = QUEUE_MODE,
        redis_url: str = REDIS_URL,
        thread_queue=None,
        privacy_monitor=None,
    ):
        self.db = db
        self.queue_mode = queue_mode
        self.redis_url = redis_url
        self.thread_queue = thread_queue
        self.privacy_monitor = privacy_monitor

    def attach_thread_queue(self, thread_queue) -> None:
        self.thread_queue = thread_queue

    def attach_privacy_monitor(self, privacy_monitor) -> None:
        self.privacy_monitor = privacy_monitor

    def check(self) -> HealthReport:
        services: Dict[str, Dict[str, Any]] = {}
        services["database"] = self._database_status()
        if self.queue_mode == "rq":
            services["redis"] = self._redis_status()
        elif self.queue_mode == "thread":
            services["queue"] = self._thread_queue_status()
        if self.privacy_monitor is not None:
            services["privacy_cleanup"] = self._privacy_status()
        status = "ok" if all(item["status"] == "ok" for item in services.values()) else "degraded"
        return HealthReport(status, datetime.now(timezone.utc).isoformat(), services)

    def _database_status(self) -> Dict[str, Any]:
        started = time.monotonic()
        try:
            with self.db.engine.connect() as connection:
                connection.execute(text("SELECT 1"))
            return {"status": "ok", "latency_ms": round((time.monotonic() - started) * 1000, 1)}
        except Exception as exc:
            return {"status": "error", "error": type(exc).__name__}

    def _redis_status(self) -> Dict[str, Any]:
        started = time.monotonic()
        try:
            from redis import Redis

            connection = Redis.from_url(self.redis_url, socket_connect_timeout=2, socket_timeout=2)
            connection.ping()
            from rq import Queue
            from rq.registry import FailedJobRegistry, StartedJobRegistry

            queue = Queue("book-generation", connection=connection)
            return {
                "status": "ok", "latency_ms": round((time.monotonic() - started) * 1000, 1),
                "queued_jobs": queue.count,
                "started_jobs": StartedJobRegistry(name=queue.name, connection=connection).count,
                "failed_jobs": FailedJobRegistry(name=queue.name, connection=connection).count,
            }
        except Exception as exc:
            return {"status": "error", "error": type(exc).__name__}

    def _thread_queue_status(self) -> Dict[str, Any]:
        if self.thread_queue is None:
            # Import-time checks and isolated unit tests can still report a
            # healthy local queue before the Flask app attaches its instance.
            return {"status": "ok", "mode": "thread", "queued_jobs": 0, "active_jobs": 0}
        try:
            status = dict(self.thread_queue.thread_status())
            status.setdefault("status", "ok")
            return status
        except Exception as exc:
            return {"status": "error", "mode": "thread", "error": type(exc).__name__}

    def _privacy_status(self) -> Dict[str, Any]:
        try:
            snapshot = dict(self.privacy_monitor.snapshot())
            snapshot.setdefault("status", "ok")
            return snapshot
        except Exception as exc:
            return {"status": "error", "error": type(exc).__name__}


class OperationsMonitor:
    """Records a single alert when runtime health moves into/out of degraded."""

    def __init__(
        self, db, health_checker: HealthChecker, interval_seconds: int = OPS_MONITOR_INTERVAL_SECONDS,
        enabled: bool = OPS_MONITOR_ENABLED, alert_callback=None,
    ):
        self.db = db
        self.health_checker = health_checker
        self.interval_seconds = interval_seconds
        self.enabled = enabled
        self.alert_callback = alert_callback
        self._stop = threading.Event()
        self._thread = None
        self._last_status = None

    def start(self):
        if not self.enabled or (self._thread and self._thread.is_alive()):
            return self._thread
        self._thread = threading.Thread(target=self._run, name="operations-monitor", daemon=True)
        self._thread.start()
        return self._thread

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)

    def scan_once(self) -> HealthReport:
        report = self.health_checker.check()
        changed = report.status != self._last_status
        if changed and (self._last_status is not None or report.status != "ok"):
            try:
                if self.alert_callback:
                    self.alert_callback(report)
                else:
                    self.db.create_admin_alert(
                        "service_health_changed",
                        f"服务健康状态变更为 {report.status}",
                        severity="error" if report.status != "ok" else "info",
                        details=report.as_dict(),
                    )
            except Exception:
                # Monitoring must never take down the running service.
                pass
        self._last_status = report.status
        return report

    def _run(self) -> None:
        while not self._stop.is_set():
            self.scan_once()
            self._stop.wait(self.interval_seconds)
