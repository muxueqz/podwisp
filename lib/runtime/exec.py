"""Container exec: chroot-based command execution inside the container view."""

import json
import os
import signal
import subprocess
import sys
from shlex import join as shlex_join

from lib import net
from lib.util import wait_until

from . import netops
from .common import no_such_container_msg


def _build_env_map(rt, meta: dict, env) -> dict:
    """Image Env + exec env (the latter wins) + default PATH."""
    env_map = {}
    if meta.get("image"):
        img_env = (rt.store.image_config(meta["image"])
                   .get("config", {}) or {}).get("Env") or []
        for kv in img_env:
            k, _, v = kv.partition("=")
            env_map[k] = v
    for kv in env or []:
        k, _, v = kv.partition("=")
        env_map[k] = v
    env_map.setdefault("PATH", "/usr/local/sbin:/usr/local/bin:"
                       "/usr/sbin:/usr/bin:/sbin:/bin")
    return env_map


def _build_exec_inner(rt, meta: dict, bundle: str, rootfs: str,
                      env_map: dict, workdir: str, command: list) -> str:
    """Shell script run inside the user+mount ns: mount overlay, replay
    bind mounts, then chroot+exec the command via python3."""
    lines = []
    if rt.overlay_ok and meta.get("image"):
        img_dir = rt.store.image_dir(meta["image"])
        lines.append(netops.overlay_mount_cmd(
            f"{img_dir}/rootfs", f"{bundle}/upper", f"{bundle}/work", rootfs) +
            " || { echo 'podwisp: exec: overlay mount failed' >&2; exit 125; }")
    for m in meta.get("mounts", []):
        dst = rootfs + m["destination"]
        lines.append(f"mkdir -p {netops.shq(dst)} 2>/dev/null")
        opt = ",ro" if not m.get("rw") else ""
        lines.append(f"mount --bind -o bind{opt} {netops.shq(m['source'])} "
                     f"{netops.shq(dst)} 2>/dev/null")
    # chroot is executed by python3 (the host may lack a chroot binary):
    # os.chroot -> chdir -> resolve absolute path inside the container -> execve
    py = ("import os,sys,json;"
          "root=sys.argv[1];wd=sys.argv[2];envm=json.loads(sys.argv[3]);"
          "cmd=sys.argv[4:];"
          "os.chroot(root);"
          "os.chdir(wd) if os.path.isdir(wd) else os.chdir('/');"
          "a=cmd[0];"
          "a=[d.rstrip('/')+'/'+a for d in envm.get('PATH','').split(':')"
          " if os.path.isfile(d.rstrip('/')+'/'+a)] or cmd;"
          "os.execve(a[0],cmd,envm)")
    inner = ("; ".join(lines) + "; " if lines else "") + \
        (f"exec python3 -c {netops.shq(py)} {netops.shq(rootfs)} "
         f"{netops.shq(workdir)} {netops.shq(json.dumps(env_map))} "
         f"{shlex_join(command)}")
    return inner


def _run_shared_netns(rt, name: str, meta: dict, inner: str) -> int:
    """Shared netns: host cannot setns; nsenter inside nsd via a script
    file and a done-marker carrying the exit code back."""
    pid_file = netops.dns_pid_file(rt.run_root, meta["network"])
    if not net.netns_joinable_from_nsd(rt.run_root, pid_file):
        net.refresh_aardvark(rt.run_root, meta["network"],
                             [(name, [name])], force=True)
    state = os.path.join(rt.run_root, "netns", name)
    os.makedirs(state, exist_ok=True)
    script_path = os.path.join(state, "exec.sh")
    log_path = script_path + ".log"
    done = script_path + ".done"
    try:
        os.unlink(done)
    except OSError:
        pass
    with open(script_path, "w") as f:
        f.write("NS_PID=$(cat " + netops.shq(pid_file) + "); "
                "nsenter --net=/proc/$NS_PID/ns/net -- "
                "unshare --user --map-root-user --mount -- sh -c "
                + netops.shq(inner) + "\n"
                "echo $? > " + netops.shq(done) + "\n")
    net.run_in_nsd(rt.run_root, script_path, log_path)
    code = 1
    if wait_until(lambda: os.path.exists(done), 60, 0.1):
        try:
            with open(done) as f:
                code = int(f.read().strip())
        except (OSError, ValueError):
            code = 1
    try:
        with open(log_path) as f:
            sys.stdout.write(f.read())
    except OSError:
        pass
    return code


def _run_local(cmd: list, capture_output: bool) -> int:
    """Run the wrapped command; capture output when serving remote clients,
    otherwise inherit stdio and forward SIGINT/SIGTERM to the child."""
    if capture_output:
        ret = subprocess.run(cmd, capture_output=True, text=True)
        if ret.stdout:
            sys.stdout.write(ret.stdout)
        if ret.stderr:
            sys.stderr.write(ret.stderr)
        return ret.returncode
    proc = subprocess.Popen(cmd)

    def _forward(signum, _frame):
        try:
            proc.send_signal(signum)
        except ProcessLookupError:
            pass

    old_int = signal.signal(signal.SIGINT, _forward)
    old_term = signal.signal(signal.SIGTERM, _forward)
    try:
        return proc.wait()
    finally:
        signal.signal(signal.SIGINT, old_int)
        signal.signal(signal.SIGTERM, old_term)


class ExecMixin:
    def exec(self, name: str, command: list, env=None, workdir=None) -> int:
        """exec: rebuild the container's mount view (overlay + binds inside an
        unshare) and run the command via chroot.

        crun exec is not used: the container init lives in a mount ns inside a
        user-ns, and a host-side crun exec setns gets Permission denied. The
        chroot approach has no such limitation.
        """
        meta = self.get(name)
        if not meta:
            print(f"Error: {no_such_container_msg(name)}", file=sys.stderr)
            return 125
        name = meta.get("name") or name
        bundle = os.path.join(self.bundles, name)
        rootfs = os.path.join(bundle, "rootfs")
        if not os.path.isdir(rootfs):
            print(f"Error: container state missing ({rootfs}); state may have "
                  f'been wiped — recreate with "podwisp run"', file=sys.stderr)
            return 125
        if not command:
            # podman order: container existence/state first, then command
            print("Error: must provide a non-empty command to start an exec "
                  "session: invalid argument", file=sys.stderr)
            return 125
        workdir = workdir or meta.get("cwd") or "/"
        env_map = _build_env_map(self, meta, env)
        inner = _build_exec_inner(self, meta, bundle, rootfs, env_map,
                                  workdir, command)
        cmd = ["unshare", "--user", "--map-root-user", "--mount",
               "--", "sh", "-c", inner]
        if meta.get("net_driver") == "shared":
            return _run_shared_netns(self, name, meta, inner)
        return _run_local(cmd, getattr(self, "capture_output", False))
