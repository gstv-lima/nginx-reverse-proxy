"""Docker operations, done through the Docker SDK rather than shelling out.

Only two things are run as commands, and both run *inside* the Nginx container
with an argument list (never a shell string): `nginx -t` / `nginx -s reload`,
and a TCP reachability probe.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .errors import DockerError
from .validators import validate_container_name

try:  # pragma: no cover - import guard for a friendlier message
    import docker
    from docker.errors import APIError, DockerException, NotFound
except ImportError as exc:  # pragma: no cover
    raise SystemExit(
        "The Docker SDK for Python is missing.\n"
        "Install the project with ./install.sh, or run: pip install 'docker>=7.1'"
    ) from exc


@dataclass
class ExecResult:
    exit_code: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.exit_code == 0

    @property
    def output(self) -> str:
        return (self.stdout + self.stderr).strip()


class Docker:
    def __init__(self) -> None:
        try:
            self.client = docker.from_env()
            self.client.ping()
        except DockerException as exc:
            raise DockerError(
                "cannot talk to the Docker daemon.\n"
                "  is Docker running, and is your user in the 'docker' group?\n"
                f"  ({exc})"
            ) from exc

    # ------------------------------------------------------------ containers
    def get_container(self, name: str) -> Any:
        name = validate_container_name(name)
        try:
            return self.client.containers.get(name)
        except NotFound:
            raise DockerError(
                f"container '{name}' not found.\n"
                "  start the project first, then publish it. "
                "Run 'proxy containers' to list the available containers."
            ) from None
        except APIError as exc:
            raise DockerError(f"Docker API error while looking up '{name}': {exc}") from exc

    def find_container(self, name: str) -> Any | None:
        try:
            return self.get_container(name)
        except DockerError:
            return None

    def list_containers(self, all_states: bool = False) -> list[Any]:
        try:
            return self.client.containers.list(all=all_states)
        except APIError as exc:
            raise DockerError(f"could not list containers: {exc}") from exc

    def suggest_containers(self, fragment: str, limit: int = 5) -> list[str]:
        fragment = (fragment or "").lower()
        names = [c.name for c in self.list_containers(all_states=True)]
        matches = [n for n in names if fragment and fragment in n.lower()]
        return sorted(matches)[:limit]

    @staticmethod
    def container_state(container: Any) -> str:
        try:
            container.reload()
        except (APIError, NotFound):
            return "unknown"
        return container.status

    @staticmethod
    def exposed_ports(container: Any) -> set[int]:
        """Ports the image/container declares as exposed."""
        ports: set[int] = set()
        config = container.attrs.get("Config") or {}
        network = container.attrs.get("NetworkSettings") or {}
        for source in (config.get("ExposedPorts") or {}, network.get("Ports") or {}):
            for spec in source:
                port, _, proto = str(spec).partition("/")
                if proto in ("", "tcp") and port.isdigit():
                    ports.add(int(port))
        return ports

    @staticmethod
    def published_ports(container: Any) -> dict[str, list[str]]:
        """Ports this container publishes on the host (a security smell)."""
        network = container.attrs.get("NetworkSettings") or {}
        published: dict[str, list[str]] = {}
        for spec, bindings in (network.get("Ports") or {}).items():
            if not bindings:
                continue
            published[spec] = [
                f"{b.get('HostIp') or '0.0.0.0'}:{b.get('HostPort')}" for b in bindings
            ]
        return published

    @staticmethod
    def container_networks(container: Any) -> list[str]:
        network = container.attrs.get("NetworkSettings") or {}
        return sorted((network.get("Networks") or {}).keys())

    @staticmethod
    def network_aliases(container: Any, network: str) -> list[str]:
        networks = (container.attrs.get("NetworkSettings") or {}).get("Networks") or {}
        entry = networks.get(network) or {}
        return list(entry.get("Aliases") or [])

    # -------------------------------------------------------------- networks
    def ensure_network(self, name: str) -> Any:
        try:
            return self.client.networks.get(name)
        except NotFound:
            pass
        except APIError as exc:
            raise DockerError(f"could not inspect network '{name}': {exc}") from exc
        try:
            return self.client.networks.create(
                name,
                driver="bridge",
                attachable=True,
                labels={"com.reverse-proxy.managed": "true"},
            )
        except APIError as exc:
            raise DockerError(f"could not create network '{name}': {exc}") from exc

    def network_exists(self, name: str) -> bool:
        try:
            self.client.networks.get(name)
            return True
        except (NotFound, APIError):
            return False

    def is_connected(self, container: Any, network: str) -> bool:
        return network in self.container_networks(container)

    def connect(self, container: Any, network: str, aliases: list[str] | None = None) -> bool:
        """Attach a container to the shared network. Returns True if it changed."""
        if self.is_connected(container, network):
            return False
        net = self.ensure_network(network)
        try:
            net.connect(container, aliases=aliases or None)
        except APIError as exc:
            raise DockerError(
                f"could not connect '{container.name}' to network '{network}': {exc}"
            ) from exc
        container.reload()
        return True

    def disconnect(self, container: Any, network: str) -> bool:
        if not self.is_connected(container, network):
            return False
        try:
            self.client.networks.get(network).disconnect(container)
        except NotFound:
            return False
        except APIError as exc:
            raise DockerError(
                f"could not disconnect '{container.name}' from '{network}': {exc}"
            ) from exc
        return True

    # ------------------------------------------------------------------ exec
    def exec(self, container: Any, cmd: list[str], workdir: str | None = None) -> ExecResult:
        """Run a command in a container. `cmd` is a list: no shell, no injection."""
        try:
            exit_code, output = container.exec_run(cmd, demux=True, workdir=workdir)
        except (APIError, NotFound) as exc:
            raise DockerError(
                f"could not run {' '.join(cmd)} in '{container.name}': {exc}"
            ) from exc
        stdout, stderr = output if isinstance(output, tuple) else (output, b"")
        return ExecResult(
            exit_code=exit_code if exit_code is not None else -1,
            stdout=(stdout or b"").decode("utf-8", "replace"),
            stderr=(stderr or b"").decode("utf-8", "replace"),
        )

    def probe_tcp(self, from_container: Any, host: str, port: int, timeout: int = 3) -> bool | None:
        """Check that host:port accepts connections, as seen from the proxy.

        Returns True/False, or None when no probe tool is available in the
        container (the check is then simply skipped, never assumed to fail).
        """
        host = validate_container_name(host)
        result = self.exec(
            from_container, ["nc", "-z", "-w", str(timeout), host, str(port)]
        )
        if result.exit_code in (126, 127):
            return None
        if "not found" in result.output.lower() and result.exit_code != 0:
            return None
        return result.ok

    def probe_http(self, from_container: Any, host: str, port: int = 80) -> str | None:
        """Request `/` through the proxy with a Host header.

        Returns the status line (e.g. "HTTP/1.1 200 OK"), or None when the
        connection was refused or closed without a response.
        """
        result = self.exec(
            from_container,
            [
                "wget", "-S", "-q", "-O", "/dev/null", "--timeout", "5",
                "--header", f"Host: {host}", f"http://127.0.0.1:{port}/",
            ],
        )
        for line in result.output.splitlines():
            if "HTTP/" in line:
                return line.strip()
        return None

    # ---------------------------------------------------------------- images
    def ensure_image(self, image: str) -> None:
        try:
            self.client.images.get(image)
        except NotFound:
            try:
                self.client.images.pull(image)
            except APIError as exc:
                raise DockerError(f"could not pull image '{image}': {exc}") from exc
        except APIError as exc:
            raise DockerError(f"could not inspect image '{image}': {exc}") from exc

    def run_once(
        self,
        image: str,
        command: list[str],
        volumes: dict[str, dict[str, str]],
        network: str | None = None,
    ) -> ExecResult:
        """Run a throwaway container and collect its output."""
        self.ensure_image(image)
        try:
            container = self.client.containers.run(
                image,
                command=command,
                volumes=volumes,
                network=network,
                detach=True,
            )
        except (APIError, DockerException) as exc:
            raise DockerError(f"could not start '{image}': {exc}") from exc
        try:
            status = container.wait()
            logs = container.logs().decode("utf-8", "replace")
        finally:
            try:
                container.remove(force=True)
            except APIError:
                pass
        return ExecResult(
            exit_code=int(status.get("StatusCode", 1)), stdout=logs, stderr=""
        )
