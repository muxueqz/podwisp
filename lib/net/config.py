"""User-defined network registry (networks.json)."""

import json
import os

from lib.util import atomic_write_json

from .errors import NetworkError


def networks_path(run_root: str) -> str:
    return os.path.join(run_root, "networks.json")


def load_networks(run_root: str) -> dict:
    path = networks_path(run_root)
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    return {}


def save_networks(run_root: str, nets: dict):
    atomic_write_json(networks_path(run_root), nets, indent=2)


def create_network(run_root: str, name: str, subnet: str = None,
                   driver: str = "bridge", labels: dict = None) -> dict:
    """Register a user-defined network. Subnet auto-allocates 10.<n>.0.0/24."""
    nets = load_networks(run_root)
    if name in nets:
        raise NetworkError(f"network {name} already exists")
    if not subnet:
        used = {n.get("subnet", "").split(".")[1] for n in nets.values()}
        for i in range(10, 255):
            if str(i) not in used:
                subnet = f"10.{i}.0.0/24"
                break
        if not subnet:
            raise NetworkError("no free subnet in 10.x.0.0/24 range")
    cfg = {"name": name, "driver": driver, "subnet": subnet,
           "gateway": subnet.rsplit(".", 1)[0] + ".1"}
    if labels:
        cfg["labels"] = dict(labels)
    nets[name] = cfg
    save_networks(run_root, nets)
    return cfg

