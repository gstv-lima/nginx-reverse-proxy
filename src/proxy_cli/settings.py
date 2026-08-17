"""Runtime settings and filesystem layout.

Settings come from the `.env` file at the project root (the same file Docker
Compose reads) and can be overridden by real environment variables, so the CLI
and the stack can never drift apart on names or paths.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

# src/proxy_cli/settings.py -> project root
DEFAULT_HOME = Path(__file__).resolve().parents[2]


def _read_env_file(path: Path) -> dict[str, str]:
    """Parse a minimal KEY=VALUE env file. Unknown syntax is ignored."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            values[key] = value
    return values


@dataclass(frozen=True)
class Settings:
    home: Path
    network: str
    nginx_container: str
    nginx_image: str
    certbot_image: str
    acme_email: str
    acme_staging: bool
    http_port: int
    https_port: int

    # ----------------------------------------------------------------- paths
    @property
    def display_home(self) -> Path:
        """`home` as the user knows it.

        The CLI runs inside its own container (see Dockerfile), so `home` is
        normally a container-internal path like `/app`. PROXY_HOST_DIR carries
        the real host-side path the launcher script was invoked from, which is
        what user-facing messages should show instead.
        """
        host_dir = os.environ.get("PROXY_HOST_DIR")
        return Path(host_dir) if host_dir else self.home

    @property
    def nginx_dir(self) -> Path:
        return self.home / "nginx"

    @property
    def sites_dir(self) -> Path:
        return self.nginx_dir / "sites"

    @property
    def logs_dir(self) -> Path:
        return self.nginx_dir / "logs"

    @property
    def data_dir(self) -> Path:
        return self.home / "data"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "proxy.db"

    @property
    def certs_dir(self) -> Path:
        """Self-signed and user-provided certificates (host side)."""
        return self.home / "certs"

    @property
    def letsencrypt_dir(self) -> Path:
        return self.home / "letsencrypt"

    @property
    def acme_webroot(self) -> Path:
        return self.home / "acme-webroot"

    @property
    def compose_file(self) -> Path:
        return self.home / "docker-compose.yml"

    # ------------------------------------------------- container-side paths
    def container_cert_paths(self, domain: str, tls_mode: str) -> tuple[str, str]:
        """Certificate/key paths as seen from inside the Nginx container."""
        if tls_mode == "letsencrypt":
            base = f"/etc/letsencrypt/live/{domain}"
        else:
            base = f"/etc/nginx/certs/{domain}"
        return f"{base}/fullchain.pem", f"{base}/privkey.pem"

    def host_cert_dir(self, domain: str, tls_mode: str) -> Path:
        if tls_mode == "letsencrypt":
            return self.letsencrypt_dir / "live" / domain
        return self.certs_dir / domain

    def ensure_layout(self) -> None:
        for directory in (
            self.sites_dir,
            self.logs_dir,
            self.data_dir,
            self.certs_dir,
            self.letsencrypt_dir,
            self.acme_webroot,
        ):
            directory.mkdir(parents=True, exist_ok=True)


def _get(env: dict[str, str], key: str, default: str) -> str:
    """Real environment wins over `.env`, `.env` wins over the default."""
    return os.environ.get(key) or env.get(key) or default


def load_settings(home: Path | None = None) -> Settings:
    home = Path(os.environ.get("PROXY_HOME", home or DEFAULT_HOME)).resolve()
    env = _read_env_file(home / ".env")

    def _port(key: str, default: str) -> int:
        raw = _get(env, key, default)
        try:
            return int(raw)
        except ValueError:
            return int(default)

    return Settings(
        home=home,
        network=_get(env, "PROXY_NETWORK", "proxy"),
        nginx_container=_get(env, "NGINX_CONTAINER", "reverse-proxy-nginx"),
        nginx_image=_get(env, "NGINX_IMAGE", "nginx:stable-alpine"),
        certbot_image=_get(env, "CERTBOT_IMAGE", "certbot/certbot:latest"),
        acme_email=_get(env, "ACME_EMAIL", ""),
        acme_staging=_get(env, "ACME_STAGING", "0") in ("1", "true", "yes", "on"),
        http_port=_port("HTTP_PORT", "80"),
        https_port=_port("HTTPS_PORT", "443"),
    )
