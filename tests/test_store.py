import pytest

from proxy_cli.errors import ProxyError
from proxy_cli.models import Service
from proxy_cli.store import Store


@pytest.fixture()
def store(tmp_path):
    instance = Store(tmp_path / "proxy.db")
    yield instance
    instance.close()


def make(name="projeto-a", **overrides) -> Service:
    base = dict(
        name=name,
        container=f"{name}-frontend",
        port=5050,
        domain=f"{name}.example.com",
    )
    base.update(overrides)
    return Service(**base)


def test_insert_and_read_back(store):
    saved = store.upsert(make())
    assert saved.created_at and saved.updated_at
    assert store.get("projeto-a").domain == "projeto-a.example.com"
    assert [s.name for s in store.all()] == ["projeto-a"]


def test_upsert_updates_in_place_and_keeps_created_at(store):
    first = store.upsert(make())
    second = store.upsert(make(port=8080))
    assert second.created_at == first.created_at
    assert store.get("projeto-a").port == 8080
    assert len(store.all()) == 1


def test_same_route_cannot_be_claimed_twice(store):
    store.upsert(make("projeto-a"))
    with pytest.raises(ProxyError, match="already published"):
        store.upsert(make("outro", domain="projeto-a.example.com"))


def test_same_domain_with_different_prefixes_is_allowed(store):
    store.upsert(make("site", domain="example.com"))
    store.upsert(make("api", domain="example.com", path_prefix="/api/"))
    assert len(store.by_domain("example.com")) == 2


def test_lookup_by_container(store):
    store.upsert(make("site", container="shared"))
    store.upsert(make("api", container="shared", domain="api.example.com"))
    assert {s.name for s in store.by_container("shared")} == {"site", "api"}


def test_delete(store):
    store.upsert(make())
    assert store.delete("projeto-a") is True
    assert store.delete("projeto-a") is False
    assert store.get("projeto-a") is None


def test_set_tls(store):
    store.upsert(make())
    store.set_tls("projeto-a", "letsencrypt", True)
    service = store.get("projeto-a")
    assert service.tls_mode == "letsencrypt"
    assert service.tls is True
    assert service.url == "https://projeto-a.example.com"


def test_state_survives_a_new_connection(tmp_path):
    first = Store(tmp_path / "proxy.db")
    first.upsert(make())
    first.close()

    second = Store(tmp_path / "proxy.db")
    assert second.get("projeto-a") is not None
    second.close()
