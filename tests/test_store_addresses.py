"""Which addresses may be saved as a link, and which may be fetched.

No network: the rule is pure, the redirect tests answer from an in-process transport or a
loopback server, and the endpoint tests run against the throwaway Postgres.
"""

import json
import threading
import uuid
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import func, select

from api.admin import get_db as admin_get_db
from api.admin import get_price_tracker_service
from api.app import create_app
from api.auth import Principal, get_principal
from domain.models import PricePoint, Product, ProductStore, Store
from domain.quickadd import match_store_by_url
from domain.service import PriceTrackerService
from domain.tenant import DEFAULT_TENANT_ID
from infra.fetcher import WebFetcher

WILLYS = SimpleNamespace(name="Willys", base_url="https://www.willys.se")

FOREIGN = "https://elsewhere.test/produkt/x"


@pytest.mark.parametrize(
    "url",
    [
        "https://www.willys.se/produkt/Mjölk-1_ST",
        "http://willys.se/produkt/x",
        "https://WWW.Willys.SE:443/produkt/x",
        "http://www.willys.se:80/produkt/x",
    ],
)
def test_a_store_address_is_the_stores(url):
    assert match_store_by_url(url, [WILLYS]) is WILLYS


@pytest.mark.parametrize(
    "url",
    [
        FOREIGN,
        "  https://www.willys.se/produkt/x ",
        "ftp://www.willys.se/x",
        "//www.willys.se/x",
        "www.willys.se/x",
        "https://user@www.willys.se/x",
        "https://user:pw@www.willys.se/x",
        "https://elsewhere.test\\@www.willys.se/x",
        "https://www.willys.se\\@elsewhere.test/x",
        "https://www.willys.se:8443/x",
        "https://www.willys.se:80/x",
        "https://www.willys.se./x",
        "https://www.willys.se%2e.elsewhere.test/x",
        "https://www.wil\tlys.se/x",
        "https://ｗｗｗ.willys.se/x",
        "https://[www.willys.se]/x",
        "https://www.willys.se.elsewhere.test/x",
    ],
)
def test_any_other_address_is_not(url):
    assert match_store_by_url(url, [WILLYS]) is None


# --- The fetcher ------------------------------------------------------------------------


def _fetcher_over(handler) -> tuple[WebFetcher, list[str]]:
    """The real httpx client, its redirect settings included, answering in process."""
    seen: list[str] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return handler(request)

    fetcher = WebFetcher(transport="httpx")
    fetcher._client._transport = httpx.MockTransport(record)
    # A proxy from the environment would be a mount that bypasses the transport.
    fetcher._client._mounts = {}
    return fetcher, seen


def _redirect(location: str, status: int = 302):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/start":
            return httpx.Response(status, headers={"location": location}, text="moved")
        return httpx.Response(200, text="<p>page</p>")

    return handler


@pytest.mark.parametrize(
    "url",
    [FOREIGN, "ftp://www.willys.se/x", "https://u@www.willys.se/x", "https://www.willys.se:81/x"],
)
async def test_a_refused_address_is_never_requested(url):
    fetcher, seen = _fetcher_over(lambda request: httpx.Response(200, text="x"))
    for result in (await fetcher.fetch(url), await fetcher.fetch_json(url)):
        assert result["ok"] is False
        assert result["blocked"] is False
        assert result["error"].startswith("refused")
    assert seen == []


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize(
    "location",
    [FOREIGN, "//elsewhere.test/x", "https://www.willys.se:81/x", "file:///p"],
)
async def test_a_redirect_out_of_the_stores_is_not_followed(status, location):
    fetcher, seen = _fetcher_over(_redirect(location, status))
    for method in (fetcher.fetch, fetcher.fetch_json):
        seen.clear()
        result = await method("https://www.willys.se/start")
        assert result["ok"] is False
        assert result["blocked"] is False
        assert result["error"].startswith("refused")
        assert seen == ["https://www.willys.se/start"]


@pytest.mark.parametrize(
    ("start", "location", "lands"),
    [
        ("www.dozapotek.se", "https://dozapotek.se/p", "https://dozapotek.se/p"),
        ("www.rusta.com", "/sv-se", "https://www.rusta.com/sv-se"),
    ],
)
async def test_a_redirect_within_the_stores_is_followed(start, location, lands):
    fetcher, seen = _fetcher_over(_redirect(location))
    result = await fetcher.fetch(f"https://{start}/start")
    assert result["ok"] is True
    assert seen == [f"https://{start}/start", lands]


async def test_a_later_hop_is_judged_too():
    def handler(request: httpx.Request) -> httpx.Response:
        target = "/second" if request.url.path == "/start" else FOREIGN
        return httpx.Response(302, headers={"location": target}, text="moved")

    fetcher, seen = _fetcher_over(handler)
    result = await fetcher.fetch("https://www.willys.se/start")
    assert result["ok"] is False
    assert seen == ["https://www.willys.se/start", "https://www.willys.se/second"]


async def test_a_redirect_loop_ends():
    fetcher, seen = _fetcher_over(
        lambda request: httpx.Response(302, headers={"location": "/start"}, text="moved")
    )
    result = await fetcher.fetch("https://www.willys.se/start")
    assert result["ok"] is False
    assert result["blocked"] is False
    assert len(seen) == 11


@contextmanager
def _loopback_server():
    paths: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            paths.append(self.path)
            if self.path == "/start":
                self.send_response(302)
                self.send_header("Location", "/refused")
            else:
                self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", paths
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


async def test_curl_leaves_each_redirect_to_the_judgement(monkeypatch):
    """The default transport on a real socket: libcurl must not follow on its own."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setattr(
        "infra.fetcher.fetch_refusal",
        lambda url: "not a store" if url.endswith("/refused") else None,
        raising=False,
    )
    with _loopback_server() as (base, paths):
        fetcher = WebFetcher(transport="curl_cffi")
        try:
            result = await fetcher.fetch(f"{base}/start")
        finally:
            await fetcher.close()
    assert result["ok"] is False
    assert paths == ["/start"]


def test_every_host_the_code_calls_is_allowed():
    from domain.blad import OFFLINE_API_BASE
    from domain.extractors.willys_api import WillysApiExtractor
    from domain.ica_leaflet import _DEFAULT_LEAFLET_URLS
    from domain.store_url import fetch_refusal

    for url in (OFFLINE_API_BASE, WillysApiExtractor.API_BASE, *_DEFAULT_LEAFLET_URLS.values()):
        assert fetch_refusal(url) is None, url


@pytest.mark.integration
async def test_the_allowed_hosts_are_the_seeded_stores(db_session):
    """A new store needs its host in the fetcher's set; this is what says so."""
    from domain.store_url import STORE_HOSTS, site_host

    stores = (await db_session.execute(select(Store))).scalars().all()
    assert {site_host(s.base_url) for s in stores} == STORE_HOSTS


PADDED = "  https://www.willys.se/produkt/Mjolk-2_ST \n"


async def test_a_padded_address_is_requested_as_it_was_judged():
    """A link saved with surrounding space before the rule existed keeps being checked."""
    fetcher, seen = _fetcher_over(lambda request: httpx.Response(200, text="x"))
    result = await fetcher.fetch(PADDED)
    assert result["ok"] is True
    assert seen == [PADDED.strip()]


# --- The paths that save a link ----------------------------------------------------------


@pytest.fixture
def client(session_factory):
    app = create_app()

    async def override_auth() -> Principal:
        return Principal(email="test@example.com", is_admin=True)

    async def override_get_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_principal] = override_auth
    app.dependency_overrides[admin_get_db] = override_get_db
    app.dependency_overrides[get_price_tracker_service] = lambda: PriceTrackerService(
        session_factory
    )
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def _willys_and_product(session_factory) -> tuple[str, str]:
    async with session_factory() as s:
        store = (await s.execute(select(Store).where(Store.slug == "willys"))).scalar_one()
        product = Product(tenant_id=DEFAULT_TENANT_ID, name=f"Address {uuid.uuid4()}", unit="kg")
        s.add(product)
        await s.commit()
        return str(store.id), str(product.id)


async def _count(session_factory, model) -> int:
    async with session_factory() as s:
        return await s.scalar(select(func.count()).select_from(model))


OTHER_STORE_URL = "https://www.apotea.se/produkt/x"


@pytest.mark.integration
@pytest.mark.parametrize("url", [FOREIGN, OTHER_STORE_URL])
async def test_creating_a_link_refuses_another_address(client, session_factory, url):
    store_id, product_id = await _willys_and_product(session_factory)
    r = await client.post(
        f"/products/{product_id}/stores", json={"store_id": store_id, "store_url": url}
    )
    assert r.status_code == 400, r.text
    assert "hör inte till Willys" in r.json()["detail"]
    assert await _count(session_factory, ProductStore) == 0


@pytest.mark.integration
@pytest.mark.parametrize("url", [FOREIGN, OTHER_STORE_URL])
async def test_confirming_quick_add_refuses_another_address(client, session_factory, url):
    store_id, _ = await _willys_and_product(session_factory)
    before = await _count(session_factory, Product)
    r = await client.post(
        "/quick-add", json={"url": url, "store_id": store_id, "name": "Ny produkt", "unit": "kg"}
    )
    assert r.status_code == 400, r.text
    assert "hör inte till Willys" in r.json()["detail"]
    assert await _count(session_factory, ProductStore) == 0
    # The product made for the refused link does not stay behind.
    assert await _count(session_factory, Product) == before


@pytest.mark.integration
async def test_import_skips_the_refused_link_and_keeps_the_rest(client, session_factory):
    good = "https://www.willys.se/produkt/Mjolk-1_ST"
    payload = {
        "version": "1.1",
        "products": [
            {
                "name": "Importerad",
                "unit": "kg",
                "store_links": [
                    {"store_slug": "willys", "store_url": good},
                    {"store_slug": "willys", "store_url": FOREIGN},
                    {"store_slug": "willys", "store_url": OTHER_STORE_URL},
                ],
            }
        ],
        "price_history": [
            {"store_url": url, "checked_at": "2026-01-01T06:00:00", "price_sek": 10}
            for url in (good, FOREIGN)
        ],
    }
    files = {"file": ("backup.json", json.dumps(payload).encode(), "application/json")}
    r = await client.post("/import", files=files)

    assert r.status_code == 200, r.text
    summary = r.json()["summary"]
    assert summary["store_links_created"] == 1
    assert summary["store_links_skipped"] == 2
    assert summary["price_points_created"] == 1
    assert summary["price_points_skipped"] == 1
    assert sum("hör inte till Willys" in w for w in summary["warnings"]) == 2
    async with session_factory() as s:
        assert (await s.execute(select(ProductStore.store_url))).scalars().all() == [good]


@pytest.mark.integration
async def test_a_padded_address_is_saved_trimmed(client, session_factory):
    store_id, product_id = await _willys_and_product(session_factory)
    r = await client.post(
        f"/products/{product_id}/stores", json={"store_id": store_id, "store_url": PADDED}
    )
    assert r.status_code == 201, r.text
    async with session_factory() as s:
        assert (await s.execute(select(ProductStore.store_url))).scalar_one() == PADDED.strip()


@pytest.mark.integration
async def test_import_trims_a_new_link_and_still_finds_its_history(client, session_factory):
    payload = {
        "version": "1.1",
        "products": [
            {
                "name": "Importerad",
                "unit": "kg",
                "store_links": [{"store_slug": "willys", "store_url": PADDED}],
            }
        ],
        "price_history": [
            {"store_url": PADDED, "checked_at": "2026-01-01T06:00:00", "price_sek": 10}
        ],
    }
    files = {"file": ("backup.json", json.dumps(payload).encode(), "application/json")}
    for created in (1, 0):  # a second import of the same file finds the link it made
        r = await client.post("/import", files=files)
        assert r.status_code == 200, r.text
        assert r.json()["summary"]["store_links_created"] == created
    async with session_factory() as s:
        assert (await s.execute(select(ProductStore.store_url))).scalar_one() == PADDED.strip()
    assert await _count(session_factory, PricePoint) == 1
