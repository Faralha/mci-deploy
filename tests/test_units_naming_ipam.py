import ipaddress

import pytest

from mci_deploy.config import Projects
from mci_deploy.errors import MciError
from mci_deploy.ipam import EDGE_KEY, Ipam, gateway_ip
from mci_deploy.naming import Names, project_for_namespace, slugify
from mci_deploy.units import format_memory, parse_memory


def test_memory():
    assert parse_memory("512m") == 512 * 1024**2
    assert parse_memory("1G") == 1024**3
    assert parse_memory("1.5g") == int(1.5 * 1024**3)
    assert format_memory(768 * 1024**2) == "768m"
    with pytest.raises(ValueError):
        parse_memory("lots")


def test_slugify():
    assert slugify("be_sample_app") == "be-sample-app"
    assert slugify("General-Settings-User_Management") == "general-settings-user-management"
    long = slugify("x" * 80)
    assert len(long) == 40


def test_project_mapping():
    p = Projects(namespaces={"team-b/inventory/refactored-api": "team-b",
                             "inventory-legacy": "team-b", "a": "short"},
                 quota_memory={}, default_quota_memory=0, allow_unlisted=False)
    assert project_for_namespace(p, "inventory-legacy") == "team-b"
    assert project_for_namespace(p, "team-b/inventory/refactored-api/sub") == "team-b"
    with pytest.raises(MciError):
        project_for_namespace(p, "ab")   # prefix match is per path segment
    with pytest.raises(MciError):
        project_for_namespace(p, "cobest")


def test_names():
    n = Names(env="prod", project="acme", repo="fe-sample-app", state_dir="/srv/mci")
    assert n.network == "prod-acme"
    assert n.app_container("blue") == "prod-acme-fe-sample-app-blue"
    assert n.app_alias == "fe-sample-app"


def test_ipam_allocates_and_skips_used(config):
    ipam = Ipam(config)
    edge = ipam.allocate("prod", EDGE_KEY, [])
    assert edge == ipaddress.ip_network("10.200.0.0/26")
    # something outside the engine already uses the next block
    a = ipam.allocate("prod", "acme", ["10.200.0.64/27", "172.31.0.0/16"])
    assert a == ipaddress.ip_network("10.200.0.128/26")
    assert ipam.allocate("prod", "acme", []) == a           # stable
    assert Ipam(config).get("prod", "acme") == a            # persisted
    s = ipam.allocate("staging", "acme", [])
    assert s.subnet_of(ipaddress.ip_network("10.200.128.0/17"))
    assert str(gateway_ip(a)) == "10.200.0.130"
