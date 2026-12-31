"""Container state repository: single owner of containers.json.

Replaces the ad-hoc load/save pairs scattered through runtime.py (which
caused undefined-variable regressions when a method forgot to load).
Writes are atomic (unique tmp + os.replace) and serialized with an
advisory file lock so CLI and serve processes cannot clobber each other.
"""

import copy
import json
import os
import threading

from lib.util import atomic_write_json


class ContainerState:
    def __init__(self, run_root: str):
        self.path = os.path.join(run_root, "containers.json")
        self._lock_path = self.path + ".lock"
        # (mtime_ns, size) -> parsed data; load() hands out deep copies so
        # callers may mutate freely without poisoning the cache. Saves
        # refresh the entry; external writes are caught by stat change.
        self._cache_key = None
        self._cache_data = None
        self._cache_lock = threading.Lock()

    def _stat_key(self):
        try:
            st = os.stat(self.path)
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def load(self) -> dict:
        key = self._stat_key()
        if key is not None:
            with self._cache_lock:
                if key == self._cache_key and self._cache_data is not None:
                    return copy.deepcopy(self._cache_data)
        try:
            with open(self.path) as f:
                data = json.load(f)
            data = data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            data = {}
        # Re-stat: only cache if the file did not change while reading
        key2 = self._stat_key()
        if key2 is not None and key2 == key:
            with self._cache_lock:
                self._cache_key, self._cache_data = key, data
        return copy.deepcopy(data)

    def save(self, ctrs: dict):
        atomic_write_json(self.path, ctrs, indent=2)
        with self._cache_lock:
            self._cache_key = self._stat_key()
            self._cache_data = copy.deepcopy(ctrs)

    def update(self, mutator):
        """Load under lock, apply mutator(ctrs) -> result, save, return result."""
        import fcntl
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        lock_fd = os.open(self._lock_path, os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            ctrs = self.load()
            result = mutator(ctrs)
            self.save(ctrs)
            return result
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)

    def put(self, name: str, meta: dict):
        def _m(ctrs):
            ctrs[name] = meta
        self.update(_m)

    def remove(self, name: str):
        def _m(ctrs):
            ctrs.pop(name, None)
        self.update(_m)
