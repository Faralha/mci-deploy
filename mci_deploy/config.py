"""Central configuration, owned by DevOps: /etc/mci/{config,policy,projects}.yml."""

import ipaddress
import os
from dataclasses import dataclass, field

import yaml

from .errors import MciError
from .units import parse_memory

DEFAULT_DIR = "/etc/mci"


@dataclass(frozen=True)
class EnvConfig:
    name: str
    refs: tuple
    host_prefix: str
    tunnel: str
    pool: ipaddress.IPv4Network
    # Label under the domain that serves a repo's apex route (host "@"). Empty = the domain itself.
    apex_host: str = ""


# Public resolvers allowed for `dns:` in mci.yml unless policy.yml says otherwise
DEFAULT_ALLOWED_DNS = ("1.1.1.1", "1.0.0.1", "8.8.8.8", "8.8.4.4")


@dataclass(frozen=True)
class Policy:
    allowed_registries: tuple
    dockerhub_proxy: str | None
    max_extra_services: int
    max_memory: int
    max_cpus: float
    max_volumes: int
    # Resolvers a repo may set with `dns:` in mci.yml (e.g. to reach a host that the server's own DNS
    # answers with 127.0.0.1). Empty = the key is refused.
    allowed_dns: tuple = ()


@dataclass(frozen=True)
class Projects:
    # GitLab namespace path -> project slug. Longest prefix wins.
    namespaces: dict
    quota_memory: dict
    default_quota_memory: int
    allow_unlisted: bool


@dataclass(frozen=True)
class Config:
    domain: str
    gitlab_url: str
    gitlab_ca: str | None
    registry: str
    state_dir: str
    log_dir: str
    deployer_user: str
    subnet_prefix: int
    environments: dict
    gateway_image: str
    cloudflared_image: str
    cloudflared_bin: str
    cloudflared_dir: str
    health_timeout: int
    releases_kept: int
    default_memory: int
    default_cpus: float
    log_max_size: str
    log_max_file: str
    dns_takeover: frozenset
    policy: Policy
    projects: Projects
    # Project slugs (projects.yml) that may serve the apex of the domain (host "@"). Empty = nobody.
    apex_projects: frozenset = frozenset()
    config_dir: str = field(default=DEFAULT_DIR)

    def env(self, name):
        try:
            return self.environments[name]
        except KeyError:
            raise MciError(f"unknown environment '{name}' (known: {', '.join(self.environments)})")


def _read(path, required=True):
    if not os.path.exists(path):
        if required:
            raise MciError(f"configuration file {path} is missing")
        return {}
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_config(config_dir=DEFAULT_DIR):
    c = _read(os.path.join(config_dir, "config.yml"))
    p = _read(os.path.join(config_dir, "policy.yml"), required=False)
    pr = _read(os.path.join(config_dir, "projects.yml"), required=False)

    envs = {}
    for name, e in (c.get("environments") or {}).items():
        prefix = e.get("host_prefix", "")
        envs[name] = EnvConfig(
            name=name,
            refs=tuple(e.get("refs") or ()),
            host_prefix=prefix,
            tunnel=e["tunnel"],
            pool=ipaddress.ip_network(e["pool"]),
            # staging with host_prefix "stage-" serves its apex at stage.<domain>; prod serves the domain itself
            apex_host=str(e.get("apex_host", prefix.rstrip("-"))),
        )
    pools = [e.pool for e in envs.values()]
    for i, a in enumerate(pools):
        for b in pools[i + 1:]:
            if a.overlaps(b):
                raise MciError(f"address pools {a} and {b} overlap")

    policy = Policy(
        allowed_registries=tuple(p.get("allowed_registries") or (c["registry"],)),
        dockerhub_proxy=p.get("dockerhub_proxy"),
        max_extra_services=int(p.get("max_extra_services", 3)),
        max_memory=parse_memory(p.get("max_memory_per_service", "4g")),
        max_cpus=float(p.get("max_cpus_per_service", 2)),
        max_volumes=int(p.get("max_volumes_per_service", 3)),
        allowed_dns=tuple(str(a) for a in (p.get("allowed_dns", DEFAULT_ALLOWED_DNS) or ())),
    )

    namespaces, quotas = {}, {}
    for slug, spec in (pr.get("projects") or {}).items():
        for ns in spec.get("namespaces") or ():
            namespaces[ns.strip("/")] = slug
        if spec.get("quota_memory"):
            quotas[slug] = parse_memory(spec["quota_memory"])
    projects = Projects(
        namespaces=namespaces,
        quota_memory=quotas,
        default_quota_memory=parse_memory(pr.get("default_quota_memory", "4g")),
        allow_unlisted=bool(pr.get("allow_unlisted", True)),
    )

    cf = c.get("cloudflared") or {}
    defaults = c.get("defaults") or {}
    return Config(
        domain=c["domain"],
        gitlab_url=c["gitlab_url"].rstrip("/"),
        gitlab_ca=c.get("gitlab_ca"),
        registry=c["registry"],
        state_dir=c.get("state_dir", "/srv/mci"),
        log_dir=c.get("log_dir", "/var/log/mci-deploy"),
        deployer_user=c.get("deployer_user", "mci-deployer"),
        subnet_prefix=int(c.get("subnet_prefix", 26)),
        environments=envs,
        gateway_image=c.get("gateway_image", "nginx:1.27-alpine"),
        cloudflared_image=cf.get("image", "cloudflare/cloudflared:2026.10.4"),
        cloudflared_bin=cf.get("bin", "/usr/local/bin/cloudflared"),
        cloudflared_dir=cf.get("dir", os.path.join(config_dir, "cloudflared")),
        health_timeout=int(c.get("health_timeout", 180)),
        releases_kept=int(c.get("releases_kept", 10)),
        default_memory=parse_memory(defaults.get("memory", "512m")),
        default_cpus=float(defaults.get("cpus", 1.0)),
        log_max_size=str(defaults.get("log_max_size", "10m")),
        log_max_file=str(defaults.get("log_max_file", "5")),
        dns_takeover=frozenset(h.lower() for h in (c.get("dns_takeover") or ())),
        policy=policy,
        projects=projects,
        apex_projects=frozenset(str(x) for x in (c.get("apex_projects") or ())),
        config_dir=config_dir,
    )
