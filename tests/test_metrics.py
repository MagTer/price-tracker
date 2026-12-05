"""GET /metrics — the snapshot the home platform's Layer 0 reads into the daily brief.

The operator chose this path on 2026-12-05 over a log search: "broken" stays defined once,
in domain.link_health, and the platform only counts. These tests pin that the endpoint
reports that judgement, that every store and outcome is present at zero, and that an
unreadable database is a 503 rather than a page of confident zeros.
"""

import re
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from api.admin import get_db
from api.app import create_app
from domain.link_health import BROKEN_AFTER_ATTEMPTS
from domain.metrics import OUTCOMES, StoreSnapshot, render
from domain.models import CheckAttempt, Product, ProductStore, Store
from domain.tenant import DEFAULT_TENANT_ID


def _value(body: str, name: str, **labels: str) -> float | None:
    want = ",".join(f'{k}="{v}"' for k, v in labels.items())
    m = re.search(rf"^{re.escape(name)}\{{{re.escape(want)}\}} (\S+)$", body, re.M)
    return float(m.group(1)) if m else None


class TestRender:
    def test_every_store_and_outcome_is_present_at_zero(self):
        body = render([StoreSnapshot(slug="willys"), StoreSnapshot(slug="ica")])
        for slug in ("willys", "ica"):
            assert _value(body, "price_tracker_broken_links", store=slug) == 0
            for state in ("active", "paused"):
                assert _value(body, "price_tracker_links", store=slug, state=state) == 0
            for outcome in OUTCOMES:
                assert (
                    _value(body, "price_tracker_check_attempts_24h", store=slug, outcome=outcome)
                    == 0
                )
        # A store never checked has no timestamp, rather than a zero that reads as 1970.
        assert "price_tracker_last_check_attempt_timestamp_seconds{" not in body

    def test_a_timestamp_keeps_its_seconds(self):
        at = datetime(2026, 12, 5, 10, 30, 35)  # naive UTC, as checked_at is stored
        body = render([StoreSnapshot(slug="willys", last_attempt_at=at)])
        value = _value(body, "price_tracker_last_check_attempt_timestamp_seconds", store="willys")
        assert value == at.replace(tzinfo=UTC).timestamp()

    def test_each_metric_is_declared_as_a_gauge(self):
        body = render([StoreSnapshot(slug="willys")])
        names = set(re.findall(r"^(price_tracker_\w+)\{", body, re.M))
        for name in names:
            assert f"# TYPE {name} gauge" in body


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


@pytest.fixture
def make_client(session_factory: async_sessionmaker[AsyncSession]):
    def build(get_session=None) -> httpx.AsyncClient:
        app = create_app()

        async def override_get_db():
            async with session_factory() as session:
                yield session

        app.dependency_overrides[get_db] = get_session or override_get_db
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    return build


@pytest.mark.integration
class TestEndpoint:
    async def test_reports_the_link_health_judgement_per_store(self, make_client, session_factory):
        async with make_client() as client:
            before = (await client.get("/metrics")).text

        async with session_factory() as s:
            store = (await s.execute(select(Store).where(Store.slug == "willys"))).scalar_one()
            product = Product(
                tenant_id=DEFAULT_TENANT_ID, name=f"Metrics {uuid.uuid4()}", unit="st"
            )
            s.add(product)
            await s.flush()
            broken = ProductStore(
                product_id=product.id,
                store_id=store.id,
                store_url=f"https://www.willys.se/produkt/metrics-{uuid.uuid4()}_ST",
                is_active=True,
            )
            paused = ProductStore(
                product_id=product.id,
                store_id=store.id,
                store_url=f"https://www.willys.se/produkt/metrics-{uuid.uuid4()}_ST",
                is_active=False,
            )
            s.add_all([broken, paused])
            await s.flush()
            for i in range(BROKEN_AFTER_ATTEMPTS):
                s.add(
                    CheckAttempt(
                        store_id=store.id,
                        product_store_id=broken.id,
                        checked_at=_now() - timedelta(minutes=10 - i),
                        outcome="no_price",
                        source="scheduler",
                        detail="HTTP 404",
                    )
                )
            # Older than the window: counted toward nothing in the 24 h figure.
            s.add(
                CheckAttempt(
                    store_id=store.id,
                    product_store_id=broken.id,
                    checked_at=_now() - timedelta(days=3),
                    outcome="fetch_failed",
                    source="scheduler",
                )
            )
            await s.commit()

        async with make_client() as client:
            response = await client.get("/metrics")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/plain; version=0.0.4")
        after = response.text

        def delta(name: str, **labels: str) -> float:
            return (_value(after, name, **labels) or 0) - (_value(before, name, **labels) or 0)

        assert delta("price_tracker_broken_links", store="willys") == 1
        assert delta("price_tracker_links", store="willys", state="active") == 1
        assert delta("price_tracker_links", store="willys", state="paused") == 1
        assert (
            delta("price_tracker_check_attempts_24h", store="willys", outcome="no_price")
            == BROKEN_AFTER_ATTEMPTS
        )
        stale = delta("price_tracker_check_attempts_24h", store="willys", outcome="fetch_failed")
        assert stale == 0
        stamp = _value(after, "price_tracker_last_check_attempt_timestamp_seconds", store="willys")
        assert stamp is not None and abs(stamp - datetime.now(UTC).timestamp()) < 3600

    async def test_needs_no_principal(self, make_client):
        # Like /health: the platform reads it from inside the pod, with no identity to
        # present. Outside the cluster the whole host is behind Cloudflare Access.
        async with make_client() as client:
            response = await client.get("/metrics")
        assert response.status_code == 200

    async def test_an_unreadable_database_is_a_503_not_zeros(self, make_client):
        # A session whose engine points at a port nothing listens on: the failure
        # arrives at the first query, as it does when the real database is down.
        dead = create_async_engine("postgresql+asyncpg://x:x@127.0.0.1:1/x")

        async def broken_db():
            async with async_sessionmaker(dead)() as session:
                yield session

        async with make_client(broken_db) as client:
            response = await client.get("/metrics")
        assert response.status_code == 503
        assert "price_tracker_broken_links{" not in response.text
