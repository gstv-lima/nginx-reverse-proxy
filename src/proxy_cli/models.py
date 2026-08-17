"""The published-service record."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any


@dataclass(frozen=True)
class Service:
    name: str
    container: str
    port: int
    domain: str
    path_prefix: str = "/"
    strip_prefix: bool = False
    websocket: bool = False
    tls_mode: str = "none"  # none | letsencrypt | selfsigned | custom
    force_https: bool = True
    max_body_size: str = "50m"
    created_at: str = ""
    updated_at: str = ""

    @property
    def tls(self) -> bool:
        return self.tls_mode != "none"

    @property
    def url(self) -> str:
        scheme = "https" if self.tls else "http"
        path = "" if self.path_prefix == "/" else self.path_prefix
        return f"{scheme}://{self.domain}{path}"

    @property
    def upstream(self) -> str:
        return f"{self.container}:{self.port}"

    def with_updates(self, **changes: Any) -> "Service":
        return replace(self, **changes)

    @classmethod
    def from_row(cls, row: Any) -> "Service":
        return cls(
            name=row["name"],
            container=row["container"],
            port=int(row["port"]),
            domain=row["domain"],
            path_prefix=row["path_prefix"],
            strip_prefix=bool(row["strip_prefix"]),
            websocket=bool(row["websocket"]),
            tls_mode=row["tls_mode"],
            force_https=bool(row["force_https"]),
            max_body_size=row["max_body_size"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )
