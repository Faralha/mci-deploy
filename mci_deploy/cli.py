"""Command line.

Unprivileged (inside a CI job):
    mci-deploy bundle --env staging [--manifest mci.yml] --out DIR
    mci-deploy validate [--manifest mci.yml] --env staging

Root via sudo (CI job token on stdin):
    echo "$CI_JOB_TOKEN" | sudo -n mci-deploy apply    --env ENV --bundle DIR
    echo "$CI_JOB_TOKEN" | sudo -n mci-deploy rollback --env ENV --to SHA
    echo "$CI_JOB_TOKEN" | sudo -n mci-deploy status   --env ENV
    echo "$CI_JOB_TOKEN" | sudo -n mci-deploy logs     --env ENV [--service S] [--tail N] [--since 30m]
    echo "$CI_JOB_TOKEN" | sudo -n mci-deploy restart|start|stop --env ENV [--service S]
    echo "$CI_JOB_TOKEN" | sudo -n mci-deploy run      --env ENV --job NAME

DevOps, as root:
    mci-deploy bootstrap --env ENV
"""

import argparse
import os
import sys

from . import __version__
from .config import DEFAULT_DIR, load_config
from .errors import MciError


def _parser():
    p = argparse.ArgumentParser(prog="mci-deploy", description="MCI deployment engine")
    p.add_argument("--version", action="version", version=f"mci-deploy {__version__}")
    p.add_argument("--config-dir", default=os.environ.get("MCI_CONFIG_DIR", DEFAULT_DIR))
    sub = p.add_subparsers(dest="cmd", required=True)

    def env_arg(sp):
        sp.add_argument("--env", required=True)

    b = sub.add_parser("bundle", help="prepare deploy inputs inside a CI job (no root)")
    env_arg(b)
    b.add_argument("--manifest", default="mci.yml")
    b.add_argument("--out", required=True)

    v = sub.add_parser("validate", help="check mci.yml without deploying (no root)")
    env_arg(v)
    v.add_argument("--manifest", default="mci.yml")

    a = sub.add_parser("apply")
    env_arg(a)
    a.add_argument("--bundle", required=True)

    r = sub.add_parser("rollback")
    env_arg(r)
    r.add_argument("--to", required=True, help="commit SHA of a kept release")

    s = sub.add_parser("status")
    env_arg(s)

    lg = sub.add_parser("logs")
    env_arg(lg)
    lg.add_argument("--service", default="app")
    lg.add_argument("--tail", type=int, default=200)
    lg.add_argument("--since", default=None)

    for verb in ("restart", "start", "stop"):
        x = sub.add_parser(verb)
        env_arg(x)
        x.add_argument("--service", default="app")

    j = sub.add_parser("run")
    env_arg(j)
    j.add_argument("--job", required=True)

    bs = sub.add_parser("bootstrap", help="DevOps: create gateway and tunnel for an environment")
    env_arg(bs)
    return p


def _token():
    if sys.stdin.isatty():
        raise MciError("pass the CI job token on stdin: echo \"$CI_JOB_TOKEN\" | sudo -n mci-deploy ...")
    return sys.stdin.readline().strip()


def main(argv=None):
    # In CI, stdout is a pipe and would be flushed after stderr, putting ERROR lines above
    # the progress lines that led to them.
    sys.stdout.reconfigure(line_buffering=True)
    args = _parser().parse_args(argv)
    try:
        config = load_config(args.config_dir)
        if args.cmd == "bundle":
            from .bundle import build_bundle
            config.env(args.env)
            m = build_bundle(os.path.abspath(args.out), args.env, args.manifest, os.environ, config.policy)
            print(f"==> bundle ready ({len(m.routes)} routes, {len(m.services)} extra services)")
            return 0
        if args.cmd == "validate":
            from .manifest import load_manifest, resolve_host
            with open(args.manifest, encoding="utf-8") as f:
                m = load_manifest(f.read(), config.policy)
            env_cfg = config.env(args.env)
            for r in m.routes:
                print(f"route  https://{resolve_host(r.host, env_cfg, config.domain)}{r.path} ({r.match})")
            for s in m.services.values():
                print(f"extra  {s.name}: {s.image}")
            print("==> mci.yml is valid")
            return 0

        from .engine import Engine
        engine = Engine(config)
        if args.cmd == "bootstrap":
            engine.bootstrap(args.env)
        elif args.cmd == "apply":
            engine.apply(args.env, os.path.abspath(args.bundle), _token())
        elif args.cmd == "rollback":
            engine.rollback(args.env, args.to, _token())
        elif args.cmd == "status":
            engine.status(args.env, _token())
        elif args.cmd == "logs":
            engine.logs(args.env, _token(), args.service, args.tail, args.since)
        elif args.cmd in ("restart", "start", "stop"):
            engine.lifecycle(args.env, _token(), args.cmd, args.service)
        elif args.cmd == "run":
            engine.run_job(args.env, _token(), args.job)
        return 0
    except MciError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
