"""`proxy` command line interface."""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

from . import __version__, output as out
from .errors import AbortError, ProxyError, ValidationError
from .manager import ProxyManager, ServiceSpec
from .settings import Settings, load_settings
from .validators import (
    validate_container_name,
    validate_domain,
    validate_email,
    validate_path_prefix,
    validate_port,
    validate_service_name,
    validate_size,
    validate_tls_mode,
)

LEVELS = {"ok": out.ok, "warn": out.warn, "step": out.step, "info": out.info}


def _reporter(level: str, message: str) -> None:
    LEVELS.get(level, out.info)(message)


def _manager(args: argparse.Namespace) -> ProxyManager:
    settings = load_settings(Path(args.home) if args.home else None)
    return ProxyManager(settings, reporter=_reporter)


def _confirm(args: argparse.Namespace, prompt: str, default: bool = True) -> bool:
    return True if getattr(args, "yes", False) else out.confirm(prompt, default)


# ---------------------------------------------------------------------------
# init / up / down
# ---------------------------------------------------------------------------
def cmd_init(args: argparse.Namespace) -> int:
    manager = _manager(args)
    out.info(out.bold("Initialising the reverse proxy"))
    manager.init()
    out.ok(f"state directory: {manager.settings.display_home}")
    if not manager.nginx.is_running():
        out.info("")
        out.info("Next step: start the proxy with " + out.cyan("proxy up"))
    return 0


def _compose(settings: Settings, *command: str) -> int:
    if not settings.compose_file.is_file():
        raise ProxyError(f"docker-compose.yml not found in {settings.home}")
    result = subprocess.run(
        ["docker", "compose", "-f", str(settings.compose_file), *command],
        cwd=str(settings.home),
        check=False,
    )
    return result.returncode


def cmd_up(args: argparse.Namespace) -> int:
    manager = _manager(args)
    manager.init()
    code = _compose(manager.settings, "up", "-d")
    if code != 0:
        raise ProxyError("docker compose up failed")
    out.ok("nginx is up")
    # A restarted proxy must serve whatever the registry says.
    result = manager.apply()
    for warning in result.warnings:
        out.warn(warning)
    return 0


def cmd_down(args: argparse.Namespace) -> int:
    manager = _manager(args)
    if not _confirm(args, "Stop the proxy? Published services become unreachable", False):
        raise AbortError("aborted")
    return _compose(manager.settings, "down")


# ---------------------------------------------------------------------------
# add
# ---------------------------------------------------------------------------
def _suggest_containers(manager: ProxyManager) -> None:
    running = [c for c in manager.docker.list_containers() if c.status == "running"]
    if not running:
        return
    published = {s.container for s in manager.services()}
    names = sorted(c.name for c in running if c.name not in published)
    if names:
        out.info(out.dim("  available containers: " + ", ".join(names[:12])))


def _collect_spec(args: argparse.Namespace, manager: ProxyManager) -> ServiceSpec:
    """Merge command-line options with interactive prompts."""
    interactive = sys.stdin.isatty()

    name = args.name or (
        out.ask("Service name", validator=validate_service_name) if interactive else None
    )
    if not name:
        raise ValidationError("a service name is required (see: proxy add --help)")
    name = validate_service_name(name)

    if args.container:
        container = validate_container_name(args.container)
    else:
        _suggest_containers(manager)
        container = out.ask("Container", default=name, validator=validate_container_name)

    port = validate_port(args.port) if args.port else validate_port(
        out.ask("Internal port", validator=lambda v: str(validate_port(v)))
    )

    domain = validate_domain(args.domain) if args.domain else out.ask(
        "Domain", validator=validate_domain
    )

    if args.tls is not None:
        tls_mode = validate_tls_mode(args.tls)
    elif args.https is not None:
        tls_mode = "letsencrypt" if args.https else "none"
    elif interactive:
        tls_mode = "letsencrypt" if out.confirm("Enable HTTPS (Let's Encrypt)?", True) else "none"
    else:
        tls_mode = "none"

    # A domain already served over TLS keeps its mode: a second service must not
    # silently downgrade the whole server block to plain HTTP.
    existing_mode = manager.domain_tls_mode(domain, exclude=name)
    if existing_mode and tls_mode != existing_mode:
        out.warn(f"{domain} already uses TLS ({existing_mode}); inheriting it")
        tls_mode = existing_mode

    websocket = args.websocket
    if websocket is None:
        websocket = out.confirm("Enable WebSocket support?", False) if interactive else False

    path_prefix = validate_path_prefix(args.path) if args.path else "/"
    if args.path is None and interactive and args.advanced:
        path_prefix = validate_path_prefix(out.ask("Path prefix", default="/"))

    email = validate_email(args.email or manager.settings.acme_email)
    if tls_mode == "letsencrypt" and not email and interactive:
        email = validate_email(
            out.ask("E-mail for Let's Encrypt (empty to skip)", default="", validator=None) or ""
        )

    return ServiceSpec(
        name=name,
        container=container,
        port=port,
        domain=domain,
        path_prefix=path_prefix,
        strip_prefix=bool(args.strip_prefix),
        websocket=bool(websocket),
        tls_mode=tls_mode,
        force_https=not args.no_force_https,
        max_body_size=validate_size(args.max_body_size),
        acme_email=email,
        cert_file=Path(args.cert_file) if args.cert_file else None,
        key_file=Path(args.key_file) if args.key_file else None,
    )


def cmd_add(args: argparse.Namespace) -> int:
    manager = _manager(args)
    spec = _collect_spec(args, manager)

    existing = manager.store.get(spec.name)
    if existing and not args.force:
        out.info("")
        out.warn(f"service '{spec.name}' already exists ({existing.url})")
        if not _confirm(args, "Update it?", True):
            raise AbortError("aborted")

    conflict = manager.route_conflict(spec)
    if conflict:
        raise ProxyError(
            f"route {spec.domain}{spec.path_prefix} is already published "
            f"by '{conflict.name}'"
        )

    out.info("")
    out.info(out.bold(f"Publishing {spec.name}"))

    container, attached = manager.attach(spec.container)
    out.ok(f"container '{container.name}' found ({container.status})")
    if attached:
        out.ok(f"'{container.name}' connected to network '{manager.settings.network}'")

    # The probe only means anything once the container is on the proxy network.
    check = manager.check_upstream(container, spec.port)
    if check.reachable is True:
        out.ok(check.detail)
    elif check.reachable is False and not args.force:
        out.warn(check.detail)
        if not _confirm(args, "Publish anyway?", False):
            if attached:
                manager.detach(container)
            raise AbortError("aborted")
    elif check.exposed:
        out.ok(check.detail)
    else:
        out.warn(check.detail)

    service = manager.publish(spec, attached=attached)

    # A graceful reload takes a moment: confirm the route really answers before
    # telling the user it is live.
    status = manager.verify_route(service)
    if status:
        out.ok(f"route verified ({status})")
    else:
        out.warn("the route did not answer yet; check with: proxy status")

    out.info("")
    out.info(out.green(out.bold("Service successfully published.")))
    out.info("")
    out.info("  URL:")
    out.info("  " + out.cyan(service.url))
    out.info("  " + out.dim(f"-> {service.upstream}"))
    out.info("")
    return 0


# ---------------------------------------------------------------------------
# list / show
# ---------------------------------------------------------------------------
def cmd_list(args: argparse.Namespace) -> int:
    manager = _manager(args)
    services = manager.services()
    if not services:
        out.info("No services published yet. Add one with: " + out.cyan("proxy add"))
        return 0

    rows = []
    for service in services:
        rows.append(
            [
                service.name,
                service.container,
                str(service.port),
                service.domain + ("" if service.path_prefix == "/" else service.path_prefix),
                "yes" if service.tls else "no",
                "yes" if service.websocket else "no",
            ]
        )
    out.table(["name", "container", "port", "domain", "https", "ws"], rows)
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    manager = _manager(args)
    service = manager.get(validate_service_name(args.name))
    container = manager.docker.find_container(service.container)

    fields = [
        ("name", service.name),
        ("url", service.url),
        ("container", service.container),
        ("port", str(service.port)),
        ("domain", service.domain),
        ("path prefix", service.path_prefix),
        ("strip prefix", "yes" if service.strip_prefix else "no"),
        ("websocket", "yes" if service.websocket else "no"),
        ("tls", service.tls_mode),
        ("force https", "yes" if service.force_https else "no"),
        ("max body size", service.max_body_size),
        ("container state", manager.docker.container_state(container) if container else "missing"),
        (
            "networks",
            ", ".join(manager.docker.container_networks(container)) if container else "-",
        ),
        ("created", service.created_at),
        ("updated", service.updated_at),
    ]
    if service.tls:
        fields.append(("certificate", manager.certs.expiry(service.domain, service.tls_mode) or "not found"))

    width = max(len(label) for label, _ in fields)
    for label, value in fields:
        out.info(f"{out.dim(label.ljust(width))}  {value}")

    config = manager.settings.sites_dir / f"{service.domain}.conf"
    if args.config and config.is_file():
        out.info("")
        out.info(out.dim(f"--- {config} ---"))
        out.info(config.read_text(encoding="utf-8"))
    return 0


# ---------------------------------------------------------------------------
# remove
# ---------------------------------------------------------------------------
def cmd_remove(args: argparse.Namespace) -> int:
    manager = _manager(args)
    name = validate_service_name(args.name) if args.name else out.ask("Service name")
    service = manager.get(validate_service_name(name))

    out.info(f"Removing {out.bold(service.name)} ({service.url})")
    if not _confirm(args, "Confirm?", False):
        raise AbortError("aborted")

    delete_cert = args.delete_cert
    if delete_cert is None and service.tls:
        delete_cert = _confirm(args, "Delete the certificate as well?", False)

    manager.unpublish(
        service.name,
        disconnect=not args.keep_network,
        delete_cert=bool(delete_cert),
    )
    out.info("")
    out.info(out.green(f"Service '{service.name}' removed."))
    return 0


# ---------------------------------------------------------------------------
# reload / sync / status
# ---------------------------------------------------------------------------
def cmd_reload(args: argparse.Namespace) -> int:
    manager = _manager(args)
    manager.nginx.reload()
    out.ok("nginx reloaded (existing connections were preserved)")
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    manager = _manager(args)
    manager.nginx.invalidate_cert_cache()
    result = manager.apply()
    for warning in result.warnings:
        out.warn(warning)
    for name in result.written:
        out.ok(f"written: {name}")
    for name in result.removed:
        out.ok(f"removed: {name}")
    if not result.written and not result.removed:
        out.ok("configuration already in sync")
    elif result.reloaded:
        out.ok("nginx reloaded")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    manager = _manager(args)
    settings = manager.settings

    out.info(out.bold("Proxy"))
    out.info(f"  home       {settings.display_home}")
    network_ok = manager.docker.network_exists(settings.network)
    out.info(f"  network    {settings.network} " + ("(ok)" if network_ok else out.red("(missing)")))

    container = manager.nginx.container
    if container is None:
        out.info(f"  nginx      {out.red('not created')} - run: proxy up")
    else:
        state = manager.docker.container_state(container)
        rendered = out.green(state) if state == "running" else out.red(state)
        out.info(f"  nginx      {container.name} ({rendered})")
        ports = manager.docker.published_ports(container)
        if ports:
            out.info("  ports      " + ", ".join(sorted(v[0] for v in ports.values())))
        if state == "running":
            test = manager.nginx.test()
            out.info(f"  config     {out.green('valid') if test.ok else out.red('invalid')}")
            if not test.ok:
                out.info(test.output)

    services = manager.services()
    out.info("")
    out.info(out.bold(f"Services ({len(services)})"))
    if not services:
        return 0

    rows = []
    for service in services:
        target = manager.docker.find_container(service.container)
        if target is None:
            health = "container missing"
        else:
            check = manager.check_upstream(target, service.port)
            health = {True: "up", False: "unreachable", None: "unknown"}[check.reachable]
        cert = "-"
        if service.tls:
            cert = "missing" if not manager.nginx.cert_available(
                service.domain, service.tls_mode
            ) else (manager.certs.expiry(service.domain, service.tls_mode) or "ok")
        rows.append([service.name, service.url, service.upstream, health, cert])
    out.table(["name", "url", "upstream", "upstream state", "certificate"], rows)
    return 0


# ---------------------------------------------------------------------------
# logs / containers
# ---------------------------------------------------------------------------
def cmd_logs(args: argparse.Namespace) -> int:
    manager = _manager(args)
    container = manager.nginx.require_container()
    tail = str(int(args.tail))

    if args.name:
        service = manager.get(validate_service_name(args.name))
        kind = "error" if args.errors else "access"
        path = f"/var/log/nginx/{service.domain}.{kind}.log"
        command = ["tail", "-n", tail]
        if args.follow:
            command.append("-f")
        command.append(path)
        out.info(out.dim(f"--- {service.domain} ({kind}) ---"))
        _stream_exec(container, command)
        return 0

    if args.follow:
        for chunk in container.logs(stream=True, follow=True, tail=int(tail)):
            sys.stdout.write(chunk.decode("utf-8", "replace"))
            sys.stdout.flush()
    else:
        sys.stdout.write(container.logs(tail=int(tail)).decode("utf-8", "replace"))
    return 0


def _stream_exec(container, command: list[str]) -> None:
    try:
        _, stream = container.exec_run(command, stream=True, demux=False)
        for chunk in stream:
            sys.stdout.write(chunk.decode("utf-8", "replace"))
            sys.stdout.flush()
    except KeyboardInterrupt:
        print()


def cmd_containers(args: argparse.Namespace) -> int:
    manager = _manager(args)
    published = {s.container: s.name for s in manager.services()}
    rows = []
    for container in manager.docker.list_containers(all_states=args.all):
        ports = sorted(manager.docker.exposed_ports(container))
        rows.append(
            [
                container.name,
                container.status,
                ",".join(str(p) for p in ports[:6]) or "-",
                published.get(container.name, "-"),
            ]
        )
    if not rows:
        out.info("No containers found.")
        return 0
    out.table(["container", "state", "exposed ports", "published as"], sorted(rows))
    return 0


# ---------------------------------------------------------------------------
# certificates
# ---------------------------------------------------------------------------
def cmd_cert(args: argparse.Namespace) -> int:
    manager = _manager(args)

    if args.cert_command == "issue":
        service = manager.get(validate_service_name(args.name))
        mode = validate_tls_mode(args.tls or ("letsencrypt" if service.tls_mode == "none" else service.tls_mode))
        spec = ServiceSpec(
            name=service.name,
            container=service.container,
            port=service.port,
            domain=service.domain,
            tls_mode=mode,
            acme_email=validate_email(args.email or manager.settings.acme_email),
            cert_file=Path(args.cert_file) if args.cert_file else None,
            key_file=Path(args.key_file) if args.key_file else None,
        )
        manager.store.set_tls(service.name, mode, service.force_https)
        updated = manager.get(service.name)
        manager.nginx.invalidate_cert_cache()
        manager.prepare_certificate(updated, spec)
        manager.apply()
        out.info("")
        out.info(out.green(f"HTTPS enabled: {updated.url}"))
        return 0

    if args.cert_command == "renew":
        out.step("renewing certificates")
        out.info(manager.certs.renew_all())
        manager.nginx.invalidate_cert_cache()
        manager.apply()
        out.ok("certificates renewed and nginx reloaded")
        return 0

    # list
    rows = []
    for service in manager.services():
        if not service.tls:
            continue
        rows.append(
            [
                service.domain,
                service.tls_mode,
                manager.certs.expiry(service.domain, service.tls_mode) or "not found",
            ]
        )
    if not rows:
        out.info("No certificates configured.")
        return 0
    out.table(["domain", "mode", "expires"], rows)
    return 0


# ---------------------------------------------------------------------------
# argument parsing
# ---------------------------------------------------------------------------
def _subparser(common: argparse.ArgumentParser):
    """Parser class that gives every subcommand the shared global flags."""

    class _Parser(argparse.ArgumentParser):
        def __init__(self, **kwargs):
            kwargs.setdefault("parents", [common])
            super().__init__(**kwargs)

    return _Parser


def _bool_flag(parser: argparse.ArgumentParser, name: str, help_text: str) -> None:
    """--flag / --no-flag pair that stays None when the user says nothing."""
    group = parser.add_mutually_exclusive_group()
    dest = name.replace("-", "_")
    group.add_argument(f"--{name}", dest=dest, action="store_true", default=None, help=help_text)
    group.add_argument(f"--no-{name}", dest=dest, action="store_false", default=None)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="proxy",
        description="Publish Docker services through a shared Nginx reverse proxy.",
    )
    parser.add_argument("--version", action="version", version=f"proxy {__version__}")
    parser.add_argument("--home", help="project directory (default: the installation directory)")
    parser.add_argument("-y", "--yes", action="store_true", help="assume yes for every prompt")

    # The same global flags are accepted after the subcommand, which is where
    # people naturally type them. SUPPRESS keeps `proxy -y add` working too.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--home", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    common.add_argument(
        "-y", "--yes", action="store_true", default=argparse.SUPPRESS,
        help="assume yes for every prompt",
    )

    sub = parser.add_subparsers(dest="command", required=True, parser_class=_subparser(common))

    p = sub.add_parser("init", help="create the shared network and the local state")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("up", help="start the proxy (docker compose up -d)")
    p.set_defaults(func=cmd_up)

    p = sub.add_parser("down", help="stop the proxy")
    p.set_defaults(func=cmd_down)

    p = sub.add_parser("add", help="publish a service")
    p.add_argument("name", nargs="?", help="service name")
    p.add_argument("-c", "--container", help="target container name")
    p.add_argument("-p", "--port", help="port the container listens on")
    p.add_argument("-d", "--domain", help="public domain")
    p.add_argument("--path", help="path prefix (default: /)")
    p.add_argument("--strip-prefix", action="store_true", help="strip the prefix before proxying")
    _bool_flag(p, "websocket", "enable WebSocket support")
    _bool_flag(p, "https", "shortcut for --tls letsencrypt / --tls none")
    p.add_argument("--tls", choices=["none", "letsencrypt", "selfsigned", "custom"])
    p.add_argument("--email", help="e-mail used for Let's Encrypt registration")
    p.add_argument("--cert-file", help="certificate file (--tls custom)")
    p.add_argument("--key-file", help="private key file (--tls custom)")
    p.add_argument("--no-force-https", action="store_true", help="keep serving plain HTTP too")
    p.add_argument("--max-body-size", default="50m", help="client_max_body_size (default: 50m)")
    p.add_argument("--advanced", action="store_true", help="ask for the optional settings too")
    p.add_argument("--force", action="store_true", help="skip confirmations and health checks")
    p.set_defaults(func=cmd_add)

    for alias in ("list", "ls"):
        p = sub.add_parser(alias, help="list published services")
        p.set_defaults(func=cmd_list)

    p = sub.add_parser("show", help="show one service in detail")
    p.add_argument("name")
    p.add_argument("--config", action="store_true", help="also print the generated nginx config")
    p.set_defaults(func=cmd_show)

    for alias in ("remove", "rm"):
        p = sub.add_parser(alias, help="unpublish a service")
        p.add_argument("name", nargs="?")
        p.add_argument("--keep-network", action="store_true", help="do not disconnect the container")
        _bool_flag(p, "delete-cert", "delete the certificate as well")
        p.set_defaults(func=cmd_remove)

    p = sub.add_parser("reload", help="validate and reload nginx")
    p.set_defaults(func=cmd_reload)

    p = sub.add_parser("sync", help="regenerate every config file from the registry")
    p.set_defaults(func=cmd_sync)

    p = sub.add_parser("status", help="show the proxy and service health")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("logs", help="tail the proxy or per-service logs")
    p.add_argument("name", nargs="?", help="service name (default: the nginx container log)")
    p.add_argument("-f", "--follow", action="store_true")
    p.add_argument("-n", "--tail", default=100, help="number of lines (default: 100)")
    p.add_argument("--errors", action="store_true", help="show the error log instead of access")
    p.set_defaults(func=cmd_logs)

    p = sub.add_parser("containers", help="list Docker containers and their exposed ports")
    p.add_argument("-a", "--all", action="store_true", help="include stopped containers")
    p.set_defaults(func=cmd_containers)

    p = sub.add_parser("cert", help="manage certificates")
    cert_sub = p.add_subparsers(dest="cert_command", required=True)

    c = cert_sub.add_parser("issue", help="enable HTTPS for a published service")
    c.add_argument("name")
    c.add_argument("--tls", choices=["letsencrypt", "selfsigned", "custom"])
    c.add_argument("--email")
    c.add_argument("--cert-file")
    c.add_argument("--key-file")
    c.set_defaults(func=cmd_cert)

    c = cert_sub.add_parser("renew", help="renew every certificate and reload nginx")
    c.set_defaults(func=cmd_cert)

    c = cert_sub.add_parser("list", help="list certificates and expiry dates")
    c.set_defaults(func=cmd_cert)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except AbortError as exc:
        out.info(str(exc))
        return exc.exit_code
    except ProxyError as exc:
        out.error(str(exc))
        return exc.exit_code
    except KeyboardInterrupt:
        print()
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
