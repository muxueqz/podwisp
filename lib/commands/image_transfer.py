"""Image transfer commands: save/load/export/import/commit + tar helpers."""

import argparse
import hashlib
import json
import os
import sys

from lib.cliutil import _opt, _parse_simple_flags, die, die_error, \
    die_usage, no_such_container
from lib.runtime import ContainerRuntime
from lib.store import Store
from lib.util import shq, wait_until


def _tar_rootfs(rootfs: str):
    """Tar a directory tree into a temp layer.tar.

    Returns (path, sha256_hex); the digest doubles as the OCI diff_id so
    docker-archive output stays verifiable on `podman load`."""
    import hashlib
    import tarfile
    import tempfile
    fd, tmp = tempfile.mkstemp(prefix="podwisp-layer-", suffix=".tar")

    class _HashingWriter:
        """File wrapper hashing every chunk tarfile writes, so the layer
        digest is computed in the same pass (no second read of the tar)."""

        def __init__(self, raw):
            self._raw = raw
            self._h = hashlib.sha256()

        def write(self, data):
            self._h.update(data)
            return self._raw.write(data)

        def tell(self):
            return self._raw.tell()

        def seek(self, *a):
            return self._raw.seek(*a)

        def flush(self):
            return self._raw.flush()

        def close(self):  # tarfile must not close the caller's file
            pass

        def __getattr__(self, name):
            return getattr(self._raw, name)

    with os.fdopen(fd, "wb") as raw:
        hw = _HashingWriter(raw)
        with tarfile.open(fileobj=hw, mode="w") as tf:
            for entry in sorted(os.listdir(rootfs)):
                tf.add(os.path.join(rootfs, entry), arcname=entry)
    return tmp, hw._h.hexdigest()


def _overlay_tar(rt: ContainerRuntime, store: Store, meta: dict,
                 bundle: str, out_tar: str):
    """Mount the container's overlay inside nsd and tar the merged rootfs to
    out_tar. The tar must run inside nsd's mount namespace — mounts created
    there are invisible to host-side processes. A done-marker file signals
    completion (the fifo runner is fire-and-forget)."""
    from lib import net
    script = os.path.join(bundle, "export-rootfs.sh")
    ovl = (f"lowerdir={store.image_dir(meta['image'])}/rootfs,"
           f"upperdir={bundle}/upper,workdir={bundle}/work,userxattr")
    merged = os.path.join(bundle, "rootfs")
    with open(script, "w") as f:
        f.write(f"mkdir -p {shq(merged)} {shq(bundle + '/upper')} {shq(bundle + '/work')}\n"
                f"mount -t overlay overlay -o {shq(ovl)} {shq(merged)}\n"
                f"tar -cf {shq(out_tar)} -C {shq(merged)} .\n"
                f"touch {shq(out_tar + '.done')}\n")
    try:
        os.unlink(out_tar + ".done")
    except OSError:
        pass
    net.run_in_nsd(rt.run_root, script, script + ".log")
    if wait_until(lambda: os.path.exists(out_tar + ".done"), 60, 0.2):
        return out_tar
    die_error(f"export: overlay tar timed out (see {script}.log)")


def _docker_config(inner: dict, diff_ids: list) -> dict:
    """Build an OCI image config with a flattened single-layer rootfs."""
    cfg = dict(inner)
    cfg["rootfs"] = {"type": "layers", "diff_ids": diff_ids}
    cfg["history"] = [{"created": cfg.get("created")
                       or "1970-01-01T00:00:00Z",
                       "created_by": "podwisp save/commit"}]
    return cfg


def cmd_save(rt: ContainerRuntime, store: Store, args):
    """podman save: write images to a docker-archive tarball."""
    import hashlib
    import io
    import re
    import tarfile
    opts, images = _parse_simple_flags(
        "save", args.rest or [], value_opts=("o", "output", "f", "format"))
    out = _opt(opts, "o", "output")
    if not out or not images:
        die_usage("save", "save -o <file> <image>...")
    entries = []
    with tarfile.open(out, "w") as tf:
        def add_bytes(name: str, data: bytes):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))

        for img in images:
            img_id = store.resolve(img)
            inner = store.image_config(img_id).get("config") or {}
            rootfs = os.path.join(store.image_dir(img_id), "rootfs")
            layer_path, layer_hex = _tar_rootfs(rootfs)
            cfg = _docker_config(inner, ["sha256:" + layer_hex])
            cfg_bytes = json.dumps(cfg, sort_keys=True).encode()
            conf_hex = hashlib.sha256(cfg_bytes).hexdigest()
            add_bytes(f"{conf_hex}.json", cfg_bytes)
            tf.add(layer_path, arcname=f"{conf_hex}/layer.tar")
            os.unlink(layer_path)
            tag = None if re.fullmatch(r"(sha256:)?[0-9a-f]{64}", img) else img
            entries.append({"Config": f"{conf_hex}.json",
                            "RepoTags": [tag] if tag else [],
                            "Layers": [f"{conf_hex}/layer.tar"]})
        add_bytes("manifest.json", json.dumps(entries).encode())
    return 0


def cmd_load(rt: ContainerRuntime, store: Store, args):
    """podman load: import images from a docker-archive tarball."""
    import shutil
    import tarfile
    import tempfile
    opts, pos = _parse_simple_flags(
        "load", args.rest or [], value_opts=("i", "input"))
    path = _opt(opts, "i", "input") or (pos[0] if pos else None)
    if not path:
        die_usage("load", "load -i <file>")
    loaded = []
    try:
        tf_obj = tarfile.open(path)
    except OSError as e:
        die_error(f"{e.filename or path}: {e.strerror or e}")
    except tarfile.TarError as e:
        die_error(str(e))
    with tf_obj as tf:
        try:
            manifest = json.load(tf.extractfile("manifest.json"))
        except KeyError:
            die_error("load: not a docker-archive (manifest.json missing)")
        for entry in manifest:
            cfg_inner = json.load(tf.extractfile(entry["Config"]))

            def _apply(rootfs, _entry=entry):
                for layer in _entry.get("Layers") or []:
                    lf = tf.extractfile(layer)
                    if lf is None:
                        die_error(f"load: layer {layer} missing in archive")
                    store._apply_tar_stream(lf, rootfs)

            img_id = store.create_image_from_tar(_apply, cfg_inner)
            tags = entry.get("RepoTags") or []
            for tag in tags:
                store.write_ref(tag, img_id)
            loaded.extend(tags or [img_id])
    print("Loaded image(s): " + ", ".join(loaded))
    return 0


def cmd_export(rt: ContainerRuntime, store: Store, args):
    """podman export: write a container's rootfs as a tarball."""
    opts, pos = _parse_simple_flags(
        "export", args.rest or [], value_opts=("o", "output"))
    out = _opt(opts, "o", "output")
    ctr = pos[0] if pos else None
    if not out or not ctr:
        die_usage("export", "export -o <file> <container>")
    meta = rt.get(ctr)
    if not meta:
        no_such_container(ctr)
    _overlay_tar(rt, store, meta, os.path.join(rt.bundles, ctr), out)
    return 0


def cmd_import(rt: ContainerRuntime, store: Store, args):
    """podman import: turn a rootfs tarball into an image."""
    import hashlib
    import shutil
    import tempfile
    _opts, pos = _parse_simple_flags(
        "import", args.rest or [], value_opts=("m", "message"))
    src = pos[0] if pos else None
    ref = pos[1] if len(pos) > 1 else None
    if not src:
        die_usage("import", "import <tarball> [<ref>]")
    _h = hashlib.sha256()
    with open(src, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            _h.update(chunk)
    layer_hex = _h.hexdigest()
    # Flat OCI config: Env lives at the top level (the store wraps it in
    # {"config": ...} at write time)
    cfg = {"architecture": "amd64", "os": "linux",
           "Env": ["PATH=/usr/local/sbin:/usr/local/bin:"
                   "/usr/sbin:/usr/bin:/sbin:/bin"],
           "rootfs": {"type": "layers", "diff_ids": ["sha256:" + layer_hex]},
           "history": [{"created": "1970-01-01T00:00:00Z",
                        "created_by": "podwisp import"}]}
    def _apply(rootfs):
        with open(src, "rb") as f:
            store._apply_tar_stream(f, rootfs)

    img_id = store.create_image_from_tar(_apply, cfg)
    if ref:
        store.write_ref(ref, img_id)
    print(img_id)
    return 0


def cmd_commit(rt: ContainerRuntime, store: Store, args):
    """podman commit: snapshot a container's current state as an image."""
    import hashlib
    import shutil
    import tempfile
    _opts, pos = _parse_simple_flags(
        "commit", args.rest or [], value_opts=("m", "message"))
    ctr = pos[0] if pos else None
    ref = pos[1] if len(pos) > 1 else None
    if not ctr:
        die_usage("commit", "commit <container> [<ref>]")
    meta = rt.get(ctr)
    if not meta:
        no_such_container(ctr)
    # Tar the merged rootfs inside nsd (host-side processes cannot see the
    # mount), then unpack it while hashing in a single pass (sha256 for the
    # OCI diff_id is computed from the same read that extracts the tar).
    bundle = os.path.join(rt.bundles, ctr)
    tmp_tar = os.path.join(bundle, "commit-layer.tar")
    _overlay_tar(rt, store, meta, bundle, tmp_tar)
    inner = {}
    if meta.get("image"):
        try:
            inner = store.image_config(meta["image"]).get("config") or {}
        except OSError:
            inner = {}
    cfg = _docker_config(inner, [])
    digest = {}

    class _HashingReader:
        def __init__(self, raw):
            self._raw = raw
            self._h = hashlib.sha256()

        def read(self, n=-1):
            data = self._raw.read(n)
            self._h.update(data)
            return data

        def hexdigest(self):
            return self._h.hexdigest()

        def __getattr__(self, name):
            return getattr(self._raw, name)

    def _apply(rootfs):
        with open(tmp_tar, "rb") as f:
            hr = _HashingReader(f)
            store._apply_tar_stream(hr, rootfs)
            digest["hex"] = hr.hexdigest()

    def _finalize(c):
        c = dict(c)
        c["rootfs"] = {"type": "layers",
                       "diff_ids": ["sha256:" + digest["hex"]]}
        return c

    try:
        img_id = store.create_image_from_tar(_apply, cfg,
                                             finalize_cfg=_finalize)
    finally:
        for _p in (tmp_tar, tmp_tar + ".done"):
            try:
                os.unlink(_p)
            except OSError:
                pass
    if ref:
        store.write_ref(ref, img_id)
        print(f"Successfully tagged {ref}")
    print(img_id)
    return 0

