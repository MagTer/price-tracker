"""Tests for MCP server tools and bearer-token auth."""

import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from fastapi import FastAPI

import mcp_server.server as server_mod
from mcp_server.auth import BearerTokenMiddleware
from mcp_server.server import check_price, compare_stores, find_deals, list_products


class TestBearerTokenMiddleware:
    async def test_missing_token_rejected(self):
        calls = []

        async def app(scope, receive, send):
            calls.append("app")

        middleware = BearerTokenMiddleware(app, "secret123")

        responses = []

        async def mock_send(msg):
            responses.append(msg)

        scope = {"type": "http", "headers": []}
        await middleware(scope, None, mock_send)

        assert len(responses) == 2
        assert responses[0]["status"] == 401
        assert "app" not in calls

    async def test_wrong_token_rejected(self):
        async def app(scope, receive, send):
            pass

        middleware = BearerTokenMiddleware(app, "secret123")
        responses = []

        async def mock_send(msg):
            responses.append(msg)

        scope = {
            "type": "http",
            "headers": [(b"authorization", b"Bearer wrong")],
        }
        await middleware(scope, None, mock_send)
        assert responses[0]["status"] == 401

    async def test_valid_token_allowed(self):
        calls = []

        async def app(scope, receive, send):
            calls.append("app")

        middleware = BearerTokenMiddleware(app, "secret123")
        scope = {
            "type": "http",
            "headers": [(b"authorization", b"Bearer secret123")],
        }
        await middleware(scope, None, lambda x: None)
        assert "app" in calls

    async def test_non_http_passes_through(self):
        calls = []

        async def app(scope, receive, send):
            calls.append("app")

        middleware = BearerTokenMiddleware(app, "secret123")
        scope = {"type": "websocket", "headers": []}
        await middleware(scope, None, lambda x: None)
        assert "app" in calls


def _link(**overrides):
    """A get_links_for_product() row — every key the service actually emits (04.1-03)."""
    row = {
        "product_store_id": "ps1",
        "store_id": "s1",
        "store_name": "Willys",
        "store_label": None,
        "store_slug": "willys",
        "store_url": "https://willys.se/lambi-24",
        "check_frequency_hours": None,
        "check_weekdays": None,
        "schedule_inherited": True,
        "effective_check_weekdays": [0, 4],
        "effective_check_frequency_hours": 72,
        "store_schedule": {"weekdays": [0, 4], "frequency_hours": 72},
        "package_size": "24-pack",
        "package_quantity": 24.0,
        "scraped_package_quantity": None,
        "price_sek": 139.90,
        "offer_price_sek": None,
        "store_unit_price_sek": 5.83,
        "unit_price_sek": 5.83,
        "in_stock": True,
        "checked_at": datetime(2026, 7, 14, 6, 0, tzinfo=UTC),
        "needs_amount": False,
        "quantity_mismatch": False,
    }
    row.update(overrides)
    return row


def _history_row(**overrides):
    """A get_price_history() row — every key the service actually emits (04.1-03)."""
    row = {
        "checked_at": datetime(2026, 7, 14, 6, 0, tzinfo=UTC),
        "product_store_id": "ps1",
        "store_name": "Apotea",
        "store_slug": "apotea",
        "package_size": None,
        "package_quantity": None,
        "price_sek": 149.0,
        "offer_price_sek": None,
        "store_unit_price_sek": None,
        "unit_price_sek": None,
        "in_stock": True,
    }
    row.update(overrides)
    return row


# The canonical Lambi scenario, in the order get_links_for_product() returns it:
# ranked by the COMPUTED kr/rulle, with the link that still needs an amount last.
# The Coop row deliberately carries a store-printed kr/100g value — the reason the
# printed number can never be the sort key (04.1 D-05).
LAMBI_LINKS = [
    _link(
        product_store_id="ps1",
        store_id="s1",
        store_name="Willys",
        store_slug="willys",
        store_url="https://willys.se/lambi-24",
        package_size="24-pack",
        package_quantity=24.0,
        price_sek=139.90,
        store_unit_price_sek=5.83,
        unit_price_sek=5.83,
    ),
    _link(
        product_store_id="ps2",
        store_id="s2",
        store_name="ICA",
        store_slug="ica",
        store_url="https://ica.se/lambi-8",
        package_size="8-pack",
        package_quantity=8.0,
        price_sek=59.90,
        store_unit_price_sek=8.10,
        unit_price_sek=7.49,
    ),
    _link(
        product_store_id="ps3",
        store_id="s3",
        store_name="Coop",
        store_slug="coop",
        store_url="https://coop.se/lambi",
        package_size=None,
        package_quantity=None,
        price_sek=129.0,
        store_unit_price_sek=12.90,
        unit_price_sek=None,
        needs_amount=True,
    ),
]


class TestMcpTools:
    @patch("mcp_server.server._get_service")
    async def test_check_price_found(self, mock_get_svc):
        mock_service = MagicMock()
        mock_service.get_products = AsyncMock(
            return_value=[
                {
                    "id": "p1",
                    "name": "Apotea Omega-3",
                    "brand": "Apotea",
                }
            ]
        )
        mock_service.get_price_history = AsyncMock(
            return_value=[_history_row(price_sek=149.0, in_stock=True)]
        )
        mock_get_svc.return_value = mock_service

        result = await check_price("omega-3")
        assert "Apotea Omega-3" in result
        assert "149.00 kr" in result

    @patch("mcp_server.server._get_service")
    async def test_check_price_reports_real_stock(self, mock_get_svc):
        """`in_stock` was a dead key until 04.1-03 — every product read "slut i lager"."""
        mock_service = MagicMock()
        mock_service.get_products = AsyncMock(
            return_value=[{"id": "p1", "name": "Lambi", "brand": "Lambi"}]
        )
        mock_service.get_price_history = AsyncMock(
            return_value=[_history_row(store_name="Willys", in_stock=True)]
        )
        mock_get_svc.return_value = mock_service

        result = await check_price("lambi")
        assert "i lager" in result
        assert "slut i lager" not in result

    @patch("mcp_server.server._get_service")
    async def test_check_price_keeps_two_links_at_one_store_apart(self, mock_get_svc):
        """Deduping on store NAME would have shown only one of these two packs."""
        mock_service = MagicMock()
        mock_service.get_products = AsyncMock(
            return_value=[{"id": "p1", "name": "Lambi", "brand": "Lambi"}]
        )
        mock_service.get_price_history = AsyncMock(
            return_value=[
                _history_row(
                    product_store_id="ps1",
                    store_name="Willys",
                    package_size="24-pack",
                    price_sek=139.90,
                ),
                _history_row(
                    product_store_id="ps2",
                    store_name="Willys",
                    package_size="8-pack",
                    price_sek=59.90,
                ),
            ]
        )
        mock_get_svc.return_value = mock_service

        result = await check_price("lambi")
        assert "139.90 kr" in result
        assert "59.90 kr" in result
        assert "24-pack" in result
        assert "8-pack" in result

    @patch("mcp_server.server._get_service")
    async def test_check_price_not_found(self, mock_get_svc):
        mock_service = MagicMock()
        mock_service.get_products = AsyncMock(return_value=[])
        mock_get_svc.return_value = mock_service

        result = await check_price("nonexistent")
        assert "Inga produkter" in result

    @patch("mcp_server.server._get_service")
    async def test_find_deals(self, mock_get_svc):
        mock_service = MagicMock()
        mock_service.get_current_deals = AsyncMock(
            return_value=[
                {
                    "product_name": "Mjolk",
                    "store_name": "Willys",
                    "regular_price_sek": 15.0,
                    "offer_price_sek": 10.0,
                    "offer_type": "extrapris",
                }
            ]
        )
        mock_get_svc.return_value = mock_service

        result = await find_deals("grocery")
        assert "Mjolk" in result
        assert "10.00 kr" in result

    @patch("mcp_server.server._get_service")
    async def test_find_deals_marks_an_online_only_campaign(self, mock_get_svc):
        """The channel caveat reaches the agent in the portal's own words.

        An agent answering "what should I buy, and where" would otherwise send someone to
        a till that charges ordinarie — the trip that produced this field. MCP PRINTS the
        sentence the domain composed (`offer_channel_note`) and never words it itself, so
        the three surfaces cannot drift apart.
        """
        mock_service = MagicMock()
        mock_service.get_current_deals = AsyncMock(
            return_value=[
                {
                    "product_name": "Bryggkaffe",
                    "store_name": "ICA Supermarket Björksätra",
                    "regular_price_sek": 68.44,
                    "offer_price_sek": 65.0,
                    "offer_type": "kampanj",
                    "offer_online_only": True,
                    "offer_channel_note": (
                        "finns inte i butikens veckoblad — kan gälla endast e-handeln"
                    ),
                }
            ]
        )
        mock_get_svc.return_value = mock_service

        result = await find_deals("grocery")
        assert "finns inte i butikens veckoblad — kan gälla endast e-handeln" in result

    @patch("mcp_server.server._get_service")
    async def test_find_deals_stays_quiet_without_the_flag(self, mock_get_svc):
        mock_service = MagicMock()
        mock_service.get_current_deals = AsyncMock(
            return_value=[
                {
                    "product_name": "Mjolk",
                    "store_name": "Willys",
                    "regular_price_sek": 15.0,
                    "offer_price_sek": 10.0,
                    "offer_type": "extrapris",
                    "offer_online_only": None,
                    "offer_channel_note": None,
                }
            ]
        )
        mock_get_svc.return_value = mock_service

        result = await find_deals("grocery")
        assert "e-handeln" not in result

    @patch("mcp_server.server._get_service")
    async def test_compare_stores_one_row_per_link_ranked_by_unit_price(self, mock_get_svc):
        """The Lambi scenario: three links, cheapest-per-roll first (04.1 D-13)."""
        mock_service = MagicMock()
        mock_service.get_products = AsyncMock(
            return_value=[{"id": "p1", "name": "Lambi Toalettpapper", "unit": "st"}]
        )
        mock_service.get_links_for_product = AsyncMock(return_value=LAMBI_LINKS)
        mock_get_svc.return_value = mock_service

        result = await compare_stores("lambi")
        rows = [ln for ln in result.splitlines() if ln.startswith("| ") and " kr" in ln]

        # One row per LINK — three links, three rows (not one row per store).
        assert len(rows) == 3

        # The service's ranking is preserved: the tool renders, it does not re-sort.
        assert rows[0].startswith("| Willys | 24-pack")
        assert rows[1].startswith("| ICA | 8-pack")

        # Computed and store-printed values live in DIFFERENT columns (04.1 D-05).
        header = next(ln for ln in result.splitlines() if "Jämförspris" in ln)
        assert "Butiken anger" in header
        cols = [c.strip() for c in header.strip("|").split("|")]
        computed_col = cols.index("Jämförspris (kr/st)")
        printed_col = cols.index("Butiken anger")
        assert computed_col != printed_col

        # The kr/unit column shows a real number — it printed N/A for EVERY row from
        # extraction until this plan, because the key it read never existed.
        willys_cells = [c.strip() for c in rows[0].strip("|").split("|")]
        ica_cells = [c.strip() for c in rows[1].strip("|").split("|")]
        assert willys_cells[computed_col] == "5.83 kr"
        assert ica_cells[computed_col] == "7.49 kr"

        # ICA's row carries both: computed 7.49 beside the store's printed 8.10.
        assert ica_cells[printed_col] == "8.10 kr"
        assert ica_cells[computed_col] != ica_cells[printed_col]

        # The package label appears for the links that have one.
        assert "24-pack" in result
        assert "8-pack" in result

    @patch("mcp_server.server._get_service")
    async def test_compare_stores_marks_link_without_amount(self, mock_get_svc):
        """A NULL package_quantity renders a marker and does not crash (MODEL-07, 04.1 D-02)."""
        mock_service = MagicMock()
        mock_service.get_products = AsyncMock(
            return_value=[{"id": "p1", "name": "Lambi Toalettpapper", "unit": "st"}]
        )
        mock_service.get_links_for_product = AsyncMock(return_value=LAMBI_LINKS)
        mock_get_svc.return_value = mock_service

        result = await compare_stores("lambi")
        rows = [ln for ln in result.splitlines() if ln.startswith("| ") and " kr" in ln]

        # The un-priced link sorts last (the service put it there) and says what is wrong.
        assert rows[2].startswith("| Coop |")
        assert "saknar mängd" in rows[2]

    @patch("mcp_server.server._get_service")
    async def test_compare_stores_marks_a_paused_link(self, mock_get_svc):
        """A paused link's price is frozen, not a shelf anyone checked (price-tracker:ADR-001).
        Marked, not hidden — the same rule as in_stock."""
        mock_service = MagicMock()
        mock_service.get_products = AsyncMock(
            return_value=[{"id": "p1", "name": "Lambi Toalettpapper", "unit": "st"}]
        )
        links = [dict(link) for link in LAMBI_LINKS]
        links[0]["is_active"] = False
        mock_service.get_links_for_product = AsyncMock(return_value=links)
        mock_get_svc.return_value = mock_service

        result = await compare_stores("lambi")
        rows = [ln for ln in result.splitlines() if ln.startswith("| ") and " kr" in ln]

        assert rows[0].startswith("| Willys (pausad) |")
        assert "(pausad)" not in rows[1]

    @patch("mcp_server.server._get_service")
    async def test_compare_stores_two_links_same_store(self, mock_get_svc):
        """The phase's acceptance scenario at the MCP boundary.

        The old store-name dedupe would have dropped one of these rows entirely.
        """
        mock_service = MagicMock()
        mock_service.get_products = AsyncMock(
            return_value=[{"id": "p1", "name": "Lambi Toalettpapper", "unit": "st"}]
        )
        mock_service.get_links_for_product = AsyncMock(
            return_value=[
                _link(
                    product_store_id="ps1",
                    store_name="Willys",
                    package_size="24-pack",
                    package_quantity=24.0,
                    price_sek=139.90,
                    unit_price_sek=5.83,
                ),
                _link(
                    product_store_id="ps2",
                    store_name="Willys",
                    store_url="https://willys.se/lambi-8",
                    package_size="8-pack",
                    package_quantity=8.0,
                    price_sek=59.90,
                    unit_price_sek=7.49,
                ),
            ]
        )
        mock_get_svc.return_value = mock_service

        result = await compare_stores("lambi")
        rows = [ln for ln in result.splitlines() if ln.startswith("| Willys")]

        assert len(rows) == 2
        assert "24-pack" in rows[0]
        assert "8-pack" in rows[1]

    @patch("mcp_server.server._get_service")
    async def test_compare_stores_not_found(self, mock_get_svc):
        mock_service = MagicMock()
        mock_service.get_products = AsyncMock(return_value=[])
        mock_get_svc.return_value = mock_service

        result = await compare_stores("nonexistent")
        assert "Inga produkter" in result

    @patch("mcp_server.server._get_service")
    async def test_list_products_shows_linked_store_names(self, mock_get_svc):
        """Store names come from the batched helper — the old product["stores"] key never
        existed, so every product printed "Ej länkad"."""
        mock_service = MagicMock()
        mock_service.get_products = AsyncMock(
            return_value=[
                {
                    "id": "p1",
                    "name": "Toalettpapper",
                    "brand": "Lambi",
                    "category": "Hushall",
                }
            ]
        )
        mock_service.get_store_names_by_product = AsyncMock(return_value={"p1": ["ICA", "Willys"]})
        mock_get_svc.return_value = mock_service

        result = await list_products()
        assert "Toalettpapper" in result
        assert "ICA, Willys" in result
        assert "Ej länkad" not in result
        mock_service.get_store_names_by_product.assert_awaited_once()

    @patch("mcp_server.server._get_service")
    async def test_list_products_marks_only_unlinked_products(self, mock_get_svc):
        """ "Ej länkad" appears only for products that genuinely have no links."""
        mock_service = MagicMock()
        mock_service.get_products = AsyncMock(
            return_value=[
                {"id": "p1", "name": "Toalettpapper", "brand": "Lambi", "category": "Hushall"},
                {"id": "p2", "name": "Omega-3", "brand": "", "category": ""},
            ]
        )
        mock_service.get_store_names_by_product = AsyncMock(return_value={"p1": ["Willys"]})
        mock_get_svc.return_value = mock_service

        result = await list_products()
        lines = {ln.split("**")[1]: ln for ln in result.splitlines() if ln.startswith("- **")}
        assert "Willys" in lines["Toalettpapper"]
        assert "Ej länkad" not in lines["Toalettpapper"]
        assert "Ej länkad" in lines["Omega-3"]

    async def test_check_price_docstring_says_history_only(self):
        """The docstring IS the tool description agents read — it must not imply a live
        fetch happens."""
        doc = check_price.__doc__ or ""
        assert "OBSERVED" in doc
        assert "history" in doc
        assert "does NOT trigger a live fetch" in doc


class TestFailClosed:
    async def test_empty_token_returns_503(self):
        """No configured token -> 503 for every request (fail closed)."""
        calls = []

        async def app(scope, receive, send):
            calls.append("app")

        middleware = BearerTokenMiddleware(app, "")
        responses = []

        async def mock_send(msg):
            responses.append(msg)

        scope = {
            "type": "http",
            "headers": [(b"authorization", b"Bearer anything")],
        }
        await middleware(scope, None, mock_send)

        assert responses[0]["status"] == 503
        assert "app" not in calls

    async def test_get_mcp_app_always_wraps(self):
        """get_mcp_app never returns an unwrapped app, even without a token."""
        with patch.object(server_mod, "MCP_BEARER_TOKEN", ""):
            wrapped, http_app = server_mod.get_mcp_app()

        assert isinstance(wrapped, BearerTokenMiddleware)
        assert wrapped.token == ""


class TestServedEndpoint:
    """The mounted app as an agent meets it: bearer gate, handshake, tool contract."""

    HEADERS = {"Accept": "application/json, text/event-stream"}
    INITIALIZE = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "0"},
        },
    }

    @staticmethod
    def _result(response):
        data = [line[5:] for line in response.text.splitlines() if line.startswith("data:")]
        return json.loads(data[-1])["result"]

    async def test_initialize_and_tool_list_need_the_token(self, monkeypatch):
        monkeypatch.setattr(server_mod, "MCP_BEARER_TOKEN", "test-token")
        wrapped, http_app = server_mod.get_mcp_app()
        app = FastAPI()
        app.mount("/mcp", wrapped)
        auth = {**self.HEADERS, "Authorization": "Bearer test-token"}

        async with http_app.lifespan(http_app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://price.example.org"
            ) as client:
                refused = await client.post("/mcp/", json=self.INITIALIZE, headers=self.HEADERS)
                assert refused.status_code == 401

                started = await client.post("/mcp/", json=self.INITIALIZE, headers=auth)
                assert started.status_code == 200
                assert self._result(started)["serverInfo"]["name"] == "Price Tracker"

                session = {**auth, "mcp-session-id": started.headers["mcp-session-id"]}
                await client.post(
                    "/mcp/",
                    json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                    headers=session,
                )
                listed = await client.post(
                    "/mcp/",
                    json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                    headers=session,
                )

        tools = {tool["name"]: tool for tool in self._result(listed)["tools"]}
        assert {name: sorted(t["inputSchema"]["properties"]) for name, t in tools.items()} == {
            "check_price": ["product_name"],
            "compare_stores": ["product_name"],
            "find_deals": ["store_type"],
            "list_products": [],
        }
        assert tools["check_price"]["inputSchema"]["required"] == ["product_name"]
        assert "required" not in tools["find_deals"]["inputSchema"]
        # The whole docstring is served, "Returns:" included.
        assert all("Returns:" in tool["description"] for tool in tools.values())
