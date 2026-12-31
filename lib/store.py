"""podwisp storage layer: OCI image pull and content-addressed storage.

Directory layout (store_root, default ~/.local/share/podwisp):
    blobs/sha256/<hex>          compressed blobs (manifest/config/layer as-is)
    images/<image_id>/rootfs    unpacked read-only rootfs (shared per image)
    images/<image_id>/config.json  OCI image config
    refs/<repo>:<tag>           text file containing the image_id
"""

import gzip
import hashlib
import http.client
import json
import os
import shutil
import sys
import urllib.error
import urllib.request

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


def _http(url, headers=None, data=None, method=None, timeout=30):
    req = urllib.request.Request(url, headers=headers or {}, data=data, method=method)
    if _PROXY_OPENER:
        return _PROXY_OPENER.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


# Configurable proxy: config.toml proxy field / PODWISP_PROXY / https_proxy
_PROXY_OPENER = None


def set_proxy(proxy: str):
    global _PROXY_OPENER
    if proxy:
        _PROXY_OPENER = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        )


def get_proxy() -> str:
    import tomllib
    path = os.path.expanduser("~/.config/podwisp/config.toml")
    if os.path.exists(path):
        try:
            with open(path, "rb") as f:
                cfg = tomllib.load(f)
            if cfg.get("proxy"):
                return cfg["proxy"]
        except (OSError, ValueError):
            pass
    return os.environ.get("PODWISP_PROXY") or os.environ.get("https_proxy") \
        or "http://127.0.0.1:31081"  # default proxy (127.1:31081)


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

    # ---------- Blob helpers ----------

    def blob_path(self, digest: str) -> str:
        _, hex_ = digest.split(":", 1)
        return os.path.join(self.blobs, hex_)

    def _save_blob(self, data: bytes) -> str:
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        path = self.blob_path(digest)
        if not os.path.exists(path):
            tmp = path + ".tmp." + str(os.getpid())
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, path)
        return digest

    # ---------- Registry pull ----------

    def _candidate_hosts(self, ref: Reference):
        """Direct registry connection (docker.io goes to registry.docker.io, via proxy)."""
        base, _ = ref.auth_scope()
        return [base]

    def _auth_token(self, base: str, ref: Reference, headers: dict):
        """Handle the 401 WWW-Authenticate flow; sets Authorization on success."""
        try:
            _http(f"{base}/v2/{ref.repo_api}/manifests/latest", headers)
            return True
        except urllib.error.HTTPError as e:
            if e.code != 401:
                return False
            # Authfile credentials (written by `podwisp login`) take
            # precedence over the anonymous Bearer flow; keys are matched as
            # substrings of the base URL (e.g. "docker.io" matches
            # https://index.docker.io).
            af = os.environ.get("PODWISP_AUTHFILE") or os.path.join(
                self.root, "auth.json")
            try:
                with open(af) as f:
                    auths = (json.load(f).get("auths") or {})
            except (OSError, ValueError):
                auths = {}
            for host, ent in auths.items():
                if host in base and ent.get("auth"):
                    headers["Authorization"] = "Basic " + ent["auth"]
                    return True
            www = e.headers.get("WWW-Authenticate", "")
            # Example: Bearer realm="https://auth.docker.io/token",service="registry.docker.io",...
            import re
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
            headers["Authorization"] = f"Bearer {token}"
            return True

    def _pull_manifest(self, ref: Reference):
        import time
        last_err = None
        for base in self._candidate_hosts(ref):
            for attempt in range(3):  # retry on network flakiness
                headers = {"Accept": ACCEPT}
                try:
                    self._auth_token(base, ref, headers)
                    url = f"{base}/v2/{ref.repo_api}/manifests/{ref.digest or ref.tag}"
                    with _http(url, headers) as r:
                        data = r.read()
                        ctypes = r.headers.get("Content-Type", "")
                    return data, ctypes, headers, base
                except (OSError, http.client.HTTPException) as e:
                    # Network-class errors (URLError/RemoteDisconnected
                    # etc.) go through the retry loop
                    last_err = e
                    time.sleep(1 + attempt)
        raise RegistryError(f"pull manifest {ref.original}: all hosts failed ({last_err})")

    def _fetch_blob(self, ref: Reference, digest: str, headers):
        """Download a blob and verify its sha256; proxy flakiness can corrupt
        transfers, so retry 3 times."""
        import time
        h = dict(headers)
        h["Accept"] = ACCEPT
        _, expect_hex = digest.split(":", 1)
        last_err = None
        for attempt in range(3):
            last_err = None
            for base in self._candidate_hosts(ref):
                url = f"{base}/v2/{ref.repo_api}/blobs/{digest}"
                try:
                    with _http(url, h) as r:
                        data = r.read()
                    if hashlib.sha256(data).hexdigest() != expect_hex:
                        raise RegistryError(f"digest mismatch for {digest}")
                    return data
                except (OSError, http.client.HTTPException) as e:
                    last_err = e
            time.sleep(1 + attempt)
        raise RegistryError(f"fetch blob {digest}: all hosts failed ({last_err})")

    def pull(self, ref_str: str) -> str:
        """Pull an image and return its image_id (config digest).
        Skips the download when already present."""
        ref = Reference(ref_str)
        # Reuse an existing ref record when the image is present
        ref_file = os.path.join(self.refs, ref.original.replace("/", "_"))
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
            m0 = manifest["manifests"][0]
            ref.digest = m0["digest"]
            manifest_data, ctype, headers, _ = self._pull_manifest(ref)
            self._save_blob(manifest_data)
            manifest = json.loads(manifest_data)

        config_digest = manifest["config"]["digest"]
        config_data = self._fetch_blob(ref, config_digest, headers)
        self._save_blob(config_data)
        img_id = config_digest

        for layer in manifest["layers"]:
            digest = layer["digest"]
            path = self.blob_path(digest)
            if not os.path.exists(path):
                data = self._fetch_blob(ref, digest, headers)
                self._save_blob(data)

        img_dir = os.path.join(self.images, img_id.replace(":", "_"))
        if not os.path.isdir(os.path.join(img_dir, "rootfs")):
            os.makedirs(img_dir, exist_ok=True)
            with open(os.path.join(img_dir, "config.json"), "wb") as f:
                f.write(config_data)
            with open(os.path.join(img_dir, "manifest.json"), "w") as f:
                json.dump(manifest, f)
            rootfs = os.path.join(img_dir, "rootfs")
            os.makedirs(rootfs)
            self._unpack_layers(manifest, ref, headers, rootfs)

        with open(ref_file, "w") as f:
            f.write(img_id)
        return img_id

    # ---------- Unpack (whiteout handling) ----------

    @staticmethod
    def _decompress(data: bytes, media_type: str) -> bytes:
        if media_type.endswith("gzip"):
            return gzip.decompress(data)
        if media_type.endswith("zstd"):
            if _zstd is not None:
                return _zstd.decompress(data)
            import subprocess
            p = subprocess.run(["zstd", "-d", "--stdout"], input=data,
                               capture_output=True, check=True)
            return p.stdout
        return data  # uncompressed layer

    def _unpack_layers(self, manifest: dict, ref: Reference, headers, rootfs: str):
        for layer in manifest["layers"]:
            digest = layer["digest"]
            media = layer.get("mediaType", "")
            path = self.blob_path(digest)
            with open(path, "rb") as f:
                data = f.read()
            raw = self._decompress(data, media)
            self._apply_tar(raw, rootfs)

    @staticmethod
    def _apply_tar(raw: bytes, rootfs: str):
        """Apply a tar layer per OCI conventions: .wh. whiteouts become
        deletions/clearing."""
        import io
        import tarfile
        with tarfile.open(fileobj=io.BytesIO(raw)) as tf:
            for m in tf.getmembers():
                name = m.name
                base = os.path.basename(name)
                dirname = os.path.dirname(name)
                if base == ".wh..wh..opq":
                    # Opaque directory: clear the target directory
                    target = os.path.join(rootfs, dirname)
                    if os.path.isdir(target):
                        for entry in os.listdir(target):
                            shutil.rmtree(os.path.join(target, entry), ignore_errors=True)
                            if os.path.isfile(os.path.join(target, entry)):
                                os.remove(os.path.join(target, entry))
                    continue
                if base.startswith(".wh."):
                    target = os.path.join(rootfs, dirname, base[4:])
                    if os.path.isdir(target):
                        shutil.rmtree(target, ignore_errors=True)
                    elif os.path.exists(target):
                        os.remove(target)
                    continue
                # Path safety
                dest = os.path.realpath(os.path.join(rootfs, name))
                if not dest.startswith(os.path.realpath(rootfs) + os.sep):
                    continue
                try:
                    # filter='tar': absolute-path symlinks are legal in OCI
                    # layers (resolved within the container root); path
                    # escapes are already guarded by the realpath check above
                    tf.extract(m, rootfs, filter='tar')
                except (OSError, KeyError) as e:
                    print(f"podwisp: layer extract skip {name}: {e}", file=sys.stderr)

    # ---------- Queries ----------

    def image_dir(self, image_id: str) -> str:
        return os.path.join(self.images, image_id.replace(":", "_"))

    def image_config(self, image_id: str) -> dict:
        with open(os.path.join(self.image_dir(image_id), "config.json")) as f:
            return json.load(f)

    def resolve(self, ref_str: str):
        """ref -> image_id; pulls from the registry when absent locally."""
        ref = Reference(ref_str)
        ref_file = os.path.join(self.refs, ref.original.replace("/", "_"))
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
