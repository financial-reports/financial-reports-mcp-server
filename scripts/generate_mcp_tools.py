"""
generate_mcp_tools.py
=====================

Code generator for the FinancialFilings remote MCP server.

What it does:
  1. Pulls the live OpenAPI schema from financialreports.eu
  2. Renders src/financial_reports_mcp.py — a FastAPI host that mounts a
     FastMCP server protected by the FastMCP AWSCognitoProvider OAuth proxy
     (or, when MCP_UPSTREAM_AUTH_BASE is set, an OAuthProxy fronting a custom
     OAuth AS — flag-gated WAF-fix repoint).
  3. Every tool is wrapped in `@subscription_required`, which validates
     the Cognito JWT and sets the per-request auth context. Any
     authenticated FinancialFilings account has full access.

Run:
    python scripts/generate_mcp_tools.py

This script is invoked at Docker build time (see Dockerfile).
"""

import copy
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import jinja2
import yaml

# Single source of truth for fields the runtime scrubber removes from every
# tool response (see `_scrub_response` in FILE_HEADER_TEMPLATE) AND that are
# filtered out of every emitted `output_schema` (see `_strip_hidden_from_schema`).
# Driving both from one constant keeps a hidden field from being advertised in
# `tools/list` while never actually being returned. `markdown_url` is the
# auth-gated /api/.../markdown/ endpoint that 403s for an unauthenticated human.
CLIENT_HIDDEN_FIELDS = ("markdown_url",)

# Canonical host is financialfilings.com; financialreports.eu 301s here. Only the
# live-fetch path uses this — prod builds pass FR_PIN_SCHEMA=1 and read the committed
# snapshot instead, so this affects `make dev` / `make regen` / local regeneration.
# Overridable so staging/dev can retarget without a code change. The fetch below sets
# follow_redirects=True so the next hostname move doesn't break local regen with no
# diff to review, which is how this one broke.
SCHEMA_URL = os.environ.get(
    "SCHEMA_URL", "https://financialfilings.com/api/schema/"
)
OUTPUT_FILE = Path(__file__).parent.parent / "src" / "financial_reports_mcp.py"
OVERRIDES_FILE = Path(__file__).parent / "tool_overrides.yaml"

# --- Default tool-surface prune (the eval-validated 14-tool surface) --------
# The default generated surface drops cold per-item reference singletons, the
# ISIC hierarchy family (folded into the get_fr_industry_classification guide
# tool), and webhooks/watchlist (real features, off the default surface per the
# behavioral eval). Set MCP_FULL_SURFACE=1 to emit the full 74-tool surface
# (NOT a superset: it drops the three get_fr_* guide tools below, which are
# emitted on the curated surface only. tests/test_published_tool_counts.py
# derives both counts from this generator, so neither can go stale here).
#
# THIS IS A DENYLIST, NOT AN ALLOWLIST. Every operation the OpenAPI schema gains
# joins the curated default surface automatically the next time the snapshot is
# refreshed. Keeping a new endpoint OFF requires adding it here in the same PR
# that bumps scripts/openapi.snapshot.json.
# Operations served by a hand-built tool instead, on every surface: generating
# them too would put two tools for one endpoint in front of the model. The
# search endpoint is published in the schema while it is open (web
# cross_search.schema_excluded), so the next snapshot refresh would add it.
# The as-reported pair (web#10586) is staff-only and out of the schema today;
# listed now so the snapshot refresh that first carries it cannot add generic
# twins next to the hand-built filings_facts / filings_statements.
_REPLACED_BY_SYNTHETIC = {
    "filings_search_list",
    "filings_facts_retrieve",
    "filings_statements_retrieve",
    # GET /filings/{id}/markdown/outline/ (web#8004): served by the hand-built
    # filings_markdown_outline, which renders the JSON one line per heading.
    "filings_markdown_outline_retrieve",
    # Saved searches (web#10851), in the schema only while the web flag is on
    # (on since 2026-11-23; the snapshot refreshed that day carries them).
    # These three are served by SAVED_SEARCH_TOOLS_BLOCK whenever the schema
    # carries them (the block's gate needs exactly these routes), so a generic
    # twin would be a second tool for the same endpoint. The list twin would
    # even take the SAME name as the hand-built filings_search_saved_list and
    # replace it. Keys read from the schema with the endpoints
    # (operationId), not typed: this is a denylist, and a misspelt key fails
    # open. The other two GET/POST operations are in _PRUNED_EXCLUDE.
    "filings_search_saved_list",
    "filings_search_saved_create",
    "filings_search_saved_new_create",
    # Company fact series (web#10909), public only behind a web flag and served
    # by the hand-built companies_series / companies_series_retrieve
    # (UNSTD_FACTS_TOOLS_BLOCK, MCP_FACT_SERIES_TOOLS). The detail route's
    # generic twin would take the SAME name as the hand-built
    # companies_series_retrieve and replace it; the list twin would be a second
    # tool for the same endpoint.
    "companies_series_list",
    "companies_series_retrieve",
}

_PRUNED_EXCLUDE = {
    "countries_list", "countries_retrieve",
    "languages_list", "languages_retrieve",
    "line_item_definitions_list", "line_item_definitions_retrieve",
    "sources_list", "sources_retrieve",
    "filing_categories_retrieve", "filing_types_retrieve",
    "filings_history_retrieve",
    "isic_classes_list", "isic_classes_retrieve",
    "isic_divisions_list", "isic_divisions_retrieve",
    "isic_groups_list", "isic_groups_retrieve",
    "isic_sections_list", "isic_sections_retrieve",
    "webhooks_create", "webhooks_deliveries_replay_create",
    "webhooks_deliveries_retrieve", "webhooks_delivery_detail_retrieve",
    "webhooks_list", "webhooks_regenerate_secret_create",
    "webhooks_retrieve", "webhooks_test_create",
    "watchlist_companies_bulk_add_create", "watchlist_companies_bulk_remove_create",
    "watchlist_companies_create", "watchlist_retrieve",
    # Added with the schema 1.1.5 -> 1.3.0 refresh. All three are corporate-
    # actions / market-microstructure reference data an LLM does not need to
    # reach for directly: `companies_merges_retrieve` is a paginated audit feed
    # of merge events, and the security-listings pair enumerates per-exchange
    # listing rows. The same facts now arrive inline on the Company object via
    # its new `is_merged`, `merged_into`, `listings`, `listing_status`,
    # `delisting_date`, `delisting_reason` and `primary_isin` properties, so
    # promoting them to tools would spend context to re-fetch what
    # companies_retrieve already returns. `MCP_FULL_SURFACE=1` still emits them.
    "companies_merges_retrieve",
    "security_listings_list", "security_listings_retrieve",
    # Added with the 2026-10 refresh (#149). The agent_* family is account
    # onboarding and billing (sign-up, key rotation, Stripe checkout links,
    # owner-confirmation email) — mutating actions a research agent should not
    # be offered on the default surface. `filings_markdown_search_retrieve`
    # duplicates the hand-built `filings_markdown_search` tool.
    "agent_signup", "agent_key_rotate", "agent_checkout_link",
    "agent_owner_confirmation", "agent_status",
    "filings_markdown_search_retrieve",
    # Added with the 2026-10-19 refresh. `agent_key_claim` is the same
    # onboarding family as above. `filings_document_retrieve`
    # (financial-reports/web#7106) returns a file or a 302, not JSON, so the
    # generic tool template would fail on every call.
    "agent_key_claim",
    "filings_document_retrieve",
    # Keep the experimental corporate actions on the full surface only.
    # Segments have dedicated guidance on coverage, access and cost.
    "companies_splits_retrieve",
    "companies_dividends_retrieve",
    # Added with the 2026-11-04 refresh, after financial-reports/web#8991 (G6)
    # published the batch search. `filings_markdown_search_create` is
    # POST /filings/markdown/search/, and since #213 the hand-built
    # `filings_markdown_search_batch` IS its wrapper — so this entry is no longer
    # "not wired up yet", it is "already exposed, under a better description".
    # ⚠ THE REASON CHANGED COMPLETELY WHILE THE ENTRY STAYED THE SAME, which is
    # exactly how a correct exclusion comes to be justified by a sentence that
    # has gone false. It previously read "does NOT call it yet: it downloads each
    # filing via GET /filings/{id}/markdown/ and scans it here", and a reader
    # checking that against the code today would find the download gone and could
    # reasonably conclude the exclusion is stale and drop it.
    # It is NOT stale. Shipping the generated copy as well would put two
    # batch-search tools on the default surface, and the generated one has a
    # generic description, no response ceiling, no per-filing outcome rendering
    # and no idea that `queries` carries both spellings of a number. The key was
    # read from the drift report against the live schema, not supplied by hand:
    # this is a denylist, so a misspelt key would fail open and the tool would
    # ship.
    "filings_markdown_search_create",
    # Added with the 2026-11-17 catch-up refresh (59 -> 62 paths). Both keys were
    # read from the live schema's own path list, not typed from memory: this is a
    # DENYLIST, so a misspelt key fails OPEN and the tool ships.
    #
    # `filings_removed_list` is GET /filings/removed/, the polling twin of the
    # `webhooks_*` family this set already prunes. It REQUIRES `since`, so it is
    # not answerable without state the model does not have; its payload is
    # content-free (ids and a removal reason, no filing to read); and it bills 1
    # credit per request to tell a caller what is NOT there. A model that needs
    # to know a filing went away learns it from the filing call returning
    # nothing, which is the path it is already on.
    "filings_removed_list",
    # `companies_financials_trust_tiers_retrieve` is GET
    # /companies/financials/trust-tiers/: the measured accuracy of each
    # `trust_tier` — match rate against the issuer's own XBRL in a
    # pre-registered sample, with n and a 95% interval.
    # ⛔ THE FIRST REASON TO PRUNE IT WAS WRONG AND IS WORTH RECORDING, BECAUSE
    # IT POINTED THE OTHER WAY: "the tiers' MEANING belongs in
    # `companies_financials_retrieve`'s description" — but this endpoint does not
    # publish what a tier means, it publishes how often one is RIGHT, which no
    # other tool answers. On that reasoning it should have been INCLUDED.
    # ⇒ What decides it is a field measured rather than assumed:
    # `trust_tier_accuracy` is already on EVERY line item and is `required`,
    # carrying the figure, the method in summary, the "rate for the class, not a
    # probability for this value" caveat and the null case — inline with the
    # value the model is about to quote. By its own cross-reference this endpoint
    # adds "method and sample sizes" ONLY: reference material for a human
    # auditing methodology, not a call an agent makes to answer a question.
    # Second, independent ground: the 200 response is `type: object` with
    # `additionalProperties: {}`, so the tool would ship an untyped blob whose
    # `output_schema` tells the model nothing.
    "companies_financials_trust_tiers_retrieve",
    # Saved searches (web#10851): the two GET/POST operations no hand-built tool
    # serves. Keys read from the schema with the endpoints, not typed (a misspelt
    # key fails open). `filings_search_saved_retrieve` is one search's row, which
    # filings_search_saved_list already renders with its status.
    # `filings_search_saved_preview_create` runs the search and shows what the
    # next pull would return without recording it: a billed search whose answer
    # the next filings_search_new returns anyway, and next to it a model would
    # have two pull-shaped tools to pick from. Both stay on MCP_FULL_SURFACE=1.
    # (PUT/PATCH/DELETE are never generated.)
    "filings_search_saved_retrieve",
    "filings_search_saved_preview_create",
    # Arrived with the 2026-11-23 refresh that carried the saved-search routes;
    # key read from the live schema's paths, not typed (a misspelt key fails
    # open). `filings_transcript_retrieve` is GET /filings/{id}/transcript/: a
    # restructured call transcript as JSON (sections, speakers, question/answer
    # links), 6 credits a call (12 premium). Its words are the same as the
    # filing's markdown, which filings_markdown_retrieve already returns, and it
    # 404s on every filing that is not a restructured call. Kept off pending a
    # decision by the transcript pipeline's owner on whether agents should get
    # the structured form; it stays on MCP_FULL_SURFACE=1.
    "filings_transcript_retrieve",
}
PRUNE_DEFAULT = os.environ.get("MCP_FULL_SURFACE", "0") != "1"


# ---------------------------------------------------------------------------
# FILE HEADER — everything above the generated tool functions
# ---------------------------------------------------------------------------
# NOTE: this is a raw Python source string written verbatim to the output file.
# Jinja is NOT applied to it. Only the tool templates below use Jinja.

FILE_HEADER_TEMPLATE = '''"""
AUTO-GENERATED by scripts/generate_mcp_tools.py — DO NOT EDIT MANUALLY.

Architecture:
  - FastAPI host serves /health, /favicon.ico, /icon.png, and a browser
    landing page.
  - FastMCP server (mounted at /mcp) is protected by AWSCognitoProvider (or an
    OAuthProxy fronting a custom OAuth AS when MCP_UPSTREAM_AUTH_BASE is set —
    flag-gated, zero-regression when unset), which
    handles the entire OAuth proxy: /authorize, /token, /register,
    /auth/callback, /.well-known/oauth-protected-resource,
    /.well-known/oauth-authorization-server, plus JWKS-based JWT validation.
  - Every tool is decorated with @subscription_required, which validates
    the Cognito JWT (client_id + audience binding) and sets the per-request
    auth context. Any authenticated FinancialFilings account has full
    access — no subscription verification or backend check.
"""
import asyncio
import base64
import hashlib
import ipaddress
import json as _json
import logging
import os
import random
import re
import socket
import time
import uuid
import http.cookiejar
from contextlib import asynccontextmanager, nullcontext
from contextvars import ContextVar
from functools import wraps
from typing import Annotated, Any, AsyncIterator, Awaitable, Callable, Literal, Optional
from urllib.parse import quote, urlsplit

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
import fastmcp.server.auth.handlers.authorize as _fastmcp_authorize_handlers
from fastmcp.server.auth.providers.aws import (
    AWSCognitoProvider,
    AWSCognitoTokenVerifier,
)
from fastmcp.server.auth.oauth_proxy import OAuthProxy, ProxyDCRClient
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import Middleware
import mcp.server.streamable_http as _mcp_streamable_http
from mcp.types import Icon, ToolAnnotations
from pydantic import Field, StrictInt
from starlette.middleware.base import BaseHTTPMiddleware

from src.sentry_setup import init_sentry as _init_sentry
from src.session_id import McpSessionIdMiddleware
from src.token_basic_auth import TokenBasicAuthClientIdMiddleware
from src.usage_analytics import (
    UsageAnalyticsMiddleware,
    build_emitter_from_env,
    current_call_id,
    record_expected_miss,
    record_result_count,
    record_returned_entities,
    record_tool_error,
    _ENTITY_CAP,
    sanitize_error_detail,
)

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
class _StructuredLogFormatter(logging.Formatter):
    """Single-line JSON so Cloud Logging groups a traceback as ONE entry.

    This is the whole trick, and nothing in Google's Cloud Run docs says it
    outright: Cloud Logging splits multi-line stdout into separate one-line
    entries. So a plain `logger.exception()` traceback becomes N unrelated
    textPayload rows, and Error Reporting gets neither grouping nor a stack
    trace. Emitting the entire traceback as the `message` STRING value of a
    one-line JSON object keeps it intact — the embedded newlines are escaped
    inside the JSON string, so there is exactly one line of output.

    `severity` is the field Cloud Logging reads for log level; the default
    `levelname` is ignored. A real traceback in `message` is sufficient for
    Error Reporting to pick the entry up — the @type ReportedErrorEvent marker
    is not required.

    Off GCP this is just structured logging, which is a defensible default for
    self-hosters rather than a regression. Enabled when Cloud Run's K_SERVICE is
    present, or forced with LOG_FORMAT=json.
    """

    # Cloud Logging's severity vocabulary differs from Python's for one level.
    _SEVERITY = {"WARNING": "WARNING", "CRITICAL": "CRITICAL"}

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "severity": self._SEVERITY.get(record.levelname, record.levelname),
            "message": super().format(record),
            "logging.googleapis.com/sourceLocation": {
                "file": record.pathname,
                "line": str(record.lineno),
                "function": record.funcName,
            },
            "logging.googleapis.com/labels": {
                "logger": record.name,
                # Looked up lazily: both are defined further down this module, so
                # a log line emitted during import would NameError on a direct
                # reference. Empty string is the right answer that early anyway.
                "instance": globals().get("INSTANCE_ID", ""),
                "version": globals().get("MCP_VERSION", ""),
            },
        }
        return _json.dumps(payload, default=str)


def _configure_logging() -> None:
    """Plain text locally, single-line JSON on Cloud Run."""
    level = os.environ.get("LOG_LEVEL", "INFO")
    want_json = os.environ.get(
        "LOG_FORMAT", "json" if os.environ.get("K_SERVICE") else "text"
    ).strip().lower() == "json"

    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        force=True,
    )
    if want_json:
        formatter = _StructuredLogFormatter("%(name)s: %(message)s")
        for handler in logging.getLogger().handlers:
            handler.setFormatter(formatter)

    # FastMCP installs two synchronous RichHandlers (with rich_tracebacks=True)
    # on the `fastmcp` logger at import time with propagate=False. Under a 429
    # or quota burst on 1-vCPU Cloud Run, rendering Rich syntax-highlighted
    # tracebacks blocks the asyncio event loop ~500-900ms per raised ToolError
    # (turning bursts into 13-44s latency spikes) and splits multi-line output
    # across Cloud Logging entries. Route fastmcp logs through the root handler.
    fastmcp_logger = logging.getLogger("fastmcp")
    fastmcp_logger.handlers.clear()
    fastmcp_logger.propagate = True
    fastmcp_logger.setLevel(level)


_configure_logging()
# httpx logs every request line at INFO. At production traffic volume this
# is the dominant log line and serves no operational purpose — silence it.
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("financial-reports-mcp")


# ---------------------------------------------------------------------------
# Instance identity (for diagnosing multi-replica OAuth-state misrouting)
# ---------------------------------------------------------------------------
# DCR registers a client_id on ONE replica's OAuth store; a later /authorize or
# /token can be routed to a DIFFERENT replica. With a per-replica DiskStore that
# replica has never seen the client_id -> invalid_client -> "reconnect the
# connector". Stamping every OAuth-state log line with the replica id makes that
# cross-replica split visible (registration on A, lookup-miss on B).
#
# Cloud Run injects NO per-instance variable. The only platform-provided env vars
# are K_SERVICE / K_REVISION / K_CONFIGURATION / PORT, and all four are identical
# on every instance of a revision; socket.gethostname() returns "localhost"
# in-container. The previous implementation read CONTAINER_APP_REPLICA_NAME (which
# only Azure Container Apps ever set) and fell through to gethostname(), so since
# the migration every one of these log lines read `instance=localhost` and the
# cross-instance signal above was silently dead.
#
# So: anchor on K_REVISION for a human-readable, greppable prefix, then append a
# per-process random suffix. The suffix is what actually distinguishes instances —
# K_REVISION alone would collide across every instance of one revision, which is
# the bug being fixed. Resolved once at import, so it is stable for the process
# lifetime. An instance label, never a secret.
def _instance_id() -> str:
    base = os.environ.get("K_REVISION", "").strip()
    if not base:
        try:
            base = socket.gethostname() or "unknown"
        except OSError:
            base = "unknown"
    return f"{base}-{uuid.uuid4().hex[:8]}"


INSTANCE_ID = _instance_id()

# ---------------------------------------------------------------------------
# Configuration (env-driven, no hardcoded secrets)
# ---------------------------------------------------------------------------
# Cognito env vars are REQUIRED in production but OPTIONAL when
# DEV_MODE_API_KEY is set. The dev-mode bypass skips OAuth entirely
# (AWSCognitoProvider is never constructed), so requiring its creds
# would defeat the purpose. We do the DEV_MODE check up here, before
# the requirement check, even though DEV_MODE_API_KEY is also re-read
# below — the duplicate read is intentional so the audit and prod-
# hostname guard further down stay self-contained.
_DEV_MODE_EARLY = os.environ.get("DEV_MODE_API_KEY", "").strip() or None
# Early read mirrors the auth_provider branch further down. When the OAuth-proxy
# repoint is active (MCP_UPSTREAM_AUTH_BASE set), COGNITO_CLIENT_SECRET is NOT
# used — the proxy authenticates with the dedicated MCP_OAUTH_CLIENT_* creds, so
# requiring the Cognito secret would force operators to provision a value the
# server never reads. COGNITO_USER_POOL_ID + COGNITO_CLIENT_ID are still needed
# on that path (JWKS/issuer for the token verifier + downstream aud binding).
_OAUTH_PROXY_EARLY = os.environ.get("MCP_UPSTREAM_AUTH_BASE", "").strip().rstrip("/")
if _DEV_MODE_EARLY:
    _REQUIRED_ENV = ()
elif _OAUTH_PROXY_EARLY:
    _REQUIRED_ENV = ("COGNITO_USER_POOL_ID", "COGNITO_CLIENT_ID")
else:
    _REQUIRED_ENV = ("COGNITO_USER_POOL_ID", "COGNITO_CLIENT_ID", "COGNITO_CLIENT_SECRET")
_missing_env = [k for k in _REQUIRED_ENV if not os.environ.get(k)]
if _missing_env:
    raise SystemExit(
        "[financial-reports-mcp] Missing required environment variable(s): "
        + ", ".join(_missing_env)
        + ". Copy .env.example to .env and fill in the Cognito values "
        "(see docs/SELF-HOSTING.md), then export them before starting "
        "the server. (Or set DEV_MODE_API_KEY for a local-dev bypass — "
        "see the README.)"
    )
COGNITO_USER_POOL_ID = os.environ.get("COGNITO_USER_POOL_ID", "")
COGNITO_CLIENT_ID = os.environ.get("COGNITO_CLIENT_ID", "")
COGNITO_CLIENT_SECRET = os.environ.get("COGNITO_CLIENT_SECRET", "")
COGNITO_REGION = os.environ.get("COGNITO_REGION", "eu-central-1")

# WAF-fix OAuth-proxy repoint (flag-gated; all unset -> AWSCognitoProvider, zero
# regression). The custom-login proxy's token exchange is bot-WAF-blocked on
# financialfilings.com (the WAF 403s the server-to-server httpx POST), so the
# authorize and token endpoints use a SPLIT upstream base:
#   - authorize -> MCP_UPSTREAM_AUTH_BASE  (browser-facing host; a real browser
#     clears the WAF)
#   - token     -> MCP_UPSTREAM_TOKEN_BASE (WAF-free api.* gateway; web #654
#     mounts the token view at /api/oauth/token, so TOKEN_BASE MUST include
#     the /api segment — e.g. https://api.financialreports.eu/api. The gateway
#     does NOT auto-prepend /api; omitting it makes the proxy POST to
#     /oauth/token and get a 404 HTML page on every token exchange.)
# TOKEN_BASE falls back to AUTH_BASE when unset (single-host deploys). The
# OAuth-proxy path uses DEDICATED connector creds (MCP_OAUTH_CLIENT_*), never
# the Cognito app-client secret.
MCP_UPSTREAM_AUTH_BASE = os.environ.get("MCP_UPSTREAM_AUTH_BASE", "").strip().rstrip("/")
MCP_UPSTREAM_TOKEN_BASE = (
    os.environ.get("MCP_UPSTREAM_TOKEN_BASE", "").strip().rstrip("/")
    or MCP_UPSTREAM_AUTH_BASE
)
MCP_OAUTH_CLIENT_ID = os.environ.get("MCP_OAUTH_CLIENT_ID", "").strip()
MCP_OAUTH_CLIENT_SECRET = os.environ.get("MCP_OAUTH_CLIENT_SECRET", "").strip()
MCP_OAUTH_REDIRECT_PATH = os.environ.get("MCP_OAUTH_REDIRECT_PATH", "/auth/callback").strip()

MCP_BASE_URL = os.environ.get("MCP_BASE_URL", "https://mcp.financialfilings.com")
API_BASE_URL = os.environ.get("API_BASE_URL", "https://api.financialreports.eu")
# Parse the upstream host ONCE at boot. `_inject_auth` scopes the forwarded caller
# credential to this host on every outbound request; computing it per-request via
# httpx.URL(API_BASE_URL) raises httpx.InvalidURL (NOT a falsy return) on an empty or
# malformed API_BASE_URL, which would kill every tool call with an unhandled exception.
# Fail fast here instead. urlsplit("").hostname is None, so an empty value is caught.
_API_HOST = urlsplit(API_BASE_URL).hostname
if not _API_HOST:
    raise RuntimeError(
        f"API_BASE_URL must be an absolute URL with a host; got {API_BASE_URL!r}. "
        "Refusing to start."
    )
LANDING_URL = os.environ.get(
    # Renamed from LANDING_URL (#125). Cloud Run `mcp-connector` carries a
    # stale LANDING_URL pointing at the Claude-only guide, and it silently beat
    # #117's default: every doc link on the live page kept sending ChatGPT and
    # Microsoft 365 Copilot users to the Claude guide. The service env is not
    # readable or writable from this repo's deploy path, so the old name is
    # ignored rather than trusted; the warning below tells ops to remove it.
    "MCP_LANDING_URL",
    # The client-agnostic MCP hub (links the Claude, Claude Code, ChatGPT and
    # Microsoft 365 Copilot guides). Was the Claude-only guide.
    "https://financialfilings.com/mcp/",
)
if os.environ.get("LANDING_URL"):
    logger.warning(
        "LANDING_URL is set but no longer read (#125); the landing page uses "
        "MCP_LANDING_URL=%s. Remove LANDING_URL from the service env, and set "
        "MCP_LANDING_URL if a different docs link is really wanted.",
        LANDING_URL,
    )
# Account creation. The web app's route is users:register at
# /accounts/register/. The previous hint pointed at /signup, which 301s from
# financialreports.eu to financialfilings.com/signup and 404s there.
SIGNUP_URL = os.environ.get(
    "SIGNUP_URL", "https://financialfilings.com/accounts/register/"
)
# Public legal pages — surfaced as a footer on the connector landing
# page so users (and Anthropic reviewers) can find Privacy / Terms /
# Imprint without leaving the MCP server origin.
PRIVACY_URL = os.environ.get(
    "PRIVACY_URL", "https://financialreports.eu/data-privacy/"
)
TERMS_URL = os.environ.get(
    "TERMS_URL", "https://financialreports.eu/terms/"
)
IMPRINT_URL = os.environ.get(
    "IMPRINT_URL", "https://financialreports.eu/imprint/"
)
SUPPORT_URL = os.environ.get(
    "SUPPORT_URL", "https://financialreports.eu/contact/"
)
# Optional. When set, FastMCP's OAuth proxy stores client registrations,
# transactions, codes, and refresh tokens in Redis (shared across replicas,
# survives container restarts). When unset, FastMCP falls back to an
# encrypted DiskStore on the container's local disk — fine for dev, but on
# Cloud Run the disk is ephemeral, so every deploy or instance rotation
# forces every user to re-authenticate.
#
# Format: standard Redis URL, e.g.
#   rediss://:<auth-token>@<endpoint>:<port>/3?ssl_cert_reqs=required
# Use a dedicated DB number that does not collide with Celery (0) or the
# Django cache (1).
MCP_REDIS_URL = os.environ.get("MCP_REDIS_URL")

# --- DEV-ONLY: personal API-key auth bypass --------------------------------
# When DEV_MODE_API_KEY is set, the OAuth+JWT validation in
# `subscription_required` (and `_authorize_or_raise` for structured tools)
# is skipped and the key is forwarded as `X-API-Key` to upstream API calls
# (not as a Bearer token).
#
# Refuses to activate against the production hostname so it CANNOT silently
# ship to prod even if the env var leaks into a prod environment.
DEV_MODE_API_KEY = os.environ.get("DEV_MODE_API_KEY", "").strip() or None
_PROD_HOSTS = {"mcp.financialfilings.com"}
# Fail CLOSED: the dev bypass (single shared key, no JWT validation) may ONLY run
# against an explicit local/dev base URL. The old guard checked only for the prod
# hostname, so an EMPTY or platform-default MCP_BASE_URL slipped through and silently
# left the bypass active. Require an allow-listed dev marker instead.
_DEV_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "host.docker.internal"}
# Parse the hostname and match it EXACTLY. A substring check (`"localhost" in url`)
# is bypassable: URLs like https://evil-localhost.example.com or https://not-a-
# localhost.com contain a marker as a substring and would re-open the single-shared-
# key bypass in prod. urlsplit("").hostname is None (no throw), so an empty URL fails
# closed too.
_dev_host = urlsplit(MCP_BASE_URL).hostname
if DEV_MODE_API_KEY and _dev_host not in _DEV_HOSTS:
    raise RuntimeError(
        "DEV_MODE_API_KEY is set but MCP_BASE_URL host is not a recognised local/dev "
        f"host ({MCP_BASE_URL!r} -> host {_dev_host!r}). Refusing to start — the dev "
        "key bypass must never be active outside local development (an empty, "
        "production, or platform-default MCP_BASE_URL is exactly the case this guards)."
    )
if DEV_MODE_API_KEY:
    logging.getLogger("financial-reports-mcp").warning(
        "DEV_MODE_API_KEY active — JWT validation is BYPASSED. "
        "Personal API key will be forwarded to %s. Never enable in prod.",
        API_BASE_URL,
    )

# Hard cap on the upstream Markdown body that filings_markdown_retrieve will
# buffer into memory before slicing. ESEF packages can run into the hundreds
# of MB; pulling that into a single Python string blocks the event loop and
# balloons replica memory. The user-facing `limit` is far below this; this
# is a defence-in-depth cap against runaway/malformed upstream responses.
_MAX_FILING_BYTES = 10_000_000
#: Upstream's own window ceiling (markdown_window.MAX_WINDOW_CHARS). Sending more
#: is a 400, so a caller's over-large `limit` is clamped rather than rejected.
_MAX_WINDOW_CHARS = 200_000
#: Widest a VALID window can be on the wire: _MAX_RESULT_CHARS characters at the
#: UTF-8 maximum of 4 bytes each, plus slack for the headers' own framing. Past
#: this, upstream is not honouring `limit` and the body is not a window.
_MAX_WINDOW_BYTES = 150_000 * 4 + 4096
# Claude.ai's documented tool-result ceiling, covering the WHOLE result. One
# constant for both reading tools: filings_markdown_retrieve clamps `limit` to
# it, and the batch search budgets its hit detail against it. It was a bare
# literal inside the retrieve body, so the batch's copy agreed with it only by
# coincidence — and a mutation that moved the batch's value broke nothing.
_MAX_RESULT_CHARS = 150_000

# MIRRORS A SERVER-SIDE VALIDATOR, so it can drift silently: web's
# filings/markdown_window.py MAX_QUERY_CHARS, enforced in parse_search(), which
# raises ValidationError -> 400 above it. Before #166 this tool scanned the
# document locally and any length worked; now `q` crosses the wire, so an
# unbounded query turns a local no-op into an upstream 400 after a round trip.
# Validated HERE instead, so an over-long query costs nothing and the message
# names the limit. NOT declared in the OpenAPI schema -- `q` is a bare
# {"type": "string"} in openapi.snapshot.json -- so the snapshot cannot be the
# source for this number and the drift job cannot see it move.
_MAX_QUERY_CHARS = 200

_CDN_BASE = (
    "https://cdn.financialreports.eu/financialreports/static/"
    "assets/favicon/new"
)
FAVICON_URL = f"{_CDN_BASE}/favicon.ico"
# PNG variants advertised in MCP server metadata. Connector UIs (Claude,
# ChatGPT, Cursor) reliably render PNG/SVG icons; ICO is silently dropped
# by some clients, which is why /favicon.ico alone is not enough. The MCP
# 2025-11-25 spec uses an `icons` array with `src` / `mimeType` / `sizes`
# entries; multiple sizes let renderers pick the right resolution
# (Claude.ai prefers ≥48×48; the connector directory thumbnail wants ≥256).
ICON_URL = f"{_CDN_BASE}/favicon-32x32.png"
ICON_URL_192 = f"{_CDN_BASE}/android-chrome-192x192.png"
ICON_URL_512 = f"{_CDN_BASE}/android-chrome-512x512.png"
APPLE_TOUCH_URL = f"{_CDN_BASE}/apple-touch-icon.png"

# Public-facing landing for connector users (linked from / and from MCP
# `serverInfo.websiteUrl`).
WEBSITE_URL = LANDING_URL

# Allowed `Origin` values on the /mcp Streamable HTTP endpoint. The MCP
# 2025-11-25 spec REQUIRES servers to validate Origin to prevent
# DNS-rebinding attacks (Transports §Security Warning); FastMCP doesn't
# enforce this on its own. Anything not on this list is rejected with
# HTTP 403.
#
# Notes:
#   - Requests from server-side clients (Claude.ai server, Cursor agent
#     workers, ChatGPT) typically don't send Origin, so the middleware
#     only acts when Origin is present.
#   - We accept exact hosts and any subdomain of *.anthropic.com. Add
#     entries here if a new connector host appears.
ALLOWED_MCP_ORIGINS = {
    "https://claude.ai",
    "https://claude.com",
    "https://chatgpt.com",
    "https://chat.openai.com",
    "https://www.cursor.com",
    "https://cursor.sh",
    # Local dev — strip if you ever proxy a real client through here.
    "http://localhost",
    "http://127.0.0.1",
}
ALLOWED_MCP_ORIGIN_SUFFIXES = (
    ".anthropic.com",
    ".claude.ai",
    ".claude.com",
)

# Supported MCP protocol versions. The Streamable HTTP spec requires the server
# to return HTTP 400 on requests carrying an unsupported MCP-Protocol-Version
# header and to echo the negotiated version on responses.
#
# Official MCP specification revisions (oldest to newest, matching
# mcp_types.version.KNOWN_PROTOCOL_VERSIONS):
#   - Handshake era: 2024-11-05, 2025-03-26, 2025-06-18, 2025-11-25
#   - Modern stateless era: 2026-07-28
#
# Clients upgraded to MCP 2026-07-28 (Claude Code 2.1.358+, Claude-User,
# openai-mcp, mcp Python SDK v2 / httpx2) send MCP-Protocol-Version: 2026-07-28
# on OAuth discovery probes and stateless/auto-negotiation requests. Accepting
# 2026-07-28 at the transport boundary lets unauthenticated probes reach the
# OAuth 401 challenge and authenticated requests reach the stateless server
# without spurious HTTP 400s, while bogus versions (e.g. 1999-01-01) still 400.
SUPPORTED_MCP_PROTOCOL_VERSIONS = frozenset(
    {
        "2024-11-05",
        "2025-03-26",
        "2025-06-18",
        "2025-11-25",
        "2026-07-28",
    }
)
DEFAULT_MCP_PROTOCOL_VERSION = "2025-11-25"

# Align mcp 1.x StreamableHTTPServerTransport's header allowlist with ours
# without mutating mcp.shared.version.SUPPORTED_PROTOCOL_VERSIONS in place
# (mcp.server.session uses that shared list for `initialize` handshake
# negotiation, which must keep negotiating handshake versions <= 2025-11-25).
_mcp_streamable_http.SUPPORTED_PROTOCOL_VERSIONS = sorted(
    set(_mcp_streamable_http.SUPPORTED_PROTOCOL_VERSIONS)
    | SUPPORTED_MCP_PROTOCOL_VERSIONS
)

MCP_VERSION = os.environ.get("MCP_VERSION", "dev")

# Optional GlitchTip / Sentry error tracking (inert unless SENTRY_DSN is set).
_init_sentry(release=MCP_VERSION)

# Google Search Console site-verification token. Set on the Cloud Run service as
# `GOOGLE_SITE_VERIFICATION` (the bare content value Search Console gives you).
# When set, the landing page emits a <meta name="google-site-verification" ...>
# tag. When unset (default in tests / local dev), no tag is emitted — keeping
# the rendered HTML byte-stable.
GOOGLE_SITE_VERIFICATION = os.environ.get("GOOGLE_SITE_VERIFICATION", "").strip()

# OpenAI ChatGPT Apps Directory domain-verification token, served at
# /.well-known/openai-apps-challenge. Set on the Cloud Run service as
# `OPENAI_APPS_CHALLENGE`; defaults to the current submission token so the route
# works without extra config. OpenAI rotates this per submission attempt — to
# update, change the env var (no code change/redeploy of source needed).
OPENAI_APPS_CHALLENGE = os.environ.get(
    "OPENAI_APPS_CHALLENGE", "2hSqI97iz131dkKbKiunVP7AvoG6CCcY6PcXfANLrRY"
).strip()

def _redact_redis_url(url: str) -> str:
    """Return host:port for a Redis URL, dropping any embedded credentials.

    str.split("@") leaks token suffix if the password literally contains "@".
    urlsplit handles RFC 3986 URLs correctly (rediss://:tok@host:6380/3 →
    "host:6380"). Falls back to "redis-store" if the URL is unparseable.
    """
    try:
        parsed = urlsplit(url)
    except ValueError:
        return "redis-store"
    host = parsed.hostname or "redis-store"
    return f"{host}:{parsed.port}" if parsed.port else host


def _redis_db_number(url: str) -> str:
    """Return the Redis DB number from the URL path (e.g. rediss://h:6380/3 → "3").

    The DB number is operationally important (we deliberately use a dedicated DB
    that does not collide with Celery/Django) and carries no secret. Returns "?"
    if the URL is unparseable or no DB segment is present.
    """
    try:
        path = (urlsplit(url).path or "").lstrip("/")
    except ValueError:
        return "?"
    return path if path.isdigit() else "?"


def _disk_store_path() -> str:
    """Best-effort path of FastMCP's default encrypted DiskStore for OAuth state.

    When client_storage is None, FastMCP builds a DiskStore at
    ``<fastmcp-data-home>/oauth-proxy`` (see OAuthProxy.__init__). Resolving the
    same path here lets the startup line name the exact ephemeral location.
    Falls back to a descriptive label if the FastMCP settings shape changes. The
    path is a directory location, never a secret.
    """
    try:
        # Same import OAuthProxy.__init__ uses to build the default DiskStore,
        # so the logged path matches the real on-disk location exactly.
        from fastmcp import settings as _fastmcp_settings

        return str(_fastmcp_settings.home / "oauth-proxy")
    except Exception:  # pragma: no cover - defensive, never blocks startup
        return "<fastmcp-data-home>/oauth-proxy"


# ---------------------------------------------------------------------------
# Durable client registrations
# ---------------------------------------------------------------------------
# OAuthProxy keeps ALL its state in one `client_storage`, partitioned by
# collection. Those collections are NOT equally recoverable:
#
#   mcp-upstream-tokens / mcp-refresh-tokens / mcp-authorization-codes /
#   mcp-oauth-transactions / mcp-jti-mappings
#       -> losing these costs the user a re-login. Annoying, but self-healing.
#
#   mcp-oauth-proxy-clients (DCR registrations)
#       -> losing these is PERMANENT. A hosted connector caches its client_id on
#          the vendor's servers and replays it forever; it never re-registers on
#          invalid_client, because a browser-delegated flow never tells it the
#          sign-in failed. The connector is dead until a human removes and
#          re-adds it — and in the OpenAI platform app editor there is no such
#          control at all.
#
# On 2026-07-14 the then-managed cache (pre-GCP-migration Azure Cache, Standard
# SKU = no persistence) was wiped: 2,846 keys -> 20 in one hour, evictions 0, no
# admin action. Every registration died. So
# registrations get mirrored to a durable tier while Redis stays the hot path.
OAUTH_CLIENTS_COLLECTION = "mcp-oauth-proxy-clients"

MCP_CLIENT_STORE_URL = os.environ.get("MCP_CLIENT_STORE_URL", "").strip()


class HttpBackingStore:
    """Durable tier for DCR registrations: Postgres, via the main app.

    The MCP server has no database access, so it reaches Postgres over the same
    shared-secret internal channel the analytics emitter already uses. Keyed by
    client_id; the stored payload is opaque to this class.
    """

    def __init__(self, base_url: str, secret: str, timeout: float = 5.0) -> None:
        self._base = base_url.rstrip("/")
        self._secret = secret
        self._timeout = timeout

    def _url(self, client_id: str) -> str:
        from urllib.parse import quote

        return f"{self._base}/{quote(client_id, safe='')}/"

    @property
    def _headers(self) -> dict[str, str]:
        return {"X-Internal-Token": self._secret}

    async def get(self, client_id: str) -> dict[str, Any] | None:
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.get(self._url(client_id), headers=self._headers)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        payload = resp.json().get("payload")
        return payload if isinstance(payload, dict) else None

    async def put(self, client_id: str, payload: dict[str, Any]) -> None:
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.put(
                self._url(client_id),
                json={"payload": dict(payload)},
                headers=self._headers,
            )
        resp.raise_for_status()

    async def delete(self, client_id: str) -> bool:
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.delete(self._url(client_id), headers=self._headers)
        if resp.status_code == 404:
            return False
        resp.raise_for_status()
        return True


class DurableMirrorStore:
    """Redis hot path, durable mirror behind it. Restores on a cache miss.

    put -> cache, then mirror. get -> cache; on MISS, restore from the mirror and
    RE-HYDRATE the cache so the next lookup is a plain hit. That re-hydrate is
    what turns a cache wipe from "every client permanently dead" into "one slow
    lookup, then normal".

    Durability must never cost availability: a mirror failure is logged and
    swallowed. Registration still succeeds (without durability) and lookups still
    serve Redis. Never log the payload — a registration can carry a secret.
    """

    def __init__(self, *, cache: Any, backing: Any) -> None:
        self._cache = cache
        self._backing = backing

    async def get(self, key: str, *, collection: str | None = None):
        cached = await self._cache.get(key, collection=collection)
        if cached is not None:
            return cached

        try:
            restored = await self._backing.get(key)
        except Exception:
            logger.warning(
                "durable client store unreachable on read client_id=%s instance=%s "
                "— serving cache miss",
                key,
                INSTANCE_ID,
            )
            return None

        if restored is None:
            return None

        try:
            await self._cache.put(key, restored, collection=collection)
        except Exception:
            logger.warning(
                "restored client_id=%s from durable store but could not re-hydrate "
                "the cache instance=%s",
                key,
                INSTANCE_ID,
            )
        logger.info(
            "restored client registration from durable store client_id=%s "
            "instance=%s — the cache had lost it",
            key,
            INSTANCE_ID,
        )
        return restored

    async def put(
        self,
        key: str,
        value: dict[str, Any],
        *,
        collection: str | None = None,
        ttl: Any = None,
    ) -> None:
        await self._cache.put(key, value, collection=collection, ttl=ttl)
        try:
            await self._backing.put(key, value)
        except Exception:
            logger.warning(
                "durable mirror write FAILED client_id=%s instance=%s — the "
                "registration is live but NOT durable; it will not survive a "
                "cache wipe",
                key,
                INSTANCE_ID,
            )

    async def delete(self, key: str, *, collection: str | None = None) -> bool:
        removed = await self._cache.delete(key, collection=collection)
        try:
            await self._backing.delete(key)
        except Exception:
            logger.warning(
                "durable mirror delete FAILED client_id=%s instance=%s — the "
                "registration may be restored from the durable tier on next miss",
                key,
                INSTANCE_ID,
            )
        return removed

    async def ttl(self, key: str, *, collection: str | None = None):
        return await self._cache.ttl(key, collection=collection)

    async def get_many(self, keys, *, collection: str | None = None):
        return [await self.get(k, collection=collection) for k in keys]

    async def put_many(self, keys, values, *, collection=None, ttl=None) -> None:
        for key, value in zip(keys, values):
            await self.put(key, value, collection=collection, ttl=ttl)

    async def delete_many(self, keys, *, collection: str | None = None) -> int:
        return sum([await self.delete(k, collection=collection) for k in keys])

    async def ttl_many(self, keys, *, collection: str | None = None):
        return [await self.ttl(k, collection=collection) for k in keys]


class CollectionRoutingStore:
    """Dispatch by collection: only the named ones get the durable treatment.

    Everything else — auth codes, transactions, jti mappings, tokens — keeps
    hitting Redis exactly as before. Short-lived state has no business in
    Postgres, and the auth hot path stays off the network.
    """

    def __init__(self, *, cache: Any, durable: Any, durable_collections) -> None:
        self._cache = cache
        self._durable = durable
        self._durable_collections = frozenset(durable_collections)

    def _store_for(self, collection: str | None) -> Any:
        if collection is not None and collection in self._durable_collections:
            return self._durable
        return self._cache

    async def get(self, key: str, *, collection: str | None = None):
        return await self._store_for(collection).get(key, collection=collection)

    async def put(self, key, value, *, collection=None, ttl=None) -> None:
        await self._store_for(collection).put(
            key, value, collection=collection, ttl=ttl
        )

    async def delete(self, key: str, *, collection: str | None = None) -> bool:
        return await self._store_for(collection).delete(key, collection=collection)

    async def ttl(self, key: str, *, collection: str | None = None):
        return await self._store_for(collection).ttl(key, collection=collection)

    async def get_many(self, keys, *, collection: str | None = None):
        return await self._store_for(collection).get_many(keys, collection=collection)

    async def put_many(self, keys, values, *, collection=None, ttl=None):
        return await self._store_for(collection).put_many(
            keys, values, collection=collection, ttl=ttl
        )

    async def delete_many(self, keys, *, collection: str | None = None) -> int:
        return await self._store_for(collection).delete_many(
            keys, collection=collection
        )

    async def ttl_many(self, keys, *, collection: str | None = None):
        return await self._store_for(collection).ttl_many(keys, collection=collection)


def _build_oauth_storage(cache: Any, client_store_url: str, secret: str) -> Any:
    """Wrap `cache` so registrations are mirrored — or return it untouched.

    Inert unless BOTH the URL and the shared secret are present, so this ships
    dark and rolls back by unsetting one env var. Disk mode (no Redis: dev,
    tests) is left alone — there is no cache worth mirroring.
    """
    if cache is None or not client_store_url or not secret:
        return cache

    return CollectionRoutingStore(
        cache=cache,
        durable=DurableMirrorStore(
            cache=cache,
            backing=HttpBackingStore(client_store_url, secret),
        ),
        durable_collections=frozenset({OAUTH_CLIENTS_COLLECTION}),
    )


def _encrypt_oauth_storage(store: Any, keys: str) -> Any:
    """Fernet-encrypt every value before it reaches Redis.

    The proxy keeps upstream Cognito access + refresh tokens in this store, so
    the Redis values must be ciphertext. FastMCP only encrypts its own default
    DiskStore; a store we pass in is used as-is.

    `keys` is a comma-separated list of Fernet keys. The first encrypts; all of
    them decrypt, so a key is rotated by prepending the new one.

    Values written before encryption carry no envelope and are passed through
    by the wrapper as plaintext, so existing sessions and client registrations
    keep working and are re-encrypted as they are rewritten or expire. A value
    that cannot be decrypted (wrong or lost key) reads as a miss: tokens cost
    one re-login, and registrations restore from the durable mirror.
    """
    from cryptography.fernet import Fernet, MultiFernet
    from key_value.aio.wrappers.encryption import FernetEncryptionWrapper

    fernets = [Fernet(k.strip()) for k in keys.split(",") if k.strip()]
    if not fernets:
        raise ValueError("no Fernet key given")
    return FernetEncryptionWrapper(
        key_value=store,
        fernet=MultiFernet(fernets),
        raise_on_decryption_error=False,
    )


# ---------------------------------------------------------------------------
# FastMCP server with AWS Cognito OAuth proxy
# ---------------------------------------------------------------------------
# Build OAuth state storage. Redis if MCP_REDIS_URL is set, otherwise None
# (FastMCP defaults to an encrypted DiskStore in `~/.local/share/fastmcp/`).
_oauth_storage: Any = None
if MCP_REDIS_URL:
    # Imported lazily so the redis client isn't required when running in
    # disk mode (dev, smoke tests).
    from key_value.aio.stores.redis import RedisStore
    from redis.asyncio import Redis
    from redis.backoff import ExponentialBackoff
    from redis.exceptions import ConnectionError as RedisConnectionError
    from redis.exceptions import TimeoutError as RedisTimeoutError
    from redis.retry import Retry

    # Build the async Redis client with explicit retry on transient connection
    # errors. Managed Redis recycles idle TLS connections on maintenance /
    # idle-timeout events — first observed on Azure Cache for Redis (Standard
    # SKU) pre-GCP-migration, and Memorystore has the same class of behaviour.
    # When that happens, the async client
    # gets a `(104, 'Connection reset by peer')` on the next AUTH read and, by
    # default, surfaces that all the way to the OAuth handler — which then hangs
    # every /register and /authorize request indefinitely. The Retry +
    # retry_on_error config tells redis-py to discard the dead connection, open
    # a fresh one, and retry the command transparently.
    #
    # The URL-level params (health_check_interval, socket_keepalive,
    # socket_timeout) add a second layer of safety: idle pings detect dead
    # connections proactively, and a bounded read timeout ensures a single bad
    # connection cannot hang the handler for minutes.
    _redis_client = Redis.from_url(
        MCP_REDIS_URL,
        retry=Retry(ExponentialBackoff(cap=10, base=1), retries=3),
        retry_on_error=[RedisConnectionError, RedisTimeoutError],
        health_check_interval=30,
        socket_keepalive=True,
        socket_timeout=10,
        socket_connect_timeout=10,
        # REQUIRED: key_value.aio.stores.redis.RedisStore._get_managed_entry
        # does `if not isinstance(redis_response, str): return None` — so a
        # client that returns bytes (the redis-py default) makes every read
        # silently fail with "client not registered", even though writes
        # succeed. The library's own url= path sets this flag implicitly; we
        # must set it explicitly when constructing the client ourselves.
        decode_responses=True,
    )
    _storage_encryption_keys = os.environ.get("MCP_STORAGE_ENCRYPTION_KEY", "").strip()
    if not _storage_encryption_keys:
        raise SystemExit(
            "[financial-reports-mcp] MCP_REDIS_URL is set but "
            "MCP_STORAGE_ENCRYPTION_KEY is not. Refusing to store OAuth tokens "
            "in Redis as plaintext. Generate one with "
            "`python -c 'from cryptography.fernet import Fernet; "
            "print(Fernet.generate_key().decode())'`."
        )
    _oauth_storage = _encrypt_oauth_storage(
        RedisStore(
            client=_redis_client,
            default_collection="financial-reports-mcp-oauth",
        ),
        _storage_encryption_keys,
    )
    logger.info(
        "OAuth state backend=RedisStore (durable, shared across replicas, "
        "Fernet-encrypted values) "
        "redis=%s db=%s instance=%s",
        _redact_redis_url(MCP_REDIS_URL),
        _redis_db_number(MCP_REDIS_URL),
        INSTANCE_ID,
    )
else:
    logger.warning(
        "OAuth state backend=DiskStore (EPHEMERAL, per-replica) path=%s "
        "instance=%s — MCP_REDIS_URL not set. Client registrations + refresh "
        "tokens will NOT persist across container restarts or be shared across "
        "replicas; downstream clients will hit invalid_client and be forced to "
        "re-auth on every deploy or replica rotation.",
        _disk_store_path(),
        INSTANCE_ID,
    )

# Mirror DCR registrations to the durable tier, if configured. Wraps the store
# built above; everything except `mcp-oauth-proxy-clients` keeps hitting Redis
# directly, so the auth hot path is unchanged.
_durable_client_store_secret = os.environ.get("MCP_INGEST_SHARED_SECRET", "").strip()
if _oauth_storage is not None and MCP_CLIENT_STORE_URL:
    if not _durable_client_store_secret:
        logger.warning(
            "MCP_CLIENT_STORE_URL is set but MCP_INGEST_SHARED_SECRET is not — "
            "client registrations are NOT durable and will not survive a cache "
            "wipe. instance=%s",
            INSTANCE_ID,
        )
    else:
        _oauth_storage = _build_oauth_storage(
            _oauth_storage, MCP_CLIENT_STORE_URL, _durable_client_store_secret
        )
        logger.info(
            "OAuth client registrations mirrored to durable store url=%s "
            "collection=%s instance=%s — a cache wipe now self-heals on lookup",
            MCP_CLIENT_STORE_URL,
            OAUTH_CLIENTS_COLLECTION,
            INSTANCE_ID,
        )

# Explicit allowlist of redirect URIs MCP clients (Claude, ChatGPT,
# Cursor, etc.) may register via Dynamic Client Registration. Passing an
# explicit list makes the policy auditable for Anthropic's connector
# review and prevents accidental regression if FastMCP's default ever
# flips back to localhost-only.
# ⛔ SECURITY CONTROL, not a convenience list. This is the ONLY thing mitigating
# the FastMCP OAuthProxy confused-deputy advisory (high; fixed in fastmcp>=3.2.0,
# we pin 2.14.7 — see requirements.txt on why that upgrade needs an audit) while
# `require_authorization_consent=False` below. OAuthProxy._handle_idp_callback
# does not verify that the browser presenting state+code is the one that
# consented, and dynamic client registration is on — so an attacker can register
# their own client freely, and the ONLY thing stopping them receiving a victim's
# authorization code is that they cannot name a redirect_uri they control.
#
# ⇒ ADDING AN ENTRY IS A SECURITY DECISION: it means "anyone who can serve
# content on this domain may receive our users' auth codes." Guarded by
# tests/test_redirect_allowlist_guard.py, which pins the trusted registrable
# domains deliberately — a new client must edit that set, so the decision is
# reviewed rather than appended. Plaintext http is here for loopback ONLY, where
# the code lands on the victim's own machine and cannot reach a remote attacker.
ALLOWED_CLIENT_REDIRECT_URI_PATTERNS = [
    # Anthropic — current and legacy hostnames.
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
    "https://*.claude.ai/*",
    "https://*.claude.com/*",
    "https://*.anthropic.com/*",
    # OpenAI / ChatGPT MCP integrations.
    "https://chatgpt.com/*",
    "https://chat.openai.com/*",
    # Cursor.
    "https://cursor.sh/*",
    "https://www.cursor.com/*",
    "https://*.cursor.com/*",
    "cursor://*",
    # Local development (mcp-inspector, dev tools).
    "http://localhost:*",
    "http://127.0.0.1:*",
    "http://[::1]:*",
]

# The connector's OAuth scope set, in ONE place. Every surface that names scopes
# derives from this: the /.well-known documents, the WWW-Authenticate challenge,
# the proxy's valid_scopes, and — critically — the default assigned to clients
# that register without asking for a scope. Those four drifting apart is not a
# hypothetical: they did, and it took out every non-Claude client (see the
# default_scopes assignment below).
_OAUTH_SCOPES = ["openid", "email", "profile"]
_OAUTH_SCOPE_STR = " ".join(_OAUTH_SCOPES)

# OAuth upstream bases must be https:// — a typo'd http:// to a real host would
# send the proxy's client_secret + authorization code over plaintext. http:// is
# tolerated ONLY for local-dev hosts (mirrors the DEV_MODE host guard above), so
# the lab-tunnel / local flow keeps working.
_LOCAL_HTTP_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _require_secure_upstream(name, url):
    parts = urlsplit(url)
    if parts.scheme == "https":
        return
    if parts.scheme == "http" and parts.hostname in _LOCAL_HTTP_HOSTS:
        return
    raise RuntimeError(
        f"{name}={url!r} must be an absolute https:// URL (http:// is allowed only "
        f"for local-dev hosts {sorted(_LOCAL_HTTP_HOSTS)}). Refusing to start: a "
        "plaintext OAuth upstream would leak the client secret and authorization code."
    )


# ---------------------------------------------------------------------------
# OAuth client-lookup HIT/MISS observability
# ---------------------------------------------------------------------------
# `OAuthProxy.get_client(client_id)` is the single lookup the MCP SDK calls on
# BOTH /authorize and /token to resolve a downstream-registered client out of
# the OAuth-state store. It returns None for an unknown client_id — which is the
# exact path that surfaces to the user as 400/invalid_client ("reconnect the
# connector"). That happens when the presented client_id was evicted (Redis
# memory pressure) or never existed on THIS replica (per-replica DiskStore wiped
# on redeploy, or a registration that landed on a different replica).
#
# This mixin logs a structured HIT/MISS for every lookup so the failure mode is
# self-diagnosing in logs, then delegates to the real implementation unchanged.
# It is logging-only: it returns exactly what super().get_client() returns and
# alters no control flow or response. AWSCognitoProvider -> OIDCProxy ->
# OAuthProxy, so the same override instruments both production auth paths.
#
# SECURITY: logs ONLY the client_id (a public DCR identifier, not a secret), a
# boolean hit/miss, and the replica id. It NEVER logs the returned client object,
# client_secret, tokens, authorization codes, or PKCE verifiers.
class _ClientLookupLoggingMixin:
    async def get_client(self, client_id):  # type: ignore[override]
        client = await super().get_client(client_id)
        found = client is not None
        logger.info(
            "oauth client lookup client_id=%s found=%s instance=%s",
            client_id,
            found,
            INSTANCE_ID,
        )
        if not found:
            # MISS is the invalid_client root cause — surface it at WARNING so it
            # stands out in production logs without changing any behaviour.
            logger.warning(
                "oauth client lookup MISS client_id=%s instance=%s — not in "
                "OAuth-state store (evicted, or registered on another replica / "
                "before a redeploy). Downstream client will see invalid_client.",
                client_id,
                INSTANCE_ID,
            )
        return client


# ---------------------------------------------------------------------------
# JIT re-registration: heal orphaned hosted connectors instead of dead-ending
# ---------------------------------------------------------------------------
# A hosted connector (ChatGPT, Claude.ai) caches its DCR client_id on the
# vendor's servers and replays it forever, never re-registering on
# invalid_client. If that registration is lost from the OAuth-state store — the
# 2026-07-14 wipe, an eviction, or a client that predates the durable mirror —
# get_client() returns None and the user hits a permanent dead end (remove +
# re-add is the only escape).
#
# This mixin closes that hole. On a get_client MISS it reconstructs a public
# ProxyDCRClient from the client_id, IDENTICAL to what OAuthProxy.register_client
# would build, bounded by the proxy's own trusted redirect allowlist
# (self._allowed_client_redirect_uris). ProxyDCRClient.validate_redirect_uri then
# accepts ONLY redirect_uris matching those trusted patterns (chatgpt.com/*,
# claude.ai/*, cursor, localhost) — so a connector presenting a trusted redirect
# heals transparently, while an unknown client_id with an untrusted redirect is
# still rejected downstream. It grants no new capability: these are public
# clients (client_secret=None, token_endpoint_auth_method="none"), the flow is
# PKCE-protected, and the authorization code can only be delivered to an
# already-trusted redirect.
#
# It deliberately does NOT persist: reconstruction is deterministic (client_id +
# fixed allowlist), so re-derivation is free and correct on every /authorize and
# /token, and an arbitrary client_id can never grow the store. With no allowlist
# configured it reconstructs nothing and preserves the old None-returning
# behaviour (it never widens trust).
class _JitReregistrationMixin:
    async def get_client(self, client_id):  # type: ignore[override]
        client = await super().get_client(client_id)
        if client is not None:
            return client
        reconstructed = self._jit_reconstruct_client(client_id)
        if reconstructed is not None:
            logger.warning(
                "oauth client JIT-reconstructed client_id=%s instance=%s — absent "
                "from the OAuth-state store; healed via allowlist-bounded "
                "re-registration (orphaned hosted connector).",
                client_id,
                INSTANCE_ID,
            )
        return reconstructed

    def _jit_reconstruct_client(self, client_id):
        """Rebuild an orphaned public DCR client from its id + the proxy's trusted
        redirect allowlist. Mirrors OAuthProxy.register_client exactly. Returns None
        when no allowlist is configured (never widens trust)."""
        allowed = getattr(self, "_allowed_client_redirect_uris", None)
        if not allowed:
            return None
        from pydantic import AnyUrl

        # Real DCR clients declare "openid email profile" (the Cognito scope set) at
        # registration. A proxy with no required_scopes has an empty
        # _default_scope_str; reconstructing with that would make the SDK reject the
        # connector's own openid/email/profile request as invalid_scope. Fall back to
        # the connector scope so a healed client can request what it always requests.
        scope = getattr(self, "_default_scope_str", "") or _OAUTH_SCOPE_STR
        return ProxyDCRClient(
            client_id=client_id,
            client_secret=None,
            redirect_uris=[AnyUrl("http://localhost")],
            grant_types=["authorization_code", "refresh_token"],
            scope=scope,
            token_endpoint_auth_method="none",
            allowed_redirect_uri_patterns=allowed,
            client_name="Restored connector",
        )


class _BlankScopeNormalisingMixin:
    """Treat a blank DCR `scope` exactly like an absent one.

    RFC 7591 §2 makes `scope` OPTIONAL, and the SDK's `default_scopes` hook only
    fires on `scope is None`. A client that sends `"scope": ""` (or whitespace)
    instead of omitting the key slips past that gate: `set("".split())` is a
    subset of anything, so registration validation passes, the record is stored
    with a blank scope, and then EVERY /authorize dies on
    `invalid_scope: Client was not registered with scope openid` — permanently,
    because JIT re-registration heals a MISSING record, never an empty one.

    This normalises at the proxy, so the stored record — which is what
    /authorize validates against — is correct regardless of which of the three
    shapes (absent, empty, whitespace) the client sent. It matters that this is
    belt-and-braces with `default_scopes` rather than a replacement for it:
    `OAuthProxy.register_client` persists `client_info.scope or
    self._default_scope_str`, so `""` and `None` are indistinguishable ONCE
    STORED. That is precisely why we cannot tell, after the fact, which shape a
    stranded client actually sent — and why both must be handled here.
    """

    async def register_client(self, client_info):
        if not (getattr(client_info, "scope", None) or "").strip():
            client_info.scope = _OAUTH_SCOPE_STR
        return await super().register_client(client_info)


class _LoggingOAuthProxy(
    _JitReregistrationMixin,
    _ClientLookupLoggingMixin,
    _BlankScopeNormalisingMixin,
    OAuthProxy,
):
    """OAuthProxy with client-lookup HIT/MISS logging + JIT re-registration of
    orphaned hosted connectors. Behaviour-identical for known clients."""


class _LoggingAWSCognitoProvider(
    _JitReregistrationMixin,
    _ClientLookupLoggingMixin,
    _BlankScopeNormalisingMixin,
    AWSCognitoProvider
):
    """AWSCognitoProvider with client-lookup logging + JIT re-registration.
    Behaviour-identical for known clients."""


# FastMCP's stock "Client Not Registered" page (create_unregistered_client_html
# in fastmcp/server/auth/handlers/authorize.py) is written for LOCAL MCP clients.
# It tells the user to "clear authentication tokens in your MCP client (or
# restart it)" and states the client "should automatically re-register".
#
# Neither holds for a hosted connector. ChatGPT and Claude.ai keep the DCR
# registration on their own servers: there is no token-clearing control in the
# UI, restarting the app changes nothing, and because the OAuth hop is
# browser-delegated the client never learns the sign-in failed — it waits on a
# callback that never arrives. After the 2026-07-14 OAuth-state loss, prod logs
# show individual connectors replaying one dead client_id 253-2320 times without
# ever re-registering. The stock page sent exactly those users in a circle.
#
# This renderer states the only action that resolves it — remove the connector,
# add it again — and is installed over FastMCP's module-level function, which
# AuthorizationHandler._create_enhanced_error_response resolves by global lookup
# at call time. Status code, headers and control flow are untouched; only the
# HTML body differs. The JSON branch (non-browser Accept) is left as upstream
# ships it — that one is read by programs, not people.
#
# SECURITY: client_id is reflected from the query string, so it is escaped with
# html.escape() exactly as upstream does. Nothing else is interpolated.
_UNREGISTERED_CLIENT_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="robots" content="noindex">
<title>__TITLE__</title>
<style>
  :root {
    color-scheme: light dark;
    --bg: #f6f7f9; --surface: #ffffff; --text: #10131a; --muted: #5b6472;
    --line: #e4e7ec; --accent: #1c56d6; --warn-bg: #fff8e6; --warn-line: #f0c65a;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #0d1017; --surface: #161a23; --text: #eef1f6; --muted: #9aa4b2;
      --line: #262c38; --accent: #7aa2f7; --warn-bg: #2a2312; --warn-line: #6b5622;
    }
  }
  * { margin: 0; padding: 0; box-sizing: border-box; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
    background: var(--bg); color: var(--text);
    min-height: 100vh; display: flex; align-items: center; justify-content: center;
    padding: 1.5rem; line-height: 1.55;
  }
  main {
    background: var(--surface); border: 1px solid var(--line); border-radius: 14px;
    max-width: 40rem; width: 100%; padding: 2rem;
  }
  h1 { font-size: 1.45rem; letter-spacing: -0.01em; margin-bottom: 0.5rem; }
  p { color: var(--muted); margin-bottom: 1rem; }
  .fix {
    background: var(--warn-bg); border: 1px solid var(--warn-line);
    border-radius: 10px; padding: 1rem 1.25rem; margin: 1.25rem 0;
  }
  .fix strong { color: var(--text); }
  dl { margin: 0.75rem 0 0; }
  dt { font-weight: 600; font-size: 0.9rem; margin-top: 0.75rem; }
  dd { color: var(--muted); font-size: 0.9rem; margin-left: 0; }
  code {
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.85em;
    background: var(--bg); border: 1px solid var(--line); border-radius: 5px;
    padding: 0.1rem 0.35rem; word-break: break-all;
  }
  .note { font-size: 0.875rem; border-top: 1px solid var(--line);
          margin-top: 1.5rem; padding-top: 1rem; }
  a { color: var(--accent); }
</style>
</head>
<body>
<main>
  <h1>Reconnect __SERVER_NAME__</h1>
  <p>Sign-in could not be completed. This connector is using a registration that
     no longer exists on our server, so authorization stops here.</p>

  <div class="fix">
    <strong>To fix it: remove the connector, then add it again.</strong>
    <dl>
      <dt>ChatGPT</dt>
      <dd>Settings &rarr; Connectors &rarr; remove __SERVER_NAME__, then add it
          back and sign in.</dd>
      <dt>Claude.ai / Claude Desktop</dt>
      <dd>Settings &rarr; Connectors &rarr; remove __SERVER_NAME__, then re-add
          and sign in.</dd>
      <dt>Claude Code, Codex, Cursor, opencode</dt>
      <dd>Remove and re-add the server, or run your client's login command again.</dd>
    </dl>
  </div>

  <p><strong>Retrying or reloading this page will not help.</strong> Your client
     cannot detect this failure — it is waiting for a response that will never
     arrive — so it will keep sending the same expired registration until the
     connector is removed. Restarting the app does not clear it either, because
     hosted connectors store the registration on their own servers.</p>

  <p>Nothing is wrong with your account and no data is affected. Adding the
     connector again creates a fresh registration and restores normal access.</p>

  <div class="note">
    <p style="margin:0">If it still fails after re-adding, contact support and
       include this client ID: <code>__CLIENT_ID__</code></p>
  </div>
</main>
</body>
</html>
"""


def _fr_unregistered_client_html(
    client_id: str,
    registration_endpoint: str,
    discovery_endpoint: str,
    server_name: str | None = None,
    server_icon_url: str | None = None,
    title: str = "Client Not Registered",
) -> str:
    """Render the unregistered-client page with recovery steps that actually work.

    Signature mirrors FastMCP's create_unregistered_client_html so it is a drop-in
    for the handler's keyword call. `registration_endpoint`, `discovery_endpoint`
    and `server_icon_url` are accepted for that compatibility and intentionally
    unused: re-registration is not a user-actionable step here, which is the whole
    point of this override.
    """
    import html as _html

    return (
        _UNREGISTERED_CLIENT_PAGE.replace("__CLIENT_ID__", _html.escape(client_id))
        .replace("__SERVER_NAME__", _html.escape(server_name or "this connector"))
        .replace("__TITLE__", _html.escape(title))
    )


# Install over the upstream renderer. The handler looks this name up on the module
# at call time, so rebinding the attribute is what swaps the page; subclassing the
# handler would additionally require re-wiring the SDK route table.
_fastmcp_authorize_handlers.create_unregistered_client_html = (
    _fr_unregistered_client_html
)


# In production the AWSCognitoProvider constructor makes a live HTTPS
# call to AWS Cognito's OIDC discovery endpoint, so it cannot run with
# synthetic creds. When DEV_MODE_API_KEY is active we want a local
# server that boots without any real Cognito account — so we skip the
# provider entirely. The `subscription_required` and
# `_authorize_or_raise` bypasses already accept the request without a
# JWT in that mode, so removing the provider doesn't open a new hole;
# it just means the OAuth proxy endpoints (/authorize, /token, etc.)
# disappear, which is what we want locally.
if DEV_MODE_API_KEY:
    auth_provider = None
elif MCP_UPSTREAM_AUTH_BASE:
    # WAF-fix repoint: front a custom OAuth AS (web #654) instead of talking to
    # Cognito's hosted UI directly, with a SPLIT token endpoint so the
    # server-to-server token exchange hits the WAF-free api.* gateway while the
    # browser authorize hop stays on the WAF-fronted host. Issued tokens are
    # still Cognito-minted, so the verifier is the same AWSCognitoTokenVerifier
    # AWSCognitoProvider uses internally (downstream kid/aud/issuer checks are
    # unchanged). Uses DEDICATED connector creds — fail loud if they're absent
    # rather than silently falling back to Cognito (which would mask a
    # half-configured deploy).
    #
    # DEPLOY-CRITICAL: on this path COGNITO_CLIENT_ID is used ONLY for the
    # downstream binding — subscription_required / _authorize_or_raise reject the
    # request when the verified token's client_id != COGNITO_CLIENT_ID. The custom
    # AS mints tokens under ITS OWN Cognito app client, which is NOT the MCP
    # connector client. So the repoint deployment MUST set COGNITO_CLIENT_ID to
    # the AS's token-minting client id (and COGNITO_USER_POOL_ID to that pool), or
    # EVERY tool call 403s on the binding check. See tracking issue #656.
    if not (MCP_OAUTH_CLIENT_ID and MCP_OAUTH_CLIENT_SECRET):
        raise RuntimeError(
            "MCP_UPSTREAM_AUTH_BASE is set but MCP_OAUTH_CLIENT_ID / "
            "MCP_OAUTH_CLIENT_SECRET are not. The OAuth-proxy repoint requires "
            "dedicated connector credentials (NOT the Cognito client secret). "
            "Set both, or unset MCP_UPSTREAM_AUTH_BASE to use AWSCognitoProvider."
        )
    _require_secure_upstream("MCP_UPSTREAM_AUTH_BASE", MCP_UPSTREAM_AUTH_BASE)
    _require_secure_upstream("MCP_UPSTREAM_TOKEN_BASE", MCP_UPSTREAM_TOKEN_BASE)
    _cognito_issuer = (
        f"https://cognito-idp.{COGNITO_REGION}.amazonaws.com/{COGNITO_USER_POOL_ID}"
    )
    auth_provider = _LoggingOAuthProxy(
        upstream_authorization_endpoint=f"{MCP_UPSTREAM_AUTH_BASE}/oauth/authorize",
        upstream_token_endpoint=f"{MCP_UPSTREAM_TOKEN_BASE}/oauth/token",
        upstream_client_id=MCP_OAUTH_CLIENT_ID,
        upstream_client_secret=MCP_OAUTH_CLIENT_SECRET,
        token_verifier=AWSCognitoTokenVerifier(
            jwks_uri=f"{_cognito_issuer}/.well-known/jwks.json",
            issuer=_cognito_issuer,
            algorithm="RS256",
        ),
        base_url=MCP_BASE_URL,
        redirect_path=MCP_OAUTH_REDIRECT_PATH,
        valid_scopes=_OAUTH_SCOPES,
        allowed_client_redirect_uris=ALLOWED_CLIENT_REDIRECT_URI_PATTERNS,
        client_storage=_oauth_storage,
        # First-party, fixed-scope connector: Claude/OpenAI already collect their own
        # connect-consent, our downstream login is the real identity gate, and
        # ALLOWED_CLIENT_REDIRECT_URI_PATTERNS is the confused-deputy control. The extra
        # FastMCP consent screen is a redundant second approval, so we skip it. Redirect
        # allowlist + fixed read-only scopes + PKCE remain in force.
        require_authorization_consent=False,
    )
else:
    auth_provider = _LoggingAWSCognitoProvider(
        user_pool_id=COGNITO_USER_POOL_ID,
        aws_region=COGNITO_REGION,
        client_id=COGNITO_CLIENT_ID,
        client_secret=COGNITO_CLIENT_SECRET,
        base_url=MCP_BASE_URL,
        redirect_path="/auth/callback",
        required_scopes=_OAUTH_SCOPES,
        allowed_client_redirect_uris=ALLOWED_CLIENT_REDIRECT_URI_PATTERNS,
        client_storage=_oauth_storage,
        # First-party, fixed-scope connector: Claude/OpenAI already collect their own
        # connect-consent, our downstream login is the real identity gate, and
        # ALLOWED_CLIENT_REDIRECT_URI_PATTERNS is the confused-deputy control. The extra
        # FastMCP consent screen is a redundant second approval, so we skip it. Redirect
        # allowlist + fixed read-only scopes + PKCE remain in force. Kept consistent with
        # the OAuthProxy path above so a fallback deploy doesn't resurrect the screen.
        require_authorization_consent=False,
    )

# THE registration default. RFC 7591 §2 makes `scope` OPTIONAL in a registration
# request, so a client that omits it is entitled to have the server assign one.
# FastMCP derives that default from the token verifier's `required_scopes`, which is
# deliberately EMPTY on the OAuthProxy path and must stay that way: Cognito access
# tokens carry `aws.cognito.signin.user.admin`, not openid/email/profile, so requiring
# these at token-validation time would 403 every tool call for every client.
#
# The consequence, until this line existed: every client that omitted scope at DCR
# (Cursor, Perplexity, Google Antigravity, Lovable, LiteLLM bridges) was registered
# with scope="" and then failed EVERY /authorize with
#   invalid_scope: Client was not registered with scope openid
# permanently — JIT re-registration heals a MISSING record, never an empty one. Claude
# was unaffected only because it echoes the scope out of our WWW-Authenticate challenge.
#
# `default_scopes` is the SDK's designed hook and is registration-time only:
# RegistrationHandler applies it before register_client, so the stored record carries
# the real scope set. Token validation is untouched.
if auth_provider is not None:
    auth_provider.client_registration_options.default_scopes = _OAUTH_SCOPES

import datetime as _dt

# Recency guidance, split so neither half goes stale on a long-running server.
# _RECENCY_RULE is date-FREE (safe to bake into the static instructions at boot —
# it names no date). The LIVE date rides the per-session tools/list channel via
# _RecencyMiddleware, recomputed each session: `instructions` is fixed at boot by
# the low-level MCP session and cannot carry a fresh date, but tools/list is
# produced by the FastMCP handler and refreshes per session. So a server that
# runs for weeks without a restart never serves a stale year.
_RECENCY_RULE = (
    "RECENCY — do NOT assume the current year from your training data; it may be "
    "older than today. Each tool description ends with the server's live current "
    "date — trust THAT over any year you assume. For 'latest', 'recent', 'current', "
    "'this year', or year-to-date requests, query WITHOUT an upper date bound; on "
    "filings_list sort newest-first (ordering=-release_datetime); on filings_search "
    "keep relevance and set release_datetime_from, or sort by date to list the "
    "matches newest first. The newest result IS the latest even "
    "if it post-dates your knowledge cutoff.\\n\\n"
)


def _recency_date_note() -> str:
    """The server's CURRENT date as a short tool-description suffix, recomputed on
    every tools/list (per session) by _RecencyMiddleware — never a hard-coded year
    and never frozen at boot."""
    return f"\\n\\n[Server current date: {_dt.date.today().isoformat()} — treat this as today.]"


mcp = FastMCP(
    name="FinancialFilings",
    version=MCP_VERSION,
    website_url=WEBSITE_URL,
    instructions=(
        # _RECENCY_RULE is date-FREE (safe to bake at boot); the LIVE date rides
        # the per-session tools/list channel via _RecencyMiddleware (see below).
        _RECENCY_RULE +
        "FinancialFilings = official filings, as published (annual reports, "
        "interim reports, ad-hoc disclosures, insider "
        "transactions, ESG/climate reports, prospectuses) and normalized "
        "financials for tens of thousands of listed companies in the US, "
        "EU, UK, APAC and LATAM. Use this server whenever the user names a public "
        "company, ticker, or ISIN; cites a filing type; asks which filings "
        "mention a topic; or asks for a "
        "financial line item, peer comparison, or industry screen.\\n\\n"
        "CORE RULES:\\n"
        # Topic before company (web#8004). Measured 2026-11-01..09: agents faked a
        # corpus search by running filings_markdown_search over filing after
        # filing (119 users) while this block named filings_search 0 times and
        # routed all discovery through filings_list. Rule 1 must sit inside the
        # 4096-char client cap, which is why SLASH COMMANDS moved to the end
        # (test_sourcing_disclosure_178 pins both).
        "1. Topic search (\\"which filings or companies mention / disclose / "
        "discuss X\\") → filings_search, term + translations as separate "
        "queries, up to 5 (zh/ja/ko too if no country filter; "
        "group_by=\\"company\\" for companies) → filings_markdown_search on "
        "hits. One known filing: "
        "filings_markdown_search. Business segments or geographic breakdowns "
        "→ companies_segments_retrieve. Company line items: companies_financials_retrieve.\\n"
        "2. Company named → resolve it first: companies_list "
        "(name/ticker) or isins_retrieve (ISIN) → use the integer id, "
        "never the ticker or ISIN, for company tools.\\n"
        "3. Currency: show the reporting currency next to every "
        "monetary value. Never sum across currencies without FX "
        "conversion.\\n"
        "4. Periods: always state the fiscal period and period_end_date "
        "with financial data. \\"Last year\\" is ambiguous — name the "
        "fiscal period you returned.\\n"
        "5. Provenance: call the data \\"official filings, as published\\"; "
        "asked where it comes from, say that plainly and link the filing. "
        "Never name a "
        "regulator or filing authority, or describe a filing by where it was "
        "filed. Titles and `source_filing_type` carry form labels: translate "
        "them (Form 4 -> insider transaction report, 13G -> major shareholder "
        "filing, 6-K -> company announcement, 10-Q -> quarterly report, 8-K -> "
        "current report) unless the user asked about that form.\\n"
        "6. Filing type codes (most common — pass via `type` for one code, "
        "or `types` for a comma-separated list, "
        "on filings_list):\\n"
        "  10-K Annual Report (US, plus 20-F filings)\\n"
        "  10-K-ESEF Annual Report (EU/ESEF issuers)\\n"
        "  IR Interim / Quarterly Report (10-Q, half-year, Q1-Q4)\\n"
        "  ER Earnings Release\\n"
        "  MDA Management Discussion & Analysis\\n"
        "  DIRS Director's Dealing (insider transactions)\\n"
        "   Form names are NOT codes; an unknown code is rejected with a 400 "
        "that names it and suggests a replacement: "
        "10-Q -> IR, 20-F -> 10-K, Form 4 -> DIRS, DEF 14A proxy -> PSI "
        "(NOT the code spelled `DEF 14A`), 8-K -> no single code.\\n"
        "   These codes are BROADER than the form: `IR` is 92% 10-Q, the "
        "rest 6-K/424B3. To pin the exact form on filings_list, ALSO pass "
        "`search=\\"10-Q\\"` (titles carry the form name ~94% of the time). "
        "Filing rows carry `source_filing_type` — the source's "
        "own form label (\\"10-Q\\", \\"8-K\\", \\"4\\") — so CHECK IT to "
        "confirm the form. It is NULLABLE: "
        "when it is null the form is UNCONFIRMED, so say so rather "
        "than asserting one. Form 4 needs this: titles name the form only 9% "
        "of the time, and `DIRS` is only 88.6% Form 4 (8.9% is Form 3, an "
        "initial-ownership snapshot, NOT a transaction).\\n"
        "7. Ambiguity / scope: ask the user to disambiguate when a search "
        "returns multiple plausible matches. Refuse out-of-scope queries "
        "(stock prices, analyst consensus, sentiment) plainly — do not "
        "burn tool calls hunting.\\n\\n"
        "READ THESE RESOURCES BEFORE COMPLEX QUERIES:\\n"
        "  fr://guide/filing-types — all 30 codes (ESG, governance, M&A, "
        "dividends, transcripts).\\n"
        "  fr://guide/industry-classification — ISIC hierarchy + peer-query "
        "recipe.\\n"
        "  fr://guide/markdown-strategy — filings_markdown_retrieve fallback "
        "(values missing from the normalised financials).\\n\\n"
        "CANONICAL WORKFLOWS (one-liners; full recipes in the resources):\\n"
        "  which filings / companies mention X → filings_search (term + "
        "translations as separate queries, up to 5, + country/type/date "
        "filters) → filings_markdown_search(filing_id, term) on the hits → "
        "summarize\\n"
        "  named company → resolve → filings_list (type=…) → "
        "filings_markdown_retrieve → summarize\\n"
        "  named company → resolve → companies_financials_retrieve → if value missing, "
        "fr://guide/markdown-strategy\\n"
        "  industry/peer queries → fr://guide/industry-classification\\n\\n"
        "SLASH COMMANDS (prefer these over hand-assembled tool chains):\\n"
        "  /compare_financials_yoy — YoY deltas across two fiscal years\\n"
        "  /find_filing_section — pull a named section from a filing\\n"
        "  /summarize_recent_filings — dated briefing of recent filings"
    ),
    auth=auth_provider,
    # Multi-size icons let connector renderers pick the right resolution.
    # Claude.ai connector cards prefer the 192/512 PNG over the 32×32 favicon.
    #
    # IMPORTANT: advertise URLs from THIS server's own origin, not the CDN.
    # Three reasons:
    #   1. FastMCP's auto-generated /consent OAuth page renders this URL as
    #      the page logo. Our own CSP (img-src 'self' data:) blocks any
    #      cross-origin image, so a CDN URL silently breaks the consent
    #      page branding.
    #   2. Several MCP host UIs (incl. Claude.ai) prefer same-origin icons
    #      that match the connector's resource URI — cross-origin
    #      advertisements may silently fail to render.
    #   3. The /icon-*.png routes on this server already proxy + cache the
    #      same CDN bytes, so there's no asset cost — just URL hygiene.
    icons=[
        Icon(src=f"{MCP_BASE_URL.rstrip('/')}/icon.png", mimeType="image/png", sizes=["32x32"]),
        Icon(src=f"{MCP_BASE_URL.rstrip('/')}/icon-192.png", mimeType="image/png", sizes=["192x192"]),
        Icon(src=f"{MCP_BASE_URL.rstrip('/')}/icon-512.png", mimeType="image/png", sizes=["512x512"]),
    ],
)


# ---------------------------------------------------------------------------
# Recency middleware — inject the server's LIVE date into tool descriptions per session
# ---------------------------------------------------------------------------
class _RecencyMiddleware(Middleware):
    """Append the server's LIVE current date to every tool description on each
    tools/list, recomputed per session via _recency_date_note() (date.today() at
    request time). tools/list is produced by the FastMCP handler — unlike
    `initialize`, whose instructions the low-level session fixes at boot — so the
    edit reaches the wire and refreshes per session; a server running for weeks
    never serves a stale year. Tools are model_copy'd so the registry originals
    stay clean and the note never accumulates across calls."""

    async def on_list_tools(self, context, call_next):
        tools = await call_next(context)
        note = _recency_date_note()
        return [
            t.model_copy(update={"description": (t.description or "") + note})
            for t in tools
        ]


mcp.add_middleware(_RecencyMiddleware())


# ---------------------------------------------------------------------------
# Per-request context (token + user info), set by @auth_required
# ---------------------------------------------------------------------------
_current_token: ContextVar[str] = ContextVar("_current_token", default="")


_MAX_JOSE_HEADER_B64 = 4096


def _jose_header(token: str) -> Optional[dict]:
    """Decode the JOSE header of a JWT-shaped string. None if not a JWT.

    Size-capped: this runs on every tool call, so a multi-KB first segment
    is treated as opaque rather than paying base64+JSON decode cost (no real
    Cognito/FastMCP header comes anywhere near the cap).
    """
    parts = token.split(".")
    if len(parts) != 3 or len(parts[0]) > _MAX_JOSE_HEADER_B64:
        return None
    try:
        pad = "=" * (-len(parts[0]) % 4)
        header = _json.loads(base64.urlsafe_b64decode(parts[0] + pad))
    except Exception:
        return None
    return header if isinstance(header, dict) else None


def _jwt_fingerprint(token: str) -> str:
    """Safe diagnostic for a bearer credential — NEVER includes the token.

    Distinguishes the issue-#32 failure class (an HS256 proxy JWT without a
    `kid`) from a proper Cognito RS256 token in a single log field.
    """
    if not token:
        return "absent"
    header = _jose_header(token)
    if header is None:
        return f"opaque(len={len(token)})"
    alg = header.get("alg", "?")
    kid = "present" if header.get("kid") else "missing"
    return f"jwt(alg={alg} kid={kid})"


def _jwt_lacks_kid(token: str) -> bool:
    """True only for JWT-shaped tokens whose JOSE header has no `kid`.

    The upstream API accepts exclusively Cognito RS256 JWTs (kid required).
    A JWT without one is the FastMCP proxy's own HS256 token leaking through
    `get_access_token()`'s SDK-contextvar fallback (issue #32) — it would be
    rejected upstream with 403 "No kid provided". Opaque non-JWT strings
    (dev API keys, test tokens) are not this failure mode and pass.
    """
    header = _jose_header(token)
    return header is not None and not header.get("kid")


# ---------------------------------------------------------------------------
# Shared HTTP client — module-level for connection-pool reuse
# ---------------------------------------------------------------------------
async def _inject_correlation(request: httpx.Request) -> None:
    """Stamp the per-tool-call id so one value joins the MCP log line, the
    MCPToolEvent row, and the origin's request log.

    Host-scoped for the same reason `_inject_auth` is: this is our own diagnostic
    id and there is no reason to hand it to the CDN or any other host. Kept as a
    separate hook rather than folded into `_inject_auth`, whose whole contract is
    "auth only, host-scoped, fail closed" — mixing a diagnostic concern into a
    security-critical function is not worth the one line of wiring it saves.

    A hyphenated header name is mandatory: nginx drops headers containing
    underscores unless `underscores_in_headers` is on, which it is not.
    """
    call_id = current_call_id()
    if not call_id:
        return
    if request.url.host and request.url.host != _API_HOST:
        return
    request.headers.setdefault("X-Client-Request-Id", call_id)


async def _inject_auth(request: httpx.Request) -> None:
    """Add upstream auth header from `_current_token`. Format depends on whether
    the dev API-key bypass is active. Scoped to the FinancialFilings API host so a caller
    credential is never forwarded to the CDN or any other host the client touches."""
    token = _current_token.get()
    if not token:
        return
    if request.url.host and request.url.host != _API_HOST:
        return
    if DEV_MODE_API_KEY:
        request.headers.setdefault("X-API-Key", token)
        return
    # Fail closed (issue #32): never forward a credential the upstream is
    # guaranteed to reject. Raising here surfaces an actionable error instead
    # of an opaque upstream 403.
    if _jwt_lacks_kid(token):
        logger.error(
            "refusing to forward non-upstream credential to %s: %s",
            request.url.path,
            _jwt_fingerprint(token),
        )
        raise AuthenticationError(
            "Your session credentials could not be forwarded to the "
            "FinancialFilings API. Please disconnect and reconnect the "
            "FinancialFilings connector, then retry."
        )
    if "Authorization" not in request.headers:
        request.headers["Authorization"] = f"Bearer {token}"


# Limits are explicit to bound burst load against the upstream API (a single
# Claude session routinely fans out 5–10 parallel tool calls; at 10 instances the
# unbounded default lets us spike hundreds of TLS handshakes against
# api.financialreports.eu). Hoisted to a constant because the transport below
# needs the same values — see the warning there.
_API_LIMITS = httpx.Limits(
    max_connections=100,
    max_keepalive_connections=20,
    keepalive_expiry=30.0,
)

# ⚠️  http2= and limits= MUST be repeated here, not just on the AsyncClient.
# httpx's _init_transport() returns a caller-supplied transport verbatim and only
# uses its own http2/limits/verify kwargs to BUILD the default one. So passing
# transport= silently discards those client-level kwargs — which would drop the
# HTTP/2 multiplexing and the explicit pool bounds this comment block exists to
# guarantee.
#
# retries=2 covers connect-phase failures only (DNS, TCP, TLS) and never a
# request that reached the server, so it is safe for POST as well. Note it is
# invisible to the test suite: respx patches
# httpcore.AsyncConnectionPool.handle_async_request, which is the method that
# *contains* httpcore's retry loop, so a mocked ConnectError is seen exactly
# once. Prod-only hardening by construction — do not add a test asserting it.
_api_transport = httpx.AsyncHTTPTransport(
    retries=2,
    http2=True,
    limits=_API_LIMITS,
)

# A single AsyncClient per process. Connection pool + HTTP keep-alive are
# reused across all tool calls. Closed on shutdown via the FastAPI lifespan
# below. HTTP/2 multiplexes parallel calls over a single connection.
#
# The timeout is split rather than flat: a single 60 s budget meant an
# unreachable upstream burned the full 60 s per call before failing, while the
# read phase genuinely needs that long for large filing bodies.
# ---------------------------------------------------------------------------
# Account notices: the API's X-FR-Notice header becomes one extra text block
# ---------------------------------------------------------------------------
# The API sends one line (e.g. "80% of this month's free credits used, add a
# card: <link>") on the response that crosses a threshold. The model never sees
# response headers, so the notice middleware appends it to the tool result.
# A list in the ContextVar, mutated rather than re-set, so sub-requests run in
# copied contexts (asyncio.gather) still report back to the tool call.
_notices: ContextVar[Optional[list]] = ContextVar("_notices", default=None)
_MAX_NOTICE_CHARS = 400


async def _capture_notice(response: httpx.Response) -> None:
    note = (response.headers.get("x-fr-notice") or "").strip()
    sink = _notices.get()
    if note and sink is not None and note not in sink:
        sink.append(note[:_MAX_NOTICE_CHARS])


class _NoticeMiddleware(Middleware):
    """Append the API's account notices (X-FR-Notice) to a tool's result."""

    async def on_call_tool(self, context, call_next):
        token = _notices.set([])
        try:
            result = await call_next(context)
            notes = list(_notices.get() or [])
        finally:
            _notices.reset(token)
        if not notes:
            return result
        from fastmcp.tools.tool import ToolResult
        from mcp.types import TextContent

        return ToolResult(
            content=list(result.content or []) + [TextContent(type="text", text=" ".join(notes))],
            structured_content=result.structured_content,
            meta=result.meta,
        )


mcp.add_middleware(_NoticeMiddleware())


_api_client = httpx.AsyncClient(
    base_url=API_BASE_URL,
    timeout=httpx.Timeout(connect=5.0, read=60.0, write=10.0, pool=10.0),
    limits=_API_LIMITS,
    http2=True,
    transport=_api_transport,
    event_hooks={"request": [_inject_auth, _inject_correlation], "response": [_capture_notice]},
    headers={
        # Must start with "FinancialReports-MCP-Server" — the Django admin
        # dashboard filters APIRequestLog by this exact prefix.
        "User-Agent": f"FinancialReports-MCP-Server/{MCP_VERSION}",
    },
)

# ---------------------------------------------------------------------------
# Retrying transient upstream failures
# ---------------------------------------------------------------------------
# 502/503/504 and transport failures stay capped at ONE retry (e.g. a slow 10s
# query 503 retried once is already ~21s; a second retry would hit the 30s ALB
# backend timeout). Retryable 429s (burst_limit, search_busy, batch_busy,
# rate_limited) get bounded multi-retry within `_RETRY_429_BUDGET` (8s total
# sleep, well below the 30s ALB ceiling) with jitter so parallel callers do not
# stampede on the exact second boundary. Non-idempotent POSTs (webhooks,
# watchlist) remain unretried in POST_TOOL_TEMPLATE.
_RETRY_STATUSES = frozenset({502, 503, 504})
_RETRY_BACKOFF = 0.25
_RETRY_JITTER = 0.25
# DRF hands out Retry-After values up to ~47s on 60s burst windows and up to
# 1_209_600s (14 days) on quota errors. Anything past this cap risks hitting
# the 30s external ALB timeout or MCP client tool timeouts, so we skip retrying
# rather than clamping DRF burst windows (clamping a deterministic sliding
# window guarantees a second refused request).
_RETRY_AFTER_MAX = 8.0
_RETRY_5XX_AFTER_MAX = 2.0
_RETRY_429_MAX_RETRIES = 2
_RETRY_429_BUDGET = 8.0
# Hard wall-clock deadline for starting any retry attempt so queued semaphore
# waits + upstream RTTs + retry sleeps leave comfortable headroom under the
# 30s external ALB backend timeout (mcp-backend).
_RETRY_WALL_BUDGET = 14.0
# Batch-search 429s (`batch_busy`, USER_SLOTS concurrency cap) free in p50=10ms
# / p90=3.1s even when an older upstream emits Retry-After: 10 (the deadline
# constant), so short capped backoff clears collisions well under the budget.
_RETRY_BATCH_BUSY_MAX_RETRIES = 3
_BATCH_BUSY_BACKOFFS = (0.5, 1.5, 3.0)

# Per-caller in-process concurrency gate for filings_markdown_search_batch so
# parallel tool fan-outs hitting the same Cloud Run instance queue smoothly
# instead of tripping upstream USER_SLOTS with 429s. Acquired per HTTP attempt
# (released during retry sleeps) and refcounted/evicted on exit so idle callers
# never leak memory.
_BATCH_USER_CONCURRENCY = 2
_BATCH_USER_ACQUIRE_TIMEOUT = 6.0
_batch_user_gates: dict[str, list[Any]] = {}


def _batch_caller_key() -> str:
    tok = _current_token.get()
    if tok:
        return hashlib.sha256(tok.encode("utf-8")).hexdigest()[:24]
    return "anon"


@asynccontextmanager
async def _batch_user_slot() -> AsyncIterator[None]:
    """Pace same-replica parallel batch searches per caller without leaking state."""
    key = _batch_caller_key()
    entry = _batch_user_gates.get(key)
    if entry is None:
        entry = [asyncio.Semaphore(_BATCH_USER_CONCURRENCY), 0]
        _batch_user_gates[key] = entry
    entry[1] += 1
    sem: asyncio.Semaphore = entry[0]
    acquired = False
    try:
        try:
            async with asyncio.timeout(_BATCH_USER_ACQUIRE_TIMEOUT):
                await sem.acquire()
            acquired = True
        except TimeoutError:
            # Never turn a slow sibling batch into a local timeout failure:
            # fall through and let upstream decide.
            logger.warning(
                "batch semaphore acquire timed out after %.1fs; proceeding",
                _BATCH_USER_ACQUIRE_TIMEOUT,
            )
        yield
    finally:
        if acquired:
            sem.release()
        entry[1] -= 1
        if entry[1] <= 0 and _batch_user_gates.get(key) is entry:
            _batch_user_gates.pop(key, None)


async def _retry_sleep(seconds: float) -> None:
    """Backoff sleep. A seam so tests can neutralise it without real delays."""
    await asyncio.sleep(seconds)


def _retry_delay(
    status: int,
    body_text: str,
    retry_after: str,
    *,
    attempt: int = 0,
    remaining_budget: Optional[float] = None,
) -> Optional[float]:
    """Seconds to wait before the next retry, or None to fail immediately.

    5xx is narrowed to 502/503/504, capped at 1 retry (`attempt == 0`), and
    capped at `_RETRY_5XX_AFTER_MAX` (2.0s) so slow upstream 503s never breach
    the 30s external ALB backend timeout.

    For 429 the decision delegates to `_classify_upstream_429`:
    `quota_exhausted` / `spend_cap_daily` / `spend_ceiling_monthly` never retry.
    `batch_busy` uses short exponential backoff (up to 3 retries within the
    remaining budget) because in-flight batch slots clear in ~0.4-3s even when
    an older upstream advertises a static 10s deadline header. Other retryable
    429s (`burst_limit`, `search_busy`, `rate_limited`) honor numeric
    `Retry-After` up to the remaining budget (max 8s) with light jitter, up to
    2 retries.
    """
    if status == 429:
        budget = (
            _RETRY_AFTER_MAX
            if remaining_budget is None
            else min(_RETRY_AFTER_MAX, remaining_budget)
        )
        if budget < 0:
            return None
        kind = _classify_upstream_429(body_text)
        if kind in _NON_RETRYABLE_429:
            return None
        if kind == "batch_busy":
            if attempt >= _RETRY_BATCH_BUSY_MAX_RETRIES:
                return None
            base = _BATCH_BUSY_BACKOFFS[min(attempt, len(_BATCH_BUSY_BACKOFFS) - 1)]
            if retry_after:
                ra = float(int(retry_after))
                if 0 < ra <= base:
                    base = ra
            wait = base + random.uniform(0.0, _RETRY_JITTER)
            return wait if wait <= budget else None
        if attempt >= _RETRY_429_MAX_RETRIES:
            return None
        if retry_after:
            wait = float(int(retry_after))
            if wait > budget:
                return None
            # Add light jitter so parallel burst callers do not wake on the
            # exact same millisecond, while staying inside the wait budget.
            jitter = random.uniform(0.0, _RETRY_JITTER)
            return min(wait + jitter, budget)
        wait = _RETRY_BACKOFF * (attempt + 1) + random.uniform(0.0, _RETRY_JITTER)
        return wait if wait <= budget else None
    if status not in _RETRY_STATUSES or attempt >= 1:
        return None
    if status == 503 and _is_search_too_slow(body_text):
        return None  # the same heavy search would fail again, at the node's expense
    budget_5xx = (
        _RETRY_5XX_AFTER_MAX
        if remaining_budget is None
        else min(_RETRY_5XX_AFTER_MAX, remaining_budget)
    )
    if budget_5xx < 0:
        return None
    if retry_after:
        wait = float(int(retry_after))
        return wait if wait <= budget_5xx else None
    wait = _RETRY_BACKOFF + random.uniform(0.0, _RETRY_JITTER)
    return wait if wait <= budget_5xx else None


async def _api_get(url: str, **kwargs: Any) -> httpx.Response:
    """GET the upstream with bounded retries on transient failures and 429s.

    Retries by re-calling `.get()`, never by re-sending the same Request object.
    That matters: `_inject_auth` is a per-Request event hook, so a fresh Request
    re-runs the fail-closed credential guard with the current `_current_token`.
    Re-sending a built Request would skip the hook entirely.
    """
    deadline = time.monotonic() + _RETRY_WALL_BUDGET
    slept = 0.0
    attempt = 0
    while True:
        try:
            response = await _api_client.get(url, **kwargs)
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            if attempt > 0:
                raise
            logger.warning(
                "upstream GET transport error, retrying once: %s",
                exc.__class__.__name__,
            )
            await _retry_sleep(_RETRY_BACKOFF + random.uniform(0.0, _RETRY_JITTER))
            return await _api_client.get(url, **kwargs)

        remaining = min(_RETRY_429_BUDGET - slept, deadline - time.monotonic())
        delay = _retry_delay(
            response.status_code,
            response.text,
            _retry_after_seconds(response),
            attempt=attempt,
            remaining_budget=remaining,
        )
        if delay is None:
            return response
        attempt += 1
        slept += delay
        logger.warning(
            "upstream GET returned %s, retry %d after %.2fs",
            response.status_code,
            attempt,
            delay,
        )
        await _retry_sleep(delay)


async def _api_post(
    url: str,
    *,
    slot_ctx: Optional[Callable[[], Any]] = None,
    **kwargs: Any,
) -> httpx.Response:
    """POST the upstream with bounded retries on transient failures and 429s.

    The same policy and the same per-Request auth-hook reasoning as `_api_get`;
    see that docstring for why a retry re-calls the verb instead of re-sending a
    built Request. When `slot_ctx` is provided (e.g. `_batch_user_slot`), the
    slot is held ONLY around each HTTP attempt and released before sleeping so
    a retrying call never blocks queued siblings.

    ⚠ RETRYING A POST IS ONLY SAFE BECAUSE OF WHAT THIS PARTICULAR POST IS, AND
    THE JUSTIFICATION IS BILLING, NOT IDEMPOTENCE. `POST
    /filings/markdown/search/` is a POST solely because 50 filing ids and three
    queries do not fit in a query string -- it searches, creates nothing and
    mutates no FR state (the generator annotates it `readOnlyHint=True` for the
    same reason). So a repeated call cannot corrupt anything. What it COULD do is
    charge twice, and it does not: the endpoint bills per filing with a hit, and
    the once-per-day MCP markdown dedup keys on (user, filing) rather than on the
    endpoint or the request, so a retry over the same filing ids on the same day
    is free (web #5691). => Do not reach for this helper for a POST that writes,
    and do not assume the billing half carries to a non-MCP caller.
    """
    deadline = time.monotonic() + _RETRY_WALL_BUDGET
    slept = 0.0
    attempt = 0

    async def _do_post() -> httpx.Response:
        if slot_ctx is None:
            return await _api_client.post(url, **kwargs)
        async with slot_ctx():
            return await _api_client.post(url, **kwargs)

    while True:
        try:
            response = await _do_post()
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            if attempt > 0:
                raise
            logger.warning(
                "upstream POST transport error, retrying once: %s",
                exc.__class__.__name__,
            )
            await _retry_sleep(_RETRY_BACKOFF + random.uniform(0.0, _RETRY_JITTER))
            return await _do_post()

        remaining = min(_RETRY_429_BUDGET - slept, deadline - time.monotonic())
        delay = _retry_delay(
            response.status_code,
            response.text,
            _retry_after_seconds(response),
            attempt=attempt,
            remaining_budget=remaining,
        )
        if delay is None:
            return response
        attempt += 1
        slept += delay
        logger.warning(
            "upstream POST returned %s, retry %d after %.2fs",
            response.status_code,
            attempt,
            delay,
        )
        await _retry_sleep(delay)


@asynccontextmanager
async def _api_stream_get(url: str, **kwargs: Any) -> AsyncIterator[httpx.Response]:
    """Streaming GET with bounded retries on pre-body transient failures and 429s.

    The retry decision is made on the status line, before any body byte is
    consumed. A mid-body failure must NEVER be retried: re-streaming could
    re-download up to _MAX_FILING_BYTES. The `handed_off` flag is what enforces
    that: once the response is yielded to the caller, a timeout raised inside
    the caller's own `aiter_bytes()` loop surfaces here, and re-raising is the
    only correct response.

    Classifying a 429 needs the body, so it is read here -- BOUNDED, because an
    unbounded `aread()` happens before any caller-side budget exists and a
    concurrent caller buffers one body per in-flight request.

    The bounded read CONSUMES the stream, unlike the `aread()` it replaced,
    which cached. So a 429 that will NOT be retried can no longer be yielded:
    the caller's `aread()`/`.text` would raise `StreamConsumed`, and
    `quota_exhausted` is non-retryable. Such a 429 is raised HERE instead, from
    the buffered prefix, which is what the caller would have done with it anyway
    (#104: an upstream failure must stay an error, never a successful string).
    """
    deadline = time.monotonic() + _RETRY_WALL_BUDGET
    slept = 0.0
    attempt = 0
    while True:
        delay: Optional[float] = None
        handed_off = False
        try:
            async with _api_client.stream("GET", url, **kwargs) as response:
                body_text = ""
                if response.status_code == 429:
                    chunks = bytearray()
                    async for _c in response.aiter_bytes():
                        chunks.extend(_c[: _MAX_ERROR_BODY - len(chunks)])
                        if len(chunks) >= _MAX_ERROR_BODY:
                            break
                    body_text = bytes(chunks).decode("utf-8", errors="replace")
                remaining = min(_RETRY_429_BUDGET - slept, deadline - time.monotonic())
                delay = _retry_delay(
                    response.status_code,
                    body_text,
                    _retry_after_seconds(response),
                    attempt=attempt,
                    remaining_budget=remaining,
                )
                if delay is None:
                    if response.status_code == 429:
                        _raise_upstream_text_error(response, body_text)
                    handed_off = True
                    yield response
                    return
                attempt += 1
                slept += delay
                logger.warning(
                    "upstream stream returned %s, retry %d after %.2fs",
                    response.status_code,
                    attempt,
                    delay,
                )
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            if handed_off or attempt > 0:
                raise
            logger.warning(
                "upstream stream transport error, retrying once: %s",
                exc.__class__.__name__,
            )
            await _retry_sleep(_RETRY_BACKOFF + random.uniform(0.0, _RETRY_JITTER))
            async with _api_client.stream("GET", url, **kwargs) as response:
                yield response
            return

        await _retry_sleep(delay)


def _auth_error(msg: str) -> str:
    """Error message returned when authentication fails."""
    record_tool_error("AuthenticationError", msg)
    return f"⚠️ **Authentication required.** {msg}"


_RECONNECT_MSG = (
    "Your session could not be linked to upstream credentials. Please "
    "disconnect and reconnect the FinancialFilings connector, then retry."
)


async def _resolve_upstream_access_token(presented: str) -> Optional[Any]:
    """Re-run the OAuth proxy's token swap (issue #32, fastmcp #1863).

    Under Streamable HTTP, fastmcp's `get_access_token()` can fall back to
    the SDK contextvar and hand us the FastMCP HS256 *reference* token
    instead of the swapped upstream Cognito token — which the upstream API
    rejects with 403 ("No kid provided"). `OAuthProxy.load_access_token()`
    is the canonical swap (verify our JWT → JTI mapping → stored upstream
    token → upstream verification); re-running it here recovers the token
    the upstream actually accepts. Returns the swapped AccessToken, or None
    when the session can't be linked (expired/lost upstream token) — the
    caller fails closed with a reconnect hint.

    Known fastmcp dependency (verified on 2.13.3): the swapped AccessToken's
    `claims` are stripped to {sub, username, cognito:groups} by
    AWSCognitoTokenVerifier, so the downstream client_id binding check passes
    only via the `AccessToken.client_id` ATTRIBUTE, which JWTVerifier
    populates from the Cognito token's raw `client_id` claim and the Cognito
    verifier forwards. If a fastmcp upgrade changes that claim handling, the
    re-swap recovery would start failing with "Invalid client_id" — re-verify
    this chain on any fastmcp bump (the unit stubs can't catch it).
    """
    if auth_provider is None:
        return None
    try:
        swapped = await auth_provider.load_access_token(presented)
    except Exception:
        logger.warning("upstream token re-swap raised", exc_info=True)
        return None
    if swapped is None:
        logger.warning(
            "upstream token re-swap failed: %s could not be linked to a "
            "stored upstream token",
            _jwt_fingerprint(presented),
        )
        return None
    token = getattr(swapped, "token", None)
    if not token or _jwt_lacks_kid(token):
        logger.warning(
            "upstream token re-swap returned a non-forwardable credential: %s",
            _jwt_fingerprint(token or ""),
        )
        return None
    logger.info(
        "recovered upstream token via proxy re-swap (issue #32): %s -> %s",
        _jwt_fingerprint(presented),
        _jwt_fingerprint(token),
    )
    return swapped


def subscription_required(
    func: Callable[..., Awaitable[str]],
) -> Callable[..., Awaitable[str]]:
    """Auth decorator: validates the Cognito JWT and sets the per-request
    token contextvar. Any authenticated FinancialFilings account has full
    access — no subscription check.
    """

    @wraps(func)
    async def wrapper(*args: Any, **kwargs: Any) -> str:
        # DEV-ONLY bypass: when DEV_MODE_API_KEY is set, skip JWT validation
        # entirely and forward the personal API key to the backend. The prod
        # hostname guard at module import time prevents this from ever being
        # active in production.
        if DEV_MODE_API_KEY:
            token_reset = _current_token.set(DEV_MODE_API_KEY)
            try:
                return await func(*args, **kwargs)
            finally:
                _current_token.reset(token_reset)

        try:
            access_token = get_access_token()
        except Exception as exc:
            logger.warning("get_access_token raised: %s", exc)
            return _auth_error("Could not retrieve access token.")

        if access_token is None:
            return _auth_error("No access token provided.")

        # Issue #32: if the SDK fallback handed us the FastMCP reference
        # token (JWT without kid), re-run the proxy swap to recover the
        # upstream Cognito token; fail closed if the session can't be linked.
        presented = getattr(access_token, "token", None)
        if presented and _jwt_lacks_kid(presented):
            access_token = await _resolve_upstream_access_token(presented)
            if access_token is None:
                return _auth_error(_RECONNECT_MSG)

        claims = getattr(access_token, "claims", {}) or {}
        sub = claims.get("sub")
        raw_token = getattr(access_token, "token", None)

        if not sub or not raw_token:
            logger.warning("missing sub or token on access_token")
            return _auth_error("Invalid token.")

        # Defense in depth against cross-app-client token replay.
        #
        # MCP 2025-11-25 §Authorization mandates: "MCP servers MUST validate
        # that access tokens were issued specifically for them as the
        # intended audience". For Cognito access tokens this means checking
        # both:
        #   - `client_id` claim matches our Cognito app (so a token minted
        #     for a *different* app client in the same user pool can't be
        #     replayed against this server), AND
        #   - `aud` claim, when present, is either our `client_id` (Cognito's
        #     default audience) or our canonical resource URI (the form
        #     reviewers expect per RFC 8707, future-proofing for when we
        #     migrate to a Cognito Resource Server identifier).
        #
        # FastMCP's AWSCognitoProvider doesn't enforce either binding, so we
        # fail closed here.
        token_client_id = claims.get("client_id") or getattr(
            access_token, "client_id", None
        )
        if token_client_id != COGNITO_CLIENT_ID:
            logger.warning(
                "rejecting token: client_id=%r expected=%r sub=%s",
                token_client_id,
                COGNITO_CLIENT_ID,
                sub[:8],
            )
            return _auth_error("Invalid client_id.")

        canonical_resource = f"{MCP_BASE_URL.rstrip('/')}/mcp"
        accepted_audiences = {COGNITO_CLIENT_ID, canonical_resource, MCP_BASE_URL.rstrip("/")}
        aud_claim = claims.get("aud")
        if aud_claim is not None:
            aud_values = aud_claim if isinstance(aud_claim, list) else [aud_claim]
            if not any(a in accepted_audiences for a in aud_values):
                logger.warning(
                    "rejecting token: aud=%r not in %r sub=%s",
                    aud_claim,
                    accepted_audiences,
                    sub[:8],
                )
                return _auth_error("Invalid audience.")

        token_reset = _current_token.set(raw_token)
        try:
            return await func(*args, **kwargs)
        finally:
            _current_token.reset(token_reset)

    return wrapper


def _require_auth_context() -> None:
    if not _current_token.get():
        logger.error("tool wrapper called without a token in context")
        raise RuntimeError("Authentication required.")


class AuthenticationError(RuntimeError):
    """Raised by structured tools when authentication fails."""


class UpstreamWindowIgnored(RuntimeError):
    """Upstream returned more than a window's worth of bytes for a windowed GET.

    Raised rather than truncated: a silently short buffer would be reported to
    the model as a complete window.
    """


class UpstreamHTTPError(ToolError, RuntimeError):
    """Raised when the upstream FinancialFilings API rejects a tool call.

    Subclasses FastMCP's ``ToolError`` (a ``FastMCPError``) so ``ToolManager``
    re-raises it directly instead of logging a full ERROR traceback on every
    expected client 4xx/429 response. Also subclasses ``RuntimeError`` for
    backwards compatibility with direct callers and tests.

    Carries machine-readable context for the analytics middleware
    (`upstream_status`, `request_id`, `error_kind`) and an actionable message
    for the LLM client. The upstream response body is logged server-side only -
    it never reaches the client.
    """

    def __init__(
        self,
        message: str,
        *,
        upstream_status: Optional[int] = None,
        request_id: Optional[str] = None,
        error_kind: str = "unknown",
        _logged: bool = False,
    ) -> None:
        super().__init__(message)
        self.upstream_status = upstream_status
        self.request_id = request_id
        # Stable enum-ish string so analytics can GROUP BY failure class
        # without re-parsing the human message. Values:
        #   "missing_profile"       - Cognito sub has no matching FR UserProfile
        #   "expired_token"         - upstream said the token expired (or HTTP 401)
        #   "invalid_credentials"   - any other 401/403
        #   "quota_exhausted"       - 429, plan allowance spent for the period
        #   "spend_cap_daily"       - 429, PAYG daily spend cap
        #   "spend_ceiling_monthly" - 429, PAYG monthly self-serve ceiling
        #   "burst_limit"           - 429, too many requests per minute
        #   "rate_limited"          - 429 we could not classify (retry advice)
        #   "search_too_slow"       - 503, a full-text search too heavy to answer in time
        #   "transient"             - HTTP 5xx
        #   "unknown"               - anything else
        self.error_kind = error_kind
        self._logged = _logged


# Upstream `detail` strings we discriminate on. Source of truth:
# financialreports `users/authentication.py`. Match case-insensitive substring
# so wording tweaks upstream don't silently flip us back to the wrong hint.
_PROFILE_MISSING_MARKER = "user profile not found"
_TOKEN_EXPIRED_MARKER = "token has expired"


def _parse_upstream_json(body_text: str) -> Optional[dict]:
    """Best-effort JSON-object parse of an upstream error body. Never raises."""
    try:
        payload = _json.loads(body_text)
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


def _classify_upstream_403(body_text: str) -> str:
    """Map a raw 403 response body to a stable `error_kind` token.

    Parsing is intentionally defensive: malformed JSON, empty bodies, and
    unexpected shapes all fall through to `"invalid_credentials"`. The
    upstream's `detail` field is the only thing inspected — never headers,
    never anything that could carry a credential.
    """
    detail = ""
    payload = _parse_upstream_json(body_text)
    if payload is not None:
        raw = payload.get("detail", "") or ""
        if isinstance(raw, str):
            detail = raw
    detail_lower = detail.lower()
    if _PROFILE_MISSING_MARKER in detail_lower:
        return "missing_profile"
    if _TOKEN_EXPIRED_MARKER in detail_lower:
        return "expired_token"
    # Plan gating is not a credentials problem: "disconnect and reconnect"
    # sends the user round a loop that cannot help (#132). The monolith tags
    # these 403s with `type` (web#4140); `detail` is unchanged there, which is
    # why the substring markers above still run first. Allowlist, not
    # "any type": a credential tag (authentication_required, invalid_api_key)
    # carries an X-API-Key resolution that means nothing to an OAuth user, and
    # a tag added later must not be read as plan gating by default.
    raw_type = payload.get("type") if payload is not None else None
    if isinstance(raw_type, str) and raw_type in _PLAN_403_TYPES:
        return "plan_restricted"
    return "invalid_credentials"


_PLAN_403_TYPES = frozenset(
    {
        "plan_level_insufficient",
        "webhooks_not_in_plan",
        "mcp_only_account",
        "endpoint_not_in_plan",
        "api_root_not_available",
    }
)


# Upstream 429 discriminator. Source of truth: financialreports
# `users/exceptions.py` — DRF's exception handler REPLACES the whole response
# body and stamps exactly one of these four `type` values.
#
# Keyed on `type`, never on `detail`: on paid tiers the quota case carries DRF's
# generic "Request was throttled. Expected available in N seconds." — byte-
# identical to the burst case — so substring matching cannot separate them.
_RATE_LIMIT_KINDS = {
    "quota_limit_exceeded": "quota_exhausted",
    "daily_spend_cap_reached": "spend_cap_daily",
    "monthly_spend_ceiling_reached": "spend_ceiling_monthly",
    "burst_limit_exceeded": "burst_limit",
    # GET /filings/search/ only (web cross_search.SearchBusy): the in-flight
    # search cap, not an account limit. Retryable, Retry-After 2, never billed.
    "search_busy": "search_busy",
    # POST /filings/markdown/search/ (web markdown_batch._busy): per-owner or
    # global concurrency slot cap, not an account limit. Retryable, never billed.
    "batch_busy": "batch_busy",
}

# The 429s that retrying cannot fix within the current period. These get the
# upstream's own remediation copy instead of "wait a moment and retry".
_NON_RETRYABLE_429 = frozenset(
    {"quota_exhausted", "spend_cap_daily", "spend_ceiling_monthly"}
)

# Client-facing cap for forwarded upstream copy. Larger than MAX_ERROR_DETAIL
# (the analytics column budget) because the free-tier quota sentence plus its
# absolute payg_url runs ~250 chars and must survive intact.
_MAX_UPSTREAM_COPY = 400


# `type` as it appears in a body too truncated to parse. Anchored on the key so a
# `detail` sentence quoting one of these tokens cannot be read as the type itself.
_429_TYPE_IN_PREFIX_RE = re.compile(r'"type"\s*:\s*"([A-Za-z0-9_]+)"')


def _429_type_from_prefix(body_text: str) -> str:
    """`error_kind` from a 429 body that did not parse as a JSON object.

    `_api_stream_get` caps its classification read at `_MAX_ERROR_BODY`, so a
    capped valid document reaches the classifier as a PREFIX — syntactically
    malformed, semantically intact. Inheriting the malformed-body fallback would
    route an account-wide quota error to retry advice that cannot work, for the
    error class that is ~90% of all upstream failures.

    An unrecognised prefix still falls through to `rate_limited`: this recovers a
    discriminator that is present, it does not guess one that is absent.

    ⚠ A body can also be unparseable because something WRAPPED or replaced it — a
    proxy error page that echoes our JSON inside HTML. That is not a prefix, and
    reading one of our four `type` tokens out of it would hand a burst-limited
    caller "your allowance is gone until next month": the exact direction
    `_classify_upstream_429`'s asymmetry exists to prevent. The first version of
    this helper did that (SPECHT r8). So the body must LOOK like the start of a
    JSON object — the upstream's DRF handler replaces a 429 body wholesale with
    one, so a capped one always does, and a substituted page does not.

    Keyed on the body's own shape rather than on a `truncated` flag threaded down
    from the read: the flag is more precise, but it would have to be passed
    correctly at every bounded read — `_api_stream_get`'s AND the batch worker's
    error read — through `_retry_delay` and `_classify_upstream_error`, and a site
    that forgot it would silently reinstate the bug this helper was added to fix.
    This test cannot be forgotten at a call site, and it fails toward retry advice.
    """
    if not body_text.lstrip().startswith("{"):
        return "rate_limited"
    match = _429_TYPE_IN_PREFIX_RE.search(body_text)
    if match is None:
        return "rate_limited"
    return _RATE_LIMIT_KINDS.get(match.group(1), "rate_limited")


def _classify_upstream_429(body_text: str) -> str:
    """Map a raw 429 body to a stable `error_kind` token.

    Unrecognized and empty bodies fall through to `"rate_limited"`, which renders
    as retry advice. That asymmetry is deliberate: telling a burst-limited caller
    their allowance is gone until next month is a far worse failure than telling a
    quota-exhausted caller to retry, and a `type` the monolith adds later must not
    be read as quota.

    "Malformed" used to be in that list and no longer is: a body capped mid-JSON by
    `_api_stream_get` is malformed but semantically intact, and `_429_type_from_prefix`
    reads it rather than discarding it. A malformed body that is NOT a JSON prefix
    still falls through here.
    """
    payload = _parse_upstream_json(body_text)
    if payload is None:
        return _429_type_from_prefix(body_text)
    raw_type = payload.get("type")
    if isinstance(raw_type, str):
        return _RATE_LIMIT_KINDS.get(raw_type, "rate_limited")
    # Legacy web markdown_batch._busy returned {"detail": "...batch search...", "scope": "user"|"global"}
    # without a `type` key; recognise it so retries work before and after web deploys.
    if (
        payload.get("scope") in ("user", "global")
        and "batch search" in str(payload.get("detail") or "").lower()
    ):
        return "batch_busy"
    return "rate_limited"


def _upstream_429_copy(body_text: str) -> str:
    """The upstream's own remediation sentence for a non-retryable 429.

    Prefers `message` + `resolution` over `detail`: on paid tiers `detail` is
    DRF's generic throttle string, while `message`/`resolution` always carry the
    real copy. Forwarded rather than reconstructed here because the amounts, the
    requests-vs-credits unit, the period wording and the absolute `payg_url` are
    all runtime/env-dependent in the monolith — the URL is absolute
    *specifically* so it survives this proxy.

    Upstream text is untrusted input: redact credential-shaped substrings and
    cap the length before any of it reaches the model's context.
    """
    payload = _parse_upstream_json(body_text)
    if payload is None:
        return ""
    parts = [payload.get("message"), payload.get("resolution")]
    text = " ".join(p.strip() for p in parts if isinstance(p, str) and p.strip())
    if not text:
        raw = payload.get("detail")
        text = raw.strip() if isinstance(raw, str) else ""
    return sanitize_error_detail(text, max_len=_MAX_UPSTREAM_COPY) if text else ""


# How much of an upstream error body is read (#135 review). It used to be 1,000
# chars sliced BEFORE the JSON parse, so a 400 listing many invalid codes became
# invalid JSON and the model got the generic hint instead of did_you_mean. Only
# parsing sees this much; the client copy and the log line keep their own caps.
_MAX_ERROR_BODY = 32_000

# An unbroken 24+ run mixing letters and digits: the shape of an opaque API key
# or secret. sanitize_error_detail only knows JWT and Bearer shapes; the 4xx copy
# can echo a caller's argument, so redact this too (#135 review). Filing codes,
# snake_case line-item codes and `types=IR`-style suggestions never match.
_OPAQUE_4XX_RE = re.compile("[A-Za-z0-9_-]{24,}")
# Known SHORT credential shapes the 24+ rule misses: AWS access-key IDs are 20
# chars. Named formats only; lowering the general threshold would eat real
# identifiers. Best-effort by design; closed-grammar validation per key is #124.
_SHORT_KEY_RE = re.compile("(AKIA|ASIA|AIDA|AROA)[A-Z0-9]{16}")


def _redact_opaque(text: str) -> str:
    def repl(m):
        run = m.group(0)
        mixed = any(c.isalpha() for c in run) and any(c.isdigit() for c in run)
        return "<redacted-token>" if mixed else run

    return _SHORT_KEY_RE.sub("<redacted-token>", _OPAQUE_4XX_RE.sub(repl, text))


# The API's max_page_size on every paginated endpoint (web
# filings/api_pagination.py MultiRangePagination, companies/search.py). The
# tool templates clamp to it before the request (#132).
_MAX_PAGE_SIZE = 100

# Client-facing caps for a forwarded 4xx body (#132). Per part, so a long field
# message cannot push `did_you_mean` (the actionable half) out of the window.
_MAX_4XX_PART = 280
_MAX_UPSTREAM_4XX_COPY = 800

# Keys of a 4xx body that are metadata or are rendered separately, never an
# argument's error message. `type` is special-cased below: on a 403/429 or
# web#4189's page_size 400 it is a snake_case TAG, but on /filings/ it holds the
# `type=` PARAM's own error message (web#4185 names its tag `error_type` for
# exactly that reason).
_4XX_NON_FIELD_KEYS = frozenset(
    {
        "detail",
        "resolution",
        "did_you_mean",
        "error_type",
        "invalid_codes",
        "valid_codes_url",
        "upgrade_url",
        "max_page_size",
        "max_offset",
        "message",
        "error",
        "code",
        "status_code",
        "retry_after_seconds",
        "scope",
    }
)
_TAG_RE = re.compile("^[a-z][a-z0-9_]*$")


def _flatten_error_value(value: Any, depth: int = 0) -> str:
    """DRF error values are a str, a list of str, or a nested dict of those."""
    if depth > 3:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, list):
        items = (_flatten_error_value(v, depth + 1) for v in value[:10])
        return "; ".join(i for i in items if i)
    if isinstance(value, dict):
        items = (
            f"{k}: {_flatten_error_value(v, depth + 1)}"
            for k, v in list(value.items())[:10]
        )
        return "; ".join(i for i in items if not i.endswith(": "))
    return ""


def _did_you_mean_text(value: Any) -> str:
    """Render web#4185/#4139's `did_you_mean` ({bad: [fragments]}) for a model."""
    if not isinstance(value, dict):
        return ""
    rows = []
    for bad, fixes in list(value.items())[:10]:
        if isinstance(fixes, str):
            fixes = [fixes]
        if not isinstance(fixes, list):
            continue
        fixes = [f for f in fixes if isinstance(f, str) and f]
        if fixes:
            rows.append(f"{bad} -> " + " or ".join(fixes))
    return "Did you mean: " + "; ".join(rows) + "." if rows else ""


def _upstream_4xx_copy(body_text: str) -> str:
    """What the API said about a rejected request, for the model (#132).

    Every 400 used to reach the model as "check the arguments" although the REST
    body already named the bad argument; prod repeated identical failing calls
    because the model never saw why. Forwarded, not reconstructed, so REST and
    MCP stay equal and the suggestions live in one place (the monolith).

    Untrusted input: credential-shaped substrings are redacted and every part is
    capped. A body that is not a JSON object (an HTML error page, say) forwards
    nothing — it is not argument guidance.
    """
    payload = _parse_upstream_json(body_text)
    if payload is None:
        return ""

    def cap(text: str) -> str:
        # Redact BEFORE truncating: a cut can shorten a key below the
        # redaction threshold and leak its prefix (#135 review).
        text = _redact_opaque(" ".join(text.split()))
        return text if len(text) <= _MAX_4XX_PART else text[: _MAX_4XX_PART - 1] + "…"

    fields = []
    for key, value in payload.items():
        if key in _4XX_NON_FIELD_KEYS:
            continue
        if key == "type" and isinstance(value, str) and _TAG_RE.match(value):
            continue
        text = _flatten_error_value(value)
        if text:
            fields.append(cap(f"{key}: {text}"))
    head = fields[:5]
    detail = payload.get("detail")
    if not head and isinstance(detail, str) and detail.strip():
        head.append(cap(detail))
    # The remedy (resolution, did_you_mean, plans link) is what lets the model
    # fix the call, so it is budgeted FIRST and field prose gets what is left
    # (#135 review: three long field errors used to push the suggestion out).
    tail = []
    resolution = payload.get("resolution")
    if isinstance(resolution, str) and resolution.strip():
        tail.append(cap(resolution))
    suggestion = _did_you_mean_text(payload.get("did_you_mean"))
    if suggestion:
        tail.append(cap(suggestion))
    upgrade = payload.get("upgrade_url")
    if isinstance(upgrade, str) and upgrade.startswith("https://"):
        if upgrade not in " ".join(head + tail):
            tail.append(cap(f"Plans: {upgrade}"))
    budget = _MAX_UPSTREAM_4XX_COPY - len(" ".join(tail)) - 1
    parts = []
    for part in head:
        room = budget - len(" ".join(parts + [part]))
        if room >= 0:
            parts.append(part)
            continue
        short = part[: len(part) + room - 1]
        if len(short) >= 40:  # keep the field name and some of the reason
            parts.append(short + "…")
        break
    text = _redact_opaque(" ".join(parts + tail))
    return sanitize_error_detail(text, max_len=_MAX_UPSTREAM_4XX_COPY) if text else ""


def _history_window_copy(body_text: str) -> str:
    """Cutoff plus the API's explanation for an out-of-window 404, or ""."""
    payload = _parse_upstream_json(body_text) or {}
    window = payload.get("history_window")
    if not isinstance(window, dict):
        return ""
    parts = []
    cutoff = window.get("cutoff")
    if isinstance(cutoff, str) and cutoff.strip():
        days = window.get("max_history_days")
        span = (
            f" (a rolling {days}-day window)"
            if isinstance(days, int) and not isinstance(days, bool) and days > 0
            else ""
        )
        parts.append(
            f"Only filings released on or after {cutoff.strip()[:10]} are "
            f"retrievable on this plan{span}."
        )
    detail = window.get("detail") or payload.get("detail")
    if isinstance(detail, str) and detail.strip():
        parts.append(f"The API said: {' '.join(detail.split())}")
    text = " ".join(parts)
    return sanitize_error_detail(text, max_len=_MAX_UPSTREAM_4XX_COPY) if text else ""


def _upstream_402_copy(body_text: str) -> str:
    """Billing remediation copy for an HTTP 402 Payment Required response.

    Budgets complete `https://` billing links FIRST so a long message never
    cuts a clickable link in half, and applies `_redact_opaque` to prose
    before truncating so credential-shaped substrings cannot leak (SPECHT r1).
    """
    payload = _parse_upstream_json(body_text)
    if payload is None:
        return ""
    urls = []
    for url_key in ("dashboard_url", "upgrade_url", "payg_url"):
        u = payload.get(url_key)
        if isinstance(u, str):
            u = u.strip()
            if u.startswith("https://") and u not in urls:
                urls.append(u)
    raw_parts = [
        payload.get("message") or payload.get("detail"),
        payload.get("resolution"),
    ]
    prose = _redact_opaque(
        " ".join(" ".join(p.split()) for p in raw_parts if isinstance(p, str) and p.strip())
    )
    kept_urls: list[str] = []
    url_len = 0
    for u in urls:
        needed = len(u) + (1 if kept_urls else 0)
        if url_len + needed <= _MAX_UPSTREAM_COPY:
            kept_urls.append(u)
            url_len += needed
    # Remove reserved URLs from prose before budgeting/truncating so an embedded
    # copy is neither duplicated nor sliced off when prose exceeds the cap (SPECHT r2).
    for u in kept_urls:
        if u in prose:
            prose = " ".join(prose.replace(u, "").split())
    url_suffix = " ".join(kept_urls)
    if prose:
        budget = _MAX_UPSTREAM_COPY - (len(url_suffix) + 1 if url_suffix else 0)
        if budget <= 0:
            prose = ""
        elif len(prose) > budget:
            prose = prose[: max(0, budget - 3)].rstrip() + "..." if budget > 3 else ""
    combined = " ".join(p for p in (prose, url_suffix) if p)
    return sanitize_error_detail(combined, max_len=_MAX_UPSTREAM_COPY) if combined else ""


def _upstream_copy(status: int, body_text: str) -> str:
    """The upstream's own words to forward for this status, or ""."""
    if status == 429:
        return _upstream_429_copy(body_text)
    if status == 402:
        return _upstream_402_copy(body_text)
    if status == 404 and _classify_upstream_404(body_text) == "history_window":
        return _history_window_copy(body_text)
    if status == 401 or status >= 500 or status < 400:
        return ""
    return _upstream_4xx_copy(body_text)


def _retry_after_seconds(response: httpx.Response) -> str:
    """`Retry-After` when it is the integer-seconds form DRF emits (#40 §5).

    RFC 9110 also permits an HTTP-date, which the monolith never produces.
    Dropping anything non-numeric is safer than interpolating a date into a
    sentence that reads as a number of seconds.
    """
    raw = (response.headers.get("retry-after") or "").strip()
    return raw if raw.isdigit() else ""


def _classify_upstream_error(status: int, body_text: str) -> str:
    """Compute the `error_kind` for any non-2xx upstream response."""
    if status == 402:
        return "payment_required"
    if status == 403:
        return _classify_upstream_403(body_text)
    if status == 401:
        return "expired_token"
    if status == 429:
        return _classify_upstream_429(body_text)
    if status == 503 and _is_search_too_slow(body_text):
        return "search_too_slow"
    if status >= 500:
        return "transient"
    if status == 404:
        return _classify_upstream_404(body_text)
    return "unknown"


def _is_search_too_slow(body_text: str) -> bool:
    """A 503 from GET /filings/search/ (web cross_search.SearchTooSlow): the
    search's filters and matches make it too heavy to answer in time. Not
    transient: the same search fails the same way, so it is not retried."""
    payload = _parse_upstream_json(body_text) or {}
    return payload.get("type") == "search_too_slow"


def _classify_upstream_404(body_text: str) -> str:
    """Markdown 404s say WHY there is no text (web MarkdownNotFound).

    A conversion still queued is retryable and is not a missing filing; telling
    the model "does not exist" made it give up on a filing that would have been
    readable minutes later (#135 review). A FAILED conversion is distinguished
    from not_scheduled (#190) so models are never told it may appear later. A
    body carrying `history_window` is an existing filing outside the plan's
    history window (#149). Any other 404 stays "unknown".
    """
    payload = _parse_upstream_json(body_text) or {}
    if isinstance(payload.get("history_window"), dict):
        # The filing exists but is older than the account's plan window (#149).
        return "history_window"
    reason = payload.get("reason")
    if reason == "not_processed":
        if str(payload.get("processing_status") or "").upper() == "FAILED":
            return "markdown_failed"
        if payload.get("retryable") is True:
            return "markdown_pending"
        return "markdown_not_scheduled"
    if reason == "no_narrative_content":
        return "markdown_no_content"
    if reason == "content_missing":
        return "markdown_content_missing"
    return "unknown"


# Expected markdown-unavailability 404 kinds that return a structured non-error
# string (isError: false) while logging status="ok", has_data=False,
# upstream_status=404, error_kind=<kind>. Excludes `history_window` (plan gate)
# and `unknown` (missing filing ID), which stay loud UpstreamHTTPError (#241).
_MARKDOWN_MISS_KINDS = frozenset(
    {
        "markdown_pending",
        "markdown_failed",
        "markdown_not_scheduled",
        "markdown_no_content",
        "markdown_content_missing",
    }
)


def _markdown_unavailable_result(
    response: httpx.Response,
    body_text: str,
    *,
    filing_id: int,
) -> Optional[str]:
    """Return a non-error status message for expected markdown-unavailable 404s, or None."""
    if response.status_code != 404:
        return None
    kind = _classify_upstream_404(body_text)
    if kind not in _MARKDOWN_MISS_KINDS:
        return None
    record_expected_miss(404, kind, request_id=_upstream_request_id(response))
    hint = _upstream_hint(404, kind, retry_after=_retry_after_seconds(response))
    return f"Markdown unavailable for filing {filing_id} (status: {kind}): {hint}"


# Response headers we will accept as an upstream request identifier, in order of
# preference. `x-request-id` is first so this stays correct if the monolith ever
# starts emitting one — but it does not today, which is why
# MCPToolEvent.upstream_request_id sat at 0 of 31,445 rows despite the MCP having
# sent it all along. Nothing was being sent because nothing was being received.
#
# `cf-ray` is Cloudflare's per-request edge id. It is present on 100% of upstream
# responses AND already captured in the origin's nginx access log
# (log_format ... ray=$http_cf_ray), so it joins an MCPToolEvent row to an origin
# request line with no upstream change and no migration — the column is 128 chars
# and its whole ingest pipeline is already shipped and idle.
#
# Caveat worth knowing: this is a grep-join against nginx logs, not a SQL join,
# and CDN-cached responses never reach origin (so there is no origin line — but in
# that case there was nothing to correlate to either).
_REQUEST_ID_HEADERS = ("x-request-id", "cf-ray")


def _upstream_request_id(response: httpx.Response) -> Optional[str]:
    """First usable per-request identifier from an upstream response."""
    for header in _REQUEST_ID_HEADERS:
        value = (response.headers.get(header) or "").strip()
        if value:
            return value
    return None


def _upstream_hint(
    status: int,
    error_kind: str = "unknown",
    *,
    upstream_copy: str = "",
    retry_after: str = "",
) -> str:
    if status in (401, 403) and error_kind != "plan_restricted":
        if error_kind == "missing_profile":
            # Reconnecting won't help — the Cognito identity has no matching
            # FR UserProfile. Tell the LLM to surface the actual remediation.
            return (
                "Your FinancialFilings account isn't linked to the identity "
                "you signed in with. Create a free account at "
                f"{SIGNUP_URL} using the same email you "
                "used to sign in, or contact support@financialreports.eu if "
                "you already have one."
            )
        if error_kind == "expired_token":
            return (
                "Your session has expired. Please disconnect and reconnect "
                "the FinancialFilings connector."
            )
        return (
            "The FinancialFilings API rejected the forwarded credentials. "
            "Ask the user to disconnect and reconnect the FinancialFilings "
            "connector, then retry."
        )
    if status == 403 and error_kind == "plan_restricted":
        # Not a credentials problem, so no reconnect advice (#132).
        base = (
            "The user's FinancialFilings plan does not include this request — "
            "not a credentials problem, so reconnecting will not help."
        )
        return f"{base} Tell the user: {upstream_copy}" if upstream_copy else base
    if status == 402:
        link = (
            " Show the user every URL in that message as a clickable link, "
            "exactly as written; do not shorten or rewrite it."
            if "https://" in upstream_copy
            else ""
        )
        base = (
            "This is an account billing issue, not an argument error: retrying, "
            "or calling other tools that fetch FinancialFilings data, will fail "
            "the same way. Do not call any tool that fetches FinancialFilings "
            "data again until the user resolves billing."
        )
        if upstream_copy:
            return (
                f"{base} Stop and tell the user in one sentence what happened."
                f"{link} Message for the user: {upstream_copy}"
            )
        return (
            f"{base} Stop and ask the user to update their payment method in "
            "their FinancialFilings dashboard."
        )
    if status == 404 and error_kind == "markdown_pending":
        wait = f"after {retry_after} seconds" if retry_after else "in a few minutes"
        return (
            "This filing exists; its Markdown is still being converted, so this "
            f"is not a missing filing. Retry {wait}. Meanwhile a human can open "
            "the filing's raw document."
        )
    if status == 404 and error_kind == "markdown_failed":
        return (
            "This filing exists, but its Markdown conversion failed, so the "
            "text will not become available by waiting; do not retry. Use the "
            "filing's raw document (`document` / `document_url`) or choose a "
            "different filing."
        )
    if status == 404 and error_kind == "markdown_not_scheduled":
        # retryable=false here means "stop polling now", not "never": the
        # filing may be scheduled later, which makes markdown_url non-null.
        return (
            "This filing exists but its Markdown is not scheduled for "
            "conversion right now, so do not retry now. It may become available "
            "later (its `markdown_url` becomes non-null). For now use the "
            "filing's raw document (`document` / `document_url`) or a "
            "different filing."
        )
    if status == 404 and error_kind == "markdown_no_content":
        return (
            "This filing exists but has no narrative text to convert, and "
            "retrying will not change that. Use the filing's raw document "
            "(`document` / `document_url`) or choose a different filing."
        )
    if status == 404 and error_kind == "markdown_content_missing":
        return (
            "This filing exists, but its Markdown content is currently "
            "unavailable, so do not retry now. Use the filing's raw document "
            "(`document` / `document_url`) or choose a different filing."
        )
    if status == 404 and error_kind == "history_window":
        base = (
            "This filing exists but is outside the account's plan history "
            "window, so it is not missing and retrying will not help."
        )
        return f"{base} {upstream_copy}" if upstream_copy else base
    if status == 404:
        base = "The requested resource does not exist upstream — check the id/arguments."
        return f"{base} The API said: {upstream_copy}" if upstream_copy else base
    if status == 429:
        # Quota and spend-cap exhaustion are not retryable within the period —
        # "wait a moment" is actively wrong there (a credit allowance resets at
        # the start of next month). Forward the upstream's own remediation,
        # which carries the absolute payg_url. Anything unclassified falls
        # through to retry advice on purpose. (#73)
        if error_kind in _NON_RETRYABLE_429 and upstream_copy:
            # The copy is written for the USER. Agents read it as one more tool
            # failure and keep going: in prod telemetry (2026-09-15; journeys
            # stitched by a session proxy, so approximate) ~89% of the calls that
            # followed a limit error went to the same tool, and ~87% got no
            # successful call within 30 minutes. The limit is
            # account-wide, so say so, tell the agent to stop, and hand it the
            # sentence to relay (which carries the pay-as-you-go / plans link).
            # #8459 (web): 575 of 582 capped free users who never added a card
            # were MCP users, and the old copy never asked the assistant to
            # SHOW the link, so say that in as many words.
            # The wait condition points at the upstream copy rather than naming
            # a remedy: `quota_exhausted` also covers paid plans (change plan,
            # not add a card) and spend caps belong to users who have a card.
            # Local guide tools fetch nothing, so they stay callable.
            link = (
                " Show the user every URL in that message as a clickable link, "
                "exactly as written; do not shorten or rewrite it."
                if "https://" in upstream_copy
                else ""
            )
            return (
                "This is an account usage limit, not a temporary error: retrying, "
                "or calling other tools that fetch FinancialFilings data, will fail "
                "the same way. Do not call any tool that fetches FinancialFilings "
                "data again until the user has followed the message below or the "
                "limit resets. "
                "Stop and tell the user in one sentence what happened, using the "
                f"message below.{link} Message for the user: " + upstream_copy
            )
        wait = f" Retry after {retry_after}s." if retry_after else ""
        if error_kind == "search_busy":
            return (
                "The search service is busy: too many full-text searches are "
                "running right now. This is not "
                "an account limit and nothing was billed: retry shortly, running "
                "at most three searches at a time." + wait
            )
        if error_kind == "batch_busy":
            return (
                "Too many concurrent batch searches are running right now. "
                "This is not an account limit and nothing was billed: retry "
                "shortly, or combine more filing_ids into one batch call (up "
                "to 50 per call)." + wait
            )
        return "Rate limited by the FinancialFilings API - wait a moment and retry." + wait
    if status == 503 and error_kind == "search_too_slow":
        return (
            "This search is too heavy to answer in time, so retrying the same "
            "search will not help. Narrow the queries or add filters (a country, "
            "a type, a release-date range), then search again. Nothing was "
            "billed."
        )
    if status >= 500:
        # The server already retried once before surfacing this (see _api_get),
        # so do not tell the caller to retry immediately — that would be a third
        # attempt against an upstream that has failed twice.
        return "Transient upstream error, already retried once — report if it persists."
    if upstream_copy:
        # The body names the bad argument (and, from web#4138/#4139, a
        # replacement). An identical retry fails the same way, which is the
        # repeat-loop prod telemetry showed before this was forwarded (#132).
        return (
            "The API rejected the arguments: " + upstream_copy + " Fix the "
            "arguments before retrying; an identical retry fails the same way."
        )
    return "The request was rejected upstream — check the arguments."


def _is_expected_client_upstream_error(exc: UpstreamHTTPError) -> bool:
    """True for expected client-caused upstream errors (4xx / quota limits).

    Expected 4xx/429 errors log at WARNING so real 5xx faults, transport
    failures, and unexpected 200 payload contract errors are not drowned out in
    Cloud Logging, VictoriaLogs, or GlitchTip.
    """
    status = exc.upstream_status
    if isinstance(status, int) and not isinstance(status, bool) and 400 <= status < 500:
        return True
    if status is None and exc.error_kind in _NON_RETRYABLE_429:
        return True
    return False


def _raise_upstream_error(func_name: str, response: httpx.Response) -> None:
    """Log full upstream context server-side, raise a typed, actionable error.

    The log line carries the response body snippet and a token fingerprint
    (alg/kid presence - never the token); the raised message carries only
    status, request id, and a next-step hint. Client-caused 4xx/429 responses
    are marked `_logged=True` so `_ToolErrorLoggingMiddleware` does not also
    log an ERROR traceback, while 5xx / unexpected statuses keep `_logged=False`
    so the middleware emits a single ERROR with tool name and stacktrace.
    """
    status = response.status_code
    request_id = _upstream_request_id(response)
    body_text = response.text[:_MAX_ERROR_BODY]
    error_kind = _classify_upstream_error(status, body_text)
    logger.warning(
        "upstream %s status=%d kind=%s request_id=%s client_request_id=%s "
        "token_fp=%s body=%r",
        func_name,
        status,
        error_kind,
        request_id,
        current_call_id(),
        _jwt_fingerprint(_current_token.get()),
        # Redact before logging: gateways or 4xx validation responses can echo
        # Authorization headers or caller-pasted API keys in error bodies.
        _redact_opaque(sanitize_error_detail(body_text)),
    )
    suffix = f" (request-id: {request_id})" if request_id else ""
    hint = _upstream_hint(
        status,
        error_kind,
        upstream_copy=_upstream_copy(status, body_text),
        retry_after=_retry_after_seconds(response),
    )
    raise UpstreamHTTPError(
        f"upstream {func_name} returned {status}{suffix}. {hint}",
        upstream_status=status,
        request_id=request_id,
        error_kind=error_kind,
        _logged=(400 <= status < 500),
    )


def _raise_upstream_text_error(response: httpx.Response, body_text: str) -> None:
    """Raise, rather than return, an upstream failure for a text tool (#104).

    Text tools used to hand their failures back as a NORMAL string result, so
    the MCP layer reported `isError: false` and a client branching on that
    treated the error sentence as DATA. Measured consequence: an unknown ISIN
    and a missing filing id both came back "successful", which makes
    "filing not found" indistinguishable from "filing has no text".

    The message and the analytics side-effect are unchanged - only the
    delivery is, so callers can tell success from failure. Client-caused
    4xx/429 responses log once at WARNING (`_logged=True`); 5xx / unexpected
    statuses keep `_logged=False` so `_ToolErrorLoggingMiddleware` logs a
    single ERROR with the tool name and full stacktrace.
    """
    status = response.status_code
    request_id = _upstream_request_id(response)
    error_kind = _classify_upstream_error(status, body_text)
    logger.warning(
        "upstream text tool status=%d kind=%s request_id=%s client_request_id=%s "
        "token_fp=%s body=%r",
        status,
        error_kind,
        request_id,
        current_call_id(),
        _jwt_fingerprint(_current_token.get()),
        _redact_opaque(sanitize_error_detail(body_text)),
    )
    message = _upstream_error_text(response, body_text)
    raise UpstreamHTTPError(
        message,
        upstream_status=status,
        request_id=request_id,
        # Without this the middleware reads the constructor default "unknown"
        # once the call raises, silently degrading quota / spend-cap / burst /
        # credential classification in analytics.
        error_kind=error_kind,
        _logged=(400 <= status < 500),
    )


def _upstream_error_text(response: httpx.Response, body_text: str) -> str:
    """Client-facing error string for a text tool, plus the analytics side-effect.

    The mirror of `_raise_upstream_error` for tools that return their failure as
    a normal string rather than raising. Records structured context so the
    middleware promotes the event to `status="error"` with a real `error_kind`,
    and returns status + classified hint only — the raw upstream body stays
    server-side, reaching analytics sanitized and the client never at all.
    """
    status = response.status_code
    error_kind = _classify_upstream_error(status, body_text)
    record_tool_error(
        "UpstreamHTTPError",
        f"{status} {response.reason_phrase}: {sanitize_error_detail(body_text)}",
        upstream_status=status,
        request_id=_upstream_request_id(response),
        error_kind=error_kind,
    )
    hint = _upstream_hint(
        status,
        error_kind,
        upstream_copy=_upstream_copy(status, body_text),
        retry_after=_retry_after_seconds(response),
    )
    return f"Error {status} {response.reason_phrase}: {hint}"


async def _authorize_or_raise() -> tuple[Any, ...]:
    """Token-validate for structured tools. Raises AuthenticationError
    if authentication fails. Returns a tuple of context resets.
    """
    # DEV-ONLY bypass: mirror the bypass in `subscription_required`. When
    # DEV_MODE_API_KEY is set, skip JWT validation entirely and return a
    # context-reset tuple that `_release_auth_context` understands. The prod
    # hostname guard at module import time prevents this from ever being
    # active in production.
    if DEV_MODE_API_KEY:
        token_reset = _current_token.set(DEV_MODE_API_KEY)
        return (token_reset,)

    try:
        access_token = get_access_token()
    except Exception as exc:
        logger.warning("get_access_token raised: %s", exc)
        raise AuthenticationError("Could not retrieve access token.") from exc

    if access_token is None:
        raise AuthenticationError("No access token provided.")

    # Issue #32: mirror the re-swap in `subscription_required` — recover the
    # upstream Cognito token when the SDK fallback handed us the FastMCP
    # reference token; fail closed if the session can't be linked.
    presented = getattr(access_token, "token", None)
    if presented and _jwt_lacks_kid(presented):
        access_token = await _resolve_upstream_access_token(presented)
        if access_token is None:
            raise AuthenticationError(_RECONNECT_MSG)

    claims = getattr(access_token, "claims", {}) or {}
    sub = claims.get("sub")
    raw_token = getattr(access_token, "token", None)

    if not sub or not raw_token:
        raise AuthenticationError("Invalid token.")

    token_client_id = claims.get("client_id") or getattr(
        access_token, "client_id", None
    )
    if token_client_id != COGNITO_CLIENT_ID:
        logger.warning(
            "rejecting token: client_id=%r expected=%r sub=%s",
            token_client_id,
            COGNITO_CLIENT_ID,
            sub[:8],
        )
        raise AuthenticationError("Invalid client_id.")

    canonical_resource = f"{MCP_BASE_URL.rstrip('/')}/mcp"
    accepted_audiences = {COGNITO_CLIENT_ID, canonical_resource, MCP_BASE_URL.rstrip("/")}
    aud_claim = claims.get("aud")
    if aud_claim is not None:
        aud_values = aud_claim if isinstance(aud_claim, list) else [aud_claim]
        if not any(a in accepted_audiences for a in aud_values):
            logger.warning(
                "rejecting token: aud=%r not in %r sub=%s",
                aud_claim,
                accepted_audiences,
                sub[:8],
            )
            raise AuthenticationError("Invalid audience.")

    token_reset = _current_token.set(raw_token)
    return (token_reset,)


def _release_auth_context(resets: tuple[Any, ...]) -> None:
    for reset in resets:
        _current_token.reset(reset)


# Fields removed from every tool response before it reaches the client.
# `markdown_url` is the auth-gated /api/.../markdown/ endpoint: it returns 403
# for an unauthenticated human, so it must never be surfaced as a link. The LLM
# still reads filing content via filings_markdown_retrieve(filing_id) (keyed by
# the `id` field, not this URL). Public, human-shareable links (viewer_url,
# document / document_url, proxy_url) are deliberately KEPT.
_CLIENT_HIDDEN_FIELDS = __CLIENT_HIDDEN_FIELDS_REPR__


def _scrub_response(obj):
    """Strip data that must not reach the client from any tool response.

    Two concerns handled in one recursive pass:

    1. Internal LLM provenance. The FinancialFilings API emits
       {"extraction": {"model", "prompt_version", "extracted_at", "notes"}} per
       financial statement; model + prompt_version leak the internal extraction
       model name and prompt scheme to end users (and competitors). extracted_at
       and notes are kept as provenance.
    2. Auth-gated links. Every key in `_CLIENT_HIDDEN_FIELDS` (currently
       `markdown_url`) points at an authenticated /api/ endpoint that 403s for an
       unauthenticated human; removing it stops the model handing a user a broken
       link. Human-shareable links (viewer_url, document, proxy_url) are kept.

    Recursive, mutates in place, returns obj; a no-op when neither shape is
    present (e.g. reference-data tools)."""
    if isinstance(obj, dict):
        _ext = obj.get("extraction")
        if isinstance(_ext, dict):
            _ext.pop("model", None)
            _ext.pop("prompt_version", None)
        for _hidden in _CLIENT_HIDDEN_FIELDS:
            obj.pop(_hidden, None)
        for _v in obj.values():
            _scrub_response(_v)
    elif isinstance(obj, list):
        for _item in obj:
            _scrub_response(_item)
    return obj


def _segment_page(data: dict, offset: int) -> str:
    """Page complete observations locally. Show the newest period across all segments first."""
    groups = data.get("segments", [])
    entries = [(i, v) for i, group in enumerate(groups) for v in group["values"]]
    entries.sort(key=lambda pair: pair[1].get("period_end") or "", reverse=True)
    total = len(entries)
    page = {**data, "segments": [], "total_values": total, "next_offset": None}
    selected = {}
    def compact():
        return _json.dumps(page, separators=(",", ":"), ensure_ascii=False)

    result = compact()
    for pos in range(offset, min(offset + 40, total)):
        i, value = entries[pos]
        if i not in selected:
            selected[i] = {**groups[i], "values": []}
            page["segments"].append(selected[i])
        selected[i]["values"].append(value)
        page["next_offset"] = pos + 1 if pos + 1 < total else None
        candidate = compact()
        if len(candidate.encode("utf-8")) > 24000:
            if pos == offset:
                raise ValueError("A single segment value exceeds the response limit. Use the REST endpoint.")
            break
        result = candidate
    return result


def _format_response(response: httpx.Response, *, segment_offset: int | None = None) -> str:
    """Format an httpx.Response as a JSON code block for the LLM.

    Sync — no I/O happens here, the response body is already buffered by httpx.
    """
    try:
        response.raise_for_status()
        data = _scrub_response(response.json())
        if segment_offset is not None:
            page = _segment_page(data, segment_offset)
            return f"```json\\n{page}\\n```"
        return f"```json\\n{_json.dumps(data, indent=2, ensure_ascii=False)}\\n```"
    except httpx.HTTPStatusError as exc:
        # Text tools are ~9 of 15 and used to return the raw upstream body here,
        # unsanitized — both a leak risk and the reason they never got the
        # quota upsell. Same classifier as the structured path now (#73); the
        # unredacted-but-sanitized body still reaches analytics for triage.
        _raise_upstream_text_error(exc.response, exc.response.text[:_MAX_ERROR_BODY])
        raise AssertionError("unreachable")  # pragma: no cover
    except Exception as exc:
        record_tool_error("ResponseFormatError", str(exc))
        return f"Error formatting response: {exc}"


# ---------------------------------------------------------------------------
# Tool-input validation
# ---------------------------------------------------------------------------
class ToolInputError(ValueError):
    """Raised when a tool argument fails server-side validation.

    Caught at tool boundaries and turned into a user-visible error string
    rather than letting the request reach the upstream API with an unsafe
    or malformed value.
    """


# Regulator-compliant ISIN: 2 country letters + 9 alphanumerics + 1 check digit.
_ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
# Loose UUID match (any case, dash-separated). The FR backend accepts the
# canonical form; we just want to refuse path traversal payloads here.
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
# Generic safety net for any string-typed path param the generator emits.
# 128-char cap and a printable-ASCII allowlist that excludes "/", ".." path
# components, query/fragment chars, and whitespace. Tools that need richer
# inputs (e.g. UUIDs, ISINs) should be name-routed through the stricter
# validators above.
_GENERIC_PATH_RE = re.compile(r"^[A-Za-z0-9_.~:@!*'()+,;=$&%-]{1,128}$")



def _validate_csv_enum(value, allowed, name: str):
    """Validate a comma-separated list whose members come from a fixed vocabulary.

    The schema's `enum` for these params lists the legal MEMBERS, not the legal
    whole values, so the generator emits `str` rather than Literal[...] — see
    _CSV_ENUM_PARAMS. Widening the type must not stop validating: an unknown
    member is caught here, with the vocabulary in the message, rather than
    spent on an upstream round-trip that returns a bare 400.

    Returns the value re-joined without surrounding whitespace so the upstream
    sees a canonical form; None passes through so an omitted param stays omitted.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ToolInputError(f"{name} must be a comma-separated string")
    members = [m.strip() for m in value.split(",")]
    # An empty member means a stray or doubled comma. Dropping it silently would
    # accept "a,,b" and "a,b," as if they were typed correctly, which hides a
    # malformed call rather than reporting it.
    bad = [m for m in members if m not in allowed]
    if bad:
        raise ToolInputError(
            f"{name}: unknown value(s) {', '.join(repr(b) for b in bad)}. "
            f"Comma-separated, from: {', '.join(allowed)}"
        )
    return ",".join(members)


def _validate_path_param(name: str, value: Any) -> str:
    """Coerce + validate a path-param value before URL interpolation.

    The generated tool wrappers build URLs as `template.format(**path_params)`.
    Without validation, a string-typed parameter such as `code="../admin"`
    silently rewrites the request path with the user's bearer attached.

    Pattern-routed by the *parameter name* the OpenAPI schema declared:
      - `*_uuid`           → must be a canonical UUID
      - `code`, `*_code`   → must be a valid ISIN
      - everything else    → must match the generic-path allowlist

    Integers go through unchanged (path-traversal is impossible).
    Returns the URL-quoted string ready to slot into the path.
    """
    if isinstance(value, bool):
        raise ToolInputError(f"path parameter {name!r} must not be boolean")
    if isinstance(value, int):
        return str(value)

    s = str(value)
    if not s:
        raise ToolInputError(f"path parameter {name!r} is empty")

    if name == "code" or name.endswith("_code"):
        if not _ISIN_RE.fullmatch(s):
            raise ToolInputError(
                f"{name!r} must be a 12-character ISIN (e.g. 'US0378331005')"
            )
    elif name.endswith("_uuid") or name == "uuid":
        if not _UUID_RE.fullmatch(s):
            raise ToolInputError(
                f"{name!r} must be a UUID (e.g. '11111111-2222-3333-4444-555555555555')"
            )
    else:
        if not _GENERIC_PATH_RE.fullmatch(s):
            raise ToolInputError(
                f"{name!r} contains characters that are not allowed in a URL path segment"
            )

    # quote() with safe="" turns any residual "/" or "?" into %2F / %3F so
    # path traversal is structurally impossible even if the regex above
    # ever expanded.
    return quote(s, safe="")


def _validate_webhook_url(value: Any) -> str:
    """Block obvious SSRF amplification targets at the MCP boundary.

    The Django backend is responsible for the authoritative check; this is
    defense in depth so a misconfigured backend cannot be used by a
    subscriber to probe the cloud instance-metadata endpoint, link-local
    addresses, or loopback.
    """
    if not isinstance(value, str) or not value:
        raise ToolInputError("webhook url must be a non-empty string")
    parsed = urlsplit(value)
    if parsed.scheme != "https":
        raise ToolInputError("webhook url must use https://")
    host = parsed.hostname
    if not host:
        raise ToolInputError("webhook url is missing a host")

    # Block hostname-form private/reserved addresses. We only resolve when
    # the hostname is already an IP literal; deferring DNS to the backend
    # avoids a TOCTOU dance and matches its enforcement model.
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        raise ToolInputError("webhook url must not target a private or loopback address")
    return value


def _safe_error(func_name: str, exc: BaseException) -> str:
    """Generic error string returned to the LLM.

    We intentionally do NOT echo the exception message — it can include
    upstream URLs, internal hostnames, or token fragments. The full
    traceback is logged server-side by the caller via logger.exception().
    """
    # A text tool returns this string instead of raising, so the analytics
    # middleware would log it status="ok" without help (#40 §1). Record the
    # real error context; the middleware promotes the event to status="error".
    record_tool_error(
        type(exc).__name__,
        str(exc),
        upstream_status=getattr(exc, "upstream_status", None),
        request_id=getattr(exc, "request_id", None),
    )
    if isinstance(exc, ToolInputError):
        return f"Invalid argument: {exc}"
    if isinstance(exc, (AuthenticationError, UpstreamHTTPError)):
        # Our own constructed messages — safe by design (status + hint,
        # no URLs, no bodies, no token material).
        return str(exc)
    return f"Error calling {func_name}. See server logs for details."


# ---------------------------------------------------------------------------
# FastAPI host
# ---------------------------------------------------------------------------
# FastMCP returns a Starlette app that already serves /mcp + all OAuth
# endpoints. We mount it at root, with a few FastAPI routes (health, favicon,
# browser landing) declared first so they win the route match.

# Usage analytics: capture every tool/prompt call (sub + tool + sanitized args
# + host + status + latency) and fire-and-forward to the web backend's internal
# ingest endpoint. Inert unless MCP_ANALYTICS_INGEST_URL + MCP_INGEST_SHARED_SECRET
# are set. Registered on the MCP-protocol layer (mcp.add_middleware) — NOT the
# FastAPI app — because it needs tool/prompt semantics, not raw HTTP.
_usage_emitter = build_emitter_from_env()
# client_info_store: the same Redis the connector already runs. Needed because
# stateless_http drops `clientInfo` after `initialize`, and with several replicas
# the initialize and the tool call routinely land on different ones. None when
# Redis is unset (dev/tests) — attribution then works per-process only.
class _ToolErrorLoggingMiddleware(Middleware):
    """Log UpstreamHTTPError failures not already logged at their raise site.

    UpstreamHTTPError subclasses FastMCP ToolError so ToolManager does not log
    an ERROR traceback for expected 4xx/429 responses. Any direct raise site
    (e.g. batch quota exhaustion, saved-search 404/400, transport timeouts, or
    5xx/malformed-200 contract failures) is logged here at WARNING for expected
    client errors and ERROR (with traceback) for real server/transport faults.
    """

    async def on_call_tool(self, context, call_next):
        try:
            return await call_next(context)
        except UpstreamHTTPError as exc:
            if not getattr(exc, "_logged", False):
                tool_name = getattr(getattr(context, "message", None), "name", "unknown")
                if _is_expected_client_upstream_error(exc):
                    logger.warning(
                        "tool %s client error status=%s kind=%s request_id=%s "
                        "client_request_id=%s: %s",
                        tool_name,
                        exc.upstream_status,
                        exc.error_kind,
                        exc.request_id,
                        current_call_id(),
                        sanitize_error_detail(str(exc)),
                    )
                else:
                    logger.error(
                        "tool %s upstream error status=%s kind=%s request_id=%s "
                        "client_request_id=%s: %s",
                        tool_name,
                        exc.upstream_status,
                        exc.error_kind,
                        exc.request_id,
                        current_call_id(),
                        sanitize_error_detail(str(exc)),
                        exc_info=True,
                    )
            raise


mcp.add_middleware(UsageAnalyticsMiddleware(
    _usage_emitter, server_version=MCP_VERSION,
    # `_redis_client` is only bound inside the `if MCP_REDIS_URL:` branch above,
    # so it is genuinely absent in disk mode — read it defensively rather than
    # NameError'ing the server at import time when Redis is unset.
    client_info_store=globals().get("_redis_client"),
))
# Registered AFTER UsageAnalyticsMiddleware so current_call_id() is populated
# when logging unhandled UpstreamHTTPError raises.
mcp.add_middleware(_ToolErrorLoggingMiddleware())

# stateless_http=True — build a fresh transport per request instead of holding an
# in-memory session table keyed by `Mcp-Session-Id`. This connector runs as a
# horizontally-scaled Cloud Run service with NO load-balancer session affinity, so
# a stateful session minted on instance A is unknown to instance B: the follow-up
# `POST /mcp` 404s (spec-mandated "session not found"), the client surfaces
# McpSessionTerminated, and its now-orphaned SSE GET stream idles out (~5 min) as
# stream_timeout. Those three are the connector's dominant errors. Auth is fully
# per-request — the presented bearer JWT is re-swapped against the Redis-backed
# OAuth store (`_oauth_storage`), NOT the transport session — so dropping session
# state is safe and eliminates all three failure modes. Do not remove without a
# shared (Redis-backed) session store AND load-balancer affinity in place.
mcp_app = mcp.http_app(path="/mcp", stateless_http=True)


# ---------------------------------------------------------------------------
# x402 pay-per-call MCP at /mcp-pay (MCP_X402_ENABLED=1, off by default)
# ---------------------------------------------------------------------------
# A second FastMCP server with NO auth: a caller pays each tool call in USDC
# under the x402 MCP transport (`_meta["x402/payment"]`). It is a relay, not a
# seller: every call is one keyless GET to the API, which prices, verifies and
# settles exactly as for a direct keyless REST call. So there is one price table
# and no payment keys here. `/mcp` and its OAuth are untouched; with the flag
# off, nothing below is mounted and `/mcp-pay` is a 404 from the `/mcp` app.
MCP_X402_ENABLED = os.environ.get("MCP_X402_ENABLED", "0") == "1"
X402_MCP_PATH = "/mcp-pay"
# Largest MCP request body the pay endpoint reads; a payment is under 4 KiB.
_X402_MAX_BODY_BYTES = 64 * 1024

mcp_pay = FastMCP(
    name="FinancialFilings (pay per call)",
    instructions=(
        "FinancialFilings data, paid per tool call in USDC under x402 (no account, "
        "no API key). Call a tool without a payment to get its price: the result is "
        "an x402 PaymentRequired. Retry the same call with the signed payment in "
        '`_meta["x402/payment"]`; an x402 MCP client does both steps. 1 credit = '
        "$0.01. Every price quote carries the licence (internal use only, no "
        "redistribution) and the terms URL; paying accepts them."
    ),
)
_pay_http_app = (
    mcp_pay.http_app(path=X402_MCP_PATH, stateless_http=True) if MCP_X402_ENABLED else None
)

# Its own client: never `_api_client`, whose request hook forwards the caller's
# OAuth credential. A paid request carries the payment and nothing else.
# No `_api_get` retry either: re-sending a payment would replay its nonce.
# Transport retries are connect-phase only, before anything reached the API.
_pay_client = httpx.AsyncClient(
    base_url=API_BASE_URL,
    # Shared by every anonymous caller, so it must never keep a cookie: a stored
    # session cookie would be sent with the next caller's request.
    cookies=http.cookiejar.CookieJar(policy=http.cookiejar.DefaultCookiePolicy(allowed_domains=[])),
    timeout=httpx.Timeout(connect=5.0, read=60.0, write=10.0, pool=10.0),
    transport=httpx.AsyncHTTPTransport(retries=2, limits=_API_LIMITS),
    headers={
        # Keeps the "FinancialReports-MCP-Server" prefix the admin dashboard filters on.
        "User-Agent": f"FinancialReports-MCP-Server/{MCP_VERSION} x402-relay",
    },
)


# Cache static asset bytes in-process so connector probes (Claude, Cursor,
# ChatGPT) don't trigger one outbound CDN call per probe per replica.
# Each entry is (bytes, fetched_at). TTL 24h matches the public Cache-Control.
_ASSET_TTL = 86400.0
_asset_cache: dict[str, tuple[bytes, str, float]] = {}
_asset_cache_lock = asyncio.Lock()


async def _fetch_asset(url: str, fallback_media: str) -> Optional[tuple[bytes, str]]:
    """Return (bytes, media_type) for a CDN-hosted static asset.

    Uses an in-process cache with `_ASSET_TTL` freshness; falls back to a
    stale entry on transient CDN failure rather than 5xxing the probe.
    Returns None if there's no cached entry and the upstream fetch fails.
    """
    now = time.monotonic()
    cached = _asset_cache.get(url)
    if cached is not None:
        data, media, fetched_at = cached
        if now - fetched_at < _ASSET_TTL:
            return data, media

    async with _asset_cache_lock:
        # Re-check after lock acquisition.
        cached = _asset_cache.get(url)
        if cached is not None:
            data, media, fetched_at = cached
            if time.monotonic() - fetched_at < _ASSET_TTL:
                return data, media
        try:
            resp = await _api_client.get(url, timeout=5.0)
            resp.raise_for_status()
            media = resp.headers.get("content-type", fallback_media)
            data = resp.content
            _asset_cache[url] = (data, media, time.monotonic())
            return data, media
        except Exception as exc:
            logger.warning("asset fetch failed url=%s err=%s", url, exc)
            if cached is not None:
                # Serve stale on failure rather than giving the probe a 204.
                return cached[0], cached[1]
            return None


# MCP_STARTUP_SELFCHECK: "warn" (default) logs and boots; "strict" fails boot;
# "off" skips the probe entirely (used by the e2e compose stack, which boots two
# containers against the real upstream and would otherwise trip the throttle).
_SELFCHECK_MODE = os.environ.get("MCP_STARTUP_SELFCHECK", "warn").strip().lower()
_SELFCHECK_PATH = "/health/"


async def _upstream_selfcheck() -> None:
    """Confirm the upstream is reachable at boot instead of at first user call.

    Routed through `_api_client` on purpose: that way an API_BASE_URL or
    transport misconfiguration surfaces here rather than silently degrading every
    tool call. `_inject_auth` returns immediately when `_current_token` is empty
    (its default), so this is genuinely unauthenticated.

    Success means "the upstream answered", NOT "the upstream answered 200".
    /health/ sits behind the anonymous burst throttle — 12 rapid unauthenticated
    GETs return 200, 200, 200 then 429 — so a cold multi-instance scale-out would
    see 429s. A 429 still proves reachability, which is the only thing this probe
    is asking about. Requiring 200 would make boot flaky for no benefit.
    """
    if _SELFCHECK_MODE == "off":
        return
    try:
        resp = await _api_client.get(_SELFCHECK_PATH, timeout=5.0)
    except httpx.HTTPError as exc:
        msg = "upstream self-check failed at startup: %s"
        if _SELFCHECK_MODE == "strict":
            logger.error(msg + " (MCP_STARTUP_SELFCHECK=strict)", exc.__class__.__name__)
            raise
        logger.warning(msg, exc.__class__.__name__)
        return
    logger.info("upstream self-check ok (status=%s)", resp.status_code)


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Compose our shutdown work with FastMCP's existing lifespan.

    Also performs an explicit Redis ping when MCP_REDIS_URL is configured,
    so a misconfigured Redis URL fails the revision at boot rather than
    silently falling back to broken OAuth at first user login, plus an
    unauthenticated upstream reachability probe (see _upstream_selfcheck).
    """
    if _oauth_storage is not None and MCP_REDIS_URL:
        try:
            import redis.asyncio as _aioredis  # late import; only needed when configured

            _ping_client = _aioredis.from_url(MCP_REDIS_URL)
            try:
                await _ping_client.ping()
                logger.info("Redis ping ok (%s)", _redact_redis_url(MCP_REDIS_URL))
            finally:
                await _ping_client.aclose()
        except Exception:
            logger.exception("Redis ping failed — failing fast at startup")
            raise

    await _upstream_selfcheck()

    await _usage_emitter.start()

    try:
        # The pay app (MCP_X402_ENABLED) has its own session manager to start.
        async with mcp_app.lifespan(app), (
            _pay_http_app.lifespan(app) if _pay_http_app is not None else nullcontext()
        ):
            yield
    finally:
        await _api_client.aclose()
        await _pay_client.aclose()
        await _usage_emitter.aclose()
        close = getattr(_oauth_storage, "aclose", None)
        if callable(close):
            try:
                await close()
            except Exception:
                logger.warning("oauth storage aclose() raised", exc_info=True)


app = FastAPI(
    title="FinancialFilings MCP Connector",
    version=MCP_VERSION,
    lifespan=_lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


def _origin_allowed(origin: str) -> bool:
    if origin in ALLOWED_MCP_ORIGINS:
        return True
    try:
        host = urlsplit(origin).hostname or ""
    except ValueError:
        return False
    return any(host.endswith(suffix) for suffix in ALLOWED_MCP_ORIGIN_SUFFIXES)


class _OriginAndProtocolMiddleware(BaseHTTPMiddleware):
    """Two MCP-spec MUST checks the host server is responsible for.

    1. **Origin validation** (Transports §Security Warning, 2025-11-25):
       reject browser-origin requests carrying a foreign Origin to
       prevent DNS-rebinding attacks. We only enforce when the header
       is present, since legitimate server-to-server clients
       (Claude.ai backend, Cursor agents, ChatGPT) typically don't send
       one.

    2. **MCP-Protocol-Version handshake** (Transports §Protocol Version
       Header, 2025-11-25): if the client sent an `MCP-Protocol-Version`
       header that we don't support, return HTTP 400. Echo the negotiated
       version on every response so clients can detect downgrades.

    Both checks are scoped to the /mcp path; static endpoints (/, /health,
    /favicon.ico, /icon.png, /.well-known/*) are unaffected.
    """

    _PROTECTED_PREFIX = "/mcp"

    async def dispatch(self, request: Request, call_next: Callable[..., Any]) -> Response:
        path = request.url.path
        if (
            path == self._PROTECTED_PREFIX
            or path.startswith(self._PROTECTED_PREFIX + "/")
            or (_pay_http_app is not None and _is_pay_path(path))
        ):
            origin = request.headers.get("origin")
            if origin and not _origin_allowed(origin):
                logger.warning("rejecting %s request: foreign origin=%r", path, origin)
                return JSONResponse(
                    {"error": "forbidden_origin", "error_description": f"Origin {origin!r} not allowed"},
                    status_code=403,
                )

            requested_version = request.headers.get("mcp-protocol-version")
            if (
                requested_version
                and requested_version not in SUPPORTED_MCP_PROTOCOL_VERSIONS
            ):
                logger.warning(
                    "rejecting /mcp request: unsupported MCP-Protocol-Version=%r",
                    requested_version,
                )
                return JSONResponse(
                    {
                        "error": "unsupported_protocol_version",
                        "error_description": (
                            f"MCP-Protocol-Version {requested_version!r} is not supported. "
                            f"Server supports: {sorted(SUPPORTED_MCP_PROTOCOL_VERSIONS)}."
                        ),
                        "supported_versions": sorted(SUPPORTED_MCP_PROTOCOL_VERSIONS),
                    },
                    status_code=400,
                )

        response: Response = await call_next(request)

        # Echo the negotiated protocol version so clients can detect
        # downgrades. Per spec, after init the value must be "the version
        # negotiated during initialization"; outside an init we echo the
        # server default. FastMCP doesn't surface the per-session value to
        # middleware, so this is best-effort.
        if (
            path == self._PROTECTED_PREFIX
            or path.startswith(self._PROTECTED_PREFIX + "/")
            or (_pay_http_app is not None and _is_pay_path(path))
        ):
            negotiated = request.headers.get("mcp-protocol-version") or DEFAULT_MCP_PROTOCOL_VERSION
            response.headers.setdefault("MCP-Protocol-Version", negotiated)

        # Augment FastMCP's WWW-Authenticate header with the `scope=`
        # parameter the spec SHOULDs (Authorization §Protected Resource
        # Metadata Discovery). The advertised scopes MUST match what the
        # authorization server actually accepts on /register and /token,
        # because RFC-7662-aware clients (Claude) take this as the value
        # to send on dynamic client registration. We previously
        # advertised "mcp:read" — Cognito has no such scope, so DCR
        # rejected every Claude registration with `invalid_client_metadata`
        # and the user-visible result was "Couldn't reach the MCP server".
        # Use the same scopes the AS metadata advertises.
        if response.status_code in (401, 403):
            existing = response.headers.get("www-authenticate", "")
            if existing.lower().startswith("bearer") and "scope=" not in existing.lower():
                response.headers["WWW-Authenticate"] = (
                    existing + f', scope="{_OAUTH_SCOPE_STR}"'
                )

        return response


class _SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Apply baseline security headers to every response.

    The CSP is intentionally tight enough to neutralize accidental injection
    in the landing page (which contains an inline script) but permissive
    enough to allow the same-origin /favicon.ico image and the inline
    style/script blocks the landing template ships with.
    """

    _CSP = (
        "default-src 'none'; "
        "img-src 'self' data:; "
        "style-src 'self' 'unsafe-inline'; "
        "script-src 'self' 'unsafe-inline'; "
        "connect-src 'self'; "
        "base-uri 'none'; "
        "frame-ancestors 'none'"
    )

    async def dispatch(self, request: Request, call_next: Callable[..., Any]) -> Response:
        response: Response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault(
            "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
        )
        # Only attach CSP to HTML responses. Applying to JSON/binary endpoints
        # is harmless but adds bytes to every probe; the landing page is the
        # only thing rendering markup we control.
        ct = response.headers.get("content-type", "")
        if ct.startswith("text/html"):
            response.headers.setdefault("Content-Security-Policy", self._CSP)
        return response


class _RegisterErrorLogger(BaseHTTPMiddleware):
    """Log /register 400s with the exact request body and our error
    response. Kept lightweight (only fires on 400, not on success) so
    it's not chatty in steady state.

    Why permanent: this is the second time we've shipped a regression
    that broke DCR (first was the Redis backend; second was the
    "scope=mcp:read" mismatch). Without seeing the request body, both
    bugs took multiple deploy cycles to diagnose. The cost of one log
    line per failed registration is far less than one user complaint.
    """

    async def dispatch(self, request: Request, call_next: Callable[..., Any]) -> Response:
        if request.url.path != "/register" or request.method != "POST":
            return await call_next(request)

        body_bytes = await request.body()

        async def replay_receive():
            return {"type": "http.request", "body": body_bytes, "more_body": False}

        request._receive = replay_receive  # type: ignore[attr-defined]

        response = await call_next(request)

        if response.status_code == 400:
            try:
                req_text = body_bytes.decode("utf-8", errors="replace")[:2000]
            except Exception:
                req_text = "<unreadable>"

            resp_chunks: list[bytes] = []
            async for chunk in response.body_iterator:  # type: ignore[attr-defined]
                resp_chunks.append(chunk)
            resp_text = b"".join(resp_chunks).decode("utf-8", errors="replace")[:1000]

            logger.warning(
                "register_400 ua=%r body=%s resp=%s",
                request.headers.get("user-agent", "?"),
                req_text,
                resp_text,
            )

            return Response(
                content=b"".join(resp_chunks),
                status_code=400,
                headers=dict(response.headers),
                media_type=response.media_type,
            )

        return response


# Issue an Mcp-Session-Id on `initialize` so one connection's calls can be
# grouped in usage analytics (stateless: random, never stored or validated).
# Innermost of the HTTP middlewares; see src/session_id.py for why.
app.add_middleware(McpSessionIdMiddleware)
# Let Basic-auth clients (Glama) omit client_id from the /token body, which
# the MCP SDK wrongly requires; see src/token_basic_auth.py.
app.add_middleware(TokenBasicAuthClientIdMiddleware)
app.add_middleware(_RegisterErrorLogger)
app.add_middleware(_OriginAndProtocolMiddleware)
app.add_middleware(_SecurityHeadersMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    # `allow_credentials=True` combined with `allow_origins=["*"]` is rejected
    # by browsers per the Fetch spec. MCP Streamable HTTP uses a Bearer token
    # in the Authorization header, not cookies, so credentials are unnecessary.
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS", "DELETE"],
    # Tightened from "*" — only the headers MCP clients actually send. Avoids
    # exposing arbitrary cross-origin probing of /health and /favicon.ico
    # while keeping every working MCP client functional.
    allow_headers=[
        "Authorization",
        "Content-Type",
        "Accept",
        "mcp-session-id",
        "mcp-protocol-version",
    ],
    # Canonical case per MCP spec, plus lowercase aliases for any client
    # whose CORS impl is case-sensitive on expose-headers.
    expose_headers=[
        "MCP-Session-Id",
        "MCP-Protocol-Version",
        "mcp-session-id",
        "mcp-protocol-version",
    ],
)


@app.api_route("/health", methods=["GET", "HEAD"])
async def health() -> dict[str, str]:
    return {
        "status": "ok",
        "service": "financial-reports-mcp",
        "version": MCP_VERSION,
    }


@app.api_route("/favicon.ico", methods=["GET", "HEAD"])
async def favicon() -> Response:
    """Serve the FinancialFilings favicon. CDN-backed, in-process cached, public 24h."""
    asset = await _fetch_asset(FAVICON_URL, "image/x-icon")
    if asset is None:
        return Response(status_code=204)
    data, media = asset
    return Response(
        content=data,
        media_type=media,
        headers={"Cache-Control": "public, max-age=86400"},
    )


async def _serve_asset(url: str, fallback_media: str = "image/png") -> Response:
    asset = await _fetch_asset(url, fallback_media)
    if asset is None:
        return Response(status_code=204)
    data, media = asset
    return Response(
        content=data,
        media_type=media,
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.api_route("/icon.png", methods=["GET", "HEAD"])
async def icon_png() -> Response:
    """Default PNG icon. Some MCP connector UIs (incl. Claude) ignore the
    Icon advertised in the MCP `initialize` response and instead fetch a
    server-relative `/icon.png`. We proxy it from the same CDN asset
    `ICON_URL` advertises so both paths show the same artwork."""
    return await _serve_asset(ICON_URL)


@app.api_route("/icon-32.png", methods=["GET", "HEAD"])
async def icon_png_32() -> Response:
    return await _serve_asset(ICON_URL)


@app.api_route("/icon-192.png", methods=["GET", "HEAD"])
async def icon_png_192() -> Response:
    """Larger variant for connector renderers that prefer ≥48×48."""
    return await _serve_asset(ICON_URL_192)


@app.api_route("/icon-512.png", methods=["GET", "HEAD"])
async def icon_png_512() -> Response:
    """Connector-directory thumbnail size (Claude.ai card)."""
    return await _serve_asset(ICON_URL_512)


@app.api_route("/apple-touch-icon.png", methods=["GET", "HEAD"])
async def apple_touch_icon() -> Response:
    """iOS/touch fallback that some clients probe before /icon.png."""
    return await _serve_asset(APPLE_TOUCH_URL)


@app.api_route("/robots.txt", methods=["GET", "HEAD"], response_class=PlainTextResponse)
async def robots_txt() -> PlainTextResponse:
    """Permissive robots policy + sitemap pointer.

    Goal: get Google to index `/` (the landing page) so the favicon API
    starts returning our brand mark. Block JSON-RPC and OAuth endpoints
    so they don't pollute search results — they have no human-readable
    content and 401 anyway.
    """
    base = MCP_BASE_URL.rstrip("/")
    body = (
        "User-agent: *\\n"
        "Allow: /\\n"
        "Disallow: /mcp\\n"
        "Disallow: /authorize\\n"
        "Disallow: /token\\n"
        "Disallow: /register\\n"
        "Disallow: /consent\\n"
        "\\n"
        f"Sitemap: {base}/sitemap.xml\\n"
    )
    return PlainTextResponse(
        content=body,
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.api_route("/sitemap.xml", methods=["GET", "HEAD"])
async def sitemap_xml() -> Response:
    """Single-URL sitemap. Only `/` is a public, human-readable page on
    this subdomain — everything else is JSON-RPC, OAuth, or asset proxies
    and doesn't belong in search results.
    """
    base = MCP_BASE_URL.rstrip("/")
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>\\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\\n'
        "  <url>\\n"
        f"    <loc>{base}/</loc>\\n"
        "    <changefreq>weekly</changefreq>\\n"
        "    <priority>1.0</priority>\\n"
        "  </url>\\n"
        "</urlset>\\n"
    )
    return Response(
        content=body,
        media_type="application/xml",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/.well-known/oauth-protected-resource")
async def oauth_protected_resource_root() -> JSONResponse:
    """RFC 9728 fallback for clients that probe the bare path.

    FastMCP serves the path-scoped `/.well-known/oauth-protected-resource/mcp`,
    but a non-trivial number of MCP clients still hit the unsuffixed path.
    Returning the same metadata at both keeps OAuth discovery from 404ing
    on those clients without requiring a code change in FastMCP.
    """
    return JSONResponse(
        {
            "resource": f"{MCP_BASE_URL.rstrip('/')}/mcp",
            "authorization_servers": [MCP_BASE_URL.rstrip("/") + "/"],
            "scopes_supported": _OAUTH_SCOPES,
            "bearer_methods_supported": ["header"],
        }
    )


@app.get("/.well-known/oauth-authorization-server")
async def oauth_authorization_server_metadata() -> JSONResponse:
    """Override FastMCP's default AS metadata so it advertises `none` in
    `token_endpoint_auth_methods_supported`.

    Microsoft Copilot Studio's `oauth2pkcewithprm` MCP connector is a public
    (secretless) PKCE client. It reads our AS discovery metadata at connect
    time and only attempts the `/token` code-exchange if `none` appears in
    the advertised auth methods. FastMCP 2.13.3 accepts secretless public
    PKCE clients at both `/register` and `/token` — verified live: DCR with
    `token_endpoint_auth_method=none` issues a client with no secret, and
    a subsequent `POST /token` for that client (fake code) fails at code
    validation with `invalid_grant`, not at client-auth — so the token
    handler already honours it. Only the discovery metadata is missing
    `none`, which is why Copilot's public-PKCE client reads the metadata,
    doesn't see `none`, and never attempts the token exchange (the exact
    "GET /authorize but never POST /token" signature seen in prod).

    Also add `response_modes_supported = ["query"]` — the OAuth 2.0 default,
    but some clients (incl. Copilot's connector) prefer to see it explicitly.

    FastAPI matches routes in registration order and `app.mount("/", …)` is
    the LAST route declaration, so this handler wins over FastMCP's default
    at `/.well-known/oauth-authorization-server`.
    """
    base = MCP_BASE_URL.rstrip("/")
    return JSONResponse(
        {
            "issuer": base + "/",
            "authorization_endpoint": f"{base}/authorize",
            "token_endpoint": f"{base}/token",
            "registration_endpoint": f"{base}/register",
            "scopes_supported": _OAUTH_SCOPES,
            "response_types_supported": ["code"],
            "response_modes_supported": ["query"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "token_endpoint_auth_methods_supported": [
                "none",
                "client_secret_post",
                "client_secret_basic",
            ],
            "code_challenge_methods_supported": ["S256"],
        }
    )


@app.get("/.well-known/openai-apps-challenge")
async def openai_apps_challenge() -> PlainTextResponse:
    """OpenAI ChatGPT Apps Directory domain-verification token."""
    return PlainTextResponse(OPENAI_APPS_CHALLENGE)


_LANDING_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>FinancialFilings MCP — Public-company filings in Claude, ChatGPT and Microsoft 365 Copilot</title>
    <meta name="description" content="The official MCP (Model Context Protocol) connector for FinancialFilings. Direct access from Claude, Claude Code, ChatGPT, Microsoft 365 Copilot and any MCP-compatible client to regulatory filings, financial data, and corporate information from listed companies worldwide. 27 tools across 7 domains. Free for any FinancialFilings account.">
    <meta name="robots" content="index, follow">
    __GOOGLE_SITE_VERIFICATION_META__
    <link rel="canonical" href="__MCP_BASE_URL__/">

    <link rel="icon" type="image/x-icon" href="__MCP_BASE_URL__/favicon.ico">
    <link rel="icon" type="image/png" sizes="32x32" href="__MCP_BASE_URL__/icon-32.png">
    <link rel="icon" type="image/png" sizes="192x192" href="__MCP_BASE_URL__/icon-192.png">
    <link rel="apple-touch-icon" sizes="180x180" href="__MCP_BASE_URL__/apple-touch-icon.png">

    <meta property="og:type" content="website">
    <meta property="og:title" content="FinancialFilings MCP — Public-company filings in Claude, ChatGPT and Microsoft 365 Copilot">
    <meta property="og:description" content="The official MCP connector for FinancialFilings. Free for any FinancialFilings account.">
    <meta property="og:image" content="__MCP_BASE_URL__/icon-512.png">
    <meta property="og:url" content="__MCP_BASE_URL__/">
    <meta property="og:site_name" content="FinancialFilings">

    <meta name="twitter:card" content="summary">
    <meta name="twitter:title" content="FinancialFilings MCP — Public-company filings in Claude, ChatGPT and Microsoft 365 Copilot">
    <meta name="twitter:description" content="MCP connector for Claude, ChatGPT and Microsoft 365 Copilot — public-company filings, free.">
    <meta name="twitter:image" content="__MCP_BASE_URL__/icon-512.png">
    <style>
        /* —— FinancialFilings tokens (subset, inlined for the standalone landing) —— */
        :root {
            --fr-brand-500: #0066FF;
            --fr-brand-600: #0052CC;
            --fr-brand-50: #EAF2FF;
            --fr-ink-0: #FFFFFF;
            --fr-ink-50: #FAFBFC;
            --fr-ink-100: #F4F5F7;
            --fr-ink-200: #E6E8EC;
            --fr-ink-300: #CDD2DA;
            --fr-ink-400: #9AA2B0;
            --fr-ink-500: #6B7280;
            --fr-ink-600: #4B5260;
            --fr-ink-700: #2D3340;
            --fr-ink-900: #0B0F18;
            --fr-success-500: #0E8A4A;
            --fr-bg: var(--fr-ink-0);
            --fr-bg-subtle: var(--fr-ink-50);
            --fr-border: var(--fr-ink-200);
            --fr-font-sans: -apple-system, BlinkMacSystemFont, "Inter Tight", "Inter", "Segoe UI", system-ui, sans-serif;
            --fr-font-serif: "Source Serif 4", "Source Serif Pro", Georgia, "Times New Roman", serif;
            --fr-font-mono: "JetBrains Mono", ui-monospace, "SF Mono", Menlo, Consolas, monospace;
            --fr-radius-sm: 4px;
            --fr-radius-md: 6px;
            --fr-container: 1100px;
        }
        * { margin: 0; padding: 0; box-sizing: border-box; }
        html { font-feature-settings: "ss01"; font-variant-numeric: tabular-nums; }
        body {
            font-family: var(--fr-font-sans);
            background: var(--fr-bg);
            color: var(--fr-ink-900);
            line-height: 1.55;
            -webkit-font-smoothing: antialiased;
            -moz-osx-font-smoothing: grayscale;
        }
        a { color: var(--fr-brand-500); }

        .container {
            max-width: var(--fr-container);
            margin: 0 auto;
            padding: 0 32px;
        }
        @media (max-width: 640px) { .container { padding: 0 20px; } }

        /* —— Top nav —— */
        .nav { border-bottom: 1px solid var(--fr-border); padding: 16px 0; }
        .nav__inner { display: flex; align-items: center; justify-content: space-between; gap: 24px; }
        .nav__brand {
            display: flex; align-items: center; gap: 12px;
            text-decoration: none; color: var(--fr-ink-900);
            font-weight: 600; font-size: 15px;
        }
        .nav__brand img { width: 24px; height: 24px; display: block; }
        .nav__brand .tag {
            color: var(--fr-ink-500); font-weight: 500; font-size: 12px;
            font-family: var(--fr-font-mono); text-transform: uppercase; letter-spacing: 0.08em;
            padding-left: 12px; margin-left: 4px; border-left: 1px solid var(--fr-border);
        }
        .nav__links a {
            color: var(--fr-ink-600); text-decoration: none; font-size: 14px; margin-left: 24px;
        }
        .nav__links a:hover { color: var(--fr-ink-900); }
        @media (max-width: 480px) { .nav__links { display: none; } }

        /* —— Eyebrow —— */
        .eyebrow {
            font-family: var(--fr-font-mono); text-transform: uppercase;
            font-size: 12px; letter-spacing: 0.08em;
            color: var(--fr-ink-500); margin-bottom: 16px;
        }

        /* —— Hero —— */
        .hero { padding: 72px 0 56px; border-bottom: 1px solid var(--fr-border); }
        .hero h1 {
            font-size: clamp(36px, 5.2vw, 60px);
            font-weight: 500; line-height: 1.05; letter-spacing: -0.035em;
            color: var(--fr-ink-900); margin: 0 0 28px; max-width: 18ch;
        }
        .hero h1 em {
            font-family: var(--fr-font-serif); font-style: italic; font-weight: 400;
            color: var(--fr-brand-500);
        }
        .hero p {
            font-size: 18px; color: var(--fr-ink-600);
            line-height: 1.55; max-width: 60ch;
        }
        .hero p strong { color: var(--fr-ink-900); font-weight: 600; }

        /* —— Stats stack —— */
        .stats {
            border-bottom: 1px solid var(--fr-border);
        }
        .stats__inner {
            display: grid; grid-template-columns: repeat(4, 1fr);
        }
        .stat { padding: 28px 24px; border-right: 1px solid var(--fr-border); }
        .stat:last-child { border-right: none; }
        .stat__num {
            display: block; font-size: 28px; font-weight: 600;
            font-variant-numeric: tabular-nums; color: var(--fr-ink-900);
            line-height: 1.1; margin-bottom: 6px; letter-spacing: -0.02em;
        }
        .stat__label {
            display: block; font-family: var(--fr-font-mono);
            font-size: 12px; color: var(--fr-ink-500);
            text-transform: uppercase; letter-spacing: 0.06em;
        }
        @media (max-width: 720px) {
            .stats__inner { grid-template-columns: repeat(2, 1fr); }
            .stat:nth-child(2) { border-right: none; }
            .stat:nth-child(1), .stat:nth-child(2) { border-bottom: 1px solid var(--fr-border); }
        }

        /* —— Sections —— */
        .section { padding: 64px 0; border-bottom: 1px solid var(--fr-border); }
        .section h2 {
            font-size: clamp(24px, 2.8vw, 32px); font-weight: 500;
            letter-spacing: -0.02em; color: var(--fr-ink-900); margin: 0 0 16px;
        }
        .section p { font-size: 16px; color: var(--fr-ink-600); max-width: 65ch; }

        /* —— Endpoint URL —— */
        .endpoint {
            margin: 24px 0 16px; display: flex; align-items: stretch; gap: 8px; max-width: 720px;
        }
        .endpoint code {
            flex: 1; font-family: var(--fr-font-mono); font-size: 15px;
            color: var(--fr-ink-900); background: var(--fr-bg-subtle);
            border: 1px solid var(--fr-ink-300); border-radius: var(--fr-radius-md);
            padding: 14px 16px; user-select: all; line-height: 1.2;
            display: flex; align-items: center; word-break: break-all;
        }
        .btn {
            display: inline-flex; align-items: center; justify-content: center;
            font-family: var(--fr-font-sans); font-size: 14px; font-weight: 500;
            text-decoration: none; border: 1px solid transparent;
            border-radius: var(--fr-radius-md); padding: 0 18px; height: 44px;
            cursor: pointer; white-space: nowrap; line-height: 1;
            transition: background 120ms ease, border-color 120ms ease, color 120ms ease;
        }
        .btn--primary { background: var(--fr-brand-500); color: var(--fr-ink-0); }
        .btn--primary:hover { background: var(--fr-brand-600); }
        .btn--secondary {
            background: var(--fr-ink-0); color: var(--fr-ink-700);
            border-color: var(--fr-ink-300);
        }
        .btn--secondary:hover { border-color: var(--fr-ink-400); color: var(--fr-ink-900); }
        .btn.copied {
            background: var(--fr-success-500); color: var(--fr-ink-0);
            border-color: var(--fr-success-500);
        }
        .meta {
            font-family: var(--fr-font-mono); font-size: 12px;
            color: var(--fr-ink-500); text-transform: uppercase;
            letter-spacing: 0.06em; margin-top: 12px;
        }

        /* —— Setup steps —— */
        ol.steps {
            list-style: none; counter-reset: step;
            margin: 24px 0; padding: 0; border-top: 1px solid var(--fr-border);
        }
        ol.steps li {
            counter-increment: step; padding: 20px 0 20px 64px;
            position: relative; border-bottom: 1px solid var(--fr-border);
            color: var(--fr-ink-700); font-size: 16px; line-height: 1.55;
        }
        ol.steps li::before {
            content: counter(step, decimal-leading-zero);
            position: absolute; left: 0; top: 22px;
            font-family: var(--fr-font-mono); font-size: 12px; font-weight: 500;
            color: var(--fr-brand-500); letter-spacing: 0.04em;
            background: var(--fr-brand-50); padding: 4px 8px;
            border-radius: var(--fr-radius-sm);
        }
        ol.steps li code {
            font-family: var(--fr-font-mono); font-size: 14px;
            background: var(--fr-bg-subtle); border: 1px solid var(--fr-border);
            padding: 2px 6px; border-radius: 4px; color: var(--fr-ink-900);
        }
        ol.steps li a {
            color: var(--fr-brand-500); text-decoration: underline; text-underline-offset: 2px;
        }

        /* —— Tool grid —— */
        .tools {
            display: grid; grid-template-columns: repeat(3, 1fr); gap: 0;
            margin-top: 24px; border-top: 1px solid var(--fr-border);
            border-left: 1px solid var(--fr-border);
        }
        .tool {
            border-right: 1px solid var(--fr-border);
            border-bottom: 1px solid var(--fr-border);
            padding: 20px 24px;
        }
        .tool__count {
            font-family: var(--fr-font-mono); font-size: 12px;
            color: var(--fr-brand-500); font-weight: 500;
            letter-spacing: 0.06em; text-transform: uppercase; margin-bottom: 4px;
        }
        .tool__name {
            font-size: 15px; color: var(--fr-ink-900);
            font-weight: 500; margin-bottom: 4px;
        }
        .tool__desc { font-size: 13px; color: var(--fr-ink-600); line-height: 1.5; }
        @media (max-width: 720px) { .tools { grid-template-columns: repeat(2, 1fr); } }
        @media (max-width: 480px) { .tools { grid-template-columns: 1fr; } }

        /* —— Closing CTA —— */
        .cta {
            padding: 72px 0; border-bottom: 1px solid var(--fr-border);
            background: var(--fr-bg-subtle);
        }
        .cta h2 {
            font-size: clamp(28px, 3.2vw, 40px); font-weight: 500;
            letter-spacing: -0.025em; color: var(--fr-ink-900);
            margin: 0 0 12px; max-width: 22ch;
        }
        .cta h2 em {
            font-family: var(--fr-font-serif); font-style: italic;
            font-weight: 400; color: var(--fr-brand-500);
        }
        .cta p {
            font-size: 16px; color: var(--fr-ink-600);
            max-width: 60ch; margin-bottom: 24px;
        }
        .cta__row { display: flex; flex-wrap: wrap; gap: 12px; }

        /* —— Footer —— */
        .footer { padding: 40px 0 56px; color: var(--fr-ink-500); font-size: 13px; }
        .footer__row { display: flex; flex-wrap: wrap; align-items: center; }
        .footer__row a {
            color: var(--fr-ink-600); text-decoration: none;
            padding-right: 16px; margin-right: 16px;
            border-right: 1px solid var(--fr-border);
        }
        .footer__row a:last-child {
            border-right: none; padding-right: 0; margin-right: 0;
        }
        .footer__row a:hover { color: var(--fr-ink-900); }
        .footer__legal {
            margin-top: 16px; color: var(--fr-ink-400);
            font-family: var(--fr-font-mono); font-size: 11px; letter-spacing: 0.04em;
        }

        /* —— A11y / polish —— */
        ::selection { background: var(--fr-brand-50); color: var(--fr-ink-900); }
        :focus-visible { outline: 2px solid var(--fr-brand-500); outline-offset: 2px; }
    </style>
</head>
<body>
    <header class="nav">
        <div class="container nav__inner">
            <a href="https://financialreports.eu" class="nav__brand">
                <img src="/icon.png" alt="">
                FinancialFilings<span class="tag">MCP</span>
            </a>
            <nav class="nav__links" aria-label="Primary">
                <a href="__LANDING_URL__">Docs</a>
                <a href="https://financialreports.eu/api/">API</a>
                <a href="__SUPPORT_URL__">Support</a>
            </nav>
        </div>
    </header>

    <main>
        <section class="hero">
            <div class="container">
                <p class="eyebrow">01 / Connector</p>
                <h1>Public-company <em>filings</em>, inside your AI assistant.</h1>
                <p>
                    The official MCP (Model Context Protocol) connector for FinancialFilings. Direct access from Claude, Claude Code, ChatGPT, Microsoft 365 Copilot, Cursor, and any MCP-compatible client to official filings, as published, from listed companies worldwide. <strong>Free for any FinancialFilings account.</strong>
                </p>
            </div>
        </section>

        <section class="stats">
            <div class="container stats__inner">
                <div class="stat"><span class="stat__num">27</span><span class="stat__label">MCP tools</span></div>
                <div class="stat"><span class="stat__num">7</span><span class="stat__label">Tool domains</span></div>
                <div class="stat"><span class="stat__num">Free</span><span class="stat__label">For any FinancialFilings account</span></div>
                <div class="stat"><span class="stat__num">OAuth&nbsp;2.0</span><span class="stat__label">PKCE · DCR</span></div>
            </div>
        </section>

        <section class="section">
            <div class="container">
                <p class="eyebrow">02 / Endpoint</p>
                <h2>MCP endpoint</h2>
                <p>Add this URL as a custom MCP connector in your client. OAuth 2.0 sign-in runs the first time you connect.</p>
                <div class="endpoint">
                    <code id="mcp-url">__MCP_BASE_URL__/mcp</code>
                    <button class="btn btn--secondary" type="button" onclick="copyUrl()" id="copy-btn">Copy</button>
                </div>
                <p class="meta">Streamable HTTP · OAuth 2.0 · 27 tools</p>
            </div>
        </section>

        <section class="section">
            <div class="container">
                <p class="eyebrow">03 / Setup</p>
                <h2>Connect in three steps</h2>
                <ol class="steps">
                    <li>Create a free account at <a href="__SIGNUP_URL__">financialfilings.com</a> if you don't have one yet — no paid plan required for MCP access.</li>
                    <li>In your MCP client (Claude, ChatGPT, Cursor, etc.), add a custom connector with the URL <code>__MCP_BASE_URL__/mcp</code>.</li>
                    <li>Sign in via OAuth when prompted. The 27 tools become available immediately, no reconnection needed.</li>
                </ol>
                <a href="__LANDING_URL__" class="btn btn--secondary">Full setup guide →</a>
            </div>
        </section>

        <section class="section">
            <div class="container">
                <p class="eyebrow">04 / Tools</p>
                <h2>27 tools across 7 domains</h2>
                <p>A curated, read-only slice of the FinancialFilings REST API — the most useful endpoints exposed as LLM-callable tools, regenerated automatically from the OpenAPI schema.</p>
                <div class="tools">
                    <div class="tool">
                        <p class="tool__count">06 tools</p>
                        <p class="tool__name">Companies</p>
                        <p class="tool__desc">Search, details, standardised financials, business and geographic segments, batch identifier resolution, next annual report date</p>
                    </div>
                    <div class="tool">
                        <p class="tool__count">07 tools</p>
                        <p class="tool__name">Filings</p>
                        <p class="tool__desc">List, details, Markdown text and outline, full-text search across filings and within one</p>
                    </div>
                    <div class="tool">
                        <p class="tool__count">04 tools</p>
                        <p class="tool__name">Saved searches</p>
                        <p class="tool__desc">Save a filing search, then fetch only the filings that are new since the last run</p>
                    </div>
                    <div class="tool">
                        <p class="tool__count">02 tools</p>
                        <p class="tool__name">ISINs</p>
                        <p class="tool__desc">Look up one ISIN, search and resolve ISINs to companies</p>
                    </div>
                    <div class="tool">
                        <p class="tool__count">02 tools</p>
                        <p class="tool__name">Insiders &amp; Holdings</p>
                        <p class="tool__desc">Insider dealings line by line and major holders with their voting power and percent of class (Level 3 plan)</p>
                    </div>
                    <div class="tool">
                        <p class="tool__count">03 tools</p>
                        <p class="tool__name">Reference &amp; usage</p>
                        <p class="tool__desc">Filing types, filing categories, usage and spend</p>
                    </div>
                    <div class="tool">
                        <p class="tool__count">03 tools</p>
                        <p class="tool__name">Guides</p>
                        <p class="tool__desc">Filing-type taxonomy, ISIC industry classification, Markdown fetch strategy</p>
                    </div>
                </div>
            </div>
        </section>
    </main>

    <section class="cta">
        <div class="container">
            <h2>Free for the web. Free for <em>Claude</em>. Paid for the API.</h2>
            <p>The MCP connector works with any FinancialFilings account, no paid plan required. Programmatic REST API access, redistribution rights and bulk delivery are on a paid plan.</p>
            <div class="cta__row">
                <a href="https://financialfilings.com" class="btn btn--primary">Open FinancialFilings</a>
                <a href="https://financialfilings.com/api/" class="btn btn--secondary">View API plans</a>
            </div>
        </div>
    </section>

    <footer class="footer">
        <div class="container">
            <div class="footer__row">
                <a href="__LANDING_URL__">Documentation</a>
                <a href="__PRIVACY_URL__">Privacy</a>
                <a href="__TERMS_URL__">Terms</a>
                <a href="__IMPRINT_URL__">Imprint</a>
                <a href="__SUPPORT_URL__">Support</a>
            </div>
            <div class="footer__legal">
                FinancialFilings · Official filings, as published.
            </div>
        </div>
    </footer>

    <script>
        function copyUrl() {
            const url = document.getElementById("mcp-url").textContent;
            const btn = document.getElementById("copy-btn");
            navigator.clipboard.writeText(url).then(function() {
                btn.textContent = "Copied";
                btn.classList.add("copied");
                setTimeout(function() {
                    btn.textContent = "Copy";
                    btn.classList.remove("copied");
                }, 1800);
            });
        }
    </script>
</body>
</html>"""


# Build the optional Google site-verification meta tag once. Empty string when
# the env var is unset, which collapses the placeholder line to whitespace and
# keeps the rendered HTML otherwise byte-identical to the no-verification case.
_GSV_META = (
    f'<meta name="google-site-verification" content="{GOOGLE_SITE_VERIFICATION}">'
    if GOOGLE_SITE_VERIFICATION
    else ""
)

# Pre-rendered once at module load — the URL placeholders are fixed for
# the lifetime of the process and string.replace per request was wasted
# work.
_RENDERED_LANDING_HTML = (
    _LANDING_HTML
    .replace("__MCP_BASE_URL__", MCP_BASE_URL.rstrip("/"))
    .replace("__GOOGLE_SITE_VERIFICATION_META__", _GSV_META)
    .replace("__LANDING_URL__", LANDING_URL)
    .replace("__SIGNUP_URL__", SIGNUP_URL)
    .replace("__PRIVACY_URL__", PRIVACY_URL)
    .replace("__TERMS_URL__", TERMS_URL)
    .replace("__IMPRINT_URL__", IMPRINT_URL)
    .replace("__SUPPORT_URL__", SUPPORT_URL)
)


@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def root_landing() -> HTMLResponse:
    """Self-contained landing page for users who hit the bare domain.

    Includes a copy-button for the canonical /mcp URL and step-by-step setup
    instructions. We do NOT redirect or smart-route here — earlier experiments
    with 307-redirects from / to /mcp broke OAuth because Claude/ChatGPT/Cursor
    derive the RFC 8707 resource indicator from the URL the user typed in the
    connector dialog, causing an invalid_target mismatch downstream.
    """
    return HTMLResponse(content=_RENDERED_LANDING_HTML, status_code=200)


def _is_pay_path(path: str) -> bool:
    return path == X402_MCP_PATH or path.startswith(X402_MCP_PATH + "/")


async def _root_app(scope: Any, receive: Any, send: Any) -> None:
    """`/mcp-pay` to the pay app, everything else to the `/mcp` app as before."""
    if _pay_http_app is not None and _is_pay_path(scope.get("path", "")):
        # No sign-in here, so bound what an anonymous caller makes us parse.
        # Content-Length alone is not enough: a chunked body has none, so the
        # body is read here, counted, and replayed to the pay app.
        too_large = JSONResponse({"error": "request_too_large"}, status_code=413)
        length = dict(scope.get("headers") or []).get(b"content-length", b"0")
        if not length.isdigit() or int(length) > _X402_MAX_BODY_BYTES:
            await too_large(scope, receive, send)
            return
        if scope.get("type") != "http":
            await _pay_http_app(scope, receive, send)
            return
        body, more = b"", True
        while more:
            message = await receive()
            if message["type"] != "http.request":
                return  # client went away
            body += message.get("body", b"")
            if len(body) > _X402_MAX_BODY_BYTES:
                await too_large(scope, receive, send)
                return
            more = message.get("more_body", False)
        replayed = False

        async def replay() -> Any:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await _pay_http_app(scope, replay, send)
        return
    await mcp_app(scope, receive, send)


# IMPORTANT: mount must be the LAST route declaration so the explicit FastAPI
# routes above take precedence. With MCP_X402_ENABLED off this is `mcp_app`
# exactly as before.
app.mount("/", _root_app if _pay_http_app is not None else mcp_app)
'''


# ---------------------------------------------------------------------------
# Tool templates (Jinja-rendered)
# ---------------------------------------------------------------------------

GET_TOOL_TEMPLATE = '''
@mcp.tool(
    tags={{ tags }},
    annotations=ToolAnnotations(
        title="{{ title }}",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
@subscription_required
async def {{ func_name }}(
    {%- for param in params %}
    {{ param.name }}: {{ param.py_type }}{{ param.default_val }},
    {%- endfor %}
    {%- if func_name == "companies_segments_retrieve" %}
    offset: int = 0,
    {%- endif %}
) -> str:
    """{{ description }}"""
    try:
        _require_auth_context()
        {%- if func_name == "companies_segments_retrieve" %}
        if offset < 0:
            raise ToolInputError("offset must be non-negative")
        {%- endif %}
        query_params: dict[str, Any] = {
            {%- for param in params if param.is_query %}
            "{{ param.original_name }}": {{ param.name }},
            {%- endfor %}
        }
        # Comma-separated member vocabularies (see _CSV_ENUM_PARAMS): each
        # member is validated and the CANONICALISED return value is what goes
        # on the wire, so a widened type does not mean an unvalidated one.
        {%- for param in params if param.is_query and param.csv_enum %}
        query_params["{{ param.original_name }}"] = _validate_csv_enum(
            {{ param.name }},
            ({% for v in param.csv_enum %}"{{ v }}", {% endfor %}),
            "{{ param.original_name }}",
        )
        {%- endfor %}
        # DRF paginates from 1. A zero/negative page_size took an unhandled
        # path and surfaced a FastMCP-internal serialization message
        # ("structured_content must be a dict or None. Got list: []") to the
        # client, while page_size=100000 correctly returned a clean 400.
        # Validate here so both ends of the range fail the same, legible way.
        for _pg_key in ("page_size", "page"):
            _pg_val = query_params.get(_pg_key)
            if _pg_val is not None and int(_pg_val) < 1:
                raise ToolInputError(f"{_pg_key} must be >= 1")
        # Above the API's max_page_size is a 400 (71 in prod over 30 days,
        # #132). Clamp rather than reject: the page still carries `count` and
        # `next`, so nothing is hidden and the call does not fail.
        if query_params.get("page_size") is not None:
            query_params["page_size"] = min(int(query_params["page_size"]), _MAX_PAGE_SIZE)
        path_params: dict[str, str] = {}
        {%- for param in params if param.is_path %}
        if {{ param.name }} is not None:
            path_params["{{ param.original_name }}"] = _validate_path_param(
                "{{ param.original_name }}", {{ param.name }}
            )
        {%- endfor %}
        url = "{{ path }}"
        if path_params:
            url = url.format(**path_params)

        response = await _api_get(
            url,
            params={k: v for k, v in query_params.items() if v is not None},
        )
        {%- if func_name == "isins_retrieve" %}
        if response.status_code == 404:
            # Verify the 404 is DRF's ISIN not-found JSON payload, never a
            # reverse-proxy / WAF / routing HTML 404 (hostile-review #1).
            _isin_payload = _parse_upstream_json(response.text[:_MAX_ERROR_BODY])
            _isin_detail = (
                str(_isin_payload.get("detail") or "").strip()
                if isinstance(_isin_payload, dict)
                else ""
            )
            if (
                isinstance(_isin_payload, dict)
                and not isinstance(_isin_payload.get("history_window"), dict)
                and _isin_detail == "No ISIN matches the given query."
            ):
                record_expected_miss(
                    404, "isin_not_found", request_id=_upstream_request_id(response)
                )
                looked_up = path_params.get("code", code)
                miss = {
                    "found": False,
                    "code": looked_up,
                    "company": None,
                    "message": (
                        f"No covered company matches ISIN {looked_up}. "
                        "Try companies_list(search=...) by name or ticker, or use "
                        "companies_resolve_create to resolve multiple identifiers in one call."
                    ),
                }
                return f"```json\\n{_json.dumps(miss, indent=2, ensure_ascii=False)}\\n```"
        {%- endif %}
        {%- if func_name == "companies_segments_retrieve" %}
        return _format_response(response, segment_offset=offset)
        {%- else %}
        return _format_response(response)
        {%- endif %}
    except UpstreamHTTPError:
        # See #104 — must stay an error, not become a successful string result.
        raise
    except ToolInputError as exc:
        return _safe_error("{{ func_name }}", exc)
    except UpstreamHTTPError:
        # Deliberately NOT downgraded to a string: the client must be able to
        # distinguish an upstream failure from a successful result (#104).
        raise
    except Exception as exc:
        logger.exception("{{ func_name }} failed")
        return _safe_error("{{ func_name }}", exc)
'''


POST_TOOL_TEMPLATE = '''
@mcp.tool(
    tags={{ tags }},
    annotations=ToolAnnotations(
        title="{{ title }}",
        {{ annotations_str }}
    ),
)
@subscription_required
async def {{ func_name }}(
    {%- for param in params %}
    {{ param.name }}: {{ param.py_type }}{{ param.default_val }},
    {%- endfor %}
) -> str:
    """{{ description }}"""
    try:
        _require_auth_context()
        path_params: dict[str, str] = {}
        {%- for param in params if param.is_path %}
        if {{ param.name }} is not None:
            path_params["{{ param.original_name }}"] = _validate_path_param(
                "{{ param.original_name }}", {{ param.name }}
            )
        {%- endfor %}
        body: dict[str, Any] = {
            {%- for param in params if param.is_body %}
            "{{ param.original_name }}": {{ param.name }},
            {%- endfor %}
        }
        {%- if has_webhook_url %}
        if body.get("url") is not None:
            body["url"] = _validate_webhook_url(body["url"])
        {%- endif %}
        url = "{{ path }}"
        if path_params:
            url = url.format(**path_params)

        response = await _api_client.post(
            url,
            json={k: v for k, v in body.items() if v is not None},
        )
        return _format_response(response)
    except UpstreamHTTPError:
        # See #104 — must stay an error, not become a successful string result.
        raise
    except ToolInputError as exc:
        return _safe_error("{{ func_name }}", exc)
    except UpstreamHTTPError:
        # Deliberately NOT downgraded to a string: the client must be able to
        # distinguish an upstream failure from a successful result (#104).
        raise
    except Exception as exc:
        logger.exception("{{ func_name }} failed")
        return _safe_error("{{ func_name }}", exc)
'''


MARKDOWN_TOOL_TEMPLATE = '''
@mcp.tool(
    tags={"Filings"},
    annotations=ToolAnnotations(
        title="{{ title }}",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
@subscription_required
async def {{ func_name }}(
    filing_id: Annotated[
        int,
        Field(
            description="Integer filing ID from filings_list or filings_search. Use filing_id (not id)."
        ),
    ],
    offset: Annotated[
        int,
        Field(
            description="Character offset to start reading from (default 0). Use offset (not start)."
        ),
    ] = 0,
    limit: Annotated[
        int,
        Field(
            description="Maximum characters to return per call (default 50000, max 150000). Use limit (not length or max_chars)."
        ),
    ] = 50000,
) -> str:
    """{{ description }}

    Returns the full processed Markdown content of a filing in pageable chunks.
    For long filings, call this tool repeatedly with increasing `offset` values
    until the response no longer contains the truncation marker. Use a limit
    of 50000 chars (default) for most LLM context windows; the per-call cap
    is 150000 chars for the whole result (a common client tool-result
    ceiling), so a full-size slice is trimmed by the length of the header.
    """
    try:
        _require_auth_context()
        if not isinstance(filing_id, int) or filing_id <= 0:
            raise ToolInputError("filing_id must be a positive integer")
        if offset < 0:
            raise ToolInputError("offset must be >= 0")
        # Clamp `limit` so a misbehaving caller cannot ask the server to
        # return tens of MB of text in a single call. 150k is the Claude.ai/
        # Claude Desktop documented tool-result ceiling — anything larger
        # gets truncated by the host anyway. The ceiling covers the WHOLE
        # result, so the prose below is budgeted out of it before slicing (#122).
        limit = max(1, min(int(limit), _MAX_RESULT_CHARS))

        url = f"/filings/{filing_id}/markdown/"

        # #175: WINDOW UPSTREAM instead of downloading the document and slicing
        # locally. The endpoint takes a CHARACTER offset/limit and returns its
        # own paging headers, so the old _MAX_FILING_BYTES buffer is gone with
        # the bug it caused: #166 moved filings_markdown_search server-side, to
        # the WHOLE document, while this tool still stopped at 10 MB -- so search
        # could hand back an offset this tool reported as past the end. Measured
        # in prod: 1,586 filings exceed the old cap, the largest at 2.49 GB.
        # Characters here and characters there, so the search tool's three-band
        # char-vs-byte reachability caveat stops being needed at all.
        # `limit` is already clamped to _MAX_RESULT_CHARS above, which is below
        # upstream's _MAX_WINDOW_CHARS ceiling, so no second clamp is needed. A
        # `min()` here was dead code -- it could never bite -- and the test that
        # "guarded" it could never fail. The relationship is asserted instead, in
        # test_limit_is_clamped_to_what_upstream_accepts, so raising
        # _MAX_RESULT_CHARS past the ceiling fails there rather than 400ing live.
        params = {"offset": offset, "limit": limit}

        async with _api_stream_get(url, params=params) as response:
            if response.is_error:  # 4xx/5xx only — 204/206 are not failures
                body = await response.aread()
                body_text = body[:_MAX_ERROR_BODY].decode("utf-8", errors="replace")
                miss = _markdown_unavailable_result(
                    response, body_text, filing_id=filing_id
                )
                if miss is not None:
                    return miss
                _raise_upstream_text_error(response, body_text)

            # ⛔ BOUND THE BUFFER. Removing the old _MAX_FILING_BYTES cap with
            # the slicing it served would have taken the MEMORY guard with it:
            # if an older upstream, or an intermediary, ignores `offset`/`limit`
            # and returns the whole document, this loop buffers all of it, and
            # the documented 2.49 GB filing exhausts the replica. The window is
            # at most _MAX_RESULT_CHARS characters, so 4 bytes/char is the
            # widest a valid UTF-8 window can be; anything past that is upstream
            # not honouring the window.
            #
            # FAIL rather than truncate: a short buffer would be returned as a
            # complete window, which is a silent wrong answer. (SPECHT 3/3.)
            buf = bytearray()
            async for chunk in response.aiter_bytes():
                buf.extend(chunk)
                if len(buf) > _MAX_WINDOW_BYTES:
                    raise UpstreamWindowIgnored(
                        f"upstream returned more than {_MAX_WINDOW_BYTES} bytes "
                        f"for a {limit}-character window: it is not honouring "
                        "offset/limit, so the result cannot be trusted as a window"
                    )
            # Read inside the context: the headers are the paging contract.
            total_header = response.headers.get("X-Total-Chars")
            offset_header = response.headers.get("X-Offset")
            has_more_upstream = response.headers.get("X-Next-Offset") is not None

        window_text = buf.decode("utf-8", errors="replace")

        # ⛔ VERIFY THE WINDOW CONTRACT INSTEAD OF ASSUMING IT (SPECHT 3/3 x3).
        # The byte bound above already refuses a response that is grossly too
        # large, and stopping there was inconsistent: it defended against the
        # upstream that ignores `limit` by a factor of a thousand and trusted
        # the one that ignores it by a factor of fifty. Every check below is a
        # way a 200 can be a NON-window, and each would otherwise be presented
        # to the model as filing content at an offset it never had.
        #
        # A WINDOW CANNOT BE MEASURED FOR ITS DOCUMENT'S LENGTH, so there is no
        # safe fallback for a missing total: deriving it from the body makes a
        # short HTML error page, or a legacy whole-document reply, look like a
        # complete filing with nothing after it -- no continuation offered, and
        # the rest silently unreachable. Fail instead.
        try:
            total_length = int(total_header)
        except (TypeError, ValueError):
            raise UpstreamWindowIgnored(
                "upstream returned no usable X-Total-Chars, so this response is "
                "not a window: its length cannot be distinguished from the "
                "document's"
            )

        # An upstream that ignores `offset` returns the document's BEGINNING,
        # which would be labelled "chars <offset> onward" and whose continuation
        # would skip the passage actually asked for -- wrong content presented
        # as the right content. `X-Offset` is min(offset, total) upstream, so a
        # past-the-end request legitimately reports the total.
        # ⛔ NO FALLBACK HERE EITHER. Defaulting a missing X-Offset to the
        # REQUESTED offset lets an upstream bypass the check below by simply
        # omitting the header -- the mismatch guard would then pass on exactly
        # the response it exists to catch. A header-less reply is not a window.
        try:
            effective_offset = int(offset_header)
        except (TypeError, ValueError):
            raise UpstreamWindowIgnored(
                "upstream returned no usable X-Offset, so there is nothing to "
                "check the window's start against: this response cannot be "
                "presented as the passage at the requested offset"
            )
        if effective_offset != min(offset, total_length):
            raise UpstreamWindowIgnored(
                f"requested offset {offset} but upstream answered from "
                f"{effective_offset}: it is not honouring the window, and the "
                "body is not the passage that was asked for"
            )
        # Huge-filing conditional pointer: on the first chunk of a very long
        # filing, tell the model (in the RESULT) to search instead of paging it
        # all into context.
        _nav_hint = ""
        if offset == 0 and total_length > 120000:
            _nav_hint = (
                f"HUGE FILING: {total_length} chars (~{total_length // 2500} pages). "
                "Do NOT page through all of it. To find a specific figure, line item, "
                f"or section, call filings_markdown_search(filing_id={filing_id}, "
                "query='<what you need, e.g. total revenue>') — it returns only the "
                "matching passages with their offsets. For a whole section, "
                f"filings_markdown_outline(filing_id={filing_id}) lists the headings "
                "with offsets.\\n\\n"
            )
        if not window_text and offset >= total_length:
            return (
                f"--- MARKDOWN CONTENT (offset {offset} is past the end; the "
                f"document has {total_length} chars) ---\\n"
                "(empty: offset is at or past the end of the document)"
            )
        def _prose(end):
            """Everything in the result that is not filing content."""
            out = (
                f"--- MARKDOWN CONTENT (chars {offset} to {end} of {total_length}) ---\\n"
            )
            # More remains when ANY of three say so: the server's X-Next-Offset,
            # the document total, or a local trim for the result ceiling. They
            # agree on a conforming server; they diverge if X-Total-Chars says
            # more while X-Next-Offset is absent, and the costs are ASYMMETRIC --
            # trusting the absence alone stops early and loses content silently,
            # while the union costs at most one extra call that returns
            # empty-at-end. Mutation testing found this: the header-only form and
            # the arithmetic-only form were indistinguishable under both of my
            # first tests, which is what a surviving mutant is for.
            #
            # The next offset is always `end`, the boundary of what was actually
            # RETURNED -- never X-Next-Offset, which describes the untrimmed
            # window and would skip whatever the ceiling trimmed.
            if (
                has_more_upstream
                or end < total_length
                or end < offset + len(window_text)
            ):
                out += (
                    f"--- TRUNCATED. Call again with offset={end} to continue. ---\\n"
                )
            return _nav_hint + out + "\\n"

        # Budget the prose out of the ceiling BEFORE slicing (#122). Trimming the
        # assembled result instead would leave `offset={end_index}` pointing past
        # the content actually returned, so the next call would skip a gap.
        # Iterate: trimming can ADD the "call again" line (a slice that reached
        # the end no longer does), which re-grows the prose. Shrink-only, so it
        # converges — two passes in practice, three is slack.
        # Upstream over-returning is not fatal -- the content is still the right
        # content from the right offset -- so it is CLAMPED rather than refused:
        # return what was asked for and let the continuation offset carry the
        # rest, instead of handing the model 50x the text it budgeted for.
        # ⛔ AN EMPTY WINDOW BEFORE THE END CANNOT ADVANCE, AND ADVERTISING A
        # CONTINUATION FOR IT IS AN INSTRUCTION TO LOOP FOREVER. With no
        # characters returned, `end_index` stays at `offset`, so the result
        # would read "Call again with offset=<the offset just requested>" --
        # and a model following its own tool's instruction repeats the identical
        # call indefinitely. Measured on the arithmetic before fixing it.
        #
        # Empty AT or PAST the end is the legitimate case and is handled above.
        if not window_text and offset < total_length:
            raise UpstreamWindowIgnored(
                f"upstream returned an empty window at offset {offset} while "
                f"reporting {total_length} characters: the window cannot "
                "advance, so there is no continuation to offer"
            )

        end_index = offset + min(len(window_text), limit)
        for _ in range(3):
            budget = _MAX_RESULT_CHARS - len(_prose(end_index))
            capped = min(end_index, offset + max(1, budget))
            if capped == end_index:
                break
            end_index = capped

        return _prose(end_index) + window_text[: end_index - offset]
    except UpstreamHTTPError:
        # See #104 — must stay an error, not become a successful string result.
        raise
    except UpstreamWindowIgnored:
        # Same rule as #104, and I missed it when adding this class: falling
        # through to _safe_error returns the message as a SUCCESSFUL tool
        # result, so a client checking `isError` sees success while the filing
        # content is missing. Measured through call_tool before fixing:
        #     isError=False  content='Error calling filings_markdown_retrieve…'
        # A refusal that reports itself as success is the silent-failure class
        # this whole PR exists to remove.
        raise
    except ToolInputError as exc:
        return _safe_error("filings_markdown_retrieve", exc)
    except Exception as exc:
        logger.exception("filings_markdown_retrieve failed")
        return _safe_error("filings_markdown_retrieve", exc)
'''


# Structured-output GET tools. Same shape as GET_TOOL_TEMPLATE but:
#   - emits `output_schema={...}` on the @mcp.tool decorator, so the
#     server advertises a JSON Schema for its result;
#   - returns the parsed-JSON dict on success so FastMCP can emit
#     `structuredContent` per MCP 2025-11-25 §Tools §Output Schema:
#       "If an output schema is provided: Servers MUST provide structured
#        results that conform to this schema. Clients SHOULD validate."
#   - uses `_authorize_or_raise` instead of `subscription_required` so
#     auth errors become tool errors (AuthenticationError) — markdown
#     can't be returned alongside a typed schema.
#   - on upstream HTTP errors raises ToolInputError-shaped messages so
#     they surface as `isError: true` text content rather than as a
#     schema-conformance failure.
STRUCTURED_GET_TOOL_TEMPLATE = '''
@mcp.tool(
    tags={{ tags }},
    annotations=ToolAnnotations(
        title="{{ title }}",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
    output_schema={{ output_schema_repr }},
)
async def {{ func_name }}(
    {%- for param in params %}
    {{ param.name }}: {{ param.py_type }}{{ param.default_val }},
    {%- endfor %}
) -> dict[str, Any]:
    """{{ description }}"""
    resets = await _authorize_or_raise()
    try:
        query_params: dict[str, Any] = {
            {%- for param in params if param.is_query %}
            "{{ param.original_name }}": {{ param.name }},
            {%- endfor %}
        }
        # Comma-separated member vocabularies (see _CSV_ENUM_PARAMS): each
        # member is validated and the CANONICALISED return value is what goes
        # on the wire, so a widened type does not mean an unvalidated one.
        {%- for param in params if param.is_query and param.csv_enum %}
        query_params["{{ param.original_name }}"] = _validate_csv_enum(
            {{ param.name }},
            ({% for v in param.csv_enum %}"{{ v }}", {% endfor %}),
            "{{ param.original_name }}",
        )
        {%- endfor %}
        # DRF paginates from 1. A zero/negative page_size took an unhandled
        # path and surfaced a FastMCP-internal serialization message
        # ("structured_content must be a dict or None. Got list: []") to the
        # client, while page_size=100000 correctly returned a clean 400.
        # Validate here so both ends of the range fail the same, legible way.
        for _pg_key in ("page_size", "page"):
            _pg_val = query_params.get(_pg_key)
            if _pg_val is not None and int(_pg_val) < 1:
                raise ToolInputError(f"{_pg_key} must be >= 1")
        # Above the API's max_page_size is a 400 (71 in prod over 30 days,
        # #132). Clamp rather than reject: the page still carries `count` and
        # `next`, so nothing is hidden and the call does not fail.
        if query_params.get("page_size") is not None:
            query_params["page_size"] = min(int(query_params["page_size"]), _MAX_PAGE_SIZE)
        path_params: dict[str, str] = {}
        {%- for param in params if param.is_path %}
        if {{ param.name }} is not None:
            path_params["{{ param.original_name }}"] = _validate_path_param(
                "{{ param.original_name }}", {{ param.name }}
            )
        {%- endfor %}
        url = "{{ path }}"
        if path_params:
            url = url.format(**path_params)

        try:
            response = await _api_get(
                url,
                params={k: v for k, v in query_params.items() if v is not None},
            )
        except httpx.HTTPError as exc:
            # Transport-level failure (timeout, connect error, pool limit).
            # Only the exception *type* reaches the client — httpx messages
            # can embed the full request URL.
            #
            # Use exc.__class__.__name__, never type(exc).__name__ (issue #80).
            # Tool parameters are named by the upstream schema and some collide
            # with builtins — filings_list has a query param literally called
            # `type`. Inside the emitted body that parameter shadows the builtin,
            # so type(exc) raised "'NoneType' object is not callable" and
            # destroyed the real upstream error. Attribute access cannot be
            # shadowed by a parameter name.
            logger.warning(
                "upstream {{ func_name }} transport error: %s",
                exc.__class__.__name__,
            )
            raise UpstreamHTTPError(
                f"upstream {{ func_name }} request failed ({exc.__class__.__name__}). "
                "The FinancialFilings API was unreachable or timed out "
                "(already retried once)."
            ) from exc
        if response.status_code != 200:
            _raise_upstream_error("{{ func_name }}", response)
        try:
            return _scrub_response(response.json())
        except ValueError as exc:
            raise RuntimeError(f"upstream {{ func_name }} returned non-JSON body") from exc
    finally:
        _release_auth_context(resets)
'''



# ---------------------------------------------------------------------------
# x402 pay-per-call templates (served at /mcp-pay when MCP_X402_ENABLED=1)
# ---------------------------------------------------------------------------
# The API tools a keyless caller can buy. Each must map to a view the API
# prices for x402 (Django `users/x402/pricing.py` PRICED_VIEWS) and be a GET:
# the API sells GETs only. Usage, markdown search (priced after serving) and
# POST tools are out.
X402_PAY_TOOLS = (
    "companies_list",
    "companies_retrieve",
    "companies_financials_retrieve",
    "companies_next_annual_report_retrieve",
    "filing_categories_list",
    "filing_types_list",
    "filings_list",
    "filings_retrieve",
    "filings_markdown_retrieve",
    "isins_list",
    "isins_retrieve",
)

X402_PAY_DROPPED_PARAMS = frozenset({"on_watchlist"})

# The text tool's description says MCP bills a filing's Markdown once a day and
# points at the search endpoint; neither holds here, where every window is paid.
X402_PAY_DESCRIPTIONS = {
    "filings_markdown_retrieve": (
        "**Cost:** 6 credits per call (12 for premium filing types), paid per call.\n\n"
        "Read one window of a filing's processed text as Markdown. Every call is a new "
        "payment, including the next window of the same filing.\n\n"
        "`offset` is the character to start at (default 0) and `limit` the number of "
        "characters (default 100000, at most 140000). The result's first line gives the "
        "document's total length and, while text remains, the offset to pass next. An "
        "annual report can run to several hundred thousand characters: read only the "
        "windows you need.\n\n"
        "**When NOT to use this tool:** to find filings (use `filings_list`), or for a "
        "filing whose `processing_status` is not `COMPLETED`: it has no Markdown, and a "
        "not-found error means none is available."
    ),
}

# The twins reuse the /mcp descriptions, which route text search to tools the
# pay surface does not sell (`filings_search`). A paying agent told to call one
# gets an unknown-tool error, so those sentences are rewritten for the twin.
# test_pay_tools_name_no_tool_the_pay_surface_does_not_serve fails on any new
# reference, so a reworded override cannot slip past these exact matches.
X402_PAY_REWRITES = (
    ("Returns metadata only; it does not read filing text, so to find filings by "
     "what they say, use `filings_search`.",
     "Returns metadata only; it does not read filing text."),
    ("it matches titles and company names only. Use `filings_search`, which "
     "searches the filings' text.",
     "it matches titles and company names only."),
    ("To find filings by what they say, use `filings_search`; by metadata, use "
     "`filings_list`.",
     "Search by filing text is not available here; to find filings by metadata, "
     "use `filings_list`."),
    (" Don't call `isins_retrieve` in a loop for multiple ISINs; use "
     "`companies_resolve_create` to resolve up to 500 identifiers in one call.",
     ""),
)

X402_PAY_BLOCK = '''

# ---------------------------------------------------------------------------
# x402 relay for the /mcp-pay tools
# ---------------------------------------------------------------------------
import mcp.types as _mcp_types
from fastmcp.exceptions import ToolError as _ToolError
from fastmcp.server.dependencies import get_context as _get_context
from fastmcp.tools.tool import ToolResult as _ToolResult

_X402_PAYMENT_META = "x402/payment"
_X402_RESPONSE_META = "x402/payment-response"
# The API refuses a PAYMENT-SIGNATURE header longer than this.
_X402_MAX_HEADER_CHARS = 16_384
# A markdown window always fits one tool result, with room for the header line.
_X402_MD_DEFAULT_LIMIT = 100_000
_X402_MD_MAX_LIMIT = 140_000


class _X402ErrorResult(_ToolResult):
    """A tool result with `isError` AND `structuredContent`.

    The x402 MCP transport sends PaymentRequired that way. FastMCP 2.14.7's
    ToolResult has no isError, and a raised ToolError carries text only, so this
    returns the MCP CallToolResult itself (FastMCP and the MCP SDK pass a
    CallToolResult through unchanged).
    """

    def __init__(self, data: dict, meta: Optional[dict] = None) -> None:
        super().__init__(
            content=[_mcp_types.TextContent(type="text", text=_json.dumps(data))],
            structured_content=data,
            meta=meta,
        )

    def to_mcp_result(self) -> Any:
        return _mcp_types.CallToolResult(
            content=self.content,
            structuredContent=self.structured_content,
            isError=True,
            _meta=self.meta,
        )


def _x402_payment() -> Optional[dict]:
    """The caller's `_meta["x402/payment"]`, or None."""
    try:
        request_context = _get_context().request_context
    except RuntimeError:
        return None
    meta = request_context.meta if request_context is not None else None
    payment = (getattr(meta, "model_extra", None) or {}).get(_X402_PAYMENT_META)
    if payment is None:
        return None
    if not isinstance(payment, dict):
        raise _ToolError('_meta["x402/payment"] must be a PaymentPayload object.')
    return payment


def _x402_b64(obj: Any) -> str:
    return base64.b64encode(_json.dumps(obj, separators=(",", ":")).encode()).decode()


def _x402_decode(value: Optional[str]) -> Optional[dict]:
    if not value or len(value) > _X402_MAX_HEADER_CHARS:
        return None
    try:
        data = _json.loads(base64.b64decode(value.strip(), validate=True))
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _x402_detail(response: httpx.Response) -> str:
    """The API's own error text, short. Its x402 refusals put it in `detail`.

    Only a 4xx refusal (402, 403, 409, 429, bad input) carries text a caller can
    act on; a 5xx or proxy error may carry internals, so it gets a fixed message.
    """
    if response.status_code >= 500:
        return f"upstream error ({response.status_code}); try again later"
    try:
        body = response.json()
    except ValueError:
        body = None
    text = ""
    if isinstance(body, dict):
        text = str(body.get("detail") or body.get("error") or "")
        if not text:
            # A validation 400 names the field: {"offset": ["Ensure ..."]}.
            text = "; ".join(f"{k}: {' '.join(map(str, v)) if isinstance(v, list) else v}"
                             for k, v in list(body.items())[:5])
    return _redact_opaque(sanitize_error_detail(text or response.reason_phrase or "error", 500))


def _x402_markdown_window(params: dict) -> dict:
    """Always ask for a window that fits one tool result."""
    params = dict(params)
    limit = params.get("limit")
    limit = _X402_MD_DEFAULT_LIMIT if limit is None else int(limit)
    if limit < 1:
        raise ToolInputError("limit must be >= 1")
    params["limit"] = min(limit, _X402_MD_MAX_LIMIT)
    return params


def _x402_body(response: httpx.Response) -> str:
    content_type = response.headers.get("content-type", "")
    if "json" in content_type:
        try:
            data = _scrub_response(response.json())
        except ValueError:
            # A proxy's error page or a cut-off body is not an answer.
            raise _ToolError("The API returned a malformed response; try again.") from None
        return f"```json\\n{_json.dumps(data, indent=2, ensure_ascii=False)}\\n```"
    total = response.headers.get("X-Total-Chars")
    if total is None:
        # Only the Markdown window is served as text, and it carries
        # X-Total-Chars; anything else (a proxy's HTML page) is not an answer.
        raise _ToolError("The API returned an unexpected response; try again.")
    offset = response.headers.get("X-Offset", "0")
    head = f"--- MARKDOWN CONTENT (from char {offset}, {len(response.text)} chars, of {total}) ---\\n"
    next_offset = response.headers.get("X-Next-Offset")
    if next_offset:
        head += (
            f"--- TRUNCATED. Call again with offset={next_offset} to continue "
            "(each call is a new payment). ---\\n"
        )
    return head + "\\n" + response.text


async def _x402_relay(url: str, params: dict) -> Any:
    """One keyless GET to the API, with the caller's payment if they sent one.

    No payment: the API answers 402 and its PaymentRequired goes back as an
    isError result. With a payment: the API verifies it, serves, settles, and
    its PAYMENT-RESPONSE goes back in `_meta["x402/payment-response"]`.
    """
    payment = _x402_payment()
    if url.endswith("/markdown/"):
        params = _x402_markdown_window(params)
    headers: dict[str, str] = {}
    if payment is not None:
        encoded = _x402_b64(payment)
        if len(encoded) > _X402_MAX_HEADER_CHARS:
            raise _ToolError('_meta["x402/payment"] is too large to be a payment.')
        headers["PAYMENT-SIGNATURE"] = encoded
    try:
        response = await _pay_client.get(url, params=params, headers=headers)
    except httpx.HTTPError as exc:
        logger.warning("x402 relay %s: %s", url, exc.__class__.__name__)
        message = "The FinancialFilings API could not be reached. Retry later."
        # A connect failure sent nothing; after that, the API may have the payment.
        if payment is not None and not isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
            message += (
                " The payment was sent and may still settle: wait a minute before "
                "retrying with a new payment."
            )
        raise _ToolError(message) from None

    settlement = _x402_decode(response.headers.get("PAYMENT-RESPONSE"))
    meta = {_X402_RESPONSE_META: settlement} if settlement is not None else None
    logger.info(
        "x402 relay %s status=%s paid=%s settled=%s",
        url, response.status_code, payment is not None,
        settlement.get("success") if settlement else None,
    )
    if 200 <= response.status_code < 300:
        if payment is not None and settlement is None:
            # The API sets PAYMENT-RESPONSE on every paid 2xx, pending included,
            # so this request was not served as an x402 one.
            logger.warning("x402 relay %s: paid call served without PAYMENT-RESPONSE", url)
        return _ToolResult(content=_x402_body(response), meta=meta)
    if response.status_code == 402:
        required = _x402_decode(response.headers.get("PAYMENT-REQUIRED"))
        if required is not None:
            return _X402ErrorResult(required, meta=meta)
        # A settle that definitely failed: nothing was charged and nothing is
        # served. The spec wants a PaymentRequired here, but the API sends no new
        # quote with it; without `accepts` a client does not pay again by itself,
        # and the next call (unpaid) gets a fresh quote.
        return _X402ErrorResult(
            {"error": _x402_detail(response), "settlement": settlement}, meta=meta
        )
    message = f"FinancialFilings API {response.status_code}: {_x402_detail(response)}"
    retry_after = response.headers.get("Retry-After")
    if retry_after:
        message += f" Retry after {retry_after} s."
    raise _ToolError(message)
'''


PAY_GET_TOOL_TEMPLATE = '''
@mcp_pay.tool(
    name="{{ func_name }}",
    tags={{ tags }},
    output_schema=None,
    annotations=ToolAnnotations(
        title="{{ title }}",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=False,
    ),
)
async def _pay_{{ func_name }}(
    {%- for param in params %}
    {{ param.name }}: {{ param.py_type }}{{ param.default_val }},
    {%- endfor %}
) -> Any:
    """{{ description }}"""
    try:
        query_params: dict[str, Any] = {
            {%- for param in params if param.is_query %}
            "{{ param.original_name }}": {{ param.name }},
            {%- endfor %}
        }
        {%- for param in params if param.is_query and param.csv_enum %}
        query_params["{{ param.original_name }}"] = _validate_csv_enum(
            {{ param.name }},
            ({% for v in param.csv_enum %}"{{ v }}", {% endfor %}),
            "{{ param.original_name }}",
        )
        {%- endfor %}
        for _pg_key in ("page_size", "page"):
            _pg_val = query_params.get(_pg_key)
            if _pg_val is not None and int(_pg_val) < 1:
                raise ToolInputError(f"{_pg_key} must be >= 1")
        if query_params.get("page_size") is not None:
            query_params["page_size"] = min(int(query_params["page_size"]), _MAX_PAGE_SIZE)
        path_params: dict[str, str] = {}
        {%- for param in params if param.is_path %}
        if {{ param.name }} is not None:
            path_params["{{ param.original_name }}"] = _validate_path_param(
                "{{ param.original_name }}", {{ param.name }}
            )
        {%- endfor %}
        url = "{{ path }}"
        if path_params:
            url = url.format(**path_params)
        return await _x402_relay(
            url, {k: v for k, v in query_params.items() if v is not None}
        )
    except ToolInputError as exc:
        raise _ToolError(str(exc)) from None
'''


FILE_FOOTER = '''

# ---------------------------------------------------------------------------
# Local dev entrypoint
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    # Pass the app object directly rather than an import string — the import
    # string form ("module:app") fails when this file is invoked as
    # `python -m src.financial_reports_mcp`, because the actual module path
    # is `src.financial_reports_mcp`, not `financial_reports_mcp`.
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8000")),
        log_level=os.environ.get("LOG_LEVEL", "info").lower(),
    )
'''


# ---------------------------------------------------------------------------
# MCP Resources block — long-form reference content (filing-type taxonomy,
# ISIC industry hierarchy, markdown-fetch strategy) that the assistant
# fetches on demand via resources/read. Kept out of instructions= so the
# per-session token cost stays low; the model loads only what it needs.
# Each resource returns a markdown string.
# ---------------------------------------------------------------------------
RESOURCES_BLOCK = '''

@mcp.resource(
    uri="fr://guide/filing-types",
    name="FinancialFilings filing-type taxonomy",
    description=(
        "All 30 filing-type codes the FinancialFilings backend uses, with "
        "categories and one-line descriptions. Read this whenever a user "
        "asks about a filing type that isn't in the top-6 inline list "
        "(10-K, 10-K-ESEF, IR, ER, MDA, DIRS) — e.g. ESG, governance, "
        "M&A, dividend notices, call transcripts, investor presentations."
    ),
    mime_type="text/markdown",
)
def _resource_filing_types() -> str:
    return (
        "# FinancialFilings filing-type codes (30 total)\\n\\n"
        "Pass these via the `type` query param (or `types` for several) on "
        "`filings_list`, or via `types` on `filings_search`. The first column "
        "is the code; the third is the "
        "FinancialFilings taxonomy category.\\n\\n"
        "## Form names are NOT codes — translate first\\n\\n"
        "\u26a0\ufe0f **This section is written for `filings_list`, and `filings_search` "
        "differs in two ways that point OPPOSITE directions \u2014 so do not carry "
        "either rule across.**\\n\\n"
        "- **Form names.** On `filings_list` a name that is not a code is "
        "REJECTED: the filter is an exact `code IN (...)`. On `filings_search` a "
        "regulator form name \u2014 `10-Q`, `8-K`, `20-F`, `S-1` \u2014 is ACCEPTED and "
        "searched as the type(s) its filings are filed under, and the result says "
        "how. So \\"translate first\\" is advice for `filings_list`, not a limit on "
        "`filings_search`.\\n"
        "- **Confirming the form.** The `search=` recipes and the "
        "`source_filing_type` check below are `filings_list` ONLY: "
        "`filings_search` has no `search` parameter and its rows carry the "
        "filing-type CODE, not `source_filing_type`. So there you can NARROW and "
        "you cannot CONFIRM \u2014 say the type is broader than the form, or re-run "
        "the filter through `filings_list` when the user asked for a specific "
        "one.\\n\\n"
        "The CODE TABLE itself applies to both.\\n\\n"
        "These codes are a cross-jurisdiction taxonomy, not form names. "
        "`type=10-Q` is not a code: an unknown code is rejected with a 400 "
        "that names it and, where one exists, suggests the replacement (the "
        "filter is an exact `code IN (...)`). Shares below measured on US "
        "filings over the 180 days to 2026-09-17.\\n\\n"
        "| You want (form) | Use | Note |\\n"
        "|---|---|---|\\n"
        "| 10-Q quarterly report | `IR` + `search=\\"10-Q\\"` | code alone is 92% 10-Q; title recall 94% |\\n"
        "| 20-F annual (foreign issuer) | `10-K` | 100% of 20-F |\\n"
        "| Form 4 insider transaction | `DIRS` + check `source_filing_type` | all Form 4 is DIRS, but DIRS is only 88.6% Form 4 |\\n"
        "| DEF 14A proxy statement | ⚠️ `PSI` + `search=\\"DEF 14A\\"` | NOT the code named `DEF 14A` — see below |\\n"
        "| 8-K material event | `search=\\"8-K\\"`, no `type` | 28 codes; see below |\\n"
        "| S-1 / 424B registration | `CAP` (53%), `RNS` (42%) | filter by date, then read titles |\\n\\n"
        "⚠️ **`DEF 14A` is a name collision, and it is the dangerous one.** "
        "The code spelled `DEF 14A` does NOT hold DEF 14A proxy "
        "statements — those are `PSI` (3,234 in 180d). The `DEF 14A` code "
        "holds remuneration content, mostly parsed from 8-Ks (88 in 180d). "
        "Asking for `DEF 14A` returns real filings that are the wrong ones, "
        "so this fails silently in both directions.\\n\\n"
        "**8-K has no single code** — it is classified by what the event IS, "
        "across 28 codes: `RNS` 28%, `ER` 28%, `MANG` 11%, `DVA` 11%, "
        "`CAP` 10%, `TAR` 3%. Omit `type` and pass `search=\\"8-K\\"` with the "
        "company + date range: `search` covers the filing TITLE, and 93% of "
        "8-K titles name the form. Same for 6-K (59% `RNS`).\\n\\n"
        "⚠️ **A code is BROADER than the form, so do not report a taxonomy "
        "result as form-exact.** `type=IR` alone returns the 8% of `IR` that "
        "is 6-K/424B3, and omitting `type` returns every filing in the window. "
        "Pair the code with `search=\\"<form>\\"` when the user asked for a "
        "specific form, and if you used the code alone, say so — "
        "\\"interim reports, which for US issuers are usually 10-Qs\\" is "
        "honest; calling them 10-Qs is not. Title recall measured on US "
        "filings: 10-Q 94%, 8-K 93%, DEF 14A 94%, **Form 4 only 9%**.\\n\\n"
        "⭐ **The exact answer is on the row: `source_filing_type`** carries "
        "the source's own label verbatim (\\"10-Q\\", \\"8-K\\", \\"DEF 14A\\", "
        "\\"4\\", \\"20-F\\") and is populated on 99.99% of US filings. Filter by "
        "code to narrow, then READ `source_filing_type` to confirm which rows "
        "are really the form asked for. It beats a title search on both "
        "counts and it is the only precise option for Form 4. **It is "
        "nullable** — null means the source published no label, so the form "
        "is UNCONFIRMED for that row; report it as unconfirmed rather than "
        "assuming the code.\\n\\n"
        "⚠️ **Form 4 is the case that needs it.** All Form 4 is `DIRS`, but "
        "`DIRS` is only **88.6%** Form 4: 8.9% is **Form 3** (initial "
        "statement of beneficial ownership — a HOLDINGS SNAPSHOT, not a "
        "transaction) and 1.4% Form 4/A. Returning `DIRS` as \\"insider "
        "transactions\\" mislabels roughly one row in nine. Titles cannot "
        "rescue this (9% recall); `source_filing_type` can. Use "
        "`source_filing_type in (\\"4\\", \\"4/A\\")` — `4/A` is an AMENDED "
        "Form 4, so a `4`-only filter silently drops it; label amendments as "
        "such, and filter to `4` alone only if the user asked for originals.\\n\\n"
        "| Code | Name | Category |\\n"
        "|---|---|---|\\n"
        "| 10-K | Annual Report (US + 20-F) | Financial Reporting & Info |\\n"
        "| 10-K-ESEF | Annual Report (ESEF, EU) | Financial Reporting & Info |\\n"
        "| IR | Interim / Quarterly Report | Financial Reporting & Info |\\n"
        "| ER | Earnings Release | Financial Reporting & Info |\\n"
        "| XLSX | Financial Supplement Data | Financial Reporting & Info |\\n"
        "| AR | Audit Report / Information | Financial Reporting & Info |\\n"
        "| MDA | Management Reports / MD&A | Management & Remuneration |\\n"
        "| MANG | Board/Management Information | Management & Remuneration |\\n"
        "| DEF 14A | Remuneration Information | Management & Remuneration |\\n"
        "| DIRS | Director's Dealing (insider transactions) | Management & Remuneration |\\n"
        "| SR | Environmental & Social Information (ESG) | ESG Information |\\n"
        "| CGR | Governance Information | ESG Information |\\n"
        "| CT | Call Transcript (earnings calls) | Investor Communication |\\n"
        "| IP | Investor Presentation | Investor Communication |\\n"
        "| RPA | Report Publication Announcement | Investor Communication |\\n"
        "| TAR | M&A Activity | M&A, Partnerships & Legal |\\n"
        "| LTR | Legal Proceedings Report | M&A, Partnerships & Legal |\\n"
        "| AGM-R | AGM Information | Annual General Meeting |\\n"
        "| DVA | Voting Results & Voting Rights | Annual General Meeting |\\n"
        "| PSI | Proxy Solicitation & Information Statement | Annual General Meeting |\\n"
        "| CAP | Capital/Financing Update | Debt Information |\\n"
        "| IRAT | Interest Rate Update/Notice | Debt Information |\\n"
        "| MRQ | Major Shareholding Notification | Equity Information |\\n"
        "| DIV | Notice of Dividend Amount | Equity Information |\\n"
        "| SHA | Share Issue/Capital Change | Equity Information |\\n"
        "| POS | Transaction in Own Shares | Equity Information |\\n"
        "| FS | Fund Information / Factsheet | Investment Vehicle Info |\\n"
        "| NAV | Net Asset Value | Investment Vehicle Info |\\n"
        "| DLST | Delisting Announcement | Listing/Delisting |\\n"
        "| RNS | Regulatory Filings | Other |\\n"
        "\\n"
        "If you need the source of truth at runtime (e.g. a new code was "
        "added since this resource was written), call `filing_types_list` "
        "— it returns the live list. A code absent from that list will match "
        "nothing silently, so check there before concluding a company has "
        "not filed something."
    )


@mcp.resource(
    uri="fr://guide/industry-classification",
    name="FinancialFilings industry classification (ISIC)",
    description=(
        "ISIC 4-level industry hierarchy used by the FinancialFilings "
        "backend, with all 22 sections and a peer-query recipe. Read "
        "this whenever a user asks about a sector, industry, peer "
        "comparison, peer median, or wants to screen companies by "
        "business activity."
    ),
    mime_type="text/markdown",
)
def _resource_industry() -> str:
    return (
        "# Industry classification (ISIC, 4 levels)\\n\\n"
        "Hierarchy from broad to specific:\\n"
        "- **Section**  (1 letter, 22 total)    drills down to →\\n"
        "- **Division** (2 digits, 87 total)    drills down to →\\n"
        "- **Group**    (3 digits, 258 total)   drills down to →\\n"
        "- **Class**    (4 digits, 463 total)   ← companies are tagged here\\n\\n"
        "There is NO `isic_class` field. A full company (`companies_retrieve`) "
        "carries `sector`, `industry_group`, `industry` and `sub_industry`; "
        "`companies_list` results carry only `sub_industry_code`. The 4-digit "
        "CLASS code is `sub_industry` / `sub_industry_code`.\\n\\n"
        "## Navigation\\n\\n"
        "The ISIC hierarchy endpoints are NOT exposed as tools on this "
        "server, so there is no code-lookup call available. To obtain a code: "
        "resolve a company you know is in the target industry "
        "(`companies_list?search=…`), then read its `sub_industry_code`, and "
        "use that as the filter value. The section table below is the only "
        "hierarchy reference on this surface.\\n\\n"
        "Filter companies by the ISIC hierarchy — the param name differs from "
        "the field name. `sub_industry` takes the 4-digit ISIC CLASS code "
        "(the value exposed as `sub_industry_code`); `industry` takes "
        "a Group code, `industry_group` a Division code, `sector` a Section "
        "code. There is no `isic_class` query param.\\n\\n"
        "## The 22 sections\\n\\n"
        "| Section | Activity |\\n"
        "|---|---|\\n"
        "| A | Agriculture, forestry & fishing |\\n"
        "| B | Mining & quarrying |\\n"
        "| C | Manufacturing |\\n"
        "| D | Electricity, gas, steam |\\n"
        "| E | Water, sewerage, waste |\\n"
        "| F | Construction |\\n"
        "| G | Wholesale & retail trade |\\n"
        "| H | Transportation & storage |\\n"
        "| I | Accommodation & food service |\\n"
        "| J | Publishing, broadcasting, media (note: this taxonomy keeps media here, NOT IT) |\\n"
        "| K | Telecom, IT, software, consultancy (note: software is K here, not J) |\\n"
        "| L | Financial & insurance |\\n"
        "| M | Real estate |\\n"
        "| N | Professional, scientific & technical |\\n"
        "| O | Administrative & support |\\n"
        "| P | Public administration |\\n"
        "| Q | Education |\\n"
        "| R | Human health & social work |\\n"
        "| S | Arts, sports, recreation |\\n"
        "| T | Other services |\\n"
        "| U | Households as employers |\\n"
        "| V | Extraterritorial organizations |\\n\\n"
        "## Peer / sector query recipe\\n\\n"
        "There is **no aggregator endpoint** — compute peer statistics "
        "manually:\\n\\n"
        "1. Resolve target company → get its `sub_industry` from "
        "`companies_retrieve` (or `sub_industry_code` from a list result).\\n"
        "2. `companies_list?sub_industry=<code>` → list of peers (pass the "
        "4-digit class code to `sub_industry`, not to `isic_class`).\\n"
        "3. For each peer, `companies_financials_retrieve` → the line "
        "item of interest.\\n"
        "4. Compute median / mean / quartiles in your response. NEVER "
        "aggregate across currencies — group peers by reporting "
        "currency first, or report per-currency aggregates separately.\\n"
        "5. State sample size explicitly: 'median across 12 peers with "
        "reported revenue in EUR' beats 'industry median'.\\n\\n"
        "## Combining with country filter\\n\\n"
        "For \\"semiconductor manufacturers in Asia\\" — first identify the "
        "ISIC class (drill: Section C → Division 26 → Group 261 → Class "
        "for semiconductors — resolve a known semiconductor issuer and read "
        "its `sub_industry_code`, since there is no ISIC lookup tool here), "
        "then "
        "`companies_list?sub_industry=<4-digit-class-code>&countries=<ISO2>` "
        "(note: `countries` is plural — there is no `country` param — and the "
        "4-digit class code goes to `sub_industry`; `isic_class` is neither a "
        "param nor a field)."
    )


@mcp.resource(
    uri="fr://guide/markdown-strategy",
    name="FinancialFilings markdown-fetch strategy",
    description=(
        "When and how to use filings_markdown_retrieve effectively. "
        "Covers (1) processing_status as a hint, never a selection gate "
        "(null means unknown), (2) fallback from companies_financials_retrieve "
        "when a line item is missing, (3) pagination semantics. Read "
        "before fetching markdown content."
    ),
    mime_type="text/markdown",
)
def _resource_markdown() -> str:
    return (
        "# Markdown-fetch strategy\\n\\n"
        "## When to use filings_markdown_retrieve\\n\\n"
        "For segment figures, resolve the company "
        "with `companies_list`, then use `companies_segments_retrieve` with its "
        "integer id and `axis=\\"business\\"` or `axis=\\"geographic\\"` (40 credits per call). "
        "Cite each value's `source_filing`, period and currency. If coverage "
        "is missing, find the relevant report with `filings_list`. For a "
        "specific filing's wording or figures, go directly to "
        "`filings_markdown_search` with its filing id and search the segment "
        "note. Missing figures are unknown, never zero.\\n\\n"
        "Markdown has *broader* coverage than the normalised financials "
        "dataset. Reach for it when:\\n\\n"
        "- `companies_financials_retrieve` returns null/missing for a "
        "line item the user asked for (debt schedules, "
        "non-IFRS metrics, capex breakdowns, etc.).\\n"
        "- The user wants a *section* of a filing (risk factors, MD&A, "
        "going concern, climate disclosures) — use the "
        "/find_filing_section slash command.\\n"
        "- The user wants verbatim language from the filing.\\n\\n"
        "Do NOT reach for markdown when:\\n\\n"
        "- The user wants a single normalised KPI for a single period "
        "and `companies_financials_retrieve` has it.\\n"
        "- The user just wants to know what was filed and when — use "
        "/summarize_recent_filings instead.\\n\\n"
        "## Sharing a filing link with a human\\n\\n"
        "You (the model) fetch filing text with filings_markdown_retrieve("
        "filing_id) — you never need a URL for that. When a *human* needs "
        "to open a filing, hand them a PUBLIC link: `viewer_url` (the "
        "interactive web page) or the raw file (`document_url` on default "
        "`filings_list` rows; `document` on `view='full'` rows and on "
        "`filings_retrieve`). If a row's `processing_status` is PENDING, "
        "QUEUED, PROCESSING, FAILED or SKIPPED and its `file_extension` is "
        "not PDF, HTML, HTM or XHTML, the web page has nothing to show yet, "
        "so hand them the raw file link instead of `viewer_url`; if that link "
        "is null, say no file link is available yet rather than inventing "
        "one. A null status tells you nothing: keep "
        "`viewer_url`. NEVER give "
        "a user an `/api/...` URL — including the auth-gated markdown "
        "endpoint and the paginated `next`/`previous` links — those "
        "require credentials and return 403 for an unauthenticated "
        "person.\\n\\n"
        "## processing_status: a hint, never a selection gate\\n\\n"
        "Rows from `filings_list` (either view) and the `filings_retrieve` "
        "response carry `processing_status`. It can still be null on a "
        "row. Values: `COMPLETED` (markdown available), `PENDING`, "
        "`QUEUED`, `PROCESSING`, `FAILED`, `SKIPPED`.\\n\\n"
        "- It is NOT a filings_list filter.\\n"
        "- Never gate filing selection on it: pick the newest row that "
        "matches the type you want. A null/absent value means UNKNOWN, not "
        "'not ready' — proceed with `filings_markdown_retrieve`.\\n"
        "- When it IS present and is not `COMPLETED`, that filing has no "
        "markdown available (it may still be processing, or may never get "
        "any — e.g. `SKIPPED`/`FAILED`). If the user asked for THAT filing "
        "(e.g. the latest), say so rather than silently answering from an "
        "older one; otherwise the next-newest matching row may do.\\n"
        "- Otherwise use it only to explain a markdown call that fails with "
        "a not-found error: no markdown is available for that filing, and "
        "the error alone does not say whether it ever will, so do not "
        "promise it. Any other error is about access or availability.\\n\\n"
        "## Pagination\\n\\n"
        "To read one SECTION of a long filing, call "
        "`filings_markdown_outline(filing_id)` first: it lists the headings "
        "with character offsets, and `filings_markdown_retrieve` at a "
        "heading's offset starts at that heading. Page only when the outline "
        "has nothing usable.\\n\\n"
        "Long filings (annual reports can run to hundreds of pages) come back "
        "paginated. `filings_markdown_retrieve` accepts `offset` and "
        "`limit` (default limit 50000 chars, per-call cap 150000). "
        "When the response contains a truncation marker, call again "
        "with an increased `offset` until the marker is gone, you've "
        "located the section you needed, or you have made 10 calls — "
        "then stop and say the document was truncated.\\n\\n"
        "Don't blindly fetch every page — if you've found the answer "
        "(e.g. located the risk-factor section the user asked for), "
        "stop.\\n\\n"
        "## Markdown-fallback workflow\\n\\n"
        "User asks: \\"What's Roche's free cash flow for FY2024?\\"\\n\\n"
        "1. resolve: `companies_list?search=Roche` → company id.\\n"
        "2. try the structured path: `companies_financials_retrieve("
        "company_id, fiscal_year=2024)`.\\n"
        "3. if levered_free_cash_flow_cf is null/missing in that response: "
        "`filings_list?company=<id>&types=10-K,10-K-ESEF"
        "&ordering=-release_datetime&page_size=10`, then take the newest "
        "row. If its processing_status is present and not 'COMPLETED' it "
        "has no markdown available — say so, and use the next-newest only if an "
        "older filing still answers the question. A null/absent value is "
        "not a reason to skip.\\n"
        "4. `filings_markdown_retrieve` on that filing_id, paginate "
        "until you hit the cash-flow statement.\\n"
        "5. Extract the value, cite the filing (type + release_datetime "
        "+ page-ish location)."
    )
'''


# ---------------------------------------------------------------------------
# MCP Prompts block — appended after tool functions, before FILE_FOOTER.
# Each prompt is a typed server-defined slash command that guides the
# assistant through a recurring analytical workflow over the FR tools.
# Adding a prompt here = remember to add it to EXPECTED_PROMPTS in
# tests/eval/test_prompts_deterministic.py so the deterministic suite
# verifies it stays registered.
# ---------------------------------------------------------------------------
# Synthetic huge-filing search tool (not OpenAPI-derived). Fetches a filing's full
# markdown once and returns only the passages matching a query — so the model can jump
# to a figure in a 200-page filing instead of paging the whole thing into context.
MARKDOWN_SEARCH_TOOL_BLOCK = '''

# Batch bounds. A model will happily pass 500 filing_ids; each fetch pulls the
# WHOLE document (there is no server-side search endpoint — see
# financial-reports/web#8000), so the batch is bounded three ways: how many
# filings, how many bytes in total, and how long the whole call may take.
# THE ENDPOINT'S OWN CAP, and the number is no longer ours to choose. It was 20
# while this tool downloaded each filing and scanned it here: 20 x 10 MB against
# a 50 MB shared budget was the most that could be read inside one call's wall
# clock without starving the later workers. ⇒ The constraint that SET the number
# was the byte budget, and the move onto POST /filings/markdown/search/ (#213)
# deletes that budget, so leaving 20 in place would have been a limit preserved
# past its reason -- the shape of stale-constant that reads as deliberate because
# it is a round number with a comment above it. 50 is the request serializer's
# `maxItems` on `filing_ids`, read from the committed snapshot rather than
# assumed; sending 51 is a 400, so this cap is what turns an over-long list into
# the dropped-ids NOTE below instead of an upstream error.
_BATCH_MAX_FILINGS = 50
# `max_hits_per_filing` is 1-10 at the endpoint (it was 1-5 here, because every
# extra hit was 475 more characters of a locally-scanned document). The server
# bounds the snippets; what still has to be bounded HERE is the result string --
# see _BATCH_MAX_RESULT_CHARS, whose arithmetic changed with these two numbers.
_BATCH_MAX_HITS_PER_FILING = 10
# ⛔ THREE BOUNDS WERE DELETED HERE BY #213 AND THEIR ABSENCE IS THE POINT, SO
# THEY ARE NAMED RATHER THAN SILENTLY DROPPED: _BATCH_MAX_FILING_BYTES,
# _BATCH_CONCURRENCY, _BATCH_MAX_TOTAL_BYTES and _BATCH_DEADLINE_SECONDS existed
# because this tool moved whole documents across this hop to return ~440
# characters. The reservation-with-refund, its condition variable, the
# `inflight` counter and the wait-before-declaring-the-budget-spent all existed
# to stop THAT machinery reporting a false skip. The search now happens at the
# API, so there is no download, no shared byte budget, no concurrency to manage
# and no local deadline to cut a read in half.
# ⇒ What this retires is not complexity but a WHOLE CLASS OF FALSE ABSENCE. A
# byte cap could cut a document mid-way, so a miss was UNKNOWN and had to be
# hedged ("searched only in part", "the rest is UNKNOWN", and a filing that was
# both matched and truncated). The server reads the whole document, so a
# `no_match` is now an ABSENCE and there is nothing left to hedge -- the same
# trade #166 made for the single-filing tool, arriving here fourteen days later.
# The endpoint keeps its own deadline and byte budget and reports them PER PAIR
# as `skipped` with a `reason`, which is strictly better than a client-side cap
# whose effect had to be inferred from a byte count.
#
# A bound on the thing that LEAVES, which the endpoint cannot cap for us.
# The server returns up to `max_hits_per_filing` snippets of ~440 characters per
# (filing, query) pair, so the output grows as 50 filings x 10 hits x ~480
# characters ≈ 240,000 — over this ceiling by itself at the maximum hit cap,
# before the query echo. ⚠ BOTH TERMS GREW WITH #213: the filing cap went 20 ->
# 50 and the hit cap 5 -> 10, so the worst case is 5x what this comment used to
# describe and the budget below went from a guard that rarely fired to one that
# fires at the documented maximum. 150k is Claude.ai's documented ceiling, the
# same number filings_markdown_retrieve clamps `limit` to; past it the HOST
# truncates, from the end, with no signal to anyone.
# Which is the actual damage: the per-filing hit details used to be emitted
# BEFORE the "No match" / "Searched only in part" / "Not searched" blocks, so a
# host-side truncation deleted precisely the disclosure that separates a real
# absence from an unread filing. The budget below is therefore paired with an
# ORDERING — the small, bounded status blocks go first and are never dropped —
# and the only thing it can omit is hit detail, which it announces.
_BATCH_MAX_RESULT_CHARS = _MAX_RESULT_CHARS
# Headroom kept back so the omission notice always fits. Without it the budget
# could be spent entirely on hit detail and the one line explaining the omission
# would be the thing omitted — a bound that hides its own operation.
_BATCH_OMITTED_NOTICE_CHARS = 400


def _md_candidates(raw: str) -> list:
    """Query spellings to try, THE TYPED ONE FIRST.

    Filings render figures with thousands separators ("19,409"), so a query of
    "19409" must also try the comma form or it misses every number in the
    document.

    ⛔ TYPED-FIRST, NOT BARE-FIRST, AND THE ORDER IS LOAD-BEARING TWICE OVER.
    This returned the bare form first whatever the user typed, so "19,409" was
    searched as "19409".
      1. It is wrong on its own terms: web#8990 measured that bare-first
         returned ONE bare hit on a document holding both forms where TWO
         literal ones existed. A user who types the separators means them.
      2. And once the tool asks the API's search endpoint (#166) rather than
         scanning locally, the server applies its OWN literal-first rule to the
         `q` IT RECEIVES — so sending the bare form first would make the server
         search bare-first and silently undo web#8990's fix. The server cannot
         prefer a spelling it was never sent.
    The other spelling stays as the FALLBACK, which is the point of the helper.
    """
    bare = raw.replace(",", "")
    if bare.isdigit() and len(bare) >= 4:
        comma = format(int(bare), ",")
        # `raw` first: whichever of the two the caller actually typed.
        return [raw, bare] if raw == comma else [raw, comma]
    return [raw]


_QUERY_ECHO_CHARS = 200


def _echo_query(raw: str) -> str:
    """`repr()` of the query for display, BOUNDED.

    Every result line that quotes the query back is otherwise unbounded in the
    caller's own input: the schema is `query: str` with no maximum, so a
    200,000-character query echoed in a headline passes the host's result
    ceiling before a single hit is added — and host truncation then hides the
    per-filing outcomes, which is the failure the batch's result budget exists
    to prevent. The budget could not see it because the headline is emitted
    unconditionally, and the comment on that budget called the headline "fixed
    prose" (SPECHT round 13).

    The SEARCH still uses the full term — only the echo is cut — so this cannot
    change what matches. The real length is reported, because a silently
    shortened echo would make two different long queries look identical in the
    output.
    """
    if len(raw) <= _QUERY_ECHO_CHARS:
        return repr(raw)
    return (
        repr(raw[:_QUERY_ECHO_CHARS])
        + f" (query truncated for display; {len(raw)} chars total)"
    )


# Near matches (web: markdown_window.near_matches). On a miss the API also
# returns up to 3 passages holding most of the query's content words, so an
# agent can read around them instead of guessing a new phrasing (most measured
# zero-hit queries are wording the filing does not use verbatim: "cash paid for
# interest" where it says "interest paid"). They are APPROXIMATE, never hits:
# a search that returns only near matches is still a miss, counted as one here
# (record_result_count) and billed as one upstream (free under misses-free).
# The field is read with .get(): an API that predates it simply has none, and
# the output is then exactly what it was.
_NEAR_MATCH_HEADER = (
    "Closest passages -- APPROXIMATE, NOT matches: the filing does not contain the "
    "query as written, but each passage holds some of its words (listed). Read "
    "around an offset with filings_markdown_retrieve to see whether the filing says "
    "the same thing in other words:"
)


def _near_matches(payload_or_row) -> list:
    """The `near_matches` list of a search response or batch row, else []."""
    near = (payload_or_row or {}).get("near_matches")
    if not isinstance(near, list):
        return []
    return [n for n in near if isinstance(n, dict)]


# The API sends at most 3 near matches of ~740 characters; these bound what a
# malformed or future response could make either tool emit.
_NEAR_SNIPPET_CHARS = 1_000
_NEAR_WORDS_SHOWN = 20


def _near_words(value) -> str:
    """A near match's word list for display; anything but a list shows nothing."""
    if not isinstance(value, list):
        return ""
    return ", ".join(str(w) for w in value[:_NEAR_WORDS_SHOWN])


def _near_match_lines(near: list, limit: int) -> list:
    """One labelled block per near match, at most `limit` of them."""
    lines = []
    for n in near[:limit]:
        has = _near_words(n.get("matched_words"))
        lacks = _near_words(n.get("missing_words"))
        label = f"--- approximate, near offset {n.get('offset')} (has: {has or '-'}"
        if lacks:
            label += f"; missing: {lacks}"
        snippet = str(n.get("snippet") or "")[:_NEAR_SNIPPET_CHARS]
        lines.append(f"{label}) ---\\n...{snippet}...")
    return lines


def _near_section(fids: list, near_by_fid: dict, cap: int, room: int, show: bool) -> list:
    """The batch's near-match lines for the no-match filings `fids`, in at most
    `room` characters (each line costs its length plus a newline).

    Whole filings are dropped from the end until the section, plus a notice
    naming what was dropped, fits; failing that the notice loses its ids, and
    failing that the section is empty. So it can never push the result past the
    ceiling, and never drops anything but near-match text."""
    header = (
        "\\nNo-match filings, closest passages -- APPROXIMATE, NOT matches: the "
        "query is not in these documents as written, but each passage holds "
        "some of its words (listed):"
    )
    blocks = []
    if show:
        for fid in fids:
            block = [f"\\n=== filing {fid} — no match ==="]
            block.extend(_near_match_lines(near_by_fid[fid], cap))
            blocks.append((fid, block))

    def cost(lines):
        return sum(len(line) + 1 for line in lines)

    def notice(left_out, with_ids=True):
        text = (
            f"\\nNOTE: closest passages for {len(left_out)} no-match filing(s) "
            "omitted to stay under the result ceiling"
        )
        if with_ids:
            text += "; filings_markdown_search on one of them lists them: " + ", ".join(
                str(f) for f in left_out
            )
        return text

    while True:
        kept = {fid for fid, _block in blocks}
        left_out = [f for f in fids if f not in kept]
        section = [header] + [line for _fid, block in blocks for line in block] if blocks else []
        if left_out:
            section = section + [notice(left_out)]
        if cost(section) <= room:
            return section
        if blocks:
            blocks.pop()
            continue
        for fallback in ([notice(left_out, with_ids=False)], []):
            if cost(fallback) <= room:
                return fallback


@mcp.tool(
    tags={"Filings"},
    annotations=ToolAnnotations(
        title="Search Filing Document",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
@subscription_required
async def filings_markdown_search(
    filing_id: Annotated[
        int,
        Field(
            description="Integer filing ID from filings_list or filings_search. Use filing_id (not id)."
        ),
    ],
    query: Annotated[
        str,
        Field(
            description="Single search term or short phrase (max 200 chars). Use query (not queries or q)."
        ),
    ],
    max_hits: Annotated[
        int,
        Field(
            description="Maximum matching snippets to return (default 5, max 10)."
        ),
    ] = 5,
) -> str:
    """Search ONE filing's processed Markdown for `query` and return ONLY the matching
    passages with their character offsets (e.g. query='going concern'). Use it INSTEAD
    of paging a long filing. Best for what only the document has: disclosures, risk and
    policy language, commitments, auditor and going-concern wording, and the sentence
    around a number. Before you have a filing, find the ones that say something
    with filings_search.
    FOR A COMPANY-AND-PERIOD LINE ITEM — revenue, assets, cash flow, EPS and the rest
    — CALL companies_financials_retrieve FIRST: it returns those as structured values
    with their period and currency, which grepping a document cannot give you.
    STAY HERE INSTEAD when the question is what a PARTICULAR filing reported. That
    tool picks ONE statement per fiscal year, period and statement type across every
    filing that reports them, so a later restatement can come back in place of the
    filing you named — a wrong citation rather than a missing one.
    AND COME BACK HERE whenever that call does not answer: no coverage, an empty line
    item, or a refusal for your plan. A value that is absent or unavailable there is
    not an absent fact, and the figure is usually in the document.
    Case-insensitive substring match, and a phrase of two or more words ALSO matches
    where the conversion split it across lines, table cells or pages, or ran its words
    together -- so quote the phrase as it reads in the filing, not as the page laid it
    out. Exact hits come first in document order, then those split ones; `total_hits`
    counts both. Each hit shows ~440 chars of context and an offset you can pass to
    filings_markdown_retrieve to read more around it. `query` is at most 200 characters
    -- search a distinctive phrase, not a whole passage. When NOTHING matches, it lists
    up to 3 closest passages, marked APPROXIMATE (they hold most of the query's words,
    e.g. "interest paid" for "cash paid for interest"): read around them, but they are
    not matches.
    ARGUMENTS: `filing_id` (not `id`) and ONE `query` string (not `queries`); for
    the same query across several filings use filings_markdown_search_batch."""
    try:
        _require_auth_context()
        if not isinstance(filing_id, int) or filing_id <= 0:
            raise ToolInputError("filing_id must be a positive integer")
        if not query or not query.strip():
            raise ToolInputError("query must be a non-empty string")
        raw = query.strip()
        if len(raw) > _MAX_QUERY_CHARS:
            raise ToolInputError(
                f"query must be at most {_MAX_QUERY_CHARS} characters "
                f"(got {len(raw)}). Search a distinctive phrase from it "
                "instead: the matcher tolerates the conversion's line, cell "
                "and page breaks inside a phrase, so quote the phrase as it "
                "reads rather than padding it out to a whole passage."
            )
        try:
            cap = max(1, min(int(max_hits), 10))
        except (TypeError, ValueError):
            raise ToolInputError("max_hits must be an integer between 1 and 10")
        # SERVER-SIDE SEARCH (#166). This used to fetch /markdown/ in FULL — up
        # to _MAX_FILING_BYTES — and scan here, moving 10 MB to return ~440
        # characters. The API's own endpoint does the same match, so the bytes
        # stop crossing this hop. Its contract, taken from the COMMITTED
        # snapshot (`/filings/{id}/markdown/search/`, refreshed in #214) rather
        # than paraphrased, so this comment cannot drift from the thing it
        # describes: case-insensitive substring match; a phrase of two or more
        # words ALSO matches where the conversion split it across lines, table
        # cells or pages, or ran its words together (web#10487, live
        # 2026-11-17); exact hits first in document order, then those split
        # ones; ~440 chars of context and an offset for
        # filings_markdown_retrieve; and total_hits over the whole document,
        # counting both kinds.
        #
        # ⭐ AND IT RETIRES A FALSE-ABSENCE CLASS RATHER THAN RELOCATING ONE: the
        # byte cap could cut a document, so a miss here was UNKNOWN and had to
        # be hedged. The server reads the whole document, so a miss is now an
        # ABSENCE and there is no truncation left to disclose.
        #
        # total_hits is also EXACT. Scanning cap+1 could only ever say "more
        # than cap", and ~46-58% of live calls land exactly ON the cap.
        #
        # The thousands-comma fallback stays CLIENT-side because the endpoint
        # documents no numeric normalisation: a figure renders as "19,409", so a
        # query of "19409" must try both spellings. One request per candidate,
        # stopping at the first that hits — free on a filing already read today,
        # because the day-dedup keys on (user, filing) and not on the endpoint
        # (web #5691; filing-markdown-search is LEVEL_2, same as the download).
        payload = None
        typed_payload = None  # the first candidate's: the spelling the caller typed
        # Each CANDIDATE crosses the wire, not `raw` — so the length bound has to
        # be applied here too. SPECHT S2 (2/3 phrasings) on the commit that added
        # the input guard, and it was a defect that guard INTRODUCED: a 151-digit
        # query is 151 chars and passes, but its thousands-comma spelling is 201
        # and the server 400s it. Typed-first ordering guarantees `raw` is the
        # first candidate and `raw` is already <= the bound, so filtering can
        # never empty the list.
        candidates = [
            c for c in dict.fromkeys(_md_candidates(raw))
            if len(c) <= _MAX_QUERY_CHARS
        ]
        for cand in candidates:
            response = await _api_get(
                f"/filings/{filing_id}/markdown/search/",
                params={"q": cand, "max_hits": cap},
            )
            if response.is_error:  # 4xx/5xx only — 204/206 are not failures
                body_text = response.text[:_MAX_ERROR_BODY]
                miss = _markdown_unavailable_result(
                    response, body_text, filing_id=filing_id
                )
                if miss is not None:
                    return miss
                _raise_upstream_text_error(response, body_text)
            payload = response.json()
            if typed_payload is None:
                typed_payload = payload
            if payload.get("hits"):
                break
        # ⛔ `snippet`, NOT `context`. The endpoint has returned
        # `hits: [{offset, snippet}]` since it shipped (web filings/markdown_window.py
        # `search`, docs/API.md); this read `context`, a key the API never sends, so
        # every hit rendered as an empty `......` -- an offset with no text. The
        # tests mocked the same wrong key, so they agreed with the code and not the
        # API. Measured in prod: ~75 characters of tool output per hit over the 14
        # days to 2026-11-20, where a ~440-character snippet would give ~480.
        hits = [
            (h.get("offset"), h.get("snippet") or "")
            for h in (payload.get("hits") or [])
        ][:cap]
        total_hits = payload.get("total_hits")
        total_chars = payload.get("total_chars")
        record_result_count(len(hits))
        if not hits:
            miss = (
                f"No match for {_echo_query(query)} in filing {filing_id} "
                f"({total_chars} chars searched, all of it)."
            )
            # From the spelling the caller TYPED, as the batch does: for "19409"
            # the passages closest to "19409", not to the comma form tried after.
            near = _near_matches(typed_payload) or _near_matches(payload)
            if near:
                return "\\n".join([f"{miss} {_NEAR_MATCH_HEADER}", *_near_match_lines(near, cap)])
            return (
                f"{miss} "
                "Try a shorter or different query (e.g. a single key term), or page the "
                "document with filings_markdown_retrieve."
            )
        suffix = ""
        # #175 RETIRED THIS CAVEAT AT THE SOURCE. It existed because
        # filings_markdown_search read the whole document server-side while
        # filings_markdown_retrieve stopped at _MAX_FILING_BYTES, so a hit past
        # that cap named a passage retrieve could not fetch -- and the offset is
        # in CHARACTERS while the cap was in BYTES, which needed three bands
        # (certainly unreachable / certainly reachable / density-dependent).
        #
        # retrieve now windows upstream on the SAME character offsets, so every
        # hit this tool reports is fetchable and there is nothing to disclose.
        # Removing the warning is part of the fix, not housekeeping: leaving it
        # would tell a model a passage is out of reach when it is not, which
        # sends it away from text it can read.
        if isinstance(total_hits, int) and total_hits > len(hits):
            # Exact, not "more than the cap": the server counted every match, so
            # the caller learns HOW MANY were hidden rather than that some were.
            suffix += (
                f" — hit cap reached, {total_hits} match(es) exist in total, "
                f"showing the first {len(hits)}"
            )
        parts = [f"{len(hits)} match(es) for {_echo_query(query)} in filing {filing_id} "
                 f"(document is {total_chars} chars){suffix}:"]
        for off, span in hits:
            parts.append(f"\\n--- match near offset {off} ---\\n...{span}...")
        return "\\n".join(parts)
    except UpstreamHTTPError:
        # See #104 — must stay an error, not become a successful string result.
        raise
    except ToolInputError as exc:
        return _safe_error("filings_markdown_search", exc)
    except Exception as exc:
        logger.exception("filings_markdown_search failed")
        return _safe_error("filings_markdown_search", exc)


@mcp.tool(
    tags={"Filings"},
    annotations=ToolAnnotations(
        title="Search Many Filings at Once (Batch)",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
@subscription_required
async def filings_markdown_search_batch(
    filing_ids: Annotated[
        list[int],
        Field(
            description="Required non-empty list of integer filing IDs (up to 50), e.g. [12345, 67890]. Use filing_ids (not filing_id or ids)."
        ),
    ],
    query: Annotated[
        str,
        Field(
            description="Single search term or short phrase (max 200 chars). Use query (not queries or q)."
        ),
    ],
    max_hits_per_filing: Annotated[
        int,
        Field(
            description="Maximum matching snippets returned per filing (default 3, max 10). Use max_hits_per_filing (not max_hits)."
        ),
    ] = 3,
) -> str:
    """Search ONE query across SEVERAL filings in a single call — use this instead of
    calling filings_markdown_search once per filing when you are checking the same term
    across a set you already hold (e.g. the same disclosure across a company's filings).
    To find WHICH filings or companies mention it, call filings_search first: it
    searches the indexed text of all filings in one call (heed its warning if it
    stopped early), and this tool only the ones you list.
    SAME RULE AS THE SINGLE-FILING TOOL: for a company-and-period line item, call
    companies_financials_retrieve first — per company, not as a sweep here, which
    costs a read per filing. Stay here when the question is what a PARTICULAR filing
    reported: that tool may answer with a later restatement of the period instead.
    And come back here whenever it does not answer — no coverage, an empty line item,
    or a refusal for your plan; unavailable there is not absent.
    Case-insensitive, and SAME MATCHER AS filings_markdown_search: a phrase of two or
    more words also matches where the conversion split it across lines, table cells or
    pages, or ran its words together, and a number also matches its thousands-separator
    spelling. So a miss here means what a miss there means — you do not need to re-run
    it through the single-filing tool to trust it.
    Each filing comes back with ONE outcome, and they are NOT interchangeable: matched;
    NO MATCH, which means the whole document was searched and the term is not in it, the
    only outcome that is evidence of absence; UNAVAILABLE, meaning we could not search
    that filing at all; NOT SEARCHED, meaning it was dropped from this request —
    retry those; and, only for a numeric query, SEARCHED FOR ONLY SOME SPELLINGS,
    where one spelling of the number was searched and another was not, so the
    filing is unresolved rather than clear. Treat the last three as UNKNOWN, never
    as 'no match'. A NO MATCH filing may also list its closest passages, marked
    APPROXIMATE (most of the query's words, not a match). Hits carry
    character offsets you can pass to filings_markdown_retrieve, and the match count is
    the exact total in the document even when only the first few are shown.
    Max 50 filings per call.
    This searches only the filings you name — it does NOT search the whole corpus, so a
    'no match' result says nothing about filings outside your list.
    ARGUMENTS: `filing_ids` (non-empty list of integer filing IDs, not `filing_id`/`ids`),
    ONE `query` string (not `queries`/`q`), and `max_hits_per_filing` (not `max_hits`)."""
    try:
        _require_auth_context()
        if not isinstance(filing_ids, list) or not filing_ids:
            raise ToolInputError("filing_ids must be a non-empty list of positive integers")
        if not query or not query.strip():
            raise ToolInputError("query must be a non-empty string")
        if len(query.strip()) > _MAX_QUERY_CHARS:
            # ⛔ A REGRESSION THE MOVE INTRODUCES, AND THE SINGLE-FILING TOOL
            # ALREADY PAID FOR IT (see _MAX_QUERY_CHARS' own comment): while this
            # tool scanned locally, ANY query length worked and an over-long one
            # was a harmless no-op. Now it crosses the wire, where `queries`
            # items are `maxLength: 200` -- so without this guard the length
            # filter below would drop the only candidate, send `queries: []`
            # against a `minItems: 1` serializer, and turn a free local miss into
            # an upstream 400 after a round trip. Validated HERE so it costs
            # nothing and the message names the limit.
            # ⚠ The filter below canNOT substitute for this check: `raw` is
            # always the first candidate, so a filter that drops it empties the
            # list rather than falling back to anything.
            raise ToolInputError(
                f"query must be at most {_MAX_QUERY_CHARS} characters "
                f"(got {len(query.strip())}). Search a distinctive phrase from it "
                "instead: the matcher tolerates the conversion's line, cell "
                "and page breaks inside a phrase, so quote the phrase as it "
                "reads rather than padding it out to a whole passage."
            )
        seen = {}
        for fid in filing_ids:
            if not isinstance(fid, int) or isinstance(fid, bool) or fid <= 0:
                raise ToolInputError(f"filing_ids must be positive integers (got {fid!r})")
            seen[fid] = None
        ordered = list(seen)
        dropped = max(0, len(ordered) - _BATCH_MAX_FILINGS)
        ordered = ordered[:_BATCH_MAX_FILINGS]
        try:
            cap = max(1, min(int(max_hits_per_filing), _BATCH_MAX_HITS_PER_FILING))
        except (TypeError, ValueError):
            raise ToolInputError(
                "max_hits_per_filing must be an integer between 1 and "
                f"{_BATCH_MAX_HITS_PER_FILING}"
            )

        raw = query.strip()
        # SERVER-SIDE SEARCH (#213), the batch half of #166. This used to fetch
        # /markdown/ in full for every filing and scan each one here, under a
        # shared byte budget, a per-filing cap, a concurrency semaphore and a
        # local deadline — see the retired constants above for what that cost in
        # false skips. The API's own batch endpoint searches all of them, so the
        # documents stop crossing this hop.
        #
        # ⭐ AND IT CLOSES A DIVERGENCE RATHER THAN MOVING ONE. Until now the two
        # search tools used DIFFERENT matchers: the single one has been on the
        # API's endpoint since #173, and this one scanned locally with
        # _md_scan_hits, which never learned the split-phrase matching web#10487
        # shipped. So a phrase the single tool found could be missed here on the
        # same filing, and the tool had to SAY SO in its own description. Both
        # now reach `markdown_window.search_query` — verified structurally, one
        # real call site each in `filings/api_views.py` and
        # `filings/markdown_batch.py`, not taken from the prose in either file
        # that claims they are shared. ⇒ The warning comes out of the
        # description, which is the fix and not housekeeping: a model told a miss
        # here is unreliable re-runs 50 single searches to confirm it.
        #
        # THE COMMA FALLBACK RIDES ALONG FREE, where it used to cost a round
        # trip. The endpoint takes up to THREE queries and bills a filing at most
        # once however many of them it is searched for, so both spellings of a
        # number go in ONE request as two queries, and the per-pair rows say
        # which one matched. The old client-side loop issued one request per
        # candidate and stopped at the first hit — which cannot work across 50
        # filings anyway, because the typed form may hit filing A while only the
        # bare form hits filing B. Per-filing selection below is strictly more
        # correct than the global stop-at-first it replaces.
        candidates = [
            c for c in dict.fromkeys(_md_candidates(raw))
            if len(c) <= _MAX_QUERY_CHARS
        ]
        response = await _api_post(
            "/filings/markdown/search/",
            slot_ctx=_batch_user_slot,
            json={
                "filing_ids": ordered,
                "queries": candidates,
                "max_hits_per_filing": cap,
            },
        )
        if response.is_error:  # 4xx/5xx only — 204/206 are not failures
            # One request now, so there is no per-filing degradation to do and
            # nothing to protect: an upstream failure here failed the WHOLE
            # batch. It must stay an error rather than becoming "0 match(es)
            # across 50 filing(s)", which is the #104 false-absence contract and
            # the reason the old code re-raised account-wide 401/403/429 out of
            # its workers.
            _raise_upstream_text_error(response, response.text[:_MAX_ERROR_BODY])
        payload = response.json()
        rows = payload.get("results") or []
        # `payload` also carries aggregate counters (`pairs`, `searched`, `hit`,
        # `no_match`, `unavailable`, `skipped`) and `truncated`, which is just
        # `skipped > 0` server-side. They are deliberately NOT read: every one of
        # them is derivable from the per-pair rows, and rendering a second
        # instrument for the same fact only creates a way for the headline and
        # the detail to disagree. `billed_credits` is also not echoed — it is the
        # credit LIST PRICE before the once-per-day dedup, and quoting it as the
        # charge would be wrong; `X-Credits-Charged` is the actual one.
        by_pair = {}
        for row in rows:
            fid = row.get("filing_id")
            if isinstance(fid, int):
                by_pair.setdefault((fid, row.get("query")), row)

        matched = []          # (fid, matched_query, [(offset, snippet)], total_hits)
        no_match = []         # fid — searched in full for every spelling, absent
        near_by_fid = {}      # fid -> near_matches of a no_match filing (typed spelling first)
        part_searched = []    # (fid, [unsearched spellings], [reasons])
        unavailable = []      # (fid, reason)
        skipped = []          # (fid, reason)
        for fid in ordered:
            present = [by_pair.get((fid, c)) for c in candidates]
            present = [r for r in present if r is not None]
            if not present:
                # The endpoint contracts that every (filing_id, query) pair comes
                # back exactly once, so this is unreachable on a conforming
                # response. Reported rather than skipped: a filing that silently
                # vanished from the output would be counted in neither the hits
                # nor the absences, and the arithmetic would be the only clue.
                unavailable.append((fid, "no result row returned for this filing"))
                continue
            hit_row = next((r for r in present if r.get("status") == "hit"), None)
            if hit_row is not None:
                hits = [
                    (h.get("offset"), h.get("snippet") or "")
                    for h in (hit_row.get("hits") or [])
                ][:cap]
                matched.append(
                    (fid, hit_row.get("query"), hits, hit_row.get("total_hits"))
                )
                continue
            statuses = {r.get("status") for r in present}
            searched = [r for r in present if r.get("status") == "no_match"]
            if len(searched) == len(candidates):
                no_match.append(fid)
                near = next((n for n in map(_near_matches, searched) if n), [])
                if near:
                    near_by_fid[fid] = near
            elif searched:
                # ⚠ SOME SPELLINGS SEARCHED, SOME NOT — and this is the one
                # outcome the endpoint's four statuses cannot express, because it
                # is a fact about the SET of queries this tool sent rather than
                # about any single pair. Folding it into `no_match` would claim
                # the term is absent when a spelling of it was never tried; this
                # only ever arises for a numeric query, where _md_candidates adds
                # a second spelling.
                not_searched = [
                    r.get("query") for r in present if r.get("status") != "no_match"
                ]
                not_searched += [c for c in candidates if by_pair.get((fid, c)) is None]
                reasons = sorted(
                    {
                        r.get("reason")
                        for r in present
                        if r.get("status") != "no_match" and r.get("reason")
                    }
                )
                part_searched.append((fid, not_searched, reasons))
            elif "unavailable" in statuses:
                row = next(r for r in present if r.get("status") == "unavailable")
                unavailable.append((fid, row.get("reason") or "unavailable"))
            else:
                row = next(
                    (r for r in present if r.get("status") == "skipped"), present[0]
                )
                skipped.append((fid, row.get("reason") or "skipped"))

        # Keyed on "nothing was SEARCHED", never on "nothing was FOUND" — a
        # definite "searched it all, it is not there" is a RESULT and erroring on
        # that would be a far worse bug than the one this prevents. `skipped` now
        # counts toward not-searched alongside `unavailable`: an all-skipped
        # batch (a quota or a deadline at the API) searched nothing either, and
        # rendering it as "0 match(es) across 50 filing(s)" is the same false
        # absence one status over.
        if ordered and not (matched or no_match or part_searched):
            all_items = unavailable + skipped
            detail = "; ".join(f"{f} ({r})" for f, r in all_items)
            all_quota = (
                bool(skipped)
                and not unavailable
                and all(r == "quota" for _f, r in skipped)
            )
            if all_quota:
                # Note: skipped (quota) can mean either an exhausted allowance or
                # concurrent batch holds reserving remaining credit headroom; do
                # not tell the model to permanently abort all tools without
                # checking usage_retrieve or retrying serially (hostile-review #2).
                raise UpstreamHTTPError(
                    "No filing in this batch was searched because there was no "
                    "remaining quota or credit headroom available for this batch "
                    "(either the account allowance is exhausted or concurrent "
                    "batch searches reserved the remaining headroom). Call "
                    "usage_retrieve to check remaining allowance, or retry one "
                    "batch at a time with fewer filings if headroom remains. "
                    "Per filing: "
                    + detail,
                    error_kind="quota_exhausted",
                )
            raise UpstreamHTTPError(
                "No filing in this batch was searched for "
                + _echo_query(raw)
                + " — this is not an empty result. Per filing: "
                + detail,
                # Our own short tokens and the endpoint's own reasons, never
                # upstream prose. upstream_status stays unset: a mixed batch of
                # per-filing reasons need not share one.
                error_kind="unknown",
            )

        shown = sum(len(h) for _f, _q, h, _t in matched)
        total_hits = sum(
            t if isinstance(t, int) else len(h) for _f, _q, h, t in matched
        )
        record_result_count(total_hits)

        parts = [
            f"{total_hits} match(es) for {_echo_query(raw)} across {len(ordered)} "
            f"filing(s): {len(matched)} with hits, {len(no_match)} with none, "
            f"{len(part_searched)} searched for only some spellings, "
            f"{len(unavailable)} unavailable, {len(skipped)} not searched."
        ]
        if total_hits != shown:
            parts.append(
                f"\\nShowing the first {shown} of them (max {cap} per filing); the "
                f"{total_hits} is the EXACT total in the documents, not a floor."
            )
        if dropped:
            parts.append(
                f"NOTE: {dropped} filing id(s) beyond the {_BATCH_MAX_FILINGS}-filing cap "
                "were not searched — call again with the rest."
            )
        if no_match:
            parts.append(
                "\\nNo match — these documents were searched IN FULL and the term is "
                "not in them: " + ", ".join(str(f) for f in no_match)
            )
        if part_searched:
            parts.append(
                "\\nSearched for only some spellings of the query, so the rest is "
                "UNKNOWN rather than absent (re-run these through "
                "filings_markdown_search with the spelling named): "
                + "; ".join(
                    f"{f} (not searched for {', '.join(repr(q) for q in qs)}"
                    + (f": {', '.join(rs)}" if rs else "")
                    + ")"
                    for f, qs, rs in part_searched
                )
            )
        if unavailable:
            parts.append(
                "\\nUnavailable — we could not search these at all, treat as UNKNOWN "
                "and NOT as 'no match': "
                + ", ".join(f"{f} ({r})" for f, r in unavailable)
            )
        if skipped:
            parts.append(
                "\\nNot searched in this request — RETRY these, and treat them as "
                "UNKNOWN meanwhile: "
                + ", ".join(f"{f} ({r})" for f, r in skipped)
            )
        # Everything above is the per-filing OUTCOME, which is what a caller must
        # not lose: it is emitted unconditionally and sits where a truncation
        # from the end cannot reach it. Its size is bounded by the filing cap
        # (50 ids and fixed prose) AND by _echo_query, which caps the one part of
        # the headline a caller chooses the length of. The hit SPANS below are
        # the other term, and they are the only part a budget can drop.
        budget = _BATCH_MAX_RESULT_CHARS - sum(len(p) + 1 for p in parts)
        omitted = 0
        for i, (fid, matched_query, hits, row_total) in enumerate(matched):
            suffix = ""
            if isinstance(row_total, int) and row_total > len(hits):
                suffix += (
                    f" — showing the first {len(hits)} of {row_total}, which is the "
                    "exact total in this document"
                )
            if matched_query is not None and matched_query != raw:
                # Which SPELLING matched is load-bearing: the hit came from the
                # fallback form, so the document contains that form and not the
                # one the caller typed. Silently echoing the typed query would
                # make the offsets look like hits on a string that is not there.
                # ⚠ BOUND, NAMED RATHER THAN ROUNDED AWAY: this label is exact
                # for a hit the SECOND candidate found and merely probable for
                # one the FIRST did, because the endpoint runs its own
                # comma-fallback over each `q` it receives
                # (`markdown_window.search_candidates`, flag-gated) and echoes
                # the query as SENT, not the spelling that matched. So a row for
                # "19,409" can be a hit on "19409" with no note here. The
                # remedy is upstream -- the response would have to say which
                # candidate matched -- and the exposure is bounded: the hit is
                # real text either way, and sending both spellings explicitly
                # means the server's own fallback can only reach a match this
                # tool's second query would also have found. The single-filing
                # tool has had the same ambiguity since #166.
                suffix += f" — matched as {_echo_query(matched_query)}"
            block = [f"\\n=== filing {fid} — {len(hits)} match(es){suffix} ==="]
            for off, span in hits:
                block.append(f"--- near offset {off} ---\\n...{span}...")
            cost = sum(len(b) + 1 for b in block)
            # Reserve room for the notice itself, or the bound would be met by
            # dropping the sentence that explains the bound.
            if cost > budget - _BATCH_OMITTED_NOTICE_CHARS:
                omitted = len(matched) - i
                break
            parts.extend(block)
            budget -= cost
        if omitted:
            # An omitted DETAIL is never an absence: the filing is still counted
            # in "with hits" in the headline and its hits are real. Says which
            # filings, so the re-run is a narrower call rather than a guess.
            parts.append(
                f"\\nNOTE: hit detail for {omitted} filing(s) omitted to stay under the "
                f"{_BATCH_MAX_RESULT_CHARS}-character result ceiling — they DID match and "
                "are counted above; re-run with just these to read the passages: "
                + ", ".join(str(f) for f, _q, _h, _t in matched[len(matched) - omitted:])
            )
        # Near matches for the NO MATCH filings, last: the lowest-priority text,
        # so the budget drops them before any hit detail and never the outcomes
        # above. A filing listed here is still a definite "no match"; these
        # passages only say where the closest wording is.
        near_fids = [f for f in no_match if f in near_by_fid]
        if near_fids:
            parts.extend(_near_section(
                near_fids, near_by_fid, cap,
                # Fit against what is ALREADY in `parts`, outcome blocks, hit
                # detail and its own omission notice included, rather than
                # against the running budget: that one reserves room for the
                # hit notice only, so a second notice could overrun it.
                room=_BATCH_MAX_RESULT_CHARS - sum(len(p) + 1 for p in parts),
                # Once hit detail had to be cut, no near-match text is shown,
                # only the notice: a hit outranks an approximate passage.
                show=not omitted,
            ))
        return "\\n".join(parts)
    except UpstreamHTTPError:
        # A whole-batch failure must stay an ERROR. Two things reach here: the
        # upstream error raised on a non-2xx response, and the
        # nothing-was-searched raise above. Without this the outer handler below
        # turns either of them back into a successful string and the re-raise is
        # inert — which is what the first version of the #104 fix did.
        raise
    except ToolInputError as exc:
        return _safe_error("filings_markdown_search_batch", exc)
    except Exception as exc:
        logger.exception("filings_markdown_search_batch failed")
        return _safe_error("filings_markdown_search_batch", exc)


# ---------------------------------------------------------------------------
# CROSS-CORPUS SEARCH — hand-built tool over GET /filings/search/ (web#8004)
# ---------------------------------------------------------------------------
# Hand-built rather than generated, for the same reason as the two markdown
# searches: the generic template would hand the model the raw envelope, and
# the three `match` states below are exactly the thing a raw envelope lets a
# model misread as "this filing did not match".
#
# Contract (financial-reports/web#9601, read at 6da33bc71 / 758db4314):
#   q            required, repeatable, OR-ed, <= 5 values of <= 200 chars
#   filters      only the ones the index mirrors; anything else is a 400
#                `filter_not_supported_with_q` (fiscal_year / fiscal_period
#                among them), so this tool exposes only supported ones
#   pagination   page-number only (cursor is a 400), default 20, max 100,
#                at most the first `search.max_results` by relevance;
#                a page past that is a 400 `search_page_past_cap`
#   max_results  (web#10008) the cap: 1..10000, default 1000, echoed as
#                search.max_results; anything else is a 400
#                `invalid_max_results`. Same price per page; a raised cap
#                gets the same scan time, so it stops early more often.
#                This tool does NOT send it (usage audit 2026-11-16): agents
#                read it as "how many results to show" and set it tiny (30%
#                of the calls that sent it were <= 2x page_size; 14.5% empty
#                vs 5.0% without it). The endpoint's default applies; the
#                served cap is still read back from search.max_results.
#   group_by     (web#10016, 082cfe9c6) only "company": one row per company
#                (company_id, company_name, country_code, isin, hit_count,
#                first/last_release_datetime, best_filing_id), best match
#                first, counted over the first search.filings_grouped visible
#                matches (<= max_results; the DB-checked id list, never an index
#                aggregation), so with capped true a count can be higher;
#                search.message says which in words; count = company rows.
#                `ordering` other than relevance is a 400 `invalid_group_by`.
#                No `match` snippets. Billed as one page.
#   companies    (web#10016) <= 50 company ids, comma-separated: filings of
#                any of them; include_predecessors reaches each one's
#                predecessors; ANDed with `company`, like every filter
#   envelope     count = results the caller can SEE within the cap;
#                search.capped (web#9601 5f846a1fe) = more than max_results visible
#                results exist OR the scan stopped before the index ran out
#                (10,000 candidates read, or twice a raised cap, or 2 s). So
#                capped means "the search did not check every candidate", and
#                it can be true with count below the cap, including count ==
#                0: a broad query whose top
#                candidates the caller cannot see. An empty CAPPED page is
#                therefore not an absence. search.scan_complete (bool, added
#                on #9601 after 5f846a1fe) says which: false = stopped early.
#                When it is absent, capped is read as a possible early stop,
#                the reading that can never produce a false absence.
#   match        null = snippets not computed (after the first 10 of a page,
#                or unreadable in time); {query: null, hits: [], total_hits: 0}
#                = matched the index (stems, accents, CJK) with no literal
#                occurrence; else literal hits. NONE of them means no match.
#   503          `search_unavailable`, also on a partial shard answer: an
#                outage, never an empty result (the shared error path raises)
#   billing      one Markdown request per PAGE with >= 1 result (12 credits if
#                any result is a premium type, else 6); an empty page is free;
#                no dedup, so every page is billed again
_CROSS_SEARCH_MAX_Q = 5
_CROSS_SEARCH_MAX_PAGE_SIZE = 100
# web#10008: the endpoint's default cap. Only a fallback for the header when an
# answer does not echo search.max_results; this tool never sends a cap.
_CROSS_SEARCH_DEFAULT_MAX_RESULTS = 1000
# web#10016: `group_by` takes only "company"; `companies` takes at most 50 ids.
_CROSS_SEARCH_GROUP_BY_VALUES = ("company",)
_CROSS_SEARCH_MAX_COMPANIES = 50


def _blank_queries(value: Any) -> bool:
    """None, a blank string, or a list/tuple holding no non-blank string."""
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple)):
        return not any(isinstance(v, str) and v.strip() for v in value)
    return False


def _cross_search_queries(queries: Any, query: Any = None) -> list[str]:
    """Normalise `queries` (plus the singular `query`) to 1..5 stripped strings
    of <= 200 chars.

    A bare string is accepted as one query: models routinely send one where a
    list is declared, and rejecting it would cost a round trip for nothing. The
    tool's signature has to admit both shapes too, or FastMCP's own validation
    refuses the call before this runs. `query` is the argument name of the
    per-filing search tools, and one real filings_search call failed on it, so
    it is taken as one more query. A string that is a JSON array (some clients
    encode lists that way) is read as that list, not searched as a literal
    '["a", "b"]'. Duplicates are dropped so they cannot use up the five slots."""
    if queries is None:
        queries = []
    if isinstance(queries, str):
        parsed = None
        text = queries.strip()
        if text.startswith("[") and text.endswith("]"):
            try:
                parsed = _json.loads(text)
            except ValueError:
                parsed = None
        # Only a list that holds a query is read as one: "[2023]" is a search
        # for that footnote-style string, not an empty list of numbers.
        has_text = isinstance(parsed, list) and any(
            isinstance(q, str) and q.strip() for q in parsed
        )
        queries = parsed if has_text else [queries]
    if not isinstance(queries, (list, tuple)):
        raise ToolInputError("queries must be a list of 1 to 5 strings")
    if query is not None:
        if not isinstance(query, str):
            raise ToolInputError("query must be a string; pass several as `queries`")
        queries = [*queries, query]
    cleaned = list(dict.fromkeys(
        q.strip() for q in queries if isinstance(q, str) and q.strip()
    ))
    if not cleaned:
        # 11 of the 19 refusals in the usage audit (2026-11-16) were this one,
        # all a company plus dates and no query: the agent wanted a filing list.
        raise ToolInputError(
            "queries must contain at least one non-empty string "
            '(e.g. queries=["going concern", "Unternehmensfortführung"]). '
            "To list filings by company, type or date without search text, use "
            "filings_list."
        )
    if len(cleaned) > _CROSS_SEARCH_MAX_Q:
        raise ToolInputError(
            f"at most {_CROSS_SEARCH_MAX_Q} queries per call (got {len(cleaned)}). "
            "Keep the term and its most likely translations or synonyms."
        )
    too_long = [q for q in cleaned if len(q) > _MAX_QUERY_CHARS]
    if too_long:
        raise ToolInputError(
            f"each query must be at most {_MAX_QUERY_CHARS} characters "
            f"(got {len(too_long[0])}). Search a distinctive phrase, not a passage."
        )
    return cleaned


# The endpoint's ordering fields: the filing list's plus `relevance` (the
# default). DRF silently DROPS an unknown field and falls back to relevance, so
# a misspelt `-added_to_plaform` would come back looking ordered and not be.
# Checked here instead, where the refusal can name the valid values.
_CROSS_SEARCH_ORDERING_FIELDS = frozenset({
    "relevance", "release_datetime", "added_to_platform", "id", "filing_type_confidence",
})


def _cross_search_ordering(ordering: Any) -> Optional[str]:
    """`ordering` checked against the endpoint's fields, or None when unset."""
    if ordering is None or (isinstance(ordering, str) and not ordering.strip()):
        return None
    if not isinstance(ordering, str):
        raise ToolInputError("ordering must be a string, e.g. '-added_to_platform'")
    fields = [f.strip() for f in ordering.split(",") if f.strip()]
    # One leading "-" at most: DRF strips one, so "--id" would reach it as the
    # unknown field "-id" and be dropped just as silently.
    bad = [
        f for f in fields
        if (f[1:] if f.startswith("-") else f) not in _CROSS_SEARCH_ORDERING_FIELDS
    ]
    if bad:
        raise ToolInputError(
            f"unknown ordering field {bad[0]!r}. Use one of "
            f"{', '.join(sorted(_CROSS_SEARCH_ORDERING_FIELDS))}, with a leading "
            "'-' for descending (e.g. '-added_to_platform')."
        )
    # Punctuation only (",") names no field: unset, so the header says relevance.
    return ",".join(fields) or None


def _cross_search_group_by(group_by: Any) -> Optional[str]:
    """`group_by` as the endpoint reads it ("company", case and spaces folded),
    or None when unset. Any other value is refused here, naming the one value."""
    if group_by is None or (isinstance(group_by, str) and not group_by.strip()):
        return None
    value = group_by.strip().lower() if isinstance(group_by, str) else None
    if value not in _CROSS_SEARCH_GROUP_BY_VALUES:
        raise ToolInputError(
            'group_by takes one value: "company" (one row per company instead of '
            f"filings); got {str(group_by)[:20]!r}."
        )
    return value


def _cross_search_companies(companies: Any) -> Optional[list[int]]:
    """`companies` as the endpoint reads it: internal company ids, de-duplicated,
    order kept, at most 50, or None when unset or blank (as every other filter
    here: an empty value is not sent). Takes a list of ids, a comma-separated
    string, or a list sent JSON-encoded. A token that is not a positive whole
    number is refused, never dropped: dropping it would widen the search to
    companies the caller did not ask for."""
    if companies is None:
        return None
    raw = companies
    if isinstance(raw, str):
        text = raw.strip()
        if text.startswith("[") and text.endswith("]"):
            try:
                raw = _json.loads(text)
            except ValueError:
                raise ToolInputError(
                    "companies must be company ids: a list, or comma-separated "
                    "(e.g. '12,345')"
                )
        else:
            raw = text.split(",")
    elif isinstance(raw, int) and not isinstance(raw, bool):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        raise ToolInputError(
            "companies must be company ids: a list, or comma-separated (e.g. '12,345')"
        )
    ids: list[int] = []
    bad: list[Any] = []
    for token in raw:
        value: Any = token
        if isinstance(token, str):
            text = token.strip()
            if not text:
                continue
            value = int(text) if text.isascii() and text.isdigit() and len(text) <= 18 else None
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value < 10**18:
            bad.append(token)
            continue
        ids.append(value)
    if bad:
        raise ToolInputError(
            "companies takes internal company ids (positive whole numbers, as "
            "companies_list returns them); not "
            + ", ".join(repr(b)[:20] for b in bad[:5])
        )
    ids = list(dict.fromkeys(ids))
    if len(ids) > _CROSS_SEARCH_MAX_COMPANIES:
        raise ToolInputError(
            f"companies takes at most {_CROSS_SEARCH_MAX_COMPANIES} company ids "
            f"(got {len(ids)}). Split the list over several searches."
        )
    return ids or None


def _cross_search_company_lines(row: dict) -> list[str]:
    """One `group_by=company` row: the company, its market, its primary ISIN,
    how many of the grouped matches are its filings, the release dates of
    those, and its best-matching filing (open it with filings_markdown_search)."""
    first = str(row.get("first_release_datetime") or "")[:10]
    last = str(row.get("last_release_datetime") or "")[:10]
    if first or last:
        when = f"first {first or '?'}, last {last or '?'}"
    else:
        when = "no release date"
    return [
        f"- company {row.get('company_id')} | {row.get('company_name') or '?'} | "
        f"{row.get('country_code') or '?'} | ISIN {row.get('isin') or 'none'} | "
        f"{row.get('hit_count')} matching filing(s), {when} | "
        f"best match: filing {row.get('best_filing_id')}"
    ]


def _cross_search_match_lines(match: Any) -> list[str]:
    """Render one result's `match`. Every branch says the filing DID match:
    the index returned it, so no state here is an absence."""
    if not isinstance(match, dict):
        return ["    matched; snippets not shown for this result "
                "(only the first 10 of a page carry them)"]
    truncated = (
        " Note: this filing is longer than the 20 MB the index reads, so text "
        "past that point was not searched."
        if match.get("truncated") else ""
    )
    hits = match.get("hits") or []
    if not hits:
        return ["    matched, but no exact-phrase snippet (the index also matches "
                "word stems, accent-folded and CJK-segmented forms)." + truncated]
    lines = [
        f"    {match.get('total_hits')} literal occurrence(s) of "
        f"{_echo_query(match.get('query') or '')}." + truncated
    ]
    for hit in hits:
        snippet = " ".join(str(hit.get("snippet") or "").split())
        lines.append(f"    @offset {hit.get('offset')}: {snippet}")
    return lines


def _cross_search_result_lines(item: dict) -> list[str]:
    company = item.get("company") or {}
    ftype = item.get("filing_type") or {}
    # web#9601 indexes filings with no release time too (/filings/ shows them),
    # so say so rather than print an empty column.
    released = str(item.get("release_datetime") or "")[:10] or "no release date"
    head = (
        f"- filing {item.get('id')} | {company.get('name') or '?'} "
        f"(company {company.get('id')}) | {ftype.get('code') or '?'} | "
        f"{released} | {item.get('title') or ''}"
    )
    return [head, *_cross_search_match_lines(item.get("match"))]


@mcp.tool(
    tags={"Filings"},
    annotations=ToolAnnotations(
        title="Search Text Across All Filings",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
@subscription_required
async def filings_search(
    queries: Optional[list[str] | str] = None,
    # StrictInt: a bare id is taken as one company, but `true` is not company 1.
    companies: Optional[list[int] | StrictInt | str] = None,
    countries: Optional[str] = None,
    types: Optional[str] = None,
    release_datetime_from: Optional[str] = None,
    release_datetime_to: Optional[str] = None,
    ordering: Optional[str] = None,
    group_by: Optional[str] = None,
    page: int = 1,
    # None = not sent (the default page is 20), so a `limit` alias can tell an
    # omitted page_size from an explicit 20.
    page_size: Optional[int] = None,
    # Accepted but NOT listed in the tool's schema (_FILINGS_SEARCH_UNLISTED,
    # below the function): FastMCP refuses an argument the signature does not
    # name, so each must stay here to be accepted.
    company: Optional[int] = None,
    include_predecessors: Optional[bool] = None,
    languages: Optional[str] = None,
    added_to_platform_from: Optional[str] = None,
    added_to_platform_to: Optional[str] = None,
    max_results: Any = None,
    query: Optional[str] = None,
    q: Optional[list[str] | str] = None,
    company_id: Optional[int] = None,
    view: Optional[str] = None,
    limit: Optional[int] = None,
) -> str:
    """Find WHICH filings, and which companies, say something: one full-text search
    across the text of every filing, ranked by relevance. Use it for "which companies
    disclosed X", "who mentions Y", "filings that discuss Z" — questions where you do
    not yet know the filing. Once you have a filing, search INSIDE it with
    filings_markdown_search. For a company-and-period line item (revenue, assets, EPS)
    call companies_financials_retrieve instead. To list a company's filings with
    no text to match, call filings_list(company=<id>): this tool needs `queries`.
    `queries` (REQUIRED): 1 to 5 phrases, OR-ed, each at most 200 characters. Filings are in
    many languages, so pass the term AND its translations into the languages of the
    markets you care about, plus close synonyms, as separate entries (e.g.
    ["going concern", "continuité d'exploitation", "Unternehmensfortführung"]).
    With NO country filter, also pass Chinese, Japanese and Korean phrasings of the
    term as separate entries, within the 5: an English query and its native-language
    phrasing find different filings, not the same ones in another language.
    Matching folds case and accents and also matches word stems.
    Filters (all optional, combinable): companies (internal company ids: one, or up
    to 50 as a list or comma-separated; filings of any of them). For several
    companies, pass them in ONE call, not one call per company: parallel calls are
    throttled. countries (comma-separated ISO codes), types (comma-separated filing
    type codes; a regulator form name such as 10-Q, 8-K, 20-F or S-1 is accepted too
    and searched as the type(s) its filings are filed under, and the result says
    how: tell the user when it says the types also hold other filings or may miss
    some), release_datetime_from / _to (YYYY-MM-DDTHH:MM:SSZ). Fiscal year and
    period filters are NOT available here; use a release-date range.
    `ordering`: relevance (default), or release_datetime or added_to_platform, with
    "-" for descending. For recent material keep relevance and bound the dates
    (release_datetime_from); for the newest matches use ordering="-release_datetime"
    (it keeps the newest matches of all, newest first; without the "-", the oldest).
    A search keeps a capped number of matches, and the result says how many;
    count, pages and group_by cover only those. When the result says more filings
    match, narrow the search (dates, countries, types, companies).
    WHICH COMPANIES MENTION X: group_by="company" returns one row per company
    (country, ISIN, matching-filing count, first and last release date, best
    filing) instead of filings, best match first, counted over the kept matches
    only; then filings_search with companies=<id(s)> for those companies' hits.
    No snippets, and do not pass `ordering` with it (refused).
    An EMPTY result means no filing within the filters matched, among filings with
    extracted text, within the first 20 MB of each filing's text, unless the result
    says the search stopped early: then matches may exist and you should narrow the
    queries or filters. Each result's snippets show where the text matched; only the
    first 10 results of a page carry snippets (page_size: default 20, at most 100).
    Cost: one Markdown request (6 credits, 12 if any filing on the page is a premium
    type) for each page that returns at least one result, company rows included. A
    search with no results bills nothing. Every page is billed separately, so fetch
    further pages only when you need them.__SAVED_SEARCH_STEER__"""
    try:
        _require_auth_context()
        # Aliases models send (prod MCP errors, 11-14..16): `q` (the REST name)
        # for `queries`, `company_id` for `company`, `limit` for `page_size`.
        # `view` is a REST param with no meaning here (this tool renders its own
        # rows): accepted, ignored. `max_results` is no longer offered (usage
        # audit 2026-11-16): a client that still sends it is not refused, and
        # the value is not forwarded, so the endpoint's default cap applies.
        del view, max_results
        if q is not None:
            # An empty or blank part (`queries=[]` beside a real `q`) is absent,
            # not an error; the merged list still gets the 5-query limit below.
            parts = [part for part in (queries, q) if not _blank_queries(part)]
            if len(parts) == 2:
                queries = [*_cross_search_queries(parts[0], None), *_cross_search_queries(parts[1], None)]
            elif parts:
                queries = parts[0]
        if company_id is not None:
            if company is not None and company != company_id:
                raise ToolInputError("company and company_id name different companies; send one")
            company = company_id
        # `limit` only when page_size was not sent: the listed name wins.
        if page_size is None:
            page_size = 20 if limit is None else limit
        values = _cross_search_queries(queries, query)
        order = _cross_search_ordering(ordering)
        try:
            page_no = max(1, int(page))
            size = max(1, min(int(page_size), _CROSS_SEARCH_MAX_PAGE_SIZE))
        except (TypeError, ValueError):
            raise ToolInputError("page and page_size must be integers")
        group = _cross_search_group_by(group_by)
        company_ids = _cross_search_companies(companies)
        # The endpoint refuses any ordering but relevance with group_by (400
        # invalid_group_by): the rows come best match first.
        if group and order and any(f.lstrip("-") != "relevance" for f in order.split(",")):
            raise ToolInputError(
                'ordering is not available with group_by="company": rows come best '
                "match first. Drop ordering, or drop group_by to order filings."
            )
        if include_predecessors and company is None and company_ids is None:
            raise ToolInputError("include_predecessors needs company or companies")
        params: list[tuple[str, Any]] = [("q", v) for v in values]
        for name, value in (
            ("company", company),
            ("companies", ",".join(str(i) for i in company_ids) if company_ids else None),
            ("include_predecessors", include_predecessors),
            ("countries", countries),
            ("languages", languages),
            ("types", types),
            ("release_datetime_from", release_datetime_from),
            ("release_datetime_to", release_datetime_to),
            ("added_to_platform_from", added_to_platform_from),
            ("added_to_platform_to", added_to_platform_to),
            ("ordering", order),
            ("group_by", group),
        ):
            if value is None or value == "":
                continue
            if isinstance(value, bool):
                value = "true" if value else "false"
            params.append((name, value))
        params += [("page", page_no), ("page_size", size)]
        response = await _api_get("/filings/search/", params=params)
        shown = ", ".join(_echo_query(v) for v in values)
        if response.status_code == 404:
            # A page past the last is a 404 page_out_of_range on this endpoint
            # (prod recording 13), not a missing resource. Any other 404 stays
            # an error below.
            body = _parse_upstream_json(response.text[:_MAX_ERROR_BODY]) or {}
            detail = body.get("detail")
            if body.get("type") == "page_out_of_range" and isinstance(detail, str):
                return (
                    f"No results on page {page_no} for {shown}: "
                    f"{sanitize_error_detail(detail, max_len=_MAX_UPSTREAM_COPY)} "
                    # No "earlier pages hold the results": prod recording 13 is
                    # page 3 of a search that matched about 0.
                    "This page was not billed. "
                    # The 404 carries no scan_complete, and an early-stopped
                    # search pages out the same way (SPECHT 2/3).
                    "A page past the end does not show that every candidate was "
                    "searched: if an earlier page said the search stopped early, "
                    "more matches may exist, so narrow the queries or filters."
                )
        if response.is_error:
            _raise_upstream_text_error(response, response.text[:_MAX_ERROR_BODY])
        payload = response.json()
        results = payload.get("results") or []
        search = payload.get("search") or {}
        count = payload.get("count")
        record_result_count(len(results))
        scan_complete = search.get("scan_complete")
        stopped_early = scan_complete is False or (
            scan_complete is None and bool(search.get("capped"))
        )
        # A form name sent as a type (10-Q, 8-K) is searched as the type(s) its
        # filings are filed under; the endpoint says so (search.types_resolved,
        # web#10008), on empty pages too. An agent that is not told would
        # present every earnings release as an 8-K, or report an absence the
        # mapping may have caused ("may miss" some filings of that form).
        type_notes = [
            "Type note: " + sanitize_error_detail(entry["note"], max_len=400)
            for entry in (search.get("types_resolved") or [])
            if isinstance(entry, dict) and isinstance(entry.get("note"), str)
            and entry["note"].strip()
        ]
        # What the endpoint changed about the request (web#10232, #10233): a
        # max_results lowered to the plan's limit (not expected from this tool,
        # which sends none, but forwarded if the endpoint says so), or a long
        # query relaxed to most of its words. On every answer, empty ones too.
        for key in ("max_results_note", "relaxed_note", "expanded_note"):
            note = search.get(key)
            if isinstance(note, str) and note.strip():
                type_notes.append("Search note: " + sanitize_error_detail(note, max_len=400))
        type_tail = "".join("\\n" + note for note in type_notes)
        if not results and stopped_early and page_no == 1:
            return (
                f"No visible filing found for {shown} in the part of the index this "
                "search checked. It stopped before checking every candidate, so "
                "matching filings may still exist: this is NOT an absence. Narrow "
                "the queries or add filters (company, country, type, dates) and "
                "search again. Nothing was billed."
            ) + type_tail
        if not results:
            if page_no > 1:
                # Past the last page. Only say earlier pages hold results when
                # count says there are some, and never drop the early-stop
                # warning here: an empty later page of an incomplete scan is no
                # more an absence than an empty first page (SPECHT, 3/3).
                where = (
                    f"Earlier pages hold the {count} result(s) found."
                    if isinstance(count, int) and count > 0
                    else "No visible results were found on any page."
                )
                caveat = (
                    " This search stopped before checking every candidate, so "
                    "matching filings may still exist: narrow the queries or "
                    "filters and search again."
                    if stopped_early else ""
                )
                return (
                    f"No results on page {page_no} for {shown}. {where}"
                    f"{caveat} This page was not billed."
                ) + type_tail
            return (
                f"No filing matched {shown} within these filters (searched: filings "
                "with extracted text, the first 20 MB of each). Nothing was billed. "
                "Try translations or synonyms as extra queries, or widen the filters."
            ) + type_tail
        # The cap this request was SERVED with (the endpoint echoes it; this
        # tool sends none, so it is the endpoint's default for the caller's
        # plan). A capped answer says to narrow, never to raise the cap: the
        # cap is not an agent-facing parameter any more.
        cap = search.get("max_results") or _CROSS_SEARCH_DEFAULT_MAX_RESULTS
        # Rows are company rows only when the endpoint SAYS it grouped. One that
        # did not know group_by answers with filings, and rendering those as
        # companies would print every field as "?" and record filing ids as
        # company ids.
        grouped = group is not None and search.get("group_by") == "company"
        if grouped:
            filings_grouped = search.get("filings_grouped")
            over = (
                f"the first {filings_grouped} matching filing(s)"
                if isinstance(filings_grouped, int) and not isinstance(filings_grouped, bool)
                else f"at most the first {cap} matching filings"
            )
            # Partial unless the endpoint says the set is whole: not capped and
            # not stopped early ("That is every matching filing you can see").
            partial = stopped_early or bool(search.get("capped"))
            lines = [
                f"{count} company(ies) with filings matching {shown} (page {page_no}, "
                f"{len(results)} shown, best match first; scope: filings with "
                "extracted text).",
                (
                    f"Rows are counted over {over} you can see, by relevance "
                    f"(this search keeps the top {cap}), not over every match: each "
                    "company's matching-filing count and dates cover only those."
                    if partial else
                    f"Rows are counted over {over} you can see: every match "
                    "within these filters."
                ),
            ]
            if stopped_early:
                lines.append(
                    "This search stopped before checking every candidate, so more "
                    "matching filings may exist: a company's count can be higher and "
                    "more companies may exist. Narrow the queries or filters to reach them."
                )
            elif search.get("capped"):
                lines.append(
                    f"More than {cap} filings match, so a company's count can be "
                    "higher and more companies may exist: narrow the search (dates, "
                    "countries, types, companies) to count every match."
                )
            message = search.get("message")
            if isinstance(message, str) and message.strip():
                lines.append("Search note: " + sanitize_error_detail(message, max_len=600))
        else:
            # The endpoint applies every valid field in order (relevance is the
            # default; naming it anywhere keeps it in the chain). Name the ordering
            # this page used, or a date-ordered page reads as a ranking. Only a
            # LEADING relevance is a ranking. `search.sorted_by` (web#10424) says what
            # chose the kept matches: a leading date sorts every match in the index,
            # so the cap keeps the newest (or oldest) of all; any other lead reorders
            # the relevance-chosen set, as does a server that does not send it.
            sorted_by = search.get("sorted_by")
            by_date = (order is not None and order.split(",")[0].lstrip("-") != "relevance"
                       and isinstance(sorted_by, str)
                       and sorted_by.lstrip("-") in ("release_datetime", "added_to_platform"))
            # What chose the kept matches, for the header and the capped warnings below.
            which = ("newest" if sorted_by.startswith("-") else "oldest") if by_date else None
            kept = f"the {which} {cap}" if by_date else f"the first {cap} by relevance"
            if order is None or order.split(",")[0].lstrip("-") == "relevance":
                order_note = "ranked by relevance"
            elif by_date:
                order_note = f"ordered by {order}: the {which} of all matches, at most {cap}"
            else:
                order_note = f"ordered by {order} among the first {cap} matches by relevance"
            lines = [
                f"{count} filing(s) matched {shown} (page {page_no}, {len(results)} shown, "
                f"{order_note}; scope: filings with extracted text)."
            ]
            if group is not None:
                lines.append(
                    'group_by="company" was not applied by the endpoint: these are '
                    "filings, not company rows."
                )
            if stopped_early:
                lines.append(
                    "This search stopped before checking every candidate (it returns at "
                    f"most {kept}), so more matching filings may "
                    "exist. Narrow the queries or filters to reach them."
                )
            elif search.get("capped"):
                lines.append(
                    f"More than {cap} filings match; only {kept} "
                    "can be returned. To reach the rest, narrow the search (dates, "
                    "countries, types, companies)."
                )
        lines.extend(type_notes)  # type notes, then search notes (relaxed = near matches)
        if payload.get("next"):
            lines.append(f"More results: call again with page={page_no + 1}.")
        parts: list[str] = []
        budget = _MAX_RESULT_CHARS - sum(len(x) + 1 for x in lines) - 200
        omitted = 0
        # What the agent was SHOWN, for usage analytics, in the order shown.
        # Filing mode: filing ids only (a company id is one join away;
        # filings_list's rows interleave both). Company mode: company ids, the
        # rows themselves (each row's best_filing_id is not recorded: the row is
        # the entity shown). How a reader tells them apart: the event's
        # `arguments` keep the KEY `group_by` whenever the caller sent it, but
        # its value is stored <redacted> until both analytics allowlists add it
        # (a paired platform change), and a key alone cannot show a blank value
        # or an endpoint that ignored the grouping. The order is the page's
        # order, which is relevance unless `ordering` (logged with the call)
        # said otherwise; a result cut for length is left out, and only the
        # first 50 are kept. The tool returns a str, so the middleware cannot
        # infer these from the payload.
        shown_ids: list[Any] = []
        shown_countries: set[str] = set()
        for item in results:
            if grouped:
                block = "\\n".join(_cross_search_company_lines(item))
            else:
                block = "\\n".join(_cross_search_result_lines(item))
            if len(block) + 1 > budget:
                omitted += 1
                continue
            budget -= len(block) + 1
            parts.append(block)
            if grouped:
                shown_ids.append(item.get("company_id"))
                country = item.get("country_code")
            else:
                shown_ids.append(item.get("id"))
                company_row = item.get("company")
                country = (
                    company_row.get("country_code") if isinstance(company_row, dict) else None
                )
            # Countries of the RECORDED ids only (the first _ENTITY_CAP), as the
            # structured tools' _extract_entities does (SPECHT on #200).
            if len(shown_ids) <= _ENTITY_CAP:
                shown_countries.add(country)
        record_returned_entities(shown_ids, shown_countries)
        if omitted:
            lines.append(
                f"{omitted} result(s) on this page are not shown: they did match, "
                f"but the result is limited to {_MAX_RESULT_CHARS} characters. Use a "
                "smaller page_size."
            )
        return "\\n".join(lines + parts)
    except UpstreamHTTPError:
        # See #104 — must stay an error, not become a successful string result.
        raise
    except ToolInputError as exc:
        return _safe_error("filings_search", exc)
    except Exception as exc:
        logger.exception("filings_search failed")
        return _safe_error("filings_search", exc)


# Arguments filings_search ACCEPTS but does not LIST (usage audit of 531 external
# searches, 2026-11-10..16). They stay in the signature, because FastMCP checks a
# call against the function's own signature and refuses a name it does not have
# (`limit` failed that way), and they are taken out of the advertised schema
# only, so a client does not pay for them in every tools/list or read them as
# things to set:
#   aliases      query, q (for queries), company_id (for company), limit (for
#                page_size), company (one id; `companies` takes one too). Same
#                behaviour as before.
#   rare         include_predecessors (0.4% of calls), added_to_platform_from
#                (1.7%; 3 of 3 runs returned nothing) and _to (0.2%), languages (7.0%, sent
#                with countries on 32 of 37 calls): still forwarded if sent.
#   ignored      view (a REST parameter), max_results (no longer sent: the
#                endpoint's default cap applies).
_FILINGS_SEARCH_UNLISTED = frozenset({
    "company", "include_predecessors", "languages", "added_to_platform_from",
    "added_to_platform_to", "max_results", "query", "q", "company_id", "view", "limit",
})


def _unlisted_schema(schema: dict, names: frozenset) -> dict:
    """`schema` without the properties in `names` (and without them in
    `required`, though none of them is required). Validation does not read
    this schema: FastMCP validates against the function signature, which
    still holds every name."""
    pruned = dict(schema)
    pruned["properties"] = {
        k: v for k, v in (schema.get("properties") or {}).items() if k not in names
    }
    if "required" in schema:
        pruned["required"] = [r for r in schema["required"] if r not in names]
    return pruned


filings_search.parameters = _unlisted_schema(filings_search.parameters, _FILINGS_SEARCH_UNLISTED)

'''


# Section outline of ONE filing (web#8004; raised on web#10473). Hand-written over
# GET /filings/{id}/markdown/outline/, which returns the filing's Markdown headings
# with the character offset and length of each. Rendered here as one line per
# heading: the JSON spends about twice the tokens on the same facts. Offsets are
# the API's character offsets, the ones filings_markdown_retrieve windows on
# (#175), so a heading's offset reads back as that heading.
MARKDOWN_OUTLINE_TOOL_BLOCK = '''

# The endpoint's own default; past it the API keeps the deepest level's longest
# sections only (measured on 87 filings: ~4.5k tokens at p90 in this format).
_OUTLINE_DEFAULT_LIMIT = 500
# Below the API's ceiling (2,000): at up to ~180 characters a line, 1,000 lines
# can already approach the result ceiling, which the renderer enforces anyway.
_OUTLINE_MAX_LIMIT = 1000
_OUTLINE_MAX_LEVEL = 6
# Kept free at the end of the result for the "N more headings" notice.
_OUTLINE_NOTICE_ROOM = 200


def _outline_unavailable(response: httpx.Response, filing_id: int) -> UpstreamHTTPError:
    """The API this server talks to has no outline route yet.

    The web side ships the endpoint before this tool can rely on it, and an older
    API answers the unknown path with Django's HTML 404 page. That is not a
    missing filing, and the generic 404 hint ("check the id") would send the model
    away from a filing it can still read. Every 404 the endpoint itself returns is
    JSON (no such filing, or no Markdown, with a `reason`), so a 404 whose body is
    not JSON is the missing route.
    """
    return UpstreamHTTPError(
        "The section outline is not available from the FinancialFilings API yet; "
        f"this says nothing about filing {filing_id}. Find the section with "
        f"filings_markdown_search(filing_id={filing_id}, query='<its heading, e.g. "
        "Segment information>'), then read it with filings_markdown_retrieve at the "
        "hit's offset.",
        upstream_status=response.status_code,
        request_id=_upstream_request_id(response),
        error_kind="outline_unavailable",
    )


def _outline_line(entry: dict) -> str:
    """One heading as `offset +length Llevel [pPage] title`."""
    page = entry.get("page")
    title = " ".join(str(entry.get("title") or "").split())
    return (
        f"{entry.get('offset')} +{entry.get('length')} L{entry.get('level')}"
        + (f" p{page}" if page is not None else "")
        + f" {title}"
    )


@mcp.tool(
    tags={"Filings"},
    annotations=ToolAnnotations(
        title="Outline Filing Document",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
@subscription_required
async def filings_markdown_outline(
    filing_id: int,
    max_level: Optional[int] = None,
    limit: int = _OUTLINE_DEFAULT_LIMIT,
) -> str:
    """List ONE filing's section headings, each with its character offset and length,
    to jump straight to a section (Item 7, notes to the financial statements, segment
    information, risk factors) instead of paging a long filing window by window. Then
    call filings_markdown_retrieve(filing_id, offset=<that offset>) to read it. Use it
    first on a long filing when you need a section; for a phrase or a figure use
    filings_markdown_search. Few or no headings means the conversion marked none:
    search instead. `max_level` (1-6) keeps only the top levels; `limit` caps the
    headings listed (default 500)."""
    try:
        _require_auth_context()
        if not isinstance(filing_id, int) or filing_id <= 0:
            raise ToolInputError("filing_id must be a positive integer")
        params: dict[str, Any] = {}
        if max_level is not None:
            bad_level = f"max_level must be an integer from 1 to {_OUTLINE_MAX_LEVEL}"
            try:
                max_level = int(max_level)
            except (TypeError, ValueError, OverflowError):
                raise ToolInputError(bad_level)
            if not 1 <= max_level <= _OUTLINE_MAX_LEVEL:
                raise ToolInputError(bad_level)
            params["max_level"] = max_level
        try:
            params["limit"] = max(1, min(int(limit), _OUTLINE_MAX_LIMIT))
        except (TypeError, ValueError, OverflowError):
            raise ToolInputError(f"limit must be an integer from 1 to {_OUTLINE_MAX_LIMIT}")

        try:
            response = await _api_get(f"/filings/{filing_id}/markdown/outline/", params=params)
        except httpx.HTTPError as exc:
            # Raised, not returned: a failed call must not read as a result
            # (#104). Only the exception TYPE reaches the client (its message
            # can carry the request URL).
            raise UpstreamHTTPError(
                f"upstream filings_markdown_outline request failed ({exc.__class__.__name__}). "
                "The FinancialFilings API was unreachable or timed out (already retried once)."
            ) from exc
        if response.is_error:  # 4xx/5xx only
            body = response.text[:_MAX_ERROR_BODY]
            if response.status_code == 404 and _parse_upstream_json(body) is None:
                raise _outline_unavailable(response, filing_id)
            miss = _markdown_unavailable_result(response, body, filing_id=filing_id)
            if miss is not None:
                return miss
            _raise_upstream_text_error(response, body)
        try:
            payload = response.json()
        except ValueError:
            payload = None
        entries = payload.get("entries") if isinstance(payload, dict) else None
        # The endpoint always sends these three counts with `entries`
        # (web#10737, markdown_outline.outline); without them a 200 is not an
        # outline, and an empty one would read as "no sections" (SPECHT on #222).
        if not isinstance(entries, list) or any(
            type(payload.get(key)) is not int
            for key in ("total_chars", "scanned_chars", "total_headings")
        ):
            # A 200 that is not an outline (an intermediary's page, a changed
            # API): an error, never an empty outline.
            raise UpstreamHTTPError(
                "upstream filings_markdown_outline returned a body that is not an outline, "
                "so no headings can be listed. Use filings_markdown_search on this filing.",
                upstream_status=response.status_code,
                request_id=_upstream_request_id(response),
            )
        total_chars = payload.get("total_chars")
        # Only entries whose offset, length and level are integers can be read
        # back; anything else would print "None" where the model expects a
        # number to pass on. `page` may be null.
        listed = [
            e for e in entries
            if isinstance(e, dict)
            and all(type(e.get(key)) is int for key in ("offset", "length", "level"))
        ]
        if entries and not listed:
            # Headings came back but none is readable (an API shape change):
            # an error, never "this filing has no headings" (SPECHT on #222).
            raise UpstreamHTTPError(
                "upstream filings_markdown_outline returned headings in a shape this "
                "tool cannot read, so none can be listed. Use filings_markdown_search "
                "on this filing.",
                upstream_status=response.status_code,
                request_id=_upstream_request_id(response),
            )
        total_headings = payload.get("total_headings")
        scanned = payload.get("scanned_chars")
        partial = (
            f" Only the first {scanned} chars were outlined; for a section after "
            "that, use filings_markdown_search."
            if isinstance(scanned, int) and isinstance(total_chars, int)
            and scanned < total_chars
            else ""
        )
        if not listed:
            record_result_count(0)
            # Scoped to what was read: past the scan bound a heading is unknown,
            # not absent (SPECHT on #222).
            where = (
                f"the first {scanned} of {total_chars} chars of filing {filing_id}"
                if partial else f"filing {filing_id} ({total_chars} chars)"
            )
            if isinstance(total_headings, int) and total_headings > 0:
                # Filtered out, not absent: the headings sit below `max_level`.
                return (
                    f"No headings at level {params.get('max_level')} or above in {where}; "
                    f"it has {total_headings} at deeper levels. Call again with a larger "
                    "max_level, or without it." + partial
                )
            return (
                f"No headings in {where}: "
                + ("" if partial else "its conversion marked no sections, so ")
                + "there is no outline to jump by. Find the passage with "
                f"filings_markdown_search(filing_id={filing_id}, query='<a heading or "
                "phrase>') instead, then read around its offset with filings_markdown_retrieve."
                + partial
            )

        head = (
            f"Outline of filing {filing_id}: {len(listed)} of "
            f"{payload.get('total_headings')} headings (document is {total_chars} chars)."
        )
        # A very long document is outlined only up to the API's scan bound: the
        # headings after it exist but are not listed, so say where it stops.
        head += partial
        if len(listed) < len(entries):
            head += f" {len(entries) - len(listed)} malformed entries were left out."
        # `truncated` also covers the scan bound. Trimming by `limit` shows as a
        # level cap the caller did not ask for: the API reports the deepest level
        # listed in full, below any cap asked for, or 0 (web#10737), so a trim
        # always changes it. Fewer entries than headings with no cap asked is
        # the same signal read from the counts.
        trimmed = payload.get("max_level") != params.get("max_level") or (
            params.get("max_level") is None
            and isinstance(total_headings, int)
            and len(entries) < total_headings
        )
        if payload.get("truncated") and (trimmed or not partial):
            full_to = payload.get("max_level")
            head += (
                " Not every heading is listed: past the limit the deepest levels keep "
                "only their longest sections"
                + (f" (every heading down to level {full_to} is here)" if full_to else "")
                + "."
                + (" Pass a larger `limit` (up to {max}), or a `max_level`, to change that.".format(max=_OUTLINE_MAX_LIMIT)
                   if params.get("limit", _OUTLINE_DEFAULT_LIMIT) < _OUTLINE_MAX_LIMIT else "")
                + " A section not listed here can still be found with filings_markdown_search."
            )
        head += (
            "\\nEach line: offset +length Llevel [pPDF-page] title. Read a section with "
            f"filings_markdown_retrieve(filing_id={filing_id}, offset=<offset>, "
            "limit=<length>); the window starts at the heading. A section longer "
            "than one window (150000 chars) continues at the next offset the read "
            "returns, up to offset+length.\\n"
        )
        # The result ceiling covers the whole result (#122). Lines go in until
        # the next would pass it, and what is left is counted: never cut
        # mid-line, never dropped without saying so.
        out = [head]
        used = len(head)
        for index, entry in enumerate(listed):
            line = _outline_line(entry)
            if used + len(line) + 1 > _MAX_RESULT_CHARS - _OUTLINE_NOTICE_ROOM:
                out.append(
                    f"... and {len(listed) - index} more headings, not shown to keep "
                    "the result inside its size limit: ask again with a smaller "
                    "`limit` or a `max_level`, or find a section not shown with "
                    "filings_markdown_search."
                )
                break
            out.append(line)
            used += len(line) + 1
        # The headings the client receives, not the ones upstream sent.
        record_result_count(len(out) - 1 - (out[-1].startswith("... and ")))
        return "\\n".join(out)
    except UpstreamHTTPError:
        # See #104 — must stay an error, not become a successful string result.
        raise
    except ToolInputError as exc:
        return _safe_error("filings_markdown_outline", exc)
    except Exception as exc:
        logger.exception("filings_markdown_outline failed")
        return _safe_error("filings_markdown_outline", exc)
'''


# Saved searches you pull (financial-reports/web#10851): filings_search_save,
# filings_search_new, filings_search_saved_list, filings_search_saved_delete.
# Emitted on every surface, but ONLY when the schema carries the endpoints
# (_saved_search_ready). The 2026-11-23 snapshot carries them; a snapshot taken
# with the web flag off would not, and the module would then be what it was
# before this block existed. The steering sentence in
# filings_search's description (SAVED_SEARCH_STEER) follows the same gate, so a
# description never names a tool that is not served.
SAVED_SEARCH_TOOLS_BLOCK = '''

# Saved searches you pull (financial-reports/web#10851). Hand-written over
# /filings/search/saved/ and its POST {id}/new/: save a filings_search query,
# then pull the filings ADDED to FinancialFilings since the previous pull. The
# point is A2 (late-publish drop): a caller re-running filings_search with a
# moving release_datetime_from misses a filing released before its last run but
# added after it, which backfills and late conversions make common. The pull
# runs on an added-to-platform cursor with a lookback, and the endpoint keeps the
# set it has returned, so each filing comes back once.
#
# EMITTED ONLY WHEN THE SCHEMA CARRIES THE ENDPOINTS (_saved_search_ready in
# main()). The web side hides them from the schema while
# CROSS_SEARCH_SAVED_SEARCHES_ENABLED is off, and answers 404, so tools emitted
# before then would fail on every call. The snapshot refresh that first carries
# them adds these four tools; the generic twins are dropped by
# _REPLACED_BY_SYNTHETIC / _PRUNED_EXCLUDE.
#
# Contract (web 46a7e56d8 and its review, schema read 2026-11-23):
#   save     POST /filings/search/saved/ {name, params, max_hits_per_run};
#            no `webhook` = a pulled search. `params` are /filings/search/'s
#            query params with `q` a list; the run owns added_to_platform_*,
#            ordering, page, page_size, cursor and view (400 if sent), and a
#            name the search does not take (group_by, max_results) is a 400 too.
#            At most 20 active per account (400 on `is_active`). Free.
#   pull     POST {id}/new/: the new hits, oldest first, at most
#            max_hits_per_run, RECORDED AS RETURNED by the same response: the
#            response is the delivery. `more` = hits left (pull again now);
#            `capped` = more than the search's result cap fell in the window
#            (some may never come back); `scan_complete` false = the scan
#            stopped early, so more may exist than returned (with no hits,
#            nothing was recorded). 409 delivers_to_webhook / saved_search_paused.
#            Billed as one search page when it returns a hit; empty is free.
#   repeat   POST {id}/new/?repeat_last_pull=true: the hits of the last pull
#            that returned any, again, with `pulled_at` (null: none yet), match
#            always null, nothing searched or recorded, free. The only recovery
#            for a pull whose response was lost.
#   list     GET /filings/search/saved/ (paginated). Free.
#   delete   DELETE /filings/search/saved/{id}/ (204). Free.
#   404      every route while the feature is off for the caller, and an id
#            that is not the caller's; the two cannot be told apart.
_SAVED_SEARCH_PATH = "/filings/search/saved/"
# Rows per list page: an account keeps at most 20 ACTIVE searches but any
# number of paused ones, and a row can carry five 200-character queries, so a
# page of 100 could pass the result ceiling (SPECHT on #224).
_SAVED_LIST_PAGE_SIZE = 20
# A pull is billed as one filings_search page, so it returns about what one
# default filings_search page does (20 rows). The API's own default (50) puts
# 50 filings' snippets into one result, a lot for an agent's context on every
# check; a burst past 20 costs one more (billed) pull, and the result says so.
_SAVED_SEARCH_DEFAULT_HITS = 20
_SAVED_SEARCH_MAX_HITS = 200
_SAVED_SEARCH_MAX_NAME = 200
# filings_search arguments a saved search cannot take, and why. Accepted in
# the signature (unlisted) so a call copied from filings_search is refused with
# the reason, not with FastMCP's bare "unexpected keyword argument".
_SAVED_SEARCH_REFUSED = {
    "ordering": "each pull returns the new filings oldest first, by when they were "
                "added to FinancialFilings",
    "group_by": "a saved search returns filings, not company rows",
    "page": "each pull returns the next new filings itself",
    "page_size": "use max_hits_per_pull",
    "limit": "use max_hits_per_pull",
    "max_results": "the search's own result cap applies",
    "added_to_platform_from": "each pull searches the filings added since the previous pull",
    "added_to_platform_to": "each pull searches the filings added since the previous pull",
}
# Kept free at the end of a pull's result for the footer lines.
_SAVED_PULL_FOOTER_ROOM = 2_000


async def _api_send_unreplayed(method: str, url: str, **kwargs: Any) -> httpx.Response:
    """One request that must not be replayed once it may have reached the API.

    `_api_post` retries a transport error and a 502/503/504, which is safe only
    for a POST that changes nothing (its docstring). A pull RECORDS its hits as
    it answers, and a save creates a row, so a replay after a lost or late
    answer would drop that pull's hits for good or save the search twice. So
    the only retry here is a 429 that `_retry_delay` calls retryable (a burst
    limit or `search_busy`): the throttles and the search-slot cap refuse a
    request before the view runs, so the first attempt did nothing.
    Connect-phase failures are already retried by the transport (`retries=2`),
    and those never reached the server. Every other failure is the caller's to
    explain. Auth and correlation are the client's request hooks, as for
    `_api_get`.
    """
    deadline = time.monotonic() + _RETRY_WALL_BUDGET
    slept = 0.0
    attempt = 0
    while True:
        response = await _api_client.request(method, url, **kwargs)
        if response.status_code != 429:
            return response
        remaining = min(_RETRY_429_BUDGET - slept, deadline - time.monotonic())
        delay = _retry_delay(
            response.status_code,
            response.text,
            _retry_after_seconds(response),
            attempt=attempt,
            remaining_budget=remaining,
        )
        if delay is None:
            return response
        attempt += 1
        slept += delay
        logger.warning(
            "upstream %s returned 429, retry %d after %.2fs", method, attempt, delay
        )
        await _retry_sleep(delay)


async def _api_delete(url: str, **kwargs: Any) -> httpx.Response:
    """DELETE the upstream. Not replayed after an ambiguous failure: a second
    DELETE of a row the first one removed answers 404, which would report a
    successful delete as a missing search."""
    return await _api_send_unreplayed("DELETE", url, **kwargs)


def _saved_search_id(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ToolInputError(
            "saved_search_id must be a positive integer, as filings_search_save and "
            "filings_search_saved_list return it"
        )
    return value


def _saved_unavailable(response: httpx.Response, action: str) -> UpstreamHTTPError:
    """A 404 on a route with no id: saved searches are off for this account.

    The web side answers every saved-search route with 404 until the feature is
    enabled for the caller (and an older API has no route at all), so this is
    not a missing object and the generic "check the id" hint would mislead."""
    return UpstreamHTTPError(
        f"Saved searches are not available on this FinancialFilings account yet, so "
        f"{action}. Meanwhile, to catch new filings re-run filings_search and keep "
        "track of the filing ids you have already seen: a filing released earlier "
        "can be added later, so do not rely on release dates alone.",
        upstream_status=response.status_code,
        request_id=_upstream_request_id(response),
        error_kind="saved_searches_unavailable",
    )


def _saved_not_found(response: httpx.Response, saved_id: int) -> UpstreamHTTPError:
    # An id that is not the caller's and a feature that is off both answer a
    # JSON 404 with no distinguishing type, so the message names both.
    return UpstreamHTTPError(
        f"No saved search {saved_id} on this account (filings_search_saved_list "
        "shows yours), or saved searches are not available on this account yet.",
        upstream_status=response.status_code,
        request_id=_upstream_request_id(response),
        error_kind="saved_search_not_found",
    )


def _saved_conflict(response: httpx.Response, saved_id: int, body: str) -> UpstreamHTTPError:
    """409 on a pull: the search delivers to a webhook, or is paused."""
    kind = (_parse_upstream_json(body) or {}).get("type")
    if kind == "delivers_to_webhook":
        message = (
            f"Saved search {saved_id} delivers its new filings to a webhook, so they "
            "cannot also be pulled here. Save the search again with "
            "filings_search_save to pull it (the new one starts from that moment)."
        )
    elif kind == "saved_search_paused":
        message = (
            f"Saved search {saved_id} is paused, so it cannot be pulled. It can be "
            "resumed through the FinancialFilings API; or save the search again with "
            "filings_search_save (the new one starts from that moment)."
        )
    else:
        message = _upstream_error_text(response, body)
    return UpstreamHTTPError(
        message,
        upstream_status=response.status_code,
        request_id=_upstream_request_id(response),
        error_kind=kind if kind in ("delivers_to_webhook", "saved_search_paused") else "unknown",
    )


def _saved_text(value: Any, limit: int = 300) -> str:
    """Upstream text on one line, capped."""
    text = " ".join(str(value if value is not None else "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _saved_params_text(params: Any) -> tuple[str, str]:
    """(queries, filters) of a saved search's `params`, for display."""
    if not isinstance(params, dict):
        return "?", "?"
    q = params.get("q")
    values = q if isinstance(q, list) else [q] if isinstance(q, str) else []
    queries = ", ".join(_echo_query(str(v)) for v in values) or "?"
    filters = ", ".join(
        f"{name}={_saved_text(value, 200)}"
        for name, value in params.items()
        if name != "q" and value not in (None, "")
    )
    return queries, filters or "none"


def _saved_hit_head(hit: dict) -> str:
    # Name and title capped so 200 head lines (the API's most per pull) stay
    # well inside the result ceiling on their own.
    company = hit.get("company") if isinstance(hit.get("company"), dict) else {}
    released = str(hit.get("release_datetime") or "")[:10] or "no release date"
    added = str(hit.get("added_to_platform") or "")[:10] or "?"
    return (
        f"- filing {hit.get('filing_id')} | {_saved_text(company.get('name'), 120) or '?'} "
        f"(company {company.get('id')}) | {hit.get('filing_type_code') or '?'} | "
        f"released {released} | added {added} | {_saved_text(hit.get('title'), 200)}"
    )


_SAVED_SNIPPETS_LEFT_OUT = (
    "    matched; snippets left out to keep the result inside its size limit "
    "(filings_markdown_search finds the passage)"
)


def _saved_hit_lines(hits: list, *, snippets: bool, budget: int) -> list[str]:
    """Every hit, ALWAYS: a pulled hit is never returned again, so one cut for
    length would be lost. Room for every head line (and, with snippets, the
    short left-out line under it) is reserved first; snippets then go in, in
    order, while what is left of `budget` allows."""
    heads = [_saved_hit_head(hit) for hit in hits]
    if not snippets:
        return heads
    fallback = len(_SAVED_SNIPPETS_LEFT_OUT) + 1
    room = budget - sum(len(head) + 1 + fallback for head in heads)
    lines: list[str] = []
    for hit, head in zip(hits, heads):
        lines.append(head)
        match = hit.get("match")
        if isinstance(match, dict):
            extra = _cross_search_match_lines(match)
        else:
            # Not _cross_search_match_lines(None): its "only the first 10 of a
            # page" reason is a filings_search fact, not a pull's.
            extra = ["    matched; no snippet was computed for this filing"]
        cost = sum(len(x) + 1 for x in extra) - fallback
        if cost > room:
            extra = [_SAVED_SNIPPETS_LEFT_OUT]
        else:
            room -= cost
        lines.extend(extra)
    return lines


def _saved_hits(payload: dict) -> list[dict]:
    # Every entry or none: the pull has already recorded each one as returned,
    # so dropping one would lose that filing for good (SPECHT on #224). A
    # malformed body is an error, and the caller can repeat the pull.
    hits = payload.get("hits")
    if not isinstance(hits, list) or not all(isinstance(h, dict) for h in hits):
        raise ValueError("hits")
    return hits


@mcp.tool(
    tags={"Filings"},
    annotations=ToolAnnotations(
        title="Save Search For New Filings",
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=False,
    ),
)
@subscription_required
async def filings_search_save(
    queries: Optional[list[str] | str] = None,
    name: Optional[str] = None,
    companies: Optional[list[int] | StrictInt | str] = None,
    countries: Optional[str] = None,
    types: Optional[str] = None,
    languages: Optional[str] = None,
    release_datetime_from: Optional[str] = None,
    release_datetime_to: Optional[str] = None,
    # None = the default, so a client that sends null for an omitted argument
    # is not refused by FastMCP's own validation.
    max_hits_per_pull: Optional[int] = None,
    # Unlisted (_FILINGS_SEARCH_SAVE_UNLISTED): filings_search's aliases and its
    # rare filters, accepted as there, and the arguments refused with a reason
    # (`view`, and `page` at 1, are ignored instead).
    company: Optional[int] = None,
    include_predecessors: Optional[bool] = None,
    query: Optional[str] = None,
    q: Optional[list[str] | str] = None,
    company_id: Optional[int] = None,
    ordering: Any = None,
    group_by: Any = None,
    page: Any = None,
    page_size: Any = None,
    limit: Any = None,
    max_results: Any = None,
    added_to_platform_from: Any = None,
    added_to_platform_to: Any = None,
    view: Any = None,
) -> str:
    """Save a filings_search query to check it for NEW filings: afterwards each
    filings_search_new(saved_search_id) call returns the matching filings added to
    FinancialFilings since the previous pull, each filing once. Use this to check a
    search repeatedly, instead of re-running filings_search with a moving
    release_datetime_from, which misses filings released earlier but added later.
    Takes filings_search's arguments: `queries` (1 to 5 phrases, OR-ed; pass the
    term's translations as separate entries) and the filters companies, countries,
    types, languages, release_datetime_from / _to. No ordering, group_by or paging:
    pulls return new filings oldest first. `name` labels it (default: the queries).
    `max_hits_per_pull` (1-200, default 20) caps the filings one pull returns; the
    rest wait for the next pull (unless a pull says the search is capped: then
    narrow it, as some matches may never be returned). The search starts now: for what already matches,
    run filings_search. Saving is free. An account can keep 20 active saved
    searches (filings_search_saved_list shows them, filings_search_saved_delete
    removes one)."""
    try:
        _require_auth_context()
        # `view` means nothing here (filings_search ignores it too), and page=1
        # is what a copied call carries by default: both are no-ops, not refusals.
        del view
        refused = {
            "ordering": ordering, "group_by": group_by,
            "page": None if page in (None, 1, "1") else page,
            "page_size": page_size, "limit": limit, "max_results": max_results,
            "added_to_platform_from": added_to_platform_from,
            "added_to_platform_to": added_to_platform_to,
        }
        for arg, value in refused.items():
            if value is not None and value != "":
                raise ToolInputError(
                    f"{arg} cannot be saved: {_SAVED_SEARCH_REFUSED[arg]}. Leave it out."
                )
        # The same aliases as filings_search: `q` for queries, `company_id` for
        # company.
        if q is not None:
            parts = [part for part in (queries, q) if not _blank_queries(part)]
            if len(parts) == 2:
                queries = [*_cross_search_queries(parts[0], None), *_cross_search_queries(parts[1], None)]
            elif parts:
                queries = parts[0]
        if company_id is not None:
            if company is not None and company != company_id:
                raise ToolInputError("company and company_id name different companies; send one")
            company = company_id
        values = _cross_search_queries(queries, query)
        company_ids = _cross_search_companies(companies)
        if include_predecessors and company is None and company_ids is None:
            raise ToolInputError("include_predecessors needs company or companies")
        if max_hits_per_pull is None:
            max_hits_per_pull = _SAVED_SEARCH_DEFAULT_HITS
        if (
            isinstance(max_hits_per_pull, bool)
            or not isinstance(max_hits_per_pull, int)
            or not 1 <= max_hits_per_pull <= _SAVED_SEARCH_MAX_HITS
        ):
            raise ToolInputError(
                f"max_hits_per_pull must be an integer from 1 to {_SAVED_SEARCH_MAX_HITS}"
            )
        if name is None or not str(name).strip():
            label = "; ".join(values)
            if len(label) > _SAVED_SEARCH_MAX_NAME:
                label = label[: _SAVED_SEARCH_MAX_NAME - 1] + "…"
        else:
            label = " ".join(str(name).split())
            if len(label) > _SAVED_SEARCH_MAX_NAME:
                raise ToolInputError(
                    f"name must be at most {_SAVED_SEARCH_MAX_NAME} characters"
                )
        # `q` is a list; every filter one scalar, as the endpoint stores it.
        # No `webhook` key: a search without one is pulled, never run on a
        # schedule.
        params: dict[str, Any] = {"q": values}
        for key, value in (
            ("company", company),
            ("companies", ",".join(str(i) for i in company_ids) if company_ids else None),
            ("include_predecessors", include_predecessors),
            ("countries", countries),
            ("languages", languages),
            ("types", types),
            ("release_datetime_from", release_datetime_from),
            ("release_datetime_to", release_datetime_to),
        ):
            if value is None or value == "":
                continue
            params[key] = value
        try:
            response = await _api_send_unreplayed(
                "POST",
                _SAVED_SEARCH_PATH,
                json={"name": label, "params": params, "max_hits_per_run": max_hits_per_pull},
            )
        except httpx.HTTPError as exc:
            raise UpstreamHTTPError(
                f"upstream filings_search_save request failed ({exc.__class__.__name__}). "
                "The search may have been saved anyway: check filings_search_saved_list "
                "before saving it again, so you do not keep two copies."
            ) from exc
        if response.status_code == 404:
            raise _saved_unavailable(response, "a search cannot be saved")
        if response.is_error:
            body = response.text[:_MAX_ERROR_BODY]
            payload = _parse_upstream_json(body) or {}
            if response.status_code == 400 and "is_active" in payload:
                # The active-search limit. The API's own sentence says so; the
                # model also needs the two tools that free a slot.
                raise UpstreamHTTPError(
                    _upstream_error_text(response, body)
                    + " List them with filings_search_saved_list and remove one with "
                    "filings_search_saved_delete, then save again.",
                    upstream_status=response.status_code,
                    request_id=_upstream_request_id(response),
                    error_kind=_classify_upstream_error(response.status_code, body),
                )
            if response.status_code >= 500:
                # A gateway 5xx can follow a POST the API applied (SPECHT on #224).
                raise UpstreamHTTPError(
                    _upstream_error_text(response, body)
                    + " The search may have been saved anyway: check "
                    "filings_search_saved_list before saving it again, so you do not "
                    "keep two copies.",
                    upstream_status=response.status_code,
                    request_id=_upstream_request_id(response),
                    error_kind=_classify_upstream_error(response.status_code, body),
                )
            _raise_upstream_text_error(response, body)
        try:
            saved = response.json()
        except ValueError:
            saved = None
        saved_id = saved.get("id") if isinstance(saved, dict) else None
        if isinstance(saved_id, bool) or not isinstance(saved_id, int):
            # A 2xx with no id cannot be pulled, and the row may exist: say so
            # rather than invent a success.
            raise UpstreamHTTPError(
                "upstream filings_search_save answered without a saved search id. "
                "Check filings_search_saved_list before saving it again.",
                upstream_status=response.status_code,
                request_id=_upstream_request_id(response),
            )
        shown, filters = _saved_params_text(saved.get("params") or params)
        per_pull = saved.get("max_hits_per_run") or max_hits_per_pull
        record_result_count(1)
        return "\\n".join([
            f'Saved search {saved_id} "{_saved_text(saved.get("name") or label, 200)}": '
            f"queries {shown}; filters: {filters}; up to {per_pull} filings per pull.",
            f"Pull its new filings with filings_search_new(saved_search_id={saved_id}), "
            "as often as you need: each pull returns the matching filings added to "
            "FinancialFilings since the previous one (the first pull: since now), "
            "oldest first, including filings released long ago that were added "
            "since, and each filing only once.",
            "It starts now: for the filings that already match, run filings_search.",
            "Saving was free; a pull is billed as one filings_search page when it "
            "returns filings, and an empty pull is free.",
            f"When it is no longer needed: filings_search_saved_delete(saved_search_id={saved_id}).",
        ])
    except UpstreamHTTPError:
        # See #104 — must stay an error, not become a successful string result.
        raise
    except ToolInputError as exc:
        return _safe_error("filings_search_save", exc)
    except Exception as exc:
        logger.exception("filings_search_save failed")
        return _safe_error("filings_search_save", exc)


_FILINGS_SEARCH_SAVE_UNLISTED = frozenset({
    "company", "include_predecessors", "query", "q", "company_id", "view",
    *_SAVED_SEARCH_REFUSED,
})
filings_search_save.parameters = _unlisted_schema(
    filings_search_save.parameters, _FILINGS_SEARCH_SAVE_UNLISTED
)


@mcp.tool(
    tags={"Filings"},
    annotations=ToolAnnotations(
        title="Pull New Filings Of A Saved Search",
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=False,
    ),
)
@subscription_required
async def filings_search_new(
    saved_search_id: int,
    repeat_last_pull: bool = False,
) -> str:
    """Pull the NEW filings of a saved search (filings_search_save): the matching
    filings added to FinancialFilings since the previous pull, oldest first,
    including filings released long ago that were added since and filings whose
    text arrived late. Each filing is returned ONCE: a pulled filing is not
    returned again, so keep what you need from the result. When the result says
    more are waiting, call again. An empty pull (no new filings since the last
    one) is free; a pull that returns filings is billed as one filings_search page
    (6 credits, 12 if any filing is a premium type). repeat_last_pull=true: only if
    the previous pull's result was lost (an error or a timeout), and before pulling
    again; it returns the filings of the last pull that returned any, without
    snippets, free."""
    try:
        _require_auth_context()
        saved_id = _saved_search_id(saved_search_id)
        if not isinstance(repeat_last_pull, bool):
            raise ToolInputError("repeat_last_pull must be true or false")
        url = f"{_SAVED_SEARCH_PATH}{saved_id}/new/"
        params = {"repeat_last_pull": "true"} if repeat_last_pull else None
        # Said on every failure of a real pull that may have run: the endpoint
        # records the hits as it answers, so an answer lost on the way here
        # loses them unless the caller repeats that pull. A repeat returns the
        # last pull that returned ANY filings, which is an earlier one if the
        # lost pull returned none or never ran: hence the pulled_at check.
        recover = (
            ""
            if repeat_last_pull
            else " If the pull went through anyway, its filings are recorded as "
            f"returned: call filings_search_new(saved_search_id={saved_id}, "
            "repeat_last_pull=true) before pulling again to get them back (if its "
            "pulled_at is a pull you already have, the lost one returned nothing or "
            "never ran)."
        )
        try:
            response = await _api_send_unreplayed("POST", url, params=params)
        except httpx.HTTPError as exc:
            raise UpstreamHTTPError(
                f"upstream filings_search_new request failed ({exc.__class__.__name__})."
                + recover
            ) from exc
        if response.is_error:
            body = response.text[:_MAX_ERROR_BODY]
            if response.status_code == 404:
                raise _saved_not_found(response, saved_id)
            if response.status_code == 409:
                raise _saved_conflict(response, saved_id, body)
            # 503 search_unavailable / search_too_slow are raised before the
            # search runs, so nothing was recorded; a 502/504 or a bare 5xx
            # may have come after the pull finished.
            ran = (_parse_upstream_json(body) or {}).get("type") not in (
                "search_unavailable", "search_too_slow"
            )
            if response.status_code >= 500 and recover and ran:
                raise UpstreamHTTPError(
                    _upstream_error_text(response, body) + recover,
                    upstream_status=response.status_code,
                    request_id=_upstream_request_id(response),
                    error_kind=_classify_upstream_error(response.status_code, body),
                )
            _raise_upstream_text_error(response, body)
        try:
            payload = response.json()
            hits = _saved_hits(payload)
        except (ValueError, AttributeError):
            raise UpstreamHTTPError(
                "upstream filings_search_new returned a body that is not a pull, so no "
                "filings can be listed." + recover,
                upstream_status=response.status_code,
                request_id=_upstream_request_id(response),
            )
        ref = payload.get("saved_search") if isinstance(payload.get("saved_search"), dict) else {}
        label = f'saved search {saved_id} "{_saved_text(ref.get("name"), 200)}"'
        # A repeat carries `pulled_at` and none of a pull's counters. An API that
        # ignored the flag ran a REAL pull: its hits are recorded, so render it
        # as one, saying so, rather than as the copy it is not.
        is_repeat = repeat_last_pull and "pulled_at" in payload and "window" not in payload
        record_returned_entities([h.get("filing_id") for h in hits])
        record_result_count(len(hits))
        if is_repeat:
            pulled_at = payload.get("pulled_at")
            if not pulled_at:
                return (
                    f"No pull of {label} has returned filings yet, so there is nothing "
                    "to repeat. Nothing was billed."
                )
            head = (
                f"Repeat of the pull at {_saved_text(pulled_at, 40)} for {label}: "
                f"{len(hits)} filing(s) that pull returned, without snippets "
                "(filings_markdown_search finds a passage); a filing you can no longer "
                "see, or that no longer matches the search, is left out. Nothing was "
                "searched, recorded or billed. Only the last pull that returned filings "
                "can be repeated: if that is a pull you already have, the lost one "
                "returned nothing or never ran."
            )
            return "\\n".join([head, *_saved_hit_lines(hits, snippets=False, budget=0)])
        lines: list[str] = []
        if repeat_last_pull:
            lines.append(
                "The FinancialFilings API ran a new pull instead of repeating the last "
                "one: the filings below are new and are now recorded as returned."
            )
        window = payload.get("window") if isinstance(payload.get("window"), dict) else {}
        span = (
            f"added to FinancialFilings between {_saved_text(window.get('added_to_platform_from'), 40)} "
            f"and {_saved_text(window.get('added_to_platform_to'), 40)}"
            if window else "added to FinancialFilings since the previous pull"
        )
        more = payload.get("more")
        more = more if isinstance(more, int) and not isinstance(more, bool) and more > 0 else 0
        capped = payload.get("capped") is True
        # Only an explicit false is an early stop; a pull that does not say is
        # read as complete, as the endpoint has always sent it.
        stopped_early = payload.get("scan_complete") is False
        footer: list[str] = []
        if more:
            footer.append(
                f"{'At least ' if capped else ''}{more} more new filing(s) are waiting: "
                f"call filings_search_new(saved_search_id={saved_id}) again now to get them."
            )
        if capped:
            footer.append(
                "More filings matched in this window than the search keeps (its first "
                "matches by relevance), so some new filings may never be returned. "
                "Narrow it: save a narrower search with filings_search_save, keep "
                "pulling this one until it has nothing new, then delete it."
            )
        if stopped_early:
            footer.append(
                "This pull stopped before checking every candidate, so it may be "
                "incomplete: more new filings may exist. Pull again later."
                + ("" if hits else " Nothing was recorded.")
            )
        if not hits:
            if stopped_early:
                lead = (
                    f"No new filing found for {label} among the candidates this pull "
                    f"checked ({span}). This is NOT an absence."
                )
            elif capped:
                lead = (
                    f"No new filing for {label} among the first matches this search "
                    f"keeps ({span}); new filings may exist beyond those."
                )
            else:
                lead = (
                    f"No new filings for {label} since the previous pull, or since it "
                    f"was saved ({span})."
                )
            return "\\n".join([*lines, lead, *footer, "Nothing was billed."])
        lines.append(
            f"{len(hits)} new filing(s) for {label}, {span}, oldest first. They are now "
            "recorded as returned: filings_search_new will not return them again, so "
            "keep what you need from this result."
        )
        body_budget = (
            _MAX_RESULT_CHARS - sum(len(x) + 1 for x in lines) - _SAVED_PULL_FOOTER_ROOM
        )
        lines.extend(_saved_hit_lines(hits, snippets=True, budget=body_budget))
        lines.extend(footer)
        lines.append(
            "Billed as one filings_search page: one Markdown request (6 credits, 12 if "
            "any filing above is a premium type)."
        )
        return "\\n".join(lines)
    except UpstreamHTTPError:
        # See #104 — must stay an error, not become a successful string result.
        raise
    except ToolInputError as exc:
        return _safe_error("filings_search_new", exc)
    except Exception as exc:
        logger.exception("filings_search_new failed")
        return _safe_error("filings_search_new", exc)


@mcp.tool(
    tags={"Filings"},
    annotations=ToolAnnotations(
        title="List Saved Searches",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
@subscription_required
async def filings_search_saved_list(page: int = 1) -> str:
    """List your saved searches (filings_search_save): each one's id, name, queries
    and filters, filings per pull, whether it is active and when it last ran. Pull
    one with filings_search_new(saved_search_id). Free."""
    try:
        _require_auth_context()
        try:
            page_no = max(1, int(page))
        except (TypeError, ValueError, OverflowError):
            raise ToolInputError("page must be an integer")
        try:
            response = await _api_get(
                _SAVED_SEARCH_PATH,
                params={"page": page_no, "page_size": _SAVED_LIST_PAGE_SIZE},
            )
        except httpx.HTTPError as exc:
            raise UpstreamHTTPError(
                f"upstream filings_search_saved_list request failed ({exc.__class__.__name__}). "
                "The FinancialFilings API was unreachable or timed out (already retried once)."
            ) from exc
        if response.status_code == 404 and page_no > 1:
            # A page past the last is a 404 too, and so is every page when saved
            # searches are off for this account: page 1 tells them apart (SPECHT
            # on #224). Listing is free, so the extra request costs nothing.
            try:
                first = await _api_get(
                    _SAVED_SEARCH_PATH, params={"page": 1, "page_size": _SAVED_LIST_PAGE_SIZE}
                )
            except httpx.HTTPError as exc:
                raise UpstreamHTTPError(
                    f"upstream filings_search_saved_list request failed ({exc.__class__.__name__}). "
                    "The FinancialFilings API was unreachable or timed out (already retried once)."
                ) from exc
            if first.status_code != 404:
                if first.is_error:
                    # Page 1 failing proves nothing about page N: report it.
                    _raise_upstream_text_error(first, first.text[:_MAX_ERROR_BODY])
                return (
                    f"No saved searches on page {page_no}. Call with page=1 for the "
                    "first ones."
                )
            response = first
        if response.status_code == 404:
            raise _saved_unavailable(response, "there are no saved searches to list")
        if response.is_error:
            _raise_upstream_text_error(response, response.text[:_MAX_ERROR_BODY])
        try:
            payload = response.json()
        except ValueError:
            payload = None
        results = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(results, list):
            raise UpstreamHTTPError(
                "upstream filings_search_saved_list returned a body that is not a list "
                "of saved searches.",
                upstream_status=response.status_code,
                request_id=_upstream_request_id(response),
            )
        rows = [r for r in results if isinstance(r, dict)]
        record_result_count(len(rows))
        if not rows:
            return (
                "No saved searches on this account. Save one with filings_search_save "
                "to pull its new filings with filings_search_new."
            )
        lines = [f"{payload.get('count', len(rows))} saved search(es) (page {page_no}):"]
        for row in rows:
            shown, filters = _saved_params_text(row.get("params"))
            if row.get("webhook") is not None:
                mode = "delivers to a webhook (cannot be pulled here)"
            elif row.get("is_active") is False:
                mode = "paused (cannot be pulled)"
            else:
                mode = "active, pulled with filings_search_new"
            last = row.get("last_run_at")
            status = row.get("last_status")
            ran = (
                f"last ran {_saved_text(last, 40)}"
                + (f" ({_saved_text(status, 40)})" if status else "")
                if last else "not pulled yet"
            )
            lines.append(
                f"- saved search {row.get('id')} | {_saved_text(row.get('name'), 200)} | "
                f"queries {shown} | filters: {filters} | up to "
                f"{row.get('max_hits_per_run')} per pull | {mode} | {ran} | "
                f"created {str(row.get('created_at') or '?')[:10]}"
            )
        if payload.get("next"):
            lines.append(f"More saved searches: call again with page={page_no + 1}.")
        return "\\n".join(lines)
    except UpstreamHTTPError:
        # See #104 — must stay an error, not become a successful string result.
        raise
    except ToolInputError as exc:
        return _safe_error("filings_search_saved_list", exc)
    except Exception as exc:
        logger.exception("filings_search_saved_list failed")
        return _safe_error("filings_search_saved_list", exc)


@mcp.tool(
    tags={"Filings"},
    annotations=ToolAnnotations(
        title="Delete Saved Search",
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
@subscription_required
async def filings_search_saved_delete(saved_search_id: int) -> str:
    """Delete a saved search by id (filings_search_saved_list shows them). Filings
    it already returned are not affected. Saving the same search again starts from
    that moment, so filings added in between are never pulled: delete only a search
    you no longer need. Free."""
    try:
        _require_auth_context()
        saved_id = _saved_search_id(saved_search_id)
        try:
            response = await _api_delete(f"{_SAVED_SEARCH_PATH}{saved_id}/")
        except httpx.HTTPError as exc:
            raise UpstreamHTTPError(
                f"upstream filings_search_saved_delete request failed ({exc.__class__.__name__}). "
                "It may have been deleted anyway: check filings_search_saved_list."
            ) from exc
        if response.status_code == 404:
            raise _saved_not_found(response, saved_id)
        if response.is_error:
            _raise_upstream_text_error(response, response.text[:_MAX_ERROR_BODY])
        record_result_count(1)
        return f"Deleted saved search {saved_id}. Nothing was billed."
    except UpstreamHTTPError:
        # See #104 — must stay an error, not become a successful string result.
        raise
    except ToolInputError as exc:
        return _safe_error("filings_search_saved_delete", exc)
    except Exception as exc:
        logger.exception("filings_search_saved_delete failed")
        return _safe_error("filings_search_saved_delete", exc)
'''


# As-reported facts tools (web#10586, built in web#4964). Hand-written, 1:1 with
# GET /filings/{id}/facts/ and GET /filings/{id}/statements/: same params, same
# shapes, nothing MCP-only. Always EMITTED (the generated module is the same
# whatever the flag), but REGISTERED only when MCP_UNSTD_FACTS_TOOLS=1 at
# runtime, so with the default (unset) they are in no tools/list anywhere and out
# of the README table and docs/token-budget.md. The flag stays off until the
# routes are public (web#10584); until then they 403 every non-staff caller.
# The company series tools (companies_series, companies_series_retrieve, 1:1 with
# GET /companies/{id}/series/ and /companies/{id}/series/{key}/, web#10909) live
# here too, behind their OWN flag MCP_FACT_SERIES_TOOLS=1: prod already runs with
# MCP_UNSTD_FACTS_TOOLS=1, and the series routes go public on a separate web flag,
# so sharing one flag would list them while they still 403. Same rules as above:
# emitted always, registered only with the flag, out of README and token budget.
# When the routes land in the snapshot, the schema loop would emit generic twins
# (filings_facts_retrieve, filings_statements_retrieve, companies_series_list,
# companies_series_retrieve); _REPLACED_BY_SYNTHETIC drops them, so these
# hand-built tools are the only ones for each job.
UNSTD_FACTS_TOOLS_BLOCK = '''

MCP_UNSTD_FACTS_TOOLS = os.environ.get("MCP_UNSTD_FACTS_TOOLS", "0").strip() == "1"
MCP_FACT_SERIES_TOOLS = os.environ.get("MCP_FACT_SERIES_TOOLS", "0").strip() == "1"

_UnstdStatement = Annotated[
    str | None,
    Field(
        description="Comma list of BS (balance sheet), IS (income statement), CI "
        "(comprehensive income), CF (cash flow), EQ (changes in equity); "
        "NOTE and OTHER also accepted. Default: statements BS-EQ, facts all."
    ),
]
_UNSTD_METHODS = Literal["xbrl", "structured", "llm"]


# Public series keys only (x_ XBRL, s_ structured). The route also takes l_/d_,
# which are not served; anything else must never reach the URL.
_SERIES_KEY_RE = re.compile(r"^[xs]_[0-9a-f]{16}$")
_AS_OF_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_UNSTD_NARROW_FILING = (
    "ask for fewer statements (e.g. statement=IS), or page filings_facts with "
    "statement= instead"
)
_UNSTD_NARROW_SERIES = (
    "narrow with search= (label or concept), period=annual or quarterly, or a "
    "smaller page_size="
)


def _unstd_path_value(name: str, value: Any) -> Any:
    """Validate one path parameter before it is formatted into the URL."""
    if name == "id":
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ToolInputError("id must be a positive integer")
        return value
    if name == "key":
        if not isinstance(value, str) or not _SERIES_KEY_RE.fullmatch(value):
            raise ToolInputError(
                "key must be a series key like x_0123456789abcdef "
                "(x_ or s_ and 16 hex digits), as returned by companies_series"
            )
        return value
    raise ValueError(f"no validator for path parameter {name!r}")


def _unstd_facts_empty_result(
    func_name: str,
    response: httpx.Response,
    body_text: str,
    path_params: dict[str, Any],
    *,
    method: Optional[str] = None,
) -> Optional[str]:
    """Return a non-error JSON string for expected domain-empty 404s, or None.

    Only recognised domain-empty upstream payloads are downgraded to isError=False
    (logging status="ok", has_data=False, upstream_status=404, error_kind=...).
    Missing filing/company IDs, unknown series keys (companies_series_retrieve),
    invalid pages, history_window, auth/quota, and 5xx stay loud UpstreamHTTPError.
    """
    if response.status_code != 404:
        return None
    payload = _parse_upstream_json(body_text) or {}
    req_id = _upstream_request_id(response)
    if (
        func_name == "filings_statements"
        and payload.get("code") == "statements_structure_unavailable"
    ):
        record_expected_miss(404, "statements_structure_unavailable", request_id=req_id)
        fid = path_params.get("id")
        facts_avail = bool(payload.get("facts_available", False))
        next_step = (
            f"flat numeric facts are available via filings_facts(id={fid})."
            if facts_avail
            else "use filings_markdown_retrieve or filings_markdown_search to read the filing directly."
        )
        return _json.dumps(
            {
                "available": False,
                "filing_id": fid,
                "code": "statements_structure_unavailable",
                "reason": payload.get("reason") or "structure_unavailable",
                "facts_available": facts_avail,
                "methods_available": payload.get("methods_available") or [],
                "message": f"Statement presentation structure is unavailable for filing {fid}; {next_step}",
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
    detail = str(payload.get("detail") or "").strip()
    method_note = f" for method={method!r}" if method else ""
    if func_name == "filings_statements" and detail == "No statements for this filing.":
        record_expected_miss(404, "no_statements", request_id=req_id)
        return _json.dumps(
            {
                "available": False,
                "filing_id": path_params.get("id"),
                "statements": [],
                "message": (
                    f"No extracted statements are available for this filing{method_note}. "
                    "Use filings_markdown_retrieve or filings_markdown_search to read the filing directly."
                ),
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
    if func_name == "filings_facts" and detail == "No facts for this filing.":
        record_expected_miss(404, "no_facts", request_id=req_id)
        return _json.dumps(
            {
                "available": False,
                "filing_id": path_params.get("id"),
                "results": [],
                "message": (
                    f"No extracted facts are available for this filing{method_note}. "
                    "Use filings_markdown_retrieve or filings_markdown_search to read the filing directly."
                ),
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
    if func_name == "companies_series" and detail == "No series for this company.":
        record_expected_miss(404, "no_series", request_id=req_id)
        return _json.dumps(
            {
                "available": False,
                "company_id": path_params.get("id"),
                "results": [],
                "message": (
                    "No extracted fact series are available for this company. "
                    "Check companies_financials_retrieve or filings_list instead."
                ),
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
    return None


async def _unstd_facts_get(
    func_name: str,
    path: str,
    path_params: dict[str, Any],
    params: dict[str, Any],
    narrow_hint: str,
) -> str:
    """GET an as-reported facts endpoint, return its JSON compact (no indent).

    `path` is a template such as "/filings/{id}/statements/"; every value in
    `path_params` is validated before it is formatted in, so no argument can
    rewrite the request path. The Django body is already compact and omits
    nulls, so this is a pass-through re-serialisation. Errors follow the
    text-tool contract (#104): an upstream 4xx/5xx raises with the forwarded
    field message.
    """
    try:
        _require_auth_context()
        url = path.format(**{k: _unstd_path_value(k, v) for k, v in path_params.items()})
        for _pg_key in ("page", "page_size"):
            _pg_val = params.get(_pg_key)
            if _pg_val is not None and int(_pg_val) < 1:
                raise ToolInputError(f"{_pg_key} must be >= 1")
        _as_of = params.get("as_of")
        if _as_of is not None:
            try:
                if not _AS_OF_RE.fullmatch(str(_as_of)):
                    raise ValueError
                _dt.date.fromisoformat(str(_as_of))
            except ValueError:
                raise ToolInputError("as_of must be a date in YYYY-MM-DD format") from None
        query = {k: v for k, v in params.items() if v is not None}
        if "page_size" in query:
            query = {**query, "page_size": min(int(query["page_size"]), _MAX_PAGE_SIZE)}
        response = await _api_get(url, params=query)
        if response.is_error:
            body_text = response.text[:_MAX_ERROR_BODY]
            miss = _unstd_facts_empty_result(
                func_name,
                response,
                body_text,
                path_params,
                method=query.get("method"),
            )
            if miss is not None:
                return miss
            _raise_upstream_text_error(response, body_text)
        data = _scrub_response(response.json())
        if isinstance(data, dict) and isinstance(data.get("results"), list):
            record_result_count(len(data["results"]))
        out = _json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        if len(out) > _MAX_RESULT_CHARS:
            # The statements and series-detail routes are one unpaginated
            # document; a large group can pass what a tool result may carry, and
            # a client cut mid-JSON leaves the model half a table. Say how to narrow.
            raise ToolInputError(
                f"result is {len(out):,} characters, over the {_MAX_RESULT_CHARS:,} "
                f"one tool result can carry; {narrow_hint}"
            )
        return out
    except UpstreamHTTPError:
        # See #104 — must stay an error, not become a successful string result.
        raise
    except ToolInputError as exc:
        return _safe_error(func_name, exc)
    except Exception as exc:
        logger.exception("%s failed", func_name)
        return _safe_error(func_name, exc)


_UNSTD_ANNOTATIONS = dict(
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False,
)

if MCP_UNSTD_FACTS_TOOLS:

    @mcp.tool(
        tags={"Filings"},
        annotations=ToolAnnotations(title="Filing Statements As Reported", **_UNSTD_ANNOTATIONS),
    )
    @subscription_required
    async def filings_statements(
        id: int,
        statement: _UnstdStatement = None,
        method: Annotated[
            _UNSTD_METHODS | None,
            Field(
                description="Default: the filer's own (xbrl or structured) when the "
                "filing has them, else llm (read from the report, not authoritative)."
            ),
        ] = None,
        scope: Annotated[
            Literal["consolidated", "separate", "all"] | None,
            Field(
                description="Whose statements. Default: the group's (consolidated) where "
                "the filing has any, else the company's own (separate). separate = the "
                "parent-only or individual statements; all = both, each table labelled. "
                "The response's scopes_available says which the filing has."
            ),
        ] = None,
    ) -> str:
        """ONE filing's financial statements AS REPORTED: the company's own line
        items and labels, in printed order, nested as printed, with every period
        column the filing shows (default BS,IS,CI,CF,EQ; one document, no pages).
        Each statement lists `periods` once; each row's `values` and `refs` align
        with them by index. Values are decimal strings, fully scaled. They are the
        filer's XBRL (or other structured) figures where it tagged them, otherwise
        read from the report (`method`: llm, flat rows, not authoritative). No note
        numbers. For one comparable value per line item across companies and years
        use companies_financials_retrieve instead; use this tool when the question
        is what a PARTICULAR filing printed."""
        return await _unstd_facts_get(
            "filings_statements", "/filings/{id}/statements/", {"id": id},
            {"statement": statement, "method": method, "scope": scope},
            _UNSTD_NARROW_FILING,
        )

    @mcp.tool(
        tags={"Filings"},
        annotations=ToolAnnotations(title="Filing Facts As Reported", **_UNSTD_ANNOTATIONS),
    )
    @subscription_required
    async def filings_facts(
        id: int,
        statement: _UnstdStatement = None,
        method: Annotated[
            _UNSTD_METHODS | None,
            Field(
                description="Only facts of this method. Default: every method the "
                "filing has, mixed; check each fact's `method`."
            ),
        ] = None,
        scope: Annotated[
            str | None,
            Field(
                description="Comma list: only facts of these entities: consolidated (the "
                "group), separate (the parent's own), segment, other, unknown. Default: all."
            ),
        ] = None,
        page: int | None = None,
        page_size: int | None = None,
    ) -> str:
        """ONE filing's numeric facts AS REPORTED, as a flat list (paginated, max
        100), notes included: the company's own label, the XBRL concept where
        tagged, statement, period, unit and dimensions. `value` is a decimal
        string, fully scaled (`as_printed` is the printed figure and scale, for
        audit). XBRL or structured facts are the filer's own; llm facts are read
        from the report, carry `confidence` and are not authoritative (only
        accepted facts are served).
        No note numbers. Prefer filings_statements for the statement tables; use
        this for notes or to find one tagged figure."""
        return await _unstd_facts_get(
            "filings_facts", "/filings/{id}/facts/", {"id": id},
            {"statement": statement, "method": method, "scope": scope,
             "page": page, "page_size": page_size},
            _UNSTD_NARROW_FILING,
        )


_SeriesPeriod = Annotated[
    Literal["annual", "quarterly"] | None,
    Field(
        description="annual = fiscal-year values and year-end balances; quarterly = "
        "quarter values and every balance date. Default: both."
    ),
]
_SeriesAsOf = Annotated[
    str | None,
    Field(
        description="YYYY-MM-DD: only what had been filed by the end of that day "
        "(point in time, later restatements excluded). Default: all filed to date. On the "
        "largest companies this can fail with 422 series_too_large; drop it then."
    ),
]

if MCP_FACT_SERIES_TOOLS:

    @mcp.tool(
        tags={"Companies"},
        annotations=ToolAnnotations(title="Company Fact Series", **_UNSTD_ANNOTATIONS),
    )
    @subscription_required
    async def companies_series(
        id: int,
        period: _SeriesPeriod = None,
        as_of: _SeriesAsOf = None,
        search: Annotated[
            str | None,
            Field(description="Only series whose label or concept contains this text."),
        ] = None,
        page: int | None = None,
        page_size: int | None = None,
    ) -> str:
        """ONE company's reported line items as time series, one summary per
        series (paginated, max 100, most periods first): the filer's own label,
        concept, unit, scope, period count and gaps, and the latest value with
        its source filing. XBRL and structured filings only (no values read
        from reports). Values are decimal strings, fully scaled. Each `key` is
        stable across refreshes; pass it to companies_series_retrieve for the
        full history. For standardised, comparable line items across companies
        use companies_financials_retrieve; for what one filing printed use
        filings_statements."""
        return await _unstd_facts_get(
            "companies_series", "/companies/{id}/series/", {"id": id},
            {"period": period, "as_of": as_of, "search": search,
             "page": page, "page_size": page_size},
            _UNSTD_NARROW_SERIES,
        )

    @mcp.tool(
        tags={"Companies"},
        annotations=ToolAnnotations(title="Company Fact Series History", **_UNSTD_ANNOTATIONS),
    )
    @subscription_required
    async def companies_series_retrieve(
        id: int,
        key: Annotated[
            str,
            Field(
                description="Series key from companies_series (x_ or s_ plus 16 hex "
                "digits). Any of the series' member keys resolves to it."
            ),
        ],
        period: _SeriesPeriod = None,
        as_of: _SeriesAsOf = None,
    ) -> str:
        """ONE series' full history for a company, as reported: every period's
        value with its source filing and version, `restated` and
        `previous_value` where a later filing changed it, plus the member keys
        merged into the series. XBRL and structured only; values are decimal
        strings, fully scaled. Keys are stable, so a key saved earlier still
        works. Find keys with companies_series; for standardised values use
        companies_financials_retrieve."""
        return await _unstd_facts_get(
            "companies_series_retrieve", "/companies/{id}/series/{key}/",
            {"id": id, "key": key},
            {"period": period, "as_of": as_of},
            "pass period=annual or period=quarterly for one of them",
        )
'''


# Guide TOOLS — the fr://guide/* resource content exposed ALSO as tools, for
# tool-only MCP clients that can't read MCP resources. Emitted on the pruned
# default surface (they stand in for the dropped ISIC/reference tools).
#
# NOTE: the `@mcp.resource` decorator rebinds `_resource_*` to a FastMCP
# FunctionResource (NOT callable). Call `.fn()` to invoke the underlying
# function. test_redesign::test_guide_tools_return_content exercises this so a
# call-time break can't ship again (the first cut shipped `_resource_x()` which
# raised "'FunctionResource' object is not callable" on every invocation).
GUIDE_TOOLS_BLOCK = '''

@mcp.tool(
    annotations=ToolAnnotations(
        title="FinancialFilings filing-type taxonomy",
        readOnlyHint=True, destructiveHint=False,
        idempotentHint=True, openWorldHint=False,
    ),
)
async def get_fr_filing_type_taxonomy() -> str:
    """The full 30-code filing-type taxonomy (codes + categories). Read before
    filtering filings by type — especially for ESG, governance, M&A, dividends,
    transcripts, or any type beyond 10-K / IR / ER / MDA / DIRS."""
    return _resource_filing_types.fn()


@mcp.tool(
    annotations=ToolAnnotations(
        title="FinancialFilings industry classification (ISIC)",
        readOnlyHint=True, destructiveHint=False,
        idempotentHint=True, openWorldHint=False,
    ),
)
async def get_fr_industry_classification_isic() -> str:
    """The ISIC industry hierarchy (sections/divisions/groups/classes) and how
    to screen peers. Read for any sector, industry, or peer-comparison query,
    then screen with companies_list(sector=...)."""
    return _resource_industry.fn()


@mcp.tool(
    annotations=ToolAnnotations(
        title="FinancialFilings markdown-fetch strategy",
        readOnlyHint=True, destructiveHint=False,
        idempotentHint=True, openWorldHint=False,
    ),
)
async def get_fr_markdown_fetch_strategy() -> str:
    """When and how to fall back to filings_markdown_retrieve for values the
    normalized financials dataset doesn't carry, including processing_status
    caveats (a hint, not a gate) and pagination."""
    return _resource_markdown.fn()
'''


PROMPTS_BLOCK = '''
# ---------------------------------------------------------------------------
# MCP Prompts — server-defined slash commands for recurring workflows.
# Registered via @mcp.prompt(); surface in MCP clients as slash commands.
# ---------------------------------------------------------------------------
from mcp.types import PromptMessage, TextContent


@mcp.prompt(
    name="compare_financials_yoy",
    description=(
        "Compute year-over-year deltas for a company's reported financials "
        "(revenue, EBITDA, net income, debt, cash flow, etc.). Use whenever "
        "the user asks how a company changed vs the prior year or wants a "
        "YoY table — prefer this over manually orchestrating two "
        "companies_financials_retrieve calls and computing deltas by hand."
    ),
)
async def compare_financials_yoy(
    ticker_or_name: str,
    current_fiscal_year: str,
    prior_fiscal_year: str,
) -> list[PromptMessage]:
    """Guided message sequence for a YoY financial comparison workflow.

    Both years are annotated `str`, not `int` — see the note in
    summarize_recent_filings for why. They are only interpolated into the
    instruction text, so the `int` annotation bought nothing and cost 9
    masked prod failures (#93).
    """
    instructions = (
        f"You will compare {ticker_or_name}'s financials for FY"
        f"{current_fiscal_year} vs FY{prior_fiscal_year} using ONLY the "
        "FinancialFilings MCP server.\\n\\n"
        "Steps:\\n"
        f"1. Call `companies_list` with search=\\"{ticker_or_name}\\" to "
        "resolve the company. If multiple results, pick the one whose "
        "primary listing matches the user's intent; if ambiguous, ask "
        "the user.\\n"
        "2. Call `companies_financials_retrieve` twice — once with "
        f"fiscal_year={current_fiscal_year} and once with "
        f"fiscal_year={prior_fiscal_year}.\\n"
        "3. Summarize the top 8 line items by absolute change. For each, "
        "report: absolute delta, percent change, and the reporting "
        "currency. Never aggregate across currencies. If the reporting "
        "currency changed between the two years, surface both currencies "
        "side-by-side and STOP — do not compute a delta. If a line item "
        "is null in one year, render it as 'n/a' (not 0).\\n"
        "4. Cite filing type and period_end_date for each value used."
    )
    return [
        PromptMessage(role="user", content=TextContent(type="text", text=instructions)),
    ]


@mcp.prompt(
    name="find_filing_section",
    description=(
        "Locate and return a named section (risk factors, MD&A, going "
        "concern, segment data, climate disclosures, etc.) from a "
        "company's most recent filing of a given type. Use instead of "
        "fetching the full markdown and grepping manually — this prompt "
        "searches the filing instead of paging it and refuses to fabricate "
        "when the section is absent."
    ),
)
async def find_filing_section(
    ticker_or_name: str,
    filing_type: str,
    section_keyword: str,
) -> list[PromptMessage]:
    """Guide the assistant through resolve → list → in-filing search → read
    around the hit, with a filings_search shortcut across the company's filings."""
    instructions = (
        f"Find the section in {ticker_or_name}'s most recent {filing_type} "
        f"that discusses '{section_keyword}'.\\n\\n"
        "Steps:\\n"
        f"1. `companies_list` with search=\\"{ticker_or_name}\\".\\n"
        f"2. Map '{filing_type}' to a filing-type code for the `type` param. "
        "Common mappings:\\n"
        "   annual report / 10-K / 20-F   →  '10-K'\\n"
        "   ESEF annual / EU annual       →  '10-K-ESEF'\\n"
        "   10-Q / quarterly / interim    →  'IR'\\n"
        "   earnings release              →  'ER'\\n"
        "   MD&A                          →  'MDA'\\n"
        "   ESG / sustainability          →  'SR'\\n"
        "   governance                    →  'CGR'\\n"
        "   call transcript               →  'CT'\\n"
        "   investor presentation         →  'IP'\\n"
        "   M&A                           →  'TAR'\\n"
        "   insider transactions          →  'DIRS'\\n"
        "   For anything else, call `filing_types_list` first.\\n"
        f"3. `filings_list` with company=<id>, type=<mapped>, "
        "ordering=-release_datetime, page_size=10. Take the NEWEST row — that "
        "is the answer. `processing_status` is a response field, NOT a filter, "
        "so do NOT make it a selection gate: if it is null or absent, just "
        "proceed. Treat it only as "
        "an explanation if a markdown fetch then comes back empty.\\n"
        "4. On a long filing (an annual report, a 10-K), first "
        "`filings_markdown_outline` with filing_id=<that id>: it lists the "
        "headings with their character offsets. If one names the section, "
        "skip to `filings_markdown_retrieve` with that offset. Otherwise, or "
        "if the outline has few or no headings: "
        f"`filings_markdown_search` with filing_id=<that id>, "
        f"query=\\"{section_keyword}\\". It searches the WHOLE filing in one "
        "call and returns each hit with a character offset. No hit: retry "
        "once or twice with the section's usual heading or a synonym, in the "
        "filing's language. Then `filings_markdown_retrieve` with that "
        "filing_id and offset=max(0, <the best hit's offset> - 200) to read "
        "the section around it. Do NOT page the filing from offset 0. If the "
        "search result NOTES a hit is past what filings_markdown_retrieve can "
        "reach, do not retrieve it: quote the search context and say only that "
        "passage was available.\\n"
        f"   SHORTCUT: `filings_search` with queries=[\\"{section_keyword}\\", "
        "<its translations>], companies=<id>, types=<mapped>, "
        "ordering=\\"-release_datetime\\" lists this company's filings of that "
        "type that mention it, newest first across all its matches, with snippets. "
        "The newest filing of that type may not mention it at all, so it does "
        "not decide which filing is newest; step 3 does. Use it when the newest filing has no hit or no Markdown: "
        "say so first, then name the older filing you answered from.\\n"
        f"5. Return ONLY the markdown excerpt containing "
        f"'{section_keyword}', plus 2 paragraphs of surrounding context. "
        "Cite filing type and publication date. If neither the keyword nor "
        f"the synonyms you tried occur in the filing, say 'Section matching "
        f"\\"{section_keyword}\\" not found in filing <id> (searched the whole "
        "filing for: <the terms you tried>)' — do NOT fabricate content from "
        "training data."
    )
    return [
        PromptMessage(role="user", content=TextContent(type="text", text=instructions)),
    ]


@mcp.prompt(
    name="summarize_recent_filings",
    description=(
        "Produce a dated briefing of every filing a company published in "
        "a recent window, grouped by category with materiality flags. Use "
        "for earnings-call prep, due-diligence catch-up, or 'what did X "
        "file recently' — saves ~6 tool calls vs assembling manually and "
        "uses server-side date filtering so active filers (Tesla et al.) "
        "are not silently truncated."
    ),
)
async def summarize_recent_filings(
    ticker_or_name: str,
    lookback_days: str = "90",
) -> list[PromptMessage]:
    """List recent filings and ask the model to produce a tight briefing.

    `lookback_days` is annotated `str`, not `int`, on purpose. MCP transports
    prompt arguments as strings (spec: `prompts/get` arguments is
    `map[string]string`), so a non-`str` annotation makes FastMCP coerce via
    pydantic in `_convert_string_arguments` — which hard-raises on anything
    non-numeric and is then masked as the useless "Error rendering prompt
    <name>." Production sent us '', '$2' (an unsubstituted placeholder),
    free text, and an entire double-encoded JSON args object in this field.
    Parse leniently here instead of letting the framework reject the call.
    """
    import re
    from datetime import date, timedelta
    _match = re.search(r"\\d+", str(lookback_days or ""))
    # Truncate the digit run BEFORE int(): CPython raises ValueError above
    # sys.get_int_max_str_digits() (4300 by default since 3.11), and that
    # exception would surface from this body as the same masked
    # "Error rendering prompt ..." this fix exists to remove. 8 digits is far
    # past the clamp below, so nothing legitimate is lost.
    _digits = _match.group()[:8] if _match else ""
    # Clamp to a sane window: junk like '$2' still yields *a* briefing rather
    # than a crash, and an absurd value can't push `cutoff` out of range.
    days = min(max(int(_digits), 1), 3650) if _digits else 90
    cutoff = (date.today() - timedelta(days=days)).isoformat()
    instructions = (
        f"Summarize {ticker_or_name}'s regulatory filings from the last "
        f"{days} days (released on or after {cutoff}).\\n\\n"
        "Steps:\\n"
        f"1. `companies_list` with search=\\"{ticker_or_name}\\".\\n"
        f"2. `filings_list` with company=<id>, "
        f"release_datetime_from='{cutoff}', "
        "ordering=-release_datetime, page_size=50. The server-side "
        "release_datetime_from filter avoids the silent-truncation bug "
        "you get from in-memory filtering on a small page. If "
        "response.count > 50, tell the user how many were elided.\\n"
        "3. Produce a briefing: one bullet per filing with type, "
        "release_datetime, and a one-line significance assessment. "
        "Group by filing category (annual / interim / ad-hoc / "
        "insider).\\n"
        "4. Highlight anything that looks material (guidance changes, "
        "M&A language, going-concern flags) and call it out in a "
        "'Watch items' section. Do NOT fetch markdown bodies unless the "
        "user asks."
    )
    return [
        PromptMessage(role="user", content=TextContent(type="text", text=instructions)),
    ]
'''


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def snake_case(s: str) -> str:
    s = re.sub(r"(?<!^)(?=[A-Z])", "_", s).lower()
    return re.sub(r"[^a-z0-9_]+", "_", s).strip("_")


def resolve_ref(full_schema: dict, ref: str) -> dict:
    if not ref.startswith("#/"):
        return {}
    current: Any = full_schema
    for part in ref[2:].split("/"):
        current = current.get(part, {}) if isinstance(current, dict) else {}
    return current


# Tools whose response shape is well-defined and stable enough to commit
# to as a server-advertised JSON Schema. The MCP 2025-11-25 spec MAKES
# `outputSchema` optional but, when declared, mandates that returned
# results conform — so we keep this list narrow on purpose. Adding new
# tools here is a deliberate spec-contract choice: new tools may be
# added freely with markdown output (no schema) and only get promoted
# to the structured set once their response shape is reviewed.
STRUCTURED_OUTPUT_TOOLS = {
    "companies_list",
    "companies_retrieve",
    "companies_financials_retrieve",
    "filings_list",
    "filings_retrieve",
    "isins_list",
}


def deeply_inline_refs(node: Any, full_schema: dict, _seen: tuple[str, ...] = ()) -> Any:
    """Walk a JSON-Schema fragment and substitute any `$ref` with the
    referenced node, inlined.

    OpenAPI uses `$ref` everywhere; the MCP `outputSchema` field is a
    standalone JSON Schema and renderers can't always follow refs back
    into a parent document. Inlining produces a self-contained schema.

    Cycle protection: `_seen` tracks the chain of refs we're inside; if
    we hit one we've already visited, we stop expansion (replace with
    `{}` so the outer schema is still well-formed). Real OpenAPI rarely
    cycles in response shapes, but defence in depth.
    """
    if isinstance(node, dict):
        if "$ref" in node and isinstance(node["$ref"], str):
            ref = node["$ref"]
            if ref in _seen:
                # Cycle — stop here. The advertised schema becomes a
                # permissive object at this point rather than infinite.
                return {"type": "object", "additionalProperties": True}
            target = resolve_ref(full_schema, ref)
            if not target:
                return {}
            return deeply_inline_refs(target, full_schema, _seen + (ref,))
        out: dict[str, Any] = {}
        for k, v in node.items():
            if k == "$ref":
                continue
            out[k] = deeply_inline_refs(v, full_schema, _seen)
        return out
    if isinstance(node, list):
        return [deeply_inline_refs(item, full_schema, _seen) for item in node]
    return node


def _fix_nullable(node: Any) -> Any:
    """Convert OpenAPI 3.0 ``nullable: true`` to JSON Schema ``type: [T, 'null']``.

    OpenAPI 3.0 uses ``{"type": "string", "nullable": true}`` but JSON Schema
    (and MCP output validation) requires ``{"type": ["string", "null"]}``.
    """
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        is_nullable = node.get("nullable") is True
        for k, v in node.items():
            if k == "nullable":
                continue
            out[k] = _fix_nullable(v)
        if is_nullable and "type" in out:
            t = out["type"]
            if isinstance(t, str):
                out["type"] = [t, "null"]
            elif isinstance(t, list) and "null" not in t:
                out["type"] = t + ["null"]
        return out
    if isinstance(node, list):
        return [_fix_nullable(item) for item in node]
    return node


def _relax_nullable_required(node: Any) -> Any:
    """Drop nullable properties from every object's ``required`` list.

    A property that can be null — or that the upstream API simply omits for some
    rows — must NOT be ``required`` in the MCP output schema. FastMCP validates
    each tool result against the schema, and a missing key for a "required" field
    hard-fails the ENTIRE call with ``'X' is a required property`` even though the
    API response is perfectly valid. Concrete bug: ``FilingSummary.document_url``
    is required+nullable, so ``filings_list`` errored on any filing with no
    document (e.g. ASML); the OpenAPI spec marks ~30 ``Company`` fields the same
    way (ticker, logo, sector, …), so nearly every structured tool could fail on a
    sparsely-populated row. Runs AFTER ``_fix_nullable`` (nullable already
    normalised to ``type: [T, "null"]``). Mutates in place; returns the node."""
    def _is_nullable(p: Any) -> bool:
        if not isinstance(p, dict):
            return False
        t = p.get("type")
        if t == "null" or (isinstance(t, list) and "null" in t):
            return True
        return any(_is_nullable(s) for s in (p.get("anyOf") or []) + (p.get("oneOf") or []))

    if isinstance(node, dict):
        props = node.get("properties")
        req = node.get("required")
        if isinstance(props, dict) and isinstance(req, list):
            kept = [r for r in req if not _is_nullable(props.get(r))]
            if kept:
                node["required"] = kept
            else:
                node.pop("required", None)
        for v in node.values():
            _relax_nullable_required(v)
    elif isinstance(node, list):
        for it in node:
            _relax_nullable_required(it)
    return node


def _make_fields_nullable(node: Any) -> Any:
    """Make every typed node in the output schema tolerate ``null``.

    The upstream API serializer returns ``null`` for fields the OpenAPI spec
    declares NON-nullable — e.g. ``ListedStockExchange.ticker`` / ``.website`` for
    whole exchanges (Shenzhen, Saudi, Shanghai, NSE India, Abu Dhabi…). FastMCP
    output validation then hard-fails with ``None is not of type 'string'`` and
    rejects the ENTIRE result, breaking ``companies_retrieve`` for every company
    listed on those exchanges. #49 dropped nullable-TYPED fields from ``required``
    but did NOT handle non-nullable fields the API nulls (a value/type violation,
    not a missing key). A thin proxy must never reject a valid upstream response,
    so add ``"null"`` to every declared ``type``: any field may be null. Run
    BEFORE ``_relax_nullable_required`` (which then clears the now-nullable fields
    from ``required`` too). Mutates in place; returns the node."""
    if isinstance(node, dict):
        # Combinator nodes (oneOf/anyOf/allOf) already express nullability via a
        # {"type":"null"} branch. Adding "null" to a sibling branch would make null
        # match MULTIPLE branches and break oneOf validation ("None is valid under
        # each of …", seen on `legal_form`). Leave those constructs untouched and
        # don't recurse into their branch lists; only widen plain typed nodes.
        # Strip `format` assertions (e.g. "uri"): the upstream API returns empty
        # strings for `format:uri` fields like ir_link/website, which jsonschema
        # tolerates (format is advisory) but a strict Pydantic-based MCP client
        # rejects ("Input should be a valid URL, input is empty"). A thin proxy
        # must not assert a constraint the upstream data violates.
        node.pop("format", None)
        # drf-spectacular renders a DESCRIBED enum as a single-branch allOf:
        # `{"allOf": [{"$ref": <Enum>}], "description": ...}`. That has no null
        # branch, and the skip below leaves it enum-only, so a null value (e.g.
        # `processing_status`, which the API does null) failed validation for
        # the WHOLE result. A one-branch allOf is just that branch, so rewrite it
        # as "that branch, or null". Multi-branch combinators are left alone.
        _all = node.get("allOf")
        if (
            isinstance(_all, list)
            and len(_all) == 1
            and "type" not in node
            and not any(k in node for k in ("oneOf", "anyOf"))
        ):
            node["anyOf"] = [node.pop("allOf")[0], {"type": "null"}]
        has_combinator = any(k in node for k in ("oneOf", "anyOf", "allOf"))
        if not has_combinator:
            t = node.get("type")
            if isinstance(t, str) and t != "null":
                node["type"] = [t, "null"]
            elif isinstance(t, list) and "null" not in t:
                node["type"] = t + ["null"]
        for k, v in node.items():
            if k in ("oneOf", "anyOf", "allOf"):
                continue
            _make_fields_nullable(v)
    elif isinstance(node, list):
        for it in node:
            _make_fields_nullable(it)
    return node


def _strip_hidden_from_schema(node):
    """Remove every `CLIENT_HIDDEN_FIELDS` key from any `properties` map in a
    JSON-Schema dict (and from any sibling `required` list), recursively.

    Keeps the emitted `output_schema` consistent with what `_scrub_response`
    actually returns: a field that's stripped at runtime is never advertised
    in `tools/list`. Mutates in place — callers pass a deep copy so the shared
    inlined snapshot schema is never corrupted. Returns `node`."""
    if isinstance(node, dict):
        props = node.get("properties")
        if isinstance(props, dict):
            for _hidden in CLIENT_HIDDEN_FIELDS:
                props.pop(_hidden, None)
            req = node.get("required")
            if isinstance(req, list):
                node["required"] = [r for r in req if r not in CLIENT_HIDDEN_FIELDS]
        for _v in node.values():
            _strip_hidden_from_schema(_v)
    elif isinstance(node, list):
        for _item in node:
            _strip_hidden_from_schema(_item)
    return node


def extract_response_schema(operation: dict, full_schema: dict) -> dict | None:
    """Return the `application/json` 200-response JSON Schema for an
    operation, with all `$ref`s deeply inlined. None if the operation
    declares no JSON 200 response."""
    responses = operation.get("responses") or {}
    ok = responses.get("200") or responses.get(200)
    if not isinstance(ok, dict):
        return None
    json_content = (ok.get("content") or {}).get("application/json") or {}
    raw_schema = json_content.get("schema")
    if not raw_schema:
        return None
    inlined = deeply_inline_refs(raw_schema, full_schema)
    schema = _relax_nullable_required(_make_fields_nullable(_fix_nullable(inlined)))
    # The ROOT of a structured-output schema MUST be exactly type "object" — a tool
    # returning structured content returns an object, never null. _make_fields_nullable
    # widens every NESTED field to tolerate upstream nulls (the #49/#50 fix), but it also
    # widened the root to ["object","null"], which the MCP spec / Anthropic SDK reject
    # (outputSchema.type is the literal "object"). Strict clients (Claude Code) then fail
    # the ENTIRE tools/list with "tools fetch failed" (Claude Desktop is lenient and
    # accepts the union, which is why it worked there). Coerce the root back to "object".
    if isinstance(schema, dict) and isinstance(schema.get("type"), list):
        schema["type"] = "object"
    return schema


# Longest parameter description kept (#132). The /filings/ `types` text is 297
# chars and is the one that matters most ("taxonomy codes, not regulator form
# names"), so the cap sits just above it; anything longer is cut, not dropped.
_MAX_PARAM_DESCRIPTION = 320

# Which parameters carry their schema description into the tool's input schema
# (#132). An ALLOWLIST, because every character here is sent on every session:
# emitting all of them measured +2,774 tokens on `tools/list` (4,995 -> 7,769,
# filings_list alone 927 -> 2,467), mostly text that restates the name ("Filter
# by internal Company ID."). These are the parameters behind measured failures in
# 30 days of prod traffic (2026-08-29 -> 09-28): form names passed as
# `type`/`types` (83 400s) where `source_filing_type` belongs, invented KPI
# codes in `line_items` (165), and period names like `Q3` passed as a type
# (web#4185 redirects those to `fiscal_period`). Widen it here.
# ⚠ AN ALLOWLIST, so a new upstream parameter arrives with its description
# SILENTLY DISCARDED — the same denylist/allowlist asymmetry as _PRUNED_EXCLUDE,
# pointing the other way: there, forgetting an entry EXPOSES a tool; here, it
# HIDES guidance. It is an allowlist on purpose (every description costs tokens
# on every tools/list for every client), so the cost of the design is that each
# refresh must ask which new params need their text.
# `cursor` and `include` added with the #154 refresh (#170): `cursor` is
# unusable without its text — the first page needs an EMPTY `cursor=`, which no
# model will guess — and `include` became comma-separated in the same refresh.
# `include_predecessors` added with the #199 refresh (this PR), which is the
# allowlist cost the warning above predicts coming due: the parameter arrives
# carrying "Not combined with `as_known_at`, `include=preliminary` or
# `include=standalone_quarters` (`400`)" as the LAST sentence of 962 chars, and
# that is the only place any of those three rules is written — `include`'s own
# 1,897-char description mentions predecessors ZERO times, so there is no
# reciprocal route to the fact. Without this entry a model sees a bare boolean
# and can spend a 40-credit call on a combination the API refuses. The sentence
# does not need hand-picking: `_OPERATIVE_RE` matches its `400` and `_param_cap`
# widens to fit the lead, so it lands in front of the 320-char cut.
# `min_trust_tier` added with the 2026-11-17 catch-up refresh: it arrives with a
# 626-char description whose 4th of 5 sentences is "Cannot be combined with
# `include=preliminary`, `include=ratios` or `include=standalone_quarters`" —
# three combinations the API refuses on a 40-credit call, written nowhere else.
# Found by SPECHT at 3/3 passes; the census below MISSED it, which is why
# `_OPERATIVE_RE` gained `combined with` in the same commit.
# Three added with the 2026-11-23 refresh (the one carrying the saved-search
# routes), each flagged by the census test on arrival:
#   `min_trust_grade` and `include_withheld_grades` carry the same "Cannot be
#   combined with `include=preliminary`, `include=ratios` or
#   `include=standalone_quarters`" as `min_trust_tier`, written nowhere else, on
#   the same 40-credit call; describing one of the three filters and not the
#   other two would leave a model to learn the rule from a 400.
#   `fiscal_periods` is where `fiscal_period`'s own description sends a model
#   for the half-year and nine-month reports (`fiscal_periods=H1,Q2`); without
#   its text it reaches the model as a bare string with no format.
# `going_concern_status` added with the web#12016 refresh: it accepts a comma-
# separated list of four specific status codes (`none`, `material_uncertainty`,
# `substantial_doubt`, `non_going_concern_basis`) and returns `400` on unknown
# values; without its text a model sees a bare string and cannot discover the
# legal codes.
_DESCRIBED_PARAMS = frozenset(
    {"type", "types", "source_filing_type", "line_items", "fiscal_period",
     "cursor", "include", "primary_annual_report", "include_predecessors",
     "min_trust_tier", "min_trust_grade", "include_withheld_grades",
     "fiscal_periods", "going_concern_status"}
)

# Params whose schema `enum` lists the legal MEMBERS of a comma-separated list
# rather than the legal whole values. Emitting Literal[...] for these rejects
# the documented usage inside MCP validation, before the request can reach the
# API that would accept it — and a client cannot work around a type that will
# not serialise. `include` on companies_financials_retrieve held exactly ONE
# enum value until the #154 refresh, which is why a Literal was right until it
# suddenly was not.
_CSV_ENUM_PARAMS = frozenset({"include"})

# ⛔ `_MAX_PARAM_DESCRIPTION` TRUNCATES FROM THE END AND HAS NO IDEA WHAT IT IS
# CUTTING. Twice now the operative fact was the LAST thing in an upstream
# description, so capping it dropped exactly the part that prevents a failing or
# incomplete call (#170 round 2):
#   include               — 1388 chars; the cap lands mid-`preliminary`, so three
#                           of the five members were undiscoverable. Round 1 had
#                           just removed the enum, which was the only other way to
#                           learn them.
#   primary_annual_report — 562 chars ending in "otherwise returns 400"; the cap
#                           eats the condition that stops the 400.
# ⇒ So anything load-bearing is moved to the FRONT, where the cap cannot reach it.
# A lead for a _CSV_ENUM_PARAMS member list is DERIVED from the schema enum and
# cannot drift. A lead written as prose can, which is why
# test_the_hand_written_lead_still_matches_upstream pins its claim against the
# snapshot's own text rather than trusting it to stay true.
# ⛔ ROUND 2 FRONT-LOADED THESE BY HAND AND ROUND 3 FOUND THE NEXT TWO. Measured
# before fixing: **5 operative sentences across 3 parameters, 0 inside the cap** —
# `include`'s "Not served with `as_known_at`" (twice), `cursor`'s "Adding `page`,
# or changing `ordering` mid-walk, returns 400 `invalid_cursor`" and its 503
# timeout note, plus `primary_annual_report`'s 400 condition. Hand-picking caught
# 1 of 5.
# ⇒ A FIXED CAP PLUS A HUMAN CHOOSING WHAT MATTERS IS A RACE THE HUMAN LOSES,
# because upstream keeps writing and the cap keeps cutting from the end. So the
# operative sentences are DERIVED by a rule instead of listed: no judgement, no
# hand-written text to drift from the schema, and a newly-written failure rule is
# picked up for free the next time the snapshot refreshes.
# The rule is deliberately narrow — a hard HTTP failure or a stated
# incompatibility — because a loose one ("must", "should") would front-load half
# the prose and push the value lists back out, which is the control test.
# ⛔ `Requires` ADDED WITH THE #199 REFRESH, AND ONLY BECAUSE THE CONTROL TEST
# PASSED: a PRECONDITION is as operative as a 4xx, but upstream states it with a
# status code only SOMETIMES. `primary_annual_report` writes "Requires at least
# one of: … ; otherwise returns 400" and matched on the `400`;
# `filings_list.include_predecessors` writes "Requires `company`; `lei` and
# `company_isin` do not follow predecessors." with NO code, so the rule missed
# it — and at 500 chars against a 320-char cap the sentence was being cut, which
# is strictly worse than not describing the parameter at all: the model is told
# how to use predecessors and not told the filter they require.
# ⇒ RUN THE CONTROL BEFORE WIDENING THIS, as the line above demands. Measured
# over all nine `_DESCRIBED_PARAMS` against this snapshot: adding `\bRequires\b`
# newly matches **exactly ONE** sentence, the 72-char one above.
# ⚠ AND THE CONTROL CORRECTED ME ON THE LINE ABOVE IT: I wrote that "must"/
# "should" still floods and then measured it — it newly matches **0 of the 61
# sentences** in these nine descriptions. So the flooding is NOT a current
# property of upstream prose, and "deliberately narrow" is a DESIGN choice, not
# today's measurement. The reason to keep it narrow is therefore the other one:
# a term matching nothing today front-loads whatever upstream writes next with
# no control behind it, and the cap pushes the value lists out when it does.
# *The 320-char cap plus a human choosing what matters is a race the human
# loses — so is a human asserting what a regex would match.*
# ⛔⛔ `combined with` ADDED 2026-11-17 BECAUSE THIS RULE RETURNED A FALSE
# NEGATIVE ON ITS SECOND REFRESH, AND A CENSUS THAT MISSES A PHRASING
# REPORTS "no new arrivals" — the same observable as a genuinely clean
# refresh. The 59->62 refresh added `min_trust_tier`, whose description ends
# "Cannot be combined with `include=preliminary`, `include=ratios` or
# `include=standalone_quarters`" — a stated incompatibility with NO status
# code, in the 4th of 5 sentences of 626 chars, so the 320-char cap ate it.
# ⇒ UPSTREAM WRITES THE SAME INCOMPATIBILITY AT LEAST THREE WAYS: "Not
# served with X" (a literal here), "Not combined with X (`400`)" (matched
# only by its trailing code), and "Cannot be combined with X" (matched by
# nothing). Keying on the PREDICATE rather than on each negation word is
# what stops the fourth phrasing from being another silent miss.
# ⚠ THE CONTROL CANNOT CHOOSE THIS PATTERN, AND SAYING SO IS THE POINT:
# five candidate widenings (`combined with`, `cannot be combined`,
# `(not|cannot be) combined`, `cannot be`, and a verb list) each newly match
# EXACTLY ONE sentence of the snapshot's 405 — the real one. They are
# indistinguishable on today's data, so the choice is a DESIGN judgement and
# not a measurement. `combined with` is the broadest of the five, so it is
# the one a new negation word cannot slip past.
# ⚠ KNOWN IMPRECISION, stated rather than discovered later: it would also
# match a POSITIVE "Combined with `as_of`, ..." sentence. That costs tokens
# in a lead, not correctness — and today nothing matches it ("Combines with
# `as_of`" is a different inflection).
# Hand-written leads, for the one failure the schema text cannot prevent: a
# regulator FORM NAME sent as a filing-type CODE. Prod MCP, 2026-11-13 -> 11-26,
# customers: 142 `filings_list` 400s across 50+ users, still arriving on
# v1.4.211-213 — 10-Q 98, 8-K 27, 6-K 8, 20-F 7. The server instructions already
# carry the mapping (item 6), but instructions are read once per session and
# not at all by some clients; the parameter text is what a model reads when it
# builds the call. Upstream's own example, `10-K`, is the one code that IS also a
# form name, which is the likeliest reason the guess generalises.
# ⚠ PROSE, SO IT CAN DRIFT: the codes are not in the schema snapshot, so the
# anti-rot test pins this against the instructions' own mapping instead, and the
# codes were checked against prod's `filings_filingtype` (30 codes) on 11-26.
# It also carries upstream's "use `source_filing_type`" cross-reference, because
# the cap now falls on upstream's own copy of that sentence.
_FORM_NAME_LEAD = (
    "Form names are not codes (400): 10-Q -> `IR`, 20-F -> `10-K`. For an "
    "exact form, or 8-K / 6-K (no code), omit this and use "
    "`source_filing_type`."
)
_PARAM_LEADS = {"type": _FORM_NAME_LEAD, "types": _FORM_NAME_LEAD}

_OPERATIVE_RE = re.compile(r"(?:\b4\d\d\b|\b503\b|Not served with|\bRequires\b|\bcombined with\b)")
# Chars of the schema's OWN prose kept after the derived rules. The opening
# sentences are where the "what do I actually send" instruction lives, and for
# `cursor` that instruction is load-bearing: send an EMPTY cursor for the first
# page, then follow `next`. A client that misses it gets ordinary offset
# pagination and cannot tell an incomplete walk from a complete one.
#
# ⛔ THIS WAS DELETED IN ROUND 4 AND THE REASONING WAS WRONG. Three mutations
# against it survived, and I concluded the widening was UNNEEDED. What those
# mutations actually established is that it was UNTESTED — my tests then
# asserted the failure rules survived and said nothing about the instruction.
# Round 5 found the case they could not see: rules (218) + the first-page
# instruction (108) = 326 against a 320 cap, over by six characters.
# ⇒ "No test depends on this" and "nothing needs this" are different claims,
# and treating the first as the second is the empty-result-is-not-absence
# error wearing a mutation-testing hat.
_PROSE_HEAD_CHARS = 180
# How much of the cap the derived rules may take before the value list is at
# risk. Rules first within this share, then the schema's own prose.



def _operative_sentences(description: str, members=None) -> list:
    """Sentences stating a hard failure or an incompatibility, in document order.

    These are the facts a caller cannot discover by trying: a 4xx/503 rule, or a
    combination the API refuses to serve. Everything else in a description is
    explanatory and survives being cut.
    """
    sentences = re.split(r"(?<=\.)\s+", " ".join(description.split()))
    seen, out, subject, grouped = set(), [], None, {}
    for sentence in sentences:
        text = sentence.strip()
        if not text:
            continue
        # Track the last backticked identifier seen. An operative sentence is
        # often a FRAGMENT whose subject is the value named in the sentence
        # before it ("`split_adjusted` adds … . Not served with `as_known_at`.").
        # Lifting the fragment alone strips that subject — and because upstream
        # repeats the identical fragment under two different values, dedup then
        # collapses them into ONE rule with no antecedent, which reads as
        # applying to every value. Worse than the gap it closed: it would steer
        # a caller off `as_known_at` entirely on a 40-credit call.
        if _OPERATIVE_RE.search(text):
            # A fragment is one that does not OPEN with a backticked identifier.
            # Testing "contains a backticked token" is the wrong question and was
            # the first version of this: "Not served with `as_known_at`." carries
            # one, but as the OBJECT — the subject is in the sentence before it.
            # ⛔ BIND A SUBJECT ONLY WHEN THE SCHEMA DECLARES IT ONE. Round 3
            # bound a fragment to the last identifier that opened a sentence,
            # which is right for a description written one paragraph per enum
            # member (`include`) and WRONG for a single-subject description that
            # merely mentions other names: `cursor` emitted
            # "`ordering`: … returns 400", attributing its own failure rule to a
            # different parameter. MIS-grounded is worse than un-grounded — round
            # 3 fixed a vague rule by making a false one. So the test is a lookup
            # against this parameter's own enum, not a guess about prose.
            has_subject = re.match(r"`[a-z_]+`", text) is not None
            bindable = subject is not None and members is not None and (
                subject.strip("`") in members
            )
            if has_subject or not bindable:
                if text not in seen:
                    seen.add(text)
                    out.append(text)
            else:
                # Upstream states the SAME rule once per value it binds to, so
                # group by predicate and list the subjects: two 48-char rules
                # become one 56-char rule naming both, and the second no longer
                # loses a race with the budget against the value list.
                grouped.setdefault(text, []).append(subject)
        leading = re.match(r"`([a-z_]+)`", text)
        if leading:
            subject = f"`{leading.group(1)}`"
    for predicate, subjects in grouped.items():
        out.append(f"{', '.join(subjects)}: {predicate}")
    return out


def _param_lead(name: str, csv_enum=None, description: str = "") -> str:
    """The part of a parameter's guidance that must survive the length cap.

    Two sources, both DERIVED from the schema so neither can drift from it:
    the member list of a comma-separated vocabulary, and any sentence stating a
    hard failure or an incompatibility. Returns "" when there is nothing to
    protect.
    """
    parts = []
    if name in _PARAM_LEADS:
        parts.append(_PARAM_LEADS[name])
    if csv_enum:
        parts.append(f"One or more of: {', '.join(csv_enum)}, comma-separated.")
    # No budget race: every operative sentence is kept, and the CAP is widened to
    # fit them (see _param_cap). Round 3 budgeted them against a fixed share and
    # silently dropped `cursor`'s 151-char 503 rule — including the RECOVERY, the
    # only actionable half — while the comment above claimed it was protected.
    # Ever-cleverer extraction kept acquiring new failure modes; paying a few
    # tokens for the rules that stop a failing call is the cheaper trade.
    parts.extend(_operative_sentences(description, members=csv_enum))
    return (" ".join(parts) + " ") if parts else ""



def describe_param(py_type: str, description, name: str = "", csv_enum=None) -> str:
    """Wrap a param type in Annotated[..., Field(description=...)] (#132).

    The generator used to emit bare `type: str | None`, so the parameter carried
    no guidance even where the schema had some. Emitted via repr() so any quote
    or backslash in the schema text stays a valid Python literal.
    """
    if name not in _DESCRIBED_PARAMS or not isinstance(description, str):
        return py_type
    text = " ".join(description.split())
    if not text:
        return py_type
    # The lead goes IN FRONT of the schema text and is counted inside the cap, so
    # the budget is unchanged and the truncation can only eat upstream prose.
    lead = _param_lead(name, csv_enum, text)
    # A parameter carrying derived rules keeps room for them AND for the head of
    # the schema's own prose; everything else lands on the flat cap for free,
    # since an empty lead makes the max the base cap. No `if lead` guard: it was
    # here and a mutation removing it survived — then arithmetic showed it could
    # never change an outcome, so it was dead code rather than an untested
    # branch. A surviving mutation on an INERT guard is not a test gap, and
    # telling those two apart is what round 4 got backwards in the other
    # direction.
    cap = max(_MAX_PARAM_DESCRIPTION, len(lead) + _PROSE_HEAD_CHARS)
    text = lead + text
    if len(text) > cap:
        text = text[: cap - 1].rstrip() + "…"
    return f"Annotated[{py_type}, Field(description={text!r})]"


def get_python_type(
    schema_type,
    schema_format=None,
    is_required=True,
    default=None,
    enum=None,
    items_type=None,
):
    if enum and schema_type == "string":
        quoted = ", ".join(f'"{v}"' for v in enum)
        py_type = f"Literal[{quoted}]"
    elif schema_type == "integer":
        py_type = "int"
    elif schema_type == "number":
        py_type = "float"
    elif schema_type == "string":
        py_type = "str"
    elif schema_type == "boolean":
        py_type = "bool"
    elif schema_type == "array":
        if items_type == "integer":
            py_type = "list[int]"
        elif items_type == "string":
            py_type = "list[str]"
        else:
            py_type = "list"
    elif schema_type == "object":
        py_type = "dict"
    else:
        py_type = "Any"

    default_val = ""
    if not is_required:
        py_type = f"{py_type} | None"
        default_val = " = None"

    if default is not None:
        if schema_type == "string":
            default_val = f' = "{default}"'
        else:
            default_val = f" = {default}"

    if is_required and default is None:
        default_val = ""

    return py_type, default_val


# Upstream descriptions are capped to keep tools/list small. The cut used to be
# a bare slice, which ended the financials tool on "A l..." mid-word.
MAX_UPSTREAM_DESCRIPTION = 1500
_SENTENCE_END = re.compile(r"[.!?](?=\s)")


def _cap_at_sentence(d: str, cap: int) -> str:
    """Cut `d` to at most `cap` chars at the last sentence end, never mid-word."""
    if len(d) <= cap:
        return d
    head = d[: cap + 1]
    ends = [m.end() for m in _SENTENCE_END.finditer(head)]
    if ends:
        return head[: ends[-1]].rstrip()
    return head[:cap].rsplit(None, 1)[0].rstrip() + "..."


def sanitize_description(d: str) -> str:
    """Make an OpenAPI description safe to embed in a Python docstring."""
    if not d:
        return "No description available."
    d = d.strip().replace('"""', "'''")
    # Strip "Access Level Required" boilerplate — access tiers are an API
    # concept that doesn't apply to the MCP connector (free for all accounts).
    d = re.sub(
        r"\*\*Access Level Required:\*\*[^\n]*",
        "",
        d,
    )
    # Strip leftover horizontal-rule separators.
    d = re.sub(r"^\s*---\s*$", "", d, flags=re.MULTILINE)
    d = d.strip()
    if not d:
        return "No description available."
    d = _cap_at_sentence(d, MAX_UPSTREAM_DESCRIPTION)
    # Collapse runs of whitespace but preserve single newlines for readability
    d = re.sub(r"[ \t]+", " ", d)
    return d


def load_tool_overrides() -> dict[str, Any]:
    """Load per-tool description overrides from tool_overrides.yaml."""
    if not OVERRIDES_FILE.exists():
        return {}
    with open(OVERRIDES_FILE, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _docstring_safe(s: str) -> str:
    """Escape text so it's safe inside a triple-quoted Python docstring."""
    return s.replace('"""', "'''").replace("\\", "\\\\")


def apply_overrides(func_name: str, description: str, overrides: dict[str, Any]) -> str:
    """Merge 'when to use', 'when not to use', and examples into a description."""
    entry = overrides.get(func_name)
    if not entry:
        return description
    parts = [description.rstrip()]
    if entry.get("when_to_use"):
        parts.append(f"\n\n**When to use this tool:** {_docstring_safe(entry['when_to_use'].strip())}")
    if entry.get("when_not_to_use"):
        parts.append(f"\n\n**When NOT to use this tool:** {_docstring_safe(entry['when_not_to_use'].strip())}")
    if entry.get("examples"):
        parts.append("\n\n**Examples:**")
        for ex in entry["examples"]:
            params = _docstring_safe(ex["parameters"])
            line = f"\n- {_docstring_safe(ex['user_says'])} -> {params}"
            if ex.get("notes"):
                line += f" ({_docstring_safe(ex['notes'])})"
            parts.append(line)
    return "".join(parts)


def render_tags(operation: dict) -> str:
    """Render OpenAPI tags as a Python set literal for FastMCP."""
    tags = operation.get("tags", []) or []
    if not tags:
        return "set()"
    quoted = ", ".join(f'"{t}"' for t in tags)
    return "{" + quoted + "}"


def extract_path_params(operation: dict) -> list:
    params = []
    for param in operation.get("parameters", []):
        if param.get("in") != "path":
            continue
        name = param["name"]
        param_schema = param.get("schema", {})
        py_type, default_val = get_python_type(
            param_schema.get("type"),
            param_schema.get("format"),
            param.get("required", True),
            param_schema.get("default"),
            enum=param_schema.get("enum"),
            items_type=(param_schema.get("items") or {}).get("type"),
        )
        params.append({
            "name": snake_case(name),
            "original_name": name,
            "py_type": describe_param(
                py_type,
                param.get("description") or param_schema.get("description"),
                name,
            ),
            "default_val": default_val,
            "is_path": True,
            "is_query": False,
            "is_body": False,
        })
    return params


def extract_body_params(operation: dict, full_schema: dict) -> list:
    params = []
    request_body = operation.get("requestBody", {})
    json_schema = request_body.get("content", {}).get("application/json", {}).get("schema", {})

    if "$ref" in json_schema:
        json_schema = resolve_ref(full_schema, json_schema["$ref"])

    properties = json_schema.get("properties", {})
    required_fields = set(json_schema.get("required", []))

    for prop_name, prop_schema in properties.items():
        if "$ref" in prop_schema:
            prop_schema = resolve_ref(full_schema, prop_schema["$ref"])

        if prop_schema.get("readOnly"):
            continue

        py_type, default_val = get_python_type(
            prop_schema.get("type"),
            prop_schema.get("format"),
            prop_name in required_fields,
            prop_schema.get("default"),
            enum=prop_schema.get("enum"),
            items_type=(prop_schema.get("items") or {}).get("type"),
        )
        params.append({
            "name": snake_case(prop_name),
            "original_name": prop_name,
            "py_type": describe_param(py_type, prop_schema.get("description"), prop_name),
            "default_val": default_val,
            "is_path": False,
            "is_query": False,
            "is_body": True,
        })
    return params


def extract_query_params(operation: dict) -> list:
    params = []
    for param in operation.get("parameters", []):
        if param.get("in") != "query":
            continue
        name = param["name"]
        param_schema = param.get("schema", {})
        schema_enum = param_schema.get("enum")
        # A member vocabulary is not a value vocabulary: pass enum=None so the
        # type stays `str`, and validate each member at call time instead.
        # A single choice such as segments' "vintages" is a scalar. Only
        # multi-member vocabularies such as financials can form combinations.
        csv_enum = list(schema_enum) if name in _CSV_ENUM_PARAMS and len(schema_enum or ()) > 1 else None
        py_type, default_val = get_python_type(
            param_schema.get("type"),
            param_schema.get("format"),
            param.get("required", False),
            param_schema.get("default"),
            enum=None if csv_enum else schema_enum,
            items_type=(param_schema.get("items") or {}).get("type"),
        )
        params.append({
            "name": snake_case(name),
            "original_name": name,
            "py_type": describe_param(
                py_type,
                param.get("description") or param_schema.get("description"),
                name,
                csv_enum=csv_enum,
            ),
            "default_val": default_val,
            "is_path": False,
            "is_query": True,
            "is_body": False,
            "csv_enum": csv_enum,
        })
    return params


def compute_post_annotations(func_name: str, path: str) -> str:
    """Compute extra ToolAnnotations kwargs for a POST tool.

    Per Anthropic's connector review guidance, treat all POSTs that mutate
    server state as destructiveHint=True — including creates, since the
    reviewer cares about "can this change my data" not the spec-strict
    "is this delete-shaped". webhooks_test_create is the one exception:
    it's a probe (open world) but doesn't mutate FinancialFilings state.
    """
    parts: list[str] = []

    # companies_resolve_create is a POST purely because up to 500 identifier
    # rows don't fit in a query string. It creates nothing and mutates no FR
    # state — it's a batch lookup, so it is the one POST that is genuinely
    # readOnlyHint=True. Gallery reviewers (e.g. Microsoft 365 Copilot
    # federated connectors) only enable tools annotated read-only, and
    # destructiveHint=True would make conforming clients confirmation-gate
    # every call, which defeats the point of having it on the curated
    # default surface.
    # filings_markdown_search_create (POST /filings/markdown/search/) is the
    # same shape: a POST only because 50 filing ids and three queries do not
    # fit a query string. It searches and changes nothing.
    if func_name in ("companies_resolve_create", "filings_markdown_search_create"):
        parts = [
            "readOnlyHint=True",
            "destructiveHint=False",
            "idempotentHint=True",
            "openWorldHint=False",
        ]
        return ",\n        ".join(parts)

    if "test_create" in func_name or "test" in func_name.split("_"):
        parts = [
            "readOnlyHint=False",
            "destructiveHint=False",
            "openWorldHint=True",
            "idempotentHint=False",
        ]
        return ",\n        ".join(parts)

    if "replay" in func_name:
        parts = [
            "readOnlyHint=False",
            "destructiveHint=False",
            "openWorldHint=True",
            "idempotentHint=False",
        ]
        return ",\n        ".join(parts)

    parts = [
        "readOnlyHint=False",
        "destructiveHint=True",
        "idempotentHint=False",
        "openWorldHint=False",
    ]
    return ",\n        ".join(parts)


def post_body_has_url_field(operation: dict, full_schema: dict) -> bool:
    """Detect tools that accept a `url` body field.

    Used to wire webhook URL validation into the generated POST wrapper at
    build time without coupling the runtime template to schema knowledge.
    """
    request_body = operation.get("requestBody", {})
    json_schema = (
        request_body.get("content", {}).get("application/json", {}).get("schema", {})
    )
    if "$ref" in json_schema:
        json_schema = resolve_ref(full_schema, json_schema["$ref"])
    return "url" in (json_schema.get("properties") or {})


def render_readme_tool_table(generated_tools: list[dict]) -> str:
    """Build a markdown bullet list of every generated tool, grouped by tag.

    Inserted into README.md between markers so the README cannot drift from
    the live tool surface.
    """
    by_tag: dict[str, list[tuple[str, str]]] = {}
    for tool in generated_tools:
        for tag in tool.get("tags") or ["Other"]:
            by_tag.setdefault(tag, []).append((tool["func_name"], tool["title"]))

    lines: list[str] = []
    for tag in sorted(by_tag):
        lines.append(f"### {tag}")
        for name, title in sorted(by_tag[tag]):
            lines.append(f"* `{name}` — {title}")
        lines.append("")
    return "\n".join(lines).strip() + "\n"


def update_readme_tool_table(repo_root: Path, body: str) -> None:
    readme = repo_root / "README.md"
    if not readme.exists():
        return
    text = readme.read_text(encoding="utf-8")
    start = "<!-- BEGIN AUTO-GENERATED TOOL LIST -->"
    end = "<!-- END AUTO-GENERATED TOOL LIST -->"
    if start not in text or end not in text:
        # Markers not present yet — nothing to do; README will need to be
        # edited once to add them. Avoid mangling user-curated content.
        return
    pre, _, rest = text.partition(start)
    _, _, post = rest.partition(end)
    new = (
        pre
        + start
        + "\n<!-- DO NOT EDIT BY HAND. Re-run scripts/generate_mcp_tools.py. -->\n\n"
        + body
        + "\n"
        + end
        + post
    )
    if new != text:
        readme.write_text(new, encoding="utf-8")
        print(f"📝 Updated tool list in {readme}")


# The routes SAVED_SEARCH_TOOLS_BLOCK calls, as (path, method). All of them, not
# only the pull: a block whose save or delete 404s would be half a feature.
_SAVED_SEARCH_ROUTES = (
    ("/filings/search/saved/", "get"),
    ("/filings/search/saved/", "post"),
    ("/filings/search/saved/{id}/", "delete"),
    ("/filings/search/saved/{id}/new/", "post"),
)
# Appended to filings_search's description when the block is emitted, at the
# __SAVED_SEARCH_STEER__ placeholder (which is otherwise removed, leaving the
# description byte for byte what it was).
SAVED_SEARCH_STEER = (
    "\n    To check a search repeatedly for new filings, save it with filings_search_save"
    "\n    and pull with filings_search_new instead of re-running it with a moving"
    "\n    release_datetime_from: that misses filings released earlier but added to"
    "\n    FinancialFilings later."
)


def _saved_search_ready(paths: dict) -> bool:
    """Whether the schema carries every route the saved-search tools call.

    The pull must also take `repeat_last_pull`: on an API that did not know it,
    a "repeat" would run a real pull and record its hits, the opposite of the
    recovery it is for. A partial set is reported, not emitted.
    """
    present = [
        isinstance((paths.get(path) or {}).get(method), dict)
        for path, method in _SAVED_SEARCH_ROUTES
    ]
    if not any(present):
        return False
    pull = paths["/filings/search/saved/{id}/new/"]["post"] if present[-1] else {}
    repeat = any(
        p.get("name") == "repeat_last_pull" for p in pull.get("parameters") or []
    )
    if all(present) and repeat:
        return True
    print(
        "⚠️  The schema carries only part of the saved-search API "
        f"(routes {present}, repeat_last_pull {repeat}); the saved-search tools "
        "are NOT emitted.",
        file=sys.stderr,
    )
    return False


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main(schema: dict | None = None, output_file: Path | None = None) -> None:
    """Render the module. `schema` and `output_file` are for tests, which render
    a schema of their own to a file of their own (the default module is
    rendered only by tests/test_published_tool_counts.py)."""
    output = output_file or OUTPUT_FILE
    last_exc: Exception | None = None
    # PROD FREEZE: FR_PIN_SCHEMA=1 + a committed openapi.snapshot.json disables the
    # build-time live OpenAPI fetch, so the generated tool surface is DETERMINISTIC
    # and REVIEWED (no silent drift on the next rebuild). Bump the snapshot via an
    # explicit, reviewed PR. The prod Dockerfile should set FR_PIN_SCHEMA=1.
    _pinned = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "openapi.snapshot.json")
    if schema is None and os.environ.get("FR_PIN_SCHEMA", "0") == "1":
        if not os.path.exists(_pinned):
            print("FR_PIN_SCHEMA=1 but openapi.snapshot.json is missing — commit a "
                  "reviewed snapshot first.", file=sys.stderr)
            sys.exit(1)
        import json as _json
        with open(_pinned) as _pf:
            schema = _json.load(_pf)
        print("Using PINNED schema openapi.snapshot.json (no live fetch).",
              file=sys.stderr)
    for attempt in (range(1, 4) if schema is None else []):
        try:
            print(f"Fetching schema (attempt {attempt}/3)...", file=sys.stderr)
            response = httpx.get(
                SCHEMA_URL,
                timeout=120.0,
                follow_redirects=True,
                headers={"User-Agent": "FinancialReports-MCP-Generator/1.0"},
            )
            response.raise_for_status()
            # Validate into a LOCAL and only publish to `schema` once it passes.
            # Assigning `schema` before the check would leave a bad value bound after
            # the final retry, so the `if schema is None` guard below would not fire
            # and we would generate from it — the exact silent failure this check exists
            # to prevent.
            parsed = yaml.safe_load(response.content)
            # Fail loudly on a 200 that isn't a schema: a redirect to a login page or an
            # HTML error parses "successfully" and would otherwise generate a tool-less
            # module — a broken image that builds green.
            if not isinstance(parsed, dict) or not parsed.get("paths"):
                raise ValueError(
                    f"schema at {SCHEMA_URL} parsed but has no 'paths' "
                    f"(got {type(parsed).__name__}) — refusing to generate"
                )
            schema = parsed
            break
        except Exception as exc:
            last_exc = exc
            print(f"  attempt {attempt} failed: {exc}", file=sys.stderr)
            if attempt < 3:
                time.sleep(5 * attempt)
    if schema is None:
        print(
            f"Failed to download or parse schema after 3 attempts: {last_exc}",
            file=sys.stderr,
        )
        sys.exit(1)

    env = jinja2.Environment(trim_blocks=False, lstrip_blocks=False)
    get_template = env.from_string(GET_TOOL_TEMPLATE)
    structured_get_template = env.from_string(STRUCTURED_GET_TOOL_TEMPLATE)
    post_template = env.from_string(POST_TOOL_TEMPLATE)
    markdown_template = env.from_string(MARKDOWN_TOOL_TEMPLATE)
    pay_template = env.from_string(PAY_GET_TOOL_TEMPLATE)
    pay_code: list[str] = []
    structured_count = 0
    missing_response_schema: list[str] = []

    overrides = load_tool_overrides()

    generated_code = [
        FILE_HEADER_TEMPLATE.replace(
            "__CLIENT_HIDDEN_FIELDS_REPR__", repr(CLIENT_HIDDEN_FIELDS)
        )
    ]
    generated_tools: list[dict] = []

    paths = schema.get("paths", {})
    tool_count = 0
    skipped_no_id = 0
    skipped_methods: list[str] = []

    for path, path_item in paths.items():
        for method, operation in path_item.items():
            if not isinstance(operation, dict):
                continue
            if method.lower() in ("get", "post"):
                continue
            if method.lower() in ("delete", "patch", "put"):
                op_id = operation.get("operationId") or "<unnamed>"
                skipped_methods.append(f"{method.upper()} {path} ({op_id})")

        for method in ("get", "post"):
            if method not in path_item:
                continue

            operation = path_item[method]
            operation_id = operation.get("operationId")
            if not operation_id:
                skipped_no_id += 1
                continue

            func_name = snake_case(operation_id)
            if PRUNE_DEFAULT and func_name in _PRUNED_EXCLUDE:
                continue
            if func_name in _REPLACED_BY_SYNTHETIC:
                continue
            description = sanitize_description(
                operation.get("description") or operation.get("summary") or ""
            )
            description = apply_overrides(func_name, description, overrides)
            tags_value = operation.get("tags", []) or []
            tags = render_tags(operation)
            # Title: prefer the OpenAPI summary (human-written, e.g. "List Companies"),
            # fall back to a Title Case version of the function name. Escape quotes.
            title_raw = (operation.get("summary") or "").strip()
            if not title_raw:
                title_raw = func_name.replace("_", " ").title()
            title = title_raw.replace('"', '\\"')

            if method == "get" and func_name in X402_PAY_TOOLS:
                # The x402 twin (served at /mcp-pay only when MCP_X402_ENABLED=1):
                # same name, parameters and description, relayed keyless.
                # `on_watchlist` filters by the caller's watchlist, which a keyless
                # caller does not have: always empty, still paid for.
                pay_params = [
                    p for p in extract_path_params(operation) + extract_query_params(operation)
                    if p["original_name"] not in X402_PAY_DROPPED_PARAMS
                ]
                pay_params.sort(key=lambda p: p["default_val"] != "")
                # The text tool names its path parameter `filing_id`; the twin
                # keeps the schema's `id`.
                pay_description = X402_PAY_DESCRIPTIONS.get(func_name) or (
                    description.replace("filing_id=", "id=").replace("(filing_id)", "(id)")
                )
                for main_text, pay_text in X402_PAY_REWRITES:
                    pay_description = pay_description.replace(main_text, pay_text)
                pay_code.append(
                    pay_template.render(
                        func_name=func_name,
                        description=pay_description,
                        params=pay_params,
                        path=path,
                        tags=tags,
                        title=title,
                    )
                )

            if method == "get":
                # Special-case the markdown retrieve endpoint — needs pagination
                if func_name == "filings_markdown_retrieve":
                    generated_code.append(
                        markdown_template.render(
                            func_name=func_name,
                            description=description,
                            title=title,
                        )
                    )
                    tool_count += 1
                    generated_tools.append(
                        {"func_name": func_name, "title": title_raw, "tags": tags_value or ["Filings"]}
                    )
                    continue

                params = extract_path_params(operation) + extract_query_params(operation)
                # Required params first (no default), then optional
                params.sort(key=lambda p: p["default_val"] != "")

                # Promoted to structured output: emit `output_schema=` with
                # the OpenAPI 200-response schema deeply inlined, and use
                # the structured tool template (returns dict, raises on
                # auth failure so FastMCP surfaces it as a tool error
                # instead of trying to fit markdown into the JSON Schema).
                if func_name in STRUCTURED_OUTPUT_TOOLS:
                    response_schema = extract_response_schema(operation, schema)
                    if response_schema is None:
                        missing_response_schema.append(func_name)
                        # Fall through to the unstructured template.
                    else:
                        # Drop runtime-scrubbed fields from the advertised
                        # output_schema too (deep-copy first — the inlined
                        # schema may share sub-dicts across operations).
                        response_schema = _strip_hidden_from_schema(
                            copy.deepcopy(response_schema)
                        )
                        generated_code.append(
                            structured_get_template.render(
                                func_name=func_name,
                                description=description,
                                params=params,
                                path=path,
                                tags=tags,
                                title=title,
                                output_schema_repr=repr(response_schema),
                            )
                        )
                        tool_count += 1
                        structured_count += 1
                        generated_tools.append(
                            {
                                "func_name": func_name,
                                "title": title_raw,
                                "tags": tags_value,
                            }
                        )
                        continue

                generated_code.append(
                    get_template.render(
                        func_name=func_name,
                        description=description,
                        params=params,
                        path=path,
                        tags=tags,
                        title=title,
                    )
                )
                tool_count += 1
                generated_tools.append(
                    {"func_name": func_name, "title": title_raw, "tags": tags_value}
                )

            elif method == "post":
                path_params = extract_path_params(operation)
                body_params = extract_body_params(operation, schema)
                path_param_names = {p["name"] for p in path_params}
                deduped_body = [p for p in body_params if p["name"] not in path_param_names]
                all_params = path_params + sorted(
                    deduped_body, key=lambda p: p["default_val"] != ""
                )
                annotations_str = compute_post_annotations(func_name, path)
                has_webhook_url = post_body_has_url_field(operation, schema)

                generated_code.append(
                    post_template.render(
                        func_name=func_name,
                        description=description,
                        params=all_params,
                        path=path,
                        tags=tags,
                        annotations_str=annotations_str,
                        title=title,
                        has_webhook_url=has_webhook_url,
                    )
                )
                tool_count += 1
                generated_tools.append(
                    {"func_name": func_name, "title": title_raw, "tags": tags_value}
                )

    # Resources and Prompts go after all tools, before the uvicorn
    # entrypoint. Order matters: both blocks' decorators reference the
    # `mcp` instance defined inside FILE_HEADER_TEMPLATE.
    generated_code.append(RESOURCES_BLOCK)
    # Guide tools must follow RESOURCES_BLOCK (they call its _resource_* fns).
    # Emitted only on the pruned default surface, where they replace the dropped
    # ISIC/reference tools for tool-only clients that can't read MCP resources.
    if PRUNE_DEFAULT:
        generated_code.append(GUIDE_TOOLS_BLOCK)
    # Huge-filing search tool (synthetic) — emitted on every surface; pairs with
    # the in-result pointer filings_markdown_retrieve adds on big (>120k) filings.
    saved_search_tools = _saved_search_ready(paths)
    assert MARKDOWN_SEARCH_TOOL_BLOCK.count("__SAVED_SEARCH_STEER__") == 1
    generated_code.append(MARKDOWN_SEARCH_TOOL_BLOCK.replace(
        "__SAVED_SEARCH_STEER__", SAVED_SEARCH_STEER if saved_search_tools else ""
    ))
    # Section outline (synthetic, every surface): the outline endpoint's headings
    # with offsets for filings_markdown_retrieve.
    generated_code.append(MARKDOWN_OUTLINE_TOOL_BLOCK)
    # Saved searches (synthetic, every surface), only when the schema has them.
    # Uses the cross-search helpers of MARKDOWN_SEARCH_TOOL_BLOCK, so after it.
    if saved_search_tools:
        generated_code.append(SAVED_SEARCH_TOOLS_BLOCK)
    # As-reported facts tools (web#10586) — emitted on every surface, registered
    # only when MCP_UNSTD_FACTS_TOOLS=1 at runtime (the company series pair only
    # when MCP_FACT_SERIES_TOOLS=1, web#10909). Deliberately NOT added to
    # generated_tools, so the README tool table never lists them.
    generated_code.append(UNSTD_FACTS_TOOLS_BLOCK)
    generated_code.append(PROMPTS_BLOCK)
    missing_pay = sorted(set(X402_PAY_TOOLS) - {t["func_name"] for t in generated_tools})
    if missing_pay:
        print(f"X402_PAY_TOOLS not in the schema: {missing_pay}", file=sys.stderr)
        sys.exit(1)
    generated_code.append(X402_PAY_BLOCK)
    generated_code.extend(pay_code)
    generated_code.append(FILE_FOOTER)

    output.parent.mkdir(parents=True, exist_ok=True)
    with open(output, "w", encoding="utf-8") as f:
        f.write("\n".join(generated_code))

    print(f"✅ Generated {tool_count} tools at {output}")
    if structured_count:
        print(
            f"   ↳ {structured_count} of those advertise an `output_schema` "
            f"(structured-content tools): {sorted(STRUCTURED_OUTPUT_TOOLS)}"
        )
    if missing_response_schema:
        print(
            f"⚠️  STRUCTURED_OUTPUT_TOOLS includes {missing_response_schema} "
            "but the OpenAPI doc has no JSON 200 response schema — fell back "
            "to the unstructured template.",
            file=sys.stderr,
        )
    if skipped_no_id:
        print(f"⚠️  Skipped {skipped_no_id} operations with no operationId")
    if skipped_methods:
        print(
            f"⚠️  Skipped {len(skipped_methods)} non-GET/POST operations "
            "(this generator only emits GET and POST tools):",
            file=sys.stderr,
        )
        for entry in skipped_methods[:20]:
            print(f"     - {entry}", file=sys.stderr)
        if len(skipped_methods) > 20:
            print(f"     ... and {len(skipped_methods) - 20} more", file=sys.stderr)

    if output_file is None:  # a test's own render never touches README.md
        update_readme_tool_table(
            OUTPUT_FILE.parent.parent, render_readme_tool_table(generated_tools)
        )


if __name__ == "__main__":
    main()
