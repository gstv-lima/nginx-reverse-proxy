"""Nginx configuration rendering.

Pure string generation: no Docker, no filesystem. Every value interpolated here
has already been through `validators`, so a generated file can never contain
user-controlled Nginx directives.

One file is produced per domain. Services sharing a domain (different path
prefixes) become sibling `location` blocks in the same server.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from .models import Service
from .validators import upstream_variable

HEADER = """\
# ---------------------------------------------------------------------------
# GENERATED FILE - DO NOT EDIT
#
# Managed by the `proxy` CLI. Any manual change is lost on the next
# `proxy add` / `proxy remove` / `proxy sync`.
#
# Domain:   {domain}
# Services: {services}
# ---------------------------------------------------------------------------
"""


def _location_block(service: Service, indent: str = "    ") -> str:
    var = upstream_variable(service.name)
    prefix = service.path_prefix
    lines: list[str] = []

    # `/app` -> `/app/` so that the prefix location always matches.
    if prefix != "/":
        bare = prefix.rstrip("/")
        lines.append(f"{indent}# {service.name}")
        lines.append(f"{indent}location = {bare} {{")
        lines.append(f"{indent}    return 301 {prefix}$is_args$args;")
        lines.append(f"{indent}}}")
        lines.append("")
    else:
        lines.append(f"{indent}# {service.name}")

    lines.append(f"{indent}location {prefix} {{")
    # The upstream goes through a variable so that Nginx starts and reloads even
    # when the target container is stopped; the name is re-resolved by Docker
    # DNS on every request window.
    lines.append(f'{indent}    set ${var} "{service.upstream}";')

    if service.strip_prefix and prefix != "/":
        pattern = re.escape(prefix.rstrip("/"))
        lines.append(f"{indent}    rewrite ^{pattern}/?(.*)$ /$1 break;")

    lines.append(f"{indent}    proxy_pass http://${var};")
    lines.append(f"{indent}    include /etc/nginx/snippets/proxy-headers.conf;")

    if service.websocket:
        # Long-lived upgraded connections: no buffering, generous timeouts.
        lines.append(f"{indent}    include /etc/nginx/snippets/websocket.conf;")
        lines.append(f"{indent}    proxy_read_timeout 3600s;")
        lines.append(f"{indent}    proxy_send_timeout 3600s;")
        lines.append(f"{indent}    proxy_buffering    off;")
    else:
        lines.append(f'{indent}    proxy_set_header Connection "";')
        lines.append(f"{indent}    proxy_read_timeout 60s;")
        lines.append(f"{indent}    proxy_send_timeout 60s;")
        lines.append(f"{indent}    proxy_buffering    on;")

    lines.append(f"{indent}    client_max_body_size {service.max_body_size};")
    lines.append(f"{indent}}}")
    return "\n".join(lines)


def _locations(services: Iterable[Service], indent: str = "    ") -> str:
    # Longest prefix first: purely cosmetic (Nginx already picks the longest
    # prefix match), but it makes the generated file easier to read.
    ordered = sorted(services, key=lambda s: (-len(s.path_prefix), s.name))
    return "\n\n".join(_location_block(s, indent) for s in ordered)


def render_domain(
    domain: str,
    services: list[Service],
    *,
    tls_enabled: bool,
    force_https: bool,
    cert_path: str = "",
    key_path: str = "",
) -> str:
    """Render the complete configuration for one domain."""
    names = ", ".join(sorted(s.name for s in services))
    out = [HEADER.format(domain=domain, services=names or "-")]

    access_log = f"/var/log/nginx/{domain}.access.log main"
    error_log = f"/var/log/nginx/{domain}.error.log warn"

    if tls_enabled and force_https:
        # Port 80 only answers the ACME challenge and redirects everything else.
        out.append(
            f"""\
server {{
    listen      80;
    listen      [::]:80;
    server_name {domain};

    include /etc/nginx/snippets/acme-challenge.conf;

    location / {{
        return 301 https://$host$request_uri;
    }}
}}
"""
        )
    else:
        out.append(
            f"""\
server {{
    listen      80;
    listen      [::]:80;
    server_name {domain};

    access_log  {access_log};
    error_log   {error_log};

    include /etc/nginx/snippets/acme-challenge.conf;

{_locations(services)}
}}
"""
        )

    if tls_enabled:
        out.append(
            f"""\
server {{
    listen      443 ssl;
    listen      [::]:443 ssl;
    http2       on;
    server_name {domain};

    ssl_certificate     {cert_path};
    ssl_certificate_key {key_path};
    include /etc/nginx/snippets/tls.conf;

    access_log  {access_log};
    error_log   {error_log};

    include /etc/nginx/snippets/acme-challenge.conf;

{_locations(services)}
}}
"""
        )

    return "\n".join(out)
