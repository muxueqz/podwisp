"""netavark and CNI backend invocations plus helper binary lookup."""

import json
import os
import shutil
import subprocess

from lib.util import shq

from .errors import NetworkError

# Distribution packages may install outside PATH (e.g. /usr/lib/podman)
_BIN_DIRS = ["/usr/lib/podman", "/usr/libexec/podman", "/usr/local/libexec/podman"]


def _bin(binary: str) -> str:
    """Resolve a helper binary from PATH or known podman lib dirs."""
    found = shutil.which(binary)
    if found:
        return found
    for d in _BIN_DIRS:
        p = os.path.join(d, binary)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return binary


def _ensure_binary(binary: str):
    found = _bin(binary)
    if not (shutil.which(found) or os.path.isfile(found)):
        raise NetworkError(
            f"{binary} not found in PATH — install it (or its package) to use "
            f"this network backend; 'pasta' remains the default rootless path")


def _netavark_port_mapping(spec: str, as_int: bool, host_ip=None,
                           with_range: bool = False) -> dict:
    """One -p spec -> netavark port_mapping entry. Protocol comes from the
    /proto suffix on the container side (previously both paths hardcoded
    tcp, so udp publishes were wrong)."""
    host, sep, cont = spec.rpartition(":")
    if not sep:
        host, cont = "", spec
    proto = "tcp"
    if "/" in cont:
        cont, _, proto = cont.partition("/")
    def val(v):
        if not as_int:
            return v
        try:
            return int(v)
        except ValueError:
            return v
    m = {}
    if host_ip is not None:
        m["host_ip"] = host_ip
    m["host_port"] = val(host)
    m["container_port"] = val(cont)
    m["protocol"] = proto.lower() or "tcp"
    if with_range:
        m["range"] = 1
    return m


def _netavark_request(net_cfg, container_name, netns, ports,
                      int_ports=False, host_ip=None, with_range=False,
                      extra=None) -> dict:
    """The one netavark setup request shape (prepare in-keeper and the
    direct setup invoker differ only in port typing/extra fields)."""
    request = {
        "name": net_cfg["name"],
        "container_id": container_name,
        "netns": netns,
        "networks": {net_cfg["name"]: {
            "interface_name": f"pod{container_name[:6]}"[:12],
            "subnets": [{"subnet": net_cfg["subnet"],
                         "gateway": net_cfg["gateway"]}],
            "static_ips": None,
        }},
        "port_mappings": [_netavark_port_mapping(p, int_ports, host_ip,
                                                  with_range)
                          for p in ports or []],
    }
    if extra:
        request.update(extra)
    return request


def netavark_prepare(net_cfg: dict, container_name: str, ports: list,
                     state_dir: str) -> str:
    """Write the netavark setup request and return the in-keeper shell
    command that runs `netavark setup` against the container netns.

    The request's netns path is materialised inside the keeper (where the
    child netns pid is known) via the __NETNS_PID__ placeholder.
    """
    request = _netavark_request(
        net_cfg, container_name, "__NETNS_PID__", ports,
        int_ports=True, host_ip="", with_range=True,
        extra={"container_name": container_name, "network_info": {}})
    request_path = os.path.join(state_dir, "netavark-in.json")
    os.makedirs(state_dir, exist_ok=True)  # the caller may not have created netns/<name>/
    with open(request_path, "w") as f:
        json.dump(request, f)
    nv, aa = _bin("netavark"), _bin("aardvark-dns")
    out = os.path.join(state_dir, "netavark-out.json")
    err = os.path.join(state_dir, "netavark.log")
    return (f'sed "s|__NETNS_PID__|$CPID|" {shq(request_path)} > {shq(request_path + ".final")} && '
            f"{shq(nv)} --rootless true -f {shq(request_path + '.final')} -a {shq(aa)} "
            f"setup /proc/$CPID/ns/net > {shq(out)} 2> {shq(err)}")


def netavark_setup(net_cfg: dict, holder: dict, container_name: str,
                   ports: list) -> dict:
    """Invoke `netavark setup` for a container netns.

    netavark wires the bridge/veth and assigns an address; aardvark-dns is
    managed by netavark when the network includes a dns server. Returns the
    parsed result JSON (contains the assigned address).
    """
    _ensure_binary("netavark")
    request = _netavark_request(net_cfg, container_name,
                                holder["netns"], ports)
    request_path = os.path.join(holder.get("state") or
                                os.path.dirname(holder["netns"]),
                                "netavark-in.json")
    with open(request_path, "w") as f:
        json.dump(request, f)
    # netavark CLI: global options before the subcommand; config JSON comes
    # from -f (or stdin); the netns path is the positional arg of setup
    aardvark = _bin("aardvark-dns")
    ret = subprocess.run(
        [_bin("netavark"), "--rootless", "true", "-f", request_path,
         "-a", aardvark, "setup", holder["netns"]],
        capture_output=True, text=True,
    )
    if ret.returncode != 0:
        raise NetworkError(f"netavark setup failed: {ret.stderr.strip() or ret.stdout.strip()}")
    try:
        return json.loads(ret.stdout or "{}")
    except ValueError:
        return {}


def netavark_teardown(net_cfg: dict, holder: dict, container_name: str):
    """Invoke `netavark teardown` (best effort)."""
    subprocess.run([_bin("netavark"), "--rootless", "true",
                    "-a", _bin("aardvark-dns"),
                    "teardown", holder["netns"]],
                   capture_output=True, text=True)


def cni_add(net_cfg: dict, holder: dict, container_name: str, ports: list) -> dict:
    """Standard CNI ADD invocation (loopback -> bridge -> host-local IPAM).

    Returns the CNI result JSON (contains the assigned IP).
    """
    _ensure_binary("bridge")
    cni_bin_dir = os.environ.get("CNI_PATH", "/opt/cni/bin")
    conf = {
        "cniVersion": "1.0.0",
        "name": net_cfg["name"],
        "plugins": [
            {"type": "loopback"},
            {"type": "bridge", "bridge": "podwisp0", "isGateway": True,
             "ipMasq": True, "ipam": {
                 "type": "host-local", "subnet": net_cfg["subnet"],
                 "gateway": net_cfg["gateway"]}},
            {"type": "portmap", "capabilities": {"portMappings": True}},
        ],
    }
    env = dict(os.environ,
               CNI_COMMAND="ADD", CNI_CONTAINERID=container_name,
               CNI_NETNS=holder["netns"], CNI_IFNAME="eth0",
               CNI_PATH=cni_bin_dir)
    ret = subprocess.run(
        ["bridge"], env=env,
        input=json.dumps(conf), capture_output=True, text=True,
    )
    if ret.returncode != 0:
        raise NetworkError(f"CNI ADD failed: {ret.stderr.strip()}")
    return json.loads(ret.stdout or "{}")


def cni_del(net_cfg: dict, holder: dict, container_name: str):
    """Standard CNI DEL invocation (best effort)."""
    if not shutil.which("bridge"):
        return
    cni_bin_dir = os.environ.get("CNI_PATH", "/opt/cni/bin")
    env = dict(os.environ,
               CNI_COMMAND="DEL", CNI_CONTAINERID=container_name,
               CNI_NETNS=holder["netns"], CNI_IFNAME="eth0",
               CNI_PATH=cni_bin_dir)
    subprocess.run(["bridge"], env=env, capture_output=True,
                   input=json.dumps({"cniVersion": "1.0.0", "name": net_cfg["name"]}),
                   text=True)

