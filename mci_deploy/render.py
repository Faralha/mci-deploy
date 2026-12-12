"""Compose documents rendered from mci.yml plus the central defaults."""

import yaml

from .units import format_memory

NETWORK_KEY = "project"


def _common(config, names, labels_extra):
    labels = {
        "mci.env": names.env,
        "mci.project": names.project,
        "mci.repo": names.repo,
        "mci.managed": "true",
    }
    labels.update(labels_extra)
    return {
        "restart": "unless-stopped",
        "security_opt": ["no-new-privileges:true"],
        "logging": {"driver": "json-file",
                    "options": {"max-size": config.log_max_size, "max-file": config.log_max_file}},
        "labels": labels,
        "extra_hosts": ["host.docker.internal:host-gateway"],
    }


def app_service(config, names, manifest, *, color, image, sha, public_url, gateway_ip,
                env_file, secrets):
    """secrets: {container_path: host_path}."""
    svc = {
        "image": image,
        "container_name": names.app_container(color),
        "env_file": [env_file],
        "environment": {
            "MCI_ENV": names.env,
            "MCI_PROJECT": names.project,
            "MCI_REPO": names.repo,
            "MCI_SHA": sha,
            "MCI_PUBLIC_URL": public_url or "",
            "MCI_GATEWAY_IP": str(gateway_ip),
        },
        "networks": {NETWORK_KEY: {"aliases": [names.app_alias]}},
        "mem_limit": format_memory(manifest.memory or config.default_memory),
        "cpus": manifest.cpus or config.default_cpus,
    }
    svc.update(_common(config, names, {"mci.service": "app", "mci.color": color, "mci.sha": sha}))
    volumes = [f"{host}:{cpath}:ro" for cpath, host in sorted(secrets.items())]
    volumes += [f"{names.volume('app', p)}:{p}" for p in manifest.volumes]
    if volumes:
        svc["volumes"] = volumes
    # Docker's embedded DNS still answers container names; only outside names go to these servers
    if manifest.dns:
        svc["dns"] = list(manifest.dns)
    return svc


def extra_service(config, names, svc, env_file):
    out = {
        "image": svc.image,
        "container_name": names.extra_container(svc.name),
        "networks": {NETWORK_KEY: {"aliases": [names.extra_alias(svc.name)]}},
        "mem_limit": format_memory(svc.memory),
        "cpus": svc.cpus or config.default_cpus,
    }
    if env_file:
        out["env_file"] = [env_file]
    if svc.command is not None:
        out["command"] = svc.command
    out.update(_common(config, names, {"mci.service": svc.name}))
    if svc.volumes:
        out["volumes"] = [f"{names.volume(svc.name, p)}:{p}" for p in svc.volumes]
    return out


def compose_document(names, services):
    volumes = {}
    for svc in services.values():
        for v in svc.get("volumes", []):
            src = v.split(":", 1)[0]
            # Named volumes are always created by Names.volume(); everything else is a bind mount.
            if src.startswith(names.compose_project + "-"):
                volumes[src] = {"name": src}
    doc = {
        "name": names.compose_project,
        "services": services,
        "networks": {NETWORK_KEY: {"external": True, "name": names.network}},
    }
    if volumes:
        doc["volumes"] = volumes
    return doc


def dump(doc):
    header = "# Rendered by mci-deploy. Do not edit: changes are overwritten on the next deploy.\n"
    return header + yaml.safe_dump(doc, sort_keys=False, default_flow_style=False)
