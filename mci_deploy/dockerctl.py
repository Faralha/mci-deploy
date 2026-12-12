"""Thin wrapper around the docker CLI. Tests replace it with a fake."""

import json
import shutil
import subprocess
import tempfile

from .errors import MciError


class Docker:
    def __init__(self, binary="docker"):
        self.binary = binary

    def run(self, *args, check=True, timeout=600, input=None, cwd=None):
        proc = subprocess.run([self.binary, *args], capture_output=True, text=True,
                              timeout=timeout, input=input, cwd=cwd)
        if check and proc.returncode != 0:
            raise MciError(f"docker {' '.join(args[:3])} failed: {proc.stderr.strip() or proc.stdout.strip()}")
        return proc

    def compose(self, project, file, *args, cwd=None, check=True, timeout=900):
        return self.run("compose", "-p", project, "-f", file, *args, cwd=cwd, check=check, timeout=timeout)

    def pull(self, image, auth=None):
        """auth = (registry, user, password). The login lives in a throwaway config directory,
        so a CI job token is never written to root's docker config."""
        if not auth:
            self.run("pull", "--quiet", image, timeout=1800)
            return
        registry, user, password = auth
        cfg = tempfile.mkdtemp(prefix="mci-docker-")
        try:
            self.run("--config", cfg, "login", registry, "-u", user, "--password-stdin", input=password)
            self.run("--config", cfg, "pull", "--quiet", image, timeout=1800)
        finally:
            shutil.rmtree(cfg, ignore_errors=True)

    def image_tags(self, repository):
        out = self.run("image", "ls", repository, "--format", "{{.Tag}}", check=False).stdout
        return [t for t in out.split() if t and t != "<none>"]

    def rmi(self, image):
        self.run("image", "rm", image, check=False)

    def image_ports(self, image):
        out = self.run("image", "inspect", "-f", "{{json .Config.ExposedPorts}}", image).stdout.strip()
        ports = json.loads(out) if out and out != "null" else {}
        return sorted(int(p.split("/")[0]) for p in ports if p.endswith("/tcp"))

    def network_exists(self, name):
        return self.run("network", "inspect", name, check=False).returncode == 0

    def network_create(self, name, subnet, gateway, labels, ip_range=None):
        args = ["network", "create", "--driver", "bridge", "--subnet", str(subnet), "--gateway", str(gateway)]
        if ip_range:
            args += ["--ip-range", str(ip_range)]
        for k, v in labels.items():
            args += ["--label", f"{k}={v}"]
        self.run(*args, name)

    def all_subnets(self):
        ids = self.run("network", "ls", "-q").stdout.split()
        if not ids:
            return []
        out = self.run("network", "inspect", "-f", "{{range .IPAM.Config}}{{.Subnet}} {{end}}", *ids).stdout
        return [s for s in out.split() if "." in s]

    def container_networks(self, name):
        """{network: ip} or None when the container does not exist."""
        p = self.run("inspect", "-f", "{{json .NetworkSettings.Networks}}", name, check=False)
        if p.returncode != 0:
            return None
        nets = json.loads(p.stdout.strip() or "{}")
        return {k: v.get("IPAddress", "") for k, v in nets.items()}

    def connect(self, network, container, ip=None, aliases=()):
        args = ["network", "connect"]
        if ip:
            args += ["--ip", str(ip)]
        for a in aliases:
            args += ["--alias", a]
        self.run(*args, network, container)

    def state(self, name):
        """Container .State as a dict, or None when it does not exist."""
        p = self.run("inspect", "-f", "{{json .State}}", name, check=False)
        if p.returncode != 0:
            return None
        return json.loads(p.stdout.strip())

    def exec(self, container, *cmd, check=True, timeout=60):
        return self.run("exec", container, *cmd, check=check, timeout=timeout)

    def logs(self, container, tail=200, since=None):
        args = ["logs", "--timestamps", "--tail", str(tail)]
        if since:
            args += ["--since", since]
        p = self.run(*args, container, check=False)
        return p.stdout + p.stderr

    def rm(self, name):
        self.run("rm", "-f", name, check=False)

    def action(self, verb, container):
        self.run(verb, container, timeout=120)
