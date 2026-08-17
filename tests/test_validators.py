import pytest

from proxy_cli.errors import ValidationError
from proxy_cli.validators import (
    validate_container_name,
    validate_domain,
    validate_path_prefix,
    validate_port,
    validate_service_name,
    validate_size,
)


@pytest.mark.parametrize(
    "value,expected",
    [("projeto-a", "projeto-a"), ("Projeto-A", "projeto-a"), (" api_v2 ", "api_v2")],
)
def test_service_name_is_normalised(value, expected):
    assert validate_service_name(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "",
        "-leading-dash",
        "with space",
        "with/slash",
        "a" * 64,
        "nginx",  # reserved
        "name;rm -rf /",
    ],
)
def test_service_name_rejects_bad_input(value):
    with pytest.raises(ValidationError):
        validate_service_name(value)


def test_container_name_strips_docker_prefix():
    assert validate_container_name("/projeto-a") == "projeto-a"


@pytest.mark.parametrize(
    "value",
    ["$(whoami)", "a b", "name;id", "-x", "name\nother", "a" * 129],
)
def test_container_name_rejects_bad_input(value):
    with pytest.raises(ValidationError):
        validate_container_name(value)


@pytest.mark.parametrize(
    "value,expected",
    [
        ("Example.COM", "example.com"),
        ("app.example.com.", "app.example.com"),
        ("localhost", "localhost"),
    ],
)
def test_domain_is_normalised(value, expected):
    assert validate_domain(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "",
        "*.example.com",  # wildcards would capture unpublished subdomains
        "example .com",
        "-bad.example.com",
        "bad-.example.com",
        "exa_mple.com",
        "192.168.0.1",
        "a" * 254 + ".com",
        # An injection attempt has to die here, before it reaches a config file.
        "x.com; } server { listen 80; server_name evil.com;",
        "x.com\nserver_name evil.com;",
    ],
)
def test_domain_rejects_bad_input(value):
    with pytest.raises(ValidationError):
        validate_domain(value)


@pytest.mark.parametrize("value", [1, "80", 65535])
def test_port_accepts_valid_range(value):
    assert validate_port(value) == int(value)


@pytest.mark.parametrize("value", [0, -1, 65536, "abc", "80;id", ""])
def test_port_rejects_bad_input(value):
    with pytest.raises(ValidationError):
        validate_port(value)


@pytest.mark.parametrize(
    "value,expected",
    [(None, "/"), ("/", "/"), ("api", "/api/"), ("/api", "/api/"), ("/api/v1/", "/api/v1/")],
)
def test_path_prefix_is_normalised(value, expected):
    assert validate_path_prefix(value) == expected


@pytest.mark.parametrize("value", ["/../etc", "/a//b", "/a b", "/a}{", "/a;id"])
def test_path_prefix_rejects_bad_input(value):
    with pytest.raises(ValidationError):
        validate_path_prefix(value)


@pytest.mark.parametrize("value", ["50m", "1g", "512k", "100"])
def test_size_accepts_valid_values(value):
    assert validate_size(value) == value


@pytest.mark.parametrize("value", ["50mb", "big", "10m;", "-1m"])
def test_size_rejects_bad_input(value):
    with pytest.raises(ValidationError):
        validate_size(value)
