"""Orchestration layer: everything `proxy add` / `remove` / `sync` actually does.

The CLI module only parses arguments and prints; the rules live here.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .certs import CertificateManager
from .dockerops import Docker
from .errors import ProxyError
from .models import Service
from .nginx import ApplyResult, NginxManager
from .settings import Settings
from .store import Store

# Called with (level, message) so the CLI decides how to render progress.
Reporter = Callable[[str, str], None]


@dataclass
class ServiceSpec:
    name: str
    container: str
    port: int
    domain: str
    path_prefix: str = "/"
    strip_prefix: bool = False
    websocket: bool = False
    tls_mode: str = "none"
    force_https: bool = True
    max_body_size: str = "50m"
    acme_email: str = ""
    cert_file: Path | None = None
    key_file: Path | None = None


@dataclass
class UpstreamCheck:
    reachable: bool | None  # None: could not be verified
    exposed: bool
    detail: str


class ProxyManager:
    def __init__(self, settings: Settings, reporter: Reporter | None = None):
        self.settings = settings
        self.settings.ensure_layout()
        self.docker = Docker()
        self.store = Store(settings.db_path)
        self.nginx = NginxManager(settings, self.docker)
        self.certs = CertificateManager(settings, self.docker)
        self._report = reporter or (lambda level, message: None)

    def report(self, level: str, message: str) -> None:
        self._report(level, message)

    # ----------------------------------------------------------------- setup
    def init(self) -> None:
        self.settings.ensure_layout()
        if self.docker.network_exists(self.settings.network):
            self.report("ok", f"network '{self.settings.network}' already exists")
        else:
            self.docker.ensure_network(self.settings.network)
            self.report("ok", f"network '{self.settings.network}' created")
        env_file = self.settings.home / ".env"
        if not env_file.exists():
            example = self.settings.home / ".env.example"
            if example.is_file():
                env_file.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
                self.report("ok", "'.env' created from '.env.example'")

    # ----------------------------------------------------------------- checks
    def check_upstream(self, container: Any, port: int) -> UpstreamCheck:
        """Is `port` actually usable on this container, as seen by the proxy?"""
        exposed = port in self.docker.exposed_ports(container)
        reachable: bool | None = None
        detail = ""

        if self.nginx.is_running() and self.docker.is_connected(container, self.settings.network):
            reachable = self.docker.probe_tcp(self.nginx.container, container.name, port)
            if reachable is True:
                detail = f"{container.name}:{port} answered from the proxy network"
            elif reachable is False:
                detail = f"nothing is listening on {container.name}:{port}"
            else:
                detail = "reachability could not be probed from the proxy container"
        else:
            detail = "proxy not running: reachability not probed"

        if reachable is None and exposed:
            detail = f"port {port} is declared as exposed by the container"
        return UpstreamCheck(reachable=reachable, exposed=exposed, detail=detail)

    def verify_route(self, service: Service, attempts: int = 6, delay: float = 0.5) -> str | None:
        """Confirm the published route actually answers through the proxy.

        A graceful reload takes a moment to take over, so the check is retried
        for a few seconds before giving up.
        """
        if not self.nginx.is_running():
            return None
        for attempt in range(attempts):
            status = self.docker.probe_http(self.nginx.container, service.domain)
            if status:
                return status
            if attempt < attempts - 1:
                time.sleep(delay)
        return None

    def route_conflict(self, spec: ServiceSpec) -> Service | None:
        owner = self.store.route_owner(spec.domain, spec.path_prefix)
        if owner and owner.name != spec.name:
            return owner
        return None

    def domain_tls_mode(self, domain: str, exclude: str = "") -> str | None:
        """TLS mode already in force for a shared domain, if any."""
        for service in sorted(self.store.by_domain(domain), key=lambda s: s.created_at):
            if service.name != exclude and service.tls:
                return service.tls_mode
        return None

    # --------------------------------------------------------------- publish
    def attach(self, name: str) -> tuple[Any, bool]:
        """Look up a container and put it on the shared network.

        Returns (container, connected_now). `connected_now` tells the caller
        whether the network change is theirs to undo if they give up.
        """
        container = self.docker.get_container(name)
        if self.docker.is_connected(container, self.settings.network):
            return container, False
        self.docker.connect(container, self.settings.network)
        return container, True

    def detach(self, container: Any) -> None:
        self.docker.disconnect(container, self.settings.network)

    def publish(
        self, spec: ServiceSpec, *, connect: bool = True, attached: bool = False
    ) -> Service:
        """Register the service, generate the config and reload Nginx.

        `attached=True` means the caller already put the container on the shared
        network, so a failure here has to undo that too.
        """
        container = self.docker.get_container(spec.container)
        canonical = container.name

        if self.docker.container_state(container) != "running":
            self.report("warn", f"container '{canonical}' is not running")

        published = self.docker.published_ports(container)
        if published:
            bindings = ", ".join(sorted(f"{k} -> {v[0]}" for k, v in published.items()))
            self.report(
                "warn",
                f"'{canonical}' publishes ports directly on the host ({bindings}); "
                "with the proxy in place those bindings can be removed",
            )

        connected = attached
        if connect and not self.docker.is_connected(container, self.settings.network):
            connected = self.docker.connect(container, self.settings.network) or connected
            self.report("ok", f"'{canonical}' connected to network '{self.settings.network}'")
        elif not attached:
            self.report("ok", f"'{canonical}' already on network '{self.settings.network}'")

        record = Service(
            name=spec.name,
            container=canonical,
            port=spec.port,
            domain=spec.domain,
            path_prefix=spec.path_prefix,
            strip_prefix=spec.strip_prefix,
            websocket=spec.websocket,
            tls_mode=spec.tls_mode,
            force_https=spec.force_https,
            max_body_size=spec.max_body_size,
        )

        previous = self.store.get(spec.name)
        try:
            saved = self.store.upsert(record)
        except ProxyError:
            if connected:  # undo the network change we just made
                self.docker.disconnect(container, self.settings.network)
            raise

        try:
            self.prepare_certificate(saved, spec)
            result = self.apply()
        except ProxyError:
            self._rollback(previous, saved.name, container if connected else None)
            raise

        for warning in result.warnings:
            self.report("warn", warning)
        return saved

    def _rollback(self, previous: Service | None, name: str, container: Any | None) -> None:
        """Restore the registry (and the network) after a failed publish."""
        if previous is None:
            self.store.delete(name)
        else:
            self.store.upsert(previous)
        try:
            self.apply()
        except ProxyError as exc:
            self.report("warn", f"could not restore the configuration: {exc}")
        if container is not None:
            self.docker.disconnect(container, self.settings.network)

    def prepare_certificate(self, service: Service, spec: ServiceSpec) -> None:
        """Make a certificate available before the TLS server block is rendered."""
        if not service.tls:
            return
        if self.nginx.cert_available(service.domain, service.tls_mode):
            self.report("ok", f"certificate for {service.domain} already present")
            return

        if service.tls_mode == "custom":
            if not spec.cert_file or not spec.key_file:
                raise ProxyError("--tls custom requires --cert-file and --key-file")
            self.certs.install_custom(service.domain, spec.cert_file, spec.key_file)
            self.report("ok", f"certificate installed for {service.domain}")
        elif service.tls_mode == "selfsigned":
            self.certs.issue_self_signed(service.domain)
            self.report("ok", f"self-signed certificate generated for {service.domain}")
        elif service.tls_mode == "letsencrypt":
            # The HTTP server block (and the ACME location) must be live before
            # the challenge can be answered.
            self.apply()
            ip = self.certs.domain_resolves(service.domain)
            if ip is None:
                self.report(
                    "warn",
                    f"{service.domain} does not resolve in DNS; "
                    "the ACME challenge will fail unless it points to this server",
                )
            self.report("step", f"requesting a certificate for {service.domain}")
            self.certs.issue_letsencrypt(service.domain, spec.acme_email)
            self.report("ok", f"certificate issued for {service.domain}")

        self.nginx.invalidate_cert_cache()

    # ------------------------------------------------------------- unpublish
    def unpublish(
        self,
        name: str,
        *,
        disconnect: bool = True,
        delete_cert: bool = False,
    ) -> Service:
        service = self.store.get(name)
        if service is None:
            raise ProxyError(f"service '{name}' is not published")

        self.store.delete(name)
        result = self.apply()
        for warning in result.warnings:
            self.report("warn", warning)
        self.report("ok", "nginx configuration updated")

        # The container only leaves the shared network when nothing else needs it.
        remaining = self.store.by_container(service.container)
        if disconnect and not remaining:
            container = self.docker.find_container(service.container)
            if container is not None and self.docker.disconnect(container, self.settings.network):
                self.report(
                    "ok",
                    f"'{service.container}' disconnected from '{self.settings.network}'",
                )
        elif remaining:
            others = ", ".join(s.name for s in remaining)
            self.report(
                "ok",
                f"'{service.container}' kept on the network (still used by: {others})",
            )

        if delete_cert and service.tls and not self.store.by_domain(service.domain):
            if service.tls_mode == "letsencrypt":
                if self.certs.revoke_and_delete(service.domain):
                    self.report("ok", f"certificate for {service.domain} removed")
                else:
                    self.report("warn", f"could not remove the certificate for {service.domain}")
            elif self.certs.remove_local(service.domain):
                self.report("ok", f"certificate for {service.domain} removed")

        return service

    # ------------------------------------------------------------------ misc
    def apply(self, *, reload: bool = True) -> ApplyResult:
        return self.nginx.apply(self.store.all(), reload=reload)

    def services(self) -> list[Service]:
        return self.store.all()

    def get(self, name: str) -> Service:
        service = self.store.get(name)
        if service is None:
            raise ProxyError(f"service '{name}' is not published")
        return service

    def close(self) -> None:
        self.store.close()
