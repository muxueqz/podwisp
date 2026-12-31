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

# Overlay mounting needs user+mount ns; non-host networks additionally need net ns
_KEEPER_UNSHARE = ["unshare", "--user", "--map-root-user", "--mount", "--net"]


def parse_ports(port_args) -> list:
    """Parse -p/--publish arguments -> pasta forwarding arguments.

    SPEC syntax (pasta -t): [ADDR/]HOST_PORT:CONTAINER_PORT[/PROTO]
    Supports 8080:80, 127.0.0.1:8080:80, 53:53/udp, dynamic -p 80 (auto port).
    """
    pasta_args = []
    for p in port_args or []:
        proto = ""
        spec = p
        if "/" in spec and spec.rsplit("/", 1)[1] in ("udp", "tcp"):
            spec, proto = spec.rsplit("/", 1)
            proto = f"/{proto}"
        parts = spec.split(":")
        if len(parts) == 1:
            # Dynamic port: container port -> auto-assigned host port
            pasta_args += ["-t", f"auto:{parts[0]}"]
        elif len(parts) == 2:
            # pasta SPEC: HOST_PORT:CONTAINER_PORT
            pasta_args += ["-t", f"{parts[0]}:{parts[1]}{proto}"]
        else:
            host_ip, host_port, ctr_port = parts[-3], parts[-2], parts[-1]
            pasta_args += ["-t", f"{host_ip}/{host_port}:{ctr_port}{proto}"]
    return pasta_args



def wrap_network_cmd(network: str, crun_args: list, ports: list) -> list:
    """Wrap the crun start command per network mode (pasta command mode).

    Returns the full argv (executed inside the user-ns).
    --no-pidns: prevents the crun container from dying with the parent
    process under pasta's private PID ns.
    """
    if network == "host":
        return crun_args
    if network == "none":
        return ["unshare", "--net", "--", *crun_args]
    if network != "pasta":
        # user-defined bridge network: the netns comes from config paths
        # (wired by the netavark/CNI invoker), no wrapping needed here
        return crun_args
    pasta_args = ["--no-pidns", "--config-net", *parse_ports(ports)]
    return ["pasta", *pasta_args, "--", *crun_args]

