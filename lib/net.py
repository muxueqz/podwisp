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

import os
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
        ["pasta", "--no-splice", "--netns", netns, "--userns", userns,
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
    pasta_args = ["--no-pidns", "--config-net", *parse_ports(ports)]
    return ["pasta", *pasta_args, "--", *crun_args]
