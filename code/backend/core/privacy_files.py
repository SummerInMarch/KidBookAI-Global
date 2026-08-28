"""Safe, user-scoped filesystem cleanup helpers.

The application stores generated media under ``DATA_DIR``.  Privacy cleanup must
never follow a database value outside that root, even when an old row has been
tampered with or contains a stale absolute path.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from pathlib import Path
from typing import Iterable, List

from config import DATA_DIR


_SAFE_COMPONENT = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def _data_root() -> str:
    return os.path.realpath(DATA_DIR)


def _inside_data_dir(path: str) -> bool:
    """Return whether *path* resolves strictly below the managed data root."""
    if not path:
        return False
    try:
        root = _data_root()
        candidate = os.path.realpath(path)
        return candidate != root and os.path.commonpath([root, candidate]) == root
    except (OSError, ValueError):
        return False


def managed_path(*parts: str) -> str:
    """Build a path under DATA_DIR without accepting traversal components."""
    root = _data_root()
    candidate = os.path.realpath(os.path.join(root, *[str(part) for part in parts]))
    if candidate == root or os.path.commonpath([root, candidate]) != root:
        raise ValueError("path is outside the managed data directory")
    return candidate


def task_artifact_paths(task_id: str) -> List[str]:
    """Known on-disk artifacts produced for one book task.

    These paths intentionally include both current Assets and legacy workspaces
    (checkpoint/session metadata, reader cache, and status files).
    """
    task_id = str(task_id or "")
    if not _SAFE_COMPONENT.fullmatch(task_id):
        return []
    return [
        managed_path(task_id),
        managed_path("generated_inputs", task_id),
        managed_path("output", "book_pages", task_id),
        managed_path("output", "tasks", f"{task_id}.json"),
        managed_path("output", "task_leases", f"{task_id}.lock"),
    ]


def chat_artifact_paths(session_id: str) -> List[str]:
    """Known legacy disk artifacts for a chat session."""
    session_id = str(session_id or "")
    if not _SAFE_COMPONENT.fullmatch(session_id):
        return []
    return [
        managed_path("chat_sessions", f"{session_id}.json"),
        managed_path("chat_uploads", session_id),
        managed_path("web_uploads", session_id),
    ]


def user_scoped_artifact_paths(user_id: int) -> List[str]:
    """Return files/directories whose names are deterministically user-scoped."""
    user_component = str(int(user_id))
    paths: List[str] = [
        managed_path("child_avatars", user_component),
        managed_path("miniapp_photo_review", user_component),
    ]

    voice_dir = Path(managed_path("voice_samples"))
    if voice_dir.is_dir():
        paths.extend(
            str(item)
            for item in voice_dir.iterdir()
            if item.is_file() and item.name.startswith(f"clone_{user_component}_")
        )

    tts_dir = Path(managed_path("tts"))
    if tts_dir.is_dir():
        paths.extend(
            str(item)
            for item in tts_dir.iterdir()
            if item.is_file()
            and (item.name.startswith(f"tts_{user_component}_") or item.name.startswith(f"clonedemo{user_component}"))
        )

    avatar_dir = Path(managed_path("web_avatars"))
    if avatar_dir.is_dir():
        paths.extend(
            str(item) for item in avatar_dir.iterdir() if item.is_file() and item.name.startswith(f"u{user_component}_")
        )
    return paths


def remove_legacy_avatar_index_entries(user_id: int, child_names: Iterable[str]) -> List[str]:
    """Detach a user's legacy cached avatars and return their managed paths.

    The old cache index contains child names, so it is rewritten atomically as
    part of a privacy purge.  Only deterministic keys belonging to the given
    user are touched.
    """
    index_path = managed_path("avatars", "index.json")
    if not os.path.isfile(index_path):
        return []
    try:
        with open(index_path, "r", encoding="utf-8") as source:
            index = json.load(source)
        if not isinstance(index, dict):
            return []
    except (OSError, ValueError):
        return []

    removed_paths: List[str] = []
    changed = False
    for raw_name in child_names:
        name = str(raw_name or "").strip()
        if not name:
            continue
        key = hashlib.md5(f"{int(user_id)}:{name}".encode("utf-8")).hexdigest()[:12]
        entry = index.pop(key, None)
        if not isinstance(entry, dict):
            continue
        changed = True
        filename = os.path.basename(str(entry.get("avatar_path") or ""))
        if filename:
            try:
                removed_paths.append(managed_path("avatars", filename))
            except ValueError:
                continue

    if changed:
        try:
            temp_path = f"{index_path}.{os.getpid()}.privacy.tmp"
            with open(temp_path, "w", encoding="utf-8") as target:
                json.dump(index, target, ensure_ascii=False, indent=2)
            os.replace(temp_path, index_path)
        except OSError:
            # Returning file paths is still safe; do not emit the child name or
            # filesystem path in logs if the legacy index cannot be rewritten.
            pass
    return removed_paths


def remove_managed_paths(paths: Iterable[str]) -> dict:
    """Delete only files/directories under DATA_DIR and return aggregate counts."""
    removed_files = 0
    removed_directories = 0
    failures = 0
    candidates = []
    for value in paths:
        path = str(value or "")
        if path and _inside_data_dir(path):
            candidates.append(os.path.realpath(path))

    # Delete children before parents.  This makes callers free to include both
    # individual Asset rows and their enclosing task directory.
    for candidate in sorted(set(candidates), key=len, reverse=True):
        try:
            if os.path.islink(candidate) or os.path.isfile(candidate):
                os.remove(candidate)
                removed_files += 1
            elif os.path.isdir(candidate):
                shutil.rmtree(candidate)
                removed_directories += 1
        except OSError:
            failures += 1
    return {
        "removed_files": removed_files,
        "removed_directories": removed_directories,
        "remove_failures": failures,
    }
