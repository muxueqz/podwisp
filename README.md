# Podwisp

轻量级容器引擎：单文件 Python，无守护进程，rootless 优先。

Works with **any OCI runtime** (crun, runc, youki, krun, …).

## 定位

Podwisp 实现 Podman/Docker CLI 子集，使 podman-compose 等现有工具无需修改即可使用：

```sh
podman-compose --podman-path ./podwisp -f compose.yaml up
```

## 架构

| 分层 | 说明 |
|---|---|
| CLI 兼容层 | podman shim 子命令子集（run/ps/exec/rm/…） |
| 存储层 | OCI 布局镜像库 + overlayfs lower/upper；同一镜像多容器磁盘零重复 |
| 网络层 | host/none → pasta（默认 rootless，含 -p 端口映射）→ netavark bridge → CNI invoker |
| 运行层 | 可插拔 OCI runtime（默认 crun），状态自管 |
| 构建层 | 模块化后端：Python 自研（默认）/ buildah（可选） |
| 服务层 | unix socket + Docker Engine API 兼容子集，systemd socket activation 按需启动 |

## 快速开始

```sh
# 拉取镜像并运行
./podwisp.py pull docker.io/library/alpine:latest
./podwisp.py run --rm alpine echo hello

# 常驻容器 + exec
./podwisp.py run -d --name demo --network=host -v "$PWD:/app:ro" node:lts-alpine sleep infinity
./podwisp.py exec demo node -v

# 服务模式（docker CLI 经 socket 使用）
./podwisp.py serve --socket /tmp/podwisp.sock &
docker -H unix:///tmp/podwisp.sock ps
```

## 配置

`~/.config/podwisp/config.toml`：

```toml
runtime = "crun"            # 任意 OCI runtime: crun | runc | youki | krun
build_backend = "python"    # python | buildah
network_backend = "pasta"   # pasta | netavark | cni
store_root = "~/.local/share/podwisp"
run_root = "~/.local/run/podwisp"
```

## 范围与限制

- 不做：buildx 高级特性（并行 stage、cache-mount）、swarm、镜像签名策略
- rootless 下 CNI bridge 类插件受 CAP_NET_ADMIN 限制，降级到 pasta 路径
- rootless overlayfs 挂载需内核 5.11+（userxattr）
