import json
import os
import threading
from typing import Any, Dict

from config import DATA_DIR
from book import BookGenerationService
from .datastore import AppDatabase


def write_task_status(task_id: str, status: Dict[str, Any]) -> None:
    status_dir = os.path.join(DATA_DIR, "output", "tasks")
    os.makedirs(status_dir, exist_ok=True)
    path = os.path.join(status_dir, f"{task_id}.json")
    temp_path = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(temp_path, "w", encoding="utf-8") as target:
        json.dump(status, target, ensure_ascii=False, indent=2)
    os.replace(temp_path, path)


def process_book_task(task_id: str, recovery: bool = False):
    db = AppDatabase()
    db.init_db()
    service = BookGenerationService(db)
    prepared = service.load_prepared(task_id)
    return service.run_generation(prepared, write_task_status, retry_failed=recovery)
