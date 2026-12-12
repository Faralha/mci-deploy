"""Every name the engine creates is derived here, so they stay consistent."""

import hashlib
import os
import re
from dataclasses import dataclass

from .errors import MciError

COLORS = ("blue", "green")


def slugify(value, max_len=40):
    s = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    if not s:
        raise MciError(f"cannot make a name out of '{value}'")
    if len(s) > max_len:
        digest = hashlib.sha1(s.encode()).hexdigest()[:6]
        s = s[: max_len - 7].rstrip("-") + "-" + digest
    return s


def project_for_namespace(projects, namespace):
    """GitLab namespace (group path) -> project slug.

    The namespace comes from the verified job, so a repo cannot claim another project.
    """
    namespace = namespace.strip("/")
    best = None
    for ns, slug in projects.namespaces.items():
        if namespace == ns or namespace.startswith(ns + "/"):
            if best is None or len(ns) > len(best[0]):
                best = (ns, slug)
    if best:
        return best[1]
    if not projects.allow_unlisted:
        raise MciError(f"group '{namespace}' is not registered in projects.yml; ask DevOps to add it")
    return slugify(namespace)


def other_color(color):
    return COLORS[1] if color == COLORS[0] else COLORS[0]


@dataclass(frozen=True)
class Names:
    env: str
    project: str
    repo: str
    state_dir: str

    @property
    def network(self):
        return f"{self.env}-{self.project}"

    @property
    def compose_project(self):
        return f"{self.env}-{self.project}-{self.repo}"

    @property
    def repo_dir(self):
        return os.path.join(self.state_dir, self.env, self.project, self.repo)

    @property
    def project_dir(self):
        return os.path.join(self.state_dir, self.env, self.project)

    def app_service(self, color):
        return f"app-{color}"

    def app_container(self, color):
        return f"{self.compose_project}-{color}"

    def extra_container(self, svc):
        return f"{self.compose_project}-{svc}"

    @property
    def app_alias(self):
        return self.repo

    def extra_alias(self, svc):
        return f"{self.repo}-{svc}"

    def volume(self, owner, path):
        return f"{self.compose_project}-{owner}-{slugify(path, 30)}"

    def job_container(self, job):
        return f"{self.compose_project}-job-{job}"


def gateway_container(env):
    return f"mci-{env}-gateway"


def edge_network(env):
    return f"mci-{env}-edge"


GATEWAY_ALIAS = "mci-gateway"
INTERNAL_PORT = 8080
