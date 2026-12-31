"""podwisp configuration: single owner of config.toml reading.

Both the CLI config (runtime/store_root/run_root) and the registry proxy
setting come from the same file, parsed once and cached by
(path, mtime_ns, size). Env vars still override at call time.
"""

import os
import threading

DEFAULT_CONFIG = {
    "runtime": "crun",
    "store_root": "~/.local/share/podwisp",
    "run_root": "",  # empty = auto-resolved (see resolve_run_root)
}

DEFAULT_PROXY = "http://127.0.0.1:31081"

_cache = {}
_cache_lock = threading.Lock()
_run_root_cache = {}


def config_path() -> str:
    return os.path.expanduser("~/.config/podwisp/config.toml")


def _reset_cache():
    with _cache_lock:
        _cache.clear()
        _run_root_cache.clear()


def read_config_toml() -> dict:
    """Parsed config.toml ({} when missing/corrupt), cached by stat."""
    path = config_path()
    try:
        st = os.stat(path)
    except OSError:
        return {}
    key = (path, st.st_mtime_ns, st.st_size)
    with _cache_lock:
        hit = _cache.get(path)
        if hit is not None and hit[0] == key:
            return dict(hit[1])
    try:
        import tomllib
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        data = {}
    with _cache_lock:
        _cache[path] = (key, data)
    return dict(data)


def resolve_run_root() -> str:
    """Pick the first usable run_root (cached per env combination).

    Candidates, in order: PODWISP_RUN_ROOT, $XDG_RUNTIME_DIR/podwisp,
    /run/user/<uid>/podwisp, /tmp/podwisp-<uid>, ~/.local/share/podwisp/run.
    The overlay probe later decides whether the FS suits an upperdir, and
    falls back to a copied rootfs when it does not.
    """
    cache_key = (os.environ.get("PODWISP_RUN_ROOT"),
                 os.environ.get("XDG_RUNTIME_DIR"))
    with _cache_lock:
        if cache_key in _run_root_cache:
            return _run_root_cache[cache_key]
    candidates = []
    env = os.environ.get("PODWISP_RUN_ROOT")
    if env:
        candidates.append(env)
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg:
        candidates.append(os.path.join(xdg, "podwisp"))
    candidates.append(f"/run/user/{os.getuid()}/podwisp")
    candidates.append(f"/tmp/podwisp-{os.getuid()}")
    candidates.append(os.path.expanduser("~/.local/share/podwisp/run"))
    result = os.path.expanduser("~/.local/share/podwisp/run")
    for cand in candidates:
        try:
            probe = os.path.join(cand, ".probe-write")
            os.makedirs(cand, exist_ok=True)
            with open(probe, "w") as f:
                f.write("ok")
            os.remove(probe)
            result = cand
            break
        except OSError:
            continue
    with _cache_lock:
        _run_root_cache[cache_key] = result
    return result


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    cfg.update(read_config_toml())
    if not cfg.get("run_root"):
        cfg["run_root"] = resolve_run_root()
    return cfg


def proxy_setting() -> str:
    """Proxy URL: config.toml `proxy` > PODWISP_PROXY > https_proxy >
    DEFAULT_PROXY (kept for compatibility with existing deployments)."""
    cfg_proxy = read_config_toml().get("proxy")
    if cfg_proxy:
        return cfg_proxy
    return os.environ.get("PODWISP_PROXY") or os.environ.get("https_proxy") \
        or DEFAULT_PROXY
