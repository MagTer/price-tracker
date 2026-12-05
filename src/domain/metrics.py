"""THE operational snapshot price-tracker exposes outside itself — ``GET /metrics``.

Why it exists: link failures were visible only inside the app (the Trasig länk facet) and
as WARNING lines in the platform's log store. The operator asked on 2026-12-05 for them to
reach the home platform's daily brief, and chose this path over a log search: the verdict
"broken" is computed here, by ``domain.link_health`` — the one judgement — and the platform
only reads the count. A log query would have been a second definition of "broken" written
in another language against free-text messages, silently empty the day a message changes.

What it is NOT: an alarm. A product the store stopped selling is a fact for the brief, not
a fault (home-server:ADR-035). Nothing here decides whether to notify anyone.

Every store and every outcome is emitted, zeros included, so a missing series always means
"not read" rather than "none" — a reader must never have to guess which an absence is.
The format is Prometheus text exposition 0.0.4, written by hand: five gauges do not justify
a new dependency, and both the platform's current scraper and its planned one read it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import func, select

from domain.link_health import broken_links
from domain.models import CheckAttempt, Product, ProductStore, Store
from domain.tenant import DEFAULT_TENANT_ID

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

# The CheckAttempt.outcome states (models.py). Listed so each is emitted even at zero.
OUTCOMES = ("ok", "no_price", "fetch_failed", "blocked", "error")
ATTEMPT_WINDOW = timedelta(hours=24)


@dataclass
class StoreSnapshot:
    slug: str
    active_links: int = 0
    paused_links: int = 0
    broken_links: int = 0
    attempts: dict[str, int] = field(default_factory=lambda: dict.fromkeys(OUTCOMES, 0))
    last_attempt_at: datetime | None = None


async def snapshot(session: AsyncSession, now: datetime) -> list[StoreSnapshot]:
    """One row per store, sorted by slug. ``now`` is naive UTC, like ``checked_at``."""
    stores = {
        slug: StoreSnapshot(slug=slug)
        for slug in (await session.execute(select(Store.slug).order_by(Store.slug))).scalars()
    }

    links = (
        await session.execute(
            select(ProductStore.id, Store.slug, ProductStore.is_active)
            .join(Store, Store.id == ProductStore.store_id)
            .join(Product, Product.id == ProductStore.product_id)
            .where(Product.tenant_id == DEFAULT_TENANT_ID)
        )
    ).all()
    slug_of = {}
    for ps_id, slug, is_active in links:
        slug_of[ps_id] = slug
        if is_active:
            stores[slug].active_links += 1
        else:
            stores[slug].paused_links += 1
    for ps_id in await broken_links(session, slug_of):
        stores[slug_of[ps_id]].broken_links += 1

    attempts = await session.execute(
        select(Store.slug, CheckAttempt.outcome, func.count())
        .join(Store, Store.id == CheckAttempt.store_id)
        .where(CheckAttempt.checked_at >= now - ATTEMPT_WINDOW)
        .group_by(Store.slug, CheckAttempt.outcome)
    )
    for slug, outcome, count in attempts.all():
        # An outcome outside the known set is still counted, never dropped: a new state
        # added to check_log without updating OUTCOMES must show, not vanish.
        stores[slug].attempts[outcome] = count

    last = await session.execute(
        select(Store.slug, func.max(CheckAttempt.checked_at))
        .join(Store, Store.id == CheckAttempt.store_id)
        .group_by(Store.slug)
    )
    for slug, at in last.all():
        stores[slug].last_attempt_at = at

    return list(stores.values())


def _label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _number(value: float) -> str:
    # Not "{:g}": six significant digits would round a Unix timestamp to ~17 minutes.
    return str(value) if isinstance(value, int) else f"{value:.3f}"


def render(stores: list[StoreSnapshot]) -> str:
    """The snapshot as Prometheus text exposition."""
    out: list[str] = []

    def gauge(name: str, help_text: str, rows: list[tuple[str, float]]) -> None:
        out.append(f"# HELP {name} {help_text}")
        out.append(f"# TYPE {name} gauge")
        out.extend(f"{name}{{{labels}}} {_number(value)}" for labels, value in rows)

    def store_label(s: StoreSnapshot) -> str:
        return f'store="{_label(s.slug)}"'

    gauge(
        "price_tracker_links",
        "Links per store, by whether they are checked (state=active) or paused.",
        [
            (f'{store_label(s)},state="{state}"', n)
            for s in stores
            for state, n in (("active", s.active_links), ("paused", s.paused_links))
        ],
    )
    gauge(
        "price_tracker_broken_links",
        "Active links judged broken by domain.link_health (last 3 non-blocked checks failed).",
        [(store_label(s), s.broken_links) for s in stores],
    )
    gauge(
        "price_tracker_check_attempts_24h",
        "Check attempts per store in the last 24 hours, by outcome.",
        [
            (f'{store_label(s)},outcome="{_label(outcome)}"', n)
            for s in stores
            for outcome, n in s.attempts.items()
        ],
    )
    gauge(
        "price_tracker_last_check_attempt_timestamp_seconds",
        "Unix time of the store's newest check attempt; absent for a store never checked.",
        [
            # checked_at is naive UTC; timestamp() on a naive value would read it as local.
            (store_label(s), s.last_attempt_at.replace(tzinfo=UTC).timestamp())
            for s in stores
            if s.last_attempt_at is not None
        ],
    )
    return "\n".join(out) + "\n"
