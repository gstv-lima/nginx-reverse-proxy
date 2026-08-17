"""Generation, validation and hot reload of the Nginx configuration.

The whole `nginx/sites` directory is regenerated from the database on every
change. Before anything is applied, the directory is snapshotted in memory; if
`nginx -t` rejects the result, the snapshot is restored, so a failed operation
can never leave the proxy in a broken state.
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .dockerops import Docker
from .errors import NginxError
from .models import Service
from .settings import Settings
from .templates import render_domain


@dataclass
class ApplyResult:
    written: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    reloaded: bool = False
    warnings: list[str] = field(default_factory=list)


class NginxManager:
    def __init__(self, settings: Settings, docker: Docker):
        self.settings = settings
        self.docker = docker
        self._container: Any | None = None
        self._cert_cache: dict[str, bool] = {}

    # ------------------------------------------------------------- container
    @property
    def container(self) -> Any | None:
        if self._container is None:
            self._container = self.docker.find_container(self.settings.nginx_container)
        return self._container

    def require_container(self) -> Any:
        container = self.container
        if container is None:
            raise NginxError(
                f"the Nginx container '{self.settings.nginx_container}' does not exist.\n"
                "  start the proxy with: proxy up"
            )
        if self.docker.container_state(container) != "running":
            raise NginxError(
                f"the Nginx container '{self.settings.nginx_container}' is not running.\n"
                "  start it with: proxy up"
            )
        return container

    def is_running(self) -> bool:
        container = self.container
        return container is not None and self.docker.container_state(container) == "running"

    # ---------------------------------------------------------- certificates
    def cert_available(self, domain: str, tls_mode: str) -> bool:
        """Whether Nginx can actually read a certificate for this domain.

        Checked from inside the container, because Let's Encrypt directories are
        root-owned and usually unreadable by the user running the CLI.
        """
        cache_key = f"{tls_mode}:{domain}"
        if cache_key in self._cert_cache:
            return self._cert_cache[cache_key]

        cert_path, key_path = self.settings.container_cert_paths(domain, tls_mode)
        available = False
        if self.is_running():
            command = f"test -r {shlex.quote(cert_path)} && test -r {shlex.quote(key_path)}"
            available = self.docker.exec(self.container, ["/bin/sh", "-c", command]).ok
        else:
            host_dir = self.settings.host_cert_dir(domain, tls_mode)
            try:
                available = (host_dir / "fullchain.pem").is_file() and (
                    host_dir / "privkey.pem"
                ).is_file()
            except PermissionError:
                available = False

        self._cert_cache[cache_key] = available
        return available

    def invalidate_cert_cache(self) -> None:
        self._cert_cache.clear()

    # ------------------------------------------------------------- rendering
    def render_all(self, services: list[Service]) -> tuple[dict[str, str], list[str]]:
        """Render every domain. Returns (filename -> content, warnings)."""
        warnings: list[str] = []
        by_domain: dict[str, list[Service]] = {}
        for service in services:
            by_domain.setdefault(service.domain, []).append(service)

        files: dict[str, str] = {}
        for domain, group in sorted(by_domain.items()):
            # TLS is a property of the domain, not of a single location: the
            # oldest service holding a certificate defines it for the group.
            tls_owner = next(
                (s for s in sorted(group, key=lambda s: s.created_at) if s.tls), None
            )
            tls_enabled = False
            cert_path = key_path = ""
            force_https = True

            if tls_owner is not None:
                if self.cert_available(domain, tls_owner.tls_mode):
                    tls_enabled = True
                    force_https = tls_owner.force_https
                    cert_path, key_path = self.settings.container_cert_paths(
                        domain, tls_owner.tls_mode
                    )
                else:
                    warnings.append(
                        f"{domain}: no readable certificate yet "
                        f"({tls_owner.tls_mode}); serving over HTTP until it is "
                        f"issued. Run: proxy cert issue {tls_owner.name}"
                    )

            files[f"{domain}.conf"] = render_domain(
                domain,
                group,
                tls_enabled=tls_enabled,
                force_https=force_https,
                cert_path=cert_path,
                key_path=key_path,
            )
        return files, warnings

    # --------------------------------------------------------------- applying
    def _snapshot(self) -> dict[str, str]:
        sites = self.settings.sites_dir
        sites.mkdir(parents=True, exist_ok=True)
        return {p.name: p.read_text(encoding="utf-8") for p in sites.glob("*.conf")}

    def _restore(self, snapshot: dict[str, str]) -> None:
        sites = self.settings.sites_dir
        for path in sites.glob("*.conf"):
            path.unlink()
        for name, content in snapshot.items():
            (sites / name).write_text(content, encoding="utf-8")

    @staticmethod
    def _write(path: Path, content: str) -> None:
        """Write atomically so Nginx never sees a half-written file."""
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(content, encoding="utf-8")
        tmp.replace(path)

    def apply(self, services: list[Service], *, reload: bool = True) -> ApplyResult:
        result = ApplyResult()
        desired, warnings = self.render_all(services)
        result.warnings.extend(warnings)

        snapshot = self._snapshot()
        sites = self.settings.sites_dir

        for name, content in desired.items():
            if snapshot.get(name) != content:
                self._write(sites / name, content)
                result.written.append(name)
        for name in snapshot:
            if name not in desired:
                (sites / name).unlink(missing_ok=True)
                result.removed.append(name)

        if not result.written and not result.removed:
            return result  # nothing changed: no reason to touch a live Nginx

        if not self.is_running():
            result.warnings.append(
                "Nginx is not running: configuration written but not validated. "
                "Start it with: proxy up"
            )
            return result

        test = self.test()
        if not test.ok:
            self._restore(snapshot)
            raise NginxError(
                "the generated configuration was rejected by Nginx; "
                "the previous configuration was restored.\n\n" + _indent(test.output)
            )

        if reload:
            self.reload()
            result.reloaded = True
        return result

    # -------------------------------------------------------- test / reload
    def test(self) -> Any:
        container = self.require_container()
        return self.docker.exec(container, ["nginx", "-t"])

    def reload(self) -> None:
        """Graceful reload: existing connections are served by the old workers."""
        container = self.require_container()
        test = self.docker.exec(container, ["nginx", "-t"])
        if not test.ok:
            raise NginxError(
                "refusing to reload: current configuration is invalid.\n\n"
                + _indent(test.output)
            )
        result = self.docker.exec(container, ["nginx", "-s", "reload"])
        if not result.ok:
            raise NginxError("reload failed.\n\n" + _indent(result.output))


def _indent(text: str, prefix: str = "  ") -> str:
    return "\n".join(prefix + line for line in text.splitlines())
