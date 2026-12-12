import json
import os

import pytest

from mci_deploy.dns import Dns
from mci_deploy.errors import MciError

from .conftest import Proc

TUNNEL_ID = "00000000-0000-4000-8000-000000000001"


@pytest.fixture
def cf_dir(config):
    os.makedirs(config.cloudflared_dir, exist_ok=True)
    with open(os.path.join(config.cloudflared_dir, "mci-staging.json"), "w") as f:
        json.dump({"TunnelID": TUNNEL_ID}, f)
    return config.cloudflared_dir


def test_route_uses_explicit_empty_config(config, cf_dir):
    calls = []

    def runner(args, **kw):
        calls.append(args)
        return Proc(0, stderr=f"INF Added CNAME h.example.com which will route to this tunnel tunnelID={TUNNEL_ID}")

    dns = Dns(config, runner=runner)
    assert dns.ensure(config.env("staging"), "h.example.com") is True
    args = calls[0]
    assert args[1:3] == ["--config", os.path.join(cf_dir, "cli.yml")]
    assert os.path.exists(os.path.join(cf_dir, "cli.yml"))
    assert args[-2:] == ["mci-staging", "h.example.com"]
    assert dns.ensure(config.env("staging"), "h.example.com") is False      # recorded, not routed again


def test_routed_to_another_tunnel_is_an_error(config, cf_dir):
    def runner(args, **kw):
        return Proc(0, stderr="INF Added CNAME h.example.com which will route to this tunnel tunnelID=dfd237ce-other")

    with pytest.raises(MciError, match="different tunnel"):
        Dns(config, runner=runner).ensure(config.env("staging"), "h.example.com")
