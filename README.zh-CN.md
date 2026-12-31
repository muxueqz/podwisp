# Podwisp

[English](README.md) | 简体中文

轻量级、无守护进程的 Docker/Podman 替代品。
实现 Docker/Podman CLI 子集，兼容**任意 OCI runtime**
（crun、runc、youki、krun…）。

## 概述

Podwisp 实现 Podman/Docker CLI 子集，使 podman-compose 等工具无需修改即可使用：

```sh
podman-compose --podman-path ./podwisp -f compose.yaml up
```

| 分层 | 说明 |
|---|---|
| CLI 兼容层 | podman shim 子命令（run/ps/exec/rm/…） |
| 存储层 | OCI 布局 + overlayfs lower/upper；同镜像 N 容器共享一份 rootfs |
| 网络层 | host/none → pasta（rootless 默认，含 `-p` 端口映射）→ netavark bridge → CNI invoker |
| 运行层 | 可插拔 OCI runtime（默认 crun） |
| 构建层 | 模块化后端：Python（默认）/ buildah（可选） |
| 服务层 | unix socket + Docker Engine API 子集（serve） |

## 安装

单文件发布（zipapp 格式，目标机只需 Python 3.11+）：

```sh
# 从 GitHub Releases 下载后
chmod +x podwisp && ./podwisp --version
```

或自行构建：

```sh
python3 build.py   # -> dist/podwisp（附 sha256）
```

## 快速开始

```sh
# 拉取镜像并运行一次性容器
./podwisp.py pull alpine:latest
./podwisp.py run --rm alpine:latest echo hello

# 常驻容器 + exec
./podwisp.py run -d --name demo --network=host -v "$PWD:/app:ro" \
    node:lts-alpine sleep 300
./podwisp.py exec demo node --version

# 构建镜像（Python 后端，指令级缓存）
./podwisp.py build -t myapp:latest ./context

# 启动 unix socket 服务，并用 docker CLI 访问
./podwisp.py serve /tmp/podwisp.sock &
docker -H unix:///tmp/podwisp.sock ps

# 以客户端模式使用 serve 服务
./podwisp.py -H /tmp/podwisp.sock ps
PODWISP_SOCKET=/tmp/podwisp.sock podwisp run --rm alpine:latest echo hi
```

## 帮助

```sh
podwisp --help          # 全部命令分组概览
podwisp run --help      # 子命令的用法与参数
```

## 配置

`~/.config/podwisp/config.toml`：

```toml
runtime = "crun"            # 任意 OCI runtime: crun | runc | youki | krun
build_backend = "python"    # python | buildah
network_backend = "pasta"   # pasta | netavark | cni
store_root = "~/.local/share/podwisp"
run_root = ""               # 留空 = 自动解析（见下）
```

`run_root` 解析顺序（取第一个可用项）：`PODWISP_RUN_ROOT` 环境变量 →
`$XDG_RUNTIME_DIR/podwisp` → `/run/user/<uid>/podwisp` → `/tmp/podwisp-<uid>`
→ `~/.local/share/podwisp/run`。当文件系统不适合 overlay upperdir 时，
overlay 探测会自动回退为复制 rootfs 模式。

环境变量：`PODWISP_SOCKET`（serve 监听/客户端连接的 unix socket）、
`PODWISP_PROXY` / `https_proxy`（registry 访问；不再有隐式默认代理，需在 config.toml 配 `proxy` 或设这两个环境变量），CLI 端可用 `-H <路径>`
覆盖环境变量。

## 范围与限制

- 不做 buildx 高级特性（并行 stage、cache-mount）、swarm、镜像签名策略。
- rootless 下 CNI bridge 类插件需要 `CAP_NET_ADMIN`；pasta 是 rootless
  默认网络路径。
- rootless overlayfs 挂载需内核 5.11+（userxattr）。
