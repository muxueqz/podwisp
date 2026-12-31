#!/usr/bin/env python3
"""Build a single-file release of podwisp.

Packages the CLI entry point and the lib/ modules into one executable
zipapp (PEP 441): dist/podwisp. The target machine only needs Python 3.11+.

Usage:
    python3 build.py
"""

import hashlib
import os
import shutil
import sys
import tempfile
import zipapp

ROOT = os.path.dirname(os.path.abspath(__file__))
DIST = os.path.join(ROOT, "dist")
STAGED = ["podwisp.py", "podwisp_serve.py", "lib"]
EXCLUDE = ("__pycache__", ".pyc")


def copy_sources(staging: str):
    for item in STAGED:
        src = os.path.join(ROOT, item)
        dst = os.path.join(staging, item)
        if os.path.isfile(src):
            shutil.copy2(src, dst)
        else:
            shutil.copytree(src, dst,
                            ignore=shutil.ignore_patterns(*EXCLUDE))
    # zipapp runs __main__.py as the entry point
    shutil.copy2(os.path.join(staging, "podwisp.py"),
                 os.path.join(staging, "__main__.py"))


def main() -> int:
    sys.path.insert(0, ROOT)
    from lib import __version__ as version
    os.makedirs(DIST, exist_ok=True)
    target = os.path.join(DIST, "podwisp")
    with tempfile.TemporaryDirectory() as tmp:
        staging = os.path.join(tmp, "app")
        os.makedirs(staging)
        copy_sources(staging)
        zipapp.create_archive(staging, target=target,
                              interpreter="/usr/bin/env python3",
                              compressed=True)
    size = os.path.getsize(target)
    digest = hashlib.sha256(open(target, "rb").read()).hexdigest()
    with open(target + ".sha256", "w") as f:
        f.write(f"{digest}  podwisp\n")
    print(f"built dist/podwisp ({size} bytes, v{version})")
    print(f"  sha256: {digest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
