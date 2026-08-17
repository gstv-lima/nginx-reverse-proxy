"""Certificate handling: Let's Encrypt (HTTP-01), self-signed and custom certs.

Let's Encrypt runs as a throwaway `certbot` container sharing the ACME webroot
with Nginx, so issuance and renewal never require stopping the proxy.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
from pathlib import Path

from .dockerops import Docker
from .errors import CertificateError
from .settings import Settings
from .validators import validate_domain, validate_email


class CertificateManager:
    def __init__(self, settings: Settings, docker: Docker):
        self.settings = settings
        self.docker = docker
        self._expiry_cache: dict[str, str | None] = {}

    # ---------------------------------------------------------------- checks
    @staticmethod
    def domain_resolves(domain: str) -> str | None:
        """Best-effort DNS check. Returns an IP, or None if it does not resolve."""
        try:
            return socket.getaddrinfo(domain, None, socket.AF_INET)[0][4][0]
        except (socket.gaierror, IndexError, OSError):
            return None

    # -------------------------------------------------------- let's encrypt
    def _certbot_volumes(self) -> dict[str, dict[str, str]]:
        return {
            str(self.settings.letsencrypt_dir): {"bind": "/etc/letsencrypt", "mode": "rw"},
            str(self.settings.acme_webroot): {"bind": "/var/www/certbot", "mode": "rw"},
        }

    def issue_letsencrypt(self, domain: str, email: str = "", staging: bool | None = None) -> str:
        """Issue (or renew) a certificate through the HTTP-01 challenge."""
        domain = validate_domain(domain)
        email = validate_email(email or self.settings.acme_email)
        staging = self.settings.acme_staging if staging is None else staging

        self.settings.acme_webroot.mkdir(parents=True, exist_ok=True)
        self.settings.letsencrypt_dir.mkdir(parents=True, exist_ok=True)

        command = [
            "certonly",
            "--webroot",
            "--webroot-path", "/var/www/certbot",
            "-d", domain,
            "--agree-tos",
            "--no-eff-email",
            "--non-interactive",
            "--keep-until-expiring",
        ]
        command += ["--email", email] if email else ["--register-unsafely-without-email"]
        if staging:
            command.append("--staging")

        result = self.docker.run_once(
            self.settings.certbot_image,
            command,
            volumes=self._certbot_volumes(),
            network=self.settings.network,
        )
        if result.exit_code != 0:
            raise CertificateError(
                f"certbot could not issue a certificate for {domain}.\n\n"
                + _indent(result.output)
                + "\n\n  Common causes: the domain does not point to this server, "
                "port 80 is not reachable from the internet, or a rate limit was hit "
                "(try ACME_STAGING=1 while testing)."
            )
        return f"/etc/letsencrypt/live/{domain}"

    def renew_all(self) -> str:
        result = self.docker.run_once(
            self.settings.certbot_image,
            ["renew", "--webroot", "--webroot-path", "/var/www/certbot", "--non-interactive"],
            volumes=self._certbot_volumes(),
            network=self.settings.network,
        )
        if result.exit_code != 0:
            raise CertificateError("certificate renewal failed.\n\n" + _indent(result.output))
        return result.output

    def revoke_and_delete(self, domain: str) -> bool:
        """Remove a Let's Encrypt certificate. Failures are not fatal."""
        domain = validate_domain(domain)
        result = self.docker.run_once(
            self.settings.certbot_image,
            ["delete", "--cert-name", domain, "--non-interactive"],
            volumes=self._certbot_volumes(),
            network=self.settings.network,
        )
        return result.exit_code == 0

    # ---------------------------------------------------------- self-signed
    def issue_self_signed(self, domain: str, days: int = 825) -> Path:
        """Local certificate for development or for a private/internal domain."""
        domain = validate_domain(domain)
        openssl = shutil.which("openssl")
        if not openssl:
            raise CertificateError(
                "openssl was not found on the host; it is required for self-signed "
                "certificates. Use --tls letsencrypt or --tls custom instead."
            )
        target = self.settings.certs_dir / domain
        target.mkdir(parents=True, exist_ok=True)
        cmd = [
            openssl, "req", "-x509", "-nodes",
            "-newkey", "rsa:2048",
            "-days", str(int(days)),
            "-keyout", str(target / "privkey.pem"),
            "-out", str(target / "fullchain.pem"),
            "-subj", f"/CN={domain}",
            "-addext", f"subjectAltName=DNS:{domain}",
        ]
        completed = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if completed.returncode != 0:
            raise CertificateError(
                "could not generate a self-signed certificate.\n\n"
                + _indent(completed.stderr.strip())
            )
        (target / "privkey.pem").chmod(0o600)
        return target

    # -------------------------------------------------------------- custom
    def install_custom(self, domain: str, cert_file: Path, key_file: Path) -> Path:
        domain = validate_domain(domain)
        cert_file, key_file = Path(cert_file).expanduser(), Path(key_file).expanduser()
        for path in (cert_file, key_file):
            if not path.is_file():
                raise CertificateError(f"file not found: {path}")
        target = self.settings.certs_dir / domain
        target.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(cert_file, target / "fullchain.pem")
        shutil.copyfile(key_file, target / "privkey.pem")
        (target / "privkey.pem").chmod(0o600)
        return target

    def remove_local(self, domain: str) -> bool:
        domain = validate_domain(domain)
        target = self.settings.certs_dir / domain
        if target.is_dir():
            shutil.rmtree(target)
            return True
        return False

    # --------------------------------------------------------------- status
    def expiry(self, domain: str, tls_mode: str) -> str | None:
        """Certificate expiry date, or None when it cannot be determined.

        Local certificates are read with the host `openssl`; Let's Encrypt files
        are root-owned, so `certbot certificates` is asked instead (the result is
        cached, since that starts a container).
        """
        domain = validate_domain(domain)
        cache_key = f"{tls_mode}:{domain}"
        if cache_key in self._expiry_cache:
            return self._expiry_cache[cache_key]

        expiry = self._expiry_from_host(domain, tls_mode)
        if expiry is None and tls_mode == "letsencrypt":
            expiry = self._expiry_from_certbot(domain)
        self._expiry_cache[cache_key] = expiry
        return expiry

    def _expiry_from_host(self, domain: str, tls_mode: str) -> str | None:
        cert_file = self.settings.host_cert_dir(domain, tls_mode) / "fullchain.pem"
        openssl = shutil.which("openssl")
        if not openssl:
            return None
        try:
            readable = cert_file.is_file() and os.access(cert_file, os.R_OK)
        except OSError:
            return None
        if not readable:
            return None
        completed = subprocess.run(
            [openssl, "x509", "-enddate", "-noout", "-in", str(cert_file)],
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode != 0 or "notAfter=" not in completed.stdout:
            return None
        return completed.stdout.split("notAfter=", 1)[1].strip()

    def _expiry_from_certbot(self, domain: str) -> str | None:
        result = self.docker.run_once(
            self.settings.certbot_image,
            ["certificates", "--cert-name", domain],
            volumes=self._certbot_volumes(),
        )
        for line in result.output.splitlines():
            if "Expiry Date:" in line:
                return line.split("Expiry Date:", 1)[1].strip()
        return None


def _indent(text: str, prefix: str = "  ") -> str:
    return "\n".join(prefix + line for line in text.splitlines())
