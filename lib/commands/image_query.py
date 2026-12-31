"""Image query/tag commands: pull/images/rmi/image/tag."""

import argparse
import json
import os

from lib import engine
from lib.cliutil import _opt, _parse_simple_flags, die, die_error, \
    die_usage, group_sub, rel_time
from lib.util import dir_size, human_size
from lib.runtime import ContainerRuntime
from lib.store import Store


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

