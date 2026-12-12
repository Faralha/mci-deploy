import json
import os

import pytest
import yaml

from mci_deploy.bundle import build_bundle
from mci_deploy.errors import MciError
from mci_deploy.gitlab import job_from_response, project_path_from_web_url

from .conftest import make_job

BE_MANIFEST = """
port: 8000
health: /readyz
routes:
  - host: portal-acme-api
    path: /.well-known/jwks.json
    match: exact
env:
  DATABASE_URL: postgresql+psycopg://${APP_DB_USER}:${APP_DB_PASSWORD}@host.docker.internal:5432/${APP_DB_NAME}
  FORWARDED_ALLOW_IPS: ${MCI_GATEWAY_IP}
secret_files:
  JWT_PRIVATE_KEY: /run/secrets/jwt-private.pem
jobs:
  seed: python -m scripts.seed_superadmin
"""

IMAGE = "registry.example.com:5050/acme-research/be_sample_app"

CI_ENV = {"APP_DB_USER": "u", "APP_DB_PASSWORD": "p", "APP_DB_NAME": "sampledb",
          "APP_ENV_FILE": "ENV=production\nJWT_ISSUER=https://portal-acme.example.com\n",
          "JWT_PRIVATE_KEY": "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----\n"}


def bundle(tmp_path, config, env="prod", manifest=BE_MANIFEST, environ=CI_ENV, name="bundle"):
    src = tmp_path / f"{name}-mci.yml"
    src.write_text(manifest, encoding="utf-8")
    out = tmp_path / name
    build_bundle(str(out), env, str(src), environ, config.policy)
    return str(out)


def test_bundle_resolves_variables(tmp_path, config):
    out = bundle(tmp_path, config)
    app_env = open(os.path.join(out, "app.env")).read()
    assert "DATABASE_URL=postgresql+psycopg://u:p@host.docker.internal:5432/sampledb" in app_env
    assert "ENV=production" in app_env
    assert "FORWARDED_ALLOW_IPS=${MCI_GATEWAY_IP}" in app_env      # filled in by the engine
    assert open(os.path.join(out, "secrets", "JWT_PRIVATE_KEY")).read().startswith("-----BEGIN")


def test_bundle_lists_missing_variables(tmp_path, config):
    with pytest.raises(MciError, match="APP_DB_PASSWORD, JWT_PRIVATE_KEY"):
        bundle(tmp_path, config, environ={"APP_DB_USER": "u", "APP_DB_NAME": "x"})


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="needs POSIX symlinks")
def test_read_bundle_refuses_symlinks(tmp_path, config):
    from mci_deploy.bundle import read_bundle
    out = bundle(tmp_path, config)
    os.unlink(os.path.join(out, "secrets", "JWT_PRIVATE_KEY"))
    os.symlink("/etc/hostname", os.path.join(out, "secrets", "JWT_PRIVATE_KEY"))
    with pytest.raises(MciError, match="not a regular file"):
        read_bundle(out)


def test_first_deploy(tmp_path, config, fake_docker, engine_factory):
    out = []
    eng = engine_factory(out=out)
    fake_docker.healthy.add("prod-acme-be-sample-app-blue")
    eng.apply("prod", bundle(tmp_path, config), "token")

    assert fake_docker.pulled == [IMAGE + ":ab9474d1"]
    # pulled with the job's own token, nothing stored
    assert fake_docker.pull_auth == [("registry.example.com:5050", "gitlab-ci-token", "token")]
    assert fake_docker.networks["prod-acme"] == "10.200.0.0/26"
    assert fake_docker.ip_ranges["prod-acme"] == "10.200.0.32/27"   # .2 stays free for the gateway
    assert fake_docker.containers["mci-prod-gateway"]["networks"]["prod-acme"] == "10.200.0.2"
    assert "prod-acme-be-sample-app-blue" in fake_docker.containers

    rdir = os.path.join(config.state_dir, "prod", "acme", "be-sample-app")
    state = json.load(open(os.path.join(rdir, "state.json")))
    assert state["active_color"] == "blue" and state["sha"] == "ab9474d1"
    compose = yaml.safe_load(open(os.path.join(rdir, "compose.yml")).read().split("\n", 1)[1])
    app = compose["services"]["app-blue"]
    assert app["environment"]["MCI_GATEWAY_IP"] == "10.200.0.2"
    assert app["networks"]["project"]["aliases"] == ["be-sample-app"]
    assert any(v.endswith(":/run/secrets/jwt-private.pem:ro") for v in app["volumes"])
    assert "no-new-privileges:true" in app["security_opt"]
    assert "FORWARDED_ALLOW_IPS=10.200.0.2\n" in open(os.path.join(rdir, "app-blue.env")).read()

    conf = open(os.path.join(config.state_dir, "prod", "gateway", "public",
                             "portal-acme-api.example.com.conf")).read()
    assert "location = /.well-known/jwks.json" in conf
    assert "prod-acme-be-sample-app-blue:8000" in conf
    assert ("exec", "mci-prod-gateway", "nginx", "-s", "reload", "-c", "/etc/nginx/mci/nginx.conf") in fake_docker.calls
    assert eng.dns.hosts == ["portal-acme-api.example.com"]
    assert os.path.exists(os.path.join(rdir, "releases", "ab9474d1", "mci.yml"))


def test_second_deploy_switches_color_and_removes_old(tmp_path, config, fake_docker, engine_factory):
    fake_docker.healthy |= {"prod-acme-be-sample-app-blue", "prod-acme-be-sample-app-green"}
    engine_factory().apply("prod", bundle(tmp_path, config, name="b1"), "t")
    engine_factory(job=make_job(sha="cafe0000beef")).apply("prod", bundle(tmp_path, config, name="b2"), "t")
    assert "prod-acme-be-sample-app-blue" not in fake_docker.containers
    assert "prod-acme-be-sample-app-green" in fake_docker.containers
    rdir = os.path.join(config.state_dir, "prod", "acme", "be-sample-app")
    assert not os.path.exists(os.path.join(rdir, "app-blue.env"))
    conf = open(os.path.join(config.state_dir, "prod", "gateway", "public",
                             "portal-acme-api.example.com.conf")).read()
    assert "-green:8000" in conf and "-blue:8000" not in conf


def test_unhealthy_new_version_keeps_old(tmp_path, config, fake_docker, engine_factory):
    fake_docker.healthy.add("prod-acme-be-sample-app-blue")
    engine_factory().apply("prod", bundle(tmp_path, config, name="b1"), "t")
    fake_docker.crash.add("prod-acme-be-sample-app-green")
    with pytest.raises(MciError, match="did not become healthy.*stopped"):
        engine_factory(job=make_job(sha="cafe0000beef")).apply("prod", bundle(tmp_path, config, name="b2"), "t")
    assert "prod-acme-be-sample-app-blue" in fake_docker.containers
    assert "prod-acme-be-sample-app-green" not in fake_docker.containers
    rdir = os.path.join(config.state_dir, "prod", "acme", "be-sample-app")
    assert json.load(open(os.path.join(rdir, "state.json")))["sha"] == "ab9474d1"
    audit = open(os.path.join(config.log_dir, "audit.log")).read()
    assert '"result": "unhealthy"' in audit


def test_nginx_failure_rolls_back(tmp_path, config, fake_docker, engine_factory):
    fake_docker.healthy.add("prod-acme-be-sample-app-blue")
    fake_docker.nginx_ok = False
    with pytest.raises(MciError, match="gateway config test failed"):
        engine_factory().apply("prod", bundle(tmp_path, config), "t")
    assert "prod-acme-be-sample-app-blue" not in fake_docker.containers
    assert not os.listdir(os.path.join(config.state_dir, "prod", "gateway", "public"))


def test_wrong_branch_refused(tmp_path, config, engine_factory):
    with pytest.raises(MciError, match="only accepts jobs from main"):
        engine_factory(job=make_job(ref="feature-x")).apply("prod", bundle(tmp_path, config), "t")


def test_unregistered_group_refused(tmp_path, config, engine_factory):
    with pytest.raises(MciError, match="not registered"):
        engine_factory(job=make_job(path="random-group/app")).apply("prod", bundle(tmp_path, config), "t")


def test_prod_requires_health(tmp_path, config, engine_factory):
    with pytest.raises(MciError, match="needs a health path"):
        engine_factory().apply("prod", bundle(tmp_path, config, manifest="port: 3000"), "t")


def test_staging_without_health_waits_for_running(tmp_path, config, fake_docker, engine_factory):
    clock = iter(range(0, 1000, 4))
    eng = engine_factory(job=make_job(ref="staging"))
    eng.clock = lambda: next(clock)
    eng.apply("staging", bundle(tmp_path, config, env="staging", manifest="port: 3000"), "t")
    assert "staging-acme-be-sample-app-blue" in fake_docker.containers


def test_quota(tmp_path, config, engine_factory):
    big = BE_MANIFEST + "resources: {memory: 4g}\nservices:\n  neo4j: {image: 'neo4j:5.26', memory: 1g}\n"
    with pytest.raises(MciError, match="above its quota"):
        engine_factory().apply("prod", bundle(tmp_path, config, manifest=big), "t")


def test_extra_service_started(tmp_path, config, fake_docker, engine_factory):
    fake_docker.healthy.add("prod-acme-be-sample-app-blue")
    m = BE_MANIFEST + "services:\n  neo4j:\n    image: 'neo4j:5.26'\n    memory: 1g\n    volumes: [/data]\n"
    engine_factory().apply("prod", bundle(tmp_path, config, manifest=m), "t")
    assert "prod-acme-be-sample-app-neo4j" in fake_docker.containers
    rdir = os.path.join(config.state_dir, "prod", "acme", "be-sample-app")
    compose = yaml.safe_load(open(os.path.join(rdir, "compose.yml")).read().split("\n", 1)[1])
    assert compose["volumes"] == {"prod-acme-be-sample-app-neo4j-data":
                                  {"name": "prod-acme-be-sample-app-neo4j-data"}}


def test_rollback(tmp_path, config, fake_docker, engine_factory):
    fake_docker.healthy |= {"prod-acme-be-sample-app-blue", "prod-acme-be-sample-app-green"}
    engine_factory().apply("prod", bundle(tmp_path, config, name="b1"), "t")
    engine_factory(job=make_job(sha="cafe0000beef")).apply("prod", bundle(tmp_path, config, name="b2"), "t")
    # only the live and the previous image stay on the host
    assert sorted(fake_docker.local_images[IMAGE]) == ["ab9474d1", "cafe0000"]
    engine_factory(job=make_job(sha="0000")).rollback("prod", "ab9474d1", "t")
    assert fake_docker.pulled[-1].endswith(":ab9474d1")
    assert "prod-acme-be-sample-app-blue" in fake_docker.containers
    with pytest.raises(MciError, match="no release deadbeef"):
        engine_factory().rollback("prod", "deadbeef", "t")


def test_ops(tmp_path, config, fake_docker, engine_factory):
    fake_docker.healthy.add("prod-acme-be-sample-app-blue")
    out = []
    eng = engine_factory(out=out)
    eng.apply("prod", bundle(tmp_path, config), "t")
    eng.status("prod", "t")
    assert any("version ab9474d1" in line for line in out)
    eng.lifecycle("prod", "t", "restart", "app")
    assert ("restart", "prod-acme-be-sample-app-blue") in fake_docker.calls
    with pytest.raises(MciError, match="unknown service 'redis'"):
        eng.lifecycle("prod", "t", "stop", "redis")
    eng.run_job("prod", "t", "seed")
    run = [c for c in fake_docker.calls if c[0] == "run"][-1]
    assert run[-5:] == ("--entrypoint", "sh", IMAGE + ":ab9474d1",
                        "-c", "python -m scripts.seed_superadmin")
    with pytest.raises(MciError, match="no job 'drop-db'"):
        eng.run_job("prod", "t", "drop-db")


def test_dns_for_app_and_jobs(tmp_path, config, fake_docker, engine_factory):
    fake_docker.healthy.add("prod-acme-be-sample-app-blue")
    eng = engine_factory(out=[])
    eng.apply("prod", bundle(tmp_path, config, manifest=BE_MANIFEST + "dns: [1.1.1.1, 1.0.0.1]\n"), "t")
    rdir = os.path.join(config.state_dir, "prod", "acme", "be-sample-app")
    compose = yaml.safe_load(open(os.path.join(rdir, "compose.yml")).read().split("\n", 1)[1])
    assert compose["services"]["app-blue"]["dns"] == ["1.1.1.1", "1.0.0.1"]
    eng.run_job("prod", "t", "seed")
    run = [c for c in fake_docker.calls if c[0] == "run"][-1]
    assert "--dns" in run and run[run.index("--dns") + 1] == "1.1.1.1"


def test_no_dns_by_default(tmp_path, config, fake_docker, engine_factory):
    fake_docker.healthy.add("prod-acme-be-sample-app-blue")
    engine_factory(out=[]).apply("prod", bundle(tmp_path, config), "t")
    rdir = os.path.join(config.state_dir, "prod", "acme", "be-sample-app")
    compose = yaml.safe_load(open(os.path.join(rdir, "compose.yml")).read().split("\n", 1)[1])
    assert "dns" not in compose["services"]["app-blue"]


def test_stage_markers(tmp_path, config, fake_docker, engine_factory):
    fake_docker.healthy.add("prod-acme-be-sample-app-blue")
    out = []
    engine_factory(out=out).apply("prod", bundle(tmp_path, config), "t")
    stages = [line[len("::mci-stage::"):] for line in out if line.startswith("::mci-stage::")]
    assert stages == ["verify", "pulling", "starting", "health", "switching", "done"]


def test_restart_waits_until_healthy(tmp_path, config, fake_docker, engine_factory):
    c = "prod-acme-be-sample-app-blue"
    fake_docker.healthy.add(c)
    out = []
    eng = engine_factory(out=out)
    eng.apply("prod", bundle(tmp_path, config), "t")
    out.clear()
    eng.lifecycle("prod", "t", "restart", "app")
    assert [x for x in out if x.startswith("::")] == [
        "::mci-stage::verify", "::mci-stage::restarting", "::mci-stage::health", "::mci-stage::done"]
    assert any(cmd[:2] == ("exec", "mci-prod-gateway") and cmd[-1].endswith("/readyz")
               for cmd in fake_docker.calls[-3:])

    fake_docker.healthy.discard(c)
    eng.clock = iter(range(0, 1000, 10)).__next__
    with pytest.raises(MciError, match="did not become healthy after restart"):
        eng.lifecycle("prod", "t", "restart", "app")


def test_stop_does_not_wait(tmp_path, config, fake_docker, engine_factory):
    fake_docker.healthy.add("prod-acme-be-sample-app-blue")
    out = []
    eng = engine_factory(out=out)
    eng.apply("prod", bundle(tmp_path, config), "t")
    out.clear()
    eng.lifecycle("prod", "t", "stop", "app")
    assert "::mci-stage::health" not in out and out[-1] == "==> stop prod-acme-be-sample-app-blue: done"


@pytest.mark.skipif(os.name == "nt", reason="fcntl locks are Linux only")
def test_file_lock_reports_holder(tmp_path):
    from mci_deploy.locking import file_lock

    path = str(tmp_path / "repo" / ".lock")
    seen = []
    with file_lock(path, "repo", holder={"action": "apply", "user": "alice"}):
        with pytest.raises(MciError, match="held the lock"):
            with file_lock(path, "repo", on_wait=seen.append, timeout=0, poll=0):
                pass
    assert seen[0]["action"] == "apply" and seen[0]["user"] == "alice" and "since" in seen[0]
    assert not os.path.exists(path + ".json")
    with file_lock(path, "repo", on_wait=seen.append):
        pass
    assert len(seen) == 1


def test_gitlab_job_parsing():
    data = {"id": 7, "web_url": "https://gitlab.example.com/a/b/c/-/jobs/7", "ref": "main",
            "pipeline": {"sha": "abcdef1234"}, "user": {"username": "x"}, "status": "running"}
    job = job_from_response(data, "https://gitlab.example.com")
    assert job.project_path == "a/b/c" and job.namespace == "a/b" and job.repo_name == "c"
    assert project_path_from_web_url("https://h/gl/x/y/-/jobs/1", "https://h/gl") == "x/y"


def _with_edge(config):
    from mci_deploy.ipam import EDGE_KEY, Ipam
    ipam = Ipam(config)
    ipam.allocate("prod", EDGE_KEY, [])
    gw = os.path.join(config.state_dir, "prod", "gateway")
    os.makedirs(gw, exist_ok=True)
    with open(os.path.join(gw, "nginx.conf"), "w", encoding="utf-8") as f:
        f.write("# written by an older engine\n")
    return gw


def test_deploy_refreshes_gateway_base_conf(tmp_path, config, fake_docker, engine_factory):
    gw = _with_edge(config)
    fake_docker.healthy.add("prod-acme-be-sample-app-blue")
    engine_factory().apply("prod", bundle(tmp_path, config), "t")
    assert "absolute_redirect off;" in open(os.path.join(gw, "nginx.conf"), encoding="utf-8").read()


def test_nginx_failure_restores_gateway_base_conf(tmp_path, config, fake_docker, engine_factory):
    gw = _with_edge(config)
    fake_docker.healthy.add("prod-acme-be-sample-app-blue")
    fake_docker.nginx_ok = False
    with pytest.raises(MciError, match="gateway config test failed"):
        engine_factory().apply("prod", bundle(tmp_path, config), "t")
    assert open(os.path.join(gw, "nginx.conf"), encoding="utf-8").read() == "# written by an older engine\n"
    assert not os.path.exists(os.path.join(gw, "proxy_params.conf"))


APEX_MANIFEST = BE_MANIFEST.replace("host: portal-acme-api", 'host: "@"')


def test_apex_refused_unless_project_is_listed(tmp_path, config, engine_factory):
    with pytest.raises(MciError, match="may not serve the apex example.com"):
        engine_factory(out=[]).apply("prod", bundle(tmp_path, config, manifest=APEX_MANIFEST), "t")


def test_apex_deploy_prod_and_staging(tmp_path, config, fake_docker, engine_factory):
    object.__setattr__(config, "apex_projects", frozenset({"acme"}))
    fake_docker.healthy.add("prod-acme-be-sample-app-blue")
    eng = engine_factory(out=[])
    eng.apply("prod", bundle(tmp_path, config, manifest=APEX_MANIFEST), "t")
    assert eng.dns.hosts == ["example.com"]
    assert os.path.exists(os.path.join(config.state_dir, "prod", "gateway", "public", "example.com.conf"))

    fake_docker.healthy.add("staging-acme-be-sample-app-blue")
    eng = engine_factory(job=make_job(ref="staging"), out=[])
    eng.apply("staging", bundle(tmp_path, config, env="staging", manifest=APEX_MANIFEST, name="b2"), "t")
    assert eng.dns.hosts == ["stage.example.com"]
    assert os.path.exists(os.path.join(config.state_dir, "staging", "gateway", "public", "stage.example.com.conf"))
