# mci-deploy

Deployment engine for a self-hosted Docker Compose platform driven by GitLab CI. Runs on the server, owned by the platform operators (DevOps). CI jobs reach it only through `sudo -n /usr/local/bin/mci-deploy`, and every privileged command proves who is calling with the job's `CI_JOB_TOKEN`.

> **Context.** mci-deploy was built for Lab MCI as the deploy platform behind its GitLab: project teams describe their app in an `mci.yml`, and a shared CI component builds, deploys (blue/green, behind an nginx gateway and a Cloudflare tunnel) and operates it. This is the public version: the lab's domain, registry, subnets, project list and operational runbook have been replaced with examples (`example.com`, `10.200.0.0/16`, `etc/mci/*.example.yml`, `examples/sample-app/`).

## Commands

| Command | Who | Does |
|---|---|---|
| `bundle --env E --out DIR` | CI job, unprivileged | Validates `mci.yml`, resolves `${CI_VARS}`, writes the inputs for `apply` |
| `validate --env E` | anyone | Checks `mci.yml` and prints the URLs it would get |
| `apply --env E --bundle DIR` | CI job via sudo | Deploys image `<gitlab registry>/<gitlab project path>:<sha8>` blue/green, pulled with the job's `CI_JOB_TOKEN` |
| `rollback --env E --to SHA` | CI job via sudo | Deploys a kept release again |
| `status`, `logs`, `start`, `stop`, `restart`, `run --job` | CI job via sudo | Lifecycle |
| `bootstrap --env E` | DevOps as root | Creates the edge network, gateway and tunnel of an environment |

## Serving the apex of the domain

`host` in `mci.yml` is normally one name under the domain (`portal` → `portal.example.com`, staging `stage-portal.example.com`). To serve the domain itself, write `host: "@"` (or the bare domain name):

| Environment | `host: "@"` becomes |
|---|---|
| prod | `example.com` |
| staging | `stage.example.com` (`apex_host`, default: `host_prefix` without the trailing `-`) |

The apex is a single shared name, so it is opt-in: a project may use it only when DevOps lists its slug under `apex_projects` in `/etc/mci/config.yml` (default: nobody). Route ownership still applies, so only one project can hold the apex host. If the apex already has a DNS record, the engine refuses to overwrite it unless `example.com` is listed in `dns_takeover`.

## What `apply` does

1. Verifies the job token with GitLab (`GET /api/v4/job`): project path, branch and commit come from GitLab, not from the job's variables.
2. Refuses branches not listed for the environment (`staging` → `staging`, `prod` → `main`) and groups not in `projects.yml`.
3. Validates `mci.yml` against `policy.yml`, checks route ownership and the project's memory quota.
4. Pulls the image built for that exact commit from the repo's GitLab registry, logging in with the job token in a throwaway docker config (nothing is stored). Keeps only the live and the previous image on the host.
5. Creates the project network (next free `/26` from the pool) and attaches the gateway at `.2`.
6. Creates DNS records for new hosts (`cloudflared tunnel route dns`, no wildcard).
7. Starts the new color next to the old one and waits for the health path through the gateway.
8. Unhealthy: removes the new container, the old one keeps serving, the job fails with the last log lines.
9. Healthy: renders the gateway config, `nginx -t`, reload; then removes the old color.
10. Records state, keeps the last 10 releases for rollback, writes the audit log.

## Locks and progress lines

- A deploy or rollback holds the repo lock and the environment lock (the gateway is shared). `start`, `stop`, `restart` and `run` hold only the repo lock, so they never wait for another project's deploy.
- A job that has to wait says what it waits for: the action, repo, user and job of the holder when it is the same project, otherwise only that another project is deploying.
- `start` and `restart` finish when the app passes its health check again, like a deploy; `stop` does not wait.
- Each step prints `::mci-stage::<key>` on its own line before the human `==>` line. DataDock follows these to show what a button is waiting for. Keys: `verify`, `waiting-lock`, `pulling`, `starting`, `health`, `switching`, `restarting`, `stopping`, `running-job`, `done`.

## Files on the server

```text
/usr/local/bin/mci-deploy            launcher (root 0755)
/usr/local/lib/mci-deploy/mci_deploy package (root 0755, not writable by others)
/etc/mci/{config,policy,projects}.yml
/etc/mci/cloudflared/                cert.pem, <tunnel>.json (root 0700)
/srv/mci/ipam.json                   subnet allocations
/srv/mci/<env>/gateway/              nginx config (mounted read-only into the gateway)
/srv/mci/<env>/edge/                 gateway + cloudflared compose
/srv/mci/<env>/routes.json, dns.json
/srv/mci/<env>/<project>/<repo>/     compose.yml, app-<color>.env, secrets-<color>/, state.json, releases/
/var/log/mci-deploy/audit.log
```

## Install and release

The server runs a released tag, installed by DevOps. The engine never updates itself: the deploy runner may only run `mci-deploy`, not change root's files.

`install.sh` never overwrites `/etc/mci/*.yml`; it only installs the examples (`etc/mci/*.example.yml`) when a file is missing. If the new version does not load with the server's config, it restores the previous one.

### Release a version

1. Merge to `main`. The pipeline runs the tests and shellcheck.
2. Bump `__version__` in `mci_deploy/__init__.py`, commit, and push.
3. Tag the same version and push the tag:

   ```bash
   git tag 0.3.0 && git push origin 0.3.0
   ```

4. Wait until the tag's pipeline passes. Some tests (file locks) run only on Linux, so a green run on Windows is not enough.

### Install on the server

The engine runs on the platform host (Debian 13 in the reference setup). Install from a workstation with the repo and SSH access to that host with passwordless sudo there. The commands below call that host `mci-apps`; set an SSH alias for it, or replace the name. The tag is copied over SSH, so the server needs no access to this repo.

Check that no deploy is running (the install replaces the package under a running job):

```bash
ssh mci-apps 'pgrep -af /usr/local/bin/mci-deploy || echo idle'
```

Copy the tag to a temporary directory on the server, install it, and clean up:

```bash
git archive --format=tar --prefix=mci-deploy-0.3.0/ 0.3.0 | ssh mci-apps 'set -e; D=$(mktemp -d /tmp/mci-install.XXXXXX); tar -xf - -C "$D"; cd "$D/mci-deploy-0.3.0"; sudo ./install.sh; mci-deploy --version; rm -rf "$D"'
```

The last line printed must be the new version, for example `mci-deploy 0.3.0`. The previous version stays in `/usr/local/lib/mci-deploy/mci_deploy.prev`.

When logged in on the server with a checkout of the repo, the same in two steps:

```bash
git fetch --tags && git checkout 0.3.0
sudo ./install.sh
```

### Verify and roll back

Run `mci:ops:staging:status` in a pipeline of a repo on the platform (or Status in DataDock). With 0.3.0 or later the job log shows `::mci-stage::verify` before the status.

To go back to the version installed before the last install, run `install.sh --rollback` from any copy of the repo (it only swaps `mci_deploy` and `mci_deploy.prev` on the server):

```bash
git archive --format=tar --prefix=mci-deploy/ HEAD | ssh mci-apps 'set -e; D=$(mktemp -d /tmp/mci-install.XXXXXX); tar -xf - -C "$D"; sudo "$D/mci-deploy/install.sh" --rollback; rm -rf "$D"'
```

## Repository layout

| Path | What |
|---|---|
| `mci_deploy/`, `bin/` | the engine |
| `tests/` | unit tests with a fake Docker, GitLab and Cloudflare |
| `etc/mci/*.example.yml` | example configuration (dummy domain, registry, subnets, projects); the real files live in `/etc/mci` on the server |
| `examples/sample-app/` | `mci.yml` and `.gitlab-ci.yml` of a generic app on the platform |

## Development

```bash
python -m pytest -q
```

Requires Python 3.11+ and PyYAML. The reference server (Debian 13) has Python 3.13.5 and PyYAML 6.0.2 from Debian; nothing else is installed. The CI test job uses the same versions.

## License

[MIT](LICENSE) © 2026 Muhammad Zufar Al Hafidz. Built for Lab MCI.
