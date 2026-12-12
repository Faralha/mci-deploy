import pytest

from mci_deploy.errors import ManifestError, MciError
from mci_deploy.manifest import (apply_image_policy, interpolate, is_apex, load_manifest, resolve_host,
                                 split_image)

FULL = """
port: 8000
health: /readyz
routes:
  - host: portal-acme-api
    path: /.well-known/jwks.json
    match: exact
internal:
  allow: [team-b]
env:
  DATABASE_URL: postgresql+psycopg://${APP_DB_USER}:${APP_DB_PASSWORD}@${APP_DB_HOST}:5432/x
  PRICE: "$$5"
secret_files:
  JWT_PRIVATE_KEY: /run/secrets/jwt.pem
resources: {memory: 768m, cpus: 0.5}
volumes: [/code/keys]
jobs:
  seed: python -m scripts.seed
services:
  neo4j:
    image: neo4j:5.26
    memory: 1g
    volumes: [/data]
"""


def test_full_manifest(config):
    m = load_manifest(FULL, config.policy)
    assert m.port == 8000 and m.health == "/readyz"
    assert m.routes[0].match == "exact"
    assert m.internal_allow == ["team-b"]
    assert m.memory == 768 * 1024**2
    assert m.services["neo4j"].image == "harbor.example.com/dockerhub/library/neo4j:5.26"
    assert m.secret_files == {"JWT_PRIVATE_KEY": "/run/secrets/jwt.pem"}


def test_empty_manifest_is_valid(config):
    m = load_manifest("", config.policy)
    assert m.routes == [] and m.internal_allow is None


@pytest.mark.parametrize("text, fragment", [
    ("prot: 3000", "unknown key 'prot'"),
    ("port: 0", "port must be"),
    ("routes: [{host: a, path: 'no-slash'}]", "must start with /"),
    ("routes: [{host: a, path: /x, match: regex}]", "prefix or exact"),
    ("routes: [{host: a, path: /, strip_prefix: true}]", "strip_prefix only works"),
    ("services: {app: {image: 'x:1', memory: 1g}}", "not 'app'"),
    ("services: {db: {image: 'postgres:16', memory: 1g, privileged: true}}", "'privileged' is not allowed"),
    ("services: {db: {image: postgres, memory: 1g}}", "explicit tag"),
    ("services: {db: {image: 'postgres:latest', memory: 1g}}", "'latest' is not allowed"),
    ("services: {db: {image: 'ghcr.io/x/y:1', memory: 1g}}", "registry ghcr.io is not allowed"),
    ("services: {db: {image: 'redis:7.4', memory: 64g}}", "above the limit"),
    ("volumes: [relative]", "absolute paths"),
    ("env: {BAD-KEY: x}", "not a valid variable name"),
    ("secret_files: {KEY: relative}", "absolute path"),
    ("jobs: {'Bad Name': x}", "job name"),
    ("dns: [resolver.example]", "is not an IP address"),
    ("dns: [10.9.9.9]", "10.9.9.9 is not allowed"),
    ("dns: 1.1.1.1", "dns must be a list"),
    ("dns: [1.1.1.1, 1.0.0.1, 8.8.8.8, 8.8.4.4]", "at most 3 servers"),
])
def test_rejections(config, text, fragment):
    with pytest.raises(ManifestError) as e:
        load_manifest(text, config.policy)
    assert fragment in str(e.value)


def test_all_problems_reported_together(config):
    with pytest.raises(ManifestError) as e:
        load_manifest("port: x\nhealth: nope\nfoo: 1", config.policy)
    assert len(e.value.problems) == 3


def test_split_image():
    assert split_image("harbor.example.com/a/b:1.2") == ("harbor.example.com", "a/b", "1.2", None)
    assert split_image("neo4j:5.26") == (None, "neo4j", "5.26", None)
    assert split_image("bitnami/redis") == (None, "bitnami/redis", None, None)
    assert split_image("localhost:5000/x@sha256:ab")[0] == "localhost:5000"


def test_hub_refused_without_proxy(config):
    from dataclasses import replace
    policy = replace(config.policy, dockerhub_proxy=None)
    with pytest.raises(MciError):
        apply_image_policy("neo4j:5.26", policy)
    assert apply_image_policy("harbor.example.com/x/y:1", policy) == "harbor.example.com/x/y:1"


def test_interpolate():
    missing = set()
    assert interpolate("a${X}b$$c${Y}", {"X": "1"}, missing) == "a1b$c"
    assert missing == {"Y"}


def test_resolve_host(config):
    staging, prod = config.env("staging"), config.env("prod")
    assert resolve_host("portal", prod, "example.com") == "portal.example.com"
    assert resolve_host("portal.example.com", staging, "example.com") == "stage-portal.example.com"
    for bad in ("a.b", "under_score", "x.other.com"):
        with pytest.raises(MciError):
            resolve_host(bad, prod, "example.com")


def test_resolve_host_apex(config):
    staging, prod = config.env("staging"), config.env("prod")
    assert resolve_host("@", prod, "example.com") == "example.com"
    assert resolve_host("example.com", prod, "example.com") == "example.com"
    assert resolve_host("@", staging, "example.com") == "stage.example.com"
    assert resolve_host("EXAMPLE.COM", staging, "example.com") == "stage.example.com"
    assert is_apex("@", "example.com") and is_apex("example.com", "example.com")
    assert not is_apex("portal", "example.com") and not is_apex("portal.example.com", "example.com")
    # a stage- host can no longer be confused with the apex
    assert resolve_host("portal", staging, "example.com") == "stage-portal.example.com"


def test_manifest_accepts_apex_route(config):
    m = load_manifest('routes: [{host: "@", path: /}]', config.policy)
    assert m.routes[0].host == "@"


def test_dns_from_policy(config):
    assert load_manifest("dns: [1.1.1.1, 1.0.0.1]", config.policy).dns == ("1.1.1.1", "1.0.0.1")
    assert load_manifest("", config.policy).dns == ()
