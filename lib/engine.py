"""Shared read-model layer used by both the CLI (podwisp.py) and the
Docker-API server (podwisp_serve.py).

Builds podman/docker-shaped container representations from the runtime
snapshot so the two adapters can never diverge again (previously serve
hand-built a partial Id=raw-name dict while the CLI used sha256 ids).
Pure data in/out: no printing, no sys.exit.
"""

import hashlib
import time
from datetime import datetime, timezone


def container_id(name: str) -> str:
    """Stable podman-like container id: sha256 of the name (64 hex)."""
    return hashlib.sha256(name.encode()).hexdigest()


def rel_time(ts: float) -> str:
    """podman-style relative time: '2 hours ago'."""
    delta = max(0, int(time.time() - ts))
    for unit, secs in (("second", 1), ("minute", 60), ("hour", 60 * 60),
                       ("day", 24 * 60 * 60), ("week", 7 * 24 * 60 * 60),
                       ("month", 30 * 24 * 60 * 60), ("year", 365 * 24 * 60 * 60)):
        if delta < secs * 2 or unit == "year":
            n = max(1, delta // secs)
            return f"{n} {unit}{'s' if n != 1 else ''} ago"


def rfc3339(ts) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def port_bindings(ports):
    """'host:container' / 'ip:host:container' publish specs -> PortBindings map."""
    out = {}
    for p in ports or []:
        parts = p.split(":")
        if len(parts) == 2:
            hip, hport, cport = "", parts[0], parts[1]
        elif len(parts) == 3:
            hip, hport, cport = parts
        else:
            continue
        proto = "tcp"
        if "/" in cport:
            cport, _, proto = cport.partition("/")
        out.setdefault(f"{cport}/{proto}", []).append(
            {"HostIp": hip, "HostPort": hport})
    return out


def _state_info(rt, name):
    """(status, pid) from a single crun state call when available."""
    fn = getattr(rt, "state_info", None)
    if fn is not None:
        info = fn(name)
        return info.get("status") or "unknown", int(info.get("pid") or 0)
    return rt.status(name), 0


def live_status(rt, name, meta) -> str:
    """Status without a crun call for containers never started."""
    if (meta or {}).get("status") == "running":
        return rt.status(name)
    return (meta or {}).get("status") or "unknown"


def list_containers(rt, ctrs=None):
    """One snapshot: [{name, meta, status, id}] — status probed at most
    once per container (and not at all for never-started ones)."""
    if ctrs is None:
        ctrs = rt.list()
    return [{"name": name, "meta": meta,
             "status": live_status(rt, name, meta),
             "id": container_id(name)}
            for name, meta in ctrs.items()]


def inspect_container(rt, store, name):
    """Podman-shaped inspect dict; None when the container does not exist."""
    get_shared = getattr(rt, "get_shared", None)
    meta = get_shared(name) if get_shared is not None else rt.get(name)
    if not meta:
        return None
    cname = meta.get("name") or name
    status, pid = _state_info(rt, cname)
    try:
        oci = (store.image_config(meta.get("image") or "") or {}).get("config") or {}
    except OSError:
        oci = {}
    inner = oci.get("config") or {}
    bindings = port_bindings(meta.get("ports"))
    image_ref = meta.get("image_ref") or meta.get("image")
    return {
        # Same id as the ps CONTAINER ID column (sha256 of the name)
        "Id": container_id(cname),
        "Created": rfc3339(meta.get("created_at")),
        "Path": (meta.get("command") or [""])[0],
        "Args": (meta.get("command") or [""])[1:],
        "State": {
            "Status": status,
            "Running": status == "running",
            "Paused": False,
            "Restarting": False,
            "OOMKilled": False,
            "Dead": False,
            "Pid": pid,
            "ExitCode": 0,
            "StartedAt": rfc3339(meta.get("created_at")) if status == "running" else "",
            "FinishedAt": "",
        },
        "Image": image_ref,
        "ImageName": image_ref,
        "ImageID": meta.get("image"),
        "Name": "/" + cname,
        "Platform": {"architecture": oci.get("architecture") or "amd64",
                     "os": oci.get("os") or "linux"},
        "HostConfig": {
            "NetworkMode": meta.get("network") or "host",
            "Binds": [f"{m['source']}:{m['destination']}"
                      for m in meta.get("mounts", [])],
            "PortBindings": bindings,
        },
        "Mounts": [{"Type": "bind", "Source": m["source"],
                    "Destination": m["destination"],
                    "RW": bool(m.get("rw", True))}
                   for m in meta.get("mounts", [])],
        "NetworkSettings": {
            "Ports": bindings,
            "Networks": {(meta.get("network") or "host"): {}},
        },
        "Config": {
            "Env": inner.get("Env") or [],
            "Cmd": inner.get("Cmd"),
            "Image": image_ref,
            "WorkingDir": meta.get("cwd") or "/",
            "Labels": {**(inner.get("Labels") or {}),
                       **(meta.get("labels") or {})},
        },
    }


# ---------- Lifecycle write ops (shared by CLI and serve) ----------
# Each returns the canonical container name; raises
# lib.runtime.NoSuchContainerError for missing containers. Presentation
# (printing names, exit-code aggregation) stays in the adapters.

def _canon_name(rt, name):
    require = getattr(rt, "require", None)
    if require is not None:
        return require(name)[0]
    return name


def start_container(rt, name):
    canon = _canon_name(rt, name)
    rt.start(canon)
    return canon


def stop_container(rt, name, signal="TERM", timeout=None):
    canon = _canon_name(rt, name)
    if timeout is None:
        rt.stop(canon, signal)
    else:
        rt.stop(canon, signal, timeout=timeout)
    return canon


def restart_container(rt, name, stop_timeout=15):
    from lib.util import wait_until
    canon = _canon_name(rt, name)
    rt.stop(canon)
    wait_until(lambda: rt.status(canon) != "running", stop_timeout, 0.2)
    rt.start(canon)
    return canon


def wait_container(rt, name, condition=None):
    """Wait for a container condition (podman semantics).

    --condition=running (used by podman-compose before starting dependents)
    returns as soon as the container is running; the default / stopped waits
    until it has exited.  Unsupported health conditions degrade to the
    running/stopped state since podwisp has no healthcheck polling.
    """
    from lib.util import wait_until
    canon = _canon_name(rt, name)
    cond = (condition or "stopped").lower()
    if cond in ("running", "started", "healthy"):
        wait_until(lambda: rt.status(canon) == "running", timeout=86400,
                   interval=0.1)
    elif cond in ("unhealthy", "exited"):
        wait_until(lambda: rt.status(canon) in ("stopped", "exited"),
                   timeout=86400, interval=0.1)
    elif cond == "created":
        wait_until(lambda: rt.status(canon) == "created", timeout=86400,
                   interval=0.1)
    else:
        wait_until(lambda: rt.status(canon) in ("stopped", "exited"),
                   timeout=86400, interval=0.1)
    return canon


def remove_container(rt, name, force=False):
    canon = _canon_name(rt, name)
    if force:
        try:
            rt.stop(canon)
        except Exception:
            pass  # best-effort stop; delete below surfaces real errors
    rt.delete(canon)
    return canon


import re as _re

_TEMPLATE_RE = _re.compile(r"\{\{(.*?)\}\}")


def render_template(fmt, row) -> str:
    """Render one {{.Field}} template against one row dict.

    The ID/Id spellings are interchangeable (ps rows use Id, image rows
    use ID/IDFull); list values render as their first element."""
    def field(m):
        key = m.group(1).strip().lstrip(".")
        v = row.get(key)
        if v is None and key == "ID":
            v = row.get("Id", "")
        if v is None and key == "Id":
            v = row.get("ID", "")
        if v is None:
            v = ""
        return v[0] if isinstance(v, list) and v else v
    return _TEMPLATE_RE.sub(field, fmt)
