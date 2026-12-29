"""HTTP-level smoke tests for the FastAPI host routes added in this PR."""
from __future__ import annotations

import httpx
from starlette.testclient import TestClient


def test_health_returns_version(mcp_module) -> None:
    with TestClient(mcp_module.app) as client:
        resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["service"] == "financial-reports-mcp"
    assert body["version"] == "test"


def test_get_routes_also_accept_head(mcp_module) -> None:
    """Crawlers, link-preview fetchers, and uptime monitors HEAD-probe a
    route before issuing GET. A GET-only route returns 404 to HEAD, which
    makes favicon/preview discovery (and the connector's brand mark) fail.
    Every content route must answer HEAD as well as GET."""
    with TestClient(mcp_module.app) as client:
        for path in ("/", "/health", "/robots.txt", "/sitemap.xml"):
            resp = client.head(path)
            assert resp.status_code == 200, f"HEAD {path} returned {resp.status_code}"


def test_security_headers_applied(mcp_module) -> None:
    with TestClient(mcp_module.app) as client:
        resp = client.get("/health")
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["x-frame-options"] == "DENY"
    assert "permissions-policy" in resp.headers
    # JSON responses don't carry CSP — only HTML does.
    assert "content-security-policy" not in resp.headers


def test_landing_html_carries_csp(mcp_module) -> None:
    with TestClient(mcp_module.app) as client:
        resp = client.get("/")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert "default-src 'none'" in resp.headers["content-security-policy"]


def test_openai_apps_challenge_returns_token(mcp_module) -> None:
    """OpenAI MCP marketplace domain verification endpoint."""
    with TestClient(mcp_module.app) as client:
        resp = client.get("/.well-known/openai-apps-challenge")
    assert resp.status_code == 200
    assert resp.text == "2hSqI97iz131dkKbKiunVP7AvoG6CCcY6PcXfANLrRY"
    assert resp.headers["content-type"].startswith("text/plain")


def test_robots_txt_allows_crawl_and_points_at_sitemap(mcp_module) -> None:
    """Google needs to be able to crawl `/` so its favicon API picks up
    our brand mark. robots.txt must allow root, block JSON-RPC/OAuth
    paths (no human content there, just 401s), and advertise the
    sitemap so crawlers don't have to guess.
    """
    with TestClient(mcp_module.app) as client:
        resp = client.get("/robots.txt")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/plain")
    body = resp.text
    assert "User-agent: *" in body
    assert "Allow: /" in body
    assert "Disallow: /mcp" in body
    assert "Disallow: /authorize" in body
    assert "Disallow: /token" in body
    base = mcp_module.MCP_BASE_URL.rstrip("/")
    assert f"Sitemap: {base}/sitemap.xml" in body


def test_sitemap_xml_lists_landing_page(mcp_module) -> None:
    """Single-URL sitemap so Search Console has something to index."""
    with TestClient(mcp_module.app) as client:
        resp = client.get("/sitemap.xml")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/xml")
    body = resp.text
    base = mcp_module.MCP_BASE_URL.rstrip("/")
    assert "<urlset" in body
    assert f"<loc>{base}/</loc>" in body
    assert "<changefreq>weekly</changefreq>" in body


def test_landing_head_has_seo_and_og_tags(mcp_module) -> None:
    """REGRESSION: the favicon submitted to Anthropic resolves via
    Google's favicon API, which uses Google Search's index. For the
    MCP subdomain to be indexed, the landing page needs a real
    description, canonical URL, og:image, and absolute-URL favicon
    links — otherwise Google's signal strength is too weak to bother
    crawling and indexing the favicon.
    """
    with TestClient(mcp_module.app) as client:
        resp = client.get("/")
    assert resp.status_code == 200
    html = resp.text
    base = mcp_module.MCP_BASE_URL.rstrip("/")

    assert '<meta name="description"' in html
    assert '<meta name="robots" content="index, follow">' in html
    assert f'<link rel="canonical" href="{base}/">' in html

    assert f'<link rel="icon" type="image/x-icon" href="{base}/favicon.ico">' in html
    assert f'href="{base}/icon-32.png"' in html
    assert f'href="{base}/icon-192.png"' in html
    assert f'<link rel="apple-touch-icon" sizes="180x180" href="{base}/apple-touch-icon.png">' in html

    assert '<meta property="og:type" content="website">' in html
    assert f'<meta property="og:image" content="{base}/icon-512.png">' in html
    assert f'<meta property="og:url" content="{base}/">' in html
    assert '<meta name="twitter:card" content="summary">' in html

    assert "__MCP_BASE_URL__" not in html, (
        "Placeholder leaked into rendered HTML — substitution missed a token"
    )


def test_landing_signup_link_and_clients(mcp_module) -> None:
    """REGRESSION: the setup step linked account creation to the bare
    marketing homepage, and the missing-profile hint linked /signup, which
    404s on the live site. Both must point at the web app's register route.
    The page also named only Claude clients while the connector is listed in
    ChatGPT and the Microsoft 365 Copilot connectors gallery.
    """
    import re

    with TestClient(mcp_module.app) as client:
        resp = client.get("/")
    assert resp.status_code == 200
    html = resp.text

    assert f'href="{mcp_module.SIGNUP_URL}"' in html
    assert "/signup" not in html
    assert "ChatGPT" in html
    assert "Microsoft 365 Copilot" in html
    leaked = sorted(set(re.findall(r"__[A-Z][A-Z_]*__", html)))
    assert not leaked, f"Unsubstituted placeholders in rendered HTML: {leaked}"


def test_landing_omits_gsv_tag_when_env_unset(mcp_module) -> None:
    """Default test env has no GOOGLE_SITE_VERIFICATION — landing must NOT
    emit the tag (would force-leak an empty content="" attribute, which
    Search Console rejects as invalid)."""
    with TestClient(mcp_module.app) as client:
        resp = client.get("/")
    assert "google-site-verification" not in resp.text


def test_landing_emits_gsv_tag_when_env_set(monkeypatch, respx_router) -> None:
    """When GOOGLE_SITE_VERIFICATION is set, the landing page renders the
    tag with the configured token. Module is reloaded inside the test so
    the rendered template picks up the new env value. We depend on
    respx_router so the OIDC discovery call (triggered by module reload)
    stays mocked instead of hitting the real Cognito endpoint.
    """
    import importlib

    import src.financial_reports_mcp as m  # type: ignore

    monkeypatch.setenv("GOOGLE_SITE_VERIFICATION", "TestToken_AbCdEf123456")
    importlib.reload(m)
    with TestClient(m.app) as client:
        resp = client.get("/")
    assert resp.status_code == 200
    assert (
        '<meta name="google-site-verification" content="TestToken_AbCdEf123456">'
        in resp.text
    )
    # monkeypatch undoes the env override on test teardown; subsequent tests
    # using the mcp_module fixture get a fresh reload with the cleared env.


def test_well_known_oauth_protected_resource_root(mcp_module) -> None:
    """Bare path mirrors the path-scoped doc for clients that probe / instead of /mcp."""
    with TestClient(mcp_module.app) as client:
        resp = client.get("/.well-known/oauth-protected-resource")
    assert resp.status_code == 200
    body = resp.json()
    assert body["resource"].endswith("/mcp")
    assert "openid" in body["scopes_supported"]


def test_well_known_oauth_authorization_server_advertises_none(mcp_module) -> None:
    """AS metadata must include `none` in `token_endpoint_auth_methods_supported`.

    Microsoft Copilot Studio's `oauth2pkcewithprm` connector is a public-PKCE
    client (no client_secret) — it reads this metadata at connect time and only
    attempts `/token` if `none` appears in the advertised auth methods. Without
    it, Copilot completes `/authorize` but never posts `/token` (the bug seen
    in issue #704). Our @app.get override must win over FastMCP's default
    (which only advertises `client_secret_*`) — that's what this test guards.
    """
    with TestClient(mcp_module.app) as client:
        resp = client.get("/.well-known/oauth-authorization-server")
    assert resp.status_code == 200
    body = resp.json()
    base = mcp_module.MCP_BASE_URL.rstrip("/")
    assert body["issuer"] == base + "/"
    assert body["authorization_endpoint"] == f"{base}/authorize"
    assert body["token_endpoint"] == f"{base}/token"
    assert body["registration_endpoint"] == f"{base}/register"
    # The load-bearing assertion — the whole point of the override.
    assert "none" in body["token_endpoint_auth_methods_supported"], body
    # Preserve the confidential-client methods for Claude/ChatGPT (DCR-issued
    # clients that use client_secret_*).
    assert "client_secret_post" in body["token_endpoint_auth_methods_supported"]
    assert "client_secret_basic" in body["token_endpoint_auth_methods_supported"]
    # Copilot's connector prefers to see response_modes advertised explicitly.
    assert body["response_modes_supported"] == ["query"]
    assert body["code_challenge_methods_supported"] == ["S256"]
    assert set(body["grant_types_supported"]) == {"authorization_code", "refresh_token"}


def test_icon_png_proxies_cdn_and_caches(mcp_module, respx_router) -> None:
    """/icon.png pulls bytes from the CDN once, then serves from cache."""
    route = respx_router.get(mcp_module.ICON_URL).mock(
        return_value=httpx.Response(
            200,
            content=b"\x89PNG_FAKE_BYTES",
            headers={"content-type": "image/png"},
        )
    )

    with TestClient(mcp_module.app) as client:
        r1 = client.get("/icon.png")
        r2 = client.get("/icon.png")

    assert r1.status_code == 200
    assert r1.headers["content-type"].startswith("image/png")
    assert r1.headers.get("cache-control") == "public, max-age=86400"
    assert r1.content == b"\x89PNG_FAKE_BYTES"
    assert r2.content == r1.content
    assert route.call_count == 1, (
        "asset cache should serve the second request without an "
        "outbound CDN fetch"
    )


def test_apple_touch_icon_proxies_dedicated_cdn_asset(
    mcp_module, respx_router
) -> None:
    """Apple-touch-icon is served from the dedicated CDN asset (180×180 PNG),
    distinct from /icon.png (which serves the 32×32 favicon-derived PNG)."""
    respx_router.get(mcp_module.APPLE_TOUCH_URL).mock(
        return_value=httpx.Response(
            200, content=b"\x89APPLE_PNG", headers={"content-type": "image/png"}
        )
    )
    with TestClient(mcp_module.app) as client:
        resp = client.get("/apple-touch-icon.png")
    assert resp.status_code == 200
    assert resp.content == b"\x89APPLE_PNG"
    assert resp.headers["content-type"].startswith("image/png")


def test_icon_png_192_serves(mcp_module, respx_router) -> None:
    respx_router.get(mcp_module.ICON_URL_192).mock(
        return_value=httpx.Response(
            200, content=b"\x89PNG_192", headers={"content-type": "image/png"}
        )
    )
    with TestClient(mcp_module.app) as client:
        resp = client.get("/icon-192.png")
    assert resp.status_code == 200
    assert resp.content == b"\x89PNG_192"


def test_icon_png_512_serves(mcp_module, respx_router) -> None:
    respx_router.get(mcp_module.ICON_URL_512).mock(
        return_value=httpx.Response(
            200, content=b"\x89PNG_512", headers={"content-type": "image/png"}
        )
    )
    with TestClient(mcp_module.app) as client:
        resp = client.get("/icon-512.png")
    assert resp.status_code == 200
    assert resp.content == b"\x89PNG_512"


def test_favicon_serves_stale_on_cdn_failure(mcp_module, respx_router) -> None:
    """When the CDN errors, /favicon.ico must still serve cached bytes.

    FastMCP's StreamableHTTPSessionManager forbids re-running the lifespan
    on the same instance, so we keep a single TestClient open and swap the
    respx route between calls instead of recycling the client.
    """
    fav_route = respx_router.get(mcp_module.FAVICON_URL).mock(
        return_value=httpx.Response(
            200,
            content=b"FAVICONOK",
            headers={"content-type": "image/x-icon"},
        )
    )

    with TestClient(mcp_module.app) as client:
        ok = client.get("/favicon.ico")
        assert ok.status_code == 200
        assert ok.content == b"FAVICONOK"

        # Make the CDN unavailable; cached bytes must still serve.
        fav_route.mock(side_effect=httpx.ConnectError("cdn down"))
        stale = client.get("/favicon.ico")
        assert stale.status_code == 200
        assert stale.content == b"FAVICONOK"


def test_cors_allow_headers_tightened(mcp_module) -> None:
    """A pre-flight requesting an exotic header must NOT be reflected back."""
    with TestClient(mcp_module.app) as client:
        resp = client.options(
            "/health",
            headers={
                "origin": "https://anywhere.example",
                "access-control-request-method": "GET",
                "access-control-request-headers": "x-evil-header",
            },
        )
    allowed = resp.headers.get("access-control-allow-headers", "")
    assert "x-evil-header" not in allowed.lower()


# ---------------------------------------------------------------------------
# MCP 2025-11-25 spec MUSTs added in this PR
# ---------------------------------------------------------------------------


def test_mcp_rejects_foreign_origin_with_403(mcp_module) -> None:
    """Spec: 'Servers MUST validate the Origin header on all incoming
    connections to prevent DNS rebinding attacks. If the Origin header is
    present and invalid, servers MUST respond with HTTP 403 Forbidden.'"""
    with TestClient(mcp_module.app) as client:
        resp = client.post(
            "/mcp",
            headers={
                "Origin": "https://evil.example",
                "Content-Type": "application/json",
                "Accept": "application/json,text/event-stream",
            },
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        )
    assert resp.status_code == 403
    assert resp.json()["error"] == "forbidden_origin"


def test_mcp_accepts_claude_origin(mcp_module) -> None:
    """Trusted MCP-host origins must be allowed through to the auth check."""
    with TestClient(mcp_module.app) as client:
        resp = client.post(
            "/mcp",
            headers={
                "Origin": "https://claude.ai",
                "Content-Type": "application/json",
                "Accept": "application/json,text/event-stream",
            },
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        )
    # We expect 401 (no bearer) — the point is we got *past* the Origin
    # gate and into the auth check.
    assert resp.status_code == 401, "Origin allowlist must let claude.ai through"


def test_mcp_origin_check_skips_static_routes(mcp_module) -> None:
    """The Origin check is scoped to /mcp; /health from a foreign origin
    must still 200 (it serves no protected data)."""
    with TestClient(mcp_module.app) as client:
        resp = client.get("/health", headers={"Origin": "https://evil.example"})
    assert resp.status_code == 200


def test_mcp_rejects_unsupported_protocol_version_with_400(mcp_module) -> None:
    """Spec: 'If the server receives a request with an invalid or unsupported
    MCP-Protocol-Version, it MUST respond with 400 Bad Request.'"""
    with TestClient(mcp_module.app) as client:
        resp = client.post(
            "/mcp",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json,text/event-stream",
                "MCP-Protocol-Version": "1999-01-01",
            },
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        )
    assert resp.status_code == 400
    body = resp.json()
    assert body["error"] == "unsupported_protocol_version"
    assert "supported_versions" in body
    assert mcp_module.DEFAULT_MCP_PROTOCOL_VERSION in body["supported_versions"]
    assert "2025-11-25" in body["supported_versions"]
    assert "2026-07-28" in body["supported_versions"]


def test_mcp_echoes_protocol_version_header(mcp_module) -> None:
    """Server should accept 2025-11-25 and 2026-07-28 (letting unauthenticated
    probes reach the OAuth 401 challenge rather than 400) and echo the header."""
    with TestClient(mcp_module.app) as client:
        for version in ("2025-11-25", "2026-07-28"):
            resp = client.post(
                "/mcp",
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json,text/event-stream",
                    "MCP-Protocol-Version": version,
                },
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
            )
            assert resp.status_code == 401, (
                f"MCP-Protocol-Version={version} must reach OAuth 401, got {resp.status_code}: {resp.text}"
            )
            assert resp.headers.get("mcp-protocol-version") == version
            assert 'scope="openid email profile"' in resp.headers.get("www-authenticate", "")


def test_mcp_authenticated_accepts_2026_07_28_through_streamable_http(
    monkeypatch, respx_router
) -> None:
    """End-to-end authenticated Streamable HTTP check for MCP-Protocol-Version 2026-07-28 (#246).

    Testing only unauthenticated /mcp stops at OAuth 401 before reaching
    mcp.server.streamable_http._validate_protocol_version(). This test exercises
    the full authenticated transport path to prove:
      1. tools/list with MCP-Protocol-Version: 2026-07-28 returns HTTP 200.
      2. initialize with 2026-07-28 still negotiates handshake version 2025-11-25
         (mcp.shared.version.SUPPORTED_PROTOCOL_VERSIONS is not mutated in place).
      3. server/discover probe with 2026-07-28 returns HTTP 200 (JSON-RPC error
         so mode='auto' clients fall back to initialize cleanly, never HTTP 400).
      4. 2025-11-25 continues to return HTTP 200 and bogus 1999-01-01 still 400s.
    """
    import importlib
    import sys

    import mcp.shared.version as mcp_shared_version

    import src.financial_reports_mcp as m  # type: ignore

    monkeypatch.setenv("MCP_BASE_URL", "http://localhost:8000")
    monkeypatch.setenv("DEV_MODE_API_KEY", "dev-test-key")
    monkeypatch.setenv("MCP_STARTUP_SELFCHECK", "off")
    try:
        importlib.reload(m)

        assert "2026-07-28" not in mcp_shared_version.SUPPORTED_PROTOCOL_VERSIONS

        base_headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        with TestClient(m.app) as client:
            # 1. Stateless tools/list with 2026-07-28 header + _meta succeeds with HTTP 200
            r_list = client.post(
                "/mcp",
                headers={**base_headers, "MCP-Protocol-Version": "2026-07-28"},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/list",
                    "params": {
                        "_meta": {
                            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                            "io.modelcontextprotocol/clientCapabilities": {},
                        }
                    },
                },
            )
            assert r_list.status_code == 200, r_list.text
            assert r_list.headers.get("mcp-protocol-version") == "2026-07-28"
            assert '"companies_list"' in r_list.text

            # 2. initialize with 2026-07-28 downgrades negotiated handshake version to 2025-11-25
            r_init = client.post(
                "/mcp",
                headers={**base_headers, "MCP-Protocol-Version": "2026-07-28"},
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2026-07-28",
                        "capabilities": {},
                        "clientInfo": {"name": "claude-code", "version": "2.1.358"},
                    },
                },
            )
            assert r_init.status_code == 200, r_init.text
            assert '"protocolVersion":"2025-11-25"' in r_init.text

            # 3. server/discover probe does not HTTP 400 (returns HTTP 200 JSON-RPC error for legacy fallback)
            r_discover = client.post(
                "/mcp",
                headers={**base_headers, "MCP-Protocol-Version": "2026-07-28"},
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "server/discover",
                    "params": {
                        "_meta": {
                            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                            "io.modelcontextprotocol/clientCapabilities": {},
                        }
                    },
                },
            )
            assert r_discover.status_code == 200, r_discover.text
            assert '"error"' in r_discover.text

            # 4. 2025-11-25 still returns HTTP 200
            r_2025 = client.post(
                "/mcp",
                headers={**base_headers, "MCP-Protocol-Version": "2025-11-25"},
                json={"jsonrpc": "2.0", "id": 4, "method": "tools/list", "params": {}},
            )
            assert r_2025.status_code == 200, r_2025.text
            assert r_2025.headers.get("mcp-protocol-version") == "2025-11-25"

            # 5. Bogus version still rejected with HTTP 400
            r_bad = client.post(
                "/mcp",
                headers={**base_headers, "MCP-Protocol-Version": "1999-01-01"},
                json={"jsonrpc": "2.0", "id": 5, "method": "tools/list", "params": {}},
            )
            assert r_bad.status_code == 400
            assert r_bad.json()["error"] == "unsupported_protocol_version"
    finally:
        sys.modules.pop("src.financial_reports_mcp", None)


def test_www_authenticate_includes_scope_param(mcp_module) -> None:
    """Spec SHOULD: 'MCP servers SHOULD include a `scope` parameter in the
    WWW-Authenticate header.' Advertised scopes MUST match what the AS
    accepts on /register — Claude reads this hint and uses it as the
    `scope` value on dynamic client registration.

    Originally set to "mcp:read"; that broke production because Cognito
    has no such scope and DCR rejected every Claude attempt with
    `invalid_client_metadata`. The user-visible symptom was "Couldn't
    reach the MCP server". The fix is to advertise the same scopes
    `scopes_supported` lists (openid email profile)."""
    with TestClient(mcp_module.app) as client:
        resp = client.post(
            "/mcp",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json,text/event-stream",
            },
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        )
    assert resp.status_code == 401
    www = resp.headers["www-authenticate"]
    assert 'scope="openid email profile"' in www
    # Existing fields must still be there — we augment, not replace.
    assert "resource_metadata=" in www
    assert 'error="invalid_token"' in www


def test_www_authenticate_scope_is_actually_registerable(mcp_module) -> None:
    """REGRESSION: prevent advertising a scope on /mcp 401 that /register
    will reject. Earlier we shipped `scope="mcp:read"` which Cognito
    didn't recognize; Claude faithfully echoed it on DCR and every
    registration 400'd. This test ties the WWW-Authenticate hint to the
    scopes_supported list in /.well-known/oauth-authorization-server."""
    with TestClient(mcp_module.app) as client:
        # Pull the WWW-Authenticate scope value from a 401.
        r = client.post(
            "/mcp",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json,text/event-stream",
            },
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        )
    www = r.headers["www-authenticate"]
    import re as _re

    m = _re.search(r'scope="([^"]+)"', www)
    assert m, f"no scope= in WWW-Authenticate: {www!r}"
    advertised = set(m.group(1).split())

    # All advertised scopes MUST be a subset of the AS's scopes_supported,
    # because Claude will replay them on /register and the MCP shared
    # register handler rejects anything not in the AS's allowlist.
    assert advertised.issubset({"openid", "email", "profile"}), (
        f"WWW-Authenticate advertises {advertised!r} which Cognito doesn't "
        f"register; DCR will reject it. Either expand Cognito's scopes or "
        f"narrow the WWW-Authenticate hint."
    )


def test_initialize_advertises_multi_size_icons(mcp_module) -> None:
    """Server icons must be a multi-size array so connector renderers can
    pick the right resolution. Spec: `icons: [{src, mimeType, sizes}]`."""
    icons = mcp_module.mcp._mcp_server.icons
    assert icons is not None and len(icons) >= 3
    sizes_advertised = {tuple(icon.sizes) for icon in icons}
    assert ("32x32",) in sizes_advertised
    assert ("192x192",) in sizes_advertised
    assert ("512x512",) in sizes_advertised


def test_advertised_icons_are_same_origin(mcp_module) -> None:
    """REGRESSION: previously we advertised CDN URLs in MCP `Icon` metadata.
    Historically FastMCP's auto-generated /consent OAuth page rendered that
    URL as the page logo, and our own CSP (img-src 'self' data:) blocked any
    cross-origin image — so the consent page lost its branding. We've since
    disabled that consent page for this first-party connector (see
    `test_authorize_skips_consent_screen`), but some host UIs still prefer
    same-origin connector icons, so the same-origin requirement stands on
    its own merits.

    The /icon-*.png server-relative routes proxy + cache the same CDN
    bytes, so there's no asset cost in pointing at our own origin.
    """
    icons = mcp_module.mcp._mcp_server.icons or []
    base = mcp_module.MCP_BASE_URL.rstrip("/")
    for icon in icons:
        src = str(icon.src)
        assert src.startswith(base), (
            f"icon {src!r} is cross-origin; advertise from {base}/icon-*.png "
            f"so any consumer can render it under our own CSP "
            f"(img-src 'self' data:)"
        )


def test_authorize_skips_consent_screen(mcp_module) -> None:
    """This is a first-party, fixed-scope connector: Claude/OpenAI already
    collect their own connect-consent, our downstream login is the real
    identity gate, and ALLOWED_CLIENT_REDIRECT_URI_PATTERNS is the
    confused-deputy control. FastMCP's own consent interstitial is a
    redundant second approval, so `require_authorization_consent=False` is
    set on both provider constructors in `scripts/generate_mcp_tools.py`.

    With consent disabled, GET /authorize must redirect straight to the
    upstream IdP's authorization endpoint — never to our local /consent
    page — for a client that has completed Dynamic Client Registration.
    """
    with TestClient(mcp_module.app) as client:
        register_resp = client.post(
            "/register",
            json={
                "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
                "token_endpoint_auth_method": "none",
            },
        )
        assert register_resp.status_code == 201, register_resp.text
        client_id = register_resp.json()["client_id"]

        resp = client.get(
            "/authorize",
            params={
                "client_id": client_id,
                "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
                "response_type": "code",
                "code_challenge": "test-code-challenge-value",
                "code_challenge_method": "S256",
            },
            follow_redirects=False,
        )
    assert resp.status_code == 302, resp.text
    location = resp.headers.get("location", "")
    assert location, "expected a Location header on the /authorize redirect"
    assert "/consent" not in location, (
        f"/authorize redirected to a consent interstitial ({location!r}); "
        f"require_authorization_consent=False should send it straight to "
        f"the upstream IdP"
    )


def test_serverinfo_exposes_website_url(mcp_module) -> None:
    """Reviewers see this in connector listings (`Implementation.websiteUrl`)."""
    assert mcp_module.mcp._mcp_server.website_url == mcp_module.WEBSITE_URL


def test_markdown_clamp_is_150k(mcp_module) -> None:
    """Claude.ai's documented tool-result ceiling is ~150k chars, and the
    generator clamps to it — looser caps risk silent truncation.

    This used to grep the generated source for `result_ceiling = 150000`. The
    ceiling became a module constant in SPECHT round 12, shared with the batch
    search, which had carried its own copy of the number and agreed with this
    one only by coincidence. Asserting the VALUE is strictly stronger than
    matching the text that used to carry it: a rename cannot fool it, and it
    now also fails if the two tools' ceilings diverge."""
    assert mcp_module._MAX_RESULT_CHARS == 150_000
    assert mcp_module._BATCH_MAX_RESULT_CHARS == mcp_module._MAX_RESULT_CHARS
    with open(mcp_module.__file__) as f:
        body = f.read()
    assert "min(int(limit), _MAX_RESULT_CHARS)" in body
    assert "min(int(limit), 200000)" not in body


# --- startup upstream self-check (issue #75) ---------------------------------
# The first lifespan assertions in this file. Every test above enters the
# lifespan via `with TestClient(...)`, but none asserted on what happens inside.


def test_startup_selfcheck_warns_but_boots_when_upstream_unreachable(
    mcp_module, respx_router, caplog
) -> None:
    """Default mode is advisory: log it and serve. A dead upstream must not stop
    the server answering /health or the OAuth routes."""
    import logging

    respx_router.get("https://api.test.invalid/health/").mock(
        side_effect=httpx.ConnectError("upstream down")
    )

    with caplog.at_level(logging.WARNING):
        with TestClient(mcp_module.app) as client:
            assert client.get("/health").status_code == 200

    assert any("self-check failed" in r.message for r in caplog.records)


def test_startup_selfcheck_treats_429_as_reachable(
    mcp_module, respx_router, caplog
) -> None:
    """A 429 proves reachability, which is all this probe asks.

    /health/ sits behind the anonymous burst throttle — 12 rapid unauthenticated
    GETs return 200, 200, 200 then nine 429s — so a cold multi-instance
    scale-out, or the two e2e containers sharing a runner egress IP, would see
    429s. Requiring 200 would make boot flaky for no benefit.
    """
    import logging

    respx_router.get("https://api.test.invalid/health/").mock(
        return_value=httpx.Response(429, json={"type": "burst_limit_exceeded"})
    )

    with caplog.at_level(logging.WARNING):
        with TestClient(mcp_module.app) as client:
            assert client.get("/health").status_code == 200

    assert not any("self-check failed" in r.message for r in caplog.records)


def test_startup_selfcheck_strict_fails_boot(monkeypatch, respx_router) -> None:
    """MCP_STARTUP_SELFCHECK=strict turns the probe into a boot gate.

    Reloaded inside the test because the mode is read at module import — the same
    pattern as test_landing_emits_gsv_tag_when_env_set above.
    """
    import importlib

    import pytest

    import src.financial_reports_mcp as m  # type: ignore

    monkeypatch.setenv("MCP_STARTUP_SELFCHECK", "strict")
    importlib.reload(m)
    respx_router.get("https://api.test.invalid/health/").mock(
        side_effect=httpx.ConnectError("upstream down")
    )

    with pytest.raises(httpx.ConnectError):
        with TestClient(m.app):
            pass


def test_startup_selfcheck_off_skips_the_probe(monkeypatch, respx_router) -> None:
    """`off` exists for the e2e compose stack, which boots two containers against
    the real upstream and would otherwise trip the shared-IP throttle."""
    import importlib

    import src.financial_reports_mcp as m  # type: ignore

    monkeypatch.setenv("MCP_STARTUP_SELFCHECK", "off")
    importlib.reload(m)
    route = respx_router.get("https://api.test.invalid/health/").mock(
        side_effect=httpx.ConnectError("upstream down")
    )

    with TestClient(m.app) as client:
        assert client.get("/health").status_code == 200
    assert route.call_count == 0
