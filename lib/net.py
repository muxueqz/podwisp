"""podwisp network layer.

Modes:
    host        Inherit the host network namespace (no netns)
    none        Own netns, no external connectivity
    pasta       (default) netns keeper + pasta --netns attach (podman-style),
                supports -p port mapping
    netavark    Multi-container bridge + aardvark-dns (future work)
    cni         containernetworking-plugins invoker (future work)

Design note (measured in this nested environment):
    Running pasta *inside* an unshare user-ns breaks the tap setup (the
    container netns only has lo). Therefore we use the podman model: a
    host-side keeper process holds user+mount+net namespaces, pasta attaches
    with --netns/--userns to configure networking, and the crun container
    joins the same namespaces via config.json paths.
"""

import json
import os
import shutil
import subprocess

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


def start_keeper(run_root: str, name: str, ovl_opts: dict) -> dict:
    """Start a netns keeper: holds user+mount+net namespaces and mounts the
    overlay.

    Returns {"pid": int, "netns": path, "userns": path, "mntns": path}.
    The container (crun) joins via config.json ns paths; keeper exit tears
    the environment down.
    """
    state = os.path.join(run_root, "netns", name)
    os.makedirs(state, exist_ok=True)
    inner = (f"mount -t overlay overlay -o "
             f"lowerdir={ovl_opts['lower']},upperdir={ovl_opts['upper']},"
             f"workdir={ovl_opts['work']},userxattr {ovl_opts['merged']} "
             f"&& exec sleep infinity")
    log = open(os.path.join(state, "keeper.log"), "w")
    proc = subprocess.Popen(_KEEPER_UNSHARE + ["sh", "-c", inner],
                            stdout=DEVNULL, stderr=log,
                            start_new_session=True)
    log.close()
    netns = f"/proc/{proc.pid}/ns/net"
    return {
        "pid": proc.pid,
        "netns": netns,
        "userns": f"/proc/{proc.pid}/ns/user",
        "mntns": f"/proc/{proc.pid}/ns/mnt",
        "merged": ovl_opts["merged"],
    }


def wait_netns_ready(netns_path: str, timeout: float = 3.0) -> bool:
    import time
    deadline = time.time() + timeout
    while time.time() < deadline:
        if os.path.exists(netns_path):
            return True
        time.sleep(0.1)
    return os.path.exists(netns_path)


def pasta_attach(netns: str, userns: str, ports: list, log_path: str = None):
    """Attach pasta to an existing netns (daemonizes, lives with the netns).

    The daemonized child inherits the pipes, so use Popen + poll:
    still running = attached; exited non-zero = failed.
    stderr goes to log_path when provided (for diagnostics).
    """
    if log_path:
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        err = open(log_path, "w")
    else:
        err = DEVNULL
    proc = subprocess.Popen(
        ["pasta", "--netns", netns, "--userns", userns,
         "--config-net", *parse_ports(ports)],
        stdout=DEVNULL, stderr=err, start_new_session=True,
    )
    if log_path:
        err.close()
    import time
    time.sleep(1.0)  # give pasta time to configure the netns
    rc = proc.poll()
    if rc is None or rc == 0:
        return  # still forwarding in the background, or exited cleanly
    detail = ""
    if log_path and os.path.exists(log_path):
        with open(log_path, "r", errors="replace") as f:
            detail = f.read()[-400:]
    raise RuntimeError(f"pasta attach failed: exit {rc} {detail}")


def stop_keeper(pid: int):
    """Kill the keeper: deleting the netns makes pasta exit as well."""
    import signal
    try:
        os.kill(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


DEVNULL = subprocess.DEVNULL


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


# ---------- User-defined networks (netavark / CNI backends) ----------

class NetworkError(Exception):
    pass


def networks_path(run_root: str) -> str:
    return os.path.join(run_root, "networks.json")


def load_networks(run_root: str) -> dict:
    path = networks_path(run_root)
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    return {}


def save_networks(run_root: str, nets: dict):
    path = networks_path(run_root)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(nets, f, indent=2)
    os.replace(tmp, path)


def create_network(run_root: str, name: str, subnet: str = None,
                   driver: str = "bridge") -> dict:
    """Register a user-defined network. Subnet auto-allocates 10.<n>.0.0/24."""
    nets = load_networks(run_root)
    if name in nets:
        raise NetworkError(f"network {name} already exists")
    if not subnet:
        used = {n.get("subnet", "").split(".")[1] for n in nets.values()}
        for i in range(10, 255):
            if str(i) not in used:
                subnet = f"10.{i}.0.0/24"
                break
        if not subnet:
            raise NetworkError("no free subnet in 10.x.0.0/24 range")
    cfg = {"name": name, "driver": driver, "subnet": subnet,
           "gateway": subnet.rsplit(".", 2)[0] + ".1"}
    nets[name] = cfg
    save_networks(run_root, nets)
    return cfg


def _ensure_binary(binary: str):
    if not shutil.which(binary):
        raise NetworkError(
            f"{binary} not found in PATH — install it (or its package) to use "
            f"this network backend; 'pasta' remains the default rootless path")


def start_netns_holder(run_root: str, name: str) -> dict:
    """Start a per-container netns holder for bridge-mode containers.

    netavark/CNI wire the interface into this netns; the container then joins
    it via config.json ns paths (same mechanism as the pasta keeper).
    """
    state = os.path.join(run_root, "netns", name)
    os.makedirs(state, exist_ok=True)
    log = open(os.path.join(state, "holder.log"), "w")
    proc = subprocess.Popen(["unshare", "--user", "--map-root-user", "--net",
                             "sleep", "infinity"],
                            stdout=DEVNULL, stderr=log,
                            start_new_session=True)
    log.close()
    return {"pid": proc.pid,
            "netns": f"/proc/{proc.pid}/ns/net",
            "userns": f"/proc/{proc.pid}/ns/user",
            "mntns": f"/proc/{proc.pid}/ns/mnt"}


def netavark_setup(net_cfg: dict, holder: dict, container_name: str,
                   ports: list) -> dict:
    """Invoke `netavark setup` for a container netns.

    netavark wires the bridge/veth and assigns an address; aardvark-dns is
    managed by netavark when the network includes a dns server. Returns the
    parsed result JSON (contains the assigned address).
    """
    _ensure_binary("netavark")
    request = {
        "name": container_name,
        "networks": {net_cfg["name"]: {
            "interface_name": f"pod{container_name[:6]}"[:12],
            "subnets": [{"subnet": net_cfg["subnet"], "gateway": net_cfg["gateway"]}],
            "static_ips": None,
        }},
        "port_mappings": [{"host_port": p.split(":")[0],
                           "container_port": p.split(":")[-1],
                           "protocol": "tcp"}
                          for p in ports or []],
    }
    request_path = os.path.join(os.path.dirname(holder["netns"]), "netavark-in.json")
    with open(request_path, "w") as f:
        json.dump(request, f)
    env = dict(os.environ, NETAVARK_CONFIG_FILE=request_path)
    ret = subprocess.run(
        ["netavark", "--netns", holder["netns"], "--rootless", "setup", net_cfg["name"]],
        env=env, capture_output=True, text=True,
    )
    if ret.returncode != 0:
        raise RuntimeError_(f"netavark setup failed: {ret.stderr.strip() or ret.stdout.strip()}")
    try:
        return json.loads(ret.stdout or "{}")
    except ValueError:
        return {}


def netavark_teardown(net_cfg: dict, holder: dict, container_name: str):
    """Invoke `netavark teardown` (best effort)."""
    if not shutil.which("netavark"):
        return
    subprocess.run(["netavark", "--netns", holder["netns"], "--rootless",
                    "teardown", net_cfg["name"]],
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
        raise RuntimeError_(f"CNI ADD failed: {ret.stderr.strip()}")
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
