"""podwisp build layer: Python default backend — a Dockerfile interpreter.

How it works (a simplified Buildah):
- FROM resolves the base image; RUN executes inside a crun container (the
  rootfs is a writable copy, no overlay needed); COPY/ADD write into the
  rootfs directly; ENV/CMD etc. only modify the image config.
- Cache: cache_key = sha256(parent image_id + instruction text); a hit skips
  the step.
- Multi-stage: FROM ... AS name is recorded in stages; COPY --from=name
  copies from the corresponding rootfs.
- The product is a podwisp-internal image (images/<id>/rootfs + config.json);
  no OCI layer tar is produced (push unsupported).

ARG semantics: global/per-stage ARG defaults + CLI --build-arg override; FROM
supports ${VAR}/$VAR/${VAR:-def}/${VAR-def} expansion; ARG values are exposed
to RUN as environment variables. RUN --mount flags are stripped before
running (cache mounts unsupported, only the cache layer is lost). BuildKit
heredocs (RUN/COPY <<EOF) are supported and participate in the cache key.
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys

from lib.runtime import RuntimeError_, copy_host_resolv
from lib.util import copy_tree_fast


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
    """`NAME` / `NAME=default` -> (name, default); default is None when absent."""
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

    # ---------- Helpers ----------

    @staticmethod
    def _cache_key(parent_id: str, instruction: str) -> str:
        return "sha256:" + hashlib.sha256(
            (parent_id + "\n" + instruction).encode()).hexdigest()

    def _image_dir(self, image_id: str) -> str:
        return self.store.image_dir(image_id)

    def _commit(self, cache_key: str, rootfs_src: str, config: dict) -> str:
        """Commit a rootfs + config as a new internal image (shared with
        load/commit via Store.create_image); the cache key is the image id."""
        return self.store.create_image(rootfs_src, config, image_id=cache_key)

    def _run_in_container(self, rootfs: str, command: list, env: list):
        """Run a RUN instruction inside a crun container (the rootfs is a
        writable copy)."""
        copy_host_resolv(rootfs)  # apk/pip etc. RUN steps need working DNS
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
            # No dirty cache left behind on failure: drop the work dir
            shutil.rmtree(rootfs + ".bundle", ignore_errors=True)
            shutil.rmtree(rootfs, ignore_errors=True)
            raise BuildError(f"RUN failed (rc={ret.returncode}): {command}")

    # ---------- Main flow ----------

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
        st = {"id": None, "rootfs": None, "cfg": {},   # build state (image/rootfs/config)
              "cached": False, "cached_dir": None,
              "args": dict(self.base_args)}
        self.stages = {}     # reset per build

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
            if instr in ("ENV", "CMD", "ENTRYPOINT", "WORKDIR", "USER",
                         "LABEL", "EXPOSE") and st.get("key") \
                    and st["id"] != st["key"]:
                # Metadata-only step: advance to the cache-key image first
                # (reflink-copying the parent rootfs there) so the final
                # config rewrite never lands on the base image. On a cache
                # hit _commit is an early return, no copy happens.
                self._commit(st["key"], st["rootfs"], st["cfg"])
                st["id"] = st["key"]
                st["rootfs"] = self._image_dir(st["id"]) + "/rootfs"
            if instr in ("RUN", "COPY", "ADD"):
                handler(self, st, argstr, context_dir, heredocs)
            else:
                handler(self, st, argstr, context_dir)

        # Commit the final image. RUN/COPY steps build straight into the
        # cache-key dir and metadata steps advance st["id"] to it above,
        # so this is a cheap hit; the config rewrite (steps only stage
        # rootfs) must never touch a base image we did not commit.
        final_id = self._commit(st["id"], st["rootfs"], st["cfg"])
        if final_id != st.get("base_id"):
            from lib.util import atomic_write_bytes
            atomic_write_bytes(
                os.path.join(self._image_dir(final_id), "config.json"),
                json.dumps({"config": st["cfg"]}).encode())
        if tag:
            self.store.write_ref(tag, final_id)
        return final_id

    # ---------- Instruction handlers (dict dispatch) ----------

    def _step_from(self, st: dict, argstr: str, context_dir: str):
        argstr = expand_vars(argstr, self.base_args)
        parts = argstr.split()
        base = parts[0]
        stage_alias = None
        for i, p in enumerate(parts):
            if p.upper() == "AS" and i + 1 < len(parts):
                stage_alias = parts[i + 1]
        if base in self.stages:
            st["id"] = self.stages[base]  # stage reference
        else:
            st["id"] = self.store.resolve(base)
        st["rootfs"] = self._image_dir(st["id"]) + "/rootfs"
        st["base_id"] = st["id"]
        # Read the base image config as the starting values
        st["cfg"] = self.store.image_config(st["id"]).get("config", {}) or {}
        if stage_alias:
            self.stages[stage_alias] = st["id"]
        # New stage: per-stage ARGs start from global defaults + CLI values
        st["args"] = dict(self.base_args)

    def _step_arg(self, st: dict, argstr: str, context_dir: str):
        """Per-stage ARG: CLI --build-arg > stage default > inherited global."""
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
        copy_tree_fast(st["rootfs"], os.path.join(work, "rootfs"))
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
        copy_tree_fast(st["rootfs"], os.path.join(work, "rootfs"))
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
            # Docker-style ENV K=V [K2=V2 ...] (space-free key=value pairs)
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
        pass  # VOLUME/HEALTHCHECK/SHELL: not supported yet

    # Instruction -> handler dispatch table (COPY and ADD are synonyms)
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
