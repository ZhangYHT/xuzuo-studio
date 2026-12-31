"""Bounded in-memory progress for the desktop's local-file import preview."""

from threading import Lock


class ImportProgressRegistry:
    def __init__(self):
        self._lock = Lock()
        self._tasks = {}

    def begin(self, key, total_files, total_bytes):
        with self._lock:
            self._tasks[key] = {
                "total_files": max(0, int(total_files)),
                "total_bytes": max(0, int(total_bytes)),
                "files": 0,
                "bytes": 0,
                "cancelled": False,
            }

    def advance(self, key, files=0, byte_count=0):
        with self._lock:
            task = self._tasks.get(key)
            if task is None:
                return
            task["files"] = min(task["total_files"], task["files"] + max(0, int(files)))
            task["bytes"] = min(task["total_bytes"], task["bytes"] + max(0, int(byte_count)))

    def cancelled(self, key):
        with self._lock:
            task = self._tasks.get(key)
            return bool(task and task["cancelled"])

    def cancel(self, key):
        with self._lock:
            task = self._tasks.get(key)
            if task is None:
                return False
            task["cancelled"] = True
            return True

    def snapshot(self, key):
        with self._lock:
            task = self._tasks.get(key)
            return dict(task) if task is not None else None

    def finish(self, key):
        with self._lock:
            self._tasks.pop(key, None)
