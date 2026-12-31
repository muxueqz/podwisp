#!/usr/bin/env python3
"""podwisp — a lightweight container engine, Podman/Docker CLI subset.

Daemonless; pluggable runtime layer (any OCI runtime, crun by default).
"""

import argparse
import json
import os
import socket
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from lib import engine  # noqa: E402
from lib.cliutil import COMMAND_HELP, COMMAND_USAGE, GROUP_SUBCOMMANDS, \
    _for_each_name, _normalize_signal, _opt, _parse_simple_flags, \
    _parse_timeout, die, die_error, die_usage, group_sub, no_such_container, \
    print_group_help, rel_time  # noqa: E402
from lib.config import DEFAULT_CONFIG, load_config, resolve_run_root  # noqa: E402
from lib.commands.auth import _authfile_path, _read_authfile, _write_authfile, \
    cmd_login, cmd_logout, cmd_search  # noqa: E402,F401
from lib.commands.network import cmd_network, cmd_passthrough, cmd_system, \
    cmd_volume  # noqa: E402,F401
from lib.commands.container import _container_id, _port_bindings, _ps_status, \
    _resolve_container_path, _rfc3339, _tmpl_eval, cmd_container, cmd_cp, \
    cmd_exec, cmd_inspect, cmd_kill, cmd_logs, cmd_port, cmd_ps, cmd_rename, \
    cmd_restart, cmd_rm, cmd_run, cmd_start, cmd_stop, cmd_top, cmd_wait, \
    _parse_network_opts, parse_mount, parse_mount_string, parse_run_args  # noqa: E402,F401
from lib.net import NetworkError  # noqa: E402
from lib.util import dir_size, human_size, read_tail_lines, shq, wait_until
from lib.runtime import ContainerRuntime, NoSuchContainerError, \
    RuntimeError_, no_such_container_msg  # noqa: E402
from lib.store import RegistryError, Store  # noqa: E402
VERSION = "0.1.0"









# ---------- Subcommand implementations ----------

def cmd_pull(rt: ContainerRuntime, store: Store, args):
    for img in args.rest:
        img_id = store.resolve(img)
        print(f"Resolved {img} -> {img_id[:12]}")
































def cmd_images(rt: ContainerRuntime, store: Store, args):
    opts, _pos = _parse_simple_flags(
        "images", args.rest or [], value_opts=("format",),
        bool_opts=("q", "quiet"))
    fmt = _opt(opts, "format")
    quiet = bool(_opt(opts, "q", "quiet"))
    def parse_ref_display(fn):
        """ref filename -> (repository, tag display).

        The filename = the original ref with "/" replaced by "_" (the slash
        info is lost): digest refs split at "@" first; the tag splits at the
        last ":"; "/" is restored only when the first segment looks like a
        registry (contains "." or ":") so refs like speaking-app_api whose
        name contains "_" are not mis-split. Digests are truncated in the
        TAG column.
        """
        body, at, digest = fn.partition("@")
        repo_file, sep, tag = body.rpartition(":")
        if not sep:
            repo_file, tag = body, ""
        first = repo_file.split("_", 1)[0]
        repo = repo_file.replace("_", "/") \
            if ("." in first or ":" in first) else repo_file
        if at:
            tag = "@" + digest[:19]
        return repo, tag

    def parse_orig_ref(ref):
        body, at, digest = ref.partition("@")
        repo, sep, tag = body.rpartition(":")
        if not sep or "/" in tag:
            repo, tag = body, ""
        if at:
            tag = "@" + digest[:19]
        return repo, tag

    rows = []
    size_cache = {}  # img_id -> human size: multiple refs share one walk, no du subprocess
    detailed = store.list_refs_detailed() \
        if hasattr(store, "list_refs_detailed") else None
    entries = ([{"filename": e["filename"], "image_id": e["image_id"],
                 "ref": e["ref"], "indexed": e["indexed"]} for e in detailed]
               if detailed is not None else
               [{"filename": fn, "image_id": iid, "ref": fn, "indexed": False}
                for fn, iid in store.list_refs().items()])
    for entry in entries:
        fn, full_id = entry["filename"], entry["image_id"]
        img_id = full_id.replace("sha256:", "")
        repo, tag = parse_orig_ref(entry["ref"]) if entry["indexed"] \
            else parse_ref_display(fn)
        img_dir = store.image_dir("sha256:" + img_id)
        try:
            created = rel_time(os.stat(os.path.join(img_dir, "rootfs")).st_mtime)
        except OSError:
            created = "-"
        if quiet:
            size = "-"
        else:
            if img_id not in size_cache:
                size_cache[img_id] = human_size(dir_size(img_dir)) \
                    if os.path.isdir(img_dir) else "-"
            size = size_cache[img_id]
        rows.append({"Repository": repo, "Tag": tag, "ID": img_id[:12],
                     "Created": created, "Size": size, "IDFull": img_id})
    if quiet:
        for r in rows:
            print(r["IDFull"])
        return 0
    if fmt == "json":
        print(json.dumps([{k: r[k] for k in
                           ("IDFull", "Repository", "Tag", "Created", "Size")}
                          for r in rows]))
        return 0
    if fmt:
        print("\n".join(engine.render_template(fmt, r) for r in rows))
        return 0
    headers = ("REPOSITORY", "TAG", "IMAGE ID", "CREATED", "SIZE")
    keys = ("Repository", "Tag", "ID", "Created", "Size")
    widths = [max([len(h)] + [len(str(r[k])) for r in rows])
              for h, k in zip(headers, keys)]
    print("  ".join(h.ljust(w) for h, w in zip(headers, widths)))
    for r in rows:
        print("  ".join(str(r[k]).ljust(w)
                        for k, w in zip(keys, widths)).rstrip())


def cmd_rmi(rt: ContainerRuntime, store: Store, args):
    """podman rmi subset: untag refs, delete image dir when last ref.

    -f allows removing an image occupied by non-running containers; running
    containers' overlay lowerdir points straight into the image rootfs, so
    removal is refused even with -f (protects the running stack). blobs/ is
    the shared layer pool and is kept on image deletion.
    """
    import shutil as _shutil
    opts, refs = _parse_simple_flags(
        "rmi", args.rest or [], bool_opts=("f", "force", "a", "all"))
    force = bool(_opt(opts, "f", "force"))
    all_ = bool(_opt(opts, "a", "all"))

    used = {}
    for cname, meta in rt.list().items():
        used.setdefault(meta.get("image"), []).append(cname)
    # Defense: containers.json can drift from the real running state (e.g.
    # wiped externally); each bundle's meta.json records the container's
    # image — include it in the in-use table too
    if os.path.isdir(rt.bundles):
        for fname in os.listdir(rt.bundles):
            mpath = os.path.join(rt.bundles, fname, "meta.json")
            if not os.path.isfile(mpath):
                continue
            try:
                with open(mpath) as f:
                    bmeta = json.load(f)
                used.setdefault(bmeta.get("image"), []).append(fname)
            except (OSError, ValueError):
                pass

    ref_targets = store.list_refs

    def check_not_in_use(img_id):
        """podman semantics: a failed rmi changes no state; validate before
        any untag."""
        using = sorted(set(used.get(img_id) or []))
        running = [c for c in using if rt.status(c) == "running"]
        if running:
            die_error(f"image used by running container(s): {', '.join(running)}", code=1)
        if using and not force:
            die_error(f"image used by container(s): {', '.join(using)}", code=1)

    def remove_image(img_id):
        img_dir = store.image_dir(img_id)
        if os.path.isdir(img_dir):
            _shutil.rmtree(img_dir)
            print(f"Deleted: {img_id}")

    if all_ and not refs:
        refs = list(ref_targets().keys())
        if not refs:
            die("no images to remove")
    for ref in refs:
        ref_file = store.ref_path(ref)
        if os.path.isfile(ref_file):
            with open(ref_file) as f:
                img_id = f.read().strip()
        else:
            hexpart = ref.removeprefix("sha256:").lower()
            if len(hexpart) != 64 or \
                    not all(c in "0123456789abcdef" for c in hexpart):
                die_error(f"{ref}: image not known", code=1)
            img_id = "sha256:" + hexpart
        check_not_in_use(img_id)
        # The id form (rmi <id>) untags all remaining refs together; the tag
        # form deletes the image dir only when no other ref points at the id
        if os.path.isfile(ref_file):
            store.delete_ref_file(os.path.basename(ref_file))
            print(f"Untagged: {ref}")
        for fn, iid in list(ref_targets().items()):
            if iid == img_id:
                store.delete_ref_file(fn)
                print(f"Untagged: {fn}")
        remove_image(img_id)
    return 0


def cmd_image(rt: ContainerRuntime, store: Store, args):
    sub = group_sub(args)
    rest = (args.rest or [])[1:]
    if sub == "ls":
        cmd_images(rt, store, argparse.Namespace(command="images", rest=rest))
    elif sub == "rm":
        cmd_rmi(rt, store, argparse.Namespace(command="rmi", rest=rest))
    return 0
























def cmd_version(rt: ContainerRuntime, store: Store, args):
    """podman version subset: plain text plus a small --format subset."""
    opts, _pos = _parse_simple_flags(
        "version", args.rest or [], value_opts=("f", "format"))
    fmt = _opt(opts, "f", "format")
    if fmt == "json":
        info = {"Client": {"Version": VERSION, "APIVersion": "1.40.0"},
                "Server": {"Version": VERSION, "APIVersion": "1.40.0"}}
        print(json.dumps(info, indent=2))
        return 0
    if fmt and "{{" in fmt:
        print(_tmpl_eval(fmt, {"Client": {"Version": VERSION},
                               "Server": {"Version": VERSION}}))
        return 0
    print(f"podwisp version {VERSION}")
    return 0


# pod/network/volume subcommands probed by podman-compose: accepted and ignored




def cmd_build(rt: ContainerRuntime, store: Store, args):
    from lib.build import PythonBuilder, BuildError
    rest = args.rest
    tag, dockerfile, context, target = None, None, None, None
    build_args = {}
    i = 0
    while i < len(rest):
        a = rest[i]
        if a in ("-t", "--tag"):
            i += 1
            tag = rest[i]
        elif a.startswith("--tag="):
            tag = a.split("=", 1)[1]
        elif a in ("-f", "--file"):
            i += 1
            dockerfile = rest[i]
        elif a.startswith("--file="):
            dockerfile = a.split("=", 1)[1]
        elif a == "--build-arg":
            i += 1
            kv = rest[i]
            if "=" in kv:
                k, _, v = kv.partition("=")
                build_args[k] = v
            else:
                build_args[kv] = os.environ.get(kv, "")
        elif a.startswith("--build-arg="):
            kv = a.split("=", 1)[1]
            if "=" in kv:
                k, _, v = kv.partition("=")
                build_args[k] = v
            else:
                build_args[kv] = os.environ.get(kv, "")
        elif a == "--target" or a.startswith("--target="):
            # multi-stage target: build only the requested stage
            if a == "--target":
                i += 1
                target = rest[i]
            else:
                target = a.split("=", 1)[1]
        elif context is None and not a.startswith("-"):
            context = a
        i += 1
    if not context:
        die_error("no context directory and no Containerfile specified")
    if not os.path.isdir(context):
        die_error(f'context must be a directory: "{context}"')
    dockerfile = dockerfile or os.path.join(context, "Dockerfile")
    builder = PythonBuilder(rt, store)
    try:
        img_id = builder.build(context, dockerfile, tag, target=target,
                               build_args=build_args)
        print(img_id)
        if tag:
            print(f"Successfully tagged {tag}")
    except BuildError as e:
        die(str(e))
    return 0




def cmd_tag(rt: ContainerRuntime, store: Store, args):
    """podman tag: add references to an existing image."""
    _opts, refs = _parse_simple_flags("tag", args.rest or [])
    if len(refs) < 2:
        die_usage("tag", "tag <image> <new-ref>...")
    src = refs[0]
    ref_file = store.ref_path(src)
    if os.path.isfile(ref_file):
        img_id = store.read_ref_file(ref_file)
    else:
        hexpart = src.removeprefix("sha256:").lower()
        img_dir = os.path.join(store.images,
                               ("sha256:" + hexpart).replace(":", "_"))
        if len(hexpart) == 64 and \
                all(c in "0123456789abcdef" for c in hexpart) and \
                os.path.isdir(img_dir):
            img_id = "sha256:" + hexpart
        else:
            die_error(f"failed to find image {src}: {src}: image not known")
    for new in refs[1:]:
        store.write_ref(new, img_id)
    return 0
























# Command table: unified signature (rt, store, args) -> int
# ---------- Image save/load/export/import/commit + registry auth ----------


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


def cmd_export(rt: ContainerRuntime, store: Store, args):
    """podman export: write a container's rootfs as a tarball."""
    out, ctr = None, None
    rest = args.rest or []
    i = 0
    while i < len(rest):
        a = rest[i]
        if a in ("-o", "--output"):
            i += 1
            out = rest[i]
        elif a.startswith("--output="):
            out = a.split("=", 1)[1]
        elif not a.startswith("-") and ctr is None:
            ctr = a
        i += 1
    if not out or not ctr:
        die_usage("export", "export -o <file> <container>")
    meta = rt.get(ctr)
    if not meta:
        no_such_container(ctr)
    _overlay_tar(rt, store, meta, os.path.join(rt.bundles, ctr), out)
    return 0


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
    out, images = None, []
    rest = args.rest or []
    i = 0
    while i < len(rest):
        a = rest[i]
        if a in ("-o", "--output"):
            i += 1
            out = rest[i]
        elif a.startswith("--output="):
            out = a.split("=", 1)[1]
        elif a in ("-f", "--format"):
            i += 1  # docker-archive is the only supported format
        elif not a.startswith("-"):
            images.append(a)
        i += 1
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
    # mount), then apply it into a temp rootfs for the new image.
    bundle = os.path.join(rt.bundles, ctr)
    tmp_tar = os.path.join(bundle, "commit-layer.tar")
    _overlay_tar(rt, store, meta, bundle, tmp_tar)
    _h = hashlib.sha256()
    with open(tmp_tar, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            _h.update(chunk)
    layer_hex = _h.hexdigest()
    inner = {}
    if meta.get("image"):
        try:
            inner = store.image_config(meta["image"]).get("config") or {}
        except OSError:
            inner = {}
    cfg = _docker_config(inner, ["sha256:" + layer_hex])
    def _apply(rootfs):
        with open(tmp_tar, "rb") as f:
            store._apply_tar_stream(f, rootfs)

    try:
        img_id = store.create_image_from_tar(_apply, cfg)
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














COMMANDS = {
    "pull": cmd_pull,
    "run": cmd_run,
    "create": lambda rt, store, args: cmd_run(rt, store, args, create_only=True),
    "start": cmd_start,
    "stop": cmd_stop,
    "rm": cmd_rm,
    "kill": cmd_kill,
    "exec": cmd_exec,
    "ps": cmd_ps,
    "inspect": cmd_inspect,
    "logs": cmd_logs,
    "wait": cmd_wait,
    "images": cmd_images,
    "rmi": cmd_rmi,
    "image": cmd_image,
    "tag": cmd_tag,
    "restart": cmd_restart,
    "port": cmd_port,
    "container": cmd_container,
    "rename": cmd_rename,
    "cp": cmd_cp,
    "top": cmd_top,
    "system": cmd_system,
    "version": cmd_version,
    "build": cmd_build,
    "pod": cmd_passthrough,
    "network": cmd_network,
    "volume": cmd_volume,
    "secret": cmd_passthrough,
    "save": cmd_save,
    "load": cmd_load,
    "export": cmd_export,
    "import": cmd_import,
    "commit": cmd_commit,
    "search": cmd_search,
    "login": cmd_login,
    "logout": cmd_logout,
}

# Subcommand help: one-line description + usage template

# Usage templates for each command (the "rest" arguments)
# serve is a long-running command, handled directly in main (not via the table)



def print_overview():
    """Grouped overview of all subcommands (shown when no command is given)."""
    groups = [
        ("Container lifecycle",
         ["run", "create", "start", "stop", "rm", "kill", "exec"]),
        ("Images", ["pull", "images", "build"]),
        ("Queries", ["ps", "inspect", "wait", "version"]),
        ("Service", ["serve"]),
        ("Compat placeholders", ["pod", "network", "volume", "secret"]),
    ]
    print("podwisp — lightweight daemonless container engine "
          "(Podman CLI subset, works with podman-compose)")
    print(f"\nUsage: podwisp <command> [args...]\n")
    for title, cmds in groups:
        print(f"{title}:")
        for c in cmds:
            print(f"  {c:<10} {COMMAND_HELP[c]}")
    print(f"\nExamples:\n"
          f"  podwisp run --rm alpine:latest echo hello\n"
          f"  podwisp run -d --name web --network=host -p 8080:80 alpine:latest sleep 60\n"
          f"  podwisp exec web node --version\n"
          f"  podwisp build -t myapp:latest ./ctx\n"
          f"  podwisp serve /tmp/podwisp.sock\n"
          f"\nPer-command details: podwisp <command> --help")


def print_command_help(cmd: str):
    print(f"Usage: podwisp {COMMAND_USAGE[cmd]}")
    print(f"\n{COMMAND_HELP[cmd]}")


class _Lazy:
    """Construct the real object on first attribute access. Commands that
    never touch the runtime (version/pull/images/help) then skip the
    overlay probe subprocess entirely. Attributes set before realization
    are replayed onto the real object."""

    def __init__(self, factory):
        object.__setattr__(self, "_factory", factory)
        object.__setattr__(self, "_real", None)
        object.__setattr__(self, "_pending", {})

    def _obj(self):
        if self._real is None:
            real = self._factory()
            for k, v in self._pending.items():
                setattr(real, k, v)
            object.__setattr__(self, "_real", real)
        return self._real

    def __getattr__(self, name):
        return getattr(self._obj(), name)

    def __setattr__(self, name, value):
        if name in ("_factory", "_real", "_pending"):
            object.__setattr__(self, name, value)
        elif self._real is None:
            self._pending[name] = value
        else:
            setattr(self._real, name, value)


def remote_request(socket_path: str, argv: list):
    """Forward the command to serve's /podwisp/cli endpoint.

    Returns (rc, stdout, stderr)."""
    import http.client
    import json as _json

    class _UnixConn(http.client.HTTPConnection):
        def __init__(self, path):
            super().__init__("localhost")
            self.unix_path = path

        def connect(self):
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.connect(self.unix_path)

    conn = _UnixConn(socket_path)
    try:
        body = _json.dumps({"argv": argv})
        conn.request("POST", "/podwisp/cli", body=body,
                     headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        data = _json.loads(resp.read())
        return data.get("rc", 1), data.get("stdout", ""), data.get("stderr", "")
    finally:
        conn.close()


def run_handler(args, runtime=None, store=None, capture=False) -> int:
    """Command dispatch entry (also reused by serve's /podwisp/cli remote
    exec; serve passes its already-constructed runtime/store so remote
    calls skip config reload + object construction)."""
    cfg = load_config()
    if store is None:
        store = _Lazy(lambda: Store(cfg["store_root"]))
    if runtime is None:
        runtime = _Lazy(lambda: ContainerRuntime(cfg["runtime"], cfg["run_root"],
                                                 store._obj()))
    rt = runtime
    rt.capture_output = capture

    if args.command == "serve":
        from podwisp_serve import serve
        socket_path = args.rest[0] if args.rest else default_socket()
        serve(socket_path, cfg)
        return 0

    handler = COMMANDS.get(args.command)
    if handler is None:
        die(f"unknown command: {args.command} (see docs/contract.md)")
    try:
        return handler(rt, store, args)
    except NoSuchContainerError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 125
    except (RuntimeError_, RegistryError, NetworkError) as e:
        die(str(e))


def default_socket() -> str:
    """Default socket path for serve and the remote client."""
    return "/tmp/podwisp.sock"


def resolve_host(argv: list):
    """Client socket resolution: -H/--host > PODWISP_SOCKET > local exec.

    Returns (host, remaining argv). Only supported as a global option before
    the subcommand.
    """
    if len(argv) >= 2 and argv[0] in ("-H", "--host"):
        return argv[1], argv[2:]
    if argv and argv[0].startswith("--host="):
        return argv[0].split("=", 1)[1], argv[1:]
    return os.environ.get("PODWISP_SOCKET", ""), argv


def main():
    # Client mode: -H/--host must be intercepted before argparse (argparse
    # rejects unknown options)
    remote_host, argv = resolve_host(sys.argv[1:])
    sys.argv = [sys.argv[0], *argv]

    parser = argparse.ArgumentParser(prog="podwisp", add_help=False,
                                     description="A lightweight daemonless "
                                                 "container engine, Podman "
                                                 "CLI subset")
    parser.add_argument("-h", "--help", action="store_true",
                        help="Show help and all commands")
    parser.add_argument("--version", action="store_true")
    parser.add_argument("command", nargs="?", metavar="command",
                        help="podman-style subcommand (no args shows the "
                             "overview; use -H/--host or PODWISP_SOCKET "
                             "for remote)")
    parser.add_argument("rest", nargs=argparse.REMAINDER, metavar="args...")
    args = parser.parse_args()

    if args.version:
        print(f"podwisp version {VERSION}")
        return 0
    if not args.command or args.help:
        parser.print_help()
        print_overview()
        return 0

    # Subcommand-level help: podwisp <command> --help
    if "--help" in args.rest or "-h" in args.rest:
        if args.command in COMMAND_USAGE:
            print_command_help(args.command)
            return 0

    # Client mode: explicit -H/--host, or the PODWISP_SOCKET environment
    # variable; the serve command itself always runs locally
    if remote_host and args.command != "serve":
        rc, out, err = remote_request(remote_host,
                                      [args.command, *args.rest])
        sys.stdout.write(out)
        if err:
            sys.stderr.write(err)
        return rc

    return run_handler(args)


if __name__ == "__main__":
    sys.exit(main())
