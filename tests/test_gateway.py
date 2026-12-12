import ipaddress

import pytest

from mci_deploy.errors import MciError
from mci_deploy.gateway import RouteRegistry, base_files, restore_base, write_base, write_rendered
from mci_deploy.manifest import Route


def test_base_conf_mentions_edge_subnet():
    files = base_files(ipaddress.ip_network("10.200.0.0/26"))
    assert "set_real_ip_from 10.200.0.0/26;" in files["nginx.conf"]
    assert "listen 8080 default_server;" in files["nginx.conf"]


def test_referrer_policy_only_when_app_sends_none():
    files = base_files(ipaddress.ip_network("10.200.0.0/26"))
    assert ("map $upstream_http_referrer_policy $mci_referrer_policy "
            "{ '' strict-origin-when-cross-origin; default ''; }") in files["nginx.conf"]
    assert "add_header Referrer-Policy $mci_referrer_policy always;" in files["security_headers.conf"]
    assert "strict-origin-when-cross-origin" not in files["security_headers.conf"]


def test_render_public_routes(config):
    reg = RouteRegistry(config, "prod")
    reg.set_repo("team-b", "gl", [("team-b-api.example.com", Route(host="x", path="/gl", strip_prefix=True))],
                 "prod-team-b-gl-blue:3000", None)
    reg.set_repo("team-b", "ap", [("team-b-api.example.com", Route(host="x", path="/ap"))],
                 "prod-team-b-ap-green:3000", None)
    reg.set_repo("acme", "be", [("api.example.com",
                                       Route(host="x", path="/.well-known/jwks.json", match="exact"))],
                 "prod-acme-be-blue:8000", None)
    files = reg.render({})
    conf = files["public/team-b-api.example.com.conf"]
    assert "server_name team-b-api.example.com;" in conf
    assert "location ^~ /gl/ {" in conf and "rewrite ^/gl/(.*)$ /$1 break;" in conf
    assert "location = /gl { return 308 /gl/$is_args$args; }" in conf
    assert conf.index("set $mci_upstream http://prod-team-b-gl-blue:3000;") < conf.index("rewrite ^/gl/")
    assert "location ^~ /ap/ {" in conf and "rewrite ^/ap/" not in conf
    assert "location = /.well-known/jwks.json {" in files["public/api.example.com.conf"]


def test_host_owned_by_other_project(config):
    reg = RouteRegistry(config, "prod")
    reg.set_repo("a", "r1", [("h.example.com", Route(host="h"))], "c:1", None)
    with pytest.raises(MciError, match="belongs to project 'a'"):
        reg.set_repo("b", "r2", [("h.example.com", Route(host="h", path="/other"))], "c:2", None)


def test_same_path_in_project_conflicts(config):
    reg = RouteRegistry(config, "prod")
    reg.set_repo("a", "r1", [("h.example.com", Route(host="h", path="/x"))], "c:1", None)
    with pytest.raises(MciError, match="already routed to a/r1"):
        reg.set_repo("a", "r2", [("h.example.com", Route(host="h", path="/x"))], "c:2", None)


def test_redeploy_replaces_own_routes(config):
    reg = RouteRegistry(config, "prod")
    reg.set_repo("a", "r1", [("old.example.com", Route(host="old"))], "c:1", None)
    reg.set_repo("a", "r1", [("new.example.com", Route(host="new"))], "c:1", None)
    assert reg.hosts_of("a", "r1") == ["new.example.com"]


def test_internal_allowlist_uses_subnets(config):
    reg = RouteRegistry(config, "prod")
    reg.set_repo("team-b", "gl", [], "prod-team-b-gl-blue:3000", ["team-c", "not-deployed"])
    subnets = {"team-b": ipaddress.ip_network("10.200.0.64/26"),
               "team-c": ipaddress.ip_network("10.200.0.128/26")}
    conf = reg.render(subnets)["internal/team-b--gl.conf"]
    assert "location ^~ /team-b/gl/ {" in conf
    assert "allow 10.200.0.64/26;" in conf and "allow 10.200.0.128/26;" in conf
    assert conf.index("allow") < conf.index("deny all;")


def test_write_rendered_removes_stale_and_returns_previous(tmp_path):
    d = str(tmp_path)
    write_rendered(d, {"public/a.conf": "A", "public/b.conf": "B"})
    previous = write_rendered(d, {"public/a.conf": "A2"})
    assert previous == {"public/a.conf": "A", "public/b.conf": "B"}
    assert not (tmp_path / "public" / "b.conf").exists()
    write_rendered(d, previous)
    assert (tmp_path / "public" / "b.conf").read_text() == "B"


def test_base_conf_relative_redirects():
    files = base_files(ipaddress.ip_network("10.200.0.0/26"))
    assert "absolute_redirect off;" in files["nginx.conf"]


def test_write_base_and_restore(tmp_path):
    edge = ipaddress.ip_network("10.200.0.0/26")
    (tmp_path / "nginx.conf").write_text("old", encoding="utf-8")
    previous = write_base(str(tmp_path), edge)
    assert "absolute_redirect off;" in (tmp_path / "nginx.conf").read_text(encoding="utf-8")
    assert previous["nginx.conf"] == "old" and previous["proxy_params.conf"] is None
    assert write_base(str(tmp_path), edge) == {}          # nothing changes the second time
    restore_base(str(tmp_path), previous)
    assert (tmp_path / "nginx.conf").read_text(encoding="utf-8") == "old"
    assert not (tmp_path / "proxy_params.conf").exists()
