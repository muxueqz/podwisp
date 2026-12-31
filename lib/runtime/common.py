"""Shared runtime errors and small rootfs helpers."""

import os

class RuntimeError_(Exception):
    pass


def copy_host_resolv(rootfs: str) -> None:
    """Copy the host /etc/resolv.conf into the container root filesystem.

    alpine/musl images often ship no usable resolver config (build-time apk
    and in-container npm would fail DNS); podman hands the host resolv.conf
    to containers by default — this aligns with that behavior.
    """
    try:
        with open("/etc/resolv.conf", "rb") as f:
            data = f.read()
    except OSError:
        return
    if not data.strip():
        return
    try:
        etc = os.path.join(rootfs, "etc")
        os.makedirs(etc, exist_ok=True)
        with open(os.path.join(etc, "resolv.conf"), "w") as f:
            f.write(data.decode("utf-8", "replace"))
    except OSError:
        pass


def no_such_container_msg(name: str) -> str:
    """Podman-style message for a missing container (shared by CLI and lib)."""
    return (f'no container with name or ID "{name}" found: no such container')


class NoSuchContainerError(RuntimeError_):
    """Missing container: CLI maps to podman-style Error + exit 125,
    the HTTP server maps to 404. Subclasses RuntimeError_ so existing
    generic handlers keep working."""

    def __init__(self, name: str):
        super().__init__(no_such_container_msg(name))
        self.container = name

