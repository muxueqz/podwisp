"""podwisp 构建层：Python 默认后端——Dockerfile 解释器。

原理（Buildah 简化版）：
- FROM 解析基础镜像；RUN 在 crun 容器中执行（rootfs 为可写副本，无需 overlay）；
  COPY/ADD 直接写入 rootfs；ENV/CMD 等只改 image config。
- 缓存：cache_key = sha256(父 image_id + 指令原文)；命中即跳过。
- 多阶段：FROM ... AS name 记入 stages；COPY --from=name 从对应 rootfs 复制。
- 产物为 podwisp 内部镜像（images/<id>/rootfs + config.json），
  不生成 OCI layer tar（不支持 push）。

ARG 语义：全局/阶段内 ARG 默认值 + CLI --build-arg 覆盖；FROM 支持 ${VAR}/$VAR
展开；ARG 值以环境变量形式暴露给 RUN。RUN --mount 的挂载标志会被剥离执行
（不支持缓存挂载，仅损失缓存层）。仍不支持：heredoc、${VAR:-默认} 运算。
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys

from lib.runtime import RuntimeError_, copy_host_resolv


def parse_dockerfile(path: str) -> list:
    """Dockerfile -> [(instr, args_str, heredocs), ...].

    Handles line continuations and comments. BuildKit heredocs (<<DELIM /
    <<-DELIM) consume the following lines up to the delimiter line; heredocs
    is a list of (delim, body) tuples."""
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
    i = 0
    while i < len(raw):
        s = raw[i].strip()
        i += 1
        if not s:
            continue
        instr, _, rest = s.partition(" ")
        rest = rest.strip()
        heredocs = []
        for m in re.finditer(r"<<-?\s*([A-Za-z_][A-Za-z0-9_]*)", rest):
            delim = m.group(1)
            body_lines = []
            while i < len(raw):
                body = raw[i]
                i += 1
                if body.strip() == delim:
                    break
                body_lines.append(body)
            heredocs.append((delim, "\n".join(body_lines)
                             + ("\n" if body_lines else "")))
        out.append((instr.upper(), rest, heredocs))
    return out


VAR_RE = re.compile(
    r"\$\{([A-Za-z_][A-Za-z0-9_]*)(:?-)([^}]*)\}"
    r"|\$\{([A-Za-z_][A-Za-z0-9_]*)\}"
    r"|\$([A-Za-z_][A-Za-z0-9_]*)")


def expand_vars(text: str, variables: dict) -> str:
    """${NAME}/$NAME expansion; undefined plain variables expand to "".
    Shell-style default operators are supported: ${NAME:-def} uses def when
    the variable is unset or empty, ${NAME-def} only when unset."""
    def repl(m):
        if m.group(1):  # ${NAME:-def} / ${NAME-def}
            name, op, default = m.group(1), m.group(2), m.group(3)
            val = variables.get(name)
            if op == ":-":
                return str(val) if val else default
            return str(val) if val is not None else default
        name = m.group(4) or m.group(5)
        return str(variables.get(name, ""))
    return VAR_RE.sub(repl, text)


def parse_arg(argstr: str):
    """`NAME` / `NAME=default` -> (name, default)；无默认值时 default 为 None。"""
    argstr = argstr.strip()
    if "=" in argstr:
        name, _, default = argstr.partition("=")
        name = name.strip()
        default = default.strip()
        if len(default) >= 2 and default[0] == default[-1] and default[0] in "\"'":
            default = default[1:-1]
        return name, default
    return argstr, None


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
        copy_host_resolv(rootfs)  # apk/pip 等 RUN 步骤需要可用 DNS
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

    def build(self, context_dir: str, dockerfile: str, tag: str = None,
              target: str = None, build_args: dict = None) -> str:
        instructions = parse_dockerfile(dockerfile)
        # Global ARGs (before the first FROM): only used for FROM expansion;
        # CLI --build-arg takes precedence
        self.cli_args = dict(build_args or {})
        first_from = next((i for i, (ins, _, _) in enumerate(instructions)
                           if ins == "FROM"), None)
        if first_from is None:
            raise BuildError("no FROM instruction")
        global_defaults = {}
        for ins, argstr, _ in instructions[:first_from]:
            if ins == "ARG":
                name, default = parse_arg(argstr)
                if default is not None:
                    global_defaults[name] = default
                else:
                    global_defaults.setdefault(name, "")
        self.base_args = {**global_defaults, **self.cli_args}
        instructions = instructions[first_from:]
        if target:
            # only the instructions of the requested stage: from the FROM
            # defining it up to (excluding) the next FROM
            start = end = None
            for idx, (instr, argstr, _) in enumerate(instructions):
                if instr != "FROM":
                    continue
                alias = None
                parts = argstr.split()
                for i, p in enumerate(parts):
                    if p.upper() == "AS" and i + 1 < len(parts):
                        alias = parts[i + 1]
                if alias == target:
                    start = idx
                elif start is not None:
                    end = idx
                    break
            if start is None:
                raise BuildError(f"target stage not found: {target}")
            instructions = instructions[start:end]
        context_dir = os.path.abspath(context_dir)
        st = {"id": None, "rootfs": None, "cfg": {},   # 构建状态（镜像/根文件系统/配置）
              "cached": False, "cached_dir": None,
              "args": dict(self.base_args)}
        self.stages = {}     # 每次构建重置

        for instr, argstr, heredocs in instructions:
            handler = self.INSTR_HANDLERS.get(instr)
            if handler is None:
                print(f"  -> skip unknown instruction {instr}",
                      file=sys.stderr)
                continue
            # The cache key is computed before dispatch (the RUN/COPY handlers
            # rely on st["cached"]); heredoc bodies participate in the key
            if instr != "ARG" and st["id"] is not None:
                key_text = f"{instr} {argstr}"
                if heredocs:
                    key_text += "\x00" + json.dumps(heredocs)
                if instr in ("RUN", "ENV"):
                    # RUN/ENV consume ARG values: value changes must
                    # invalidate the cache
                    key_text += "\x00" + json.dumps(
                        st.get("args") or {}, sort_keys=True)
                st["key"] = self._cache_key(st["id"], key_text)
                st["cached_dir"] = self._image_dir(st["key"])
                st["cached"] = os.path.isdir(
                    os.path.join(st["cached_dir"], "rootfs"))
            if instr in ("RUN", "COPY", "ADD"):
                handler(self, st, argstr, context_dir, heredocs)
            else:
                handler(self, st, argstr, context_dir)

        # 提交最终镜像
        final_id = self._commit(st["id"], st["rootfs"], st["cfg"])
        with open(os.path.join(self._image_dir(final_id), "config.json"), "w") as f:
            # 保持 registry 镜像格式（防止 RUN 直接写入的内部镜像缺包装）
            json.dump({"config": st["cfg"]}, f)
        if tag:
            ref_file = os.path.join(self.store.refs, tag.replace("/", "_"))
            with open(ref_file, "w") as f:
                f.write(final_id)
        return final_id

    # ---------- 指令 handler（dict 分发） ----------

    def _step_from(self, st: dict, argstr: str, context_dir: str):
        argstr = expand_vars(argstr, self.base_args)
        parts = argstr.split()
        base = parts[0]
        stage_alias = None
        for i, p in enumerate(parts):
            if p.upper() == "AS" and i + 1 < len(parts):
                stage_alias = parts[i + 1]
        if base in self.stages:
            st["id"] = self.stages[base]  # stage 引用
        else:
            st["id"] = self.store.resolve(base)
        st["rootfs"] = self._image_dir(st["id"]) + "/rootfs"
        # 读取基础镜像 config 作为初始值
        st["cfg"] = self.store.image_config(st["id"]).get("config", {}) or {}
        if stage_alias:
            self.stages[stage_alias] = st["id"]
        # 新阶段：阶段内 ARG 从 全局默认 + CLI 值 起步
        st["args"] = dict(self.base_args)

    def _step_arg(self, st: dict, argstr: str, context_dir: str):
        """阶段内 ARG：CLI --build-arg > 阶段默认值 > 继承的全局值。"""
        name, default = parse_arg(argstr)
        if name in self.cli_args:
            st["args"][name] = self.cli_args[name]
        elif default is not None:
            st["args"][name] = default
        else:
            st["args"].setdefault(name, self.base_args.get(name, ""))

    def _step_run(self, st: dict, argstr: str, context_dir: str,
                  heredocs=None):
        if st["cached"]:
            print(f"  -> cached: {argstr[:40]}", file=sys.stderr)
            st["id"], st["rootfs"] = st["key"], st["cached_dir"] + "/rootfs"
            return
        # RUN --mount=... mount flags unsupported: stripped before running
        # (only the cache layer is lost)
        cmd = re.sub(r"^(?:--mount=\S+\s+)+", "", argstr)
        if cmd != argstr:
            print("  -> RUN --mount stripped (cache mounts unsupported)",
                  file=sys.stderr)
        work = st["cached_dir"]  # build directly into the target (idempotent)
        if os.path.isdir(work):
            shutil.rmtree(work)
        os.makedirs(os.path.join(work, "rootfs"), exist_ok=True)
        shutil.copytree(st["rootfs"], os.path.join(work, "rootfs"),
                        symlinks=True, dirs_exist_ok=True)
        # ARG values are exposed to RUN as environment variables (Docker
        # semantics)
        env = list(st["cfg"].get("Env") or []) + \
            [f"{k}={v}" for k, v in (st.get("args") or {}).items()]
        if heredocs:
            # BuildKit-style RUN heredoc: the body becomes a temp script
            body = expand_vars(heredocs[0][1], st.get("args") or {})
            script_path = os.path.join(work, "rootfs", "tmp",
                                       ".podwisp-heredoc.sh")
            os.makedirs(os.path.dirname(script_path), exist_ok=True)
            with open(script_path, "w") as f:
                f.write(body)
            os.chmod(script_path, 0o755)
            self._run_in_container(os.path.join(work, "rootfs"),
                                   ["/bin/sh", "/tmp/.podwisp-heredoc.sh"],
                                   env)
            os.remove(script_path)
        else:
            self._run_in_container(os.path.join(work, "rootfs"),
                                   ["/bin/sh", "-c", cmd],
                                   env)
        st["id"], st["rootfs"] = st["key"], os.path.join(work, "rootfs")
        print(f"  -> run: {argstr[:40]}", file=sys.stderr)

    def _step_copy(self, st: dict, argstr: str, context_dir: str,
                   heredocs=None):
        if st["cached"]:
            st["id"], st["rootfs"] = st["key"], st["cached_dir"] + "/rootfs"
            return
        work = st["cached_dir"]
        if os.path.isdir(work):
            shutil.rmtree(work)
        os.makedirs(os.path.join(work, "rootfs"), exist_ok=True)
        shutil.copytree(st["rootfs"], os.path.join(work, "rootfs"),
                        symlinks=True, dirs_exist_ok=True)
        # Heredoc form: strip the <<DELIM marker so it is not parsed as a src
        if heredocs:
            argstr = re.sub(r"<<-?\s*[A-Za-z_][A-Za-z0-9_]*", "",
                            argstr).strip()
        parts = argstr.split()
        srcs, dest = parts[:-1], parts[-1]
        from_stage = None
        if srcs and srcs[0].startswith("--from="):
            from_stage = srcs[0].split("=", 1)[1]
            srcs = srcs[1:]
        if heredocs:
            # BuildKit-style COPY heredoc: the body is the file content
            body = expand_vars(heredocs[0][1], st.get("args") or {})
            dst_path = os.path.join(work, "rootfs", dest.lstrip("/"))
            os.makedirs(os.path.dirname(dst_path), exist_ok=True)
            with open(dst_path, "w") as f:
                f.write(body)
        for src in srcs:
            if from_stage:
                base_src = self._image_dir(self.stages[from_stage]) + "/rootfs"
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
        st["id"], st["rootfs"] = st["key"], os.path.join(work, "rootfs")

    def _step_env(self, st: dict, argstr: str, context_dir: str):
        cfg = st["cfg"]
        vars_ = dict(st.get("args") or {})
        if "=" in argstr:
            # Docker 风格 ENV K=V [K2=V2 ...]（无空格键值对）
            for kv in argstr.split():
                cfg["Env"] = (cfg.get("Env") or []) + [expand_vars(kv, vars_)]
        else:
            k, _, v = argstr.partition(" ")
            cfg["Env"] = (cfg.get("Env") or []) + \
                [expand_vars(f"{k}={v.strip()}", vars_)]

    def _step_cmd(self, st: dict, argstr: str, context_dir: str):
        st["cfg"]["Cmd"] = json.loads(argstr) if argstr.startswith("[") else \
            ["/bin/sh", "-c", argstr]

    def _step_entrypoint(self, st: dict, argstr: str, context_dir: str):
        st["cfg"]["Entrypoint"] = json.loads(argstr) if argstr.startswith("[") \
            else [argstr]

    def _step_workdir(self, st: dict, argstr: str, context_dir: str):
        st["cfg"]["WorkingDir"] = argstr

    def _step_user(self, st: dict, argstr: str, context_dir: str):
        st["cfg"]["User"] = argstr

    def _step_label(self, st: dict, argstr: str, context_dir: str):
        k, _, v = argstr.partition(" ")
        st["cfg"]["Labels"] = dict(st["cfg"].get("Labels") or {},
                                   **{k: v.strip()})

    def _step_expose(self, st: dict, argstr: str, context_dir: str):
        st["cfg"].setdefault("ExposedPorts", {})[f"{argstr}/tcp"] = {}

    def _step_skip(self, st: dict, argstr: str, context_dir: str):
        pass  # VOLUME/HEALTHCHECK/SHELL：暂不支持

    # 指令 -> handler 分发表（COPY 与 ADD 同义）
    INSTR_HANDLERS = {
        "FROM": _step_from,
        "ARG": _step_arg,
        "RUN": _step_run,
        "COPY": _step_copy,
        "ADD": _step_copy,
        "ENV": _step_env,
        "CMD": _step_cmd,
        "ENTRYPOINT": _step_entrypoint,
        "WORKDIR": _step_workdir,
        "USER": _step_user,
        "LABEL": _step_label,
        "EXPOSE": _step_expose,
        "VOLUME": _step_skip,
        "HEALTHCHECK": _step_skip,
        "SHELL": _step_skip,
    }
