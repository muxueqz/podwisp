"""Image build command (Dockerfile build via lib.build)."""

import os
import sys

from lib.cliutil import _opt, _parse_simple_flags, die, die_error
from lib.runtime import ContainerRuntime
from lib.store import Store


def cmd_build(rt: ContainerRuntime, store: Store, args):
    from lib.build import PythonBuilder, BuildError
    # Tolerant parsing: compose/podman build flags we do not implement
    # (--network, --pull, ...) are skipped token-by-token as before.
    opts, pos = _parse_simple_flags(
        "build", args.rest or [],
        value_opts=("t", "tag", "f", "file", "build-arg", "target"),
        multi_opts=("build-arg",), ignore_unknown=True)
    tag = _opt(opts, "t", "tag")
    dockerfile = _opt(opts, "f", "file")
    target = _opt(opts, "target")
    context = pos[0] if pos else None
    build_args = {}
    for kv in opts.get("build-arg", []):
        if "=" in kv:
            k, _, v = kv.partition("=")
            build_args[k] = v
        else:
            build_args[kv] = os.environ.get(kv, "")
    if not context:
        die_error("no context directory and no Containerfile specified")
    if not os.path.isdir(context):
        die_error(f'context must be a directory: "{context}"')
    dockerfile = dockerfile or os.path.join(context, "Dockerfile")
    builder = PythonBuilder(rt, store)
    try:
        img_id = builder.build(context, dockerfile, tag, target=target,
                               build_args=build_args)
        print(img_id)
        if tag:
            print(f"Successfully tagged {tag}")
    except BuildError as e:
        die(str(e))
    return 0

