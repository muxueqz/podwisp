"""Registry auth commands: search/login/logout + authfile storage."""

import json
import os
import sys

from lib.cliutil import _opt, _parse_simple_flags, die, die_error, die_usage
from lib.runtime import ContainerRuntime
from lib.store import Store


def cmd_search(rt: ContainerRuntime, store: Store, args):
    """podman search: query the docker.io registry search API."""
    from lib.store import _http
    from urllib.parse import urlencode
    term = next((a for a in (args.rest or []) if not a.startswith("-")), None)
    if not term:
        die_usage("search", "search <term>")
    limit = 25
    rest = args.rest or []
    if "--limit" in rest:
        try:
            limit = int(rest[rest.index("--limit") + 1])
        except (IndexError, ValueError):
            pass
    url = "https://index.docker.io/v1/search?" + urlencode(
        {"q": term, "n": limit})
    try:
        with _http(url) as r:
            data = json.load(r)
    except OSError as e:
        die_error(f"search: registry unreachable ({e})")
    print(f"{'NAME':<40}{'DESCRIPTION':<48}{'STARS':>7} OFFICIAL")
    for it in data.get("results", []):
        desc = (it.get("description") or "").replace("\n", " ")[:46]
        print(f"{it.get('name', ''):<40}{desc:<48}"
              f"{it.get('star_count', 0):>7} "
              f"{'[OK]' if it.get('is_official') else ''}")
    return 0


def _authfile_path(store: Store, override: str = None) -> str:
    """Resolve the authfile: --authfile > PODWISP_AUTHFILE > <store>/auth.json."""
    return (override or os.environ.get("PODWISP_AUTHFILE")
            or os.path.join(store.root, "auth.json"))


def _read_authfile(path: str) -> dict:
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _write_authfile(path: str, data: dict):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w") as f:
        json.dump(data, f)
    os.chmod(path, 0o600)


def cmd_login(rt: ContainerRuntime, store: Store, args):
    """podman login: store registry credentials in the podwisp authfile."""
    import base64
    import getpass
    opts, pos = _parse_simple_flags(
        "login", args.rest or [],
        value_opts=("u", "username", "p", "password", "a", "authfile"),
        bool_opts=("password-stdin",))
    user = _opt(opts, "u", "username")
    pwd = _opt(opts, "p", "password")
    authfile = _opt(opts, "a", "authfile")
    stdin = bool(_opt(opts, "password-stdin"))
    registry = pos[0] if pos else None
    registry = registry or "docker.io"
    if stdin:
        pwd = sys.stdin.readline().rstrip("\n")
    if not user:
        user = (input("Username: ") if sys.stdin.isatty()
                else os.environ.get("PODWISP_USER", ""))
    if pwd is None:
        pwd = (getpass.getpass("Password: ") if sys.stdin.isatty()
               else os.environ.get("PODWISP_PASS", ""))
    if not user or pwd is None:
        die("login: username and password required")
    path = _authfile_path(store, authfile)
    data = _read_authfile(path)
    data.setdefault("auths", {})[registry] = {
        "auth": base64.b64encode(f"{user}:{pwd}".encode()).decode()}
    _write_authfile(path, data)
    print("Login Succeeded!")
    return 0


def cmd_logout(rt: ContainerRuntime, store: Store, args):
    """podman logout: remove registry credentials from the authfile."""
    opts, pos = _parse_simple_flags(
        "logout", args.rest or [], value_opts=("a", "authfile"))
    authfile = _opt(opts, "a", "authfile")
    registry = pos[0] if pos else None
    registry = registry or "docker.io"
    path = _authfile_path(store, authfile)
    data = _read_authfile(path)
    if registry in (data.get("auths") or {}):
        del data["auths"][registry]
        _write_authfile(path, data)
        print(f"Removed login credentials for {registry}")
    else:
        print(f"Not logged in to {registry}")
    return 0


