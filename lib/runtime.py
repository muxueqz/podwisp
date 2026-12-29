"""podwisp 运行层：OCI runtime 抽象（默认 crun）+ 容器生命周期 + 状态管理。

布局（run_root，默认 ~/.local/run/podwisp）：
    bundles/<name>/config.json   OCI runtime 配置
    bundles/<name>/rootfs        overlayfs merged 挂载点（运行期间）
    bundles/<name>/upper/        容器可写层
    bundles/<name>/meta.json     podwisp 元数据（镜像、挂载、网络、labels）
    containers.json              全局容器表 {name: meta}
"""

import json
import os
import shutil
import subprocess
import sys
from shlex import join as shlex_join

from lib import net
from lib.store import Store


class Runtime_(Exception):
    pass


class RuntimeError_(Exception):
    pass


class ContainerRuntime:
    """任意 OCI runtime（crun/runc/youki/krun）的统一封装。"""

    def __init__(self, runtime: str = "crun", run_root: str = None, store: Store = None):
        self.runtime = runtime
        self.run_root = os.path.expanduser(run_root or "~/.local/run/podwisp")
        self.store = store
        self.bundles = os.path.join(self.run_root, "bundles")
        os.makedirs(self.bundles, exist_ok=True)
        self.containers_file = os.path.join(self.run_root, "containers.json")
        self.overlay_ok = self._probe_overlay()

    # ---------- 元数据 ----------

    def _load_containers(self) -> dict:
        if os.path.exists(self.containers_file):
            with open(self.containers_file) as f:
                return json.load(f)
        return {}

    def _save_containers(self, ctrs: dict):
        tmp = self.containers_file + ".tmp"
        with open(tmp, "w") as f:
            json.dump(ctrs, f, indent=2)
        os.replace(tmp, self.containers_file)

    def _meta_path(self, name: str) -> str:
        return os.path.join(self.bundles, name, "meta.json")

    def get(self, name: str):
        return self._load_containers().get(name)

    def list(self):
        return self._load_containers()

    # ---------- bundle 构建 ----------

    def _unshare_run_cmd(self, bundle: str, crun_args: list) -> list:
        """rootless：在 user+mount namespace 内挂 overlay 后启动 crun。

        overlay mount 需要特权，但在 user namespace 内以映射 root 执行即可。
        挂载发生在 crun 及其子进程继承的 mount namespace 里，随容器进程存活。
        """
        ovl = (f"lowerdir={self.store.image_dir(self._bundle_image(bundle))}/rootfs,"
               f"upperdir={bundle}/upper,workdir={bundle}/work,userxattr")
        crun_args = list(crun_args)
        if self.overlay_ok:
            inner = (f"mount -t overlay overlay -o {ovl} {bundle}/rootfs "
                     f"&& exec {self.runtime} --root {self.run_root}/crun-root "
                     f"{' '.join(crun_args)}")
        else:
            inner = f"exec {self.runtime} --root {self.run_root}/crun-root {' '.join(crun_args)}"
        return ["unshare", "--user", "--map-root-user", "--mount", "--", "sh", "-c", inner]

    def _start_cmd(self, name: str, detach: bool) -> list:
        """完整启动命令：unshare(user+mount) → overlay → [netns 包装] → crun。"""
        bundle = os.path.join(self.bundles, name)
        meta = self.get(name)
        network = meta.get("network", "host") if meta else "host"
        ports = meta.get("ports", []) if meta else []
        crun_args = ["run", "--bundle", bundle, name]
        if detach:
            # --detach 是 run 的子命令选项，须置于 run 之后
            crun_args.insert(1, "--detach")
        base_cmd = self._crun_cmd(*crun_args)
        wrapped = net.wrap_network_cmd(network, base_cmd, ports)
        ovl = (f"lowerdir={self.store.image_dir(meta['image'])}/rootfs,"
               f"upperdir={bundle}/upper,workdir={bundle}/work,userxattr")
        if self.overlay_ok:
            inner = (f"mount -t overlay overlay -o {ovl} {bundle}/rootfs "
                     f"&& exec {shlex_join(wrapped)}")
            return ["unshare", "--user", "--map-root-user", "--mount", "--", "sh", "-c", inner]
        inner = f"exec {shlex_join(wrapped)}"
        return ["sh", "-c", inner]

    def _probe_overlay(self) -> bool:
        """探测当前环境是否支持 user-ns 内 overlay 挂载（upperdir 的 FS 有限制）。"""
        import tempfile
        base = os.path.join(self.run_root, ".probe")
        os.makedirs(os.path.join(base, "u"), exist_ok=True)
        os.makedirs(os.path.join(base, "w"), exist_ok=True)
        os.makedirs(os.path.join(base, "m"), exist_ok=True)
        ret = subprocess.run(
            ["unshare", "--user", "--map-root-user", "--mount", "--", "sh", "-c",
             f"mount -t overlay overlay -o lowerdir={base}/l,upperdir={base}/u,"
             f"workdir={base}/w,userxattr {base}/m 2>/dev/null; "
             f"rc=$?; umount {base}/m 2>/dev/null; exit $rc"],
            capture_output=True,
        )
        # lowerdir 不存在也报错，所以用 /bin 作为 lower 再试一次
        if ret.returncode != 0:
            ret = subprocess.run(
                ["unshare", "--user", "--map-root-user", "--mount", "--", "sh", "-c",
                 f"mount -t overlay overlay -o lowerdir=/bin,upperdir={base}/u,"
                 f"workdir={base}/w,userxattr {base}/m && umount {base}/m"],
                capture_output=True,
            )
        return ret.returncode == 0

    def _bundle_image(self, bundle: str) -> str:
        """从 bundle 的 meta.json 读镜像 id。"""
        with open(os.path.join(bundle, "meta.json")) as f:
            return json.load(f)["image"]

    def _write_config_json(self, bundle: str, image_cfg: dict, args: dict):
        """合并镜像 config 与 run 参数生成 OCI config.json。"""
        cfg = image_cfg.get("config", {}) or {}
        env = list(cfg.get("Env") or [])
        env.extend(args.get("env") or [])
        entrypoint = list(cfg.get("Entrypoint") or [])
        cmd = list(cfg.get("Cmd") or [])
        if args.get("command"):
            # 覆盖命令：全量替换 Cmd；若指定了 entrypoint 语义则保留
            cmd = args["command"]

        mounts = []
        for m in args.get("mounts") or []:
            mounts.append({
                "destination": m["destination"],
                "type": "bind",
                "source": m["source"],
                "options": ["rbind", "rw"] if m.get("rw") else ["rbind", "ro"],
            })

        spec = {
            "ociVersion": "1.0.2",
            "process": {
                "terminal": False,
                "user": {"uid": 0, "gid": 0},
                "args": (entrypoint + cmd) or ["/bin/sh"],
                "env": env,
                "cwd": cfg.get("WorkingDir") or args.get("workdir") or "/",
                "capabilities": {},
            },
            "root": {"path": "rootfs", "readonly": False},
            "hostname": args.get("hostname") or args["name"],
            "mounts": [
                # rootless（user-ns 内）无法挂载 proc/sysfs，改为 bind 宿主视图
                {"destination": "/proc", "type": "bind", "source": "/proc",
                 "options": ["rbind", "nosuid", "noexec"]},
                {"destination": "/dev", "type": "tmpfs", "source": "tmpfs",
                 "options": ["nosuid", "strictatime", "mode=755", "size=65536k"]},
                *mounts,
            ],
            "linux": {
                # pid/mount ns 由外层 unshare 提供；user-ns 内嵌套挂 proc 不可行
                "namespaces": [{"type": "uts"}],
            },
        }
        # host 网络 = 不加 network namespace（继承宿主）；
        # pasta/none 模式：netns 由 pasta/unshare 包装在启动时创建，
        # 仅当存在 netns keeper（ns 路径）时才在 config 中声明加入
        if args.get("network") != "host":
            ns = args.get("ns") or {}
            if ns.get("netns"):
                spec["linux"]["namespaces"] += [
                    {"type": "network", "path": ns["netns"]},
                    {"type": "user", "path": ns["userns"]},
                    {"type": "mount", "path": ns["mntns"]},
                ]
        with open(os.path.join(bundle, "config.json"), "w") as f:
            json.dump(spec, f, indent=2)

    # ---------- 生命周期 ----------

    def create(self, name: str, image_id: str, image_cfg: dict, args: dict) -> str:
        """创建容器（不启动）。返回容器名。"""
        ctrs = self._load_containers()
        if name in ctrs:
            raise RuntimeError_(f"container {name} already exists")
        bundle = os.path.join(self.bundles, name)
        os.makedirs(os.path.join(bundle, "upper"), exist_ok=True)
        os.makedirs(os.path.join(bundle, "work"), exist_ok=True)

        if self.overlay_ok and args.get("network", "host") == "host":
            # host 网络：overlay 挂载在启动时的 unshare user+mount ns 内完成
            merged = os.path.join(bundle, "rootfs")
            os.makedirs(merged, exist_ok=True)
            args["ns"] = None
        elif self.overlay_ok:
            # 非 host 网络：netns keeper 持有 user+mount+net ns 并挂好 overlay，
            # 容器通过 config.json 的 ns path 加入
            merged = os.path.join(bundle, "rootfs")
            os.makedirs(merged, exist_ok=True)
            keeper = net.start_keeper(
                self.run_root, name,
                {"lower": self.store.image_dir(image_id) + "/rootfs",
                 "upper": os.path.join(bundle, "upper"),
                 "work": os.path.join(bundle, "work"),
                 "merged": merged})
            args["ns"] = keeper
        else:
            # 环境不支持 overlay（upperdir FS 限制）时回退为复制 rootfs
            rootfs_src = self.store.image_dir(image_id) + "/rootfs"
            shutil.copytree(rootfs_src, os.path.join(bundle, "rootfs"),
                            symlinks=True, dirs_exist_ok=True)
            args["ns"] = None

        self._write_config_json(bundle, image_cfg, {**args, "name": name})

        meta = {
            "name": name,
            "image": image_id,
            "image_ref": args.get("image_ref"),
            "status": "created",
            "detach": args.get("detach", False),
            "rm": args.get("rm", False),
            "network": args.get("network", "host"),
            "ports": args.get("ports", []),
            "mounts": args.get("mounts", []),
            "keeper": args.get("ns"),
        }
        os.makedirs(bundle, exist_ok=True)
        with open(self._meta_path(name), "w") as f:
            json.dump(meta, f, indent=2)
        ctrs[name] = meta
        self._save_containers(ctrs)
        return name

    def _crun_cmd(self, *cmd_args) -> list:
        """crun 全局参数：状态目录指向用户可写路径（rootless）。"""
        return [self.runtime, "--root", os.path.join(self.run_root, "crun-root"), *cmd_args]

    def _crun(self, *cmd_args, check=True):
        ret = subprocess.run(self._crun_cmd(*cmd_args), capture_output=True, text=True)
        if check and ret.returncode != 0:
            raise RuntimeError_(
                f"{self.runtime} {' '.join(cmd_args[:2])}: {ret.stderr.strip() or ret.stdout.strip()}")
        return ret

    def start(self, name: str):
        """启动容器。非 host 网络先附加 pasta，再普通 crun run（ns 由 config 声明）。"""
        ctrs = self._load_containers()
        meta = ctrs.get(name)
        if not meta:
            raise RuntimeError_(f"no such container: {name}")
        bundle = os.path.join(self.bundles, name)
        if meta["status"] == "created" and meta.get("detach"):
            if meta.get("keeper") and meta["network"] != "host":
                # 非 host 网络：keeper 已挂好 overlay 并持有 netns，附加 pasta
                net.pasta_attach(meta["keeper"]["netns"], meta["keeper"]["userns"],
                                 meta.get("ports", []),
                                 log_path=os.path.join(self.run_root, "netns", name, "pasta.log"))
                cmd = self._crun_cmd("run", "--detach", "--bundle", bundle, name)
                # detached 子进程会存活，stdout/stderr 必须脱离管道（否则挂起）
                ret = subprocess.run(cmd, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL)
                if ret.returncode != 0:
                    raise RuntimeError_(f"start {name}: {ret.stderr.strip()}")
            else:
                # host 网络：pasta 需随容器进程存活，crun 前台 + Popen 后台化
                cmd = self._start_cmd(name, detach=False)
                err_log = open(os.path.join(self.run_root, f"start-{name}.log"), "w")
                proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                        stderr=err_log, start_new_session=True)
                import time
                time.sleep(0.5)
                if proc.poll() is not None:
                    err_log.close()
                    raise RuntimeError_(f"start {name}: exited rc={proc.returncode}, "
                                        f"see start-{name}.log")
                err_log.close()
                # 注意：不在 config 中补写容器的 mount ns——宿主侧对其无
                # CAP_SYS_ADMIN，crun exec 的 setns 会失败；exec 改为在
                # exec() 中重建相同的 unshare+overlay 挂载视图
        else:
            self._crun("start", "--bundle", bundle, name)
        meta["status"] = "running"
        ctrs[name] = meta
        self._save_containers(ctrs)

    def foreground_cmd(self, name: str) -> list:
        """前台运行：返回启动命令（host 走 unshare 包装；非 host 走普通 crun）。"""
        meta = self.get(name)
        if meta and meta.get("keeper") and meta["network"] != "host":
            bundle = os.path.join(self.bundles, name)
            return self._crun_cmd("run", "--bundle", bundle, name)
        return self._start_cmd(name, detach=False)

    def status(self, name: str) -> str:
        try:
            ret = self._crun("state", name)
            state = json.loads(ret.stdout)
            return state.get("status", "unknown").lower()
        except (RuntimeError_, json.JSONDecodeError):
            return "unknown"

    def stop(self, name: str, signal_: str = "TERM"):
        self._crun("kill", name, signal_, check=False)

    def delete(self, name: str):
        self._crun("delete", name, check=False)
        bundle = os.path.join(self.bundles, name)
        # 非 host 网络：先杀 netns keeper（netns 删除后 pasta 自动退出）
        if os.path.isdir(bundle):
            try:
                with open(os.path.join(bundle, "meta.json")) as f:
                    meta = json.load(f)
                keeper = meta.get("keeper")
                if keeper and keeper.get("pid"):
                    net.stop_keeper(keeper["pid"])
            except (OSError, ValueError):
                pass
            subprocess.run(["umount", os.path.join(bundle, "rootfs")], capture_output=True)
            shutil.rmtree(bundle, ignore_errors=True)
        ctrs = self._load_containers()
        ctrs.pop(name, None)
        self._save_containers(ctrs)

    def exec(self, name: str, command: list, env=None, workdir=None) -> int:
        """exec：重建容器挂载视图（unshare 内 overlay + binds）后 chroot 执行。

        不用 crun exec：容器 init 运行在 user-ns 内的 mount ns 中，宿主侧的
        crun exec setns 会 Permission denied。chroot 方案无此限制。
        """
        meta = self.get(name) or {}
        bundle = os.path.join(self.bundles, name)
        rootfs = os.path.join(bundle, "rootfs")
        workdir = workdir or meta.get("cwd") or "/"

        # 环境：镜像 Env + exec env（覆盖）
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
        if self.overlay_ok:
            img_dir = self.store.image_dir(meta["image"])
            ovl = (f"lowerdir={img_dir}/rootfs,upperdir={bundle}/upper,"
                   f"workdir={bundle}/work,userxattr")
            lines.append(f"mount -t overlay overlay -o {ovl} {rootfs}")
        # 重放 bind mounts：挂到 rootfs 内的目标路径（chroot 后可见）
        for m in meta.get("mounts", []):
            dst = rootfs + m["destination"]
            lines.append(f"mkdir -p {shlex_quote(dst)} 2>/dev/null")
            opt = ",ro" if not m.get("rw") else ""
            lines.append(f"mount --bind -o bind{opt} {shlex_quote(m['source'])} "
                         f"{shlex_quote(dst)} 2>/dev/null")

        # chroot 由 python3 执行（宿主可能无 chroot 二进制）：
        # os.chroot -> chdir -> 解析容器内绝对路径 -> execve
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
        # 远程（serve）执行时需捕获输出回传客户端
        if getattr(self, "capture_output", False):
            ret = subprocess.run(cmd, capture_output=True, text=True)
            if ret.stdout:
                sys.stdout.write(ret.stdout)
            if ret.stderr:
                sys.stderr.write(ret.stderr)
            return ret.returncode
        return subprocess.run(cmd).returncode


def shlex_quote(s: str) -> str:
    from shlex import quote
    return quote(s)
