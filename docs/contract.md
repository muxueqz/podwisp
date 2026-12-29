# podman-compose 接口契约（shim 必须实现的最小集合）

来源：containers/podman-compose v1.6.0 源码分析（5913 行）。

## 调用方式

- `--podman-path <path>` 可指向 podwisp（可执行文件即可，会被 realpath）
- 启动时先调 `<shim> --version`，输出被解析出版本号（< 4.6.0 走旧逻辑；返回
  `podwisp version 0.1.0` 即可视为新版本）
- 所有调用形如 `<shim> [全局参数] <子命令> [参数]`，同步子进程，退出码敏感

## 子命令与关键期望

| 子命令 | 关键参数/期望 |
|---|---|
| `--version` | stdout 含版本号 |
| `pull <img>` | 退出码 0 即成功 |
| `build <args>` | 透传 build args（第一版可回 buildah 后端） |
| `create <args>` | 创建不启动；退出码 0；需支持 `-d` 语义参数（--name 等） |
| `start <names...>` | 启动已创建容器 |
| `stop <names...>` | 停止 |
| `rm <names...>` | 删除 |
| `kill <names...>` | 发信号 |
| `wait <args>` | `wait --condition=stopped <name>` 阻塞至停止 |
| `ps` | 列表 |
| `inspect` | ① `inspect --format={{.State.Status}} <names>` → �行一个状态
  （running/exited/created…，按容器名顺序）；② `inspect -t image -f {{.Id}} <img>`
  → 图片 ID；③ `inspect <name>` → 完整 JSON 数组 |
| `exec <ctr> <cmd>` | 在容器内执行，透传退出码 |
| `logs <ctr>` | 日志（可先空实现/透传文件） |
| `pod exists <name>` / `pod create ...` | 退出码判存在；create 接受后忽略 |
| `network exists <name>` / `network create ...` | 同上 |
| `volume inspect <name>` / `volume create ...` | inspect 失败视为不存在 |
| `images` | 镜像列表 |
| `cp` / `push` / `secret` | 低频，第一版可返回明确错误 |

## pod 模型

podman-compose 默认为项目建 pod（`pod create` + `--pod=` 参数）。shim 策略：
`pod create/exists` 接受并忽略，容器真实以扁平方式管理（host 网络下无差异）。
