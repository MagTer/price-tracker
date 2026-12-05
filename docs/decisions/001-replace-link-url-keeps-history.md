---
status: accepted
date: 2026-12-05
scope: [price-tracker]
rule: "A link's URL may be replaced only within its own store, by the operator, keeping the price history; a link is never repointed automatically, and pausing is the way to stop checks without losing history."
source: "operator, 2026-12-05, in a planning session after prod logged Willys' re-numbered Roast'n Toast as gone daily"
---
# ADR 001: Replacing a link's URL keeps its history, within one store

## Status

**Accepted** 2026-12-05 by the operator ("bygg 1 och 2 samt en manuell variant av 3 där jag
själv kan byta ut koden och behålla historiken"). It amends the rule that a link's URL is its
identity and is never repointed, which stood in `src/domain/link_health.py`, in
`ProductStoreUpdate` and in the `portal-ui` skill from v0.40.0 until this change; those texts
are corrected in the same commit.

## Context

Measured 2026-12-05 on prod logs (`telemetry-query`, `logs-infra`, 7 days): 113 warnings and
no errors, nearly all from seven links answering HTTP 404 every morning. For the Willys link
to Pågen's Roast'n Toast, the product was still on sale under a new article code:
`GET https://www.willys.se/axfood/rest/p/101920503_ST` answered 200 ("Rosat´n Toast", 800 g,
31,90 kr). Willys had re-numbered the product.

The app offered two remedies: leave the link failing daily, or delete it. Deleting a link
deletes its price history (`ProductStore.price_points` cascades), which is the comparison
material the tracker exists to keep.

## Decision

1. **Pause** (`PUT /product-stores/{id}/active`): a paused link keeps its history, is skipped
   by the scheduler, and is never judged broken by `domain/link_health.py`. Every deal,
   validation and statistics query already filtered on `is_active`.
2. **Replace the URL** (`PUT /product-stores/{id}/url`), by the operator only (the write gate):
   - The new URL must belong to the link's own store (`match_store_by_url`, the quick-add rule)
     and, for a chain that prices per physical butik (ICA's `/stores/<id>/`), to the same
     butik (`butik_id_from_url`). The butik half was missing in the first draft and was found
     by the PR review: a host check alone let Maxi Sandviken's history continue on
     Björksätra's page.
   - `store_url` stays globally unique (409 on a URL another link has).
   - The operator's `package_quantity` is kept. The page's `scraped_package_quantity` is
     cleared, because it was read from the old page.
   - `next_check_at` is set to now. The dialog also runs a check immediately, because failed
     attempts against the old URL keep the link flagged broken until the new URL answers.
   - The change is logged with both URLs. No audit row is written.
3. The log line for a product the store reports as gone names the product and the URL.

## Rejected alternatives

- **Automatic repointing or retirement of a broken link.** A broken flag means the page did not
  answer. It does not say which page replaced it, and repointing to a wrong page would put
  another product's prices into this history without anything showing it.
- **Repointing to another store or butik.** That would let Willys history continue on an ICA
  page, or one ICA butik's history continue on another butik's page.
- **Suggesting a successor automatically** (store search by name or EAN). Not built. Whether a
  re-numbered product keeps its EAN was not measured, and Willys renamed this one, so name
  matching is unreliable.
