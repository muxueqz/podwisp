"""podwisp storage layer: OCI image pull and content-addressed storage.

Directory layout (store_root, default ~/.local/share/podwisp):
    blobs/sha256/<hex>          compressed blobs (manifest/config/layer as-is)
    images/<image_id>/rootfs    unpacked read-only rootfs (shared per image)
    images/<image_id>/config.json  OCI image config
    refs/<repo>:<tag>           text file containing the image_id
"""

import copy
import gzip
import hashlib
import http.client
import json
import os
import shutil
import platform
import sys
import threading
import urllib.error
import urllib.request

from lib.util import atomic_write_bytes, copy_tree_fast

# Python 3.14+ stdlib ships zstd; older versions fall back to the optional package
try:
    from compression import zstd as _zstd  # noqa: N811
except ImportError:
    _zstd = None

ACCEPT = ", ".join([
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.index.v1+json",
])


class RegistryError(Exception):
    pass


def _host_arch() -> str:
    return {"x86_64": "amd64", "amd64": "amd64",
            "aarch64": "arm64", "arm64": "arm64"}.get(
        platform.machine(), platform.machine())


def select_manifest_digest(manifest: dict, arch: str = None,
                           osname: str = "linux"):
    """Pick a manifest digest from an OCI index for this platform:
    exact os+arch, then arch, then os, then the first entry."""
    entries = manifest.get("manifests") or []
    if not entries:
        return None
    arch = arch or _host_arch()
    def plat(e):
        return e.get("platform") or {}
    for want_os, want_arch in ((osname, arch), (None, arch), (osname, None)):
        for e in entries:
            pl = plat(e)
            if want_os is not None and pl.get("os") != want_os:
                continue
            if want_arch is not None and pl.get("architecture") != want_arch:
                continue
            return e.get("digest")
    return entries[0].get("digest")


def _http(url, headers=None, data=None, method=None, timeout=30):
    req = urllib.request.Request(url, headers=headers or {}, data=data, method=method)
    if _PROXY_OPENER:
        return _PROXY_OPENER.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


# Configurable proxy: config.toml proxy field / PODWISP_PROXY / https_proxy
_PROXY_OPENER = None


def set_proxy(proxy: str):
    """Install the configured proxy opener, or clear it (None) when no
    proxy is configured so urllib falls back to its default behaviour."""
    global _PROXY_OPENER
    if proxy:
        _PROXY_OPENER = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        )
    else:
        _PROXY_OPENER = None


def get_proxy() -> str:
    from lib.config import proxy_setting
    return proxy_setting()


class Reference:
    """Parse an image reference -> (repo, tag_or_digest)"""

    def __init__(self, ref: str):
        self.original = ref
        repo = ref
        tag = "latest"
        digest = None
        if "@" in ref:
            repo, digest = ref.split("@", 1)
            # repo:tag@digest — digest wins; the tag must be stripped from
            # the repo segment or the manifest path keeps a colon (404)
            if ":" in repo and "/" not in repo.rsplit(":", 1)[1]:
                repo, tag = repo.rsplit(":", 1)
        elif ":" in ref and "/" not in ref.rsplit(":", 1)[1]:
            repo, tag = ref.rsplit(":", 1)
        # registry normalization
        first = repo.split("/")[0]
        if "/" not in repo or ("." not in first and ":" not in first):
            # docker.io shorthand
            if "/" not in repo:
                repo = f"library/{repo}"
            self.registry = "index.docker.io"
            self.repo = f"docker.io/{repo}"
        else:
            self.registry = first
            self.repo = repo[len(first) + 1:]
        self.tag = tag
        self.digest = digest
        if self.registry == "docker.io":
            self.registry = "index.docker.io"

    @property
    def repo_api(self):
        # the registry v2 API path does not carry the docker.io/ prefix
        return self.repo[len("docker.io/"):] if self.repo.startswith("docker.io/") else self.repo

    def auth_scope(self):
        # registry-1.docker.io is the canonical API host for docker.io
        host = "registry-1.docker.io" if self.registry == "index.docker.io" else self.registry
        return f"https://{host}", f"repository:{self.repo_api}"

    def short(self):
        return self.original


class Store:
    def __init__(self, store_root: str):
        self.root = os.path.expanduser(store_root)
        set_proxy(get_proxy())
        self.blobs = os.path.join(self.root, "blobs", "sha256")
        self.images = os.path.join(self.root, "images")
        self.refs = os.path.join(self.root, "refs")
        for d in (self.blobs, self.images, self.refs):
            os.makedirs(d, exist_ok=True)
        # image_id -> ((path, mtime_ns, size), parsed config); hits return
        # deep copies (build mutates the cfg it gets), misses re-read.
        self._cfg_cache = {}
        self._cfg_lock = threading.Lock()

    # ---------- Blob helpers ----------

    def blob_path(self, digest: str) -> str:
        _, hex_ = digest.split(":", 1)
        return os.path.join(self.blobs, hex_)

    def _save_blob(self, data: bytes) -> str:
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        path = self.blob_path(digest)
        if not os.path.exists(path):
            import uuid
            tmp = path + ".tmp." + uuid.uuid4().hex
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, path)
        return digest

    # ---------- Registry pull ----------

    def _candidate_hosts(self, ref: Reference):
        """Direct registry connection (docker.io goes to registry.docker.io, via proxy)."""
        base, _ = ref.auth_scope()
        return [base]

    def _authfile_auth(self, base: str):
        """Basic auth value from the login authfile for this registry
        base URL (keys matched as substrings), or None."""
        af = os.environ.get("PODWISP_AUTHFILE") or os.path.join(
            self.root, "auth.json")
        try:
            with open(af) as f:
                auths = (json.load(f).get("auths") or {})
        except (OSError, ValueError):
            auths = {}
        for host, ent in auths.items():
            if host in base and ent.get("auth"):
                return "Basic " + ent["auth"]
        return None

    def _apply_bearer(self, error, ref: Reference, headers: dict) -> bool:
        """Given a 401 HTTPError, fetch a Bearer token per its
        WWW-Authenticate challenge and set Authorization."""
        import re
        www = error.headers.get("WWW-Authenticate", "") \
            if getattr(error, "headers", None) else ""
        m_realm = re.search(r'realm="([^"]+)"', www)
        m_service = re.search(r'service="([^"]+)"', www)
        realm = m_realm.group(1) if m_realm else "https://auth.docker.io/token"
        service = m_service.group(1) if m_service else "registry.docker.io"
        scope = f"repository:{ref.repo_api}:pull"
        tok_url = f"{realm}?service={service}&scope={scope}"
        try:
            with _http(tok_url) as r:
                token = json.load(r).get("token")
        except (urllib.error.URLError, ValueError):
            return False
        if not token:
            return False
        headers["Authorization"] = "Bearer " + token
        return True

    def _pull_manifest(self, ref: Reference):
        """Fetch the manifest: one direct request first (authfile Basic
        when available), a single Bearer-token retry on 401 — no more
        throwaway manifests/latest probe request. Network errors retry
        up to 3 attempts per host."""
        import time
        last_err = None
        for base in self._candidate_hosts(ref):
            headers = {"Accept": ACCEPT}
            basic = self._authfile_auth(base)
            if basic:
                headers["Authorization"] = basic
            url = f"{base}/v2/{ref.repo_api}/manifests/{ref.digest or ref.tag}"
            attempt = 0
            bearer_tried = False
            while attempt < 3:
                try:
                    with _http(url, headers) as r:
                        data = r.read()
                        ctypes = r.headers.get("Content-Type", "")
                    return data, ctypes, headers, base
                except urllib.error.HTTPError as e:
                    if e.code == 401 and not basic and not bearer_tried:
                        bearer_tried = True
                        if self._apply_bearer(e, ref, headers):
                            continue  # immediate retry, does not burn an attempt
                    last_err = e
                    attempt += 1
                    if attempt < 3:
                        time.sleep(attempt)
                except (OSError, http.client.HTTPException) as e:
                    last_err = e
                    attempt += 1
                    if attempt < 3:
                        time.sleep(attempt)
        raise RegistryError(f"pull manifest {ref.original}: all hosts failed ({last_err})")

    def _fetch_blob_to_path(self, ref: Reference, digest: str, headers, dest: str):
        """Stream a blob to dest.tmp.<uuid> while hashing; os.replace on
        verified digest. Bounded memory regardless of layer size."""
        import time
        import uuid
        h = dict(headers)
        h["Accept"] = ACCEPT
        _, expect_hex = digest.split(":", 1)
        last_err = None
        for attempt in range(3):
            last_err = None
            tmp = dest + ".tmp." + uuid.uuid4().hex
            try:
                sha = hashlib.sha256()
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                for base in self._candidate_hosts(ref):
                    url = f"{base}/v2/{ref.repo_api}/blobs/{digest}"
                    with _http(url, h) as r, open(tmp, "wb") as f:
                        while True:
                            chunk = r.read(1 << 20)
                            if not chunk:
                                break
                            sha.update(chunk)
                            f.write(chunk)
                    if sha.hexdigest() != expect_hex:
                        raise RegistryError(f"digest mismatch for {digest}")
                    os.replace(tmp, dest)
                    return
            except (OSError, http.client.HTTPException, RegistryError) as e:
                last_err = e
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                if isinstance(e, RegistryError) and "digest mismatch" in str(e):
                    pass  # retry the transfer below
            time.sleep(1 + attempt)
        raise RegistryError(f"fetch blob {digest}: all hosts failed ({last_err})")

    def pull(self, ref_str: str) -> str:
        """Pull an image and return its image_id (config digest).
        Skips the download when already present."""
        ref = Reference(ref_str)
        # Reuse an existing ref record when the image is present
        ref_file = self.ref_path(ref.original)
        if ref.digest is None and os.path.exists(ref_file):
            with open(ref_file) as f:
                img_id = f.read().strip()
            if os.path.isdir(os.path.join(self.images, img_id.replace(":", "_"), "rootfs")):
                return img_id

        manifest_data, ctype, headers, _ = self._pull_manifest(ref)
        man_digest = self._save_blob(manifest_data)

        manifest = json.loads(manifest_data)
        mtype = manifest.get("mediaType", ctype)
        if "index" in mtype or "manifest.list" in mtype:
            # Multi-arch index: take the first manifest (platform selection
            # can be added later)
            if not manifest.get("manifests"):
                raise RegistryError(f"empty index for {ref.original}")
            ref.digest = select_manifest_digest(manifest)
            manifest_data, ctype, headers, _ = self._pull_manifest(ref)
            self._save_blob(manifest_data)
            manifest = json.loads(manifest_data)

        config_digest = manifest["config"]["digest"]
        config_blob = self.blob_path(config_digest)
        if not os.path.exists(config_blob):
            self._fetch_blob_to_path(ref, config_digest, headers, config_blob)
        img_id = config_digest

        for layer in manifest["layers"]:
            digest = layer["digest"]
            path = self.blob_path(digest)
            if not os.path.exists(path):
                self._fetch_blob_to_path(ref, digest, headers, path)

        img_dir = os.path.join(self.images, img_id.replace(":", "_"))
        if not os.path.isdir(os.path.join(img_dir, "rootfs")):
            os.makedirs(img_dir, exist_ok=True)
            # chunked copy blob -> config.json (no hardlink: a later
            # config.json rewrite must not truncate the shared blob)
            with open(config_blob, "rb") as srcf, \
                    open(os.path.join(img_dir, "config.json"), "wb") as f:
                shutil.copyfileobj(srcf, f, 1 << 20)
            with open(os.path.join(img_dir, "manifest.json"), "w") as f:
                json.dump(manifest, f)
            rootfs = os.path.join(img_dir, "rootfs")
            os.makedirs(rootfs)
            self._unpack_layers(manifest, ref, headers, rootfs)

        self.write_ref(ref.original, img_id)
        return img_id

    # ---------- Unpack (whiteout handling) ----------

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

    @staticmethod
    def _decompress_stream(fileobj, media_type: str):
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

    def _apply_tar_stream(self, stream, rootfs: str):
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

    # ---------- Queries ----------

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
        import uuid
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
        import uuid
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

    # ---------- Named volumes ----------

    def volume_path(self, name: str) -> str:
        return os.path.join(self.root, "volumes", name)

    def volume_create(self, name: str) -> str:
        """Create a named volume (idempotent). Returns its host path."""
        path = self.volume_path(name)
        os.makedirs(path, exist_ok=True)
        return path

    def volume_ls(self) -> list:
        vdir = os.path.join(self.root, "volumes")
        if os.path.isdir(vdir):
            return sorted(os.listdir(vdir))
        return []

    def volume_rm(self, name: str):
        shutil.rmtree(self.volume_path(name))
