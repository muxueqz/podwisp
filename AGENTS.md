# AGENTS.md — podwisp

轻量级无守护进程容器引擎，定位是 Docker/Podman 的轻量替代。实现兼容的 CLI 与 Docker Engine API 接口，使 podman-compose 和 docker CLI 可直接使用；单文件 zipapp 发布，零第三方运行时依赖（Python ≥3.11）。

## 命令

- 全部测试：`sh tests/run.sh`（纯单元/假 crun，无需真容器或网络）
- 单个测试：`python3 -m unittest tests.test_refactor.TestClass.test_method -v`
- 测试临时目录：`PODWISP_TEST_TMP=/tmp/ai-tmp/podwisp-$(date +%Y%m%d)/test-tmp sh tests/run.sh`
- 构建单文件：`python3 build.py` → `dist/podwisp`（+ `.sha256`）；冒烟：`dist/podwisp --version`
- pip 安装：`pip install .`（入口 `podwisp`；已验证）
- 无 lint/typecheck 配置，不要编造门禁；仓库没有 CI 测试流水线（只有 tag 构建）

## 架构地图（真实入口）

- `podwisp.py`：只做 `main()`、COMMANDS 表、`_Lazy` 延迟初始化、远程转发、帮助打印；命令实现不在这里
- `lib/commands/`：CLI 命令实现（`__init__.py` 是唯一注册表；container/image 为 facade，实现拆在 container_{lifecycle,query,fs}.py、exec.py、image_{query,build,transfer}.py；`cmd_container` 懒导入 COMMANDS 避免循环）
- `lib/cliutil.py`：die/die_error/die_usage、组子命令分发、统一 flag 解析（`_parse_simple_flags`）、帮助/用法表
- `lib/engine.py`：CLI 与 serve 共用的只读模型（inspect/list/模板渲染）+ 生命周期写操作（start/stop/restart/wait/remove）
- `lib/state.py`：containers.json 唯一真相与唯一写入方（原子写、flock、可重入事务、按 stat 缓存）
- `lib/runtime/` 包：OCI 运行时（`core` 状态/查询、`lifecycle` 生命周期、`exec` chroot 执行、`oci` spec 构造、`netops` 网络编排）；`lib/store/` 包：`core` 本地镜像/ref/卷、`registry` pull/auth、`reference` 引用解析、`tarstream` 流式解包；`lib/net/` 包：`nsd`、`aardvark`、`backends`(netavark/CNI)、`config`、`ports`(端口映射/网络包装)；`lib/build.py`：Dockerfile 解释器
- `lib/config.py`：config.toml 单次缓存读、run_root 解析、proxy 设置（三者同源）
- `podwisp_serve.py`：Docker Engine API 兼容接口；状态挂在 `UnixHTTPServer` 实例上，不要用类属性

## 改代码前必读

- `docs/contract.md` 是 podman-compose 行为契约（退出码、输出文案、参数语义），行为变更必须同步改它；与真实 podman 不一致时先用本机 `podman` 实测退出码再对齐（有些缺失对象是 rc=1 不是 125）
- 退出码即 API：缺失容器统一 `Error: no container with name or ID "X" found: no such container` + 125；多名字命令逐个执行、失败不中断、汇总 125

## 易踩坑（本仓特有）

- 状态单一真相：containers.json 是唯一持久化状态（bundle 里的旧 meta.json 已不再写，仅在 containers.json 缺失时由 `import_legacy_bundles` 一次性迁移）；**只能**通过 `ContainerState` 方法写（put_container/insert_container/update_container/rename_entry/locked()），不要手写文件；create 判重必须在锁内插入
- 容器 id = sha256(name)，≥12 位 hex 前缀在所有命令可解析（`require()`/`_canon()`）；改名/删除要同步 bundle 目录与 crun 状态目录，且 rename 失败要回滚 state
- `_Lazy` 包装的 rt/store：不碰 runtime 的命令不要触发实例化（overlay 探测要起子进程）；serve 的 `/podwisp/cli` 每个请求起子进程执行 CLI（`podwisp_serve.run_cli_argv`），不再重定向全局 stdout、也不持全局锁——不要在请求线程里改 `sys.stdout`
- overlay 探测有缓存：进程内 + run_root 下 `.overlay-probe` 标记；环境变了用 `PODWISP_FORCE_PROBE=1`
- 容器状态先读 `crun-root/<name>/status` 文件（带 init pid 存活复核），读不到才起 `crun state` 子进程——不要绕开它直接拼状态
- ref 文件名是 `ref.replace("/", "_")` 有损映射，权威映射在 `refs/index.json`（保留名，勿占用）；新代码用 `Store.list_refs_detailed()`，不要自己解析文件名启发式
- `Store.image_config()` 返回深拷贝可安全修改；config.json 被 build 覆写时缓存靠 stat 变化失效
- 生成的 shell 脚本字符串：路径一律经 `lib.util.shq`，overlay 选项串整体引用；路径含空格时裸拼接必然出错
- 版本号单一来源：`lib/__init__.py` 的 `__version__`（`podwisp.VERSION` 与 `build.py` 均引用它，`pyproject.toml` 用 dynamic attr 读取）
- `build.py` 的 `STAGED` 列表决定 zipapp 内容：新增顶层模块/包必须加进去，否则发布包缺文件；`pyproject.toml` 用 `packages.find include=["lib*"]` 自动收录子包（新增 `lib/` 子包后需 pip 安装冒烟）
- 网络路径（nsd keeper/netns 归属）依赖 rootless 嵌套约束，改 `lib/net/`（尤其 `nsd.py`/`aardvark.py`）前先读 `lib/net/__init__.py` 头部设计说明，pasta 是默认路径

## 测试与验证习惯

- 运行时测试用假 crun 脚手架（`tests/test_refactor.py` 的 `FAKE_CRUN`）：记录每次调用、维护状态 DB，可断言子进程调用次数；不要为单测起真容器
- 子进程冒烟必须隔离 HOME/XDG_RUNTIME_DIR/socket 到 `/tmp/ai-tmp/podwisp-[yyyymmdd]/` 下（home/xdg/sock/build/logs 子目录；今日即 `podwisp-20261231`），不要碰真实 `~/.local/share/podwisp`
- 提交前门禁：`sh tests/run.sh` 全绿 + 该项冒烟；本工作区约定每完成一项单独 commit，只 `git add` 具体文件（仓库有未跟踪的 `PLAN.md`，勿用 `git add -A` 一并扫入）
