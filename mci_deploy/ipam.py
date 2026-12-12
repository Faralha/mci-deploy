"""Subnet allocation for project networks. One /26 (by default) per project per environment."""

import ipaddress
import os

from .errors import MciError
from .fsutil import read_json, write_json

EDGE_KEY = "_edge"


class Ipam:
    def __init__(self, config):
        self.config = config
        self.path = os.path.join(config.state_dir, "ipam.json")
        self.data = read_json(self.path, {})

    def get(self, env, key):
        s = self.data.get(env, {}).get(key)
        return ipaddress.ip_network(s) if s else None

    def allocations(self, env):
        return {k: ipaddress.ip_network(v) for k, v in self.data.get(env, {}).items()}

    def allocate(self, env, key, existing_subnets):
        """Return the subnet for key, allocating the next free one if needed.

        existing_subnets: every subnet Docker already uses, so we never overlap a network
        created outside the engine.
        """
        current = self.get(env, key)
        if current:
            return current
        pool = self.config.env(env).pool
        taken = [ipaddress.ip_network(s) for e in self.data.values() for s in e.values()]
        taken += [ipaddress.ip_network(s) for s in existing_subnets]
        for candidate in pool.subnets(new_prefix=self.config.subnet_prefix):
            if not any(candidate.overlaps(t) for t in taken):
                self.data.setdefault(env, {})[key] = str(candidate)
                write_json(self.path, self.data)
                return candidate
        raise MciError(f"address pool {pool} for {env} is full; ask DevOps")


def gateway_ip(subnet):
    """Fixed address of the gateway container inside a project network."""
    return subnet[2]


def bridge_ip(subnet):
    return subnet[1]


def dynamic_range(subnet):
    """Docker hands out addresses only from the upper half of the subnet.

    The lower half stays free for fixed addresses such as the gateway at .2; without this,
    a container started first can take .2 and the gateway cannot attach.
    """
    return list(subnet.subnets(prefixlen_diff=1))[1]
