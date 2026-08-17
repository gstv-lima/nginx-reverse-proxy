"""Transaction behaviour of the config generator, with Docker stubbed out."""

import pytest

from proxy_cli.dockerops import ExecResult
from proxy_cli.errors import NginxError
from proxy_cli.models import Service
from proxy_cli.nginx import NginxManager
from proxy_cli.settings import Settings


class FakeContainer:
    name = "reverse-proxy-nginx"


class FakeDocker:
    """Minimal stand-in: a valid/invalid `nginx -t` and a running container."""

    def __init__(self, config_valid=True, running=True):
        self.config_valid = config_valid
        self.running = running
        self.commands: list[list[str]] = []

    def find_container(self, name):
        return FakeContainer() if self.running else None

    def container_state(self, container):
        return "running" if self.running else "exited"

    def exec(self, container, cmd, workdir=None):
        self.commands.append(cmd)
        if cmd[:2] == ["nginx", "-t"]:
            if self.config_valid:
                return ExecResult(0, "", "syntax is ok\ntest is successful\n")
            return ExecResult(1, "", "nginx: [emerg] boom\n")
        if cmd[:1] == ["/bin/sh"]:  # certificate readability probe
            return ExecResult(0, "", "")
        return ExecResult(0, "", "")


@pytest.fixture()
def settings(tmp_path):
    instance = Settings(
        home=tmp_path,
        network="proxy",
        nginx_container="reverse-proxy-nginx",
        nginx_image="nginx:stable-alpine",
        certbot_image="certbot/certbot:latest",
        acme_email="",
        acme_staging=False,
        http_port=80,
        https_port=443,
    )
    instance.ensure_layout()
    return instance


def service(name="projeto-a", **overrides) -> Service:
    base = dict(
        name=name,
        container=f"{name}-frontend",
        port=5050,
        domain=f"{name}.example.com",
        created_at="2026-01-01T00:00:00+00:00",
    )
    base.update(overrides)
    return Service(**base)


def test_apply_writes_one_file_per_domain_and_reloads(settings):
    docker = FakeDocker()
    manager = NginxManager(settings, docker)

    result = manager.apply([service("projeto-a"), service("projeto-b")])

    assert sorted(result.written) == ["projeto-a.example.com.conf", "projeto-b.example.com.conf"]
    assert result.reloaded is True
    assert ["nginx", "-s", "reload"] in docker.commands
    assert (settings.sites_dir / "projeto-a.example.com.conf").is_file()


def test_apply_is_idempotent(settings):
    docker = FakeDocker()
    manager = NginxManager(settings, docker)
    manager.apply([service()])
    docker.commands.clear()

    result = manager.apply([service()])

    assert result.written == [] and result.removed == []
    assert result.reloaded is False
    assert docker.commands == []  # a no-op must never touch a live Nginx


def test_removed_service_removes_its_file(settings):
    docker = FakeDocker()
    manager = NginxManager(settings, docker)
    manager.apply([service("projeto-a"), service("projeto-b")])

    result = manager.apply([service("projeto-a")])

    assert result.removed == ["projeto-b.example.com.conf"]
    assert not (settings.sites_dir / "projeto-b.example.com.conf").exists()


def test_invalid_config_is_rolled_back(settings):
    docker = FakeDocker()
    manager = NginxManager(settings, docker)
    manager.apply([service("projeto-a")])
    before = (settings.sites_dir / "projeto-a.example.com.conf").read_text()
    docker.commands.clear()

    docker.config_valid = False
    with pytest.raises(NginxError, match="rejected"):
        manager.apply([service("projeto-a"), service("projeto-b")])

    # The working configuration is exactly as it was, and nothing was reloaded.
    assert (settings.sites_dir / "projeto-a.example.com.conf").read_text() == before
    assert not (settings.sites_dir / "projeto-b.example.com.conf").exists()
    assert ["nginx", "-s", "reload"] not in docker.commands


def test_missing_certificate_falls_back_to_http_with_a_warning(settings):
    docker = FakeDocker(running=False)  # cert probe falls back to the host
    manager = NginxManager(settings, docker)

    result = manager.apply([service(tls_mode="letsencrypt")])

    config = (settings.sites_dir / "projeto-a.example.com.conf").read_text()
    assert "listen      443 ssl;" not in config
    assert any("no readable certificate" in w for w in result.warnings)


def test_certificate_present_enables_the_tls_block(settings):
    (settings.certs_dir / "projeto-a.example.com").mkdir(parents=True)
    (settings.certs_dir / "projeto-a.example.com" / "fullchain.pem").write_text("x")
    (settings.certs_dir / "projeto-a.example.com" / "privkey.pem").write_text("x")
    manager = NginxManager(settings, FakeDocker(running=False))

    manager.apply([service(tls_mode="selfsigned")])

    config = (settings.sites_dir / "projeto-a.example.com.conf").read_text()
    assert "listen      443 ssl;" in config
    assert "/etc/nginx/certs/projeto-a.example.com/fullchain.pem" in config


def test_reload_refuses_when_the_current_config_is_invalid(settings):
    manager = NginxManager(settings, FakeDocker(config_valid=False))
    with pytest.raises(NginxError, match="refusing to reload"):
        manager.reload()
