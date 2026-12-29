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
| `build <args>` | pass-through build args (first version may defer to the buildah backend) |
| `create <args>` | create without starting; exit code 0; supports `-d` semantics (--name etc.) |
| `start <names...>` | start created containers |
| `stop <names...>` | stop containers |
| `rm <names...>` | remove containers |
| `kill <names...>` | send a signal |
| `wait <args>` | `wait --condition=stopped <name>` blocks until stopped |
| `ps` | list containers |
| `inspect` | 1) `inspect --format={{.State.Status}} <names>` → one status per name
  (running/exited/created…, in order); 2) `inspect -t image -f {{.Id}} <img>`
  → image ID; 3) `inspect <name>` → full JSON array |
| `exec <ctr> <cmd>` | run inside the container, pass through the exit code |
| `logs <ctr>` | logs (may be a stub/pass-through file initially) |
| `pod exists <name>` / `pod create ...` | exit code signals existence; create is accepted |
| `network exists <name>` / `network create ...` | same |
| `volume inspect <name>` / `volume create ...` | inspect failure means "not present" |
| `images` | image list |
| `cp` / `push` / `secret` | low frequency; may return a clear error in v1 |

## Pod model

podman-compose creates a project pod by default (`pod create` + `--pod=`
flags). Shim strategy: accept and ignore `pod create/exists`; containers are
managed flat (no difference under host networking).
