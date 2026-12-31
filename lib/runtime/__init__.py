"""podwisp runtime layer: OCI runtime wrapper, lifecycle, exec.

Layout (run_root):
    bundles/<name>/config.json   OCI runtime config
    bundles/<name>/rootfs        overlayfs merged mount point (while running)
    bundles/<name>/upper/        container writable layer
    containers.json              global container table {name: meta}

Import from lib.runtime: ContainerRuntime, RuntimeError_, NoSuchContainerError,
no_such_container_msg, copy_host_resolv, shlex_quote.
"""

from .common import (
    NoSuchContainerError, RuntimeError_, copy_host_resolv,
    no_such_container_msg)
from .core import ContainerRuntime
from lib.util import shq as shlex_quote

__all__ = [
    "ContainerRuntime", "RuntimeError_", "NoSuchContainerError",
    "copy_host_resolv", "no_such_container_msg", "shlex_quote",
]
