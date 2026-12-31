"""podwisp network layer.

Modes:
    host        Inherit the host network namespace (no netns)
    none        Own netns, no external connectivity
    pasta       (default) netns keeper + pasta --netns attach (podman-style),
                supports -p port mapping
    netavark    Multi-container bridge + aardvark-dns
    cni         containernetworking-plugins invoker

Design note (measured in this nested environment):
    Running pasta *inside* an unshare user-ns breaks the tap setup (the
    container netns only has lo). Therefore we use the podman model: a
    host-side keeper process holds user+mount+net namespaces, pasta attaches
    with --netns/--userns to configure networking, and the crun container
    joins the same namespaces via config.json paths.

Implementation lives in submodules; this package re-exports the public API:
    nsd (namespace daemon/keeper), aardvark (DNS), backends (netavark/CNI),
    config (networks.json registry).
"""

from .errors import NetworkError
from .config import networks_path, load_networks, save_networks, create_network
from .nsd import (
    start_nsd, run_in_nsd, start_keeper, netns_joinable_from_nsd,
    wait_netns_ready, pasta_attach, stop_keeper, start_netns_holder)
from .aardvark import dns_config_dir, refresh_aardvark
from .backends import (
    _BIN_DIRS, _bin, _ensure_binary, _netavark_port_mapping,
    _netavark_request, netavark_prepare, netavark_setup, netavark_teardown,
    cni_add, cni_del)

from .ports import parse_ports, wrap_network_cmd  # noqa: E402,F401
