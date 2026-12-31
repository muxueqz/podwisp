"""aardvark-dns config management (shared-netns fallback DNS)."""

import os
import signal

from lib.util import shq, wait_until

from .backends import _bin
from .errors import NetworkError
from .nsd import run_in_nsd


def dns_config_dir(run_root: str, netname: str) -> str:
    d = os.path.join(run_root, "dns", netname)
    os.makedirs(d, exist_ok=True)
    return d


def _write_dns_config(d: str, netname: str, entries) -> None:
    lines = ["127.0.0.1"]
    for cid, names in entries:
        # <id> <ipv4> <ipv6 empty = two spaces> <comma-separated names>
        lines.append(f"{cid} 127.0.0.1  {','.join(names)}")
    with open(os.path.join(d, netname), "w") as f:
        f.write("\n".join(lines) + "\n")


def _read_live_pid(pid_file: str):
    """PID from pid_file if the process exists and its netns is openable
    (a zombie's ns file open gets EPERM)."""
    if not os.path.isfile(pid_file):
        return None
    try:
        with open(pid_file) as f:
            pid = int(f.read().strip())
        fd = os.open(f"/proc/{pid}/ns/net", os.O_RDONLY)
        os.close(fd)
        os.kill(pid, 0)
        return pid
    except (OSError, ValueError):
        return None


def _restart_forced(pid_file: str) -> None:
    """Force restart: after an nsd restart the old server's netns belongs
    to the old user-ns and is un-joinable from nsd."""
    try:
        with open(pid_file) as f:
            os.kill(int(f.read().strip()), signal.SIGKILL)
    except (OSError, ValueError):
        pass
    try:
        os.unlink(pid_file)
    except OSError:
        pass


def _launch_aardvark(run_root: str, netname: str, d: str, state: str,
                     pid_file: str, port: int) -> None:
    aar = _bin("aardvark-dns")
    script = os.path.join(state, "aardvark.sh")
    with open(script, "w") as f:
        # netns ownership is key: unshare --net inside nsd's user-ns so the
        # new netns is owned by that user-ns → mapped root can bind 53
        # (binding in the host netns is denied); containers share nsd's
        # user-ns and can setns into it. pasta provides outbound
        # connectivity for the netns and stays resident.
        _inner = (f"ip link set lo up 2>/dev/null || true; "
                  f"echo $$ > {shq(pid_file)}; "
                  f"exec {shq(aar)} --config {shq(d)} --port {port} run")
        f.write(f"unshare --net -- sh -c {shq(_inner)} &\n"
                "sleep 0.5\n"
                "NP=$(cat " + shq(pid_file) + ")\n"
                "pasta --netns /proc/$NP/ns/net --no-pidns --config-net "
                ">/dev/null 2>&1 &\n"
                "wait\n")
    run_in_nsd(run_root, script, os.path.join(state, "aardvark.log"))


def _wait_aardvark_up(pid_file: str):
    found = {}

    def _up():
        try:
            with open(pid_file) as f:
                cand = int(f.read().strip())
            fd = os.open(f"/proc/{cand}/ns/net", os.O_RDONLY)
            os.close(fd)
            os.kill(cand, 0)
        except (OSError, ValueError):
            found["v"] = None
            return False
        found["v"] = cand
        return True

    wait_until(_up, 2.5, 0.1)
    return found.get("v")


def _confirm_alive(pid: int):
    """Grace liveness confirmation: when aardvark's child fails, the main
    process exits ~2s later and leaves a zombie whose /proc/<pid>/ns/net
    makes container setns fail with EPERM; trust the pid only if it
    survives the grace period — poll so a dead/zombie pid fails fast."""
    dead = {}

    def _died():
        try:
            with open(f"/proc/{pid}/stat") as f:
                if f.read().rsplit(") ", 1)[-1].split(" ", 1)[0] == "Z":
                    dead["v"] = True
                    return True
            os.kill(pid, 0)
        except (OSError, ValueError, IndexError):
            dead["v"] = True
            return True
        return False

    wait_until(_died, 2.5, 0.1)
    return None if dead.get("v") else pid


def refresh_aardvark(run_root: str, netname: str, entries, port: int = 53,
                     force: bool = False):
    """Write the network DNS config (aardvark text format) and keep aardvark
    resident in the shared netns (127.0.0.1:<port>; containers point at it
    via resolv.conf).

    entries: [(container_id, [names...])] — running containers only.
    Config changes hot-reload via SIGHUP (aardvark-native).
    """
    d = dns_config_dir(run_root, netname)
    _write_dns_config(d, netname, entries)
    state = os.path.join(run_root, "netns", f"net-{netname}")
    os.makedirs(state, exist_ok=True)
    pid_file = os.path.join(state, "aardvark.pid")
    if force:
        _restart_forced(pid_file)
    pid = _read_live_pid(pid_file)
    if pid:
        try:
            os.kill(pid, signal.SIGHUP)
            return {"netns": f"/proc/{pid}/ns/net", "pid": pid}
        except OSError:
            pid = None
    _launch_aardvark(run_root, netname, d, state, pid_file, port)
    pid = _wait_aardvark_up(pid_file)
    if pid:
        pid = _confirm_alive(pid)
    if pid:
        return {"netns": f"/proc/{pid}/ns/net", "pid": pid, "impl": "aardvark"}
    raise NetworkError(
        f"aardvark-dns failed to start for network {netname} "
        f"(need podman's aardvark-dns; see "
        f"{os.path.join(state, 'aardvark.log')})")
