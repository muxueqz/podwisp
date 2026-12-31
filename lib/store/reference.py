"""Image reference parsing and platform manifest selection."""

import platform


def _host_arch() -> str:
    return {"x86_64": "amd64", "amd64": "amd64",
            "aarch64": "arm64", "arm64": "arm64"}.get(
        platform.machine(), platform.machine())



def select_manifest_digest(manifest: dict, arch: str = None,
                           osname: str = "linux"):
    """Pick a manifest digest from an OCI index for this platform:
    exact os+arch, then arch, then os, then the first entry."""
    entries = manifest.get("manifests") or []
    if not entries:
        return None
    arch = arch or _host_arch()
    def plat(e):
        return e.get("platform") or {}
    for want_os, want_arch in ((osname, arch), (None, arch), (osname, None)):
        for e in entries:
            pl = plat(e)
            if want_os is not None and pl.get("os") != want_os:
                continue
            if want_arch is not None and pl.get("architecture") != want_arch:
                continue
            return e.get("digest")
    return entries[0].get("digest")



class Reference:
    """Parse an image reference -> (repo, tag_or_digest)"""

    def __init__(self, ref: str):
        self.original = ref
        repo = ref
        tag = "latest"
        digest = None
        if "@" in ref:
            repo, digest = ref.split("@", 1)
            # repo:tag@digest — digest wins; the tag must be stripped from
            # the repo segment or the manifest path keeps a colon (404)
            if ":" in repo and "/" not in repo.rsplit(":", 1)[1]:
                repo, tag = repo.rsplit(":", 1)
        elif ":" in ref and "/" not in ref.rsplit(":", 1)[1]:
            repo, tag = ref.rsplit(":", 1)
        # registry normalization
        first = repo.split("/")[0]
        if "/" not in repo or ("." not in first and ":" not in first):
            # docker.io shorthand
            if "/" not in repo:
                repo = f"library/{repo}"
            self.registry = "index.docker.io"
            self.repo = f"docker.io/{repo}"
        else:
            self.registry = first
            self.repo = repo[len(first) + 1:]
        self.tag = tag
        self.digest = digest
        if self.registry == "docker.io":
            self.registry = "index.docker.io"

    @property
    def repo_api(self):
        # the registry v2 API path does not carry the docker.io/ prefix
        return self.repo[len("docker.io/"):] if self.repo.startswith("docker.io/") else self.repo

    def auth_scope(self):
        # registry-1.docker.io is the canonical API host for docker.io
        host = "registry-1.docker.io" if self.registry == "index.docker.io" else self.registry
        return f"https://{host}", f"repository:{self.repo_api}"

    def short(self):
        return self.original

