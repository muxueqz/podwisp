"""Container exec: chroot-based command execution inside the container view."""

import json
import os
import signal
import subprocess
import sys
from shlex import join as shlex_join

from lib import net
from lib.util import overlay_opts, wait_until

from .common import no_such_container_msg
from . import netops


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
        # A ps-shown hex id prefix may have resolved here; the bundle, crun
        # state and netns paths are all keyed by the real container name
        name = meta.get("name") or name
        bundle = os.path.join(self.bundles, name)
        rootfs = os.path.join(bundle, "rootfs")
        if not os.path.isdir(rootfs):
            # containers.json still knows the container but its bundle is
            # gone (wiped state): fail clearly instead of leaking the chroot
            # helper's traceback
            print(f"Error: container state missing ({rootfs}); state may have "
                  f'been wiped — recreate with "podwisp run"', file=sys.stderr)
            return 125
        if not command:
            # podman order: container existence/state first, then command
            print("Error: must provide a non-empty command to start an exec "
                  "session: invalid argument", file=sys.stderr)
            return 125
        workdir = workdir or meta.get("cwd") or "/"

        # Env: image Env + exec env (the latter wins)
        env_map = {}
        if meta.get("image"):
            img_env = (self.store.image_config(meta["image"])
                       .get("config", {}) or {}).get("Env") or []
            for kv in img_env:
                k, _, v = kv.partition("=")
                env_map[k] = v
        for kv in env or []:
            k, _, v = kv.partition("=")
            env_map[k] = v
        env_map.setdefault("PATH", "/usr/local/sbin:/usr/local/bin:"
                           "/usr/sbin:/usr/bin:/sbin:/bin")

        lines = []
        if self.overlay_ok and meta.get("image"):
            img_dir = self.store.image_dir(meta["image"])
            ovl = overlay_opts(f"{img_dir}/rootfs",
                               f"{bundle}/upper", f"{bundle}/work")
            lines.append(
                f"mount -t overlay overlay -o {ovl} {rootfs} || "
                "{ echo 'podwisp: exec: overlay mount failed' >&2; exit 125; }")
        # Replay bind mounts: mounted at the destination inside the rootfs
        # (visible after chroot)
        for m in meta.get("mounts", []):
            dst = rootfs + m["destination"]
            lines.append(f"mkdir -p {shlex_quote(dst)} 2>/dev/null")
            opt = ",ro" if not m.get("rw") else ""
            lines.append(f"mount --bind -o bind{opt} {shlex_quote(m['source'])} "
                         f"{shlex_quote(dst)} 2>/dev/null")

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
            (f"exec python3 -c {shlex_quote(py)} {shlex_quote(rootfs)} "
             f"{shlex_quote(workdir)} {shlex_quote(json.dumps(env_map))} "
             f"{shlex_join(command)}")
        cmd = ["unshare", "--user", "--map-root-user", "--mount",
               "--", "sh", "-c", inner]
        if meta.get("net_driver") == "shared":
            # Pre-check: the DNS server may have died with nsd/churn -> if
            # un-joinable, force-restart it
            pid_file = os.path.join(self.run_root, "netns",
                                    f"net-{meta['network']}", "aardvark.pid")
            if not net.netns_joinable_from_nsd(self.run_root, pid_file):
                net.refresh_aardvark(self.run_root, meta["network"],
                                     [(name, [name])], force=True)
            # Shared netns: the host side cannot setns (the network belongs
            # to nsd's user-ns) -> nsenter into the network netns inside nsd
            # before executing; output goes to a log file and a done-marker
            # carries the exit code back
            state = os.path.join(self.run_root, "netns", name)
            os.makedirs(state, exist_ok=True)
            script_path = os.path.join(state, "exec.sh")
            log_path = script_path + ".log"
            done = script_path + ".done"
            try:
                os.unlink(done)
            except OSError:
                pass
            with open(script_path, "w") as f:
                f.write("NS_PID=$(cat " + pid_file + "); "
                        "nsenter --net=/proc/$NS_PID/ns/net -- "
                        "unshare --user --map-root-user --mount -- sh -c "
                        + shlex_quote(inner) + "\n"
                        "echo $? > " + done + "\n")
            net.run_in_nsd(self.run_root, script_path, log_path)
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
        # Serving (remote) execution needs the child output relayed to the client
        if getattr(self, "capture_output", False):
            ret = subprocess.run(cmd, capture_output=True, text=True)
            if ret.stdout:
                sys.stdout.write(ret.stdout)
            if ret.stderr:
                sys.stderr.write(ret.stderr)
            return ret.returncode
        # Local path: inherited stdio (interactive sessions work without a
        # pty since the child shares the real terminal). Forward SIGINT/
        # SIGTERM to the child so podwisp stays alive to reap it and return
        # the real exit code — the terminal's group SIGINT would otherwise
        # kill podwisp first and lose it.
        import signal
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

