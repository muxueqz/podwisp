"""aardvark-dns config management (shared-netns fallback DNS)."""

import json
import os
import signal
from shlex import join as shlex_join

from lib.util import shq, wait_until

from .backends import _bin
from .errors import NetworkError
from .nsd import run_in_nsd
from .ports import parse_ports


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


def _pid_alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as f:
            if f.read().rsplit(") ", 1)[-1].split(" ", 1)[0] == "Z":
                return False
        os.kill(pid, 0)
        return True
    except (OSError, ValueError, IndexError):
        return False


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


def _find_aardvark_pid(d: str, port: int):
    """Find the live aardvark-dns daemon serving config dir d.

    Current aardvark-dns versions daemonize themselves: the shell `$$` pid
    recorded before exec is only a short-lived parent. Match the real child
    by its command line instead.
    """
    try:
        entries = os.listdir("/proc")
    except OSError:
        return None
    for name in entries:
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/cmdline", "rb") as f:
                raw = f.read()
            argv = [a.decode("utf-8", "replace") for a in raw.split(b"\0") if a]
            if not argv or not os.path.basename(argv[0]).startswith(
                    "aardvark-dns"):
                continue
            cfg = prt = None
            for i, arg in enumerate(argv):
                if arg in ("--config", "-c") and i + 1 < len(argv):
                    cfg = argv[i + 1]
                elif arg.startswith("--config="):
                    cfg = arg.split("=", 1)[1]
                elif arg in ("--port", "-p") and i + 1 < len(argv):
                    prt = argv[i + 1]
                elif arg.startswith("--port="):
                    prt = arg.split("=", 1)[1]
            if cfg != d or prt != str(port) or "run" not in argv:
                continue
            pid = int(name)
            fd = os.open(f"/proc/{pid}/ns/net", os.O_RDONLY)
            os.close(fd)
            if _pid_alive(pid):
                return pid
        except (OSError, ValueError, IndexError):
            continue
    return None


def _kill_pid(pid: int, sig=signal.SIGKILL) -> None:
    try:
        os.kill(pid, sig)
    except (OSError, ValueError):
        pass


def _restart_forced(pid_file: str, d: str = None, port: int = 53) -> None:
    """Force restart: after an nsd restart the old server's netns belongs
    to the old user-ns and is un-joinable from nsd. Kill any daemon from a
    prior launch (including daemonized children not in the pid file)."""
    try:
        with open(pid_file) as f:
            _kill_pid(int(f.read().strip()))
    except (OSError, ValueError):
        pass
    if d is not None:
        for _ in range(20):
            pid = _find_aardvark_pid(d, port)
            if not pid:
                break
            _kill_pid(pid)
            wait_until(lambda: not _pid_alive(pid), 0.2, 0.05)
    try:
        os.unlink(pid_file)
    except OSError:
        pass


def _launch_aardvark(run_root: str, netname: str, d: str, state: str,
                     port: int) -> None:
    aar = _bin("aardvark-dns")
    script = os.path.join(state, "aardvark.sh")
    with open(script, "w") as f:
        # netns ownership is key: unshare --net inside nsd's user-ns so the
        # new netns is owned by that user-ns → mapped root can bind 53
        # (binding in the host netns is denied); containers share nsd's
        # user-ns and can setns into it.
        _inner = (f"ip link set lo up 2>/dev/null || true; "
                  f"exec {shq(aar)} --config {shq(d)} --port {port} run")
        f.write(f"unshare --net -- sh -c {shq(_inner)} &\n"
                "wait\n")
    run_in_nsd(run_root, script, os.path.join(state, "aardvark.log"))


def _wait_aardvark_up(pid_file: str, d: str, port: int):
    found = {}

    def _up():
        pid = _find_aardvark_pid(d, port)
        if not pid:
            found["v"] = None
            return False
        try:
            os.unlink(pid_file)
        except OSError:
            pass
        with open(pid_file, "w") as f:
            f.write(str(pid))
        found["v"] = pid
        return True

    wait_until(_up, 2.5, 0.1)
    return found.get("v")


def _confirm_alive(pid: int):
    """Grace liveness confirmation: a failing daemon may exit shortly after
    startup; trust the pid only if it survives the grace period — poll so a
    dead/zombie pid fails fast instead of always sleeping the full grace."""
    dead = {}

    def _died():
        if not _pid_alive(pid):
            dead["v"] = True
            return True
        return False

    wait_until(_died, 2.5, 0.1)
    return None if dead.get("v") else pid


def _ensure_pasta(run_root: str, netname: str, state: str, aar_pid: int,
                  ports=None) -> None:
    """Attach (or reconfigure) pasta on the network's shared netns.

    One pasta instance serves the whole shared netns: it provides outbound
    connectivity and publishes the aggregate host ports of the network's
    containers. Port changes or an aardvark netns rebuild restart pasta.
    """
    state_file = os.path.join(state, "pasta.state")
    pasta_pid_file = os.path.join(state, "pasta.pid")
    old = {}
    try:
        with open(state_file) as f:
            old = json.load(f)
    except (OSError, ValueError):
        old = {}
    if ports is None:
        ports = old.get("ports") or []
    ports = list(ports)
    try:
        with open(pasta_pid_file) as f:
            old_pid = int(f.read().strip())
    except (OSError, ValueError):
        old_pid = None
    if (old.get("aar_pid") == aar_pid and old.get("ports") == ports
            and old_pid and _pid_alive(old_pid)):
        return
    if old_pid:
        _kill_pid(old_pid, signal.SIGTERM)
        wait_until(lambda: not _pid_alive(old_pid), 1, 0.05)
    try:
        os.unlink(pasta_pid_file)
    except OSError:
        pass
    spec = parse_ports(ports)
    args = ["pasta", "--netns", f"/proc/{aar_pid}/ns/net",
            "--config-net", "--quiet", "--no-map-gw",
            "-u", "none", "-T", "none", "-U", "none",
            "--pid", pasta_pid_file,
            *(spec or ["-t", "none"])]
    script = os.path.join(state, "pasta.sh")
    with open(script, "w") as f:
        f.write(shlex_join(args) + "\n")
    run_in_nsd(run_root, script, os.path.join(state, "pasta.log"))

    def _ready():
        try:
            with open(pasta_pid_file) as f:
                return _pid_alive(int(f.read().strip()))
        except (OSError, ValueError):
            return False

    if wait_until(_ready, 2.0, 0.05):
        with open(state_file, "w") as f:
            json.dump({"aar_pid": aar_pid, "ports": ports}, f)


def refresh_aardvark(run_root: str, netname: str, entries, port: int = 53,
                     force: bool = False, ports=None):
    """Write the network DNS config (aardvark text format) and keep aardvark
    resident in the shared netns (127.0.0.1:<port>; containers point at it
    via resolv.conf).

    entries: [(container_id, [names...])] — running containers only.
    ports: published ports of the network's running containers (passed to
    pasta for the shared netns); None preserves the existing configuration.
    Config changes hot-reload via SIGHUP (aardvark-native).
    """
    d = dns_config_dir(run_root, netname)
    _write_dns_config(d, netname, entries)
    state = os.path.join(run_root, "netns", f"net-{netname}")
    os.makedirs(state, exist_ok=True)
    pid_file = os.path.join(state, "aardvark.pid")
    if force:
        _restart_forced(pid_file, d, port)
    pid = _read_live_pid(pid_file)
    if not pid:
        pid = _find_aardvark_pid(d, port)
        if pid:
            with open(pid_file, "w") as f:
                f.write(str(pid))
    if pid:
        try:
            os.kill(pid, signal.SIGHUP)
            _ensure_pasta(run_root, netname, state, pid, ports)
            return {"netns": f"/proc/{pid}/ns/net", "pid": pid}
        except OSError:
            pid = None
    _restart_forced(pid_file, d, port)
    _launch_aardvark(run_root, netname, d, state, port)
    pid = _wait_aardvark_up(pid_file, d, port)
    if pid:
        pid = _confirm_alive(pid)
    if pid:
        _ensure_pasta(run_root, netname, state, pid, ports)
        return {"netns": f"/proc/{pid}/ns/net", "pid": pid, "impl": "aardvark"}
    raise NetworkError(
        f"aardvark-dns failed to start for network {netname} "
        f"(need podman's aardvark-dns; see "
        f"{os.path.join(state, 'aardvark.log')})")
