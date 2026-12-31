"""podwisp storage layer: OCI image pull and content-addressed storage.

Directory layout (store_root, default ~/.local/share/podwisp):
    blobs/sha256/<hex>          compressed blobs (manifest/config/layer as-is)
    images/<image_id>/rootfs    unpacked read-only rootfs (shared per image)
    images/<image_id>/config.json  OCI image config
    refs/<repo>:<tag>           text file containing the image_id

Implementation submodules: reference (Reference/platform), registry (HTTP
auth, manifest/blob fetch, pull), tarstream (decompress + whiteout extract),
core (Store). This package re-exports the previous lib.store public API.
"""

from .core import Store
from .errors import RegistryError
from .reference import Reference, _host_arch, select_manifest_digest
from .registry import (
    ACCEPT, _http, get_proxy, set_proxy, candidate_hosts, authfile_auth,
    apply_bearer, pull_manifest, fetch_blob_to_path, pull_image)

__all__ = [
    "Store", "RegistryError", "Reference", "select_manifest_digest",
    "_host_arch", "ACCEPT", "_http", "get_proxy", "set_proxy",
]
