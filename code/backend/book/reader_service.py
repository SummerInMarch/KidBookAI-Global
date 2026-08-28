import json
import logging
import locale
import os
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, List

from config import DATA_DIR


logger = logging.getLogger(__name__)


class BookReaderError(RuntimeError):
    pass


class BookReaderService:
    """Serves compact reader page images, with legacy PDF rendering as a fallback."""

    def __init__(self, db, cache_dir: str = None):
        self.db = db
        self.cache_dir = cache_dir or os.path.join(DATA_DIR, "output", "book_pages")
        self._locks_guard = threading.Lock()
        self._locks: Dict[str, threading.Lock] = {}
        os.makedirs(self.cache_dir, exist_ok=True)

    def get_page_content(self, task: Dict[str, Any]) -> List[Dict[str, Any]]:
        checkpoint = self._load_checkpoint(task["task_id"])
        source_pages = checkpoint.get("pages_with_images") or checkpoint.get("pages") or []
        pages: List[Dict[str, Any]] = []

        for logical_page in source_pages:
            if not isinstance(logical_page, dict):
                continue
            scenes = logical_page.get("scenes")
            if not isinstance(scenes, list) or not scenes:
                scenes = [logical_page]
            for scene in scenes:
                if not isinstance(scene, dict):
                    continue
                pages.append(
                    {
                        "page_num": len(pages) + 1,
                        "text": str(scene.get("text", "") or "").strip(),
                        "image_description": str(scene.get("image_desc", "") or "").strip(),
                    }
                )

        expected_count = max(int(task.get("page_count") or 0), 1)
        if not pages:
            pages = [
                {"page_num": index, "text": "", "image_description": ""}
                for index in range(1, expected_count + 1)
            ]
        return pages

    def ensure_page_images(self, task: Dict[str, Any]) -> List[str]:
        task_id = task["task_id"]
        pdf_path = str(task.get("output_pdf_path") or "")
        if not pdf_path or not os.path.isfile(pdf_path):
            raise BookReaderError("绘本 PDF 文件不存在")

        lock = self._task_lock(task_id)
        with lock:
            cached = self._read_valid_cache(task_id, pdf_path)
            if cached:
                self._register_assets(task_id, cached)
                return cached

            rendered = self._render_pdf(task_id, pdf_path)
            self._register_assets(task_id, rendered)
            return rendered

    def get_page_image(self, task: Dict[str, Any], page_number: int) -> str:
        paths = self.get_generated_page_images(task)
        if not paths:
            paths = self.ensure_page_images(task)
        if page_number < 1 or page_number > len(paths):
            raise BookReaderError("页码不存在")
        return paths[page_number - 1]

    def get_generated_page_images(self, task: Dict[str, Any]) -> List[str]:
        """Prefer compact reader images while retaining original-image compatibility."""
        checkpoint = self._load_checkpoint(task["task_id"])
        paths: List[str] = []
        for logical_page in checkpoint.get("pages_with_images") or []:
            if not isinstance(logical_page, dict):
                continue
            scenes = logical_page.get("scenes")
            if not isinstance(scenes, list) or not scenes:
                scenes = [logical_page]
            for scene in scenes:
                if not isinstance(scene, dict):
                    continue
                path = str(
                    scene.get("reader_image_path")
                    or scene.get("local_image_path")
                    or ""
                )
                if not path or not os.path.isfile(path):
                    return []
                paths.append(path)
        return paths

    def register_generated_page_images(self, task: Dict[str, Any]) -> List[str]:
        paths = self.get_generated_page_images(task)
        if not paths:
            raise BookReaderError("绘本阅读页图片不存在")
        self._register_assets(task["task_id"], paths, source="generated_reader")
        return paths

    def _task_lock(self, task_id: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(task_id, threading.Lock())

    def _checkpoint_path(self, task_id: str) -> str:
        return os.path.join(DATA_DIR, task_id, "sessions", "checkpoint.json")

    def _load_checkpoint(self, task_id: str) -> Dict[str, Any]:
        path = self._checkpoint_path(task_id)
        if not os.path.isfile(path):
            return {}
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError) as exc:
            logger.warning("读取绘本检查点失败 task=%s error=%s", task_id, exc)
            return {}

    def _cache_paths(self, task_id: str):
        task_dir = os.path.join(self.cache_dir, task_id)
        return task_dir, os.path.join(task_dir, "manifest.json")

    def _source_fingerprint(self, pdf_path: str) -> Dict[str, Any]:
        stat = os.stat(pdf_path)
        return {
            "source_path": os.path.abspath(pdf_path),
            "source_size": stat.st_size,
            "source_mtime_ns": stat.st_mtime_ns,
        }

    def _read_valid_cache(self, task_id: str, pdf_path: str) -> List[str]:
        task_dir, manifest_path = self._cache_paths(task_id)
        if not os.path.isfile(manifest_path):
            return []
        try:
            with open(manifest_path, "r", encoding="utf-8") as handle:
                manifest = json.load(handle)
            fingerprint = self._source_fingerprint(pdf_path)
            if any(manifest.get(key) != value for key, value in fingerprint.items()):
                return []
            # 旧版 PNG 缓存会在下一次访问时自动升级成更小的 WebP，避免旧书
            # 一直沿用体积较大的阅读页。
            if manifest.get("reader_format") != "webp":
                return []
            filenames = manifest.get("pages") or []
            paths = [os.path.join(task_dir, os.path.basename(name)) for name in filenames]
            if paths and all(os.path.isfile(path) for path in paths):
                return paths
        except (OSError, ValueError, TypeError):
            return []
        return []

    def _render_pdf(self, task_id: str, pdf_path: str) -> List[str]:
        task_dir, manifest_path = self._cache_paths(task_id)
        os.makedirs(self.cache_dir, exist_ok=True)
        temp_dir = tempfile.mkdtemp(prefix=f"{task_id}-", dir=self.cache_dir)
        try:
            rendered = self._render_with_pymupdf(pdf_path, temp_dir)
            if not rendered:
                for partial_path in Path(temp_dir).glob("render-*.png"):
                    partial_path.unlink(missing_ok=True)
                rendered = self._render_with_poppler(pdf_path, temp_dir)
            if not rendered:
                raise BookReaderError("无法把 PDF 转换为页面图片")

            os.makedirs(task_dir, exist_ok=True)
            final_paths = []
            for index, source_path in enumerate(rendered, start=1):
                final_path = os.path.join(task_dir, f"page-{index:04d}.webp")
                self._save_reader_webp(source_path, final_path)
                final_paths.append(final_path)

            manifest = {
                **self._source_fingerprint(pdf_path),
                "reader_format": "webp",
                "pages": [os.path.basename(path) for path in final_paths],
            }
            temp_manifest = f"{manifest_path}.tmp"
            with open(temp_manifest, "w", encoding="utf-8") as handle:
                json.dump(manifest, handle, ensure_ascii=False, indent=2)
            os.replace(temp_manifest, manifest_path)
            return final_paths
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    @staticmethod
    def _save_reader_webp(source_path: str, destination_path: str) -> None:
        """Create a compact reader asset while preserving the original PDF for download."""
        try:
            from PIL import Image
            with Image.open(source_path) as image:
                image.save(destination_path, "WEBP", quality=82, method=6)
        except Exception as exc:
            raise BookReaderError(f"无法压缩阅读页图片: {exc}") from exc

    def _render_with_pymupdf(self, pdf_path: str, output_dir: str) -> List[str]:
        try:
            import fitz
        except ImportError:
            return []

        try:
            paths = []
            # ``fitz.open`` owns a native file descriptor.  A context manager
            # also closes it when a malformed PDF raises mid-render.
            with fitz.open(pdf_path) as document:
                zoom = 1.75
                matrix = fitz.Matrix(zoom, zoom)
                for index, page in enumerate(document, start=1):
                    output_path = os.path.join(output_dir, f"render-{index:04d}.png")
                    page.get_pixmap(matrix=matrix, alpha=False).save(output_path)
                    paths.append(output_path)
            return paths
        except Exception as exc:
            logger.warning("PyMuPDF 渲染失败: %s", exc)
            return []

    def _render_with_poppler(self, pdf_path: str, output_dir: str) -> List[str]:
        executable = shutil.which("pdftoppm")
        if not executable:
            return []

        prefix = os.path.join(output_dir, "render")
        command = [executable, "-png", "-r", "126", pdf_path, prefix]
        if os.name == "nt" and executable.lower().endswith((".cmd", ".bat")):
            command = [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", *command]
        try:
            subprocess.run(command, check=True, capture_output=True, timeout=120)
        except (OSError, subprocess.SubprocessError) as exc:
            stderr = getattr(exc, "stderr", b"") or b""
            if isinstance(stderr, bytes):
                # Poppler on Windows commonly writes GBK bytes, while most
                # bundled builds write UTF-8.  Never let diagnostic decoding
                # turn a rendering failure into an application exception.
                encodings = ("utf-8", locale.getpreferredencoding(False), "gbk")
                decoded = None
                for encoding in dict.fromkeys(item for item in encodings if item):
                    try:
                        decoded = stderr.decode(encoding)
                        break
                    except UnicodeDecodeError:
                        continue
                stderr = decoded if decoded is not None else stderr.decode("utf-8", errors="replace")
            logger.warning("Poppler 渲染失败: %s stderr=%s", exc, str(stderr)[:500])
            return []

        paths = sorted(str(path) for path in Path(output_dir).glob("render-*.png"))
        return paths

    def _register_assets(self, task_id: str, paths: List[str], source: str = "pdf_cache") -> None:
        from core.datastore import Asset
        from sqlalchemy import select

        with self.db.session_scope() as session:
            existing = set(
                session.scalars(
                    select(Asset.path).where(
                        Asset.task_id == task_id,
                        Asset.asset_type == "page_image",
                    )
                ).all()
            )

        for page_number, path in enumerate(paths, start=1):
            if path not in existing:
                self.db.add_asset(
                    task_id,
                    "page_image",
                    path,
                    metadata={"page_num": page_number, "source": source},
                    retained=True,
                )
