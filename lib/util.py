"""Shared low-level helpers: atomic writes, polling, tree copy/size, tail reads.

Used by runtime/store/build/net and the CLI/serve adapters so these patterns
exist exactly once.
"""

import os
import shlex
import shutil
import subprocess
import threading
import time
import uuid


def _unique_tmp(path: str) -> str:
    return f"{path}.tmp.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}"


def atomic_write_bytes(path: str, data: bytes):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = _unique_tmp(path)
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_write_json(path: str, obj, indent=None):
    import json
    atomic_write_bytes(path, json.dumps(obj, indent=indent).encode())


def wait_until(predicate, timeout: float, interval: float = 0.1) -> bool:
    """Poll predicate() until truthy or timeout (monotonic clock)."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            if predicate():
                return True
        except Exception:
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval)


def shq(value) -> str:
    """Quote one shell word (paths/names embedded in generated scripts)."""
    return shlex.quote(str(value))


def overlay_opts(lower: str, upper: str, work: str) -> str:
    return f"lowerdir={lower},upperdir={upper},workdir={work},userxattr"


def copy_tree_fast(src: str, dst: str):
    """Copy a tree, preferring reflink (CoW, safe for later in-place edits)
    via `cp -a --reflink=auto`; fall back to shutil.copytree."""
    os.makedirs(dst, exist_ok=True)
    cp = shutil.which("cp")
    if cp:
        try:
            r = subprocess.run([cp, "-a", "--reflink=auto", src + "/.", dst + "/"],
                               capture_output=True)
            if r.returncode == 0:
                return
        except OSError:
            pass
    shutil.copytree(src, dst, symlinks=True, dirs_exist_ok=True)


def dir_size(path: str) -> int:
    """Total apparent size of regular (non-symlink) files under path.

    Single scandir walk with one stat per entry (entry.stat with
    follow_symlinks=False). Apparent size, not disk blocks: values differ
    slightly from the old `du -sh` output (documented in contract)."""
    total = 0
    stack = [path]
    while stack:
        try:
            it = os.scandir(stack.pop())
        except OSError:
            continue
        with it:
            for entry in it:
                try:
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
                    elif entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
    return total


def human_size(n: int) -> str:
    """du -sh style human size (1024-based)."""
    if n < 1024:
        return f"{n}"
    size = float(n)
    for unit in ("K", "M", "G", "T"):
        size /= 1024.0
        if size < 1024 or unit == "T":
            return f"{size:.1f}{unit}" if size < 10 else f"{int(round(size))}{unit}"
    return str(n)


def read_tail_lines(path: str, n: int, chunk: int = 65536) -> list:
    """Return the last n lines (keepends) reading backwards from EOF in
    chunks, instead of loading the whole file. Binary-safe-ish: decoded
    with errors='replace' per line by callers via .decode on bytes here we
    return str lines matching open(errors='replace') behaviour."""
    if n <= 0:
        return []
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        end = f.tell()
        if end == 0:
            return []
        pos = end
        buf = b""
        newlines = 0
        # Need n lines: count n newlines from the end (a trailing newline
        # terminates the last line and does not start a new one)
        while pos > 0 and newlines <= n:
            step = min(chunk, pos)
            pos -= step
            f.seek(pos)
            block = f.read(step)
            buf = block + buf
            newlines = buf.count(b"\n")
            if pos == 0:
                break
        lines = buf.decode("utf-8", "replace").splitlines(keepends=True)
        # If the block started mid-line, first fragment is partial — but
        # only when we stopped early (pos>0); drop it
        if pos > 0 and lines:
            lines = lines[1:]
        return lines[-n:]
