# podman-compose interface contract (minimal set the shim must implement)

Source: analysis of containers/podman-compose v1.6.0 (5913 lines).

## Invocation

- `--podman-path <path>` may point to podwisp (any executable works; it is
  resolved with realpath).
- At startup podman-compose calls `<shim> --version` and parses the version
  from stdout (< 4.6.0 takes the legacy path; returning
  `podwisp version 0.1.0` is treated as the new path).
- Every call has the shape `<shim> [global args] <subcommand> [args]`, run as
  a synchronous subprocess; exit codes are significant.

## Subcommands and expected behavior

| Subcommand | Key arguments / expectations |
|---|---|
| `--version` | stdout contains a version string |
| `pull <img>` | exit code 0 on success |
| `build <args>` | `-t/-f/--target/--build-arg K=V`; ARG defaults with CLI override; `${VAR}`/`$VAR`/`${VAR:-def}`/`${VAR-def}` expansion in FROM; ARG values exposed to RUN env; BuildKit-style `RUN <<EOF` / `COPY <<EOF` heredocs (bodies expand build args and participate in the cache key); `RUN --mount` flags are stripped (cache lost); no context → `Error: no context directory and no Containerfile specified` (125), non-directory context → 125 |
| `create <args>` | create without starting; exit code 0; supports `-d` semantics (--name etc.) |
| `start <names...>` | start created containers |
| `stop <names...>` | stop containers; `-t/--time N` waits N s then escalates to KILL; missing container → podman-style `Error: no container with name or ID "X" found: no such container`, exit 125 (remaining names still processed) |
| `rm <names...>` | remove containers; missing container (even with `-f`) → same 125 error as `stop` |
| `kill <names...>` | send a signal (`TERM`/`SIGTERM`/`15` forms; unknown signal → usage error 125); missing container → same 125 error as `stop` |
| `wait <args>` | `wait --condition=running <name>` returns once the container is running; `--condition=stopped` (default) blocks until stopped; missing container → same 125 error as `stop` (likewise `start`/`restart`/`rename`) |
| `ps` | podman-shaped table: CONTAINER ID = 12/64-hex sha256(name) — the ids resolve as container refs (unique hex prefix ≥ 12 chars) across all container commands (inspect/exec/start/stop/kill/rm/logs/cp/port/top/rename/set_network); STATUS `Up <dur>` / `Exited <dur>` (the exit code is not tracked); `-a/--all`, `-q` (full ids), `--format json|{{.ID}}|{{.Names}}|…` (per-row evaluation), `--filter label=k=v` |
| `inspect` | podman-shaped JSON: containers (Id/Created/Path/Args/State{Status,Running,Paused,Restarting,OOMKilled,Dead,Pid,ExitCode,StartedAt,FinishedAt}/Image/ImageName/ImageID/Name/Platform/HostConfig{NetworkMode,Binds,PortBindings}/Mounts/NetworkSettings{Ports,Networks}/Config{Env,Cmd,Image,WorkingDir,Labels}; Pid live from the crun state) and images (Id/RepoTags/Created/Architecture/Os/Config/Rootfs). `--format/-f` evaluates a small `{{.Field.Sub}}` template subset (`{{.State.Status}}`, `{{.Id}}`, `{{.State.Pid}}`…; unknown templates fall back to the full JSON); `-a/--all`, `-s/--size`, `-l/--latest` accepted. Missing objects: podman-style `Error: no container with name or ID "X" found: no such container`, exit 125 |
| `exec <ctr> <cmd>` | run inside the container, pass through the exit code; no command → `Error: must provide a non-empty command to start an exec session: invalid argument` (125, after the container-existence check), no args → `exec requires the name or ID of a container or the --latest or --cidfile flag` (125); `-h/--help` before the container prints podwisp help, anything after the container name (incl. `ls --help`) is passed to the container command; missing container → podman-style error + exit 125; a wiped bundle → `container state missing (<path>) … recreate with "podwisp run"` (125, no raw traceback); the overlay mount fails loudly (125); local exec inherits the terminal stdio (interactive sessions work without a pty) and forwards SIGINT/SIGTERM to the child, returning the real exit code; `-it/-i/-d` accepted; the shared-netns path relays output via a log file + done-marker |
| `logs <ctr>` | `-f/--follow`, `--tail N`/`-n N`, `-t/--timestamps`, `--since`/`--until` (RFC3339/unix/Go-style `1h30m`), `-l/--latest`, `--names`/`--color`/`--details` (no-op); lines persisted with RFC3339 stamps to `bundles/<ctr>/container.log` (append across restarts) |
| `rmi <img>` / `image rm` | untag ref files (`Untagged: <ref>`), delete `images/<id>` when last ref and unused (`Deleted: <id>`); refuses images in use (`-f` only for non-running containers — running containers' overlay lowerdir points into the image rootfs); `-a/--all` for unused images; `blobs/` kept (shared layer pool); id / tag / digest forms accepted; missing image → `Error: <ref>: image not known` (exit 1, podman-measured); `tag` of a missing image → 125 |
| `pod exists <name>` / `pod create ...` | exit code signals existence; create is accepted |
| `network exists <name>` / `network create ...` | same; `--label K=V` stored; `network ls` supports `--noheading`, `--format {{.Name}}`, `--filter label=k=v`; `network inspect` of a missing network prints `[]` then `Error: network <n>: network not found` (125); `network rm` of a missing network → same style (exit 1); `network connect/disconnect` missing network → 125 |
| `volume inspect <name>` / `volume create ...` | `--label K=V` stored; `volume ls` supports `--noheading`, `--format {{.Name}}`, `--filter label=k=v`; inspect failure means "not present": missing volume prints `[]` then `Error: no such volume "<n>"` (125); `volume rm` of a missing volume → `Error: no volume with name "<n>" found: no such volume` (exit 1) |
| `images` | image list; SIZE is apparent size (sum of st_size, symlinks skipped), not disk-block usage — differs slightly from `du -sh` |
| `cp` / `push` / `secret` | cp implemented (three-level resolution); push/secret low frequency, clear error in v1 |
| `save -o <f> <img>...` | docker-archive output (manifest.json + `<confhex>.json` + `<confhex>/layer.tar`); rootfs flattened to one layer, diff_id verifiable by `podman load` |
| `load -i <f>` | docker-archive import: layers applied in order via `_apply_tar`, image id = config digest, RepoTags written as refs; missing/invalid archive → `Error: …` (125), no traceback |
| `export -o <f> <ctr>` | container rootfs tarball (overlay mounted in nsd first — host-side processes cannot see the mount) |
| `import <tar> [ref]` | rootfs tarball → image (diff_id = tar sha256, minimal config with default PATH) |
| `commit <ctr> [ref]` | container state → image (merged rootfs copytree, base config Env/Cmd inherited) |
| `search <term>` | docker.io registry search API (`/v1/search`); clear error when unreachable |
| `login` / `logout` | authfile management (`<store>/auth.json`, `PODWISP_AUTHFILE` or `--authfile` override); pull adds Basic auth from the authfile on 401 before the Bearer flow |

## Network DNS

- `network create` registers a user network. Containers joining it run in a
  per-network shared netns with a network-scoped **aardvark-dns** (the real
  binary from `/usr/lib/podman/`, located via PATH fallbacks) listening on
  `127.0.0.1:53`; container resolv.conf points at it and config changes
  hot-reload via SIGHUP (aardvark text format: first line bind ip, then
  `<id> <v4> <v6-optional> <comma-separated names>`).
- Containers do NOT declare the network ns in config.json (crun's open of ns
  files gets EPERM in nested sandboxes): the start script runs
  `nsenter --net=<server netns>` before crun so the container inherits the
  netns; `exec` likewise runs inside nsd after nsenter (output via a log file
  plus a done-marker carrying the exit code).
- Liveness uses a 2.5s grace re-check; current aardvark-dns versions
  daemonize themselves, so the real daemon is found by matching its
  `--config <dir> --port <port>` command line (the shell pid is only the
  short-lived parent) and its pid is written to `aardvark.pid`. A pid counts
  as alive only if its ns file OPENS. After an nsd restart its user-ns
  changes → the old server netns becomes un-joinable: create/start/exec
  probe joinability (`netns_joinable_from_nsd`) and force-restart aardvark,
  best-effort restarting the network's other containers.
- One **pasta** instance is attached inside nsd to the network's shared netns
  (`--netns`, no `--no-pidns`) for outbound connectivity and publishes the
  aggregate host ports of the network's running containers (`-t` mappings);
  port changes or an aardvark netns rebuild restart pasta. Netavark setup
  returns JSON (`{"error": ...}` or `dns_server_ips`); empty/partial output is
  polled until valid rather than treated as success.
- When aardvark cannot start (e.g. its child cannot run in a nested sandbox),
  container creation falls back to **host networking + /etc/hosts injection**
  (managed block `# podwisp-dns-begin/end`, refreshed on
  create/start/delete/set_network) so containers stay name-resolvable, with a
  clear error printed.
- The netavark bridge path is attempted first when the binary exists; its
  setup needs setns into the container netns (denied in nested sandboxes) and
  falls back to the shared-netns path.

## Tests

- `sh tests/run.sh` — unit tests for the pure helpers (no containers or
  network needed): `expand_vars` (plain/braced/`${VAR:-}`/`${VAR-}`),
  `parse_dockerfile` (continuations, comments, BuildKit heredoc consumption),
  `_parse_network_opts` (podman option syntax), `parse_run_args` (flags +
  auto-generated names) and the authfile read/write round-trip.

## Pod model

podman-compose creates a project pod by default (`pod create` + `--pod=`
flags). Shim strategy: accept and ignore `pod create/exists`; containers are
managed flat (no difference under host networking).
