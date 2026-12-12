"""nginx gateway per environment: route registry and config rendering.

Public traffic:   cloudflared -> gateway :80  -> host + path -> app container
Internal traffic: other project -> mci-gateway:8080/<project>/<repo>/... -> app container,
                  allowed only from subnets of projects listed in internal.allow.
"""

import os

from .errors import MciError
from .fsutil import read_json, write_atomic, write_json
from .naming import INTERNAL_PORT

BASE_CONF = """\
# Rendered by mci-deploy bootstrap. Do not edit.
worker_processes auto;
pid /var/run/nginx.pid;
events {{ worker_connections 2048; }}

http {{
    resolver 127.0.0.11 valid=10s ipv6=off;
    server_tokens off;
    # Redirects nginx itself makes (return 308 /path/) keep the browser's scheme and host: the
    # gateway only sees http from cloudflared, so an absolute redirect would point to http://.
    absolute_redirect off;
    client_max_body_size 50m;
    proxy_read_timeout 300s;
    proxy_send_timeout 300s;

    log_format mci escape=json '{{"time":"$time_iso8601","host":"$host","method":"$request_method",'
        '"uri":"$request_uri","status":$status,"bytes":$body_bytes_sent,"ms":"$request_time",'
        '"upstream":"$upstream_addr","client":"$remote_addr"}}';
    access_log /dev/stdout mci;
    error_log /dev/stderr warn;

    map $http_upgrade $connection_upgrade {{ default upgrade; '' close; }}
    # The app's own Referrer-Policy wins; the gateway's default only fills in when there is none
    # (two headers make browsers use the last valid one, which may be the weaker).
    # An empty value makes add_header skip the header.
    map $upstream_http_referrer_policy $mci_referrer_policy {{ '' strict-origin-when-cross-origin; default ''; }}

    # Public: only cloudflared on the edge network talks to port 80.
    set_real_ip_from {edge_subnet};
    real_ip_header CF-Connecting-IP;

    server {{
        listen 80 default_server;
        location = /__mci/health {{ return 200 "ok\\n"; }}
        location / {{ return 404; }}
    }}
    include /etc/nginx/mci/public/*.conf;

    server {{
        listen {internal_port} default_server;
        include /etc/nginx/mci/internal/*.conf;
        location / {{ return 404; }}
    }}
}}
"""

PROXY_PARAMS = """\
proxy_http_version 1.1;
proxy_set_header Host $host;
proxy_set_header X-Real-IP $remote_addr;
proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
proxy_set_header X-Forwarded-Proto https;
proxy_set_header X-Forwarded-Host $host;
proxy_set_header Upgrade $http_upgrade;
proxy_set_header Connection $connection_upgrade;
"""

INTERNAL_PROXY_PARAMS = """\
proxy_http_version 1.1;
proxy_set_header Host $host;
proxy_set_header X-Real-IP $remote_addr;
proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
proxy_set_header X-Forwarded-Proto http;
"""

SECURITY_HEADERS = """\
add_header Strict-Transport-Security "max-age=31536000" always;
add_header X-Content-Type-Options "nosniff" always;
add_header Referrer-Policy $mci_referrer_policy always;
"""


def base_files(edge_subnet):
    return {
        "nginx.conf": BASE_CONF.format(edge_subnet=edge_subnet, internal_port=INTERNAL_PORT),
        "proxy_params.conf": PROXY_PARAMS,
        "internal_proxy_params.conf": INTERNAL_PROXY_PARAMS,
        "security_headers.conf": SECURITY_HEADERS,
    }


class RouteRegistry:
    """Who owns which host/path. Stored in <state>/<env>/routes.json."""

    def __init__(self, config, env):
        self.path = os.path.join(config.state_dir, env, "routes.json")
        self.data = read_json(self.path, {"hosts": {}, "internal": {}})

    def snapshot(self):
        import copy
        return copy.deepcopy(self.data)

    def restore(self, snapshot):
        self.data = snapshot

    def save(self):
        write_json(self.path, self.data)

    def set_repo(self, project, repo, routes, upstream, internal_allow):
        """routes: [(full_host, Route)]. Replaces everything this repo had before."""
        owner = f"{project}/{repo}"
        hosts = self.data["hosts"]
        for host, r in routes:
            entry = hosts.get(host)
            if entry and entry["project"] != project:
                raise MciError(f"host {host} belongs to project '{entry['project']}'")
            if entry:
                for other in entry["routes"]:
                    if other["owner"] != owner and other["path"] == r.path and other["match"] == r.match:
                        raise MciError(f"{host}{r.path} is already routed to {other['owner']}")
        for host in list(hosts):
            hosts[host]["routes"] = [x for x in hosts[host]["routes"] if x["owner"] != owner]
            if not hosts[host]["routes"]:
                del hosts[host]
        for host, r in routes:
            hosts.setdefault(host, {"project": project, "routes": []})["routes"].append({
                "owner": owner, "path": r.path, "match": r.match, "strip": r.strip_prefix,
                "security_headers": r.security_headers, "upstream": upstream,
            })
        internal = self.data["internal"].setdefault(project, {})
        if internal_allow is None:
            internal.pop(repo, None)
        else:
            internal[repo] = {"allow": sorted(set(internal_allow)), "upstream": upstream}
        if not internal:
            del self.data["internal"][project]

    def hosts_of(self, project, repo):
        owner = f"{project}/{repo}"
        return sorted(h for h, e in self.data["hosts"].items()
                      if any(r["owner"] == owner for r in e["routes"]))

    def render(self, subnets):
        """subnets: {project: IPv4Network} for the environment. Returns {relative path: text}."""
        files = {}
        for host, entry in sorted(self.data["hosts"].items()):
            files[f"public/{host}.conf"] = _render_host(host, entry["routes"])
        for project, repos in sorted(self.data["internal"].items()):
            for repo, spec in sorted(repos.items()):
                allowed = [project] + [p for p in spec["allow"] if p != project]
                nets = [str(subnets[p]) for p in allowed if p in subnets]
                files[f"internal/{project}--{repo}.conf"] = _render_internal(project, repo, spec["upstream"], nets)
        return files


def _location(r):
    if r["match"] == "exact":
        return f"location = {r['path']}"
    if r["path"] == "/":
        return "location /"
    return f"location ^~ {r['path']}/"


def _render_host(host, routes):
    lines = ["# Rendered by mci-deploy. Do not edit.", "server {", "    listen 80;",
             f"    server_name {host};"]
    for r in sorted(routes, key=lambda x: (x["path"], x["match"])):
        lines.append(f"    # {r['owner']}")
        if r["match"] == "prefix" and r["path"] != "/":
            lines.append(f"    location = {r['path']} {{ return 308 {r['path']}/$is_args$args; }}")
        lines.append(f"    {_location(r)} {{")
        # set before rewrite: 'break' also stops the rewrite module, so a later 'set' would never run
        lines.append(f"        set $mci_upstream http://{r['upstream']};")
        if r["strip"]:
            p = r["path"]
            lines.append(f"        rewrite ^{p}/(.*)$ /$1 break;")
        lines.append("        proxy_pass $mci_upstream;")
        lines.append("        include /etc/nginx/mci/proxy_params.conf;")
        if r["security_headers"]:
            lines.append("        include /etc/nginx/mci/security_headers.conf;")
        lines.append("    }")
    lines.append("}")
    return "\n".join(lines) + "\n"


def _render_internal(project, repo, upstream, nets):
    prefix = f"/{project}/{repo}"
    lines = [f"# Rendered by mci-deploy. {project}/{repo}, internal access.",
             f"location ^~ {prefix}/ {{"]
    lines += [f"    allow {n};" for n in nets]
    lines += ["    deny all;",
              f"    rewrite ^{prefix}/(.*)$ /$1 break;",
              f"    set $mci_upstream http://{upstream};",
              "    proxy_pass $mci_upstream;",
              "    include /etc/nginx/mci/internal_proxy_params.conf;",
              "}"]
    return "\n".join(lines) + "\n"


def write_base(conf_dir, edge_subnet):
    """Write the base files (nginx.conf and the shared includes) for this engine version.

    They used to be written only by bootstrap, so a fix in them never reached a running gateway.
    Returns the previous contents (None = file did not exist) for restore_base.
    """
    previous = {}
    for rel, text in base_files(edge_subnet).items():
        path = os.path.join(conf_dir, rel)
        try:
            with open(path, encoding="utf-8") as f:
                old = f.read()
        except FileNotFoundError:
            old = None
        if old != text:
            previous[rel] = old
            write_atomic(path, text)
    return previous


def restore_base(conf_dir, previous):
    for rel, text in previous.items():
        path = os.path.join(conf_dir, rel)
        if text is None:
            if os.path.exists(path):
                os.unlink(path)
        else:
            write_atomic(path, text)


def write_rendered(conf_dir, files):
    """Write public/ and internal/ files and delete the ones no longer rendered.

    Returns the previous contents so the caller can roll back when nginx -t fails.
    """
    previous = {}
    for sub in ("public", "internal"):
        d = os.path.join(conf_dir, sub)
        os.makedirs(d, exist_ok=True)
        for name in os.listdir(d):
            if name.endswith(".conf"):
                with open(os.path.join(d, name), encoding="utf-8") as f:
                    previous[f"{sub}/{name}"] = f.read()
    for rel, text in files.items():
        if previous.get(rel) != text:
            write_atomic(os.path.join(conf_dir, rel), text)
    for rel in previous:
        if rel not in files:
            os.unlink(os.path.join(conf_dir, rel))
    return previous
