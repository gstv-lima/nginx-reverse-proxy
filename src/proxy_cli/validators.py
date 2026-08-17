"""Input validation.

Every value that reaches an Nginx configuration file, a Docker API call or a
filesystem path goes through this module first. The rules are allow-lists: a
value is rejected unless it matches a strict pattern, which is what keeps
config injection (`}` / `;` / newlines inside a generated file) and command
injection out of reach.
"""

from __future__ import annotations

import re

from .errors import ValidationError

SERVICE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")
CONTAINER_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
DOMAIN_LABEL_RE = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")
PATH_PREFIX_RE = re.compile(r"^/[A-Za-z0-9._~/-]*$")
SIZE_RE = re.compile(r"^\d{1,6}[kKmMgG]?$")

RESERVED_NAMES = {"default", "all", "none", "nginx", "proxy"}


def validate_service_name(value: str) -> str:
    name = (value or "").strip().lower()
    if not SERVICE_NAME_RE.match(name):
        raise ValidationError(
            f"invalid service name: {value!r}\n"
            "  use lowercase letters, digits, '.', '-' or '_' (max 63 chars)"
        )
    if name in RESERVED_NAMES:
        raise ValidationError(f"'{name}' is a reserved name")
    return name


def validate_container_name(value: str) -> str:
    name = (value or "").strip()
    if name.startswith("/"):  # docker inspect returns names with a leading '/'
        name = name[1:]
    if not CONTAINER_NAME_RE.match(name):
        raise ValidationError(
            f"invalid container name: {value!r}\n"
            "  a Docker container name matches [a-zA-Z0-9][a-zA-Z0-9_.-]*"
        )
    return name


def validate_domain(value: str) -> str:
    domain = (value or "").strip().lower().rstrip(".")
    if not domain:
        raise ValidationError("domain must not be empty")
    if len(domain) > 253:
        raise ValidationError("domain is longer than 253 characters")
    if domain.startswith("*"):
        raise ValidationError(
            "wildcard domains are not supported: they require a DNS-01 challenge "
            "and would let a single entry capture unpublished subdomains"
        )
    labels = domain.split(".")
    for label in labels:
        if not DOMAIN_LABEL_RE.match(label):
            raise ValidationError(
                f"invalid domain: {value!r}\n"
                f"  bad label {label!r}: letters, digits and '-' only, "
                "not starting or ending with '-'"
            )
    if labels[-1].isdigit():
        raise ValidationError(
            f"invalid domain: {value!r}\n  an IP address is not a valid server name"
        )
    return domain


def validate_port(value: object) -> int:
    try:
        port = int(str(value).strip())
    except (TypeError, ValueError):
        raise ValidationError(f"invalid port: {value!r}") from None
    if not 1 <= port <= 65535:
        raise ValidationError(f"port out of range (1-65535): {port}")
    return port


def validate_path_prefix(value: str | None) -> str:
    prefix = (value or "/").strip()
    if not prefix.startswith("/"):
        prefix = "/" + prefix
    if not PATH_PREFIX_RE.match(prefix):
        raise ValidationError(
            f"invalid path prefix: {value!r}\n"
            "  allowed characters: letters, digits, '.', '_', '~', '-' and '/'"
        )
    if ".." in prefix or "//" in prefix:
        raise ValidationError(f"invalid path prefix: {value!r}")
    # Normalise to a trailing slash so that prefix matching is unambiguous.
    if prefix != "/" and not prefix.endswith("/"):
        prefix += "/"
    return prefix


def validate_size(value: str | None, default: str = "50m") -> str:
    size = (value or default).strip()
    if not SIZE_RE.match(size):
        raise ValidationError(
            f"invalid size: {value!r}\n  expected something like '50m', '1g' or '512k'"
        )
    return size


def validate_email(value: str | None) -> str:
    email = (value or "").strip()
    if not email:
        return ""
    if not re.match(r"^[^@\s]{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,}$", email):
        raise ValidationError(f"invalid e-mail address: {value!r}")
    return email


def validate_tls_mode(value: str | None) -> str:
    mode = (value or "none").strip().lower()
    if mode not in ("none", "letsencrypt", "selfsigned", "custom"):
        raise ValidationError(
            f"invalid TLS mode: {value!r} "
            "(expected: none, letsencrypt, selfsigned, custom)"
        )
    return mode


def upstream_variable(service_name: str) -> str:
    """A safe Nginx variable name derived from a validated service name."""
    return "upstream_" + re.sub(r"[^a-z0-9]", "_", service_name)
