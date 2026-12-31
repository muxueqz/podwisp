# Podwisp

English | [简体中文](README.zh-CN.md)

A lightweight, daemonless alternative to Docker and Podman.
Implements a Docker/Podman CLI subset and works with **any OCI runtime**
(crun, runc, youki, krun, …).

## Overview

Podwisp implements a Podman/Docker CLI subset so tools like podman-compose
work unmodified:

```sh
podman-compose --podman-path ./podwisp -f compose.yaml up
```

| Layer | Description |
|---|---|
| CLI compatibility | Podman shim subcommands (run/ps/exec/rm/…) |
| Storage | OCI layout + overlayfs lower/upper; N containers on one image share it |
| Network | host/none → pasta (rootless, incl. `-p` port mapping) → netavark bridge → CNI invoker |
| Runtime | Pluggable OCI runtime (crun by default) |
| Build | Modular backends: Python (default) / buildah (optional) |
| Service | Unix socket + Docker Engine API subset (serve) |

## Installation

Single-file release (a zipapp — only needs Python 3.11+ on the target machine):

```sh
# download from GitHub Releases, then
chmod +x podwisp && ./podwisp --version
```

Or build it yourself:

```sh
python3 build.py   # -> dist/podwisp (+ sha256)
```

## Quick start

```sh
# Pull an image and run a one-shot container
./podwisp.py pull alpine:latest
./podwisp.py run --rm alpine:latest echo hello

# Detached container + exec
./podwisp.py run -d --name demo --network=host -v "$PWD:/app:ro" \
    node:lts-alpine sleep 300
./podwisp.py exec demo node --version

# Build an image (Python backend, instruction-level cache)
./podwisp.py build -t myapp:latest ./context

# Serve over a unix socket and use docker CLI against it
./podwisp.py serve /tmp/podwisp.sock &
docker -H unix:///tmp/podwisp.sock ps

# Use podwisp as a remote client of the serve daemon
./podwisp.py -H /tmp/podwisp.sock ps
PODWISP_SOCKET=/tmp/podwisp.sock podwisp run --rm alpine:latest echo hi
```

## Help

```sh
podwisp --help          # grouped overview of all commands
podwisp run --help      # usage and flags for a subcommand
```

## Configuration

`~/.config/podwisp/config.toml`:

```toml
runtime = "crun"            # any OCI runtime: crun | runc | youki | krun
build_backend = "python"    # python | buildah
network_backend = "pasta"   # pasta | netavark | cni
store_root = "~/.local/share/podwisp"
run_root = ""               # empty = auto-resolved (see below)
```

`run_root` resolution order (first usable wins): `PODWISP_RUN_ROOT` env →
`$XDG_RUNTIME_DIR/podwisp` → `/run/user/<uid>/podwisp` → `/tmp/podwisp-<uid>`
→ `~/.local/share/podwisp/run`. The overlay probe falls back to a copied
rootfs when the filesystem does not suit an upperdir.

Environment variables: `PODWISP_SOCKET` (unix socket for serve/remote client),
`PODWISP_PROXY` / `https_proxy` (registry access; no implicit default proxy — configure `proxy` in config.toml or one of these env vars), plus `-H <path>` on the CLI
(overrides the env var).

## Limitations

- No buildx advanced features (parallel stages, cache-mount), swarm, or
  image-signing policies.
- Rootless CNI bridge plugins need `CAP_NET_ADMIN`; pasta is the default
  rootless network path.
- Rootless overlayfs mounting requires kernel 5.11+ (`userxattr`).
