"""The bundle is how a CI job hands its inputs to the engine.

`mci-deploy bundle` runs as the unprivileged runner user inside the job: it reads mci.yml,
resolves ${CI_VARIABLES}, and writes a directory. `sudo mci-deploy apply` then reads that
directory as root, refusing symlinks and special files so a job cannot make root copy a
file it is not allowed to read.
"""

import json
import os
import re
import shutil
import stat
from dataclasses import dataclass, field

from .errors import MciError
from .fsutil import env_file_text, parse_env_text
from .manifest import interpolate, load_manifest

FORMAT = 1
MAX_FILE = 1024 * 1024
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")

# Values only the engine knows. ${MCI_GATEWAY_IP} etc. pass through the bundle untouched
# and are filled in at deploy time (see substitute_runtime).
RUNTIME_VARS = ("MCI_GATEWAY_IP", "MCI_PUBLIC_URL", "MCI_ENV", "MCI_PROJECT", "MCI_REPO", "MCI_SHA")


def substitute_runtime(text, values):
    for name in RUNTIME_VARS:
        text = text.replace("${" + name + "}", str(values.get(name, "")))
    return text


@dataclass
class Bundle:
    env: str
    manifest_text: str
    app_env: str
    service_envs: dict = field(default_factory=dict)
    secrets: dict = field(default_factory=dict)


def build_bundle(out_dir, env_name, manifest_path, environ, policy):
    if not os.path.isfile(manifest_path):
        raise MciError(f"{manifest_path} not found; every deployed repo needs an mci.yml")
    with open(manifest_path, encoding="utf-8") as f:
        text = f.read()
    m = load_manifest(text, policy)

    missing = set()
    environ = {**environ, **{n: "${" + n + "}" for n in RUNTIME_VARS}}
    app_env = {}
    raw = environ.get("APP_ENV_FILE")
    if raw:
        if os.path.isfile(raw):
            with open(raw, encoding="utf-8") as f:
                raw = f.read()
        app_env.update(parse_env_text(raw))
    for k, v in m.env.items():
        app_env[k] = interpolate(v, environ, missing)

    service_envs = {}
    for svc in m.services.values():
        service_envs[svc.name] = {k: interpolate(v, environ, missing) for k, v in svc.env.items()}

    secrets = {}
    for name in m.secret_files:
        val = environ.get(name)
        if val is None:
            missing.add(name)
        elif os.path.isfile(val):
            with open(val, "rb") as f:
                secrets[name] = f.read()
        else:
            secrets[name] = val.encode()

    if missing:
        raise MciError("these CI/CD variables are not available to this job: "
                       f"{', '.join(sorted(missing))}. Check the name, and if the variable is "
                       "Protected or scoped to an environment, that this branch and environment match.")

    if os.path.exists(out_dir):
        shutil.rmtree(out_dir)
    os.makedirs(os.path.join(out_dir, "services"))
    os.makedirs(os.path.join(out_dir, "secrets"))
    os.chmod(out_dir, 0o700)
    _write(os.path.join(out_dir, "meta.json"), json.dumps({"format": FORMAT, "env": env_name}).encode())
    _write(os.path.join(out_dir, "mci.yml"), text.encode())
    _write(os.path.join(out_dir, "app.env"), env_file_text(app_env).encode())
    for name, env in service_envs.items():
        _write(os.path.join(out_dir, "services", f"{name}.env"), env_file_text(env).encode())
    for name, data in secrets.items():
        _write(os.path.join(out_dir, "secrets", name), data)
    return m


def _write(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def _read_safe(path):
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode):
        raise MciError(f"bundle entry {os.path.basename(path)} is not a regular file")
    if st.st_size > MAX_FILE:
        raise MciError(f"bundle entry {os.path.basename(path)} is larger than 1 MB")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as f:
        return f.read()


def _list_safe(path):
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode):
        raise MciError(f"bundle entry {os.path.basename(path)} is not a directory")
    names = sorted(os.listdir(path))
    for n in names:
        if not NAME_RE.match(n):
            raise MciError(f"bundle entry name '{n}' is not allowed")
    return names


def read_bundle(path):
    if not os.path.isabs(path):
        raise MciError("bundle path must be absolute")
    top = _list_safe(path)
    for required in ("meta.json", "mci.yml", "app.env"):
        if required not in top:
            raise MciError(f"bundle is missing {required}")
    meta = json.loads(_read_safe(os.path.join(path, "meta.json")))
    if meta.get("format") != FORMAT:
        raise MciError("bundle was made by a different mci-deploy version")
    b = Bundle(
        env=meta["env"],
        manifest_text=_read_safe(os.path.join(path, "mci.yml")).decode(),
        app_env=_read_safe(os.path.join(path, "app.env")).decode(),
    )
    if "services" in top:
        for n in _list_safe(os.path.join(path, "services")):
            if n.endswith(".env"):
                b.service_envs[n[:-4]] = _read_safe(os.path.join(path, "services", n)).decode()
    if "secrets" in top:
        for n in _list_safe(os.path.join(path, "secrets")):
            b.secrets[n] = _read_safe(os.path.join(path, "secrets", n))
    return b
