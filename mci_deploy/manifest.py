"""mci.yml: the runtime manifest a repo ships. Parsing, validation and policy."""

import ipaddress
import re
from dataclasses import dataclass, field

import yaml

from .errors import ManifestError, MciError
from .units import parse_memory

ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
SERVICE_RE = re.compile(r"^[a-z][a-z0-9-]{0,20}$")
JOB_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,30}$")
LABEL_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
PATH_RE = re.compile(r"^/[A-Za-z0-9._~/-]*$")
PROJECT_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
VAR_RE = re.compile(r"\$\$|\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

TOP_KEYS = {"port", "health", "routes", "internal", "consumes", "env", "secret_files",
            "resources", "volumes", "jobs", "services", "dns"}
ROUTE_KEYS = {"host", "path", "match", "strip_prefix", "security_headers"}
SERVICE_KEYS = {"image", "memory", "cpus", "volumes", "env", "command"}


@dataclass(frozen=True)
class Route:
    host: str           # as written in mci.yml, before the environment prefix
    path: str = "/"
    match: str = "prefix"
    strip_prefix: bool = False
    security_headers: bool = True


@dataclass(frozen=True)
class ExtraService:
    name: str
    image: str          # after policy rewriting
    memory: int
    cpus: float
    volumes: tuple
    env: dict
    command: object     # None, str or list


@dataclass
class Manifest:
    port: int | None = None
    health: str | None = None
    routes: list = field(default_factory=list)
    internal_allow: list | None = None   # None = not reachable through the internal gateway
    consumes: list = field(default_factory=list)
    env: dict = field(default_factory=dict)
    secret_files: dict = field(default_factory=dict)
    memory: int | None = None
    cpus: float | None = None
    volumes: tuple = ()
    jobs: dict = field(default_factory=dict)
    services: dict = field(default_factory=dict)
    dns: tuple = ()     # resolvers for the app and its jobs, from policy.allowed_dns


def load_manifest(text, policy):
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise ManifestError([f"not valid YAML: {e}"])
    return parse_manifest(data or {}, policy)


def parse_manifest(data, policy):
    problems = []
    if not isinstance(data, dict):
        raise ManifestError(["the file must be a mapping (key: value)"])
    for k in sorted(set(data) - TOP_KEYS):
        problems.append(f"unknown key '{k}' (allowed: {', '.join(sorted(TOP_KEYS))})")

    m = Manifest()

    if "port" in data:
        if not isinstance(data["port"], int) or not 1 <= data["port"] <= 65535:
            problems.append("port must be a number between 1 and 65535")
        else:
            m.port = data["port"]

    if "health" in data:
        if not _is_path(data["health"]):
            problems.append("health must be a path like /healthz")
        else:
            m.health = data["health"]

    for i, r in enumerate(_as_list(data.get("routes"), "routes", problems)):
        route = _parse_route(r, f"routes[{i}]", problems)
        if route:
            m.routes.append(route)
    seen = set()
    for r in m.routes:
        key = (r.host, r.path, r.match)
        if key in seen:
            problems.append(f"route {r.host}{r.path} is listed twice")
        seen.add(key)

    if "internal" in data:
        internal = data["internal"]
        if not isinstance(internal, dict) or set(internal) - {"allow"}:
            problems.append("internal must be a mapping with only 'allow'")
        else:
            allow = _as_list(internal.get("allow", []), "internal.allow", problems)
            bad = [a for a in allow if not isinstance(a, str) or not PROJECT_RE.match(a)]
            if bad:
                problems.append(f"internal.allow has names that are not project names: {bad}")
            m.internal_allow = [a for a in allow if a not in bad]

    consumes = _as_list(data.get("consumes"), "consumes", problems)
    bad = [c for c in consumes if not isinstance(c, str) or not PROJECT_RE.match(c)]
    if bad:
        problems.append(f"consumes has names that are not project names: {bad}")
    m.consumes = [c for c in consumes if c not in bad]

    m.env = _parse_env(data.get("env"), "env", problems)

    sf = data.get("secret_files") or {}
    if not isinstance(sf, dict):
        problems.append("secret_files must be a mapping CI_VARIABLE: /path/in/container")
    else:
        for k, v in sf.items():
            if not ENV_KEY_RE.match(str(k)):
                problems.append(f"secret_files key '{k}' is not a CI variable name")
            elif not _is_abs_path(v):
                problems.append(f"secret_files.{k} must be an absolute path in the container")
            else:
                m.secret_files[k] = v

    res = data.get("resources") or {}
    if not isinstance(res, dict) or set(res) - {"memory", "cpus"}:
        problems.append("resources may only have memory and cpus")
    else:
        m.memory = _memory(res.get("memory"), "resources.memory", policy, problems)
        m.cpus = _cpus(res.get("cpus"), "resources.cpus", policy, problems)

    m.volumes = _volumes(data.get("volumes"), "volumes", policy, problems)

    jobs = data.get("jobs") or {}
    if not isinstance(jobs, dict):
        problems.append("jobs must be a mapping name: command")
    else:
        for name, cmd in jobs.items():
            if not JOB_RE.match(str(name)):
                problems.append(f"job name '{name}' may only use a-z, 0-9, - and _")
            elif not isinstance(cmd, str) or not cmd.strip():
                problems.append(f"jobs.{name} must be a command (text)")
            else:
                m.jobs[str(name)] = cmd

    services = data.get("services") or {}
    if not isinstance(services, dict):
        problems.append("services must be a mapping name: {image: ...}")
    else:
        if len(services) > policy.max_extra_services:
            problems.append(f"at most {policy.max_extra_services} extra services are allowed")
        for name, spec in services.items():
            svc = _parse_service(str(name), spec, policy, problems)
            if svc:
                m.services[svc.name] = svc

    m.dns = _dns(data.get("dns"), policy, problems)

    if problems:
        raise ManifestError(problems)
    return m


def _dns(value, policy, problems):
    servers = _as_list(value, "dns", problems)
    out = []
    for s in servers:
        try:
            addr = str(ipaddress.ip_address(str(s)))
        except ValueError:
            problems.append(f"dns: '{s}' is not an IP address")
            continue
        if addr not in policy.allowed_dns:
            problems.append(f"dns: {addr} is not allowed (allowed: {', '.join(policy.allowed_dns) or 'none'})")
            continue
        out.append(addr)
    if len(servers) > 3:
        problems.append("dns: at most 3 servers")
    return tuple(out)


def _as_list(value, where, problems):
    if value is None:
        return []
    if not isinstance(value, list):
        problems.append(f"{where} must be a list")
        return []
    return value


def _is_path(v):
    return isinstance(v, str) and bool(PATH_RE.match(v)) and ".." not in v


def _is_abs_path(v):
    return _is_path(v) and v != "/" and not v.endswith("/")


def _parse_route(r, where, problems):
    if not isinstance(r, dict):
        problems.append(f"{where} must be a mapping with host and path")
        return None
    for k in sorted(set(r) - ROUTE_KEYS):
        problems.append(f"{where}: unknown key '{k}'")
    host = str(r.get("host", "")).lower()
    if not host:
        problems.append(f"{where}: host is required")
        return None
    path = r.get("path", "/")
    match = r.get("match", "prefix")
    if match not in ("prefix", "exact"):
        problems.append(f"{where}: match must be prefix or exact")
        return None
    if not _is_path(path):
        problems.append(f"{where}: path '{path}' must start with / and use only letters, digits, . _ ~ - /")
        return None
    if match == "prefix" and path != "/":
        path = path.rstrip("/")
    strip = r.get("strip_prefix", False)
    headers = r.get("security_headers", True)
    if not isinstance(strip, bool) or not isinstance(headers, bool):
        problems.append(f"{where}: strip_prefix and security_headers must be true or false")
        return None
    if strip and (match != "prefix" or path == "/"):
        problems.append(f"{where}: strip_prefix only works on a prefix path other than /")
        return None
    return Route(host=host, path=path, match=match, strip_prefix=strip, security_headers=headers)


def _parse_env(env, where, problems):
    out = {}
    if env is None:
        return out
    if not isinstance(env, dict):
        problems.append(f"{where} must be a mapping KEY: value")
        return out
    for k, v in env.items():
        if not ENV_KEY_RE.match(str(k)):
            problems.append(f"{where}: '{k}' is not a valid variable name")
            continue
        if isinstance(v, bool):
            v = "true" if v else "false"
        if not isinstance(v, (str, int, float)):
            problems.append(f"{where}.{k} must be text or a number")
            continue
        v = str(v)
        if "\n" in v:
            problems.append(f"{where}.{k} must be a single line")
            continue
        out[str(k)] = v
    return out


def _memory(value, where, policy, problems):
    if value is None:
        return None
    try:
        n = parse_memory(value)
    except ValueError as e:
        problems.append(f"{where}: {e}")
        return None
    if n < 16 * 1024**2:
        problems.append(f"{where} must be at least 16m")
    elif n > policy.max_memory:
        problems.append(f"{where} is above the limit of {policy.max_memory // 1024**2}m")
    return n


def _cpus(value, where, policy, problems):
    if value is None:
        return None
    try:
        n = float(value)
    except (TypeError, ValueError):
        problems.append(f"{where} must be a number like 0.5")
        return None
    if not 0.05 <= n <= policy.max_cpus:
        problems.append(f"{where} must be between 0.05 and {policy.max_cpus}")
        return None
    return n


def _volumes(value, where, policy, problems):
    vols = _as_list(value, where, problems)
    bad = [v for v in vols if not _is_abs_path(v)]
    if bad:
        problems.append(f"{where}: {bad} must be absolute paths in the container, like /data")
    if len(vols) > policy.max_volumes:
        problems.append(f"{where}: at most {policy.max_volumes} volumes")
    return tuple(v for v in vols if v not in bad)


def _parse_service(name, spec, policy, problems):
    where = f"services.{name}"
    if not SERVICE_RE.match(name) or name == "app":
        problems.append(f"{where}: name must be lowercase letters, digits and -, and not 'app'")
        return None
    if not isinstance(spec, dict):
        problems.append(f"{where} must be a mapping with at least image and memory")
        return None
    for k in sorted(set(spec) - SERVICE_KEYS):
        problems.append(f"{where}: key '{k}' is not allowed (allowed: {', '.join(sorted(SERVICE_KEYS))})")
    if "image" not in spec or "memory" not in spec:
        problems.append(f"{where}: image and memory are required")
        return None
    try:
        image = apply_image_policy(str(spec["image"]), policy)
    except MciError as e:
        problems.append(f"{where}: {e}")
        return None
    memory = _memory(spec["memory"], f"{where}.memory", policy, problems)
    cpus = _cpus(spec.get("cpus"), f"{where}.cpus", policy, problems)
    volumes = _volumes(spec.get("volumes"), f"{where}.volumes", policy, problems)
    env = _parse_env(spec.get("env"), f"{where}.env", problems)
    command = spec.get("command")
    if command is not None and not (isinstance(command, str) or
                                    (isinstance(command, list) and all(isinstance(c, str) for c in command))):
        problems.append(f"{where}.command must be text or a list of text")
        return None
    if memory is None:
        return None
    return ExtraService(name=name, image=image, memory=memory, cpus=cpus, volumes=volumes,
                        env=env, command=command)


def split_image(ref):
    """'harbor:4500/a/b:1.2' -> ('harbor:4500', 'a/b', '1.2', None)."""
    digest = None
    if "@" in ref:
        ref, digest = ref.split("@", 1)
    first, _, rest = ref.partition("/")
    if rest and ("." in first or ":" in first or first == "localhost"):
        registry, path = first, rest
    else:
        registry, path = None, ref
    tag = None
    if ":" in path.rsplit("/", 1)[-1]:
        path, tag = path.rsplit(":", 1)
    return registry, path, tag, digest


def apply_image_policy(ref, policy):
    registry, path, tag, digest = split_image(ref)
    if not tag and not digest:
        raise MciError(f"image '{ref}' needs an explicit tag, for example {ref}:1.2.3")
    if tag == "latest":
        raise MciError(f"image '{ref}': the tag 'latest' is not allowed, pin a version")
    suffix = f":{tag}" if tag else ""
    suffix += f"@{digest}" if digest else ""
    if registry in (None, "docker.io", "index.docker.io"):
        if policy.dockerhub_proxy:
            if "/" not in path:
                path = f"library/{path}"
            return f"{policy.dockerhub_proxy.rstrip('/')}/{path}{suffix}"
        if "docker.io" in policy.allowed_registries:
            return ref
        raise MciError(f"image '{ref}' comes from Docker Hub, which is not allowed here")
    if registry not in policy.allowed_registries:
        raise MciError(f"image '{ref}': registry {registry} is not allowed "
                       f"(allowed: {', '.join(policy.allowed_registries)})")
    return ref


def interpolate(value, environ, missing):
    """Replace ${NAME} with environ[NAME]; '$$' is a literal '$'. Unknown names go to missing."""
    def repl(m):
        if m.group(0) == "$$":
            return "$"
        name = m.group(1)
        if name not in environ:
            missing.add(name)
            return ""
        return environ[name]
    return VAR_RE.sub(repl, value)


APEX = "@"


def is_apex(raw, domain):
    """True for the apex of the domain: host "@" or the bare domain name itself."""
    return raw.lower() in (APEX, domain)


def resolve_host(raw, env_cfg, domain):
    """mci.yml host -> full host name for an environment. stage- prefix is added for staging.

    The apex ("@" or the bare domain) is the domain itself in prod and apex_host.<domain> elsewhere
    (staging: stage.<domain>). Which projects may use it is checked by the engine (apex_projects).
    """
    base = raw.lower()
    if is_apex(base, domain):
        return f"{env_cfg.apex_host}.{domain}" if env_cfg.apex_host else domain
    suffix = "." + domain
    if base.endswith(suffix):
        base = base[: -len(suffix)]
    if "." in base:
        raise MciError(f"host '{raw}' must be a single name under {domain} (no deeper levels)")
    full = env_cfg.host_prefix + base
    if not LABEL_RE.match(full):
        raise MciError(f"host '{raw}' -> '{full}' may only use a-z, 0-9 and -, at most 63 characters")
    return f"{full}.{domain}"
