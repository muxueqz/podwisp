"""podwisp 网络层。

模式：
    host        继承宿主网络（直通，无 netns）
    none        独立 netns，无外部连接
    pasta       （默认）netns keeper + pasta --netns 附加（podman 同款模型），
                支持 -p 端口映射
    netavark    多容器 bridge + aardvark-dns（后续实现）
    cni         containernetworking-plugins invoker（后续实现）

设计说明（嵌套环境实测结论）：
    在 unshare user-ns 内部再运行 pasta 会导致 tap 配置失败（容器 netns
    只有 lo）。因此采用 podman 模型：由 host 侧的 keeper 进程持有
    user+mount+net 三个 namespace，pasta 以 --netns/--userns 附加配置网络，
    crun 容器通过 config.json 的 ns path 加入同一组 namespace。
"""

import os
import subprocess

from shlex import join as shlex_join

# overlay 挂载需要 user+mount ns；非 host 网络额外需要 net ns
_KEEPER_UNSHARE = ["unshare", "--user", "--map-root-user", "--mount", "--net"]


def parse_ports(port_args) -> list:
    """解析 -p/--publish 参数列表 -> pasta 转发参数。

    SPEC 语法（pasta -t）：[ADDR/]HOST_PORT:CONTAINER_PORT[/PROTO]
    支持 8080:80、127.0.0.1:8080:80、53:53/udp、动态端口 -p 80（pasta 自动分配）。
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
            # 动态端口：容器端口 -> 宿主自动分配
            pasta_args += ["-t", f"auto:{parts[0]}"]
        elif len(parts) == 2:
            # pasta SPEC：HOST_PORT:CONTAINER_PORT
            pasta_args += ["-t", f"{parts[0]}:{parts[1]}{proto}"]
        else:
            host_ip, host_port, ctr_port = parts[-3], parts[-2], parts[-1]
            pasta_args += ["-t", f"{host_ip}/{host_port}:{ctr_port}{proto}"]
    return pasta_args


def start_keeper(run_root: str, name: str, ovl_opts: dict) -> dict:
    """启动 netns keeper：持有 user+mount+net ns 并挂好 overlay。

    返回 {"pid": int, "netns": path, "userns": path, "mntns": path}。
    容器（crun）通过 config.json 的 ns path 加入；keeper 退出即容器环境销毁。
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
    """pasta 以 --netns 附加到已有 netns（daemonize，随 netns 存活）。

    daemonize 后的子进程会继承管道，因此用 Popen + poll 判断：
    仍在后台运行 = 附加成功；已退出且非零 = 失败。
    stderr 写入 log_path（若提供）以便诊断。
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
    time.sleep(1.0)  # 给 pasta 完成 netns 配置的时间
    rc = proc.poll()
    if rc is None or rc == 0:
        return  # 仍在后台转发中或已正常退出
    detail = ""
    if log_path and os.path.exists(log_path):
        with open(log_path, "r", errors="replace") as f:
            detail = f.read()[-400:]
    raise RuntimeError(f"pasta attach failed: exit {rc} {detail}")


def stop_keeper(pid: int):
    """杀掉 keeper：netns 删除后 pasta 自动退出。"""
    import signal
    try:
        os.kill(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


DEVNULL = subprocess.DEVNULL


def wrap_network_cmd(network: str, crun_args: list, ports: list) -> list:
    """按网络模式包装 crun 启动命令（pasta 命令模式）。

    返回包装后的完整 argv（在 user-ns 内执行）。
    --no-pidns：避免 pasta 的私有 PID ns 导致 crun 容器随父进程退出。
    """
    if network == "host":
        return crun_args
    if network == "none":
        return ["unshare", "--net", "--", *crun_args]
    pasta_args = ["--no-pidns", "--config-net", *parse_ports(ports)]
    return ["pasta", *pasta_args, "--", *crun_args]
