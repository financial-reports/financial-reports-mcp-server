---
name: financial-filings-research
description: Use for questions about a public company's official filings, as published, or its financials: revenue, EBITDA, net income, debt, cash flow, 10-K/20-F/annual reports, insider transactions, peer or industry screening, or resolving a company by name, ticker, ISIN or LEI via the FinancialFilings MCP connector. Carries the workflows plus the data-quality checks that the tool schemas do not express: statement provenance, as-reported versus computed figures, and the currency and magnitude checks that catch a wrong source document.
---

# Financial Filings Research

Workflows for the FinancialFilings MCP connector: company lookup, filings
retrieval, financial comparison, industry screening.

The connector is the data layer. This skill is the workflow layer.

## When to use

A named public company, a filing (10-K, 20-F, annual/quarterly report, insider
transaction, ESG), a financial line item, or industry/peer screening.

Not for market data. Prices, quotes and volumes are a different domain.

## Tools

The connector exposes **24 research tools**. Administrative, reference and
webhook-management endpoints are not part of the research surface. If you need
one, say so rather than substituting a tool that answers a different question.
Full parameters in `references/tool-cheatsheet.md`.

| Goal | Sequence |
|---|---|
| Find a company | `companies_list` (search) → `companies_retrieve` for detail |
| Resolve many identifiers | `companies_resolve_create` (batch; beats a loop) |
| ISIN → company | `isins_retrieve`; `isins_list` for dual listings |
| Get filings | `filings_list` → `filings_retrieve` → `filings_markdown_retrieve` |
| Which filings mention X | `filings_search` (full-text across the corpus) |
| Search inside a filing | `filings_markdown_search`; `filings_markdown_search_batch` for one query across several filings |
| Read one section of a long filing | `filings_markdown_outline` (headings with offsets) → `filings_markdown_retrieve` at that offset |
| Watch a search for new filings | `filings_search_save` once → `filings_search_new` on each check (only filings added since the last pull); `filings_search_saved_list` to find one, `filings_search_saved_delete` to stop |
| Financials | `companies_financials_retrieve` |
| Segment and geographic breakdowns | `companies_segments_retrieve` |
| Next report due | `companies_next_annual_report_retrieve` |
| Insider dealings / major holders | `insider_transactions_list` (Forms 3/4/5 lines, Form 144 planned sales); `major_holdings_list` (13D/G holders) |
| Filing types / ISIC / fetch strategy | `get_fr_filing_type_taxonomy`, `get_fr_industry_classification_isic`, `get_fr_markdown_fetch_strategy` (default surface only; on `MCP_FULL_SURFACE=1` use `filing_types_list` and the `isic_*` tools) |
| Industry screening | resolve a known peer → read its `sub_industry_code` → `companies_list?sub_industry=…` |

ISIC note: there is no `isic_class` parameter. Filter with
`companies_list?sub_industry=<4-digit class code>`.

## Workflows

### 1. Resolve a company

ISIN → `isins_retrieve`. Name or ticker → `companies_list?search=`. If several
match, ask the user rather than picking, because companies dual-list under different
ISINs. Then `companies_retrieve` for full metadata.

Don't paginate past page 2 hunting for a match; refine the search instead.

### 2. Retrieve and summarise a filing

`companies_list?search=` → `filings_list?company=<id>&type=10-K&ordering=-release_datetime&page_size=5`
→ `filings_markdown_retrieve`.

Summarise against the actual question; don't dump the document. Always cite
`release_datetime` and `period_ending_date` so the vintage is explicit.

### 3. Compare financials across companies

Resolve each company, then call `companies_financials_retrieve` for each with the
same `fiscal_period` and `line_items`.

Render a table with company, currency and `period_end_date` as columns. **Period
end is not optional**. "FY2025" covers different twelve-month windows at
different companies, and a table that hides that is wrong. Mark missing data
"n/a", never zero. Never collapse currencies without conversion the user can audit.

### 4. Industry screening

1. Get the 4-digit ISIC class: resolve a known peer, read its `sub_industry_code`.
2. `companies_list?sub_industry=<code>&countries=<ISO2>&listing_status=LISTED`

**`listing_status=LISTED` is required, not optional.** Without it the result is
dominated by long-dead registrations. US ISIC 2619 returns 392 companies
unfiltered and 81 with the filter, and the unfiltered list sorts alphabetically
into companies delisted in the 1990s.

3. `companies_financials_retrieve` per result to filter by metric.
4. When pulling filing content, skip rows whose `processing_status` is
   present and not `COMPLETED`. A null value means unknown, so don't gate on
   it.

ISIC is not GICS or NAICS. If the user asks in GICS terms, say the mapping is
approximate.

### 5. Monitoring and alerts

There are no push alerts here: watchlist and webhook tools are not part of the
research surface, so "email me when X files" cannot be set up. Say so. What works
is a check run on a schedule:

- **A topic or a set of filters** → `filings_search_save` once with `filings_search`'s
  query and filters (no `ordering`, `group_by` or paging: the save refuses them), then `filings_search_new(saved_search_id=…)` on each check.
  It returns only filings added since the last pull, each once. Lost a response?
  Call again with `repeat_last_pull=True` for the same batch, free.
- **One company** → `filings_list?company=<id>&ordering=-added_to_platform`,
  reading back to a little before the newest `added_to_platform` seen last time and
  skipping ids you already have.

Never key a check on `release_datetime`: a filing published last month can arrive
today, and a moving `release_datetime_from` skips it for good.

## Data-quality checks

Financial statement data is assembled from filed documents, and a few properties
of that process are not visible in the tool schemas. Check these before reporting
a figure.

### Statement provenance (`source_filing` vs `sources_masked`)

Every statement in `companies_financials_retrieve` carries `source_filing`
(`id`, `filing_type`, `release_datetime`, `document_url`, `viewer_url`), even
when `sources_masked: true`. `sources_masked: true` only omits the full
candidate `sources[]` array and `vintages[]` (when `include=vintages`), not
`source_filing` or `first_reported`. Cite `source_filing` directly; either URL
may be null in the rare case no document is held. Only report missing
provenance if `source_filing` itself is actually `null` (or missing from a
truncated response; pass `line_items` or `fiscal_year_from` to keep large
responses untruncated), and never synthesise a citation.

### "As-reported" requires both `raw_value` and `scale`

If either is null there is no as-reported pair, so the figure cannot be
attributed to a printed line in the document. Note that an arithmetic tie
between totals does not establish provenance either: a derived figure is
computed so the totals balance, so it will always tie.

### Confirm the reporting entity and the period

Two quick checks against the data you already have:

- **Currency.** If one period's statement currency differs from the company's
  other periods, it is likely a different reporting entity (a subsidiary rather
  than the listed parent). Do not compute growth across such a break.
- **Magnitude.** If one year is far out of line with **both** neighbouring
  years, confirm it before using it, because that pattern usually means a different
  document, not a real collapse.

These are validation signals rather than proof. When one trips, confirm the
entity and period against the filing, report the figure you read there, and tell
the user what you found. Genuine volatility exists; an order-of-magnitude gap or
a currency change is what warrants a second look.

### `processing_status` can be null

Both `filings_list` views and `filings_retrieve` carry `processing_status`,
but a row can still return null. Null means unknown: don't gate filing
selection on it. Proceed, and treat it only as an explanation if a markdown
fetch then comes back empty.

### An unknown filing-type code is a 400

`filings_list` rejects an unrecognised `type`/`types` code with a 400 that
names it and, where one exists, suggests a replacement (for example
`10-Q -> types=IR` or `source_filing_type=10-Q`). Read the suggestion and fix
the call; an identical retry fails the same way. The source's own form name
belongs on `source_filing_type`, not `type`.

## Output

- Tables for comparisons; units in headers, not cells.
- Cite the source filing per claim: for financials from
  `companies_financials_retrieve`, cite `source_filing` (`id`, `filing_type`,
  `release_datetime`, `viewer_url` / `document_url`), even when
  `sources_masked: true`; for filing-text claims, cite `filing_type`,
  `release_datetime`, and the URL from `filings_retrieve`. Only say the source
  is not exposed if `source_filing` itself is actually `null` or missing; never
  synthesise a citation.
- Always state currency and period alongside a figure.
- Don't paste full filing text. Summarise, and offer specific sections.

## Pitfalls

- **ISIN is not a ticker.** Apple: ticker AAPL, ISIN US0378331005.
- **Dual listings.** Several ISINs per company; `companies_retrieve` gives the canonical entity.
- **Periods.** `fiscal_period` is `FY`, `H1`, `H2`, `Q1`–`Q4`, `9M`, plus
  `fiscal_year` / `_from` / `_to`. There is no period-type parameter; annual is
  `FY`. If asked for Q3, pass `Q3`.
- **Pagination.** List endpoints cap at 100/page. State the `count` and how many you took.
- **Markdown size.** `filings_markdown_retrieve` returns pages (`limit` default
  50k characters, at most 150k per call). On the truncation marker, call again
  with the `offset` it gives; stop once you have the section you need.
  `filings_retrieve` returns the original document URL.
- **`search=` never matches filing TEXT.** `filings_list?search=` matches
  filing titles and company names. `companies_list?search=` matches company
  name, former names, ticker, and LEI/ISIN from the start, so `AAPL` or an
  ISIN prefix is a valid lookup there. Neither searches inside a filing: for
  "which filings mention X", use `filings_search`. Whitespace-separated terms
  are AND-ed, NOT matched as a phrase, so `annual report` also matches
  "Annual Interim Report"; boolean operators are not parsed, so `A AND B`
  requires a literal `AND` too and finds nothing.
- **Account status.** If a tool returns a gate response pointing at the
  FinancialFilings site, the account needs attention. Surface the link and stop.
  Don't retry-loop.

## Out of scope

Market data, investment advice, and estimates or forecasts. The connector returns
reported figures only. Say so rather than fabricating.
