"""Gunicorn lifecycle hooks for privacy cleanup with worker failover."""


def post_worker_init(worker):
    """Every worker starts a standby; a file lock elects the active cleaner."""
    from app import start_privacy_retention_monitor

    start_privacy_retention_monitor()


def worker_exit(server, worker):
    """Release the lock so another worker can take over immediately."""
    from app import privacy_retention_monitor

    privacy_retention_monitor.stop()
