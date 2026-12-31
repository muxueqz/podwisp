"""Container state repository: single owner of containers.json.

Replaces the ad-hoc load/save pairs scattered through runtime.py (which
caused undefined-variable regressions when a method forgot to load).
Writes are atomic (unique tmp + os.replace) and serialized with an
advisory file lock so CLI and serve processes cannot clobber each other.
"""

import json
import os

from lib.util import atomic_write_json


class ContainerState:
    def __init__(self, run_root: str):
        self.path = os.path.join(run_root, "containers.json")
        self._lock_path = self.path + ".lock"

    def load(self) -> dict:
        try:
            with open(self.path) as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def save(self, ctrs: dict):
        atomic_write_json(self.path, ctrs, indent=2)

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
