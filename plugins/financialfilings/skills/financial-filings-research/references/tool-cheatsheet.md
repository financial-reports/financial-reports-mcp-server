# FinancialFilings MCP: Tool Cheatsheet

74 tools across 12 domains. This file is loaded on demand; the main `SKILL.md` covers the workflows. Use this when you need exact parameter names, return shapes, or pitfalls for a specific tool.

Note on surface size: only a curated subset is exposed by default (`companies_*`, `filings_*`, `isins_*`, the two insider and holdings tools, plus the guide tools and in-filing search). The rest: ISIC, reference data, watchlists, webhooks, require `MCP_FULL_SURFACE=1` on the server. If a tool below isn't in your `tools/list`, that's why.

## Companies (6)

### `companies_list`
List public companies. **First tool to call** when resolving a name/ticker to an ID.

Key params: `search`, `countries` (comma-separated ISO-3166 alpha-2), `sector` / `industry_group` / `industry` / `sub_industry` (ISIC Section / Division / Group / Class codes), `isin`, `lei`, `ticker`, `cik`, `listing_status`, `has_going_concern_doubt` (boolean; screens companies by the going-concern status of their latest evaluated annual or interim report), `page`, `page_size`, `ordering`.

Not parameters: country (singular) and isic_class. Use `countries`, and pass the 4-digit class code to `sub_industry`.

Returns (CompanyMinimal): `id`, `name`, `tagline`, `isins`, `lei`, `sub_industry_code`, `country_code`. The full field set (`sector`, `industry`, `sub_industry`, `ticker`, ...) comes from `companies_retrieve`.

Pitfall: `search` is fuzzy. "Apple" matches Apple Inc., Apple Hospitality REIT, etc. Inspect results, don't auto-pick.

### `companies_retrieve`
Full detail for one company. Call after `companies_list` when the user asks for metadata that's not in the list view.

Key params: `id`.

Returns (Company): the CompanyMinimal fields plus `description`, `homepage_link`, `ir_link`, `address`/`city`/`zip_code`, `country_code`, `ticker`, `sector`/`industry_group`/`industry`/`sub_industry`, `isins`/`primary_isin`, `lei`, `listing_status`/`delisting_date`, `legal_status`/`legal_form`/`jurisdiction`, `is_merged`/`merged_into`, `latest_going_concern` (nullable object with `doubt`, `status`, `source`, `evidence_quote`, `filing_id`, `filing_type`, `release_datetime`, `checked_at`). There is no `website`, `headquarters`, or parent/subsidiary field.

### `companies_segments_retrieve`

Use the company `id` with `axis="business"` or `axis="geographic"`. For annual revenue use `metric="revenue", period="FY"`. For assets omit `period`. Cite the currency, period and `source_filing` of each value. Segment sales can include intersegment transactions. An empty list means no matching coverage.

Use `as_of="2025-12-31"` for filings released through that UTC date. The default selects the latest filing per period and metric. Add `include="vintages"` for each disclosure and its `revision_status`. Cite `page_number` when available. Repeat the filters with `offset=next_offset` until null. Each call costs 40 credits.

### `companies_financials_retrieve`
Normalized financial line items. **outputSchema-advertised**: Claude can render structured cards.

Key params: `id` (company, path), `fiscal_period` (`FY`/`H1`/`Q1`...), `fiscal_year`, `fiscal_year_from`, `fiscal_year_to`, `statement_type` (`BS`/`IS`/`CFS`), `line_items` (comma-separated KPI codes), `as_of`, `include`.

Not parameters: period_type, from_date, to_date. Annual is `fiscal_period='FY'`; year ranges use `fiscal_year_from` / `fiscal_year_to`.

Returns: `{company_id, currency, sources_masked, filters, period_count, periods[]}`; each period carries `statements[]`, each statement carries `source_filing` (`{id, filing_type, release_datetime, document_url, viewer_url}`, returned even when `sources_masked: true`, which only omits `sources[]` and `vintages[]`) and `line_items[]` of `{code, name, statement_type, depth, parent_code, value, raw_value, scale, currency, source_page}`.

Pitfall: line items are normalized across markets but currency is per-filing. Don't aggregate currencies without conversion.

### `companies_next_annual_report_retrieve`
Predicted publication date of the next annual report. Useful for monitoring setup ("when's Apple's next 10-K?").

Key params: `id`.

Returns (NextAnnualReport): `start_date`, `end_date`, `confidence`, `is_overdue`. There is no predicted_date or basis field.

### `companies_resolve_create`
Resolve many identifiers to company IDs in **one** call. Prefer this over a loop of `companies_list` calls whenever the user hands you a list, a portfolio, a screen, a spreadsheet column.

Key params: `rows` (required), the batch of identifiers to resolve.

Returns: `{summary, results}`.

Pitfall: it is a POST only because a large batch does not fit in a query string, it creates nothing. Treat it as a read.

### `companies_merges_retrieve`
Company merge records: which shell entity was folded into which canonical company. Use it when an ID or name you were given returns nothing, or two names look like the same issuer.

Key params: none.

Returns: `id`, `shell_id`, `canonical_id`, `shell_name`, `canonical_name`, `pattern`, `confidence`, `merged_at`, `reversed_at`.

Pitfall: `reversed_at` being set means the merge was undone. Do not follow `canonical_id` in that case.

## Filings (8)

### `filings_list`
List filings across companies. **outputSchema-advertised**.

Key params: `company`, `type` (one filing-type code) / `types` (comma-separated), `category` / `categories` (numeric FilingCategory ids), `countries` (comma-separated ISO2), `going_concern_doubt` (boolean; filters evaluated annual/interim reports with real warnings, excluding standard boilerplate), `going_concern_status` (`none`, `material_uncertainty`, `substantial_doubt`, `non_going_concern_basis`; comma-separated; unknown returns HTTP 400), `release_datetime_from`, `release_datetime_to`, `page_size`, `ordering`. `ordering` accepts ONLY `release_datetime`, `added_to_platform`, `id`, `filing_type_confidence` (prefix `-` to reverse); any other value is silently ignored and you get default order back. `-filing_type_confidence` puts unscored filings (NULL, over a quarter of the corpus) FIRST; add `min_confidence=0` to rank only scored filings, most confident first.

Returns (FilingSummary): `{id, title, release_datetime, document_url, proxy_url, viewer_url, company, filing_type, processing_status, file_extension, file_size, going_concern_doubt, going_concern_status}`. `processing_status` is also on `view='full'` rows and on `filings_retrieve`; it can be null, which means unknown. `view='full'` and `filings_retrieve` also add `going_concern_source` and `going_concern_evidence`.

Pitfall: the param is `type`, not `filing_type`, and the code is jurisdiction-specific (e.g. "10-K" for US issuers vs. a local annual type). Use `filing_categories_list` to find a numeric category id, then pass `category`/`categories` for cross-jurisdiction queries, categories normalise across markets.

### `filings_retrieve`
Single filing detail. **outputSchema-advertised**.

Key params: `id`.

Returns (Filing): `id`, `company`, `filing_type`, `language`, `filing_date`, `title`, `added_to_platform`, `updated_date`, `dissemination_datetime`, `release_datetime`, `source`, `document`, `proxy_url`, `viewer_url`, `file_extension`, `file_size`, `markdown_url`, `filing_type_confidence`, `filing_type_reasoning`, `fiscal_year`, `fiscal_period`, `period_ending_date`, `going_concern_doubt`, `going_concern_status`, `going_concern_source`, `going_concern_evidence`. Also carries `processing_status` (can be null, unknown). There is no `summary`, `regulator`, `pdf_url` or `markdown_available`.

### `filings_history_retrieve`
Audit trail, every revision of a filing (originals, amendments, restatements).

Key params: `id`.

Use case: "has this filing been amended?"

### `filings_markdown_retrieve`
Filing content as markdown, in pages.

Key params: `filing_id`, `offset` (default 0), `limit` (default 50,000 characters; capped at 150,000 per call).

Pitfall: a long filing (300-page 10-K, ESEF annual report) does not fit in one call. When the response contains the truncation marker, call again with the `offset` it gives you. Stop as soon as you have the section you need (or use `filings_markdown_search` to jump to it) rather than paging the whole document. For the raw file, use `document` from `filings_retrieve` (there is no pdf_url field).

### `filings_search`
Full-text search across the text of EVERY filing, the corpus-wide "which filings / which companies mention X" tool. Nothing else here answers that question.

Key params: `queries` (1-5 phrases, OR-ed, each at most 200 chars; a single `query` string is also accepted), `company` / `companies` (up to 50 internal ids), `include_predecessors`, `countries`, `languages`, `types` (comma-separated filing-type CODES), `release_datetime_from` / `_to`, `added_to_platform_from` / `_to`, `ordering`, `max_results` (1-10,000, default 1,000), `group_by`, `page`, `page_size`.

Returns: matching filings with snippets showing where the text matched (only the first 10 results of a page carry snippets). `group_by="company"` returns one row per company instead: country, ISIN, matching-filing count, first and last release date, best filing, counted over the first `max_results` matches only, with no ordering and no snippets.

Pitfall: `types` takes FinancialFilings codes, NOT the form names used by other filing systems: `S-1`, `13F-HR` and `424B5` are not codes and are rejected. Call `get_fr_filing_type_taxonomy` to translate. Filings are in many languages, so pass the term AND its translations as separate entries; an English query and its native-language phrasing find different filings. Fiscal year and period filters are NOT available here. Use a release-date range. An empty result means no match among filings WITH extracted text, within the first 20 MB of each, unless the result says the search stopped early, in which case matches may exist.

Cost: one Markdown request per page that returns at least one result (6 credits, 12 if any filing on the page is a premium type). A search with no results bills nothing; every page bills separately.

### `filings_markdown_search`
Search ONE filing's markdown and get back only the matching passages.

Key params: `filing_id`, `query` (a SUBSTRING, at most 200 characters), `max_hits`.

Returns: hits with ~440 characters of context each and a character `offset`. Within reach, that offset reads further around the hit via `filings_markdown_retrieve`.

Pitfall: the offset is NOT always reachable. The server searches the whole document; `filings_markdown_retrieve` still stops at 10,000,000 bytes, so a hit past that names a passage this tool found and that one cannot fetch (1,586 filings in prod exceed the cap). The result SAYS which case you are in. Read its NOTE rather than guessing, and when it says a hit is out of reach, use the ~440 characters of context here, which is the whole passage available. Tracked as #175; it disappears once retrieve windows on the API's own offset/limit.

Pitfall: use this INSTEAD of paging a long filing, but only once you HAVE the filing, to find which filings say something, use `filings_search`. `query` is a substring, not a phrase matcher: search a distinctive phrase, not a whole passage.

### `filings_markdown_search_batch`
One query across SEVERAL filings you already hold, in a single call.

Key params: `filing_ids` (max 50 per call), `query`, `max_hits_per_filing` (1-10).

Returns: per-filing hits with character offsets, and outcomes reported SEPARATELY, matched, no match, searched only in part, not searched.

Pitfall: it searches ONLY the filings you name, so a "no match" says nothing about filings outside your list, that question is `filings_search`'s. A filing can be BOTH matched and only partly searched: hits found before the byte cap are real, the tail past it is unknown. Do not read a partial search as an absence.

### `filings_markdown_outline`
The section headings of ONE filing, each with its character offset and length.

Key params: `filing_id`, `max_level` (1-6, top levels only), `limit` (headings listed, default 500).

Returns: one line per heading, `offset +length Llevel [pPage] title`. Pass the offset (and the length as `limit`) to `filings_markdown_retrieve` to read that section from its heading.

Pitfall: it lists what the conversion marked as headings. A short filing, a transcript or a scan converted as plain text can have few or none; then use `filings_markdown_search` with the section's heading. On a long filing not every heading fits: the result says so, and the deepest levels keep only their longest sections. Ask again with `max_level` or a larger `limit`.

## Saved searches (4)

Check a search repeatedly for new filings without re-running it. Pulls are ordered by when FinancialFilings received a filing, so a filing published long ago but added since is still returned, once.

### `filings_search_save`
Save a `filings_search` query. Returns its `saved_search_id`.

Key params: `queries` (1-5 phrases, OR-ed), `companies`, `countries`, `types`, `languages`, `release_datetime_from` / `release_datetime_to`, `name`, `max_hits_per_pull` (1-200, default 20). No ordering, grouping or paging.

Pitfall: the first pull starts at about the moment of saving (reaching back up to 48 hours, for filings whose text arrived late), not from the past. Run `filings_search` once for what already exists, then save.

### `filings_search_new`
The filings added since the previous pull, oldest first, each one once. Billed as one `filings_search` page when it returns filings; free when empty.

Key params: `saved_search_id`, `repeat_last_pull` (true only to recover a lost response: returns the last non-empty pull again, free).

Pitfall: a pulled filing is never returned again, so keep what you need from the result. `more=true` means call again now; a `capped` search has more matches than one pull can scan, so narrow it.

### `filings_search_saved_list`
Your saved searches: id, name, queries and filters, filings per pull, status, last run. Free.

### `filings_search_saved_delete`
Delete a saved search. Free. Saving it again starts from that moment, so filings added in between are never pulled.

## Guide tools (3)

These take NO parameters. They exist because a tool-only MCP client cannot read MCP resources, so the same guidance is served both ways. Read the relevant one BEFORE filtering or screening, the codes are not guessable.

### `get_fr_filing_type_taxonomy`
The full 30-code filing-type taxonomy (codes, names, categories), plus the form-name translation table and the `DEF 14A` name collision.

Key params: none.

Pitfall: these are cross-jurisdiction codes, NOT form names. `S-1`, `13F-HR` and `424B5` are not codes; `10-K` is one (it also covers 20-F); and the code spelled `DEF 14A` does NOT hold DEF 14A proxy statements, those are `PSI`. Read this before passing `type`/`types` to `filings_list` or `types` to `filings_search`.

### `get_fr_industry_classification_isic`
The ISIC hierarchy (section / division / group / class) and the peer-screening recipe.

Key params: none.

Pitfall: there is no `isic_class` field, the 4-digit class is `sub_industry` / `sub_industry_code`.

### `get_fr_markdown_fetch_strategy`
When and how to fall back to `filings_markdown_retrieve`, including pagination and the `processing_status` caveat (a hint, not a gate).

Key params: none.

## ISIC Classifications (8)

ISIC = International Standard Industrial Classification (UN). Hierarchy: section (letter) → division (2-digit) → group (3-digit) → class (4-digit).

> **On the default surface, none of the ISIC hierarchy endpoints below are tools**:
> they are in the generator's prune list, so calling them returns "unknown tool".
> A server run with `MCP_FULL_SURFACE=1` does expose them; check your `tools/list`.
> Without them, resolve a company you know sits in the target industry and read
> its `sub_industry_code`.

| API endpoint (NOT an MCP tool here) | Level | `companies_list` param |
|---|---|---|
| `isic_sections_list` / `isic_sections_retrieve` | Top level (A–U) | `sector` |
| `isic_divisions_list` / `isic_divisions_retrieve` | 2-digit (e.g., 35 = Electricity, gas) | `industry_group` |
| `isic_groups_list` / `isic_groups_retrieve` | 3-digit | `industry` |
| `isic_classes_list` / `isic_classes_retrieve` | 4-digit (most specific) | `sub_industry` |

## ISINs (2)

### `isins_list`
**outputSchema-advertised.** All ISINs for a company (handles dual-listings).

Key params: `company`, `code`, `codes`, `is_primary`, `search`, `page`, `page_size`.

Not a parameter: country.

### `isins_retrieve`
ISIN → company lookup.

Key params: `code` (12-char ISIN, path).

Not a parameter: isin, the path parameter is `code`.

Returns (ISIN): `code`, `is_primary`, `company`, `figi`, `composite_figi`, `share_class_figi`, `security_type`, `security_type2`, `market_sector`, `exch_code`, `figi_last_updated`.

Pitfall: not every ISIN is in our index. If `isins_retrieve` 404s, fall back to `companies_list?search=`.

## Insiders & Holdings (2)

Structured rows read from insider and major-holder notices. Both are paid at the API's Level 3 plan. Each row names `filing_id` and `release_datetime`, so `filings_retrieve` gives the notice it came from.

### `insider_transactions_list`
One row per line of an insider notice: US Forms 3, 4 and 5 (transactions and holdings, derivative or not) and the proposed sale on each Form 144.

Key params: `company`, `company_isin`, `lei`, `countries`, `nature` (`buy`, `sell`, `award`, `exercise`, `conversion`, `gift`, `other`), `transaction_channel` (`open_market`, `offering`, `private_placement`, `off_market` on US Form 4/5 code P purchases), `row_kind` (`transaction`, `holding`, `planned_sale`), `regime`, `insider_ref`, `transaction_date_from` / `transaction_date_to`, `release_datetime_from` / `release_datetime_to`, `filing`, `ordering` (`release_datetime`, `transaction_date`, `value`, `quantity`, `id`; prefix `-` for descending, default `-release_datetime`, nulls last; unsupported fields return HTTP 400), `page`, `page_size`.

Example: open-market insider buys for a company ordered largest first are `company=<id>&nature=buy&transaction_channel=open_market&ordering=-value`; one company's insider sales this year are `company=<id>&nature=sell&transaction_date_from=2026-01-01`.

Pitfall: an amendment's rows (`is_amendment`) sit next to the original's, not in place of them. Drop one of the two before adding up.

### `major_holdings_list`
One row per reporting person of a US Schedule 13D or 13G (and amendments): voting and dispositive power, aggregate amount owned, percent of class.

Key params: `company`, `company_isin`, `lei`, `countries`, `regime`, `holder_ref`, `event_date_from` / `event_date_to`, `release_datetime_from` / `release_datetime_to`, `filing`, `ordering` (`release_datetime`, `event_date`, `percent_of_class`, `aggregate_owned`, `id`; prefix `-` for descending, default `-release_datetime`, nulls last; unsupported fields return HTTP 400), `page`, `page_size`.

Pitfall: the persons on one notice often count the same shares (a fund and its manager, the members of a group), so never sum one notice's rows. Amendments sit next to the original, as above.

## Security Listings (2)

Where a company's shares actually trade. Use these when the user asks about a **ticker on a specific exchange**: ISINs identify the security, listings identify the venue.

### `security_listings_list`
Exchange + ticker per company, with FIGI identifiers.

Key params: `company`, `ticker`, `mic` (ISO-10383 market code), `exch_code`, `figi`, `page`, `page_size`, `ordering`.

Returns: `id`, `company`, `mic`, `ticker`, `exch_code`, `exchange_name`, `security_type`, `market_sector`, `figi`, `composite_figi`, `share_class_figi`.

Pitfall: one company has many listings, and the same `ticker` string is reused across exchanges (`BMW` on XETR is not `BMW` elsewhere). Always pair a ticker with `mic` or `exch_code` before treating it as unique.

### `security_listings_retrieve`
One listing by id.

Key params: `id`.

Returns: the same `SecurityListing` item as `security_listings_list`: `id`, `company`, `mic`, `ticker`, `exch_code`, `exchange_name`, `security_type`, `market_sector`, `figi`, `composite_figi`, `share_class_figi`. So if you already have the row from a list call, you do not need this.

## Reference Data (8)

Lookups for filtering and labeling. All have `_list` and `_retrieve` variants.

| Tool | Returns |
|---|---|
| `countries_list` / `countries_retrieve` | ISO-3166 country metadata |
| `filing_categories_list` / `filing_categories_retrieve` | Cross-jurisdiction categories (annual_report, insider_transaction, etc.) |
| `filing_types_list` / `filing_types_retrieve` | The live list of filing-type codes, the same codes `get_fr_filing_type_taxonomy` describes |
| `languages_list` / `languages_retrieve` | ISO-639 language codes for filings |
| `sources_list` / `sources_retrieve` | Filing sources, labelled generically unless your account has them unlocked. Treat the response as authoritative |

Use these for **labeling**, not lookup. Don't call `countries_list` to find country IDs: `companies_list?countries=US` accepts ISO codes directly (note the plural; there is no `country` param).

### `filing_types_list`
The live filing-type list: each row's `code`, `name`, `description` and `category`.

Key params: `search`, `category`.

Use it in place of `get_fr_filing_type_taxonomy` where that guide is absent (the full surface, `MCP_FULL_SURFACE=1`), or to confirm a code added since the guide was written. A code missing from this list matches nothing, silently.

## Line Item Definitions (2)

### `line_item_definitions_list`
All normalized financial line items with formal definitions.

Use when the user asks "what does 'EBITDA' mean in this dataset?" or "what line items can I query?"

### `line_item_definitions_retrieve`
Single line item by name.

## Watchlist (4)

Per-user, requires authenticated session.

| Tool | Hint |
|---|---|
| `watchlist_retrieve` | `readOnlyHint=true`, current contents |
| `watchlist_companies_create` | `destructiveHint=true`, add one company |
| `watchlist_companies_bulk_add_create` | `destructiveHint=true`, add many at once (preferred for >3 companies) |
| `watchlist_companies_bulk_remove_create` | `destructiveHint=true`, remove many |

Pitfall: bulk operations take a list of company IDs, not names. Resolve first.

## Webhooks (8)

For programmatic alerts. Per-user, requires authenticated session.

| Tool | Hint |
|---|---|
| `webhooks_list` / `webhooks_retrieve` | `readOnlyHint=true` |
| `webhooks_deliveries_retrieve` / `webhooks_delivery_detail_retrieve` | `readOnlyHint=true`, inspect past deliveries |
| `webhooks_create` | `destructiveHint=true`, register a new endpoint |
| `webhooks_regenerate_secret_create` | `destructiveHint=true`, rotate signing secret |
| `webhooks_test_create` | open-world probe (non-destructive), "send me a test event" |
| `webhooks_deliveries_replay_create` | open-world probe, re-fire a past delivery |

### Webhook setup pattern

1. `webhooks_create` with `url` (required), the triggers you want (`trigger_on_filing_received` for a filing's arrival, `trigger_on_filing_processed` once its content is ready, `trigger_on_filing_updated`), and the scope: `subscribed_filing_types` (filing-type codes) and/or `track_all_companies`. Optional: `include_markdown`, `include_isins`, `deliver_late_filings`. Capture the returned `secret_key`.
2. Immediately `webhooks_test_create` to verify the user's endpoint accepts and signs requests.
3. Tell the user the secret value once, we don't store it cleartext server-side.

Pitfall: there are no free-form event names: a webhook fires on the three `trigger_on_*` booleans only. Pick received vs processed deliberately: received fires on arrival, processed waits until the filing's content is ready. Don't invent fields; `webhooks_list` shows the shape of existing webhooks.

## Tool annotation summary

- 58 tools have `readOnlyHint=true` (safe to call without confirmation). 24 of the 27 on the
  default surface are; the other three are the saved-search tools that change state
  (`filings_search_save`, `filings_search_new`, `filings_search_saved_delete`).
- 12 tools have `destructiveHint=true` (mutations: watchlist add/remove, webhook create and
  update, secret rotation, agent account onboarding, saved-search delete and preview). One is on
  the default surface: `filings_search_saved_delete`.
- 4 tools are non-destructive probes or additive writes: `webhooks_test_create` and `webhooks_deliveries_replay_create` hit the user's external endpoint but don't mutate FinancialFilings state; `filings_search_save` adds a saved search; `filings_search_new` marks the filings it returns as delivered, so they are not returned again (a lost response is recovered with `repeat_last_pull=true`).
- 6 tools advertise `outputSchema` for structured rendering: `companies_list`, `companies_retrieve`, `companies_financials_retrieve`, `filings_list`, `filings_retrieve`, `isins_list`.

## Authentication

All tools require an authenticated session via Cognito OAuth (handled by the MCP server). Anonymous calls fail with 401. **Tools may soft-gate on rare account-status conditions (banned, deactivated); when that happens the response is a markdown link pointing the user back to their dashboard.
