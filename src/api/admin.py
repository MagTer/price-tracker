"""Admin API endpoints for price tracker module."""

from __future__ import annotations

import json
import logging
import os
import re
import uuid
from dataclasses import asdict
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Request, Response, UploadFile
from fastapi.responses import HTMLResponse
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from api.auth import Principal, get_principal, require_admin_for_writes, require_auth
from api.schemas import (
    BladAnalyzeRequest,
    DealResponse,
    LinkActiveUpdate,
    LinkUrlUpdate,
    ManualPricePoint,
    PricePointResponse,
    PriceWatchCreate,
    PriceWatchUpdate,
    ProductCreate,
    ProductResponse,
    ProductStoreLink,
    ProductStoreUpdate,
    ProductUpdate,
    QuickAddCreate,
    QuickAddPreview,
    StoreResponse,
)
from domain.blad import (
    fetch_offline_offer,
    match_candidates,
    offer_unit_price,
    parse_offer_code,
    parse_offline_offer,
)
from domain.categories import PRODUCT_CATEGORIES, normalize_category
from domain.deals import PRICE_LOW_WINDOW_DAYS, current_deals, observed_spans
from domain.extractors.jsonld import JsonLdExtractor
from domain.link_health import LinkHealth, broken_links
from domain.models import (
    PricePoint,
    PriceWatch,
    Product,
    ProductStore,
    Store,
    latest_point_per_link,
    link_store_name,
)
from domain.parser import PriceParser, get_api_extractor, get_html_extractor
from domain.pricing import (
    CANONICAL_UNITS,
    MAX_PACKAGE_QUANTITY,
    as_float,
    effective_price,
    normalize_amount,
    printed_measure,
    quantity_mismatch,
    rounded_unit_price,
    unit_price_py,
)
from domain.quickadd import (
    PackageGuess,
    butik_id_from_url,
    derive_unit,
    match_store_by_url,
    parse_package_from_name,
    strip_brand_from_name,
    suggest_existing_products,
    suggest_sibling_links,
    suggest_store_label,
)
from domain.result import ProductGoneError, StoreBlockedError
from domain.schedule import (
    STORE_TIMEZONE,
    effective_schedule,
    is_inherited,
    next_check_time_for_link,
)
from domain.service import (
    PriceTrackerService,
    StoreAddressError,
    perform_price_check,
    price_history_rows,
)
from domain.stats import build_statistics, product_offer_occasions
from domain.tenant import DEFAULT_TENANT_ID
from domain.validation import data_quality
from infra.db import async_session_factory
from infra.logbuffer import get_log_buffer
from infra.providers import (
    get_block_registry,
    get_check_log,
    get_fetcher,
    get_leaflet,
    get_rate_limiter,
)

LOGGER = logging.getLogger(__name__)

# Interactive fetches (quick-add preview, first check, manual re-check) go through the
# SAME per-store politeness ledger as the scheduler so they cannot burst a store's WAF
# (see infra.rate_limiter). A short spacing — a mashed "förhandsgranska" button or the
# scheduler landing on the same store a second earlier no longer fires back-to-back —
# capped so a human never waits on a background reservation more than QUICKADD_MAX_WAIT.
QUICKADD_RATE_LIMIT_DELAY = float(os.getenv("QUICKADD_RATE_LIMIT_DELAY", "5"))
QUICKADD_MAX_WAIT = float(os.getenv("QUICKADD_MAX_WAIT", "10"))
# Random 0..this on top of the interactive spacing so even the manual path isn't clockwork-even.
# Small — it only moves the NEXT slot out, never the current caller's wait (max_wait still holds).
QUICKADD_RATE_LIMIT_JITTER = float(os.getenv("QUICKADD_RATE_LIMIT_JITTER", "3"))

# While the operator sits adding products, the background scheduler is silenced for a window
# that each add (preview or confirm) pushes forward — the manual preview fetches plus the
# scheduler grabbing the freshly-due new links are exactly the same-store burst that trips
# ICA's WAF. Auto-resumes this many minutes after the last add; no button to remember.
SCHEDULER_ADD_PAUSE_MINUTES = float(os.getenv("SCHEDULER_ADD_PAUSE_MINUTES", "60"))

_CENT = Decimal("0.01")


def _product_gone(e: ProductGoneError) -> HTTPException:
    """The preview's answer when the store itself says the pasted product does not exist.

    It used to fall through to an LLM that guessed an identity off the page — for a JYSK
    article gone from its group that is a SIBLING's name, offered in an editable form as
    if it were the product pasted. Saying so is the answer the operator can act on.
    """
    LOGGER.info("Quick-add preview: product gone - %s", e)
    return HTTPException(status_code=404, detail=f"Produkten finns inte hos butiken ({e})")


def _guard_store_not_blocked(store: Store) -> None:
    """Refuse an interactive fetch while the store's circuit breaker is open.

    The breaker used to be scheduler-private, so a bot wall silenced only background checks
    while the portal's buttons kept firing at the store — and those are exactly the requests a
    human repeats when a page says "kunde inte hämta sidan". Against a WAF that flags IPs,
    retrying during a challenge is what keeps the flag alive. Checked BEFORE the politeness
    ledger so a blocked store costs no wait either.

    Raises 503 with Retry-After so the browser (and any future MCP caller) gets a machine-
    readable "come back later" rather than a generic failure.
    """
    until = get_block_registry().blocked_until(store.id)
    if until is None:
        return
    retry_after = max(1, int((until - datetime.now(UTC).replace(tzinfo=None)).total_seconds()))
    minutes = max(1, round(retry_after / 60))
    LOGGER.info(
        "Refusing interactive fetch to %s — circuit breaker open until %s",
        store.name,
        until,
    )
    raise HTTPException(
        status_code=503,
        detail=(
            f"{store.name} blockerar oss just nu (botskydd). "
            f"Vi pausar alla anrop dit i ca {minutes} min — försök igen efter det."
        ),
        headers={"Retry-After": str(retry_after)},
    )


async def _record_store_outcome(
    store: Store, *, blocked: bool, success: bool, source: str, log_attempt: bool = False
) -> None:
    """Feed an interactive fetch's result back into the SHARED circuit breaker.

    Without this the breaker only ever learned about blocks the scheduler found, so a manual
    re-check that hit a wall left the scheduler poking the same store a minute later.

    ``log_attempt`` additionally records the fetch in ``check_attempts``, and is for the
    QUICK-ADD PREVIEW only: it fetches before any link exists, so it never passes through
    perform_price_check (which records every other caller from one place) — yet it is real
    load on the store and real WAF exposure, and leaving it out would understate what we cost
    a store on the exact days products get added. Every other caller here must leave it False
    or its check lands in the table twice.
    """
    registry = get_block_registry()
    if blocked:
        registry.record_block(store.id, store_name=store.name, source=source)
    elif success:
        registry.record_success(store.id, store_name=store.name)

    if log_attempt:
        # Awaited, not detached: this runs on paths that raise an HTTPException on the very
        # next line, and a fire-and-forget task there can be garbage-collected before it runs
        # (and in tests, outrun the fixture that owns the database). CheckAttemptLog owns its
        # own transaction and never raises, so awaiting it cannot fail the request either.
        await get_check_log().record(
            store_id=store.id,
            product_store_id=None,
            outcome="blocked" if blocked else ("ok" if success else "fetch_failed"),
            source=source,
        )


def _extend_scheduler_pause(request: Request) -> None:
    """Push the scheduler's background-check pause forward on an add. No-op if no scheduler is
    wired (tests, health probes). See SCHEDULER_ADD_PAUSE_MINUTES."""
    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler is not None:
        scheduler.pause_for(timedelta(minutes=SCHEDULER_ADD_PAUSE_MINUTES))


def _read_app_version() -> str:
    """The running app's version, for the sidebar footer.

    Installed metadata first (the Docker image); pyproject.toml as the dev fallback, so
    the footer matches the tag-source-of-truth rule ("the version in pyproject.toml IS
    the tag") in every environment. Empty string — footer shows no version — only if
    both fail.
    """
    try:
        from importlib.metadata import version

        return version("price-tracker")
    except Exception:  # noqa: S110 - PackageNotFoundError or broken metadata
        pass
    try:
        import tomllib

        pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
        return str(tomllib.loads(pyproject.read_text())["project"]["version"])
    except Exception:
        return ""


_APP_VERSION = _read_app_version()


def _link_payload(
    ps: ProductStore,
    store: Store,
    latest_price: PricePoint | None,
    health: LinkHealth | None,
) -> dict[str, str | int | None | float | bool]:
    """One link's wire shape — the ONE builder behind every `stores` array we emit.

    It was written twice (the list route and the detail route), byte for byte. Two copies of a
    wire contract drift, and this one already has form: the price-history route's own duplicate
    query is what silently dropped the package fields (see AGENTS.md, Gotcha 4).
    """
    return {
        "product_store_id": str(ps.id),
        "store_id": str(ps.store_id),
        # The LINK's display name (label wins over chain) — two ICA-butik links must not
        # both render as "ICA".
        "store_name": link_store_name(ps, store),
        # The raw label separately, so edit dialogs can tell label from chain fallback.
        "store_label": ps.store_label,
        "store_slug": store.slug,
        "store_url": ps.store_url,
        # Raw override fields plus the resolved schedule — same shape as the links route.
        "check_frequency_hours": ps.check_frequency_hours,
        "check_weekdays": ps.check_weekdays,
        "schedule_inherited": is_inherited(ps),
        "effective_check_weekdays": effective_schedule(ps, store)[0],
        "effective_check_frequency_hours": effective_schedule(ps, store)[1],
        "store_schedule": {
            "weekdays": store.check_weekdays or [],
            "frequency_hours": store.check_frequency_hours,
        },
        "last_checked_at": ps.last_checked_at.isoformat() if ps.last_checked_at else None,
        # The package is the LINK's, not the product's.
        "package_size": ps.package_size,
        "package_quantity": as_float(ps.package_quantity),
        "scraped_package_quantity": as_float(ps.scraped_package_quantity),
        "price_sek": (
            float(latest_price.price_sek) if latest_price and latest_price.price_sek else None
        ),
        "offer_price_sek": (as_float(latest_price.offer_price_sek) if latest_price else None),
        # What the package COSTS today: coalesce(offer, price). The links panel prints this
        # and sorts on it — it used to print `price_sek` beside a kr/enhet computed from the
        # effective price, so a campaign link read "129 kr · 0,68 kr/st" (= 90/132), two
        # cells about one link disagreeing by the whole discount while the campaign itself
        # was nowhere on the row. pricing.effective_price is THE definition; never re-derive.
        "effective_price_sek": (as_float(effective_price(latest_price)) if latest_price else None),
        # COMPUTED from the link's own quantity (04.1 D-03) — the comparable number.
        "unit_price_sek": rounded_unit_price(effective_price(latest_price), ps.package_quantity),
        # What the STORE printed (04.1 D-05) — display only, never sorted on. The measure rides
        # WITH it: that figure is in the store's own unit, not the product's, so a bare
        # number beside our kr/enhet is two units stacked in one row saying nothing about
        # which is which. None = the extractor recorded no code; the UI then stays silent
        # rather than labelling it with the product's unit, which would be a false claim.
        "store_unit_price_sek": (
            as_float(latest_price.store_unit_price_sek) if latest_price else None
        ),
        "store_unit_price_unit": (printed_measure(latest_price.raw_data) if latest_price else None),
        "in_stock": latest_price.in_stock if latest_price else None,
        # 04.1 D-02's visible flag: a link may be saved without an amount, but it is never
        # SILENTLY blank.
        "needs_amount": ps.package_quantity is None,
        # 04.1 D-09's derived, self-clearing flag — never persisted as a boolean.
        "quantity_mismatch": quantity_mismatch(ps),
        # v0.40.0: the last N non-blocked attempts all failed (domain/link_health.py is
        # THE judgement). Derived and self-clearing like quantity_mismatch.
        "is_broken": health is not None,
        "broken_detail": health.last_detail if health is not None else None,
        # price-tracker:ADR-001: a paused link is still listed (its history is there) but is
        # not checked.
        "is_active": ps.is_active,
    }


def _sorted_links(
    rows: list[tuple[ProductStore, Store, PricePoint | None]],
    broken: dict[uuid.UUID, LinkHealth],
) -> list[dict[str, str | int | None | float | bool]]:
    """Links, cheapest kr/unit first, links with no amount last — the same order the domain
    service already emits (`unit_price_expr(...).asc().nulls_last()`).

    Both routes used to return whatever order Postgres happened to hand back: no ORDER BY at
    all. That is not "unsorted", it is *arbitrary and unstable* — it can change under the same
    data — and the frontend was reading `stores[0]` as if it meant something.

    Sorted on the UNROUNDED Decimal (pricing.unit_price_py), not on the rounded float in the
    payload: round first and two genuinely different prices tie, then fall through to the
    tiebreak and swap places for no reason. Ties break on store name, then link id, so equal
    prices hold still between renders.
    """
    return [
        _link_payload(ps, store, pp, broken.get(ps.id))
        for ps, store, pp in sorted(
            rows,
            key=lambda row: (
                unit_price_py(effective_price(row[2]), row[0].package_quantity) is None,
                unit_price_py(effective_price(row[2]), row[0].package_quantity) or Decimal(0),
                row[1].name,
                str(row[0].id),
            ),
        )
    ]


# No path prefix: the /admin prefix was a holdover from the source platform
# where OpenWebUI owned "/" — standalone, this UI+API is the whole app.
router = APIRouter(
    tags=["price-tracker"],
    # ONE gate for every route on this router: it authenticates the caller AND refuses
    # any state-changing method from a non-admin. Deny-by-default and keyed on the HTTP
    # method, so a new endpoint is covered the moment it is written — there is no
    # per-route marker to forget. Reads (the 11 GETs, /export and /logs included) are
    # open to everyone the Entra gate let in; the 14 writes are the admin's alone.
    dependencies=[Depends(require_admin_for_writes)],
)


def get_price_tracker_service() -> PriceTrackerService:
    """Get PriceTrackerService instance."""
    return PriceTrackerService(async_session_factory)


async def get_db() -> AsyncSession:
    async with async_session_factory() as session:
        yield session


EMAIL_PATTERN = re.compile(r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$")


def require_default_tenant(tenant_id: str) -> uuid.UUID:
    """Validate a client-supplied tenant id against the single-tenant constant.

    Raises:
        HTTPException 400: malformed UUID.
        HTTPException 403: valid UUID but not the seeded tenant.
    """
    try:
        tenant_uuid = uuid.UUID(tenant_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail="Ogiltigt format på tenant_id") from e
    if tenant_uuid != DEFAULT_TENANT_ID:
        raise HTTPException(
            status_code=403,
            detail="Åtkomst nekad: du kan bara agera i din egen kontext",
        )
    return tenant_uuid


def sanitize_log(value: Any) -> str:
    """Sanitize a value for safe logging."""
    if value is None:
        return "None"
    s = str(value)
    if len(s) > 64:
        s = s[:61] + "..."
    return s


@router.get("/stores", response_model=list[StoreResponse])
async def list_stores(session: AsyncSession = Depends(get_db)) -> list[StoreResponse]:
    """List all configured stores.
        List of store information including slug, type, and status.

    Security:
        Requires IAP header auth (X-Auth-Request-Email).
    """
    try:
        stmt = select(Store).where(Store.is_active.is_(True)).order_by(Store.name)
        result = await session.execute(stmt)
        stores = result.scalars().all()

        return [
            StoreResponse(
                id=str(store.id),
                name=store.name,
                slug=store.slug,
                store_type=store.store_type,
                base_url=store.base_url,
                is_active=store.is_active,
            )
            for store in stores
        ]
    except Exception as e:
        LOGGER.exception("Failed to list stores")
        raise HTTPException(status_code=500, detail="Failed to list stores") from e


@router.get("/products", response_model=list[ProductResponse])
async def list_products(
    search: str | None = None,
    store_id: str | None = None,
    tenant_id: str | None = None,
    session: AsyncSession = Depends(get_db),
) -> list[ProductResponse]:
    """List products with optional search/filter.

    Args:
        search: Search term for product name or brand.
        store_id: Filter by specific store UUID.
        tenant_id: Filter by user context UUID (shows only products with watches in that context).
        session: Database session.

    Returns:
        List of products with linked stores.

    Security:
        Requires IAP header auth (X-Auth-Request-Email).
        Users can only query their own tenant_id.
    """
    try:
        # Build query with proper join handling
        stmt = select(Product)

        # Apply context filter: show products owned by this context. THE guard is
        # require_default_tenant — this was one of two inline hand-rolled copies.
        if tenant_id:
            stmt = stmt.where(Product.tenant_id == require_default_tenant(tenant_id))

        # Apply search filter
        if search:
            from sqlalchemy import or_

            search_term = f"%{search}%"
            stmt = stmt.where(
                or_(
                    Product.name.ilike(search_term),
                    Product.brand.ilike(search_term),
                )
            )

        # Apply store filter
        if store_id:
            try:
                store_uuid = uuid.UUID(store_id)
                stmt = stmt.join(ProductStore, Product.id == ProductStore.product_id)
                stmt = stmt.where(ProductStore.store_id == store_uuid).distinct()
            except ValueError as e:
                raise HTTPException(status_code=400, detail="Ogiltigt format på store_id") from e

        stmt = stmt.order_by(Product.name)
        result = await session.execute(stmt)
        products = result.scalars().all()

        # Batch-fetch store links, latest prices and link health (avoids N+1 per product)
        product_ids = [product.id for product in products]
        ps_by_product: dict[uuid.UUID, list[tuple[ProductStore, Store]]] = {}
        latest_by_ps: dict[uuid.UUID, PricePoint] = {}
        broken: dict[uuid.UUID, LinkHealth] = {}
        if product_ids:
            ps_stmt = (
                select(ProductStore, Store)
                .join(Store, ProductStore.store_id == Store.id)
                .where(ProductStore.product_id.in_(product_ids))
            )
            ps_result = await session.execute(ps_stmt)
            for ps, store in ps_result.all():
                ps_by_product.setdefault(ps.product_id, []).append((ps, store))

            ps_ids = [ps.id for rows in ps_by_product.values() for ps, _ in rows]
            if ps_ids:
                latest_pp, rn = latest_point_per_link()
                latest_result = await session.execute(
                    select(latest_pp).where(rn == 1).where(latest_pp.product_store_id.in_(ps_ids))
                )
                for pp in latest_result.scalars().all():
                    latest_by_ps[pp.product_store_id] = pp

                broken = await broken_links(session, ps_ids)

        product_responses: list[ProductResponse] = []
        for product in products:
            stores_data = _sorted_links(
                [
                    (ps, store, latest_by_ps.get(ps.id))
                    for ps, store in ps_by_product.get(product.id, [])
                ],
                broken,
            )

            product_responses.append(
                ProductResponse(
                    id=str(product.id),
                    name=product.name,
                    brand=product.brand,
                    category=product.category,
                    unit=product.unit,
                    stores=stores_data,
                )
            )

        return product_responses
    except HTTPException:
        raise
    except Exception as e:
        LOGGER.exception("Failed to list products")
        raise HTTPException(status_code=500, detail="Failed to list products") from e


@router.post(
    "/products",
    status_code=201,
)
async def create_product(
    data: ProductCreate,
    admin_email: str = Depends(require_auth),
    service: PriceTrackerService = Depends(get_price_tracker_service),
) -> dict[str, str]:
    """Create a new product to track.

    A product is the abstract good (name, brand, category, and its canonical comparison
    `unit`). Its package listings — the 24-pack, the 500 ml bottle — live on the STORE LINKS,
    so the same good may be tracked at several sizes in the same store.

    Products are scoped to the authenticated user's context for multi-tenancy.

    Args:
        data: Product creation data.
        session: Database session.
        service: Price tracker service.

    Returns:
        Dictionary with product_id and success message.

    Security:
        Requires IAP header auth (X-Auth-Request-Email).
    """
    # The same gate quick-add applies (and PUT deliberately cannot repair): unit is
    # immutable once set because every link's quantity is scaled in it, so a product
    # created as "ml" or "gram" flags a unit conflict on every scrape forever and the
    # only remedy is delete-and-recreate, losing all history.
    if data.unit is not None and data.unit not in CANONICAL_UNITS:
        raise HTTPException(
            status_code=400,
            detail=f"unit måste vara en av: {', '.join(CANONICAL_UNITS)}",
        )
    try:
        # Absent tenant_id = the seeded single-tenant constant. The client used to be
        # REQUIRED to echo a UUID the server already knows and refuses any other value
        # of — a hardcoded literal in the JS for nothing.
        tenant_uuid = (
            require_default_tenant(data.tenant_id) if data.tenant_id else DEFAULT_TENANT_ID
        )

        product = await service.create_product(
            tenant_id=tenant_uuid,
            name=data.name,
            brand=data.brand,
            category=data.category,
            unit=data.unit,
        )
        return {"product_id": str(product.id), "message": "Product created successfully"}
    except HTTPException:
        raise
    except Exception as e:
        LOGGER.exception("Failed to create product")
        raise HTTPException(status_code=500, detail="Failed to create product") from e


@router.post("/quick-add/preview")
async def quick_add_preview(
    request: Request,
    data: QuickAddPreview,
    session: AsyncSession = Depends(get_db),
    admin_email: str = Depends(require_auth),
) -> dict[str, Any]:
    """Everything quick-add can infer from one pasted URL — a suggestion bundle, no writes.

    Extraction ladder for identity (name/brand): store API, store page-state, then the
    JSON-LD Product node. Nothing found leaves the fields empty for the operator — no model
    guesses an identity (v0.66.0). Store matching and package/unit derivation are pure
    coded logic (domain.quickadd).

    Every field in the response lands in an EDITABLE preview form. The human confirm step
    is deliberate: it is the carousel guard (JSON-LD's name-overlap sanity check cannot run
    without a tracked name) and the place where "new product" vs "new link on an existing
    product" gets decided — the choice that keeps quick-add from rebuilding the
    one-product-per-pack-size world 04.1 abolished.

    Security:
        Requires IAP header auth (X-Auth-Request-Email).
    """
    url = (data.url or "").strip()
    if not url.lower().startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="Ange en fullständig produkt-URL (https://…)")

    # An adding session has begun: silence the background scheduler so its checks do not race
    # this preview's fetch (and the soon-to-be-due new links) into the store's WAF.
    _extend_scheduler_pause(request)

    try:
        stores_stmt = select(Store).where(Store.is_active.is_(True))
        stores = list((await session.execute(stores_stmt)).scalars().all())
        store = match_store_by_url(url, stores)
        if store is None:
            names = ", ".join(sorted(s.name for s in stores))
            raise HTTPException(
                status_code=422,
                detail=f"URL:en matchar ingen av butikerna ({names})",
            )

        # store_url is the link's natural key (globally unique) — an already-tracked URL
        # short-circuits BEFORE the fetch: no page load, just the answer.
        dup_stmt = (
            select(Product.id, Product.name)
            .join(ProductStore, ProductStore.product_id == Product.id)
            .where(ProductStore.store_url == url)
        )
        dup = (await session.execute(dup_stmt)).first()
        if dup:
            return {
                "url": url,
                "store": {"id": str(store.id), "name": store.name, "slug": store.slug},
                "already_tracked": {"product_id": str(dup[0]), "product_name": dup[1]},
            }

        # Circuit breaker BEFORE the ledger: a walled store costs neither a request nor a wait.
        _guard_store_not_blocked(store)
        await get_rate_limiter().acquire(
            store.id,
            QUICKADD_RATE_LIMIT_DELAY,
            max_wait=QUICKADD_MAX_WAIT,
            jitter=QUICKADD_RATE_LIMIT_JITTER,
        )

        name: str | None = None
        brand: str | None = None
        category: str | None = None
        price: Any = None
        in_stock: bool | None = None
        source: str | None = None
        guess = parse_package_from_name(None)

        # API-FIRST, mirroring the price-check ladder: a store with a structured API (Willys)
        # is a client-rendered SPA whose HTML carries no JSON-LD and no price — the HTML
        # ladder below sees an empty shell. Read identity + package straight off the API.
        api_extractor = get_api_extractor(store.slug)
        if api_extractor is not None:
            try:
                api_meta = await api_extractor.extract_metadata(url)
            except ProductGoneError as e:
                raise _product_gone(e) from e
            except StoreBlockedError as e:
                # The API tier hit the wall. It used to return None here, which fell through
                # to the page fetch below — a SECOND request at the host that just walled the
                # first — and only that one tripped the breaker. Trip it now and answer with
                # the same 503 + Retry-After the next click would get.
                await _record_store_outcome(
                    store, blocked=True, success=False, source="quick-add-preview", log_attempt=True
                )
                _guard_store_not_blocked(store)
                raise HTTPException(status_code=502, detail=f"Kunde inte hämta sidan: {e}") from e
            if api_meta is not None:
                # The API answered — the store is talking to us; reset the breaker's escalation.
                await _record_store_outcome(
                    store, blocked=False, success=True, source="quick-add-preview", log_attempt=True
                )
                name = api_meta.name
                brand = api_meta.brand
                category = api_meta.category
                price = api_meta.price_sek
                in_stock = api_meta.in_stock
                source = api_meta.source
                if api_meta.package_amount is not None:
                    guess = PackageGuess(
                        amount=api_meta.package_amount,
                        entry_unit=api_meta.package_unit,
                        pack_size=api_meta.pack_size,
                        label=(f"{api_meta.package_amount} {api_meta.package_unit or ''}".strip()),
                    )

        if name is None:
            # No structured API (the four JSON-LD stores), or the API missed: fetch the page
            # and walk the page-state → JSON-LD ladder. Nothing found leaves the form empty
            # for the operator to fill: no model guesses an identity here (v0.66.0).
            fetch_result = await get_fetcher().fetch(url)
            if not fetch_result.get("ok"):
                # Recorded for EVERY failure, not just a wall: a blocked fetch feeds the
                # SHARED breaker (and says so in Swedish — the old "Kunde inte hämta sidan:
                # blocked (HTTP 202)" invited a retry, the single worst response to a WAF
                # challenge), while a plain 404 changes no breaker state but is still an
                # attempt that happened. blocked=False, success=False touches neither branch.
                blocked = bool(fetch_result.get("blocked"))
                await _record_store_outcome(
                    store,
                    blocked=blocked,
                    success=False,
                    source="quick-add-preview",
                    log_attempt=True,
                )
                if blocked:
                    _guard_store_not_blocked(store)
                raise HTTPException(
                    status_code=502,
                    detail=f"Kunde inte hämta sidan: {fetch_result.get('error')}",
                )
            await _record_store_outcome(
                store, blocked=False, success=True, source="quick-add-preview", log_attempt=True
            )

            html = fetch_result.get("html") or ""

            # Store-HTML tier, mirroring the price-check ladder: Rusta's CURRENT_PAGE state
            # carries the package text (subTitle) and brand that its bare JSON-LD names drop,
            # so the preview form arrives prefilled instead of asking the user to type them.
            html_extractor = get_html_extractor(store.slug)
            if html_extractor is not None and html:
                try:
                    page_meta = html_extractor.extract_metadata_from_html(html, url)
                except ProductGoneError as e:
                    raise _product_gone(e) from e
                if page_meta is not None:
                    name = page_meta.name
                    brand = page_meta.brand
                    price = page_meta.price_sek
                    in_stock = page_meta.in_stock
                    source = page_meta.source
                    if page_meta.package_amount is not None or page_meta.pack_size is not None:
                        guess = PackageGuess(
                            amount=page_meta.package_amount,
                            entry_unit=page_meta.package_unit,
                            pack_size=page_meta.pack_size,
                            label=(
                                f"{page_meta.package_amount} {page_meta.package_unit or ''}".strip()
                                if page_meta.package_amount is not None
                                else None
                            ),
                        )

            if name is None:
                extractor = JsonLdExtractor()
                meta = extractor.extract_product_metadata(html) if html else None
                # No product_name yet, so the name-overlap sanity check is skipped — acceptable
                # because this price is preview display only; the recorded first price comes
                # from perform_price_check after confirm.
                price_result = extractor.extract_from_html(html) if html else None

                name = meta.get("name") if meta else None
                brand = meta.get("brand") if meta else None
                price = price_result.price_sek if price_result else None
                in_stock = price_result.in_stock if price_result else None
                source = "jsonld" if name else None
                guess = parse_package_from_name(name)

        # The suggested name is the abstract good — strip a brand the source (a JSON-LD or
        # page-state title) folded into it, so it does not double-print beside the brand
        # column. The operator still sees and can edit it in the confirm dialog.
        name = strip_brand_from_name(name, brand)

        suggested_unit = derive_unit(guess.entry_unit, guess.pack_size)
        package_quantity = normalize_amount(guess.amount, guess.entry_unit, suggested_unit)

        products = list((await session.execute(select(Product))).scalars().all())
        candidates = [
            {"id": str(p.id), "name": p.name, "brand": p.brand, "unit": p.unit} for p in products
        ]
        suggestions = suggest_existing_products(name, candidates)

        # Sister-butik candidates (same product page, /stores/<id>/ swapped — verified
        # live 2026-07-21) — offered as a pre-checked choice in the confirm step; each
        # accepted sibling is verified by its own first fetch before it is kept.
        sibling_payload = []
        for sibling in suggest_sibling_links(url, store.name):
            tracked = (
                await session.execute(
                    select(ProductStore.id).where(ProductStore.store_url == sibling.url)
                )
            ).first() is not None
            sibling_payload.append(
                {
                    "url": sibling.url,
                    "store_label": sibling.store_label,
                    "already_tracked": tracked,
                }
            )

        return {
            "url": url,
            "store": {"id": str(store.id), "name": store.name, "slug": store.slug},
            "already_tracked": None,
            # Per-butik label from the URL's /stores/<id>/ segment (ICA prices per butik).
            # None for nationally-priced chains — the chain name suffices there.
            "suggested_store_label": suggest_store_label(url, store.name),
            # The store's own schedule, for the confirm step's read-only info line — the
            # link INHERITS it (quick-add never sets a per-link schedule; the override
            # lives in the link-edit dialog for the rare case that earns one).
            "store_schedule": {
                "weekdays": store.check_weekdays or [],
                "frequency_hours": store.check_frequency_hours,
            },
            "name": name,
            "brand": brand,
            "category": category,
            "suggested_unit": suggested_unit,
            "package_size": guess.label,
            "package_quantity": as_float(package_quantity),
            "price_sek": as_float(price),
            "in_stock": in_stock,
            "source": source,
            "existing_products": suggestions,
            "sibling_links": sibling_payload,
        }
    except HTTPException:
        raise
    except Exception as e:
        LOGGER.exception("Quick-add preview failed for %s", sanitize_log(url))
        raise HTTPException(status_code=500, detail="Quick-add preview failed") from e


@router.post("/quick-add", status_code=201)
async def quick_add(
    request: Request,
    data: QuickAddCreate,
    session: AsyncSession = Depends(get_db),
    service: PriceTrackerService = Depends(get_price_tracker_service),
    admin_email: str = Depends(require_auth),
) -> dict[str, Any]:
    """Confirm a quick-add: product (new or existing) + link + first check, one call.

    Composes the SAME service methods as the manual flow (create_product,
    link_product_store) and the SAME check flow (perform_price_check) — quick-add adds no
    second write path. The first check also drives the 04.1 D-07 package autofill, so a link
    confirmed without a quantity usually comes back from this call with one.

    Failure semantics: creation is the task, the first check is best-effort. A fetch or
    extraction failure after a successful create returns 201 with ``check.success=false``
    — the scheduler retries later; the product and link exist either way.

    Security:
        Requires IAP header auth (X-Auth-Request-Email).
    """
    # Same guards as the manual link endpoint — quick-add must not be a validation bypass.
    # (No schedule guards: quick-add creates the link INHERITING the store's schedule.)
    if data.package_quantity is not None and data.package_quantity <= 0:
        raise HTTPException(status_code=400, detail="package_quantity måste vara positiv")
    if data.unit is not None and data.unit not in CANONICAL_UNITS:
        raise HTTPException(
            status_code=400,
            detail=f"unit måste vara en av: {', '.join(CANONICAL_UNITS)}",
        )
    if data.product_id is None and not (data.name or "").strip():
        raise HTTPException(status_code=400, detail="Produktnamn krävs för en ny produkt")
    try:
        uuid.UUID(data.store_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail="Ogiltigt format på store_id") from e

    url = (data.url or "").strip()
    if not url.lower().startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="Ange en fullständig produkt-URL (https://…)")

    # Keep the background scheduler silent while the operator is adding (extends the window the
    # preview opened) — the new link is immediately due, and the scheduler grabbing it mid-session
    # is the same-store burst to avoid.
    _extend_scheduler_pause(request)

    try:
        # Duplicate check BEFORE creating the product, so a duplicate URL cannot leave an
        # orphaned just-created product behind (the IntegrityError arm below is the
        # race-window backstop, not the primary guard).
        dup_stmt = select(ProductStore.id).where(ProductStore.store_url == url)
        if (await session.execute(dup_stmt)).first() is not None:
            raise HTTPException(
                status_code=409,
                detail="Den här butiks-URL:en bevakas redan — varje länk har sin egen URL",
            )

        created_product = False
        if data.product_id is not None:
            try:
                product_uuid = uuid.UUID(data.product_id)
            except ValueError as e:
                raise HTTPException(status_code=400, detail="Ogiltigt format på product_id") from e
            existing = (
                await session.execute(select(Product).where(Product.id == product_uuid))
            ).scalar_one_or_none()
            if existing is None:
                raise HTTPException(status_code=404, detail="Produkten hittades inte")
            product_id = str(existing.id)
        else:
            product = await service.create_product(
                tenant_id=DEFAULT_TENANT_ID,
                name=data.name.strip(),
                brand=(data.brand or "").strip() or None,
                category=(data.category or "").strip() or None,
                unit=data.unit,
            )
            product_id = str(product.id)
            created_product = True

        package_qty = Decimal(str(data.package_quantity)) if data.package_quantity else None
        try:
            product_store = await service.link_product_store(
                product_id=product_id,
                store_id=data.store_id,
                store_url=url,
                package_size=data.package_size,
                package_quantity=package_qty,
                store_label=(data.store_label or "").strip() or None,
            )
        except StoreAddressError as e:
            if created_product:
                await service.delete_product(product_id)
            raise HTTPException(status_code=400, detail=str(e)) from e
        except IntegrityError as e:
            if created_product:
                await service.delete_product(product_id)
            raise HTTPException(
                status_code=409,
                detail="Den här butiks-URL:en bevakas redan — varje länk har sin egen URL",
            ) from e
        except Exception:
            if created_product:
                await service.delete_product(product_id)
            raise

        check: dict[str, Any] | None = None
        if data.run_first_check:
            check = await _run_first_check(session, product_store.id)

        sibling_links: list[dict[str, Any]] = []
        if data.add_siblings:
            sibling_links = await _add_sibling_links(
                session=session,
                service=service,
                product_id=product_id,
                data=data,
                url=url,
            )

        return {
            "product_id": product_id,
            "product_store_id": str(product_store.id),
            "created_product": created_product,
            "check": check,
            "sibling_links": sibling_links,
            "message": "Produkt och länk skapade",
        }
    except HTTPException:
        raise
    except Exception as e:
        LOGGER.exception("Quick-add failed for %s", sanitize_log(url))
        raise HTTPException(status_code=500, detail="Quick-add failed") from e


async def _add_sibling_links(
    *,
    session: AsyncSession,
    service: PriceTrackerService,
    product_id: str,
    data: QuickAddCreate,
    url: str,
) -> list[dict[str, Any]]:
    """Create the sister-butik links for a just-confirmed quick-add (best-effort).

    A sibling is a CANDIDATE, not a fact: the URL swap almost always holds (chain-wide
    product ids, verified live), but the assortment may differ per butik. Siblings are
    created optimistically and left for the scheduler to check like any other link — they
    are NOT fetched here. Sister butiker share one store_id (one host + WAF), so verifying
    each inline was the very same-host burst that tripped the rate limit; and now that the
    fetcher reports a WAF block as a failed fetch, an inline check could not tell "this
    butik lacks the product" from "we are momentarily blocked", so it would wrongly delete
    valid siblings. A truly absent sibling simply keeps failing its scheduled checks.

    Never raises: the primary link is the task, siblings report their own outcome —
    ``created`` / ``already_tracked`` / ``error`` per entry.
    """
    store_name_row = (
        await session.execute(select(Store.name).where(Store.id == uuid.UUID(data.store_id)))
    ).first()
    store_name = store_name_row[0] if store_name_row else ""
    package_qty = Decimal(str(data.package_quantity)) if data.package_quantity else None

    results: list[dict[str, Any]] = []
    for sibling in suggest_sibling_links(url, store_name):
        entry: dict[str, Any] = {"url": sibling.url, "store_label": sibling.store_label}
        try:
            dup = (
                await session.execute(
                    select(ProductStore.id).where(ProductStore.store_url == sibling.url)
                )
            ).first()
            if dup is not None:
                entry["status"] = "already_tracked"
                results.append(entry)
                continue

            # Same product, same listing — the sibling inherits the primary's package
            # and cadence; only URL and butik label differ.
            product_store = await service.link_product_store(
                product_id=product_id,
                store_id=data.store_id,
                store_url=sibling.url,
                package_size=data.package_size,
                package_quantity=package_qty,
                store_label=sibling.store_label,
            )
            entry["product_store_id"] = str(product_store.id)
            entry["status"] = "created"
        except IntegrityError:
            entry["status"] = "already_tracked"
        except Exception:
            LOGGER.exception("Sibling link creation failed for %s", sanitize_log(sibling.url))
            entry["status"] = "error"
        results.append(entry)
    return results


async def _remove_link(session: AsyncSession, product_store_id: uuid.UUID) -> None:
    """Delete a just-created link again (failed sibling verification)."""
    link = (
        await session.execute(select(ProductStore).where(ProductStore.id == product_store_id))
    ).scalar_one_or_none()
    if link is not None:
        await session.delete(link)
        await session.commit()


async def _run_first_check(session: AsyncSession, product_store_id: uuid.UUID) -> dict[str, Any]:
    """Best-effort first price check for a just-created link.

    Never raises: quick-add's creation already succeeded, so a failed check reports
    ``success=false`` and leaves the link for the scheduler — the same eventual path a
    manually created link takes.
    """
    try:
        stmt = (
            select(ProductStore, Store, Product)
            .join(Store, ProductStore.store_id == Store.id)
            .join(Product, ProductStore.product_id == Product.id)
            .where(ProductStore.id == product_store_id)
        )
        row = (await session.execute(stmt)).one_or_none()
        if row is None:
            return {"success": False, "reason": "link_not_found"}

        product_store, store, product = row
        # Best-effort by contract, so a live block is reported as a skipped check rather than
        # raised: the link already exists and the scheduler will pick it up once the wall lifts.
        if get_block_registry().blocked_until(store.id) is not None:
            LOGGER.info(
                "Skipping first check for %s — %s is cooling down after a block",
                product_store_id,
                store.name,
            )
            return {"success": False, "reason": "store_blocked"}
        await get_rate_limiter().acquire(
            store.id,
            QUICKADD_RATE_LIMIT_DELAY,
            max_wait=QUICKADD_MAX_WAIT,
            jitter=QUICKADD_RATE_LIMIT_JITTER,
        )
        outcome = await perform_price_check(
            product_store=product_store,
            product=product,
            store=store,
            session=session,
            fetcher=get_fetcher(),
            parser=PriceParser(),
            leaflet=get_leaflet(),
            attempt_log=get_check_log(),
            attempt_source="quick-add",
        )
        # "Reached the store" — NOT outcome.success: a page that loaded fine but had no
        # extractable price still proves the store is answering us, and must reset the
        # breaker's escalation. Only a fetch failure leaves the strike count standing.
        await _record_store_outcome(
            store,
            blocked=outcome.blocked,
            success=outcome.failure_reason != "fetch_failed",
            source="quick-add-first-check",
        )
        if not outcome.success:
            return {"success": False, "reason": outcome.failure_reason}

        price_point = outcome.price_point
        # Response built BEFORE commit — commit expires the instances (MissingGreenlet).
        result = {
            "success": True,
            "price_sek": float(price_point.price_sek),
            "unit_price_sek": rounded_unit_price(
                effective_price(price_point), product_store.package_quantity
            ),
            "package_quantity": as_float(product_store.package_quantity),
            "offer_price_sek": as_float(price_point.offer_price_sek),
            "in_stock": price_point.in_stock,
        }
        # perform_price_check does not commit — the caller owns the transaction.
        await session.commit()
        return result
    except Exception:
        LOGGER.exception("First check failed for new link %s", product_store_id)
        return {"success": False, "reason": "error"}


@router.get(
    "/products/{product_id}",
    response_model=ProductResponse,
)
async def get_product(
    product_id: str,
    session: AsyncSession = Depends(get_db),
) -> ProductResponse:
    """Get a product by ID.

    Args:
        product_id: Product UUID.
        session: Database session.

    Returns:
        Product data with linked stores.

    Security:
        Requires IAP header auth (X-Auth-Request-Email).
    """
    try:
        product_uuid = uuid.UUID(product_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail="Ogiltigt format på product_id") from e

    try:
        stmt = select(Product).where(Product.id == product_uuid)
        result = await session.execute(stmt)
        product = result.scalar_one_or_none()

        if not product:
            raise HTTPException(status_code=404, detail="Produkten hittades inte")

        # Get linked stores
        ps_stmt = (
            select(ProductStore, Store)
            .join(Store, ProductStore.store_id == Store.id)
            .where(ProductStore.product_id == product.id)
        )
        ps_result = await session.execute(ps_stmt)
        ps_rows = ps_result.all()

        rows: list[tuple[ProductStore, Store, PricePoint | None]] = []
        for ps, store in ps_rows:
            # Get latest price point for this product-store
            price_stmt = (
                select(PricePoint)
                .where(PricePoint.product_store_id == ps.id)
                .order_by(PricePoint.checked_at.desc())
                .limit(1)
            )
            price_result = await session.execute(price_stmt)
            rows.append((ps, store, price_result.scalar_one_or_none()))

        stores_data = _sorted_links(rows, await broken_links(session, [ps.id for ps, _ in ps_rows]))

        return ProductResponse(
            id=str(product.id),
            name=product.name,
            brand=product.brand,
            category=product.category,
            unit=product.unit,
            stores=stores_data,
        )
    except HTTPException:
        raise
    except Exception as e:
        LOGGER.exception("Failed to get product %s", sanitize_log(product_id))
        raise HTTPException(status_code=500, detail="Failed to retrieve product") from e


@router.get("/products/{product_id}/links")
async def get_product_links(
    product_id: str,
    service: PriceTrackerService = Depends(get_price_tracker_service),
) -> list[dict[str, Any]]:
    """The product page's data source (04.1 D-12): one row per LINK, cheapest per unit first.

    This is the view that answers the phase's whole question — "which pack size at which store
    is cheapest per roll". The ordering is the SERVICE's (computed kr/unit ascending, links
    still needing an amount last); this endpoint renders it and must never re-sort, because the
    only comparable unit price is the computed one and the domain owns that definition.

    Each row carries the package label and quantity, the page's own last reading of that
    quantity, both unit prices in separate keys (computed vs store-printed), and the two
    derived flags `needs_amount` (04.1 D-02) and `quantity_mismatch` (04.1 D-09).

    Args:
        product_id: Product UUID.
        service: Price tracker service.

    Returns:
        Link rows, cheapest computed unit price first.

    Security:
        Requires IAP header auth (X-Auth-Request-Email).
    """
    try:
        uuid.UUID(product_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail="Ogiltigt format på product_id") from e

    try:
        return await service.get_links_for_product(product_id)
    except HTTPException:
        raise
    except Exception as e:
        LOGGER.exception("Failed to get links for product %s", sanitize_log(product_id))
        raise HTTPException(status_code=500, detail="Failed to retrieve product links") from e


@router.put("/products/{product_id}")
async def update_product(
    product_id: str,
    data: ProductUpdate,
    session: AsyncSession = Depends(get_db),
):
    """Update an existing product.

    Args:
        product_id: Product UUID.
        data: Product update data (only provided fields are updated).
        session: Database session.

    Returns:
        Success message.

    Security:
        Requires IAP header auth (X-Auth-Request-Email).
    """
    try:
        product_uuid = uuid.UUID(product_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail="Ogiltigt format på product_id") from e

    try:
        stmt = select(Product).where(Product.id == product_uuid)
        result = await session.execute(stmt)
        product = result.scalar_one_or_none()

        if not product:
            raise HTTPException(status_code=404, detail="Produkten hittades inte")

        # Update only provided fields. A blank name is a delete-by-accident, not an edit —
        # brand/category clear on empty string, the name never does.
        if data.name is not None:
            if not data.name.strip():
                raise HTTPException(status_code=400, detail="Produktnamnet kan inte vara tomt")
            product.name = data.name.strip()
        if data.brand is not None:
            product.brand = data.brand if data.brand else None
        if data.category is not None:
            product.category = normalize_category(data.category)
        # `unit` is NOT updatable (locked in the schema): every link's package_quantity and
        # the whole kr/unit history are expressed in it — changing unit = delete + recreate.
        # Package data is edited on the LINK — see PUT /product-stores/{id}/packaging.

        await session.commit()
        return {"message": "Product updated successfully"}
    except HTTPException:
        raise
    except Exception as e:
        LOGGER.exception("Failed to update product %s", sanitize_log(product_id))
        raise HTTPException(status_code=500, detail="Failed to update product") from e


@router.post(
    "/products/{product_id}/stores",
    status_code=201,
)
async def link_product_to_store(
    request: Request,
    product_id: str,
    data: ProductStoreLink,
    service: PriceTrackerService = Depends(get_price_tracker_service),
) -> dict[str, str]:
    """Link a product to a store with URL — the concrete package listing at one store page.

    A product may hold SEVERAL links at one store (a 24-pack and an 8-pack): the link, not the
    product, owns the packaging. The store URL is the link's natural key and is globally unique.

    Args:
        product_id: Product UUID.
        data: Store link data, including the link's package_size / package_quantity.
        service: Price tracker service.

    Returns:
        Dictionary with product_store_id and success message.

    Security:
        Requires IAP header auth (X-Auth-Request-Email).
    """
    # Schedule fields are an OVERRIDE — None inherits the store's schedule. Validate
    # only what was actually provided (3-to-10-day interval, weekdays 0..6).
    if data.check_frequency_hours is not None and not (72 <= data.check_frequency_hours <= 240):
        raise HTTPException(
            status_code=400,
            detail="check_frequency_hours måste vara mellan 72 och 240 (inklusive)",
        )
    if data.check_weekdays is not None and any(not (0 <= d <= 6) for d in data.check_weekdays):
        raise HTTPException(
            status_code=400,
            detail="check_weekdays måste innehålla dagar mellan 0 (måndag) och 6 (söndag)",
        )
    # Validate package_quantity if provided. This check MOVED here from create_product when
    # the package data moved onto the link; it was not dropped in the move. A zero quantity
    # would otherwise reach the unit-price divisor.
    if data.package_quantity is not None and data.package_quantity <= 0:
        raise HTTPException(status_code=400, detail="package_quantity måste vara positiv")

    package_qty = Decimal(str(data.package_quantity)) if data.package_quantity else None

    # Adding a link (the scheduler will grab it immediately) — extend the background pause.
    _extend_scheduler_pause(request)

    try:
        product_store = await service.link_product_store(
            product_id=product_id,
            store_id=data.store_id,
            store_url=data.store_url,
            check_frequency_hours=data.check_frequency_hours,
            check_weekdays=data.check_weekdays,
            package_size=data.package_size,
            package_quantity=package_qty,
            store_label=(data.store_label or "").strip() or None,
        )
        return {
            "product_store_id": str(product_store.id),
            "message": "Product linked to store successfully",
        }
    except HTTPException:
        raise
    except StoreAddressError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except IntegrityError as e:
        # store_url is globally unique, so pasting an already-tracked URL is a normal user
        # action, not a fault. Without this arm it falls into the blanket handler below and
        # comes back as a 500 carrying a driver message.
        LOGGER.warning(
            "Duplicate store_url on link attempt for product %s: %s",
            sanitize_log(product_id),
            sanitize_log(data.store_url),
        )
        raise HTTPException(
            status_code=409,
            detail="Den här butiks-URL:en bevakas redan — varje länk har sin egen URL",
        ) from e
    except Exception as e:
        LOGGER.exception(
            "Failed to link product %s to store %s",
            sanitize_log(product_id),
            sanitize_log(data.store_id),
        )
        raise HTTPException(status_code=500, detail="Failed to link product to store") from e


@router.put(
    "/product-stores/{product_store_id}/frequency",
)
async def update_check_frequency(
    product_store_id: str,
    request: dict[str, Any],
    session: AsyncSession = Depends(get_db),
) -> dict[str, str | None]:
    """Update a link's schedule OVERRIDE — or clear it back to the store's schedule.

    Both fields null (or absent) means "follow the store" — the normal state. Setting
    either field takes over wholesale (domain.schedule.effective_schedule). Every save
    reschedules next_check_at from the resolved schedule, through the SAME domain
    function the scheduler uses — this endpoint used to carry its own copy of the
    weekday arithmetic, which is the Gotcha-4 drift pattern.

    Keyed on the LINK's own id, never on the (product_id, store_id) pair: a product may hold
    several links at one store, so the pair is no longer single-valued and resolving on it
    raises MultipleResultsFound.

    Security:
        Requires IAP header auth (X-Auth-Request-Email).
    """
    try:
        ps_uuid = uuid.UUID(product_store_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail="Ogiltigt format på product_store_id") from e

    check_frequency_hours = request.get("check_frequency_hours")
    check_weekdays = request.get("check_weekdays")  # list of 0=Monday..6=Sunday, or null

    if check_frequency_hours is not None and not (
        isinstance(check_frequency_hours, int) and 72 <= check_frequency_hours <= 240
    ):
        raise HTTPException(
            status_code=400,
            detail="check_frequency_hours måste vara mellan 72 och 240 (inklusive)",
        )
    if check_weekdays is not None and (
        not isinstance(check_weekdays, list)
        or any(not isinstance(d, int) or not (0 <= d <= 6) for d in check_weekdays)
    ):
        raise HTTPException(
            status_code=400,
            detail="check_weekdays måste innehålla dagar mellan 0 (måndag) och 6 (söndag)",
        )
    # An explicit empty list is not a meaningful override — interval mode without an
    # interval is just the store schedule said backwards. Normalize to inherit.
    if check_weekdays == [] and check_frequency_hours is None:
        check_weekdays = None

    try:
        stmt = (
            select(ProductStore)
            .options(joinedload(ProductStore.store))
            .where(ProductStore.id == ps_uuid)
        )
        result = await session.execute(stmt)
        product_store = result.scalar_one_or_none()

        if not product_store:
            raise HTTPException(status_code=404, detail="Produkt–butikslänken hittades inte")

        product_store.check_frequency_hours = check_frequency_hours
        product_store.check_weekdays = check_weekdays

        now_utc = datetime.now(UTC).replace(tzinfo=None)
        # THE shared resolution — schedule, sibling slot, next-check time — the same call
        # the scheduler makes, so the stratified spread cannot drift between the two.
        product_store.next_check_at = await next_check_time_for_link(
            session, product_store, product_store.store, now_utc
        )

        await session.commit()
        await session.refresh(product_store)

        return {
            "message": "Frequency updated",
            "next_check_at": (
                product_store.next_check_at.isoformat() if product_store.next_check_at else None
            ),
        }
    except HTTPException:
        raise
    except Exception as e:
        LOGGER.exception(
            "Failed to update frequency for link %s",
            sanitize_log(product_store_id),
        )
        raise HTTPException(status_code=500, detail="Failed to update frequency") from e


@router.put(
    "/product-stores/{product_store_id}/packaging",
)
async def update_link_packaging(
    product_store_id: str,
    data: ProductStoreUpdate,
    session: AsyncSession = Depends(get_db),
) -> dict[str, str | float | None]:
    """Edit a link's packaging — its amount and its human-readable label (04.1 D-11).

    Deliberately cannot change store_url: replacing the page the history continues from is its
    own, guarded action (``replace_link_url``, price-tracker:ADR-001), never a side effect of
    a packaging save.

    Args:
        product_store_id: ProductStore UUID.
        data: package_size and/or package_quantity.
        session: Database session.

    Returns:
        The updated packaging values.

    Security:
        Requires IAP header auth (X-Auth-Request-Email).
    """
    try:
        ps_uuid = uuid.UUID(product_store_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail="Ogiltigt format på product_store_id") from e

    # The same >0 check the link-create path enforces — relocated from create_product when the
    # package data moved onto the link, not dropped in the move.
    if data.package_quantity is not None and data.package_quantity <= 0:
        raise HTTPException(status_code=400, detail="package_quantity måste vara positiv")

    try:
        stmt = select(ProductStore).where(ProductStore.id == ps_uuid)
        result = await session.execute(stmt)
        product_store = result.scalar_one_or_none()

        if not product_store:
            raise HTTPException(status_code=404, detail="Produkt–butikslänken hittades inte")

        if data.package_size is not None:
            product_store.package_size = data.package_size if data.package_size else None
        if data.package_quantity is not None:
            product_store.package_quantity = Decimal(str(data.package_quantity))
        # Same omitted-vs-empty semantics as package_size: an omitted field is untouched,
        # an empty string clears the label back to the chain-name fallback.
        if data.store_label is not None:
            product_store.store_label = data.store_label.strip() or None

        await session.commit()
        await session.refresh(product_store)

        return {
            "message": "Packaging updated",
            "package_size": product_store.package_size,
            "package_quantity": (
                float(product_store.package_quantity)
                if product_store.package_quantity is not None
                else None
            ),
            "store_label": product_store.store_label,
        }
    except HTTPException:
        raise
    except Exception as e:
        LOGGER.exception(
            "Failed to update packaging for link %s",
            sanitize_log(product_store_id),
        )
        raise HTTPException(status_code=500, detail="Failed to update packaging") from e


@router.put(
    "/product-stores/{product_store_id}/active",
)
async def set_link_active(
    product_store_id: str,
    data: LinkActiveUpdate,
    session: AsyncSession = Depends(get_db),
) -> dict[str, str | bool | None]:
    """Pause or resume a link's checks — the alternative to deleting it (price-tracker:ADR-001).

    Deleting a link deletes its price history (the relationship cascades), so a product the
    store has dropped used to leave two choices: lose the history, or keep a link failing
    every morning. A paused link keeps its history, is skipped by the scheduler, is never
    flagged broken (``link_health``), and is out of every deal and validation query, all of
    which already filtered on ``is_active``.

    Security:
        Requires IAP header auth; the write gate makes this admin-only.
    """
    try:
        ps_uuid = uuid.UUID(product_store_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail="Ogiltigt format på product_store_id") from e

    try:
        product_store = (
            await session.execute(
                select(ProductStore)
                .options(joinedload(ProductStore.store))
                .where(ProductStore.id == ps_uuid)
            )
        ).scalar_one_or_none()
        if not product_store:
            raise HTTPException(status_code=404, detail="Produkt–butikslänken hittades inte")

        product_store.is_active = data.is_active
        if data.is_active:
            # Resume from the link's own schedule — the same resolution the scheduler and the
            # frequency endpoint use — rather than from whatever next_check_at held when paused.
            product_store.next_check_at = await next_check_time_for_link(
                session,
                product_store,
                product_store.store,
                datetime.now(UTC).replace(tzinfo=None),
            )
        await session.commit()

        LOGGER.info(
            "Link %s %s", sanitize_log(product_store_id), "resumed" if data.is_active else "paused"
        )
        return {
            "message": "Link resumed" if data.is_active else "Link paused",
            "is_active": product_store.is_active,
            "next_check_at": (
                product_store.next_check_at.isoformat() if product_store.next_check_at else None
            ),
        }
    except HTTPException:
        raise
    except Exception as e:
        LOGGER.exception("Failed to set active on link %s", sanitize_log(product_store_id))
        raise HTTPException(status_code=500, detail="Failed to update link") from e


@router.put(
    "/product-stores/{product_store_id}/url",
)
async def replace_link_url(
    product_store_id: str,
    data: LinkUrlUpdate,
    session: AsyncSession = Depends(get_db),
) -> dict[str, str | None]:
    """Replace a link's store URL and keep its price history (price-tracker:ADR-001).

    For a product the store re-numbered: Willys moved Pågen's Roast'n Toast to a new article
    code, the old one answered 404 every morning, and the product was on the shelf all along.

    What keeps this from rewriting the meaning of the history, which is why it was refused
    until the operator asked for it:
    - **Same store only.** The new URL's host must match the link's own store, so Willys
      history can never continue on an ICA page — and its butik segment
      (``butik_id_from_url``) must match the old one, because ICA prices per physical butik
      under one chain-level Store row.
    - **The operator's amount stays, the page's reading is cleared.** ``package_quantity`` is
      intent; ``scraped_package_quantity`` was read off the OLD page and is evidence about a
      page we no longer look at — the next check reads the new one, and the
      quantity-mismatch flag then says whether the package changed too.
    - **Due now.** ``next_check_at`` is set to now so the new URL is proven by the next cycle
      even if nobody presses Kontrollera nu (the dialog does press it).

    The change is logged with both URLs; there is no other audit row.

    Security:
        Requires IAP header auth; the write gate makes this admin-only.
    """
    try:
        ps_uuid = uuid.UUID(product_store_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail="Ogiltigt format på product_store_id") from e

    new_url = data.store_url.strip()
    parsed = urlparse(new_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(status_code=400, detail="Ange en fullständig webbadress (https://…)")

    try:
        product_store = (
            await session.execute(
                select(ProductStore)
                .options(joinedload(ProductStore.store))
                .where(ProductStore.id == ps_uuid)
            )
        ).scalar_one_or_none()
        if not product_store:
            raise HTTPException(status_code=404, detail="Produkt–butikslänken hittades inte")

        # THE store-by-URL rule quick-add uses, asked about this link's store alone.
        if match_store_by_url(new_url, [product_store.store]) is None:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Adressen hör inte till {product_store.store.name} — "
                    "en länk kan bara byta adress inom sin egen butik"
                ),
            )

        # ICA prices per PHYSICAL butik under one chain-level Store row, so the host check
        # above is not enough: the /stores/<id>/ segment must match too, or one butik's
        # history would continue on another's page (found by the PR review, 2026-12-05).
        if butik_id_from_url(new_url) != butik_id_from_url(product_store.store_url):
            raise HTTPException(
                status_code=400,
                detail=(
                    "Adressen hör till en annan butik inom kedjan — "
                    "en länk kan bara byta adress inom sin egen butik"
                ),
            )

        old_url = product_store.store_url
        product_store.store_url = new_url
        if new_url != old_url:
            product_store.scraped_package_quantity = None
            product_store.next_check_at = datetime.now(UTC).replace(tzinfo=None)
        await session.commit()
    except HTTPException:
        raise
    except IntegrityError as e:
        # store_url is globally unique — the same arm the link-create path has.
        raise HTTPException(
            status_code=409,
            detail="Den här butiks-URL:en bevakas redan av en annan länk",
        ) from e
    except Exception as e:
        LOGGER.exception("Failed to replace URL on link %s", sanitize_log(product_store_id))
        raise HTTPException(status_code=500, detail="Failed to replace link URL") from e

    LOGGER.info(
        "Link %s URL replaced: %s -> %s",
        sanitize_log(product_store_id),
        sanitize_log(old_url),
        sanitize_log(new_url),
    )
    return {"message": "Link URL replaced", "store_url": new_url, "previous_url": old_url}


@router.post(
    "/product-stores/{product_store_id}/prices",
    status_code=201,
)
async def record_manual_price(
    product_store_id: str,
    data: ManualPricePoint,
    session: AsyncSession = Depends(get_db),
) -> dict[str, str | float | None]:
    """Record a price a HUMAN observed for this link — the manual half of discovery.

    ICA Björksätra advertises pre-order campaigns on Facebook (a 32-pack of toilet paper
    at 109 kr against a 162 kr shelf) and Willys prints a butiksblad; neither is on the
    page the tracker fetches, and neither source can be scraped (both sit behind a login
    or a JS sensor). Discovery is therefore human — but the RESULT is an ordinary
    observation of a link that already exists, so it becomes an ordinary price point
    rather than a second kind of truth.

    Three things it deliberately does NOT do:
    - **`last_checked_at` is untouched.** We did not look at the store's page, and
      "Senast kollad" must keep meaning exactly that (the same rule that stopped a
      blocked check from stamping it in v0.29.2).
    - **No `check_attempts` row.** That table records what the STORES answered; a
      keystroke is not an outgoing request, and counting it would corrupt the one
      dataset that measures how often a store talks to us.
    - **No printed jämförpris.** `store_unit_price_sek` stays None, so the validator's
      contradiction check skips the row instead of comparing our own arithmetic to itself.

    Dating it today makes it the link's LATEST point, so it leads Att köpa until the next
    real check replaces it — which is right: the offer is live now. Its lasting value is
    the floor `domain/deals.py` judges every later campaign against.

    Security:
        Requires IAP header auth; the write gate makes this admin-only.
    """
    try:
        ps_uuid = uuid.UUID(product_store_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail="Ogiltigt format på product_store_id") from e

    if data.price_sek <= 0:
        raise HTTPException(status_code=400, detail="Priset måste vara större än noll")
    # The v0.32.1 invariant, enforced at the one place a human can type it: an offer is what
    # you PAY, lower than the ordinarie by definition. An inverted pair here would re-price
    # the link at the HIGHER number in every ranking (effective = coalesce(offer, price)).
    if data.regular_price_sek is not None and data.regular_price_sek <= data.price_sek:
        raise HTTPException(
            status_code=400,
            detail="Ordinarie priset måste vara högre än priset du betalar",
        )

    observed_at = datetime.now(UTC).replace(tzinfo=None)
    if data.observed_on:
        try:
            day = date.fromisoformat(data.observed_on)
        except ValueError as e:
            raise HTTPException(status_code=400, detail="Ogiltigt datum (ÅÅÅÅ-MM-DD)") from e
        # Never in the future: a point dated 2027 is permanently the link's latest — it
        # outranks every real check, sits in the buy list and the Monday email EVERY week
        # (checked_at >= now-7d is always true), and there is no way to delete a single
        # price point. Judged as a Swedish civil day, like the date itself.
        if day > datetime.now(UTC).astimezone(STORE_TIMEZONE).date():
            raise HTTPException(status_code=400, detail="Datumet kan inte ligga i framtiden")
        # A civil date, converted like every other civil rule in this app (domain/schedule):
        # midday Swedish, then back to the naive-UTC storage convention. Midday, not
        # midnight, so a date typed today lands AFTER the morning's scheduled check and
        # therefore becomes the link's latest point rather than being silently outranked.
        local_noon = datetime.combine(day, time(12, 0)).replace(tzinfo=STORE_TIMEZONE)
        observed_at = local_noon.astimezone(UTC).replace(tzinfo=None)

    try:
        product_store = (
            await session.execute(select(ProductStore).where(ProductStore.id == ps_uuid))
        ).scalar_one_or_none()
        if not product_store:
            raise HTTPException(status_code=404, detail="Produkt–butikslänken hittades inte")

        paid = Decimal(str(data.price_sek)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        regular = (
            Decimal(str(data.regular_price_sek)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if data.regular_price_sek is not None
            else None
        )
        note = (data.note or "").strip()[:255] or None

        point = PricePoint(
            product_store_id=product_store.id,
            # ordinarie + offer, the shape every extractor produces (v0.25.2). Without an
            # ordinarie there is no campaign to record — just a price that was charged.
            price_sek=regular if regular is not None else paid,
            offer_price_sek=paid if regular is not None else None,
            # Surfaces in the deal row's metadata and the email, so the reader can see the
            # number was typed rather than read off a page. Without an ordinarie there is
            # no offer, so the note stays in raw_data only — offer_details beside a plain
            # price would describe an offer that does not exist.
            offer_type="manuellt pris" if regular is not None else None,
            offer_details=note if regular is not None else None,
            in_stock=True,
            raw_data={"source": "manual", "note": note},
            checked_at=observed_at,
        )
        session.add(point)
        await session.commit()

        LOGGER.info(
            "Manual price recorded for link %s: %s kr (ordinarie %s) observed %s",
            sanitize_log(product_store_id),
            paid,
            regular,
            observed_at.isoformat(),
        )
        return {
            "message": "Manual price recorded",
            "checked_at": observed_at.isoformat(),
            "price_sek": float(point.price_sek),
            "offer_price_sek": float(paid) if regular is not None else None,
            "unit_price_sek": rounded_unit_price(paid, product_store.package_quantity),
        }
    except HTTPException:
        raise
    except Exception as e:
        LOGGER.exception(
            "Failed to record manual price for link %s", sanitize_log(product_store_id)
        )
        raise HTTPException(status_code=500, detail="Failed to record manual price") from e


@router.delete(
    "/product-stores/{product_store_id}",
)
async def unlink_product_from_store(
    product_store_id: str,
    session: AsyncSession = Depends(get_db),
):
    """Remove a product-store link, addressed by its own id.

    Args:
        product_store_id: ProductStore UUID.
        session: Database session.

    Returns:
        Success message.

    Security:
        Requires IAP header auth (X-Auth-Request-Email).
    """
    try:
        ps_uuid = uuid.UUID(product_store_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail="Ogiltigt format på product_store_id") from e

    try:
        stmt = select(ProductStore).where(ProductStore.id == ps_uuid)
        result = await session.execute(stmt)
        product_store = result.scalar_one_or_none()

        if not product_store:
            raise HTTPException(status_code=404, detail="Produkt–butikslänken hittades inte")

        await session.delete(product_store)
        await session.commit()

        return {"message": "Product unlinked from store successfully"}
    except HTTPException:
        raise
    except Exception as e:
        LOGGER.exception(
            "Failed to unlink link %s",
            sanitize_log(product_store_id),
        )
        raise HTTPException(status_code=500, detail="Failed to unlink product from store") from e


@router.get(
    "/products/{product_id}/prices",
    response_model=list[PricePointResponse],
)
async def get_price_history(
    product_id: str,
    days: int = 30,
    session: AsyncSession = Depends(get_db),
):
    """Get price history for a product across all stores.

    Args:
        product_id: Product UUID.
        days: Number of days of history to retrieve (default 30).
        session: Database session.

    Returns:
        List of price points sorted by checked_at descending.

    Security:
        Requires IAP header auth (X-Auth-Request-Email).
    """
    try:
        product_uuid = uuid.UUID(product_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail="Ogiltigt format på product_id") from e

    try:
        # THE query and row shape live in domain.service.price_history_rows — this route
        # is a serializer with the HTTP error contract (the MCP path wraps the same rows
        # with its return-empty contract). The two hand-written copies this replaces had
        # drifted twice: package data missing on the wire, and a truthiness test that
        # rendered a legitimate 0.00 as null (Gotcha 4).
        rows = await price_history_rows(session, product_uuid, days)
        return [
            PricePointResponse(
                **{**row, "checked_at": row["checked_at"].isoformat()}  # type: ignore[union-attr]
            )
            for row in rows
        ]
    except HTTPException:
        raise
    except Exception as e:
        LOGGER.exception("Failed to get price history for product %s", sanitize_log(product_id))
        raise HTTPException(status_code=500, detail="Failed to retrieve price history") from e


@router.get("/products/{product_id}/offers")
async def get_product_offers(
    product_id: str,
    days: int = 0,
    session: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    """Every campaign on this product in the period, with the verdict it earned AT THE TIME.

    Its own endpoint rather than a field on /stats: that payload carries one row per
    product for a page showing all of them, and hanging every product's campaign history
    off it would grow the whole table for a view that reads one product at a time. The
    modal already fetches per product, and this fits beside its price history.

    `days=0` means since the beginning. Days rather than weeks because the modal draws the
    chart and this table from the same window, and /products/{id}/prices takes days.

    Args:
        product_id: Product UUID.
        days: Period in days; 0 = all history.
        session: Database session.

    Security:
        Requires IAP header auth (X-Auth-Request-Email).
    """
    try:
        product_uuid = uuid.UUID(product_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail="Ogiltigt format på product_id") from e

    try:
        # THE walk and THE verdict live in domain/stats.py, shared with the per-store
        # "varav faktiskt billigast" counter — this route serializes and nothing else.
        occasions = await product_offer_occasions(session, product_uuid, days=days or None)
        return [
            {
                **asdict(occasion),
                "checked_at": occasion.checked_at.isoformat(),
                "alternative_seen_at": (
                    occasion.alternative_seen_at.isoformat()
                    if occasion.alternative_seen_at
                    else None
                ),
            }
            for occasion in occasions
        ]
    except Exception as e:
        LOGGER.exception("Failed to get offer occasions for product %s", sanitize_log(product_id))
        raise HTTPException(status_code=500, detail="Failed to retrieve offers") from e


@router.post("/check/{product_store_id}")
async def trigger_price_check(
    product_store_id: str,
    session: AsyncSession = Depends(get_db),
) -> dict[str, str | float | bool | None]:
    """Manually trigger a price check for a product-store combination.

    Delegates to domain.service.perform_price_check — the single fetch → extract →
    apply-scrape → record flow the scheduler also uses — then commits the
    request session and renders the HTTP contract.

    Args:
        product_store_id: ProductStore UUID.
        session: Database session.

    Returns:
        Dictionary with extracted price data.

    Security:
        Requires IAP header auth (X-Auth-Request-Email).
    """
    try:
        ps_uuid = uuid.UUID(product_store_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail="Ogiltigt format på product_store_id") from e

    try:
        # Get ProductStore with joined Store and Product
        stmt = (
            select(ProductStore, Store, Product)
            .join(Store, ProductStore.store_id == Store.id)
            .join(Product, ProductStore.product_id == Product.id)
            .where(ProductStore.id == ps_uuid)
        )
        result = await session.execute(stmt)
        row = result.one_or_none()

        if not row:
            raise HTTPException(status_code=404, detail="Produkt–butikslänken hittades inte")

        product_store, store, product = row

        # "Kolla nu" is the button a human mashes when a price looks stale — the exact traffic
        # that reinforces a WAF flag. Refuse it while the store's breaker is open.
        _guard_store_not_blocked(store)
        await get_rate_limiter().acquire(
            store.id,
            QUICKADD_RATE_LIMIT_DELAY,
            max_wait=QUICKADD_MAX_WAIT,
            jitter=QUICKADD_RATE_LIMIT_JITTER,
        )
        outcome = await perform_price_check(
            product_store=product_store,
            product=product,
            store=store,
            session=session,
            fetcher=get_fetcher(),
            parser=PriceParser(),
            leaflet=get_leaflet(),
            attempt_log=get_check_log(),
            attempt_source="manual-check",
        )
        await _record_store_outcome(
            store,
            blocked=outcome.blocked,
            success=outcome.failure_reason != "fetch_failed",
            source="manual-check",
        )

        if outcome.failure_reason == "fetch_failed":
            if outcome.blocked:
                # _record_store_outcome just tripped the breaker, so this re-raises as the same
                # 503 + Retry-After the next click would get — one message for one condition.
                _guard_store_not_blocked(store)
            raise HTTPException(
                status_code=502, detail=f"Failed to fetch page: {outcome.fetch_error}"
            )

        if outcome.failure_reason == "no_price":
            return {
                "message": "Price extraction failed - no price found",
                "confidence": outcome.extraction.confidence,
                "price_sek": None,
                "offer_price_sek": None,
            }

        if outcome.mismatch:
            LOGGER.warning(
                "Package quantity mismatch on link %s: %s",
                sanitize_log(product_store_id),
                outcome.mismatch,
            )

        price_point = outcome.price_point

        # Build the response BEFORE commit: commit expires the instances, and touching
        # an expired attribute afterwards lazy-loads outside a greenlet (MissingGreenlet).
        response: dict[str, str | float | bool | None] = {
            "message": "Price check completed successfully",
            "price_sek": float(price_point.price_sek),
            # COMPUTED from the link's (possibly just-autofilled) quantity — the comparable one.
            "unit_price_sek": rounded_unit_price(
                effective_price(price_point), product_store.package_quantity
            ),
            # What the store printed — display only, never sorted on (04.1 D-05).
            "store_unit_price_sek": as_float(price_point.store_unit_price_sek),
            "package_quantity": as_float(product_store.package_quantity),
            # The page disagreed with the operator's typed amount; the stored value is
            # untouched (04.1 D-07) and the flag self-clears when either number is corrected.
            "quantity_mismatch": outcome.mismatch,
            "offer_price_sek": as_float(price_point.offer_price_sek),
            "offer_type": price_point.offer_type,
            "in_stock": price_point.in_stock,
            "confidence": outcome.extraction.confidence,
        }

        # perform_price_check does not commit — the caller owns the transaction.
        await session.commit()

        return response
    except HTTPException:
        raise
    except Exception as e:
        LOGGER.exception("Failed to trigger price check for %s", sanitize_log(product_store_id))
        raise HTTPException(status_code=500, detail="Failed to trigger price check") from e


@router.get("/deals", response_model=list[DealResponse])
async def get_current_deals(
    store_type: str | None = None,
    session: AsyncSession = Depends(get_db),
) -> list[DealResponse]:
    """Get current deals.

    Args:
        store_type: Filter by store type (grocery, pharmacy, etc.). Optional.
        session: Database session.

    Returns:
        List of current deals sorted by checked_at descending.

    Security:
        Requires IAP header auth (X-Auth-Request-Email).
    """
    try:
        # THE deal query + verdict live in domain/deals.py — this route is a serializer.
        # Its former private copy had already drifted twice (the 24h window, and a dedupe
        # that kept a link's superseded offer when the latest point had none).
        rows = await current_deals(session, store_type=store_type)
        return [
            DealResponse(
                product_id=str(row.product_id),
                product_name=row.product_name,
                store_name=row.store_name,
                store_slug=row.store_slug,
                package_size=row.package_size,
                unit=row.unit,
                price_sek=row.price_sek,
                offer_price_sek=row.offer_price_sek,
                unit_price_sek=row.unit_price_sek,
                offer_type=row.offer_type,
                offer_details=row.offer_details,
                checked_at=row.checked_at.isoformat(),
                discount_percent=row.discount_percent,
                product_url=row.store_url,
                best_alt_unit_price_sek=row.best_alt_unit_price_sek,
                best_alt_store=row.best_alt_store,
                best_alt_package_size=row.best_alt_package_size,
                verdict=row.verdict,
                savings_per_unit_sek=row.savings_per_unit_sek,
                timing=row.timing,
                seen_cheaper_pct=row.seen_cheaper_pct,
                lowest_unit_price_sek=row.lowest_unit_price_sek,
                lowest_seen_at=row.lowest_seen_at.isoformat() if row.lowest_seen_at else None,
                lowest_store=row.lowest_store,
                highest_unit_price_sek=row.highest_unit_price_sek,
                in_stock=row.in_stock,
                floor_is_manual=row.floor_is_manual,
                offer_online_only=row.offer_online_only,
                offer_in_leaflet=row.offer_in_leaflet,
                offer_channel_note=row.offer_channel_note,
            )
            for row in rows
        ]
    except Exception as e:
        LOGGER.exception("Failed to get current deals")
        raise HTTPException(status_code=500, detail="Failed to retrieve deals") from e


@router.post("/blad/analyze")
async def analyze_blad_offer(
    payload: BladAnalyzeRequest,
    session: AsyncSession = Depends(get_db),
    admin_email: str = Depends(require_auth),
) -> dict[str, Any]:
    """Analyze a pasted Willys butiksblad offer against the tracked catalogue.

    Discovery is deliberately manual (the listing API sits behind Akamai's JS sensor —
    see domain/blad.py); the analysis is automatic: fetch the sessionless per-offer API,
    read the store's own numbers, and rank tracked products by name overlap with each
    one's current cheapest kr/unit beside it. Admin-only via the router's write gate —
    this POST spends a ledger slot against willys.se.

    Security:
        Requires IAP header auth; non-admins are refused by the router-level write gate.
    """
    code = parse_offer_code(payload.url)
    if not code:
        raise HTTPException(status_code=400, detail="Ingen erbjudandekod i länken")

    store = (
        await session.execute(select(Store).where(Store.slug == "willys"))
    ).scalar_one_or_none()
    if store is None:
        raise HTTPException(status_code=400, detail="Willys finns inte som butik")
    _guard_store_not_blocked(store)

    store_id = os.environ.get("WILLYS_OFFLINE_STORE_ID", "2211")
    try:
        data = await fetch_offline_offer(store_id, code)
    except StoreBlockedError:
        # Same contract as the quick-add preview's API tier: trip the shared breaker and
        # answer with the 503 + Retry-After the next click would get.
        await _record_store_outcome(
            store, blocked=True, success=False, source="blad-analyze", log_attempt=True
        )
        _guard_store_not_blocked(store)
        raise HTTPException(status_code=502, detail="Butiken blockerar oss just nu") from None
    if data is None:
        raise HTTPException(
            status_code=404,
            detail="Erbjudandet kunde inte hämtas — bladet kan ha bytts, eller är koden fel",
        )
    # The store answered — real load, real WAF exposure, and this call never passes
    # perform_price_check, so it records its own attempt (the quick-add-preview rule).
    await _record_store_outcome(
        store, blocked=False, success=True, source="blad-analyze", log_attempt=True
    )

    offer = parse_offline_offer(code, data)
    if offer is None:
        raise HTTPException(status_code=404, detail="Erbjudandet bär inget tolkbart kampanjpris")

    unit_price, unit_kind = offer_unit_price(offer)
    candidates = await match_candidates(session, offer)

    # The validator spirit, inline: when the store prints a jämförpris AND the package
    # parses, the two must agree — a disagreement means the offer is not what it looks
    # like, and the reader should know before acting on it.
    crosscheck_warning = None
    if (
        offer.unit_price_sek is not None
        and offer.offer_price_sek is not None
        and offer.package_amount
        and offer.package_amount > 0
        and offer.unit_price_unit == offer.package_unit
    ):
        computed = offer.offer_price_sek / offer.package_amount
        deviation = abs(computed - offer.unit_price_sek)
        if deviation > Decimal("0.10") and deviation / offer.unit_price_sek > Decimal("0.015"):
            crosscheck_warning = (
                f"Butikens jfr-pris {offer.unit_price_sek} kr stämmer inte med "
                f"{offer.offer_price_sek} kr / {offer.package_amount} — kontrollera villkoren"
            )

    return {
        "code": offer.code,
        "name": offer.name,
        "brands": offer.brands,
        "ordinarie_price_sek": (
            float(offer.ordinarie_price_sek) if offer.ordinarie_price_sek is not None else None
        ),
        "offer_price_sek": (
            float(offer.offer_price_sek) if offer.offer_price_sek is not None else None
        ),
        "package_text": offer.package_text,
        "unit_price_sek": float(unit_price) if unit_price is not None else None,
        "unit_price_unit": unit_kind,
        "excludes_deposit": offer.excludes_deposit,
        "conditions": offer.conditions,
        "valid_until": offer.valid_until,
        "crosscheck_warning": crosscheck_warning,
        "candidates": candidates,
    }


@router.get("/watches")
async def list_watches(
    tenant_id: str | None = None,
    session: AsyncSession = Depends(get_db),
):
    """List price watches, optionally filtered by context.

    Args:
        tenant_id: Filter by context UUID. If not provided, defaults to user's context.
        session: Database session.

    Returns:
        List of price watch configurations.

    Security:
        Requires IAP header auth (X-Auth-Request-Email).
        Users can only query their own tenant_id.
    """
    try:
        # Absent = the single seeded context; provided = validated by THE guard
        # (require_default_tenant — this was the other inline hand-rolled copy).
        tenant_uuid = require_default_tenant(tenant_id) if tenant_id else DEFAULT_TENANT_ID

        stmt = select(PriceWatch, Product).join(Product, PriceWatch.product_id == Product.id)
        stmt = stmt.where(PriceWatch.tenant_id == tenant_uuid)

        stmt = stmt.where(PriceWatch.is_active.is_(True)).order_by(PriceWatch.created_at.desc())

        result = await session.execute(stmt)
        rows = result.all()

        # Current state per watched product — a watch without "how close is it?" is a
        # write-only register. Cheapest CURRENT effective price (offer wins) across the
        # product's links, latest point per link.
        current: dict[uuid.UUID, tuple[float, float | None, str]] = {}
        if rows:
            watched_ids = {product.id for _, product in rows}
            latest_pp, rn = latest_point_per_link()
            cur_stmt = (
                select(ProductStore, Store, latest_pp)
                .join(Store, ProductStore.store_id == Store.id)
                .join(latest_pp, latest_pp.product_store_id == ProductStore.id)
                .where(rn == 1)
                .where(ProductStore.product_id.in_(watched_ids))
            )
            for w_ps, w_store, w_pp in (await session.execute(cur_stmt)).all():
                effective = effective_price(w_pp)
                if effective is None:
                    continue
                candidate = (
                    float(effective),
                    rounded_unit_price(effective, w_ps.package_quantity),
                    link_store_name(w_ps, w_store),
                )
                held = current.get(w_ps.product_id)
                if held is None or candidate[0] < held[0]:
                    current[w_ps.product_id] = candidate

        # What the product has actually COST inside the floor window — the same span the
        # buy list draws its bar from (domain/deals.observed_spans), never a second walk.
        # A watch is a standing question about the future, and the only evidence for whether
        # it can ever be answered is the past: a unit-price target below everything the
        # product has ever been observed at is not a strict alarm, it is an alarm that
        # cannot fire. Without this the page had no way to say so, and such a watch looked
        # exactly like one that is merely waiting.
        spans = await observed_spans(session, {product.id for _, product in rows}) if rows else {}

        watches_list: list[dict[str, Any]] = []
        for watch, product in rows:
            now = current.get(product.id)
            span = spans.get(product.id)
            target_price = float(watch.target_price_sek) if watch.target_price_sek else None
            unit_price_target = (
                float(watch.unit_price_target_sek) if watch.unit_price_target_sek else None
            )
            last_alerted = watch.last_alerted_at.isoformat() if watch.last_alerted_at else None

            watches_list.append(
                {
                    "watch_id": str(watch.id),
                    "tenant_id": str(watch.tenant_id),
                    "product_id": str(watch.product_id),
                    "product_name": product.name,
                    "unit": product.unit,
                    "target_price_sek": target_price,
                    "alert_on_any_offer": watch.alert_on_any_offer,
                    "price_drop_threshold_percent": watch.price_drop_threshold_percent,
                    "unit_price_target_sek": unit_price_target,
                    "unit_price_drop_threshold_percent": watch.unit_price_drop_threshold_percent,
                    "email_address": watch.email_address,
                    "last_alerted_at": last_alerted,
                    "created_at": watch.created_at.isoformat(),
                    "current_lowest_price_sek": now[0] if now else None,
                    "current_lowest_unit_price_sek": now[1] if now else None,
                    "current_lowest_store": now[2] if now else None,
                    # kr/unit only, and that is the whole contract: an absolute
                    # target_price_sek is a package price and MUST NOT be judged against a
                    # per-unit span — the two are different quantities, and drawing one on
                    # the other's axis is the g/kg class of error. The client shows the
                    # span for unit targets and stays silent for absolute ones.
                    "lowest_unit_price_sek": span.unit_price_sek if span else None,
                    "highest_unit_price_sek": span.high_unit_price_sek if span else None,
                    "lowest_seen_at": span.seen_at.isoformat() if span else None,
                    "lowest_store": span.store_name if span else None,
                    "span_window_days": PRICE_LOW_WINDOW_DAYS,
                }
            )

        return watches_list
    except HTTPException:
        raise
    except Exception as e:
        LOGGER.exception("Failed to list watches")
        raise HTTPException(status_code=500, detail="Failed to list watches") from e


@router.post("/watches", status_code=201)
async def create_watch(
    data: PriceWatchCreate,
    tenant_id: str | None = None,
    service: PriceTrackerService = Depends(get_price_tracker_service),
) -> dict[str, str]:
    """Create a new price watch alert.

    Args:
        data: Price watch configuration.
        tenant_id: Context UUID for multi-tenancy. Absent = the seeded tenant.
        service: Price tracker service.

    Returns:
        Dictionary with watch_id and success message.

    Security:
        Requires IAP header auth (X-Auth-Request-Email).
        A provided tenant_id must match the seeded tenant; email must be well-formed.
    """
    if tenant_id:
        require_default_tenant(tenant_id)
    else:
        tenant_id = str(DEFAULT_TENANT_ID)
    if not EMAIL_PATTERN.match(data.email_address):
        raise HTTPException(status_code=400, detail="Ogiltig e-postadress")
    try:
        watch = await service.create_watch(
            tenant_id=tenant_id,
            product_id=data.product_id,
            email=data.email_address,
            target_price=data.target_price_sek,
            alert_on_any_offer=data.alert_on_any_offer,
            price_drop_threshold_percent=data.price_drop_threshold_percent,
            unit_price_target_sek=data.unit_price_target_sek,
            unit_price_drop_threshold_percent=data.unit_price_drop_threshold_percent,
        )
        return {"watch_id": str(watch.id), "message": "Price watch created successfully"}
    except Exception as e:
        LOGGER.exception("Failed to create price watch")
        raise HTTPException(status_code=500, detail="Failed to create price watch") from e


@router.put("/watches/{watch_id}")
async def update_watch(
    watch_id: str,
    data: PriceWatchUpdate,
    session: AsyncSession = Depends(get_db),
):
    """Update a price watch.

    Args:
        watch_id: Watch UUID.
        data: Watch update data (only provided fields are updated).
        session: Database session.

    Returns:
        Success message.

    Security:
        Requires IAP header auth (X-Auth-Request-Email).
    """
    try:
        watch_uuid = uuid.UUID(watch_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail="Ogiltigt format på watch_id") from e

    try:
        stmt = select(PriceWatch).where(PriceWatch.id == watch_uuid)
        result = await session.execute(stmt)
        watch = result.scalar_one_or_none()

        if not watch:
            raise HTTPException(status_code=404, detail="Prisbevakningen hittades inte")

        # Partial update — but an explicitly-sent null must CLEAR the field, not be ignored.
        # The old `if value is not None` shape could only ever SET a target: once a watch had
        # a target price there was no request that could remove it again, which made "edit"
        # a one-way door. `model_fields_set` is what tells an absent key apart from a null one.
        sent = data.model_fields_set

        if "target_price_sek" in sent:
            watch.target_price_sek = (
                Decimal(str(data.target_price_sek)) if data.target_price_sek is not None else None
            )
        if "unit_price_target_sek" in sent:
            watch.unit_price_target_sek = (
                Decimal(str(data.unit_price_target_sek))
                if data.unit_price_target_sek is not None
                else None
            )
        if "price_drop_threshold_percent" in sent:
            watch.price_drop_threshold_percent = data.price_drop_threshold_percent
        if "unit_price_drop_threshold_percent" in sent:
            watch.unit_price_drop_threshold_percent = data.unit_price_drop_threshold_percent
        # NOT NULL columns: a null here is a malformed request, not an instruction to clear.
        if data.alert_on_any_offer is not None:
            watch.alert_on_any_offer = data.alert_on_any_offer
        if "email_address" in sent:
            if not data.email_address or not EMAIL_PATTERN.match(data.email_address):
                raise HTTPException(status_code=400, detail="Ogiltig e-postadress")
            watch.email_address = data.email_address

        await session.commit()
        return {"message": "Price watch updated successfully"}
    except HTTPException:
        raise
    except Exception as e:
        LOGGER.exception("Failed to update watch %s", sanitize_log(watch_id))
        raise HTTPException(status_code=500, detail="Failed to update price watch") from e


@router.delete("/watches/{watch_id}")
async def delete_watch(
    watch_id: str,
    session: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    """Delete a price watch.

    Args:
        watch_id: Watch UUID.
        session: Database session.

    Returns:
        Success message.

    Security:
        Requires IAP header auth (X-Auth-Request-Email).
    """
    try:
        watch_uuid = uuid.UUID(watch_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail="Ogiltigt format på watch_id") from e

    try:
        stmt = select(PriceWatch).where(PriceWatch.id == watch_uuid)
        result = await session.execute(stmt)
        watch = result.scalar_one_or_none()

        if not watch:
            raise HTTPException(status_code=404, detail="Prisbevakningen hittades inte")

        await session.delete(watch)
        await session.commit()

        return {"message": "Price watch deleted successfully"}
    except HTTPException:
        raise
    except Exception as e:
        LOGGER.exception("Failed to delete watch %s", sanitize_log(watch_id))
        raise HTTPException(status_code=500, detail="Failed to delete price watch") from e


@router.delete("/products/{product_id}")
async def delete_product(
    product_id: str,
    service: PriceTrackerService = Depends(get_price_tracker_service),
):
    """Delete a product and all associated data.

    This will cascade delete:
    - ProductStore links
    - PricePoints
    - PriceWatches

    Args:
        product_id: Product UUID.
        service: Price tracker service.

    Returns:
        Success message.

    Security:
        Requires IAP header auth (X-Auth-Request-Email).
    """
    try:
        await service.delete_product(product_id)
        return {"message": "Product deleted successfully"}
    except ValueError as e:
        raise HTTPException(status_code=400, detail="Ogiltigt produkt-ID") from e
    except Exception as e:
        LOGGER.exception("Failed to delete product %s", sanitize_log(product_id))
        raise HTTPException(status_code=500, detail="Failed to delete product") from e


@router.get("/export")
async def export_data(
    include_history: bool = False,
    history_days: int = 30,
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Export user's price tracker data as JSON.

    Exports all products, store links, and watches for the user's context.
    Optionally includes price history (can be large).

    Args:
        include_history: Whether to include price history (default: False).
        history_days: Days of history to include if include_history=True. 0 or less means
            ALL history — what the portal's backup button asks for, because a backup that
            silently drops everything older than N days is not a backup. A positive value
            is clamped to 365.
        session: Database session.

    Returns:
        JSON file download with Content-Disposition header.

    Security:
        Requires IAP header auth (X-Auth-Request-Email).
        Only exports data for the user's own context.
    """
    try:
        # Get user's context
        tenant_id = DEFAULT_TENANT_ID

        # 0/negative = no cutoff (full history); otherwise cap the window at a year.
        full_history = history_days <= 0
        history_days = min(history_days, 365)

        # EVERY product in the tenant — this is a backup, not a report on watched products.
        # It used to inner-join active watches, so a tracker with no watch exported an empty
        # products list under a 200 OK: a backup that silently backed up nothing. Watches are
        # one optional attribute of a product, never the condition for saving it.
        stmt = select(Product).where(Product.tenant_id == tenant_id).order_by(Product.name)
        result = await session.execute(stmt)
        products = result.scalars().all()

        products_data: list[dict[str, Any]] = []

        for product in products:
            # Get store links
            ps_stmt = (
                select(ProductStore, Store)
                .join(Store, ProductStore.store_id == Store.id)
                .where(ProductStore.product_id == product.id)
            )
            ps_result = await session.execute(ps_stmt)
            ps_rows = ps_result.all()

            store_links = [
                {
                    "store_slug": store.slug,
                    # The link's own display store name ("ICA Maxi Sandviken"). Two butiker of
                    # one chain are two links under ONE chain-level Store row, so the slug
                    # alone cannot tell them apart — without this a restore collapses every
                    # per-butik link to the bare chain name.
                    "store_label": ps.store_label,
                    "store_url": ps.store_url,
                    "check_frequency_hours": ps.check_frequency_hours,
                    "check_weekdays": ps.check_weekdays,
                    "is_active": ps.is_active,
                    # The package data follows the LINK it describes.
                    "package_size": ps.package_size,
                    "package_quantity": as_float(ps.package_quantity),
                    "scraped_package_quantity": as_float(ps.scraped_package_quantity),
                }
                for ps, store in ps_rows
            ]

            # Get watches for this product in this context
            watch_stmt = select(PriceWatch).where(
                PriceWatch.product_id == product.id,
                PriceWatch.tenant_id == tenant_id,
                PriceWatch.is_active.is_(True),
            )
            watch_result = await session.execute(watch_stmt)
            watches = watch_result.scalars().all()

            watches_data = [
                {
                    "email_address": watch.email_address,
                    "target_price_sek": (
                        float(watch.target_price_sek) if watch.target_price_sek else None
                    ),
                    "alert_on_any_offer": watch.alert_on_any_offer,
                    "price_drop_threshold_percent": watch.price_drop_threshold_percent,
                    "unit_price_target_sek": (
                        float(watch.unit_price_target_sek) if watch.unit_price_target_sek else None
                    ),
                    "unit_price_drop_threshold_percent": watch.unit_price_drop_threshold_percent,
                }
                for watch in watches
            ]

            # No package fields here: a product is the abstract good. Its packages are listed
            # on the store links above.
            product_dict: dict[str, Any] = {
                "id": str(product.id),
                "name": product.name,
                "brand": product.brand,
                "category": product.category,
                "unit": product.unit,
                "store_links": store_links,
                "watches": watches_data,
            }
            products_data.append(product_dict)

        # Build export data
        export_data: dict[str, Any] = {
            # 1.1 adds store_label on each link and store_url on each history row (1.0 keyed
            # history by product+store_slug, which cannot address one of several links at the
            # same store). Import still accepts 1.0.
            "version": "1.1",
            "exported_at": datetime.now(UTC).isoformat(),
            "tenant_id": str(tenant_id),
            "products": products_data,
            "include_price_history": include_history,
            "price_history": [],
        }

        # Optionally include price history
        if include_history:
            cutoff_date = (
                datetime.min
                if full_history
                else datetime.now(UTC).replace(tzinfo=None) - timedelta(days=history_days)
            )
            price_history: list[dict[str, Any]] = []

            for product in products:
                # Get price points for all product stores
                ps_history_stmt = select(ProductStore).where(ProductStore.product_id == product.id)
                ps_history_result = await session.execute(ps_history_stmt)
                product_stores = ps_history_result.scalars().all()

                for ps in product_stores:
                    price_stmt = (
                        select(PricePoint, Store)
                        .join(ProductStore, PricePoint.product_store_id == ProductStore.id)
                        .join(Store, ProductStore.store_id == Store.id)
                        .where(PricePoint.product_store_id == ps.id)
                        .where(PricePoint.checked_at >= cutoff_date)
                        .order_by(PricePoint.checked_at.desc())
                    )
                    price_result = await session.execute(price_stmt)
                    price_rows = price_result.all()

                    for pp, store in price_rows:
                        price_history.append(
                            {
                                "product_id": str(product.id),
                                "store_slug": store.slug,
                                # THE key on import: a product may hold several links at one
                                # store (a 24-pack and an 8-pack), so product+slug addresses
                                # the wrong row. store_url is the link's natural key.
                                "store_url": ps.store_url,
                                "checked_at": pp.checked_at.isoformat(),
                                "price_sek": float(pp.price_sek) if pp.price_sek else None,
                                # The only unit price worth persisting in an export is the one
                                # actually OBSERVED on the page. The comparable kr/unit is
                                # derived from the link's quantity, so re-deriving it on import
                                # is correct behavior, not data loss (04.1 D-04).
                                "store_unit_price_sek": as_float(pp.store_unit_price_sek),
                                "offer_price_sek": (
                                    float(pp.offer_price_sek) if pp.offer_price_sek else None
                                ),
                                "offer_type": pp.offer_type,
                                "offer_details": pp.offer_details,
                                "in_stock": pp.in_stock,
                            }
                        )

            export_data["price_history"] = price_history

        # Generate filename
        date_str = datetime.now(UTC).strftime("%Y-%m-%d")
        filename = f"price-tracker-export-{date_str}.json"

        json_content = json.dumps(export_data, indent=2, ensure_ascii=False)

        return Response(
            content=json_content,
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    except HTTPException:
        raise
    except Exception as e:
        LOGGER.exception("Failed to export price tracker data")
        raise HTTPException(status_code=500, detail="Failed to export data") from e


# A real backup is tens of KB (prod: 38 KB) and file.read() buffers the whole upload —
# the cap guards the container's memory, not any legitimate use.
_IMPORT_MAX_BYTES = 20 * 1024 * 1024


def _import_quantity(raw: Any, store_url: str, warnings: list[str]) -> Decimal | None:
    """A package amount from an import file, or None with a warning when untrustable.

    Same bounds as the interactive endpoints (positive, within Numeric(12,4)) — dropped
    rather than clamped, because a dropped amount lands the link in the "saknar mängd"
    facet while a wrong one silently corrupts every kr/unit ranking it touches.
    """
    if not raw:
        return None
    try:
        value = Decimal(str(raw))
    except (InvalidOperation, ValueError):
        warnings.append(f"Oläsbar mängd '{raw}' för '{store_url}' - importerad utan mängd")
        return None
    if value <= 0 or value > MAX_PACKAGE_QUANTITY:
        warnings.append(f"Ogiltig mängd {raw} för '{store_url}' - importerad utan mängd")
        return None
    return value


@router.post(
    "/import",
)
async def import_data(
    file: UploadFile,
    mode: str = "merge",
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Import price tracker data from JSON.

    Imports products, store links, watches and price history from a previously
    exported JSON file.

    The import is the ONE write path fed by a file rather than by an extractor or a
    validated form, so it re-applies the same invariants those paths enforce: an
    offer at or above ordinarie is dropped (v0.32.1 — a pre-fix backup would
    otherwise restore the inversion), a package amount outside (0, MAX] is dropped
    (a negative amount sorts FIRST in every cheapest-per-unit ranking), and an
    existing product's `unit` is never overwritten (the same one-way door
    ProductUpdate documents: re-scaling every link's quantity silently misscales
    the product's whole kr/unit history). A new link whose address is not its
    store's is not created, and its history rows are skipped with it. Each drop is a
    warning, never a guess.

    Args:
        file: JSON file upload.
        mode: Import mode - "merge" (update existing, add new) or "replace"
            (delete THIS TENANT'S WATCHES first, then merge — products and links
            are shared and are always merged, never deleted).
        session: Database session.

    Returns:
        Summary with counts of created, updated, skipped items and any warnings.

    Security:
        Requires IAP header auth (X-Auth-Request-Email).
        Only imports data to the user's own context.
    """
    if mode not in ("merge", "replace"):
        raise HTTPException(status_code=400, detail="mode måste vara 'merge' eller 'replace'")

    try:
        # Get user's context
        tenant_id = DEFAULT_TENANT_ID

        # Read and parse JSON — bounded: file.read() buffers the whole upload in memory,
        # and a real backup is tens of KB (prod: 38 KB), so 20 MB is generous headroom
        # rather than a limit anyone hits by accident.
        if file.size is not None and file.size > _IMPORT_MAX_BYTES:
            raise HTTPException(
                status_code=413,
                detail="Filen är för stor för en import (max 20 MB)",
            )
        content = await file.read()
        if len(content) > _IMPORT_MAX_BYTES:
            raise HTTPException(
                status_code=413,
                detail="Filen är för stor för en import (max 20 MB)",
            )
        try:
            data = json.loads(content.decode("utf-8"))
        except json.JSONDecodeError as e:
            raise HTTPException(status_code=400, detail=f"Ogiltig JSON: {e}") from e

        # Validate version. 1.0 files stay importable — they simply carry no store_label and
        # no store_url on history rows, so those parts degrade rather than fail.
        version = data.get("version")
        if version not in ("1.0", "1.1"):
            raise HTTPException(
                status_code=400, detail=f"Versionen av exporten stöds inte: {version}"
            )

        products_data = data.get("products", [])
        if not isinstance(products_data, list):
            raise HTTPException(status_code=400, detail="Ogiltigt format på products")

        # Get all stores for slug lookup
        stores_stmt = select(Store)
        stores_result = await session.execute(stores_stmt)
        stores = stores_result.scalars().all()
        store_by_slug: dict[str, Store] = {store.slug: store for store in stores}

        # If replace mode, delete all user's watches first (products are shared).
        # No commit here — the delete rides the same transaction as the import,
        # so a failed import rolls back to the pre-import state instead of
        # leaving the watches gone.
        if mode == "replace":
            delete_stmt = delete(PriceWatch).where(PriceWatch.tenant_id == tenant_id)
            await session.execute(delete_stmt)

        # Import statistics
        products_created = 0
        products_updated = 0
        products_skipped = 0
        store_links_created = 0
        store_links_skipped = 0
        watches_created = 0
        watches_skipped = 0
        warnings: list[str] = []

        for prod_data in products_data:
            # Validate required fields
            name = prod_data.get("name")
            if not name:
                warnings.append("Skipped product with missing name")
                products_skipped += 1
                continue

            brand = prod_data.get("brand")

            # Find or create product by name+brand
            product_stmt = select(Product).where(Product.name == name)
            if brand:
                product_stmt = product_stmt.where(Product.brand == brand)
            else:
                product_stmt = product_stmt.where(Product.brand.is_(None))

            product_result = await session.execute(product_stmt)
            product = product_result.scalar_one_or_none()

            unit = prod_data.get("unit")
            if unit is not None and unit not in CANONICAL_UNITS:
                # The same gate quick-add applies: a product created as "ml" or "gram"
                # flags a unit conflict on every scrape forever, and unit is immutable
                # once set (see ProductUpdate) — so the only repair would be delete
                # and recreate, losing the history this import exists to restore.
                warnings.append(f"Ogiltig enhet '{unit}' för '{name}' - importerad utan enhet")
                unit = None

            if product:
                # Update existing product. Package data is NOT a product attribute any more —
                # an import entry carries it on each store link instead.
                product.category = normalize_category(prod_data.get("category")) or product.category
                # unit is deliberately NOT overwritten: every link's quantity is scaled in
                # this unit, so changing it silently misscales the product's whole kr/unit
                # history — the exact one-way door PUT /products refuses with a 400.
                if unit is not None and product.unit is not None and unit != product.unit:
                    warnings.append(
                        f"Enheten för '{name}' ({product.unit}) behölls - "
                        f"filen säger '{unit}', men enheten skalar all historik"
                    )
                elif unit is not None and product.unit is None:
                    product.unit = unit
                products_updated += 1
            else:
                # Create new product
                product = Product(
                    tenant_id=tenant_id,
                    name=name,
                    brand=brand,
                    category=normalize_category(prod_data.get("category")),
                    unit=unit,
                )
                session.add(product)
                await session.flush()  # Get product ID
                products_created += 1

            # Process store links
            for link_data in prod_data.get("store_links", []):
                store_slug = link_data.get("store_slug")
                store_url = link_data.get("store_url")

                if not store_slug or not store_url:
                    warnings.append("Skipped store link with missing slug or URL")
                    store_links_skipped += 1
                    continue

                store = store_by_slug.get(store_slug)
                if not store:
                    warnings.append(f"Store slug '{store_slug}' not found, skipped link")
                    store_links_skipped += 1
                    continue

                # Check if link already exists. Dedupe on store_url — the link's natural key.
                # The old (product_id, store_id) pair is no longer single-valued: a product may
                # hold several links at one store (a 24-pack and an 8-pack), and resolving on
                # the pair raises MultipleResultsFound.
                ps_stmt = select(ProductStore).where(ProductStore.store_url == store_url)
                ps_result = await session.execute(ps_stmt)
                existing_ps = ps_result.scalar_one_or_none()
                if not existing_ps:
                    # A new link is saved trimmed, as on the other paths; one already
                    # stored under the file's exact text was found above.
                    store_url = store_url.strip()
                    ps_stmt = select(ProductStore).where(ProductStore.store_url == store_url)
                    existing_ps = (await session.execute(ps_stmt)).scalar_one_or_none()

                if not existing_ps and match_store_by_url(store_url, [store]) is None:
                    # Same rule as every other path that saves a link. Only this link is
                    # dropped; its history rows then find no link and are skipped too.
                    warnings.append(
                        f"Adressen '{store_url}' hör inte till {store.name} - länken hoppades över"
                    )
                    store_links_skipped += 1
                elif not existing_ps:
                    # Outside (0, MAX] the amount is dropped, never guessed: a negative
                    # amount gives a negative kr/unit that sorts FIRST in every
                    # cheapest-per-unit ranking, and above Numeric(12,4) Postgres would
                    # fail the whole import at flush. Dropped = the link lands in the
                    # "saknar mängd" facet, which is the honest state.
                    link_package_qty = _import_quantity(
                        link_data.get("package_quantity"), store_url, warnings
                    )
                    scraped_qty = _import_quantity(
                        link_data.get("scraped_package_quantity"), store_url, warnings
                    )

                    # Create new link — the link owns the packaging.
                    ps = ProductStore(
                        product_id=product.id,
                        store_id=store.id,
                        store_url=store_url,
                        # The per-butik display name; absent in a 1.0 file (None = chain name).
                        store_label=link_data.get("store_label"),
                        # Absent schedule fields = inherit the store's schedule (the old
                        # 168h import default predates store-level schedules).
                        check_frequency_hours=link_data.get("check_frequency_hours"),
                        check_weekdays=link_data.get("check_weekdays"),
                        is_active=link_data.get("is_active", True),
                        package_size=link_data.get("package_size"),
                        package_quantity=link_package_qty,
                        # Evidence of what the page said, kept so a restored link does not
                        # re-flag a conflict the operator already settled.
                        scraped_package_quantity=scraped_qty,
                    )
                    session.add(ps)
                    store_links_created += 1
                else:
                    store_links_skipped += 1

            # Process watches
            for watch_data in prod_data.get("watches", []):
                email = watch_data.get("email_address")
                if not email or not EMAIL_PATTERN.match(email):
                    warnings.append(f"Skipped watch with invalid email: {email}")
                    watches_skipped += 1
                    continue

                # Check if watch already exists
                watch_stmt = select(PriceWatch).where(
                    PriceWatch.product_id == product.id,
                    PriceWatch.tenant_id == tenant_id,
                    PriceWatch.email_address == email,
                    PriceWatch.is_active.is_(True),
                )
                watch_result = await session.execute(watch_stmt)
                existing_watch = watch_result.scalar_one_or_none()

                if not existing_watch:
                    target_price = None
                    if watch_data.get("target_price_sek"):
                        target_price = Decimal(str(watch_data["target_price_sek"]))

                    unit_target = None
                    if watch_data.get("unit_price_target_sek"):
                        unit_target = Decimal(str(watch_data["unit_price_target_sek"]))

                    watch = PriceWatch(
                        product_id=product.id,
                        tenant_id=tenant_id,
                        email_address=email,
                        target_price_sek=target_price,
                        alert_on_any_offer=watch_data.get("alert_on_any_offer", False),
                        price_drop_threshold_percent=watch_data.get("price_drop_threshold_percent"),
                        unit_price_target_sek=unit_target,
                        unit_price_drop_threshold_percent=watch_data.get(
                            "unit_price_drop_threshold_percent"
                        ),
                        is_active=True,
                    )
                    session.add(watch)
                    watches_created += 1
                else:
                    watches_skipped += 1

        # Price history. The export has always carried it and the import always dropped it on
        # the floor, so `include_history=true` bought nothing but a bigger file — for a price
        # tracker, the history IS the asset worth restoring.
        price_points_created = 0
        price_points_skipped = 0
        history_rows = data.get("price_history") or []
        if history_rows:
            # New links were only added to the session above; flush so they have ids to key on.
            await session.flush()

            # store_url is the link's natural key (globally unique) — the one address that can
            # tell apart several links of the same product at the same store.
            link_stmt = select(ProductStore.store_url, ProductStore.id)
            link_by_url = {url: link_id for url, link_id in (await session.execute(link_stmt))}

            for row in history_rows:
                row_url = row.get("store_url")
                if not row_url:
                    # A 1.0 export keyed history by product+store_slug, which cannot address
                    # one of several links at one store. Skipping beats guessing wrong.
                    price_points_skipped += 1
                    continue

                link_id = link_by_url.get(row_url) or link_by_url.get(row_url.strip())
                if link_id is None:
                    warnings.append(f"No link for history URL '{row_url}', skipped price point")
                    price_points_skipped += 1
                    continue

                checked_at_raw = row.get("checked_at")
                price_raw = row.get("price_sek")
                if not checked_at_raw or price_raw is None:
                    price_points_skipped += 1
                    continue
                try:
                    price_dec = Decimal(str(price_raw))
                except (InvalidOperation, ValueError):
                    warnings.append(f"Oläsbart pris '{price_raw}', hoppade över prispunkten")
                    price_points_skipped += 1
                    continue
                if price_dec <= 0:
                    warnings.append(f"Pris {price_raw} <= 0, hoppade över prispunkten")
                    price_points_skipped += 1
                    continue
                try:
                    checked_at = datetime.fromisoformat(str(checked_at_raw))
                except ValueError:
                    warnings.append(f"Unparsable checked_at '{checked_at_raw}', skipped")
                    price_points_skipped += 1
                    continue
                # checked_at is a naive-UTC column; drop an offset rather than store a mix.
                if checked_at.tzinfo is not None:
                    checked_at = checked_at.astimezone(UTC).replace(tzinfo=None)

                # (link, checked_at) identifies a reading, so re-importing the same file adds
                # nothing instead of duplicating every point.
                dup_stmt = select(PricePoint.id).where(
                    PricePoint.product_store_id == link_id,
                    PricePoint.checked_at == checked_at,
                )
                if (await session.execute(dup_stmt)).first() is not None:
                    price_points_skipped += 1
                    continue

                offer_dec = None
                offer_type = row.get("offer_type")
                offer_details = row.get("offer_details")
                if row.get("offer_price_sek") is not None:
                    try:
                        offer_dec = Decimal(str(row["offer_price_sek"]))
                    except (InvalidOperation, ValueError):
                        offer_dec = None
                # The v0.32.1 invariant, at the last write path that lacked it: a backup
                # taken before the fix (or a hand-edited file) restores the inversion,
                # and effective = coalesce(offer, price) re-prices the link at the HIGHER
                # number in every ranking. Refused wholesale — price, type AND details.
                if offer_dec is not None and (offer_dec <= 0 or offer_dec >= price_dec):
                    warnings.append(
                        f"Erbjudande {offer_dec} >= ordinarie {price_dec} for "
                        f"'{row_url}' - importerat utan erbjudande"
                    )
                    offer_dec, offer_type, offer_details = None, None, None

                session.add(
                    PricePoint(
                        product_store_id=link_id,
                        price_sek=price_dec,
                        store_unit_price_sek=(
                            Decimal(str(row["store_unit_price_sek"]))
                            if row.get("store_unit_price_sek") is not None
                            else None
                        ),
                        offer_price_sek=offer_dec,
                        offer_type=offer_type,
                        offer_details=offer_details,
                        in_stock=row.get("in_stock", True),
                        checked_at=checked_at,
                    )
                )
                price_points_created += 1

        await session.commit()

        return {
            "message": "Import completed",
            "mode": mode,
            "summary": {
                "products_created": products_created,
                "products_updated": products_updated,
                "products_skipped": products_skipped,
                "store_links_created": store_links_created,
                "store_links_skipped": store_links_skipped,
                "watches_created": watches_created,
                "watches_skipped": watches_skipped,
                "price_points_created": price_points_created,
                "price_points_skipped": price_points_skipped,
                "warnings": warnings,
            },
        }

    except HTTPException:
        raise
    except Exception as e:
        await session.rollback()
        LOGGER.exception("Failed to import price tracker data")
        raise HTTPException(status_code=500, detail="Failed to import data") from e


@router.get("/scheduler/status")
async def scheduler_status(
    request: Request,
    admin_email: str = Depends(require_auth),
    session: AsyncSession = Depends(get_db),
):
    """Get price check scheduler status, statistics, and data freshness.

    `last_check_at` / `next_check_at` make the WEEKLY rhythm visible: prices refresh on
    the links' check days (Mondays for the offer chains), and the user should be able to
    see how fresh the numbers are and when the next round comes — not guess.

    Returns:
        Scheduler running state, last summary date, check stats, and freshness bounds.

    Security:
        Requires IAP header auth (X-Auth-Request-Email).
    """
    scheduler = request.app.state.scheduler
    status: dict[str, Any] = (
        {"running": False, "enabled": None, "role": None, "last_summary_date": None, "stats": None}
        if scheduler is None
        else scheduler.get_status()
    )
    try:
        bounds = (
            await session.execute(
                select(
                    func.max(ProductStore.last_checked_at),
                    func.min(ProductStore.next_check_at),
                ).where(ProductStore.is_active.is_(True))
            )
        ).first()
        last_check, next_check = bounds if bounds else (None, None)
        status["last_check_at"] = last_check.isoformat() if last_check else None
        status["next_check_at"] = next_check.isoformat() if next_check else None
    except Exception:
        # Freshness is decoration on a status endpoint — never let it break the page load.
        LOGGER.exception("Failed to read check freshness bounds")
        status.setdefault("last_check_at", None)
        status.setdefault("next_check_at", None)
    return status


@router.get("/stats")
async def get_statistics(
    weeks: int = 0,
    session: AsyncSession = Depends(get_db),
    admin_email: str = Depends(require_auth),
) -> dict[str, object]:
    """Everything the Statistik page shows, computed by domain.stats.

    A thin passthrough on purpose: the computation is THE definition and lives in the domain
    (Gotcha 4 is what a second copy in here turns into). GET-only, and the module it calls has
    no write path at all — statistics must never be able to influence check scheduling.

    Args:
        weeks: Window in weeks; 0 (the default) means since the first observation. A fixed
            12-week window renders four days of history inside a quarter-long frame and reads
            as broken, so "sedan start" is the honest default while the history is young.

    Security:
        Requires IAP header auth (X-Auth-Request-Email). Readable by every authenticated
        reader, like /export and /logs.
    """
    try:
        payload = await build_statistics(session, weeks=weeks if weeks > 0 else None)
        # Composed here rather than inside build_statistics: the validator is its own
        # domain judgement (domain/validation.py — THE definition, the buy-list email reads
        # the same one), and it ignores the period filter on purpose — data quality is
        # about NOW, not about a window.
        payload["data_quality"] = await data_quality(session)
        return payload
    except Exception as e:
        LOGGER.exception("Failed to build statistics")
        raise HTTPException(status_code=500, detail="Failed to build statistics") from e


@router.get("/logs")
async def get_logs(
    limit: int = 200,
    level: str = "INFO",
    admin_email: str = Depends(require_auth),
) -> dict[str, Any]:
    """Recent application log records (newest first) for the portal's Loggar page.

    Reads the in-memory ring buffer (infra.logbuffer) — the extraction path chosen,
    model fallbacks, WAF blocks, and other operational events the app already logs. The
    buffer is ephemeral (cleared on restart) and holds the app's own loggers only, not
    uvicorn access lines.

    Args:
        limit: Max records to return (1–1000).
        level: Minimum level — DEBUG / INFO / WARNING / ERROR / CRITICAL.

    Security:
        Requires IAP header auth (X-Auth-Request-Email).
    """
    limit = max(1, min(limit, 1000))
    records = get_log_buffer().get_records(limit=limit, min_level=level)
    return {"logs": records, "count": len(records)}


@router.get("/", response_class=HTMLResponse)
async def price_tracker_dashboard(principal: Principal = Depends(get_principal)) -> HTMLResponse:
    """Server-rendered dashboard for price tracking.
        HTML dashboard for managing products, deals, and price watches.

    Served with Cache-Control: no-cache — the page is the whole UI, and without the
    header a browser may keep a heuristically-cached copy across deploys: after
    v0.45.0 a cached page silently enforced the OLD input validation (step="0.01"
    refusing the 0.024 the fresh page accepts), which reads as "the fix didn't work".
    no-cache (revalidate, not no-store) is enough: there is no validator on the
    response, so revalidation always fetches the current page.

    Security:
        Requires IAP header auth (X-Auth-Request-Email). A reader gets the same page
        with every write control removed — the server is still the real gate (the
        router dependency 403s the writes regardless), but a button that always fails
        is worse than no button.
    """
    templates = Path(__file__).parent / "templates"
    parts = (
        (templates / "admin.html").read_text(encoding="utf-8").split("<!-- SECTION_SEPARATOR -->")
    )

    content = parts[0] if len(parts) > 0 else ""
    # Inject the category <select> options from the ONE canonical list so the three dialogs
    # (create / edit / quick-add) can never drift from domain.categories. The forms carry a
    # <!--CATEGORY_OPTIONS--> placeholder; escape() covers the "&" in names like "Bröd & Bageri".
    import html as html_module

    category_options = '<option value="">— ingen —</option>' + "".join(
        f'<option value="{html_module.escape(c)}">{html_module.escape(c)}</option>'
        for c in PRODUCT_CATEGORIES
    )
    content = content.replace("<!--CATEGORY_OPTIONS-->", category_options)
    extra_css = parts[1] if len(parts) > 1 else ""
    extra_js = parts[2] if len(parts) > 2 else ""

    # The shell (outer document, sidebar, header, mobile chrome) and the design-system
    # CSS are templates too — they lived as string literals in this module until v0.51.0,
    # which meant the design tokens existed in two languages in two files. Small
    # per-principal strings go in via %%…%% tokens (pre-escaped here); the CSS/HTML/JS
    # blocks via placeholder comments and .replace(), never str.format() — both block
    # types are full of braces.
    shell = (templates / "shell.html").read_text(encoding="utf-8")
    base_css = (templates / "shell.css").read_text(encoding="utf-8")

    safe_email = html_module.escape(principal.email)
    # The role travels as a body class, not as an injected JS literal: the CSS hides the
    # static write controls off it, and the JS reads it back (IS_ADMIN) to decide which
    # row actions to build. One source, and nothing to escape.
    body_class = "role-admin" if principal.is_admin else "role-reader"
    # A reader keeps the role badge: a page whose write buttons are simply absent reads
    # as a broken deploy rather than as a permission level.
    role_badge = "" if principal.is_admin else '<span class="role-badge">Läsbehörighet</span>'

    page = (
        shell.replace("%%BODY_CLASS%%", body_class)
        .replace("%%EMAIL%%", safe_email)
        .replace("%%VERSION%%", f"v{_APP_VERSION}" if _APP_VERSION else "Price Tracker")
        .replace("%%ROLE_BADGE%%", role_badge)
        .replace("%%AVATAR%%", safe_email[0].upper() if safe_email else "?")
        .replace("<!--BASE_CSS-->", base_css)
        .replace("<!--EXTRA_CSS-->", extra_css)
        .replace("<!--CONTENT-->", content)
        .replace("<!--EXTRA_JS-->", extra_js)
    )
    return HTMLResponse(content=page, headers={"Cache-Control": "no-cache"})
