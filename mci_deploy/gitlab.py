"""Who is calling: the engine trusts nothing from the job except its CI_JOB_TOKEN.

GET /api/v4/job with the job token returns the running job, from which we take the
project path, ref, commit and user. Variables like CI_PROJECT_PATH can be changed by the
job script, the token cannot.
"""

import json
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass
from urllib.parse import urlparse

from .errors import MciError

USER_AGENT = "mci-deploy/0.1"   # the default Python agent is blocked by Cloudflare


@dataclass(frozen=True)
class JobInfo:
    job_id: int
    project_path: str
    ref: str
    sha: str
    user: str
    status: str

    @property
    def namespace(self):
        return self.project_path.rsplit("/", 1)[0]

    @property
    def repo_name(self):
        return self.project_path.rsplit("/", 1)[1]

    @property
    def short_sha(self):
        return self.sha[:8]


def project_path_from_web_url(web_url, gitlab_url):
    path = urlparse(web_url).path
    base = urlparse(gitlab_url).path.rstrip("/")
    if base and path.startswith(base):
        path = path[len(base):]
    if "/-/jobs/" not in path:
        raise MciError(f"unexpected job URL from GitLab: {web_url}")
    return path.split("/-/jobs/")[0].strip("/")


def job_from_response(data, gitlab_url):
    try:
        return JobInfo(
            job_id=int(data["id"]),
            project_path=project_path_from_web_url(data["web_url"], gitlab_url),
            ref=data["ref"],
            sha=data["pipeline"]["sha"],
            user=(data.get("user") or {}).get("username", "?"),
            status=data["status"],
        )
    except (KeyError, TypeError) as e:
        raise MciError(f"GitLab returned an unexpected job record ({e})")


def verify_job(gitlab_url, token, opener=urllib.request.urlopen, cafile=None):
    """cafile: trust only this CA for GitLab (its certificate is self-signed)."""
    if not token:
        raise MciError("no job token on stdin")
    req = urllib.request.Request(f"{gitlab_url}/api/v4/job",
                                 headers={"JOB-TOKEN": token, "User-Agent": USER_AGENT})
    kwargs = {"timeout": 30}
    if cafile:
        kwargs["context"] = ssl.create_default_context(cafile=cafile)
    try:
        with opener(req, **kwargs) as resp:
            data = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        raise MciError(f"GitLab rejected the job token (HTTP {e.code})")
    except urllib.error.URLError as e:
        raise MciError(f"cannot reach GitLab at {gitlab_url}: {e.reason}")
    job = job_from_response(data, gitlab_url)
    if job.status != "running":
        raise MciError(f"job {job.job_id} is {job.status}, not running")
    return job
