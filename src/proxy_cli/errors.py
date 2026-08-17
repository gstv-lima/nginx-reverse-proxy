"""Error types surfaced to the user as a clean message instead of a traceback."""


class ProxyError(Exception):
    """Base class for every expected, user-facing failure."""

    exit_code = 1


class ValidationError(ProxyError):
    """Invalid user input (name, domain, port, path...)."""

    exit_code = 2


class DockerError(ProxyError):
    """Docker daemon unreachable, container missing, network problem..."""

    exit_code = 3


class NginxError(ProxyError):
    """Configuration rejected by `nginx -t`, reload failure..."""

    exit_code = 4


class CertificateError(ProxyError):
    """Certificate issuance or installation failure."""

    exit_code = 5


class AbortError(ProxyError):
    """The user declined a confirmation prompt."""

    exit_code = 130
