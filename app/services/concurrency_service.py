import asyncio
import os
import queue
import threading
from collections import deque
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.config.settings import settings
from app.utils.logging_config import log_activity


class ConcurrencyManager:
    """Coordinates ThreadPoolExecutor, daemon audit Thread, and ProcessPoolExecutor."""

    def __init__(
        self,
        thread_workers: int | None = None,
        process_workers: int | None = None,
    ) -> None:
        self._thread_workers_count = max(
            1, thread_workers or settings.THREAD_POOL_WORKERS
        )
        self._process_workers_count = max(
            1, process_workers or settings.PROCESS_POOL_WORKERS
        )
        self._thread_pool: ThreadPoolExecutor | None = None
        self._process_pool: ProcessPoolExecutor | None = None

        self._lock = threading.Lock()
        self._audit_queue: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._audit_thread: threading.Thread | None = None
        self._stop_event = threading.Event()

        self._recent_events: deque[dict[str, Any]] = deque(maxlen=100)
        self._recent_worker_pids: deque[int] = deque(maxlen=25)
        self._total_threaded_io_tasks = 0
        self._total_multiprocess_cpu_tasks = 0
        self._total_audit_events = 0

    def start(self) -> None:
        with self._lock:
            if self._thread_pool is None:
                self._thread_pool = ThreadPoolExecutor(
                    max_workers=self._thread_workers_count,
                    thread_name_prefix="msg-io",
                )
            if self._process_pool is None:
                self._process_pool = ProcessPoolExecutor(
                    max_workers=self._process_workers_count,
                )
            if self._audit_thread is None or not self._audit_thread.is_alive():
                self._stop_event.clear()
                self._audit_thread = threading.Thread(
                    target=self._audit_worker_loop,
                    name="msg-audit-logger",
                    daemon=True,
                )
                self._audit_thread.start()

    def stop(self) -> None:
        with self._lock:
            thread_pool = self._thread_pool
            process_pool = self._process_pool
            audit_thread = self._audit_thread
            self._thread_pool = None
            self._process_pool = None
            self._audit_thread = None

        if audit_thread is not None and audit_thread.is_alive():
            self._stop_event.set()
            self._audit_queue.put(None)
            audit_thread.join(timeout=2.0)

        if thread_pool is not None:
            thread_pool.shutdown(wait=True, cancel_futures=False)
        if process_pool is not None:
            process_pool.shutdown(wait=True, cancel_futures=False)

    def _ensure_thread_pool(self) -> ThreadPoolExecutor:
        with self._lock:
            if self._thread_pool is None:
                self._thread_pool = ThreadPoolExecutor(
                    max_workers=self._thread_workers_count,
                    thread_name_prefix="msg-io",
                )
            return self._thread_pool

    def _ensure_process_pool(self) -> ProcessPoolExecutor:
        with self._lock:
            if self._process_pool is None:
                self._process_pool = ProcessPoolExecutor(
                    max_workers=self._process_workers_count,
                )
            return self._process_pool

    def _audit_worker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                item = self._audit_queue.get(timeout=0.5)
            except queue.Empty:
                continue

            if item is None:
                self._audit_queue.task_done()
                break

            with self._lock:
                self._recent_events.append(item)
                self._total_audit_events += 1
            self._audit_queue.task_done()

    def log_event(
        self, event_type: str, metadata: dict[str, Any] | None = None
    ) -> None:
        """Enqueue a structured audit event for the background logger thread."""
        if self._audit_thread is None or not self._audit_thread.is_alive():
            self.start()
        entry = {
            "event_type": event_type,
            "timestamp": datetime.now(UTC).isoformat(),
            "thread": threading.current_thread().name,
            "metadata": metadata or {},
        }
        self._audit_queue.put(entry)
        log_activity(event_type, details=metadata)

    async def run_in_thread_pool(
        self,
        func: Callable[..., Any],
        *args: Any,
    ) -> Any:
        pool = self._ensure_thread_pool()
        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(pool, func, *args)
        with self._lock:
            self._total_threaded_io_tasks += 1
        return result

    async def run_in_process_pool(
        self,
        func: Callable[..., Any],
        *args: Any,
    ) -> Any:
        pool = self._ensure_process_pool()
        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(pool, func, *args)
        with self._lock:
            self._total_multiprocess_cpu_tasks += 1
            if isinstance(result, dict) and "worker_pid" in result:
                pid = result["worker_pid"]
                if pid not in self._recent_worker_pids:
                    self._recent_worker_pids.append(pid)
        return result

    @staticmethod
    def _write_bytes_sync(path: Path, data: bytes) -> int:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return len(data)

    @staticmethod
    def _delete_paths_sync(paths: list[Path]) -> int:
        deleted = 0
        for path in paths:
            try:
                if path.exists() and path.is_file():
                    path.unlink()
                    deleted += 1
            except OSError:
                continue
        return deleted

    async def write_file_threaded(self, path: Path, data: bytes) -> int:
        return await self.run_in_thread_pool(self._write_bytes_sync, path, data)

    async def delete_files_threaded(self, paths: list[Path]) -> int:
        if not paths:
            return 0
        return await self.run_in_thread_pool(self._delete_paths_sync, paths)

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "main_pid": os.getpid(),
                "thread_pool_active": self._thread_pool is not None,
                "thread_pool_workers": self._thread_workers_count,
                "process_pool_active": self._process_pool is not None,
                "process_pool_workers": self._process_workers_count,
                "audit_thread_alive": bool(
                    self._audit_thread and self._audit_thread.is_alive()
                ),
                "total_threaded_io_tasks": self._total_threaded_io_tasks,
                "total_multiprocess_cpu_tasks": self._total_multiprocess_cpu_tasks,
                "total_audit_events": self._total_audit_events,
                "recent_worker_pids": list(self._recent_worker_pids),
                "recent_events": list(self._recent_events)[-10:],
            }


concurrency_manager = ConcurrencyManager()
