from proxy_cli.models import Service
from proxy_cli.templates import render_domain


def service(**overrides) -> Service:
    base = dict(
        name="projeto-a",
        container="projeto-a-frontend",
        port=5050,
        domain="projeto-a.example.com",
    )
    base.update(overrides)
    return Service(**base)


def test_plain_http_service():
    config = render_domain(
        "projeto-a.example.com", [service()], tls_enabled=False, force_https=False
    )
    assert "server_name projeto-a.example.com;" in config
    assert 'set $upstream_projeto_a "projeto-a-frontend:5050";' in config
    assert "proxy_pass http://$upstream_projeto_a;" in config
    assert "listen      443 ssl;" not in config
    # Without WebSocket the upgrade headers must not be forwarded.
    assert "websocket.conf" not in config
    assert 'proxy_set_header Connection "";' in config


def test_websocket_service_includes_upgrade_snippet():
    config = render_domain(
        "projeto-a.example.com",
        [service(websocket=True)],
        tls_enabled=False,
        force_https=False,
    )
    assert "include /etc/nginx/snippets/websocket.conf;" in config
    assert "proxy_read_timeout 3600s;" in config
    # Exactly one timeout directive per location, or nginx -t fails.
    assert config.count("proxy_read_timeout") == 1


def test_tls_service_redirects_http_and_serves_https():
    config = render_domain(
        "projeto-a.example.com",
        [service(tls_mode="letsencrypt")],
        tls_enabled=True,
        force_https=True,
        cert_path="/etc/letsencrypt/live/projeto-a.example.com/fullchain.pem",
        key_path="/etc/letsencrypt/live/projeto-a.example.com/privkey.pem",
    )
    assert "return 301 https://$host$request_uri;" in config
    assert "listen      443 ssl;" in config
    assert "http2       on;" in config
    assert "ssl_certificate     /etc/letsencrypt/live/projeto-a.example.com/fullchain.pem;" in config
    # The ACME challenge stays reachable over plain HTTP for renewals.
    assert config.count("acme-challenge.conf") == 2


def test_tls_without_force_https_keeps_serving_http():
    config = render_domain(
        "projeto-a.example.com",
        [service(tls_mode="selfsigned", force_https=False)],
        tls_enabled=True,
        force_https=False,
        cert_path="/etc/nginx/certs/projeto-a.example.com/fullchain.pem",
        key_path="/etc/nginx/certs/projeto-a.example.com/privkey.pem",
    )
    assert "return 301 https://" not in config
    assert config.count("proxy_pass http://$upstream_projeto_a;") == 2  # http + https


def test_path_prefix_creates_its_own_location_and_redirect():
    config = render_domain(
        "example.com",
        [service(name="api", path_prefix="/api/")],
        tls_enabled=False,
        force_https=False,
    )
    assert "location = /api {" in config
    assert "return 301 /api/$is_args$args;" in config
    assert "location /api/ {" in config
    assert "rewrite" not in config  # prefix preserved by default


def test_strip_prefix_rewrites_the_uri():
    config = render_domain(
        "example.com",
        [service(name="api", path_prefix="/api/", strip_prefix=True)],
        tls_enabled=False,
        force_https=False,
    )
    assert "rewrite ^/api/?(.*)$ /$1 break;" in config


def test_several_services_share_one_server_block():
    services = [
        service(name="site", path_prefix="/"),
        service(name="api", path_prefix="/api/", port=8080),
    ]
    config = render_domain("example.com", services, tls_enabled=False, force_https=False)
    assert config.count("server {") == 1
    assert "location / {" in config
    assert "location /api/ {" in config
    # Longest prefix first keeps the file readable.
    assert config.index("location /api/ {") < config.index("location / {")


def test_generated_file_carries_the_do_not_edit_banner():
    config = render_domain("example.com", [service()], tls_enabled=False, force_https=False)
    assert "GENERATED FILE - DO NOT EDIT" in config
