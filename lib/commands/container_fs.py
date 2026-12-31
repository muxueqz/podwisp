"""Container filesystem commands: cp (and path mapping helpers)."""

import os
import shutil
import sys

from lib.cliutil import _parse_simple_flags, die, die_error, die_usage, \
    no_such_container
from lib.runtime import ContainerRuntime
from lib.store import Store


def _resolve_container_path(rt: ContainerRuntime, store: Store, name: str,
                            cpath: str, create: bool = False):
    """cp-specific: container path -> host path.

    Priority: bind-mount destination prefix (lands directly in the host
    source dir) > the upper writable layer (a running container's live
    changes) > the image rootfs (unmodified lower files). With create=True
    this is a cp-IN destination: prefer the mount, else create inside upper.
    """
    meta = rt.get(name)
    if not meta:
        no_such_container(name)
    rel = os.path.normpath(cpath.lstrip("/"))
    if rel in (".", "/"):
        rel = ""
    for m in meta.get("mounts", []):
        dest = m["destination"].strip("/")
        if rel == dest or (dest and rel.startswith(dest + "/")):
            sub = rel[len(dest):].lstrip("/")
            return os.path.join(m["source"], sub) if sub else m["source"]
    upper = os.path.join(rt.bundles, name, "upper")
    image_rootfs = store.image_dir(meta["image"]) + "/rootfs"
    if create:
        return os.path.join(upper, rel) if rel else upper
    for base in (upper, image_rootfs):
        host = os.path.join(base, rel) if rel else base
        if os.path.exists(host):
            return host
    return os.path.join(upper, rel) if rel else upper


def _copy_tree(src: str, dst: str):
    """podman cp semantics: when dst exists and is a directory, copy into
    dst/<basename>."""
    import shutil as _shutil
    target = dst
    if os.path.isdir(dst):
        target = os.path.join(dst, os.path.basename(src.rstrip("/")))
    if os.path.isdir(src):
        _shutil.copytree(src, target, symlinks=True, dirs_exist_ok=True)
    else:
        os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
        _shutil.copy2(src, target)


def cmd_cp(rt: ContainerRuntime, store: Store, args):
    rest = [a for a in args.rest if not (a.startswith("-") and a != "--")]
    if len(rest) != 2:
        die_usage("cp", "cp [container:]src [container:]dest")
    src, dest = rest

    def split(spec):
        name, sep, p = spec.partition(":")
        return (name, p) if sep else (None, spec)

    src_ctr, src_path = split(src)
    dst_ctr, dst_path = split(dest)
    if bool(src_ctr) == bool(dst_ctr):
        die_usage("cp", "exactly one of src/dest must be a container path "
                        "(format container:path)")
    if src_ctr:
        host_src = _resolve_container_path(rt, store, src_ctr, src_path)
        if not os.path.exists(host_src):
            die(f"no such file or directory: {src_path} (in {src_ctr})")
        _copy_tree(host_src, dst_path)
    else:
        if not os.path.exists(src_path):
            die(f"no such file or directory: {src_path}")
        _copy_tree(src_path, _resolve_container_path(rt, store, dst_ctr,
                                                     dst_path, create=True))
    return 0

