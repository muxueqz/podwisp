"""podwisp 构建层：Python 默认后端——Dockerfile 解释器。

原理（Buildah 简化版）：
- FROM 解析基础镜像；RUN 在 crun 容器中执行（rootfs 为可写副本，无需 overlay）；
  COPY/ADD 直接写入 rootfs；ENV/CMD 等只改 image config。
- 缓存：cache_key = sha256(父 image_id + 指令原文)；命中即跳过。
- 多阶段：FROM ... AS name 记入 stages；COPY --from=name 从对应 rootfs 复制。
- 产物为 podwisp 内部镜像（images/<id>/rootfs + config.json），
  不生成 OCI layer tar（不支持 push）。

不支持：RUN --mount、heredoc、ARG 默认值运算的完整语义、shell 变量展开。
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys

from lib.runtime import RuntimeError_


def parse_dockerfile(path: str) -> list:
    """解析 Dockerfile -> [(instr, args_str), ...]，处理行续接与注释。"""
    raw = []
    with open(path) as f:
        buf = ""
        for line in f:
            line = line.rstrip("\n")
            if line.strip().startswith("#"):
                continue
            buf = buf + line if buf else line
            if buf.rstrip().endswith("\\"):
                buf = buf.rstrip()[:-1] + " "
                continue
            raw.append(buf)
            buf = ""
    if buf.strip():
        raw.append(buf)
    out = []
    for line in raw:
        s = line.strip()
        if not s:
            continue
        instr, _, rest = s.partition(" ")
        out.append((instr.upper(), rest.strip()))
    return out


class BuildError(Exception):
    pass


class PythonBuilder:
    def __init__(self, runtime, store):
        self.runtime = runtime
        self.store = store
        self.stages = {}  # name -> image_id

    # ---------- 工具 ----------

    @staticmethod
    def _cache_key(parent_id: str, instruction: str) -> str:
        return "sha256:" + hashlib.sha256(
            (parent_id + "\n" + instruction).encode()).hexdigest()

    def _image_dir(self, image_id: str) -> str:
        return self.store.image_dir(image_id)

    def _commit(self, cache_key: str, rootfs_src: str, config: dict) -> str:
        """把 rootfs 与 config 提交为新内部镜像，返回 image_id。"""
        img_dir = self._image_dir(cache_key)
        if os.path.isdir(os.path.join(img_dir, "rootfs")):
            return cache_key  # 缓存命中
        tmp = img_dir + ".tmp." + str(os.getpid())
        os.makedirs(tmp, exist_ok=True)
        shutil.copytree(rootfs_src, os.path.join(tmp, "rootfs"),
                        symlinks=True, dirs_exist_ok=True)
        with open(os.path.join(tmp, "config.json"), "w") as f:
            # 与 registry 拉取的镜像同格式：{"config": {...}}
            json.dump({"config": config}, f)
        with open(os.path.join(tmp, "manifest.json"), "w") as f:
            json.dump({"podwispBuilt": True}, f)
        os.replace(tmp, img_dir)
        return cache_key

    def _run_in_container(self, rootfs: str, command: list, env: list):
        """在 crun 容器内执行 RUN 命令（rootfs 为直接可写副本）。"""
        bundle = rootfs + ".bundle"
        os.makedirs(bundle, exist_ok=True)
        spec = {
            "ociVersion": "1.0.2",
            "process": {"terminal": False, "user": {"uid": 0, "gid": 0},
                        "args": command, "env": env, "cwd": "/"},
            "root": {"path": rootfs, "readonly": False},
            "hostname": "build",
            "mounts": [
                {"destination": "/proc", "type": "bind", "source": "/proc",
                 "options": ["rbind", "nosuid", "noexec"]},
                {"destination": "/dev", "type": "tmpfs", "source": "tmpfs",
                 "options": ["nosuid", "strictatime", "mode=755", "size=65536k"]},
            ],
            "linux": {"namespaces": [{"type": "uts"}]},
        }
        with open(os.path.join(bundle, "config.json"), "w") as f:
            json.dump(spec, f)
        inner = (f"exec {self.runtime.runtime} --root "
                 f"{self.runtime.run_root}/crun-root run --bundle {bundle} "
                 f"build-{os.getpid()}")
        ret = subprocess.run(["unshare", "--user", "--map-root-user", "--mount",
                              "--", "sh", "-c", inner])
        if ret.returncode != 0:
            # 失败时不留脏缓存：删除整个工作目录
            shutil.rmtree(rootfs + ".bundle", ignore_errors=True)
            shutil.rmtree(rootfs, ignore_errors=True)
            raise BuildError(f"RUN failed (rc={ret.returncode}): {command}")

    # ---------- 主流程 ----------

    def build(self, context_dir: str, dockerfile: str, tag: str = None) -> str:
        instructions = parse_dockerfile(dockerfile)
        context_dir = os.path.abspath(context_dir)
        cur_id = None        # 当前 image_id（内部镜像）
        cur_rootfs = None
        cfg = {}             # 累积的 image config
        self.stages = {}     # 每次构建重置

        for instr, argstr in instructions:
            if instr == "FROM":
                parts = argstr.split()
                base = parts[0]
                stage_alias = None
                for i, p in enumerate(parts):
                    if p.upper() == "AS" and i + 1 < len(parts):
                        stage_alias = parts[i + 1]
                if base in self.stages:
                    cur_id = self.stages[base]  # stage 引用
                else:
                    cur_id = self.store.resolve(base)
                cur_rootfs = self._image_dir(cur_id) + "/rootfs"
                # 读取基础镜像 config 作为初始值
                cfg = self.store.image_config(cur_id).get("config", {}) or {}
                if stage_alias:
                    self.stages[stage_alias] = cur_id
                continue

            if instr == "ARG":
                continue  # 简化：ARG 不参与缓存键（第一版）

            key = self._cache_key(cur_id, f"{instr} {argstr}")
            cached_dir = self._image_dir(key)
            cached = os.path.isdir(os.path.join(cached_dir, "rootfs"))

            if instr == "RUN":
                if cached:
                    cur_id, cur_rootfs = key, cached_dir + "/rootfs"
                    print(f"  -> cached: {argstr[:40]}", file=sys.stderr)
                    continue
                work = cached_dir  # 直接构建到目标目录（幂等）
                if os.path.isdir(work):
                    shutil.rmtree(work)
                os.makedirs(os.path.join(work, "rootfs"), exist_ok=True)
                shutil.copytree(cur_rootfs, os.path.join(work, "rootfs"),
                                symlinks=True, dirs_exist_ok=True)
                shell_cmd = ["/bin/sh", "-c", argstr]
                self._run_in_container(os.path.join(work, "rootfs"), shell_cmd,
                                       cfg.get("Env") or [])
                cur_id, cur_rootfs = key, os.path.join(work, "rootfs")
                print(f"  -> run: {argstr[:40]}", file=sys.stderr)
                continue

            if instr in ("COPY", "ADD"):
                if cached:
                    cur_id, cur_rootfs = key, cached_dir + "/rootfs"
                    continue
                work = cached_dir
                if os.path.isdir(work):
                    shutil.rmtree(work)
                os.makedirs(os.path.join(work, "rootfs"), exist_ok=True)
                shutil.copytree(cur_rootfs, os.path.join(work, "rootfs"),
                                symlinks=True, dirs_exist_ok=True)
                parts = argstr.split()
                srcs, dest = parts[:-1], parts[-1]
                from_stage = None
                if srcs and srcs[0].startswith("--from="):
                    from_stage = srcs[0].split("=", 1)[1]
                    srcs = srcs[1:]
                for src in srcs:
                    if from_stage:
                        base_src = self._image_dir(
                            self.stages[from_stage]) + "/rootfs"
                        src_path = os.path.join(base_src, src.lstrip("/"))
                    else:
                        src_path = os.path.join(context_dir, src)
                    dst_path = os.path.join(work, "rootfs", dest.lstrip("/"))
                    if os.path.isdir(src_path):
                        shutil.copytree(src_path, dst_path,
                                        symlinks=True, dirs_exist_ok=True)
                    else:
                        os.makedirs(os.path.dirname(dst_path), exist_ok=True)
                        shutil.copy2(src_path, dst_path)
                cur_id, cur_rootfs = key, os.path.join(work, "rootfs")
                continue

            if instr == "ENV":
                if "=" in argstr:
                    # Docker 风格 ENV K=V [K2=V2 ...]（无空格键值对）
                    for kv in argstr.split():
                        cfg["Env"] = (cfg.get("Env") or []) + [kv]
                else:
                    k, _, v = argstr.partition(" ")
                    cfg["Env"] = (cfg.get("Env") or []) + [f"{k}={v.strip()}"]
            elif instr == "CMD":
                cfg["Cmd"] = json.loads(argstr) if argstr.startswith("[") else \
                    ["/bin/sh", "-c", argstr]
            elif instr == "ENTRYPOINT":
                cfg["Entrypoint"] = json.loads(argstr) if argstr.startswith("[") \
                    else [argstr]
            elif instr == "WORKDIR":
                cfg["WorkingDir"] = argstr
            elif instr == "USER":
                cfg["User"] = argstr
            elif instr == "LABEL":
                k, _, v = argstr.partition(" ")
                cfg["Labels"] = dict(cfg.get("Labels") or {}, **{k: v.strip()})
            elif instr == "EXPOSE":
                cfg.setdefault("ExposedPorts", {})[f"{argstr}/tcp"] = {}
            elif instr in ("VOLUME", "HEALTHCHECK", "SHELL"):
                print(f"  -> 跳过不支持的指令 {instr}", file=sys.stderr)
            else:
                print(f"  -> 跳过未知指令 {instr}", file=sys.stderr)

            if cached:
                # 纯 config 指令：沿用缓存的 rootfs
                cur_id, cur_rootfs = key, cached_dir + "/rootfs"

        # 提交最终镜像
        final_id = self._commit(cur_id, cur_rootfs, cfg)
        with open(os.path.join(self._image_dir(final_id), "config.json"), "w") as f:
            # 保持 registry 镜像格式（防止 RUN 直接写入的内部镜像缺包装）
            json.dump({"config": cfg}, f)
        if tag:
            ref_file = os.path.join(self.store.refs, tag.replace("/", "_"))
            with open(ref_file, "w") as f:
                f.write(final_id)
        return final_id
