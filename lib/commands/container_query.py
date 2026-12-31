"""Container query commands: ps/inspect/port/logs/top."""

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime

from lib import engine
from lib.cliutil import (
    _opt, _parse_simple_flags, die, die_usage, no_such_container, rel_time)
from lib.commands.exec import cmd_exec
from lib.runtime import ContainerRuntime
from lib.store import Store
from lib.util import read_tail_lines


def _container_id(name: str) -> str:
    return engine.container_id(name)


def _ps_status(status: str, created: str) -> str:
    """podman-style STATUS column: 'Up 1 day' / 'Exited 1 day ago'.

    The exit code is not tracked, so the Exited form omits it."""
    up = created[:-4] if created.endswith(" ago") else created
    if status == "running":
        return f"Up {up}" if created != "-" else "Up"
    if status in ("stopped", "exited"):
        return f"Exited {created}" if created != "-" else "Exited"
    return status


def cmd_ps(rt: ContainerRuntime, store: Store, args):
    opts, _pos = _parse_simple_flags(
        "ps", args.rest or [], value_opts=("f", "format", "filter"),
        bool_opts=("a", "all", "q", "quiet"), multi_opts=("filter",))
    fmt = _opt(opts, "f", "format")
    if fmt is None and _opt(opts, "q", "quiet"):
        fmt = "{{.ID}}"
    all_ = bool(_opt(opts, "a", "all"))
    filters = {}
    for val in opts.get("filter", []):
        k, _, v = val.partition("=")
        if k == "label":
            filters[v.partition("=")[0]] = v.partition("=")[2]

    rows = []
    for entry in engine.list_containers(rt):
        name, meta, status = entry["name"], entry["meta"], entry["status"]
        labels = meta.get("labels") or {}
        if any(labels.get(k) != v for k, v in filters.items()):
            continue
        if not all_ and status != "running":
            continue
        command = meta.get("command") or []
        created = rel_time(meta["created_at"]) if meta.get("created_at") else "-"
        ports = " ".join(meta.get("ports") or []) or "-"
        rows.append({
            "Id": _container_id(name),
            "Names": [name],
            "Image": meta.get("image_ref") or meta["image"],
            "Command": (" ".join(command)[:40] or "-") if command else "-",
            "CreatedAt": created,
            "State": status,
            "Status": _ps_status(status, created),
            "Exited": status not in ("running", "created"),
            "Ports": ports,
            "Labels": labels,
        })
    if fmt == "json":
        print(json.dumps(rows))
        return
    if fmt:
        print("\n".join(engine.render_template(fmt, r) for r in rows))
        return
    print(f"{'CONTAINER ID':<16}{'IMAGE':<24}{'COMMAND':<42}"
          f"{'CREATED':<20}{'STATUS':<24}{'PORTS':<20}{'NAMES'}")
    for r in rows:
        print(f"{r['Id'][:12]:<16}{r['Image'][:23]:<24}{r['Command'][:41]:<42}"
              f"{r['CreatedAt']:<20}{r['Status']:<24}{r['Ports']:<20}{r['Names'][0]}")


def _tmpl_eval(fmt: str, obj) -> str:
    """Evaluate a small {{.Field.Sub}} Go-template subset against an inspect
    object; 'json'/empty/unknown templates fall back to the full JSON dump."""
    import re
    if not fmt or fmt == "json":
        return json.dumps(obj, indent=2)
    m = re.fullmatch(r"\{\{\.([A-Za-z_][A-Za-z0-9_.]*)\}\}", fmt.strip())
    if not m:
        return json.dumps(obj, indent=2)
    cur = obj
    for part in m.group(1).split("."):
        cur = cur.get(part) if isinstance(cur, dict) else None
    if isinstance(cur, (dict, list)):
        return json.dumps(cur, indent=2)
    return "" if cur is None else str(cur)


def _port_bindings(ports):
    return engine.port_bindings(ports)


def _rfc3339(ts):
    return engine.rfc3339(ts)


def _inspect_images(store: Store, names, fmt) -> int:
    if fmt == "{{.Id}}":
        for img in names:
            print(store.resolve(img))
        return 0
    out = []
    for img in names:
        img_id = store.resolve(img)
        try:
            oci = (store.image_config(img_id) or {}).get("config") or {}
        except OSError:
            oci = {}
        out.append({
            "Id": img_id,
            "RepoTags": [] if re.fullmatch(r"(sha256:)?[0-9a-f]{64}", img)
                         else [img],
            "Created": oci.get("created") or "",
            "Architecture": oci.get("architecture") or "amd64",
            "Os": oci.get("os") or "linux",
            "Config": oci.get("config") or {},
            "Rootfs": {"Type": "layers",
                       "Layers": (oci.get("rootfs") or {}).get("diff_ids", [])},
        })
    if fmt and fmt != "json" and "{{" in fmt:
        for obj in out:
            print(_tmpl_eval(fmt, obj))
    else:
        print(json.dumps(out, indent=2))
    return 0


def _inspect_containers(rt: ContainerRuntime, store: Store, names,
                        fmt) -> int:
    if fmt == "{{.State.Status}}":
        for name in names:
            obj = engine.inspect_container(rt, store, name)
            print(obj["State"]["Status"] if obj else no_such_container(name))
        return 0
    out = []
    for name in names:
        obj = engine.inspect_container(rt, store, name)
        if obj is None:
            no_such_container(name)
        out.append(obj)
    if fmt and fmt != "json" and "{{" in fmt:
        for obj in out:
            print(_tmpl_eval(fmt, obj))
    else:
        print(json.dumps(out, indent=2))
    return 0


def cmd_inspect(rt: ContainerRuntime, store: Store, args):
    opts, names = _parse_simple_flags(
        "inspect", args.rest or [],
        value_opts=("f", "format", "t", "type"),
        bool_opts=("a", "all", "s", "size", "l", "latest"))
    fmt = _opt(opts, "f", "format")
    typ = _opt(opts, "t", "type")
    if not names:
        die_usage("inspect", "at least one name is required")
    if typ == "image":
        return _inspect_images(store, names, fmt)
    return _inspect_containers(rt, store, names, fmt)


def cmd_port(rt: ContainerRuntime, store: Store, args):
    rest = args.rest
    pos = [a for a in rest if not (a.startswith("-") and a != "--")]
    if not pos:
        die_usage("port", "port <container> [port[/proto]]")
    name = pos[0]
    meta = rt.get(name)
    if not meta:
        no_such_container(name)
    want = pos[1] if len(pos) > 1 else None
    for p in meta.get("ports", []):
        parts = p.split(":")
        host, ctr = parts[-2], parts[-1]
        proto = "tcp"
        if "/" in ctr:
            ctr, proto = ctr.split("/", 1)
        if want and want not in (ctr, f"{ctr}/{proto}"):
            continue
        print(f"{ctr}/{proto} -> 0.0.0.0:{host}")
    return 0


_LOG_TS_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?"
    r"(?:Z|[+-]\d{2}:\d{2})) (.*)$")


def _parse_log_time(v: str) -> float:
    v = v.strip()
    try:
        return float(v)  # unix timestamp
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
    except ValueError:
        pass
    parts = re.findall(r"(\d+)(ms|[smhd])", v)
    if parts and "".join(n + u for n, u in parts) == v:
        secs = 0.0
        for n, u in parts:
            secs += int(n) * {"ms": 0.001, "s": 1, "m": 60,
                              "h": 3600, "d": 86400}[u]
        return time.time() - secs
    die_usage("logs", f"invalid time: {v}")


def _make_line_prepare(since_ts, until_ts, timestamps):
    """Return prepare(raw_line): filter by since/until and strip the
    RFC3339 stamp unless -t/--timestamps or the line is unstamped."""
    def prepare(raw_line):
        nl = "\n" if raw_line.endswith("\n") else ""
        body = raw_line[:-1] if nl else raw_line
        m = _LOG_TS_RE.match(body)
        ts = None
        if m:
            try:
                ts = datetime.fromisoformat(
                    m.group(1).replace("Z", "+00:00")).timestamp()
            except ValueError:
                ts = None
        if since_ts is not None and (ts is None or ts < since_ts):
            return None
        if until_ts is not None and (ts is not None and ts > until_ts):
            return None
        if timestamps or not m:
            return body + nl
        return m.group(2) + nl
    return prepare


def _stream_initial_log(log: str, tail_n, since_ts, until_ts,
                        prepare) -> int:
    """Write the historical log portion to stdout; returns the byte offset
    the follow loop should start from."""
    if not os.path.exists(log):
        return 0
    if tail_n is not None and tail_n <= 0:
        pass  # --tail 0: no historical lines
    elif tail_n is not None and since_ts is None and until_ts is None:
        lines = read_tail_lines(log, tail_n)
        sys.stdout.write("".join(t for t in map(prepare, lines) if t is not None))
    elif tail_n is not None:
        # filtered tail: read backwards in doubling windows until enough
        # prepared lines are collected or the whole file was scanned
        want = max(tail_n, 1)
        prepared = []
        while True:
            raw_lines = read_tail_lines(log, want)
            prepared = [t for t in map(prepare, raw_lines) if t is not None]
            if len(prepared) >= tail_n or len(raw_lines) < want:
                break
            want *= 2
        sys.stdout.write("".join(prepared[-tail_n:]))
    else:
        with open(log, "r", errors="replace") as f:
            for line in f:
                t = prepare(line)
                if t is not None:
                    sys.stdout.write(t)
    sys.stdout.flush()
    return os.path.getsize(log)


def _follow_log(rt, name: str, log: str, pos: int, prepare) -> None:
    pending = b""
    while True:
        if os.path.exists(log):
            size = os.path.getsize(log)
            if size < pos:  # log re-created (container removed and restarted)
                pos = 0
                pending = b""
            if size > pos:
                with open(log, "rb") as f:
                    f.seek(pos)
                    pending += f.read()
                pos = size
                *done, pending = pending.split(b"\n")
                for b_line in done:
                    t = prepare(b_line.decode("utf-8", "replace"))
                    if t is not None:
                        sys.stdout.write(t)
                sys.stdout.flush()
        if rt.status(name) not in ("running", "created"):
            if pending:  # final partial line when the container stops
                t = prepare(pending.decode("utf-8", "replace"))
                if t is not None:
                    sys.stdout.write(t)
            break
        time.sleep(0.3)


def cmd_logs(rt: ContainerRuntime, store: Store, args):
    """podman logs subset: line-stamped merged stdout+stderr."""
    opts, names = _parse_simple_flags(
        "logs", args.rest or [],
        value_opts=("tail", "n", "since", "until"),
        bool_opts=("f", "follow", "l", "latest", "t", "timestamps",
                   "names", "color", "details"))
    tail = _opt(opts, "tail", "n")
    follow = bool(_opt(opts, "f", "follow"))
    latest = bool(_opt(opts, "l", "latest"))
    timestamps = bool(_opt(opts, "t", "timestamps"))
    since = _opt(opts, "since")
    until = _opt(opts, "until")
    since_ts = _parse_log_time(since) if since else None
    until_ts = _parse_log_time(until) if until else None
    if latest and not names:
        ctrs = rt.list()
        if not ctrs:
            die("no containers")
        names = [max(ctrs, key=lambda n: ctrs[n].get("created_at") or 0)]
    if len(names) != 1:
        die_usage("logs", "exactly one container name is required")
    name = names[0]
    if not rt.get(name):
        no_such_container(name)
    log = rt.log_path(name)
    tail_n = None
    if tail is not None:
        try:
            tail_n = int(tail)
        except ValueError:
            die_usage("logs", f"invalid --tail value: {tail}")
    prepare = _make_line_prepare(since_ts, until_ts, timestamps)
    pos = _stream_initial_log(log, tail_n, since_ts, until_ts, prepare)
    if not follow:
        return 0
    _follow_log(rt, name, log, pos, prepare)
    return 0


def cmd_top(rt: ContainerRuntime, store: Store, args):
    rest = args.rest
    pos = [a for a in rest if not (a.startswith("-") and a != "--")]
    if not pos:
        die_usage("top", "top <container> [ps-flags...]")
    name = pos[0]
    ps_args = pos[1:] or ["ps", "-ef"]
    return cmd_exec(rt, store, argparse.Namespace(command="exec",
                                                  rest=[name] + ps_args))

