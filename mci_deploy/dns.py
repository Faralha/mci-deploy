"""DNS records for public hosts, created with `cloudflared tunnel route dns`.

Same mechanism the old pipelines used, without wildcards. A host that already has a record
(for example on an old tunnel) is only moved when DevOps lists it in dns_takeover.
"""

import json
import os
import subprocess

from .errors import MciError
from .fsutil import read_json, write_atomic, write_json


class Dns:
    def __init__(self, config, runner=subprocess.run):
        self.config = config
        self.runner = runner

    def cli_args(self):
        """cloudflared run as root reads /etc/cloudflared/config.yml by default, and that file's
        `tunnel:` (another team's tunnel on this host) overrides the tunnel we name. An explicit,
        empty config prevents that."""
        d = self.config.cloudflared_dir
        cli_config = os.path.join(d, "cli.yml")
        if not os.path.exists(cli_config):
            write_atomic(cli_config, "# Empty on purpose; see mci_deploy/dns.py.\nno-autoupdate: true\n", 0o600)
        return [self.config.cloudflared_bin, "--config", cli_config,
                "--origincert", os.path.join(d, "cert.pem")]

    def _tunnel_id(self, tunnel):
        path = os.path.join(self.config.cloudflared_dir, f"{tunnel}.json")
        if not os.path.exists(path):
            return None
        with open(path, encoding="utf-8") as f:
            return json.load(f).get("TunnelID")

    def _registry_path(self, env):
        return os.path.join(self.config.state_dir, env, "dns.json")

    def ensure(self, env_cfg, host):
        path = self._registry_path(env_cfg.name)
        done = set(read_json(path, []))
        if host in done:
            return False
        args = self.cli_args() + ["tunnel", "route", "dns"]
        if host in self.config.dns_takeover:
            args.append("--overwrite-dns")
        args += [env_cfg.tunnel, host]
        proc = self.runner(args, capture_output=True, text=True, timeout=60)
        out = (proc.stdout or "") + (proc.stderr or "")
        tunnel_id = self._tunnel_id(env_cfg.tunnel)
        if proc.returncode == 0 and tunnel_id and tunnel_id not in out:
            # cloudflared prints the tunnel it routed to; anything else means it used another tunnel.
            raise MciError(f"cloudflared routed {host} to a different tunnel than {env_cfg.tunnel}: {out.strip()}")
        if proc.returncode != 0:
            if "already" in out.lower() and "exist" in out.lower():
                raise MciError(f"DNS record for {host} already exists and points elsewhere. "
                               f"DevOps must add {host} to dns_takeover in /etc/mci/config.yml to move it.")
            raise MciError(f"creating DNS for {host} failed: {out.strip()}")
        done.add(host)
        write_json(path, sorted(done))
        return True
