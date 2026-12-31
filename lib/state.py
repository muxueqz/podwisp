"""Container state repository: single owner of containers.json.

Replaces the ad-hoc load/save pairs scattered through runtime.py (which
caused undefined-variable regressions when a method forgot to load).
Writes are atomic (unique tmp + os.replace) and serialized with an
advisory file lock so CLI and serve processes cannot clobber each other.
"""

import contextlib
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
        self._tls = threading.local()  # reentrant flock state per thread

    def _acquire(self):
        depth = getattr(self._tls, "depth", 0)
        if depth > 0:
            self._tls.depth = depth + 1
            return
        import fcntl
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        fd = os.open(self._lock_path, os.O_CREAT | os.O_RDWR, 0o644)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self._tls.fd = fd
        self._tls.depth = 1

    def _release(self):
        import fcntl
        depth = getattr(self._tls, "depth", 0) - 1
        if depth > 0:
            self._tls.depth = depth
            return
        fd = getattr(self._tls, "fd", None)
        self._tls.depth = 0
        self._tls.fd = None
        if fd is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    @contextlib.contextmanager
    def locked(self):
        """Hold the state flock across multiple operations (reentrant for
        the holding thread; update()/put() inside do not self-deadlock)."""
        self._acquire()
        try:
            yield self
        finally:
            self._release()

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

    def peek(self) -> dict:
        """The cached containers dict itself — READ-ONLY fast path for
        lookups (get_shared/inspect/list): no parse, no deepcopy, so a
        per-container status/inspect loop is O(1) per container instead
        of O(N) each. Callers must never mutate the result; mutating
        paths go through load()/update()."""
        key = self._stat_key()
        if key is not None:
            with self._cache_lock:
                if key == self._cache_key and self._cache_data is not None:
                    return self._cache_data
        self.load()  # fills the cache
        with self._cache_lock:
            if self._cache_key == key and self._cache_data is not None:
                return self._cache_data
        return {}

    def import_legacy_bundles(self, bundles_dir: str) -> int:
        """One-time migration: when containers.json is absent but bundles
        still carry old per-bundle meta.json files, rebuild the table from
        them. Returns the number of imported containers (0 = nothing done).
        No-op when containers.json exists or bundles have no meta."""
        if os.path.exists(self.path) or not os.path.isdir(bundles_dir):
            return 0
        imported = {}
        for fname in sorted(os.listdir(bundles_dir)):
            mpath = os.path.join(bundles_dir, fname, "meta.json")
            if not os.path.isfile(mpath):
                continue
            try:
                with open(mpath) as f:
                    meta = json.load(f)
            except (OSError, ValueError):
                continue
            if isinstance(meta, dict):
                meta.setdefault("name", fname)
                imported[fname] = meta
        if imported:
            self.save(imported)
        return len(imported)

    def save(self, ctrs: dict):
        atomic_write_json(self.path, ctrs, indent=2)
        with self._cache_lock:
            self._cache_key = self._stat_key()
            self._cache_data = copy.deepcopy(ctrs)

    def update(self, mutator):
        """Load under lock, apply mutator(ctrs) -> result, save, return result."""
        self._acquire()
        try:
            ctrs = self.load()
            result = mutator(ctrs)
            self.save(ctrs)
            return result
        finally:
            self._release()

    def put(self, name: str, meta: dict):
        def _m(ctrs):
            ctrs[name] = meta
        self.update(_m)

    # -- transactional bundle-meta + containers.json writes --
    # meta.json is written (atomically) inside the same flock as
    # containers.json, meta first: a crash between the two leaves an
    # orphan bundle that refresh merge can rediscover, never a
    # containers.json entry pointing at stale/missing bundle meta.

    def write_meta(self, bundles_dir: str, name: str, meta: dict):
        atomic_write_json(self.meta_path(bundles_dir, name), meta, indent=2)

    @staticmethod
    def meta_path(bundles_dir: str, name: str) -> str:
        return os.path.join(bundles_dir, name, "meta.json")

    def put_container(self, bundles_dir: str, name: str, meta: dict):
        def _m(ctrs):
            self.write_meta(bundles_dir, name, meta)
            ctrs[name] = meta
        self.update(_m)

    def insert_container(self, bundles_dir: str, name: str, meta: dict):
        """put_container that fails with KeyError(name) when the name is
        already taken — the existence check and the insert happen in the
        same locked update, so concurrent creates cannot clobber."""
        def _m(ctrs):
            if name in ctrs:
                raise KeyError(name)
            self.write_meta(bundles_dir, name, meta)
            ctrs[name] = meta
        self.update(_m)

    def update_container(self, bundles_dir: str, name: str, mutator):
        """Apply mutator(meta) -> meta under lock; persist meta+entry.
        Raises KeyError(name) when absent."""
        def _m(ctrs):
            if name not in ctrs:
                raise KeyError(name)
            new_meta = mutator(ctrs[name])
            self.write_meta(bundles_dir, name, new_meta)
            ctrs[name] = new_meta
            return new_meta
        return self.update(_m)

    def rename_entry(self, old: str, new: str) -> dict:
        """Rename the containers.json entry (bundle dir moves are the
        caller's job, with rollback via rename_entry back). KeyError(new)
        when taken, KeyError(old) when missing."""
        def _m(ctrs):
            if new in ctrs:
                raise KeyError(new)
            if old not in ctrs:
                raise KeyError(old)
            renamed = dict(ctrs.pop(old))
            renamed["name"] = new
            ctrs[new] = renamed
            return renamed
        return self.update(_m)

    def remove(self, name: str):
        def _m(ctrs):
            ctrs.pop(name, None)
        self.update(_m)
