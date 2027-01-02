"""Local image store: blobs, image dirs, refs, staged commits, volumes.

Registry HTTP/auth/pull lives in lib.store.registry; reference parsing in
lib.store.reference; tar extraction in lib.store.tarstream.
"""

import copy
import hashlib
import json
import os
import shutil
import threading
import uuid

from lib.util import atomic_write_bytes, copy_tree_fast

from . import registry, tarstream
from .reference import Reference


class Store:
    def __init__(self, store_root: str):
        self.root = os.path.expanduser(store_root)
        registry.set_proxy(registry.get_proxy())
        self.blobs = os.path.join(self.root, "blobs", "sha256")
        self.images = os.path.join(self.root, "images")
        self.refs = os.path.join(self.root, "refs")
        for d in (self.blobs, self.images, self.refs):
            os.makedirs(d, exist_ok=True)
        # image_id -> ((path, mtime_ns, size), parsed config); hits return
        # deep copies (build mutates the cfg it gets), misses re-read.
        self._cfg_cache = {}
        self._cfg_lock = threading.Lock()


    def blob_path(self, digest: str) -> str:
        _, hex_ = digest.split(":", 1)
        return os.path.join(self.blobs, hex_)


    def _save_blob(self, data: bytes) -> str:
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        path = self.blob_path(digest)
        if not os.path.exists(path):
            tmp = path + ".tmp." + uuid.uuid4().hex
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, path)
        return digest


    def _unpack_layers(self, manifest: dict, ref: Reference, headers, rootfs: str):
        for layer in manifest["layers"]:
            digest = layer["digest"]
            media = layer.get("mediaType", "")
            path = self.blob_path(digest)
            with open(path, "rb") as f:
                stream = self._decompress_stream(f, media)
                try:
                    self._apply_tar_stream(stream, rootfs)
                finally:
                    close = getattr(stream, "close", None)
                    if close:
                        close()


    def image_dir(self, image_id: str) -> str:
        return os.path.join(self.images, image_id.replace(":", "_"))


    def image_config(self, image_id: str) -> dict:
        path = os.path.join(self.image_dir(image_id), "config.json")
        st = os.stat(path)  # FileNotFoundError propagates like open() did
        key = (path, st.st_mtime_ns, st.st_size)
        with self._cfg_lock:
            hit = self._cfg_cache.get(image_id)
            if hit is not None and hit[0] == key:
                return copy.deepcopy(hit[1])
        with open(path) as f:
            data = json.load(f)
        with self._cfg_lock:
            self._cfg_cache[image_id] = (key, copy.deepcopy(data))
        return data


    def ref_path(self, ref_str: str) -> str:
        """Canonical ref-file path (single definition of the '/'->'_' rule)."""
        return os.path.join(self.refs, ref_str.replace("/", "_"))


    def _refs_index_path(self) -> str:
        return os.path.join(self.refs, "index.json")


    def _refs_index(self) -> dict:
        try:
            with open(self._refs_index_path()) as f:
                idx = json.load(f)
            return idx if isinstance(idx, dict) else {}
        except (OSError, ValueError):
            return {}


    def write_ref(self, ref_str: str, img_id: str):
        atomic_write_bytes(self.ref_path(ref_str), img_id.encode())
        # filename -> original ref (the '/'
        # ->'_' filename mapping is lossy for names containing '_')
        idx = self._refs_index()
        fname = os.path.basename(self.ref_path(ref_str))
        if idx.get(fname) != ref_str:
            idx[fname] = ref_str
            atomic_write_bytes(self._refs_index_path(),
                               json.dumps(idx, sort_keys=True).encode())


    def delete_ref_file(self, filename: str):
        try:
            os.unlink(os.path.join(self.refs, filename))
        except OSError:
            pass
        idx = self._refs_index()
        if filename in idx:
            del idx[filename]
            atomic_write_bytes(self._refs_index_path(),
                               json.dumps(idx, sort_keys=True).encode())


    @staticmethod
    def _legacy_ref_display(fn: str) -> str:
        first = fn.split("_", 1)[0]
        return fn.replace("_", "/") if ("." in first or ":" in first) else fn


    def list_refs_detailed(self) -> list:
        """[{ref, filename, image_id, indexed}] — ref is the original
        reference when indexed, else the legacy heuristic reconstruction."""
        idx = self._refs_index()
        out = []
        for fn, img_id in self.list_refs().items():
            indexed = fn in idx
            out.append({"ref": idx.get(fn) or self._legacy_ref_display(fn),
                        "filename": fn, "image_id": img_id,
                        "indexed": indexed})
        return out


    def read_ref_file(self, path: str) -> str:
        with open(path) as f:
            return f.read().strip()


    def list_refs(self) -> dict:
        """{ref_filename: image_id} for every ref file."""
        out = {}
        if os.path.isdir(self.refs):
            for fn in sorted(os.listdir(self.refs)):
                if fn == "index.json":
                    continue
                path = os.path.join(self.refs, fn)
                if os.path.isfile(path):
                    out[fn] = self.read_ref_file(path)
        return out


    @staticmethod
    def image_id_for_cfg(cfg: dict) -> str:
        body = json.dumps(cfg, sort_keys=True).encode()
        return "sha256:" + hashlib.sha256(body).hexdigest()


    def _commit_tmp_image(self, tmp: str, img_dir: str, cfg: dict,
                          image_id: str) -> bool:
        """Atomically rename a staged image dir into place. Returns True
        when another process won the race (target rootfs already there)."""
        try:
            os.replace(tmp, img_dir)
        except OSError:
            if os.path.isdir(os.path.join(img_dir, "rootfs")):
                shutil.rmtree(tmp, ignore_errors=True)
                with self._cfg_lock:
                    self._cfg_cache.pop(image_id, None)
                return True
            raise
        cfg_path = os.path.join(img_dir, "config.json")
        try:
            st = os.stat(cfg_path)
            with self._cfg_lock:
                self._cfg_cache[image_id] = (
                    (cfg_path, st.st_mtime_ns, st.st_size),
                    {"config": copy.deepcopy(cfg)})
        except OSError:
            pass
        return False


    def _stage_image(self, tmp: str, cfg: dict):
        atomic_write_bytes(os.path.join(tmp, "config.json"),
                           json.dumps({"config": cfg}).encode())
        atomic_write_bytes(os.path.join(tmp, "manifest.json"),
                           b'{"podwispBuilt": true}')


    def create_image(self, rootfs_src: str, cfg: dict, image_id: str = None) -> str:
        """Commit a rootfs tree + OCI config as an internal image.

        Shared by build (_commit), load and commit: tmp dir with a unique
        suffix (thread-safe), reflink copy, wrapped {"config": cfg} shape.
        When image_id is None it is derived as sha256 of the config JSON.
        """
        if image_id is None:
            image_id = self.image_id_for_cfg(cfg)
        img_dir = self.image_dir(image_id)
        if os.path.isdir(os.path.join(img_dir, "rootfs")):
            return image_id
        tmp = img_dir + ".tmp." + uuid.uuid4().hex
        try:
            copy_tree_fast(rootfs_src, os.path.join(tmp, "rootfs"))
            self._stage_image(tmp, cfg)
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        self._commit_tmp_image(tmp, img_dir, cfg, image_id)
        return image_id


    def create_image_from_tar(self, apply_fn, cfg: dict,
                              image_id: str = None, finalize_cfg=None) -> str:
        """Like create_image but unpack via apply_fn(rootfs) directly into
        the staged image dir — no intermediate temp rootfs + copy.
        apply_fn is not called when the image already exists.

        finalize_cfg: optional callable(cfg) -> cfg run after apply_fn; when
        given, image_id is derived after finalization (needed when apply_fn
        computes a diff_id while consuming its input, e.g. commit's
        single-pass hashing tar reader)."""
        final_id_known = image_id is not None or finalize_cfg is None
        if final_id_known:
            if image_id is None:
                image_id = self.image_id_for_cfg(cfg)
            img_dir = self.image_dir(image_id)
            if os.path.isdir(os.path.join(img_dir, "rootfs")):
                return image_id
        tmp = os.path.join(self.images, ".tmp." + uuid.uuid4().hex)
        try:
            rootfs = os.path.join(tmp, "rootfs")
            os.makedirs(rootfs)
            apply_fn(rootfs)
            if finalize_cfg is not None:
                cfg = finalize_cfg(cfg)
            if not final_id_known:
                image_id = self.image_id_for_cfg(cfg)
                img_dir = self.image_dir(image_id)
                if os.path.isdir(os.path.join(img_dir, "rootfs")):
                    shutil.rmtree(tmp, ignore_errors=True)
                    return image_id
            self._stage_image(tmp, cfg)
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        self._commit_tmp_image(tmp, img_dir, cfg, image_id)
        return image_id


    def resolve(self, ref_str: str):
        """ref -> image_id; pulls from the registry when absent locally."""
        ref = Reference(ref_str)
        ref_file = self.ref_path(ref.original)
        if os.path.exists(ref_file):
            with open(ref_file) as f:
                img_id = f.read().strip()
            if os.path.isdir(os.path.join(self.images, img_id.replace(":", "_"), "rootfs")):
                return img_id
        return self.pull(ref_str)


    def volume_path(self, name: str) -> str:
        return os.path.join(self.root, "volumes", name)


    def _volume_labels_path(self) -> str:
        return os.path.join(self.root, "volume-labels.json")


    def _volume_labels_all(self) -> dict:
        try:
            with open(self._volume_labels_path()) as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}


    def volume_labels(self, name: str) -> dict:
        return dict(self._volume_labels_all().get(name) or {})


    def volume_create(self, name: str, labels: dict = None) -> str:
        """Create a named volume (idempotent). Returns its host path."""
        path = self.volume_path(name)
        os.makedirs(path, exist_ok=True)
        if labels:
            all_labels = self._volume_labels_all()
            merged = dict(all_labels.get(name) or {})
            merged.update(labels)
            all_labels[name] = merged
            from lib.util import atomic_write_json
            atomic_write_json(self._volume_labels_path(), all_labels, indent=2)
        return path


    def volume_ls(self) -> list:
        vdir = os.path.join(self.root, "volumes")
        if os.path.isdir(vdir):
            return sorted(n for n in os.listdir(vdir)
                          if not n.startswith("."))
        return []


    def volume_rm(self, name: str):
        shutil.rmtree(self.volume_path(name))
        all_labels = self._volume_labels_all()
        if name in all_labels:
            all_labels.pop(name, None)
            from lib.util import atomic_write_json
            atomic_write_json(self._volume_labels_path(), all_labels, indent=2)

    # ---------- Registry (delegates to lib.store.registry) ----------

    def _candidate_hosts(self, ref: Reference):
        return registry.candidate_hosts(ref)

    def _authfile_auth(self, base: str):
        return registry.authfile_auth(self.root, base)

    def _apply_bearer(self, error, ref: Reference, headers: dict) -> bool:
        return registry.apply_bearer(error, ref, headers)

    def _pull_manifest(self, ref: Reference):
        return registry.pull_manifest(self, ref)

    def _fetch_blob_to_path(self, ref: Reference, digest: str, headers, dest: str):
        return registry.fetch_blob_to_path(self, ref, digest, headers, dest)

    def pull(self, ref_str: str) -> str:
        return registry.pull_image(self, ref_str)

    @staticmethod
    def _decompress_stream(fileobj, media_type: str):
        return tarstream.decompress_stream(fileobj, media_type)

    def _apply_tar_stream(self, stream, rootfs: str):
        return tarstream.apply_tar_stream(stream, rootfs)

