"""Pausing a link and replacing its URL, against a real Postgres.

Both exist for one situation measured in prod on 2026-12-05: Willys gave Pågen's Roast'n
Toast a new article number, so the stored URL answered HTTP 404 every morning while the
product stood on the shelf under 101920503_ST. Before this, the only remedies were to leave
the link failing daily or to delete it — and deleting a link deletes its price history
(``ProductStore.price_points`` cascades). The operator asked for both a pause and a manual
URL replacement that keeps the history (2026-12-05, price-tracker:ADR-001).
"""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.admin import get_db as admin_get_db
from api.app import create_app
from api.auth import Principal, get_principal
from domain.link_health import BROKEN_AFTER_ATTEMPTS, broken_links
from domain.models import CheckAttempt, PricePoint, Product, ProductStore, Store
from domain.scheduler import PriceCheckScheduler
from domain.tenant import DEFAULT_TENANT_ID

pytestmark = pytest.mark.integration

OLD_URL = "https://www.willys.se/produkt/Roast-n-Toast-Rostbrod-{}_ST"
NEW_URL = "https://www.willys.se/produkt/Rosat-n-Toast-{}_ST"


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _code() -> str:
    return str(uuid.uuid4().int)[:9]


@pytest.fixture
def client(session_factory: async_sessionmaker[AsyncSession]):
    app = create_app()

    async def override_auth() -> Principal:
        return Principal(email="test@example.com", is_admin=True)

    async def override_get_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_principal] = override_auth
    app.dependency_overrides[admin_get_db] = override_get_db
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def _seed_link(
    session: AsyncSession, *, failures: int = 0, url: str | None = None
) -> ProductStore:
    """A Willys link with two price points and ``failures`` failed attempts, newest last."""
    store = (await session.execute(select(Store).where(Store.slug == "willys"))).scalar_one()
    product = Product(tenant_id=DEFAULT_TENANT_ID, name=f"LinkLifecycle {uuid.uuid4()}", unit="kg")
    session.add(product)
    await session.flush()
    link = ProductStore(
        product_id=product.id,
        store_id=store.id,
        store_url=url or OLD_URL.format(_code()),
        package_size="800 g",
        package_quantity=Decimal("0.8"),
        scraped_package_quantity=Decimal("0.75"),
        is_active=True,
        next_check_at=_now() + timedelta(days=3),
    )
    session.add(link)
    await session.flush()
    for days_ago, price in ((20, "31.90"), (10, "29.90")):
        session.add(
            PricePoint(
                product_store_id=link.id,
                price_sek=Decimal(price),
                in_stock=True,
                raw_data={"source": "willys_api"},
                checked_at=_now() - timedelta(days=days_ago),
            )
        )
    for i in range(failures):
        session.add(
            CheckAttempt(
                store_id=store.id,
                product_store_id=link.id,
                checked_at=_now() - timedelta(hours=failures - i),
                outcome="no_price",
                source="scheduler",
                detail="produkten finns inte hos butiken (Willys API: HTTP 404)",
            )
        )
    await session.commit()
    return link


async def _reload(session_factory, link_id: uuid.UUID) -> ProductStore:
    async with session_factory() as s:
        return (
            await s.execute(select(ProductStore).where(ProductStore.id == link_id))
        ).scalar_one()


# --- Pause / resume -------------------------------------------------------------------


class TestPauseLink:
    async def test_pause_and_resume_round_trip(self, client, session_factory):
        async with session_factory() as s:
            link = await _seed_link(s)

        r = await client.put(f"/product-stores/{link.id}/active", json={"is_active": False})
        assert r.status_code == 200, r.text
        assert r.json()["is_active"] is False
        assert (await _reload(session_factory, link.id)).is_active is False

        r = await client.put(f"/product-stores/{link.id}/active", json={"is_active": True})
        assert r.status_code == 200, r.text
        resumed = await _reload(session_factory, link.id)
        assert resumed.is_active is True
        # Rescheduled from the link's own schedule, not left at whatever it held when paused.
        assert resumed.next_check_at is not None
        assert r.json()["next_check_at"] == resumed.next_check_at.isoformat()

    async def test_pause_keeps_the_price_history(self, client, session_factory):
        async with session_factory() as s:
            link = await _seed_link(s)
        await client.put(f"/product-stores/{link.id}/active", json={"is_active": False})
        async with session_factory() as s:
            count = await s.scalar(
                select(func.count())
                .select_from(PricePoint)
                .where(PricePoint.product_store_id == link.id)
            )
        assert count == 2

    async def test_pause_requires_a_boolean(self, client, session_factory):
        async with session_factory() as s:
            link = await _seed_link(s)
        r = await client.put(f"/product-stores/{link.id}/active", json={"is_active": "nej"})
        assert r.status_code == 422
        assert (await _reload(session_factory, link.id)).is_active is True

    async def test_unknown_link_is_404(self, client):
        r = await client.put(f"/product-stores/{uuid.uuid4()}/active", json={"is_active": False})
        assert r.status_code == 404

    async def test_the_wire_says_a_link_is_paused(self, client, session_factory):
        async with session_factory() as s:
            link = await _seed_link(s)
        await client.put(f"/product-stores/{link.id}/active", json={"is_active": False})

        r = await client.get(f"/products/{link.product_id}")
        assert r.status_code == 200, r.text
        (row,) = r.json()["stores"]
        assert row["is_active"] is False

    async def test_a_paused_link_is_not_broken(self, session_factory):
        """Pausing IS the operator's answer to a broken link; leaving the flag up would keep
        it on Fel & luckor's to-do list with nothing left to do about it."""
        async with session_factory() as s:
            link = await _seed_link(s, failures=BROKEN_AFTER_ATTEMPTS)
            assert link.id in await broken_links(s, [link.id])
            link.is_active = False
            await s.commit()
            assert await broken_links(s, [link.id]) == {}

    async def test_the_scheduler_skips_a_paused_link(self, session_factory):
        async with session_factory() as s:
            active = await _seed_link(s)
            paused = await _seed_link(s)
            due = _now() - timedelta(days=365)  # first in the ASC due queue
            for link in (active, paused):
                (
                    await s.execute(select(ProductStore).where(ProductStore.id == link.id))
                ).scalar_one().next_check_at = due
            (
                await s.execute(select(ProductStore).where(ProductStore.id == paused.id))
            ).scalar_one().is_active = False
            await s.commit()

        scheduler = PriceCheckScheduler(session_factory=session_factory, fetcher=MagicMock())
        checked: list[uuid.UUID] = []

        async def record(product_store, session):
            checked.append(product_store.id)
            raise RuntimeError("stop here - only the selection is under test")

        scheduler._check_single_product = AsyncMock(side_effect=record)
        await scheduler._check_due_products()

        assert active.id in checked
        assert paused.id not in checked


# --- Replace URL ----------------------------------------------------------------------


class TestReplaceUrl:
    async def test_replacing_the_url_keeps_the_history(self, client, session_factory):
        async with session_factory() as s:
            link = await _seed_link(s)
        new_url = NEW_URL.format(_code())

        r = await client.put(f"/product-stores/{link.id}/url", json={"store_url": new_url})
        assert r.status_code == 200, r.text
        assert r.json()["store_url"] == new_url

        moved = await _reload(session_factory, link.id)
        assert moved.store_url == new_url
        # The page's own reading of the amount came from the OLD page; it is evidence about
        # a page we no longer look at, so it is cleared until the new page is read.
        assert moved.scraped_package_quantity is None
        # The operator's amount is intent and survives.
        assert moved.package_quantity == Decimal("0.8")
        # Due now, so the new URL is proven by the next cycle even if nobody presses check.
        assert moved.next_check_at is not None and moved.next_check_at <= _now()
        async with session_factory() as s:
            count = await s.scalar(
                select(func.count())
                .select_from(PricePoint)
                .where(PricePoint.product_store_id == link.id)
            )
        assert count == 2

    async def test_the_url_is_trimmed(self, client, session_factory):
        async with session_factory() as s:
            link = await _seed_link(s)
        new_url = NEW_URL.format(_code())
        r = await client.put(f"/product-stores/{link.id}/url", json={"store_url": f"  {new_url} "})
        assert r.status_code == 200, r.text
        assert (await _reload(session_factory, link.id)).store_url == new_url

    async def test_a_url_at_another_store_is_refused(self, client, session_factory):
        """A link belongs to one store; moving it to another chain would put Willys history
        under an ICA page — the very rewrite of meaning that kept this action out until now."""
        async with session_factory() as s:
            link = await _seed_link(s)
        r = await client.put(
            f"/product-stores/{link.id}/url",
            json={"store_url": "https://handlaprivatkund.ica.se/stores/1004503/products/x/1"},
        )
        assert r.status_code == 400
        assert (await _reload(session_factory, link.id)).store_url == link.store_url

    async def test_an_ica_url_at_another_butik_is_refused(self, client, session_factory):
        """ICA prices per physical butik (the /stores/<id>/ segment), under ONE Store row.
        Host equality alone let Maxi Sandviken's history continue on Björksätra's page —
        found by the PR review of this change."""
        maxi = "https://handlaprivatkund.ica.se/stores/1003396/products/roast-n-toast/{}"
        async with session_factory() as s:
            store = (await s.execute(select(Store).where(Store.slug == "ica"))).scalar_one()
            link = await _seed_link(s, url=maxi.format(_code()))
            (
                await s.execute(select(ProductStore).where(ProductStore.id == link.id))
            ).scalar_one().store_id = store.id
            await s.commit()

        r = await client.put(
            f"/product-stores/{link.id}/url",
            json={"store_url": "https://handlaprivatkund.ica.se/stores/1004503/products/x/1"},
        )
        assert r.status_code == 400
        assert (await _reload(session_factory, link.id)).store_url == link.store_url

        same_butik = maxi.format(_code())
        r = await client.put(f"/product-stores/{link.id}/url", json={"store_url": same_butik})
        assert r.status_code == 200, r.text

    async def test_a_url_another_link_tracks_is_409(self, client, session_factory):
        async with session_factory() as s:
            taken = await _seed_link(s)
            link = await _seed_link(s)
        r = await client.put(f"/product-stores/{link.id}/url", json={"store_url": taken.store_url})
        assert r.status_code == 409
        assert (await _reload(session_factory, link.id)).store_url == link.store_url

    @pytest.mark.parametrize("bad", ["", "   ", "not a url", "ftp://www.willys.se/x"])
    async def test_a_non_url_is_refused(self, client, session_factory, bad):
        async with session_factory() as s:
            link = await _seed_link(s)
        r = await client.put(f"/product-stores/{link.id}/url", json={"store_url": bad})
        assert r.status_code == 400
        assert (await _reload(session_factory, link.id)).store_url == link.store_url

    async def test_unknown_link_is_404(self, client):
        r = await client.put(
            f"/product-stores/{uuid.uuid4()}/url",
            json={"store_url": NEW_URL.format(_code())},
        )
        assert r.status_code == 404

    async def test_a_reader_cannot_replace_a_url(self, session_factory):
        async with session_factory() as s:
            link = await _seed_link(s)
        app = create_app()

        async def reader() -> Principal:
            return Principal(email="reader@example.com", is_admin=False)

        app.dependency_overrides[get_principal] = reader
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as c:
            r = await c.put(
                f"/product-stores/{link.id}/url", json={"store_url": NEW_URL.format(_code())}
            )
        assert r.status_code == 403
        assert (await _reload(session_factory, link.id)).store_url == link.store_url
