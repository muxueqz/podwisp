"""OCI registry client: auth, manifest fetch, streaming blob download, pull."""

import hashlib
import http.client
import json
import os
import re
import time
import urllib.error
import urllib.request
import uuid

from .errors import RegistryError
from .reference import Reference, select_manifest_digest

ACCEPT = ", ".join([
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.index.v1+json",
])

# Configurable proxy: config.toml proxy field / PODWISP_PROXY / https_proxy
_PROXY_OPENER = None


def _http(url, headers=None, data=None, method=None, timeout=30):
    req = urllib.request.Request(url, headers=headers or {}, data=data, method=method)
    if _PROXY_OPENER:
        return _PROXY_OPENER.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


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


def candidate_hosts(ref: Reference):
    """Direct registry connection (docker.io goes to registry.docker.io, via proxy)."""
    base, _ = ref.auth_scope()
    return [base]


def authfile_auth(store_root: str, base: str):
    """Basic auth value from the login authfile for this registry
    base URL (keys matched as substrings), or None."""
    af = os.environ.get("PODWISP_AUTHFILE") or os.path.join(
        store_root, "auth.json")
    try:
        with open(af) as f:
            auths = (json.load(f).get("auths") or {})
    except (OSError, ValueError):
        auths = {}
    for host, ent in auths.items():
        if host in base and ent.get("auth"):
            return "Basic " + ent["auth"]
    return None


def apply_bearer(error, ref: Reference, headers: dict) -> bool:
    """Given a 401 HTTPError, fetch a Bearer token per its
    WWW-Authenticate challenge and set Authorization."""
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


def pull_manifest(store, ref: Reference):
    """Fetch the manifest: one direct request first (authfile Basic
    when available), a single Bearer-token retry on 401 — no more
    throwaway manifests/latest probe request. Network errors retry
    up to 3 attempts per host."""
    last_err = None
    for base in store._candidate_hosts(ref):
        headers = {"Accept": ACCEPT}
        basic = authfile_auth(store.root, base)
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
                    if apply_bearer(e, ref, headers):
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


def fetch_blob_to_path(store, ref: Reference, digest: str, headers, dest: str):
    """Stream a blob to dest.tmp.<uuid> while hashing; os.replace on
    verified digest. Bounded memory regardless of layer size."""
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
            for base in store._candidate_hosts(ref):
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
        time.sleep(1 + attempt)
    raise RegistryError(f"fetch blob {digest}: all hosts failed ({last_err})")


def pull_image(store, ref_str: str) -> str:
    """Pull an image and return its image_id (config digest).
    Skips the download when already present."""
    import shutil
    ref = Reference(ref_str)
    # Reuse an existing ref record when the image is present
    ref_file = store.ref_path(ref.original)
    if ref.digest is None and os.path.exists(ref_file):
        with open(ref_file) as f:
            img_id = f.read().strip()
        if os.path.isdir(os.path.join(store.images,
                                      img_id.replace(":", "_"), "rootfs")):
            return img_id

    manifest_data, ctype, headers, _ = store._pull_manifest(ref)
    store._save_blob(manifest_data)

    manifest = json.loads(manifest_data)
    mtype = manifest.get("mediaType", ctype)
    if "index" in mtype or "manifest.list" in mtype:
        if not manifest.get("manifests"):
            raise RegistryError(f"empty index for {ref.original}")
        ref.digest = select_manifest_digest(manifest)
        manifest_data, ctype, headers, _ = store._pull_manifest(ref)
        store._save_blob(manifest_data)
        manifest = json.loads(manifest_data)

    config_digest = manifest["config"]["digest"]
    config_blob = store.blob_path(config_digest)
    if not os.path.exists(config_blob):
        store._fetch_blob_to_path(ref, config_digest, headers, config_blob)
    img_id = config_digest

    for layer in manifest["layers"]:
        digest = layer["digest"]
        path = store.blob_path(digest)
        if not os.path.exists(path):
            store._fetch_blob_to_path(ref, digest, headers, path)

    img_dir = store.image_dir(img_id)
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
        store._unpack_layers(manifest, ref, headers, rootfs)

    store.write_ref(ref.original, img_id)
    return img_id
