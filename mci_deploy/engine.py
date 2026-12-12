"""Engine actions: apply, rollback, status, logs, start/stop/restart, run, bootstrap."""

import contextlib
import os
import shutil
import time

import yaml

from . import render
from .audit import Audit
from .bundle import read_bundle, substitute_runtime
from .dns import Dns
from .dockerctl import Docker
from .errors import MciError
from .fsutil import read_json, write_atomic, write_json
from .gateway import RouteRegistry, base_files, restore_base, write_base, write_rendered
from .gitlab import verify_job
from .ipam import EDGE_KEY, Ipam, bridge_ip, dynamic_range, gateway_ip
from . import locking
from .manifest import is_apex, load_manifest, resolve_host
from .naming import (GATEWAY_ALIAS, Names, edge_network, gateway_container, other_color,
                     project_for_namespace, slugify)

CLOUDFLARED_UID = 65532

# Progress lines for tools that follow a job's log (DataDock): "::mci-stage::<key>" on its own line,
# followed by the human line. Keys: verify, waiting-lock, pulling, starting, health, switching,
# restarting, stopping, running-job, done.
STAGE_PREFIX = "::mci-stage::"
LIFECYCLE_STAGE = {"restart": "restarting", "start": "starting", "stop": "stopping"}


def _rmtree(path):
    """rmtree that also removes the read-only secret files."""
    def onerror(func, p, _):
        os.chmod(p, 0o600)
        func(p)
    if os.path.exists(path):
        shutil.rmtree(path, onerror=onerror)


class Engine:
    def __init__(self, config, docker=None, dns=None, audit=None, verify=None, lock=None,
                 repo_lock=None, out=print, sleep=time.sleep, clock=time.monotonic):
        self.config = config
        self.docker = docker or Docker()
        self.dns = dns or Dns(config)
        self.audit = audit or Audit(config.log_dir)
        self.verify = verify or (lambda token: verify_job(config.gitlab_url, token, cafile=config.gitlab_ca))
        self.lock = lock or locking.env_lock
        self.repo_lock = repo_lock or locking.repo_lock
        self.out = out
        self.sleep = sleep
        self.clock = clock

    # ------------------------------------------------------------------ identity

    def stage(self, key, text=None):
        self.out(f"{STAGE_PREFIX}{key}")
        if text:
            self.out(f"==> {text}")

    def _target(self, env, token):
        env_cfg = self.config.env(env)
        self.stage("verify")
        job = self.verify(token)
        if job.ref not in env_cfg.refs:
            raise MciError(f"{env} only accepts jobs from {', '.join(env_cfg.refs)}; this job runs on '{job.ref}'")
        project = project_for_namespace(self.config.projects, job.namespace)
        names = Names(env=env, project=project, repo=slugify(job.repo_name), state_dir=self.config.state_dir)
        return job, env_cfg, names

    @contextlib.contextmanager
    def _locks(self, job, names, env, action, whole_env):
        """The repo lock, and for deploys also the environment lock (the gateway is shared).
        Always in this order, so a restart and a deploy never wait on each other in a circle."""
        holder = {"action": action, "project": names.project, "repo": names.repo,
                  "user": job.user, "job": job.job_id}

        def on_wait(where):
            def report(h):
                if h and h.get("project") == names.project:
                    what = (f"{h.get('action')} of {h.get('repo')} by {h.get('user')} "
                            f"(job {h.get('job')}, since {h.get('since')})")
                elif h:
                    what = "a deploy of another project"
                else:
                    what = "another action"
                self.stage("waiting-lock", f"waiting for {what} to finish in {where}")
            return report

        with self.repo_lock(names.repo_dir, names.repo, holder=holder, on_wait=on_wait(names.repo)):
            if whole_env:
                with self.lock(self.config.state_dir, env, holder=holder, on_wait=on_wait(env)):
                    yield
            else:
                yield

    def _state_path(self, names):
        return os.path.join(names.repo_dir, "state.json")

    def _state(self, names):
        return read_json(self._state_path(names), {})

    def image_repository(self, job):
        """The repo's own GitLab Container Registry path (GitLab lowercases it)."""
        return f"{self.config.registry}/{job.project_path.lower()}"

    def image_for(self, job, sha):
        return f"{self.image_repository(job)}:{sha}"

    # ------------------------------------------------------------------ apply / rollback

    def apply(self, env, bundle_path, token):
        job, env_cfg, names = self._target(env, token)
        b = read_bundle(bundle_path)
        if b.env != env:
            raise MciError(f"bundle was made for {b.env}, not {env}")
        manifest = load_manifest(b.manifest_text, self.config.policy)
        image = self.image_for(job, job.short_sha)
        with self._locks(job, names, env, "apply", whole_env=True):
            self._deploy(job, env_cfg, names, manifest, b.manifest_text, image, job.short_sha,
                         b.app_env, b.service_envs, b.secrets, action="apply", token=token)

    def rollback(self, env, sha, token):
        job, env_cfg, names = self._target(env, token)
        sha = sha.strip()[:8]
        release = os.path.join(names.repo_dir, "releases", sha, "mci.yml")
        if not os.path.exists(release):
            kept = ", ".join(self.releases(names)) or "none"
            raise MciError(f"no release {sha} for {names.repo} in {env} (kept: {kept})")
        with open(release, encoding="utf-8") as f:
            text = f.read()
        manifest = load_manifest(text, self.config.policy)
        state = self._state(names)
        color = state.get("active_color")
        if not color:
            raise MciError("nothing is deployed yet, so there is nothing to roll back")
        with open(os.path.join(names.repo_dir, f"app-{color}.env"), encoding="utf-8") as f:
            app_env = f.read()
        service_envs = {}
        sdir = os.path.join(names.repo_dir, "services")
        for svc in manifest.services:
            p = os.path.join(sdir, f"{svc}.env")
            service_envs[svc] = open(p, encoding="utf-8").read() if os.path.exists(p) else ""
        secrets = {}
        secdir = os.path.join(names.repo_dir, f"secrets-{color}")
        for name in manifest.secret_files:
            p = os.path.join(secdir, name)
            if not os.path.exists(p):
                raise MciError(f"secret file {name} needed by release {sha} is not on the server")
            with open(p, "rb") as f:
                secrets[name] = f.read()
        with self._locks(job, names, env, "rollback", whole_env=True):
            self._deploy(job, env_cfg, names, manifest, text, self.image_for(job, sha), sha,
                         app_env, service_envs, secrets, action="rollback", token=token)

    def _deploy(self, job, env_cfg, names, manifest, manifest_text, image, sha, app_env,
                service_envs, secrets, action, token):
        cfg = self.config
        env = env_cfg.name
        rdir = names.repo_dir
        state = self._state(names)
        started = self.clock()

        if env == "prod" and not manifest.health:
            raise MciError("prod needs a health path in mci.yml (for example health: /healthz)")
        if any(is_apex(r.host, cfg.domain) for r in manifest.routes) and names.project not in cfg.apex_projects:
            raise MciError(f"project '{names.project}' may not serve the apex {cfg.domain}; "
                           f"DevOps must list it under apex_projects in /etc/mci/config.yml")
        routes = [(resolve_host(r.host, env_cfg, cfg.domain), r) for r in manifest.routes]
        self._check_quota(names, manifest)

        # The job's own token can read its project's registry while the job runs; nothing
        # long-lived is stored on the server.
        self.stage("pulling", f"pulling {image}")
        self.docker.pull(image, auth=(cfg.registry, "gitlab-ci-token", token))
        port = manifest.port
        if port is None:
            exposed = self.docker.image_ports(image)
            if len(exposed) != 1:
                raise MciError(f"set port in mci.yml: the image exposes {exposed or 'no ports'}")
            port = exposed[0]

        # Route conflicts are checked before any container changes.
        registry = RouteRegistry(cfg, env)
        snapshot = registry.snapshot()
        registry.set_repo(names.project, names.repo, routes, "pending:0", manifest.internal_allow)
        registry.restore(snapshot)

        subnet = self._ensure_network(env, names)
        self._attach_gateway(env, names.network, subnet)
        for host in sorted({h for h, _ in routes}):
            if self.dns.ensure(env_cfg, host):
                self.out(f"==> DNS record created for {host}")

        old = state.get("active_color")
        new = other_color(old) if old else "blue"
        os.makedirs(rdir, exist_ok=True)
        os.chmod(rdir, 0o700)
        public_url = f"https://{routes[0][0]}" if routes else ""
        runtime = {"MCI_GATEWAY_IP": gateway_ip(subnet), "MCI_PUBLIC_URL": public_url, "MCI_ENV": env,
                   "MCI_PROJECT": names.project, "MCI_REPO": names.repo, "MCI_SHA": sha}
        env_file = os.path.join(rdir, f"app-{new}.env")
        write_atomic(env_file, substitute_runtime(app_env, runtime), 0o600)
        secret_mounts = self._write_secrets(rdir, new, manifest, secrets)

        new_def = render.app_service(cfg, names, manifest, color=new, image=image, sha=sha,
                                     public_url=public_url, gateway_ip=gateway_ip(subnet),
                                     env_file=env_file, secrets=secret_mounts)
        extras = {}
        for svc in manifest.services.values():
            efile = os.path.join(rdir, "services", f"{svc.name}.env")
            write_atomic(efile, substitute_runtime(service_envs.get(svc.name, ""), runtime), 0o600)
            extras[svc.name] = render.extra_service(cfg, names, svc, efile)

        compose_file = os.path.join(rdir, "compose.yml")
        services = dict(extras)
        if old and state.get("app_service"):
            services[names.app_service(old)] = state["app_service"]
        services[names.app_service(new)] = new_def
        self._write_compose(compose_file, names, services)

        if extras:
            self.out(f"==> starting extra services: {', '.join(extras)}")
            self.docker.compose(names.compose_project, compose_file, "up", "-d", *extras, cwd=rdir)
        new_container = names.app_container(new)
        self.stage("starting", f"starting {new_container}")
        self.docker.compose(names.compose_project, compose_file, "up", "-d", "--no-deps",
                            names.app_service(new), cwd=rdir)

        self.stage("health", f"waiting for {new_container} to become healthy")
        ok, reason = self._wait_healthy(env, new_container, port, manifest.health)
        if not ok:
            logs = self.docker.logs(new_container, tail=80)
            self.docker.compose(names.compose_project, compose_file, "rm", "-s", "-f",
                                names.app_service(new), cwd=rdir, check=False)
            services.pop(names.app_service(new))
            self._write_compose(compose_file, names, services)
            self.audit.record(action=action, result="unhealthy", env=env, project=names.project,
                              repo=names.repo, sha=sha, user=job.user, job=job.job_id, reason=reason)
            raise MciError(f"the new version did not become healthy: {reason}. "
                           f"The previous version keeps running.\n--- last log lines ---\n{logs}")

        self.stage("switching", "switching traffic to the new version")
        upstream = f"{new_container}:{port}"
        registry.set_repo(names.project, names.repo, routes, upstream, manifest.internal_allow)
        try:
            self._apply_gateway(env, registry)
        except MciError:
            self.docker.compose(names.compose_project, compose_file, "rm", "-s", "-f",
                                names.app_service(new), cwd=rdir, check=False)
            services.pop(names.app_service(new))
            self._write_compose(compose_file, names, services)
            raise
        registry.save()

        final = dict(extras)
        final[names.app_service(new)] = new_def
        self._write_compose(compose_file, names, final)
        self.docker.compose(names.compose_project, compose_file, "up", "-d", "--remove-orphans",
                            cwd=rdir)
        if old:
            self._remove_color_files(rdir, old)

        memory = (manifest.memory or cfg.default_memory) + sum(s.memory for s in manifest.services.values())
        write_json(self._state_path(names), {
            "active_color": new, "sha": sha, "image": image, "port": port,
            "health": manifest.health, "app_service": new_def, "memory": memory,
            "hosts": sorted({h for h, _ in routes}), "extras": sorted(extras),
            "deployed_by": job.user, "deployed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }, 0o600)
        self._save_release(rdir, sha, manifest_text, image)
        self._prune_images(image, keep={sha, state.get("sha")})
        self.audit.record(action=action, result="ok", env=env, project=names.project, repo=names.repo,
                          sha=sha, previous=state.get("sha"), user=job.user, job=job.job_id,
                          seconds=round(self.clock() - started, 1))
        self.stage("done", f"{names.repo} {sha} is live in {env}")
        for h, r in routes:
            self.out(f"    https://{h}{'' if r.path == '/' else r.path}")

    # ------------------------------------------------------------------ helpers

    def _check_quota(self, names, manifest):
        quota = self.config.projects.quota_memory.get(names.project, self.config.projects.default_quota_memory)
        mine = (manifest.memory or self.config.default_memory) + sum(s.memory for s in manifest.services.values())
        others = 0
        if os.path.isdir(names.project_dir):
            for repo in os.listdir(names.project_dir):
                if repo != names.repo:
                    others += read_json(os.path.join(names.project_dir, repo, "state.json"), {}).get("memory", 0)
        if mine + others > quota:
            raise MciError(f"project {names.project} would use {(mine + others) // 1024**2}m of memory in "
                           f"{names.env}, above its quota of {quota // 1024**2}m; ask DevOps to raise it")

    def _ensure_network(self, env, names):
        ipam = Ipam(self.config)
        subnet = ipam.get(env, names.project)
        if subnet is None:
            subnet = ipam.allocate(env, names.project, self.docker.all_subnets())
        if not self.docker.network_exists(names.network):
            self.out(f"==> creating network {names.network} ({subnet})")
            self.docker.network_create(names.network, subnet, bridge_ip(subnet),
                                       {"mci.env": env, "mci.project": names.project},
                                       ip_range=dynamic_range(subnet))
        return subnet

    def _attach_gateway(self, env, network, subnet):
        gw = gateway_container(env)
        nets = self.docker.container_networks(gw)
        if nets is None:
            raise MciError(f"gateway {gw} is not running; DevOps must run: mci-deploy bootstrap --env {env}")
        if network not in nets:
            self.docker.connect(network, gw, ip=gateway_ip(subnet), aliases=[GATEWAY_ALIAS])

    def _apply_gateway(self, env, registry):
        allocations = Ipam(self.config).allocations(env)
        subnets = {k: v for k, v in allocations.items() if k != EDGE_KEY}
        conf_dir = os.path.join(self.config.state_dir, env, "gateway")
        edge = allocations.get(EDGE_KEY)
        base_previous = write_base(conf_dir, edge) if edge else {}
        previous = write_rendered(conf_dir, registry.render(subnets))
        gw = gateway_container(env)
        test = self.docker.exec(gw, "nginx", "-t", "-c", "/etc/nginx/mci/nginx.conf", check=False)
        if test.returncode != 0:
            write_rendered(conf_dir, previous)
            restore_base(conf_dir, base_previous)
            raise MciError(f"gateway config test failed, nothing changed:\n{test.stderr.strip()}")
        self.docker.exec(gw, "nginx", "-s", "reload", "-c", "/etc/nginx/mci/nginx.conf")

    def _wait_healthy(self, env, container, port, health):
        deadline = self.clock() + self.config.health_timeout
        running_since = None
        gw = gateway_container(env)
        while self.clock() < deadline:
            st = self.docker.state(container)
            if st is None:
                return False, "the container disappeared"
            if st.get("Status") in ("exited", "dead") or st.get("Restarting"):
                return False, f"the container stopped (exit code {st.get('ExitCode')})"
            if health:
                url = f"http://{container}:{port}{health}"
                p = self.docker.exec(gw, "wget", "-q", "-T", "5", "-O", "/dev/null", url, check=False, timeout=15)
                if p.returncode == 0:
                    return True, ""
            elif st.get("Running"):
                running_since = running_since or self.clock()
                if self.clock() - running_since >= 10:
                    return True, ""
            self.sleep(3)
        what = f"GET {health} on port {port}" if health else "the container"
        return False, f"no healthy answer from {what} within {self.config.health_timeout}s"

    def _write_secrets(self, rdir, color, manifest, secrets):
        sdir = os.path.join(rdir, f"secrets-{color}")
        _rmtree(sdir)
        os.makedirs(sdir)
        os.chmod(sdir, 0o700)
        mounts = {}
        for name, cpath in manifest.secret_files.items():
            if name not in secrets:
                raise MciError(f"secret file {name} is missing from the bundle")
            host = os.path.join(sdir, name)
            fd = os.open(host, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o444)
            with os.fdopen(fd, "wb") as f:
                f.write(secrets[name])
            # Readable by any uid inside the container; the 0700 directory keeps host users out.
            os.chmod(host, 0o444)
            mounts[cpath] = host
        return mounts

    def _remove_color_files(self, rdir, color):
        p = os.path.join(rdir, f"app-{color}.env")
        if os.path.exists(p):
            os.unlink(p)
        _rmtree(os.path.join(rdir, f"secrets-{color}"))

    def _write_compose(self, path, names, services):
        write_atomic(path, render.dump(render.compose_document(names, services)), 0o600)

    def _save_release(self, rdir, sha, manifest_text, image):
        reldir = os.path.join(rdir, "releases")
        d = os.path.join(reldir, sha)
        os.makedirs(d, exist_ok=True)
        write_atomic(os.path.join(d, "mci.yml"), manifest_text)
        write_json(os.path.join(d, "release.json"), {"image": image, "at": time.time()})
        releases = sorted(os.listdir(reldir),
                          key=lambda s: read_json(os.path.join(reldir, s, "release.json"), {}).get("at", 0))
        for old in releases[: -self.config.releases_kept]:
            shutil.rmtree(os.path.join(reldir, old), ignore_errors=True)

    def _prune_images(self, image, keep):
        """Keep the live and the previous image on the host; rollback pulls older ones again."""
        repository = image.rsplit(":", 1)[0]
        for tag in self.docker.image_tags(repository):
            if tag not in keep:
                self.docker.rmi(f"{repository}:{tag}")

    def releases(self, names):
        reldir = os.path.join(names.repo_dir, "releases")
        if not os.path.isdir(reldir):
            return []
        return sorted(os.listdir(reldir),
                      key=lambda s: read_json(os.path.join(reldir, s, "release.json"), {}).get("at", 0),
                      reverse=True)

    # ------------------------------------------------------------------ ops

    def _container_for(self, names, state, service):
        if service in (None, "", "app"):
            color = state.get("active_color")
            if not color:
                raise MciError("nothing is deployed yet")
            return names.app_container(color)
        if service not in state.get("extras", []):
            raise MciError(f"unknown service '{service}' (known: app, {', '.join(state.get('extras', []))})")
        return names.extra_container(service)

    def status(self, env, token):
        job, env_cfg, names = self._target(env, token)
        state = self._state(names)
        if not state:
            self.out(f"{names.repo} is not deployed in {env}")
            return
        self.out(f"{names.project}/{names.repo} in {env}: version {state['sha']} "
                 f"(deployed {state['deployed_at']} by {state['deployed_by']})")
        for svc in ["app"] + state.get("extras", []):
            c = self._container_for(names, state, svc)
            st = self.docker.state(c) or {}
            health = (st.get("Health") or {}).get("Status", "-")
            self.out(f"  {svc:<12} {c:<50} {st.get('Status', 'missing'):<10} health={health} "
                     f"since={st.get('StartedAt', '-')[:19]}")
        for h in state.get("hosts", []):
            self.out(f"  https://{h}")
        self.out(f"  releases kept for rollback: {', '.join(self.releases(names))}")

    def logs(self, env, token, service, tail, since):
        job, env_cfg, names = self._target(env, token)
        c = self._container_for(names, self._state(names), service)
        self.out(self.docker.logs(c, tail=tail, since=since))

    def lifecycle(self, env, token, verb, service):
        job, env_cfg, names = self._target(env, token)
        with self._locks(job, names, env, verb, whole_env=False):
            state = self._state(names)
            c = self._container_for(names, state, service)
            self.stage(LIFECYCLE_STAGE[verb], f"{verb} {c}")
            self.docker.action(verb, c)
            ok, reason = True, ""
            if verb != "stop":
                # Done means the app answers again, not only that docker started the process.
                app = service in (None, "", "app")
                self.stage("health", f"waiting for {c} to become healthy")
                ok, reason = self._wait_healthy(env, c, state.get("port"), state.get("health") if app else None)
            self.audit.record(action=verb, env=env, project=names.project, repo=names.repo,
                              service=service or "app", user=job.user, job=job.job_id,
                              result="ok" if ok else "unhealthy")
            if not ok:
                raise MciError(f"{c} did not become healthy after {verb}: {reason}\n"
                               f"--- last log lines ---\n{self.docker.logs(c, tail=80)}")
            self.stage("done", f"{verb} {c}: done")

    def run_job(self, env, token, job_name):
        job, env_cfg, names = self._target(env, token)
        with self._locks(job, names, env, f"job {job_name}", whole_env=False):
            self._run_job(job, env, names, job_name)

    def _run_job(self, job, env, names, job_name):
        state = self._state(names)
        if not state:
            raise MciError("nothing is deployed yet")
        release = os.path.join(names.repo_dir, "releases", state["sha"], "mci.yml")
        with open(release, encoding="utf-8") as f:
            manifest = load_manifest(f.read(), self.config.policy)
        if job_name not in manifest.jobs:
            raise MciError(f"no job '{job_name}' in mci.yml (known: {', '.join(manifest.jobs) or 'none'})")
        color = state["active_color"]
        args = ["run", "--rm", "--name", f"{names.job_container(job_name)}-{job.job_id}",
                "--network", names.network, "--env-file", os.path.join(names.repo_dir, f"app-{color}.env"),
                "--add-host", "host.docker.internal:host-gateway",
                "--memory", render.format_memory(manifest.memory or self.config.default_memory),
                "--label", f"mci.project={names.project}", "--label", f"mci.repo={names.repo}",
                "--security-opt", "no-new-privileges:true"]
        for server in manifest.dns:
            args += ["--dns", server]
        for cpath, name in ((p, n) for n, p in manifest.secret_files.items()):
            args += ["-v", f"{os.path.join(names.repo_dir, f'secrets-{color}', name)}:{cpath}:ro"]
        args += ["--entrypoint", "sh", state["image"], "-c", manifest.jobs[job_name]]
        self.stage("running-job", f"running job '{job_name}' in {env} with {state['image']}")
        proc = self.docker.run(*args, check=False, timeout=1800)
        self.out(proc.stdout + proc.stderr)
        self.audit.record(action="run", job_name=job_name, env=env, project=names.project, repo=names.repo,
                          user=job.user, job=job.job_id, exit_code=proc.returncode)
        if proc.returncode != 0:
            raise MciError(f"job '{job_name}' exited with code {proc.returncode}")
        self.stage("done", f"job '{job_name}' finished")

    # ------------------------------------------------------------------ bootstrap (DevOps only)

    def bootstrap(self, env):
        cfg = self.config
        env_cfg = cfg.env(env)
        if os.environ.get("SUDO_USER") == cfg.deployer_user:
            raise MciError("bootstrap is for DevOps, not for CI jobs")
        creds_src = os.path.join(cfg.cloudflared_dir, f"{env_cfg.tunnel}.json")
        if not os.path.exists(creds_src):
            raise MciError(f"{creds_src} not found; create the tunnel first: "
                           f"cloudflared tunnel create {env_cfg.tunnel}")
        with open(creds_src, encoding="utf-8") as f:
            tunnel_id = yaml.safe_load(f)["TunnelID"]

        with self.lock(cfg.state_dir, env):
            ipam = Ipam(cfg)
            edge = ipam.allocate(env, EDGE_KEY, self.docker.all_subnets())
            if not self.docker.network_exists(edge_network(env)):
                self.docker.network_create(edge_network(env), edge, bridge_ip(edge), {"mci.env": env},
                                           ip_range=dynamic_range(edge))

            gw_dir = os.path.join(cfg.state_dir, env, "gateway")
            for rel, text in base_files(edge).items():
                write_atomic(os.path.join(gw_dir, rel), text)
            for sub in ("public", "internal"):
                os.makedirs(os.path.join(gw_dir, sub), exist_ok=True)

            edge_dir = os.path.join(cfg.state_dir, env, "edge")
            os.makedirs(edge_dir, exist_ok=True)
            write_atomic(os.path.join(edge_dir, "cloudflared.yml"), yaml.safe_dump({
                "tunnel": tunnel_id,
                "credentials-file": "/etc/cloudflared/creds.json",
                "no-autoupdate": True,
                "ingress": [{"service": f"http://{gateway_container(env)}:80"}],
            }, sort_keys=False))
            creds_dst = os.path.join(edge_dir, "creds.json")
            shutil.copyfile(creds_src, creds_dst)
            if hasattr(os, "chown"):
                os.chown(creds_dst, CLOUDFLARED_UID, CLOUDFLARED_UID)
            os.chmod(creds_dst, 0o400)

            compose_file = os.path.join(edge_dir, "compose.yml")
            write_atomic(compose_file, render.dump(self._edge_compose(env, edge)))
            self.docker.compose(f"mci-{env}-edge", compose_file, "up", "-d", "--remove-orphans", cwd=edge_dir)

            for project, subnet in ipam.allocations(env).items():
                if project != EDGE_KEY and self.docker.network_exists(f"{env}-{project}"):
                    self._attach_gateway(env, f"{env}-{project}", subnet)
            self._apply_gateway(env, RouteRegistry(cfg, env))
        self.audit.record(action="bootstrap", env=env, user=os.environ.get("SUDO_USER", "root"), result="ok")
        self.out(f"==> {env}: gateway {gateway_container(env)} and tunnel {env_cfg.tunnel} are up")

    def _edge_compose(self, env, edge):
        cfg = self.config
        logging = {"driver": "json-file", "options": {"max-size": cfg.log_max_size, "max-file": cfg.log_max_file}}
        gw_dir = os.path.join(cfg.state_dir, env, "gateway")
        return {
            "name": f"mci-{env}-edge",
            "services": {
                "gateway": {
                    "image": cfg.gateway_image,
                    "container_name": gateway_container(env),
                    "command": ["nginx", "-c", "/etc/nginx/mci/nginx.conf", "-g", "daemon off;"],
                    "volumes": [f"{gw_dir}:/etc/nginx/mci:ro"],
                    "networks": {"edge": {"ipv4_address": str(gateway_ip(edge))}},
                    "restart": "unless-stopped",
                    "mem_limit": "256m",
                    "logging": logging,
                    "labels": {"mci.env": env, "mci.role": "gateway"},
                },
                "cloudflared": {
                    "image": cfg.cloudflared_image,
                    "command": ["tunnel", "--no-autoupdate", "--config", "/etc/cloudflared/config.yml", "run"],
                    "user": f"{CLOUDFLARED_UID}:{CLOUDFLARED_UID}",
                    "volumes": ["./cloudflared.yml:/etc/cloudflared/config.yml:ro",
                                "./creds.json:/etc/cloudflared/creds.json:ro"],
                    "networks": ["edge"],
                    "deploy": {"replicas": 2},
                    "restart": "unless-stopped",
                    "mem_limit": "256m",
                    "logging": logging,
                    "labels": {"mci.env": env, "mci.role": "tunnel"},
                },
            },
            "networks": {"edge": {"external": True, "name": edge_network(env)}},
        }
