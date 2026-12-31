"""Streaming tar decompression and OCI layer extraction (whiteouts)."""

import gzip
import os
import shutil
import sys

# Python 3.14+ stdlib ships zstd; older versions fall back to the optional package
try:
    from compression import zstd as _zstd  # noqa: N811
except ImportError:
    _zstd = None


def decompress_stream(fileobj, media_type: str):
    """Incremental decompression stream (gzip/zstd/none) — the tar
    reader pulls from it, so a whole decompressed layer is never
    materialised in memory."""
    if media_type.endswith("gzip"):
        return gzip.GzipFile(fileobj=fileobj)
    if media_type.endswith("zstd"):
        if _zstd is not None:
            return _zstd.ZstdFile(fileobj)
        import subprocess
        proc = subprocess.Popen(["zstd", "-d", "--stdout", "-q"],
                                stdin=fileobj, stdout=subprocess.PIPE)
        return proc.stdout
    return fileobj


def apply_tar_stream(stream, rootfs: str):
    """Streaming variant of _apply_tar (r|* mode): same whiteout and
    path-safety rules, sequential extraction."""
    import tarfile
    root_real = os.path.realpath(rootfs)
    with tarfile.open(fileobj=stream, mode="r|*") as tf:
        for m in tf:
            name = m.name
            base = os.path.basename(name)
            dirname = os.path.dirname(name)
            if base == ".wh..wh..opq":
                target = os.path.join(rootfs, dirname)
                if os.path.isdir(target):
                    for entry in os.listdir(target):
                        p = os.path.join(target, entry)
                        if os.path.isdir(p) and not os.path.islink(p):
                            shutil.rmtree(p, ignore_errors=True)
                        elif os.path.lexists(p):
                            os.remove(p)
                continue
            if base.startswith(".wh."):
                target = os.path.join(rootfs, dirname, base[4:])
                if os.path.isdir(target) and not os.path.islink(target):
                    shutil.rmtree(target, ignore_errors=True)
                elif os.path.lexists(target):
                    os.remove(target)
                continue
            dest = os.path.realpath(os.path.join(rootfs, name))
            if dest != root_real and not dest.startswith(root_real + os.sep):
                continue
            try:
                # tarfile in stream mode needs the member extracted
                # while iterating; filter='tar' as in _apply_tar
                tf.extract(m, rootfs, filter='tar')
            except (OSError, KeyError) as e:
                print(f"podwisp: layer extract skip {name}: {e}", file=sys.stderr)
