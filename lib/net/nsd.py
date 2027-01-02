"""Namespace daemon (nsd), netns keepers and pasta attach helpers."""

import os
import signal
import subprocess
import time

from lib.util import overlay_opts, shq, wait_until

from .ports import parse_ports

DEVNULL = subprocess.DEVNULL


def _subuid_range(conf_path: str, uid: int):
    """Return the subuid/subgid range start for the invoking user, or None."""
    import pwd
    try:
        user = pwd.getpwuid(uid).pw_name
    except KeyError:
        return None
    try:
        with open(conf_path) as f:
            for line in f:
                parts = line.split(":")
                if len(parts) >= 3 and parts[0] == user:
                    return int(parts[1])
    except OSError:
        pass
    return None


def _pid_alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as f:
            if f.read().rsplit(") ", 1)[-1].split(" ", 1)[0] == "Z":
                return False
        os.kill(pid, 0)
        return True
    except (OSError, ValueError, IndexError):
        return False


def _nsd_alive(pid: int, sh_path: str) -> bool:
    if not _pid_alive(pid):
        return False
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return sh_path.encode() in f.read()
    except OSError:
        return False


def _nsd_state(run_root: str) -> str:
    return os.path.join(run_root, "nsd")


def _nsd_script(sh_path: str, fifo: str, ready_file: str) -> None:
    with open(sh_path, "w") as f:
        # grep reads the content: /proc files stat as size 0, so [ -s ] lies
        f.write("until grep -q . /proc/self/uid_map; do sleep 0.1; done\n"
                f"exec 3<> {fifo}\n"
                f"echo ready > {ready_file}\n"
                "while read -r line <&3; do\n"
                '    eval "$line" &\n'
                "done\n")


def _map_uid_gid(pid: int) -> None:
    """Map the full uid/gid range into the child user-ns (allows chown to
    any container user, e.g. redis uid 999)."""
    uid = os.getuid()
    subuid = _subuid_range("/etc/subuid", uid)
    subgid = _subuid_range("/etc/subgid", uid)
    for helper, map_file, sub_start in (("newuidmap", "uid_map", subuid),
                                        ("newgidmap", "gid_map", subgid)):
        try:
            with open("/proc/%d/setgroups" % pid, "w") as f:
                f.write("deny\n")
        except OSError:
            pass
        if sub_start is not None:
            subprocess.run([helper, str(pid), "0", str(uid), "1",
                            "1", str(sub_start), "65536"], check=False)
        else:
            subprocess.run([helper, str(pid), "0", str(uid), "1"], check=False)
        def _map_landed():
            try:
                with open(f"/proc/{pid}/{map_file}") as f:
                    return bool(f.read().strip())
            except OSError:
                return False
        wait_until(_map_landed, 5, 0.1)


def start_nsd(run_root: str) -> dict:
    """Start (or reuse) the per-run_root namespace daemon.

    nsd holds ONE user+mount namespace shared by everything that must
    cooperate: netns keepers, crun container starts and netavark/pasta
    wiring. Joining a foreign user ns from the host is impossible without
    privileges (setns: Permission denied), so nsd executes those pieces via
    a fifo command channel instead — the podman rootless model, where all
    containers share a single user namespace.
    """
    state = _nsd_state(run_root)
    os.makedirs(state, exist_ok=True)
    pid_file = os.path.join(state, "pid")
    fifo = os.path.join(state, "cmd.fifo")
    sh_path = os.path.join(state, "nsd.sh")
    if os.path.exists(pid_file):
        try:
            with open(pid_file) as f:
                pid = int(f.read().strip())
            if _nsd_alive(pid, sh_path):
                return {"pid": pid, "fifo": fifo}
        except (OSError, ValueError):
            pass
    if os.path.exists(fifo):
        os.unlink(fifo)
    os.mkfifo(fifo)
    ready_file = os.path.join(state, "ready")
    _nsd_script(sh_path, fifo, ready_file)
    try:
        os.unlink(ready_file)
    except OSError:
        pass
    proc = subprocess.Popen(
        ["unshare", "--user", "--mount", "sh", sh_path],
        stdout=DEVNULL, stderr=DEVNULL, start_new_session=True)
    pid = proc.pid  # unshare execs the shell: same pid, inside the new userns
    _map_uid_gid(pid)
    # nsd serves commands only after it holds the fifo open (exec 3<>);
    # without this handshake, early fifo writes would be lost with the
    # pipe buffer when no reader fd exists
    wait_until(lambda: os.path.exists(ready_file), 5, 0.1)
    with open(pid_file, "w") as f:
        f.write(str(pid))
    return {"pid": pid, "fifo": fifo}


def run_in_nsd(run_root: str, script_path: str, log_path: str):
    """Execute a script file inside nsd's namespaces (fire and forget)."""
    nsd = start_nsd(run_root)
    # O_RDWR: a fifo opened for write alone blocks until a reader appears;
    # read-write never blocks and rides the pipe buffer
    fd = os.open(nsd["fifo"], os.O_RDWR)
    try:
        os.write(fd, f"sh {script_path} > {log_path} 2>&1 &\n".encode())
    finally:
        os.close(fd)


def _keeper_script(mount_cmd: str, state: str, netavark_cmd,
                   merged: str = None) -> str:
    head = f"echo $$ > {shq(os.path.join(state, 'keeper.pid'))}\n"
    unmerge = f"umount {shq(merged)} 2>/dev/null" if merged else ":"
    if netavark_cmd:
        return (head + f"{mount_cmd} || exit 1\n"
                f"unshare --net -- sleep infinity &\n"
                f"CPID=$!\n"
                f"trap 'kill $CPID 2>/dev/null; {unmerge}; exit 0' TERM INT\n"
                f"echo $CPID > {shq(os.path.join(state, 'netns.pid'))}\n"
                f"{netavark_cmd}\n"
                f"wait $CPID 2>/dev/null\n"
                f"exec sleep infinity\n")
    return (head + f"trap '{unmerge}; exit 0' TERM INT\n"
            + f"{mount_cmd} || exit 1\n"
            + "while :; do sleep infinity & wait $!; done\n")


def _wait_keeper_netns(pid_file: str, default: str) -> str:
    found = {}

    def _ready():
        try:
            with open(pid_file) as f:
                cpid = f.read().strip()
        except OSError:
            return False
        if cpid:
            found["netns"] = f"/proc/{cpid}/ns/net"
            return True
        return False

    wait_until(_ready, 5, 0.1)
    return found.get("netns", default)


def start_keeper(run_root: str, name: str, ovl_opts: dict,
                 netavark_cmd: str = None) -> dict:
    """Start a netns keeper inside nsd: mounts the overlay and (netavark
    mode) creates the container netns as a child, then wires it.

    Returns {"pid", "netns", "userns", "mntns", "state", "merged"}.
    """
    state = os.path.join(run_root, "netns", name)
    os.makedirs(state, exist_ok=True)
    nsd = start_nsd(run_root)
    # stale pid/result files from a previous container of the same name
    for stale in ("keeper.pid", "netns.pid", "netavark-out.json",
                  "netavark.log"):
        try:
            os.unlink(os.path.join(state, stale))
        except OSError:
            pass
    mount_cmd = (f"mount -t overlay overlay -o "
                 f"{shq(overlay_opts(ovl_opts['lower'], ovl_opts['upper'], ovl_opts['work']))} {shq(ovl_opts['merged'])}")
    script_path = os.path.join(state, "keeper.sh")
    with open(script_path, "w") as f:
        f.write(_keeper_script(mount_cmd, state, netavark_cmd,
                               ovl_opts["merged"]))
    run_in_nsd(run_root, script_path, os.path.join(state, "keeper.out"))
    keeper_pid = nsd["pid"]
    keeper_pid_file = os.path.join(state, "keeper.pid")

    def _keeper_started():
        nonlocal keeper_pid
        try:
            with open(keeper_pid_file) as f:
                keeper_pid = int(f.read().strip())
            return True
        except (OSError, ValueError):
            return False

    wait_until(_keeper_started, 0.5, 0.02)
    netns = f"/proc/{nsd['pid']}/ns/net"
    if netavark_cmd:
        # netns comes from the child created inside nsd; poll for it
        netns = _wait_keeper_netns(os.path.join(state, "netns.pid"), netns)
    return {
        "pid": keeper_pid,
        "nsd_pid": nsd["pid"],
        "netns": netns,
        "userns": f"/proc/{nsd['pid']}/ns/user",
        "mntns": f"/proc/{nsd['pid']}/ns/mnt",
        "state": state,
        "merged": ovl_opts["merged"],
    }


def netns_joinable_from_nsd(run_root: str, pid_file: str) -> bool:
    """Probe whether a netns is joinable from the nsd context.

    After an nsd restart its user-ns changes: the old DNS server's netns is
    owned by the old user-ns, so setns from inside nsd gets EPERM — while the
    host-side /proc ns file open is unrestricted, which fools liveness
    checks. Hence the real test must run inside nsd.
    """
    try:
        with open(pid_file) as f:
            sp = f.read().strip()
    except OSError:
        return False
    if not sp:
        return False
    state = os.path.dirname(pid_file)
    probe = os.path.join(state, "join-probe.sh")
    with open(probe, "w") as f:
        f.write(f"nsenter --net=/proc/{sp}/ns/net -- true 2>/dev/null "
                "&& echo JOIN-OK\n")
    log = probe + ".log"
    try:
        os.unlink(log)
    except OSError:
        pass
    run_in_nsd(run_root, probe, log)

    def _joined():
        try:
            with open(log) as f:
                return "JOIN-OK" in f.read()
        except OSError:
            return False
    return wait_until(_joined, 3, 0.1)


def wait_netns_ready(netns_path: str, timeout: float = 3.0) -> bool:
    return wait_until(lambda: os.path.exists(netns_path), timeout, 0.1) \
        or os.path.exists(netns_path)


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
    """Stop the keeper: terminating it makes pasta exit as well."""
    try:
        os.kill(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    if not wait_until(lambda: not _pid_alive(pid), 0.5, 0.05):
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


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

