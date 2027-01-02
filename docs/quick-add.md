# Snabbtillägg — quick-add from one pasted URL

*Added in v0.5.0 (2026-07-20). Feature design + operating notes.*

## What it is

Adding a tracked item used to take two dialogs: create the product (name, brand,
category, unit), then link it to a store (pick store, paste URL, packaging). Quick-add
collapses that to **paste one product URL → confirm a prefilled form**. The server infers
everything it can; the human confirms and edits. Two endpoints, one modal:

```
POST /quick-add/preview   {url}         → suggestion bundle, NO writes
POST /quick-add           {url, ...}    → product (new or existing) + link + first check
```

UI entry point: **⚡ Snabbtillägg** on the product toolbar (`admin.html`, prefix `qa-`).

## How the preview infers each field

| Field | Mechanism | LLM involved? (none since v0.66.0) |
|---|---|---|
| Store | Hostname match against the seeded `Store.base_url` values | Never |
| Butik label (v0.6.0) | The URL's `/stores/<id>/` segment — ICA prices per physical butik. Known ids (`quickadd.KNOWN_STORE_LABELS`) map to names ("ICA Maxi Sandviken"); unknown ids fall back to "ICA \<id\>"; no segment → no label (nationally priced chains) | Never |
| Sister-butik links (v0.7.0) | Butiker in the same `quickadd.SIBLING_STORE_GROUPS` group: the sibling URL is the pasted URL with `/stores/<id>/` swapped (product slug + id are chain-wide on handlaprivatkund.ica.se — verified live 2026-07-21: same potatissallad, 13.20 kr at Maxi vs 12.25 kr at Björksätra). Offered as a pre-checked opt-out in the confirm step | Never |
| Check schedule (v0.13.0) | None — the link INHERITS the store's schedule (`stores.check_weekdays` / `check_frequency_hours`, resolved by `domain/schedule.py`): mån + fre förmiddag för ALLA butiker sedan v0.59.0 (alembic 0013; Europe/Stockholm sedan v0.33.0) — samma dagar som köplistemailet går ut, vilket är hela poängen med att de är lika. The confirm shows a read-only info line; the per-link override lives in the link-edit dialog. (v0.9.0's `OFFER_WEEKDAYS` prefill was this idea materialized per link — superseded) | Never |
| Identity + package, stores with a structured API (v0.25.1 — Willys) | `WillysApiExtractor.extract_metadata` reads the REST API; the page is never fetched (Willys is an SPA whose HTML carries no JSON-LD and no price) | Never |
| Identity + package, stores with richer page state (v0.31.0 — Rusta; v0.37.0 — Lyko) | `RustaExtractor` / `LykoExtractor.extract_metadata_from_html` read `window.CURRENT_PAGE` from the fetched page. Rusta's `subTitle` carries the package text its bare JSON-LD names drop; Lyko's `entryName` is the good with brand AND size already removed ("Hand Wash Refill Milk & Honey"), and `size`/`unit` give the package as structured numbers instead of a title regex | Never |
| Name, brand | schema.org JSON-LD `Product` node in the page (`JsonLdExtractor.extract_product_metadata`) | No — exact and free on ICA, the pharmacies (Apotea/Med24/DOZ/Kronans/Apohem) and Clas Ohlson |
| Price (display only) | Same JSON-LD offer | No |
| Package (amount/unit/label) | Regex over the product title: `500 ml`, `24-pack`, `8 rullar` … (`quickadd.parse_package_from_name`) | No |
| Comparison unit (`st`/`liter`/`kg`) | Derived from the package unit via `PKG_UNITS` (`quickadd.derive_unit`) | No |
| Everything above, when no structured tier answered | Nothing — the fields stay empty and the operator types them. The LLM step that guessed here was removed in v0.66.0 | Never |
| Existing-product suggestions | Token overlap (3+ chars, åäö included) between the extracted name and existing product names+brands (`quickadd.suggest_existing_products`) | Never |

All decision logic lives in **`src/domain/quickadd.py`** as pure functions — no HTTP, no
DB, no LLM — so every rule is unit-testable in isolation (`tests/test_quickadd.py`).

## Design decisions (and why)

1. **Preview-then-confirm, not one-shot.** Two reasons:
   - The JSON-LD extractor's carousel guard (name-overlap sanity check) *cannot run* when
     there is no tracked name yet — the human eyeballing the preview is that guard.
   - The "new product vs. new link" decision (below) needs a human choice.
   Nothing is persisted by a preview; every inferred value lands in an editable field.

2. **Quick-add must not undo the 04.1 model.** A URL is a *link* (one package listing at
   one store). "Lambi 24-pack at Willys" pasted after "Lambi 8-pack at ICA" is a second
   link on ONE product. The preview therefore suggests matching existing products, and the
   confirm accepts `product_id` ("ny länk på befintlig produkt") as an alternative to the
   identity fields. A quick-add that always created a new product would quietly rebuild
   the one-product-per-pack-size world Phase 04.1 abolished.

3. **Store matching is exact hostname equality (www-insensitive), never suffix.**
   `www.ica.se` (recipes) must not match `handlaprivatkund.ica.se` (the shop the
   extractors understand). Unknown host → 422 listing the known stores.

4. **No second write path.** The confirm composes the *same* service methods as the manual
   flow (`create_product`, `link_product_store`) and the *same* check flow
   (`perform_price_check`). The first check also drives the 04.1 D-07 package autofill, so a
   link confirmed without a quantity usually comes back from the confirm call with one —
   harvested from the page, conflict-flagged, never overwriting typed intent.

5. **Creation is the task; the first check is best-effort.** A fetch or extraction failure
   after a successful create returns **201** with `check.success=false` — the link exists
   and the scheduler retries later, exactly like a manually created link. A duplicate URL
   is caught *before* the product is created (plus an `IntegrityError` backstop that
   deletes the just-created product), so a failed quick-add leaves no orphans.

6. **Preview price is display only.** The recorded first price always comes from
   `perform_price_check` after confirm — quick-add cannot introduce a second price
   authority.

7. **A sibling link is a candidate, not a fact (v0.7.0).** The `/stores/<id>/` swap almost
   always resolves to the same product at the sister butik, but assortments differ — so
   each accepted sibling runs its own first check, and a link whose page cannot be fetched
   is **removed again** (`removed_not_found`) rather than left to fail on every scheduler
   tick. `no_price` keeps the link: the page exists, extraction retries like any link.
   The primary link is the task; sibling outcomes (`created` / `already_tracked` /
   `removed_not_found` / `error`) are reported per entry and never fail the request.

## Failure modes

| Situation | Behavior |
|---|---|
| URL not http(s) | 400 |
| Hostname matches no store | 422, message names the stores |
| Confirm with an address that is not the chosen store's | 400, and a product made for the link is removed again |
| URL already tracked | Preview short-circuits **before** fetching (no page load); confirm returns 409 |
| Page fetch fails | Preview 502; confirm 201 with `check.success=false` |
| No structured tier names the product | Preview returns `name: null` — UI says "fyll i namnet själv"; the flow still works, you just type the name |
| The store says the product is gone (Willys API 404, JYSK article missing from its variants) | Preview 404 "Produkten finns inte hos butiken (…)" — it used to preview a sibling's identity via the LLM (v0.66.0) |
| A package quantity out of range | It's a prefilled *editable* field; and `normalize_amount` rejects out-of-range values, unit conflicts, and non-numbers |

## Extension points

- **New store:** seed its `base_url` (migration) and add its host to `STORE_HOSTS` in
  `src/domain/store_url.py`, or the fetcher refuses every request to it. Store matching
  needs nothing else.
  JSON-LD support is free if the store embeds schema.org; otherwise the store needs its
  own extractor (store API or page state) — there is no model fallback (v0.66.0).
- **New ICA butik (v0.8.0 — env config, no code change):** set `QUICKADD_STORE_LABELS`
  (JSON object, butik id → display name) and `QUICKADD_SIBLING_GROUPS` (JSON array of
  id groups) on the instance — the butik id is in the product URL after `/stores/`.
  Unknown ids already work (they suggest "ICA \<id\>"); unset vars use the in-repo
  defaults; malformed JSON logs a warning and uses the defaults. The saved label lives on
  the LINK (`ProductStore.store_label`), editable in the Förpackning dialog; see
  `domain.models.link_store_name` for the display rule.
- **A chain changes its offer day (or a new chain has one):** update the Store row's
  `check_weekdays` (JSONB list, 0=Monday — Willys is `[0, 4]`), seeded in migration
  `0005_store_schedule`. Every inheriting link follows automatically; the scheduler
  checks listed days förmiddag (06–12, the slot STRATIFIED across the store's links on
  that weekday since v0.39.0) and retries a FAILED weekday check in the NEXT morning's
  window (`schedule.next_morning_retry`) instead of waiting a week. Never `now + 24h`:
  that kept the clock time the failure happened at, so a link that failed at 12:01
  retried at 12:01 forever — outside the window the schedule exists to hold it in.
  Resolution rule: `domain/schedule.py` — the ONE definition, used by scheduler and
  admin API alike.
- **Better title parsing:** extend the regexes in `quickadd.parse_package_from_name`
  (currently `ml|kg|l|g|st` amounts and `pack|st|rullar|tabletter|kapslar|påsar` counts).
- **MCP:** quick-add is deliberately UI-only for now. If the agent platform should add
  products, expose a thin MCP tool over the same two endpoints — do not reimplement.
