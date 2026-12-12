import contextlib
import os
import subprocess
import sys

import pytest
import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from mci_deploy.config import load_config  # noqa: E402
from mci_deploy.gitlab import JobInfo  # noqa: E402


@pytest.fixture
def config(tmp_path):
    src = os.path.join(ROOT, "etc", "mci")
    dst = tmp_path / "etc"
    dst.mkdir()
    for name in ("config.yml", "policy.yml", "projects.yml"):
        example = name.replace(".yml", ".example.yml")
        data = yaml.safe_load(open(os.path.join(src, example), encoding="utf-8"))
        if name == "config.yml":
            data["state_dir"] = str(tmp_path / "srv")
            data["log_dir"] = str(tmp_path / "log")
            data["cloudflared"]["dir"] = str(tmp_path / "cf")
            data["health_timeout"] = 30
        (dst / name).write_text(yaml.safe_dump(data), encoding="utf-8")
    return load_config(str(dst))


class Proc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


class FakeDocker:
    """Just enough of the docker CLI for the engine's flows."""

    def __init__(self):
        self.networks = {"prod_network": "172.31.0.0/16"}
        self.ip_ranges = {}
        self.containers = {"mci-prod-gateway": {"networks": {"mci-prod-edge": "10.200.0.2"}, "Status": "running"},
                           "mci-staging-gateway": {"networks": {}, "Status": "running"}}
        self.healthy = set()          # containers whose health URL answers
        self.crash = set()            # containers that exit right after start
        self.nginx_ok = True
        self.pulled = []
        self.pull_auth = []
        self.local_images = {}
        self.calls = []
        self.images = {}

    # docker-like API used by the engine
    def pull(self, image, auth=None):
        self.pulled.append(image)
        self.pull_auth.append(auth)
        repo, tag = image.rsplit(":", 1)
        self.local_images.setdefault(repo, []).append(tag)

    def image_tags(self, repository):
        return list(self.local_images.get(repository, []))

    def rmi(self, image):
        repo, tag = image.rsplit(":", 1)
        self.local_images[repo].remove(tag)

    def image_ports(self, image):
        return self.images.get(image, [3000])

    def network_exists(self, name):
        return name in self.networks

    def network_create(self, name, subnet, gateway, labels, ip_range=None):
        self.networks[name] = str(subnet)
        self.ip_ranges[name] = str(ip_range)

    def all_subnets(self):
        return list(self.networks.values())

    def container_networks(self, name):
        c = self.containers.get(name)
        return None if c is None else dict(c["networks"])

    def connect(self, network, container, ip=None, aliases=()):
        self.containers[container]["networks"][network] = str(ip)

    def state(self, name):
        c = self.containers.get(name)
        if c is None:
            return None
        return {"Status": c["Status"], "Running": c["Status"] == "running", "Restarting": False,
                "ExitCode": 1 if c["Status"] == "exited" else 0, "StartedAt": "2026-10-29T00:00:00"}

    def exec(self, container, *cmd, check=True, timeout=60):
        self.calls.append(("exec", container) + cmd)
        if cmd[0] == "wget":
            target = cmd[-1].split("//")[1].split(":")[0]
            return Proc(0 if target in self.healthy else 1)
        if cmd[:2] == ("nginx", "-t"):
            return Proc(0 if self.nginx_ok else 1, stderr="" if self.nginx_ok else "emerg: bad")
        return Proc(0)

    def logs(self, container, tail=200, since=None):
        return f"logs of {container}"

    def action(self, verb, container):
        self.calls.append((verb, container))

    def rm(self, name):
        self.containers.pop(name, None)

    def run(self, *args, check=True, timeout=600, input=None, cwd=None):
        self.calls.append(("run",) + args)
        return Proc(0, stdout="job output")

    def compose(self, project, file, *args, cwd=None, check=True, timeout=900):
        self.calls.append(("compose", project) + args)
        doc = yaml.safe_load(open(file, encoding="utf-8").read().split("\n", 1)[1])
        services = doc["services"]
        if args[0] == "up":
            named = [a for a in args[1:] if not a.startswith("-")]
            for svc in named or services:
                name = services[svc]["container_name"]
                if name not in self.containers:
                    status = "exited" if name in self.crash else "running"
                    self.containers[name] = {"networks": {doc["networks"]["project"]["name"]: ""},
                                             "Status": status, "project": project}
            if "--remove-orphans" in args:
                keep = {s["container_name"] for s in services.values()}
                for name in [n for n, c in self.containers.items() if c.get("project") == project]:
                    if name not in keep:
                        del self.containers[name]
        elif args[0] == "rm":
            for svc in [a for a in args[1:] if not a.startswith("-")]:
                self.containers.pop(services[svc]["container_name"], None)
        return Proc(0)


class FakeDns:
    def __init__(self):
        self.hosts = []

    def ensure(self, env_cfg, host):
        if host in self.hosts:
            return False
        self.hosts.append(host)
        return True


def make_job(path="acme-research/be_sample_app", ref="main", sha="ab9474d1ffff0000"):
    return JobInfo(job_id=42, project_path=path, ref=ref, sha=sha, user="alice", status="running")


@pytest.fixture
def fake_docker():
    return FakeDocker()


@pytest.fixture
def engine_factory(config, fake_docker):
    from mci_deploy.audit import Audit
    from mci_deploy.engine import Engine

    def factory(job=None, out=None):
        job = job or make_job()
        lines = out if out is not None else []
        return Engine(config, docker=fake_docker, dns=FakeDns(), audit=Audit(config.log_dir),
                      verify=lambda token: job, lock=lambda *a, **k: contextlib.nullcontext(),
                      repo_lock=lambda *a, **k: contextlib.nullcontext(),
                      out=lines.append, sleep=lambda s: None)
    return factory


def git_available():
    try:
        subprocess.run(["git", "--version"], capture_output=True)
        return True
    except OSError:
        return False
