"""podwisp 存储层：OCI 镜像拉取与内容寻址存储。

目录布局（store_root，默认 ~/.local/share/podwisp）：
    blobs/sha256/<hex>          压缩 blob（manifest/config/layer 原样保存）
    images/<image_id>/rootfs    解包后的只读 rootfs（同镜像多容器共享，零重复）
    images/<image_id>/config.json  OCI image config
    refs/<repo>:<tag>           文本文件，内容为 image_id
"""

import gzip
import hashlib
import json
import os
import shutil
import sys
import urllib.error
import urllib.request

# Python 3.14+ 标准库带 zstd；老版本回退到可选包
try:
    from compression import zstd as _zstd  # noqa: N811
except ImportError:
    _zstd = None

ACCEPT = ", ".join([
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.index.v1+json",
])


class RegistryError(Exception):
    pass


def _http(url, headers=None, data=None, method=None, timeout=30):
    req = urllib.request.Request(url, headers=headers or {}, data=data, method=method)
    if _PROXY_OPENER:
        return _PROXY_OPENER.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


# 可配置代理：config.toml 的 proxy 字段 / PODWISP_PROXY / https_proxy
_PROXY_OPENER = None


def set_proxy(proxy: str):
    global _PROXY_OPENER
    if proxy:
        _PROXY_OPENER = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        )


def get_proxy() -> str:
    import tomllib
    path = os.path.expanduser("~/.config/podwisp/config.toml")
    if os.path.exists(path):
        try:
            with open(path, "rb") as f:
                cfg = tomllib.load(f)
            if cfg.get("proxy"):
                return cfg["proxy"]
        except (OSError, ValueError):
            pass
    return os.environ.get("PODWISP_PROXY") or os.environ.get("https_proxy") \
        or "http://127.0.0.1:31081"  # 默认代理（127.1:31081）


class Reference:
    """解析镜像引用 -> (repo, tag_or_digest)"""

    def __init__(self, ref: str):
        self.original = ref
        repo = ref
        tag = "latest"
        digest = None
        if "@" in ref:
            repo, digest = ref.split("@", 1)
        elif ":" in ref and "/" not in ref.rsplit(":", 1)[1]:
            repo, tag = ref.rsplit(":", 1)
        # registry 归一化
        first = repo.split("/")[0]
        if "/" not in repo or ("." not in first and ":" not in first):
            # docker.io 简写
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
        # registry v2 API 路径里的仓库名不含 docker.io/ 前缀
        return self.repo[len("docker.io/"):] if self.repo.startswith("docker.io/") else self.repo

    def auth_scope(self):
        # registry-1.docker.io 是 docker.io 的规范 API 主机
        host = "registry-1.docker.io" if self.registry == "index.docker.io" else self.registry
        return f"https://{host}", f"repository:{self.repo_api}"

    def short(self):
        return self.original


class Store:
    def __init__(self, store_root: str):
        self.root = os.path.expanduser(store_root)
        set_proxy(get_proxy())
        self.blobs = os.path.join(self.root, "blobs", "sha256")
        self.images = os.path.join(self.root, "images")
        self.refs = os.path.join(self.root, "refs")
        for d in (self.blobs, self.images, self.refs):
            os.makedirs(d, exist_ok=True)

    # ---------- blob 基础 ----------

    def blob_path(self, digest: str) -> str:
        _, hex_ = digest.split(":", 1)
        return os.path.join(self.blobs, hex_)

    def _save_blob(self, data: bytes) -> str:
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        path = self.blob_path(digest)
        if not os.path.exists(path):
            tmp = path + ".tmp." + str(os.getpid())
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, path)
        return digest

    # ---------- registry 拉取 ----------

    def _candidate_hosts(self, ref: Reference):
        """直连 registry（docker.io 用 registry.docker.io，经代理）。"""
        base, _ = ref.auth_scope()
        return [base]

    def _auth_token(self, base: str, ref: Reference, headers: dict):
        """处理 401 WWW-Authenticate 流程，成功则给 headers 加上 Authorization。"""
        try:
            _http(f"{base}/v2/{ref.repo_api}/manifests/latest", headers)
            return True
        except urllib.error.HTTPError as e:
            if e.code != 401:
                return False
            www = e.headers.get("WWW-Authenticate", "")
            # 例：Bearer realm="https://auth.docker.io/token",service="registry.docker.io",...
            import re
            m_realm = re.search(r'realm="([^"]+)"', www)
            m_service = re.search(r'service="([^"]+)"', www)
            realm = m_realm.group(1) if m_realm else "https://auth.docker.io/token"
            service = m_service.group(1) if m_service else "registry.docker.io"
            scope = f"repository:{ref.repo_api}:pull"
            tok_url = f"{realm}?service={service}&scope={scope}"
            try:
                with _http(tok_url) as r:
                    token = json.load(r).get("token")
            except (urllib.error.URLError, ValueError):
                return False
            headers["Authorization"] = f"Bearer {token}"
            return True

    def _pull_manifest(self, ref: Reference):
        import time
        last_err = None
        for base in self._candidate_hosts(ref):
            for attempt in range(3):  # 网络抖动重试
                headers = {"Accept": ACCEPT}
                try:
                    self._auth_token(base, ref, headers)
                    url = f"{base}/v2/{ref.repo_api}/manifests/{ref.digest or ref.tag}"
                    with _http(url, headers) as r:
                        data = r.read()
                        ctypes = r.headers.get("Content-Type", "")
                    return data, ctypes, headers, base
                except (urllib.error.URLError, urllib.error.HTTPError) as e:
                    last_err = e
                    time.sleep(1 + attempt)
        raise RegistryError(f"pull manifest {ref.original}: all hosts failed ({last_err})")

    def _fetch_blob(self, ref: Reference, digest: str, headers):
        """下载 blob 并校验 sha256；代理抖动可能导致传输损坏，重试 3 次。"""
        import time
        h = dict(headers)
        h["Accept"] = ACCEPT
        _, expect_hex = digest.split(":", 1)
        last_err = None
        for attempt in range(3):
            last_err = None
            for base in self._candidate_hosts(ref):
                url = f"{base}/v2/{ref.repo_api}/blobs/{digest}"
                try:
                    with _http(url, h) as r:
                        data = r.read()
                    if hashlib.sha256(data).hexdigest() != expect_hex:
                        raise RegistryError(f"digest mismatch for {digest}")
                    return data
                except (urllib.error.URLError, urllib.error.HTTPError) as e:
                    last_err = e
            time.sleep(1 + attempt)
        raise RegistryError(f"fetch blob {digest}: all hosts failed ({last_err})")

    def pull(self, ref_str: str) -> str:
        """拉取镜像，返回 image_id（config digest）。已存在则跳过下载。"""
        ref = Reference(ref_str)
        # 已有 ref 记录且镜像存在则复用
        ref_file = os.path.join(self.refs, ref.original.replace("/", "_"))
        if ref.digest is None and os.path.exists(ref_file):
            with open(ref_file) as f:
                img_id = f.read().strip()
            if os.path.isdir(os.path.join(self.images, img_id.replace(":", "_"), "rootfs")):
                return img_id

        manifest_data, ctype, headers, _ = self._pull_manifest(ref)
        man_digest = self._save_blob(manifest_data)

        manifest = json.loads(manifest_data)
        mtype = manifest.get("mediaType", ctype)
        if "index" in mtype or "manifest.list" in mtype:
            # 多架构索引：取第一个 manifest（后续可加平台选择）
            if not manifest.get("manifests"):
                raise RegistryError(f"empty index for {ref.original}")
            m0 = manifest["manifests"][0]
            ref.digest = m0["digest"]
            manifest_data, ctype, headers, _ = self._pull_manifest(ref)
            self._save_blob(manifest_data)
            manifest = json.loads(manifest_data)

        config_digest = manifest["config"]["digest"]
        config_data = self._fetch_blob(ref, config_digest, headers)
        self._save_blob(config_data)
        img_id = config_digest

        for layer in manifest["layers"]:
            digest = layer["digest"]
            path = self.blob_path(digest)
            if not os.path.exists(path):
                data = self._fetch_blob(ref, digest, headers)
                self._save_blob(data)

        img_dir = os.path.join(self.images, img_id.replace(":", "_"))
        if not os.path.isdir(os.path.join(img_dir, "rootfs")):
            os.makedirs(img_dir, exist_ok=True)
            with open(os.path.join(img_dir, "config.json"), "wb") as f:
                f.write(config_data)
            with open(os.path.join(img_dir, "manifest.json"), "w") as f:
                json.dump(manifest, f)
            rootfs = os.path.join(img_dir, "rootfs")
            os.makedirs(rootfs)
            self._unpack_layers(manifest, ref, headers, rootfs)

        with open(ref_file, "w") as f:
            f.write(img_id)
        return img_id

    # ---------- 解包（白名单式白口处理） ----------

    @staticmethod
    def _decompress(data: bytes, media_type: str) -> bytes:
        if media_type.endswith("gzip"):
            return gzip.decompress(data)
        if media_type.endswith("zstd"):
            if _zstd is not None:
                return _zstd.decompress(data)
            import subprocess
            p = subprocess.run(["zstd", "-d", "--stdout"], input=data,
                               capture_output=True, check=True)
            return p.stdout
        return data  # 未压缩层

    def _unpack_layers(self, manifest: dict, ref: Reference, headers, rootfs: str):
        for layer in manifest["layers"]:
            digest = layer["digest"]
            media = layer.get("mediaType", "")
            path = self.blob_path(digest)
            with open(path, "rb") as f:
                data = f.read()
            raw = self._decompress(data, media)
            self._apply_tar(raw, rootfs)

    @staticmethod
    def _apply_tar(raw: bytes, rootfs: str):
        """按 OCI 约定应用 tar 层：.wh. 白口文件转删除/清空。"""
        import io
        import tarfile
        with tarfile.open(fileobj=io.BytesIO(raw)) as tf:
            for m in tf.getmembers():
                name = m.name
                base = os.path.basename(name)
                dirname = os.path.dirname(name)
                if base == ".wh..wh..opq":
                    # 不透明目录：清空目标目录
                    target = os.path.join(rootfs, dirname)
                    if os.path.isdir(target):
                        for entry in os.listdir(target):
                            shutil.rmtree(os.path.join(target, entry), ignore_errors=True)
                            if os.path.isfile(os.path.join(target, entry)):
                                os.remove(os.path.join(target, entry))
                    continue
                if base.startswith(".wh."):
                    target = os.path.join(rootfs, dirname, base[4:])
                    if os.path.isdir(target):
                        shutil.rmtree(target, ignore_errors=True)
                    elif os.path.exists(target):
                        os.remove(target)
                    continue
                # 路径安全
                dest = os.path.realpath(os.path.join(rootfs, name))
                if not dest.startswith(os.path.realpath(rootfs) + os.sep):
                    continue
                try:
                    # filter='tar'：OCI 层中绝对路径符号链接合法（在容器根内解析）；
                    # 路径逃逸已由上方 realpath 检查防护
                    tf.extract(m, rootfs, filter='tar')
                except (OSError, KeyError) as e:
                    print(f"podwisp: layer extract skip {name}: {e}", file=sys.stderr)

    # ---------- 查询 ----------

    def image_dir(self, image_id: str) -> str:
        return os.path.join(self.images, image_id.replace(":", "_"))

    def image_config(self, image_id: str) -> dict:
        with open(os.path.join(self.image_dir(image_id), "config.json")) as f:
            return json.load(f)

    def resolve(self, ref_str: str):
        """ref -> image_id；本地不存在则拉取。"""
        ref = Reference(ref_str)
        ref_file = os.path.join(self.refs, ref.original.replace("/", "_"))
        if os.path.exists(ref_file):
            with open(ref_file) as f:
                img_id = f.read().strip()
            if os.path.isdir(os.path.join(self.images, img_id.replace(":", "_"), "rootfs")):
                return img_id
        return self.pull(ref_str)
