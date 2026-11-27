"""Smoke tests: package imports, tools register, env parser sane.

These intentionally don't hit the network — they protect against the
'forgot to register a tool' / 'broke an import' class of regression.
"""

import asyncio

import pytest

EXPECTED_TOOLS = {
    "keyword_search",
    "product_details",
    "search_manufacturers",
    "search_categories",
    "get_category_by_id",
    "search_product_substitutions",
    "get_alternate_packaging",
    "get_product_associations",
    "get_recommended_products",
    "get_product_media",
    "get_product_pricing",
    "get_pricing_by_quantity",
    "get_digi_reel_pricing",
    "get_package_type_by_quantity",
}


def _tools(mcp):
    return {t.name: t for t in asyncio.run(mcp.list_tools())}


def test_package_imports():
    import digikey_mcp
    import digikey_mcp.server  # noqa: F401

    assert digikey_mcp.__version__


def test_all_tools_register():
    from digikey_mcp.server import mcp

    tools = _tools(mcp)
    assert set(tools) == EXPECTED_TOOLS


def test_keyword_search_schema_carries_constraints():
    from digikey_mcp.server import mcp

    tools = _tools(mcp)
    schema = tools["keyword_search"].parameters
    limit = schema["properties"]["limit"]
    assert limit["minimum"] == 1
    assert limit["maximum"] == 50
    assert limit["default"] == 5


def test_get_product_pricing_schema_carries_constraints():
    from digikey_mcp.server import mcp

    tools = _tools(mcp)
    props = tools["get_product_pricing"].parameters["properties"]
    assert props["limit"]["minimum"] == 1
    assert props["limit"]["maximum"] == 10
    assert props["offset"]["minimum"] == 0
    assert props["product_number"]["maxLength"] == 250


def test_pricing_by_quantity_requires_positive_quantity():
    from digikey_mcp.server import mcp

    tools = _tools(mcp)
    props = tools["get_pricing_by_quantity"].parameters["properties"]
    assert props["requested_quantity"]["minimum"] == 1


def test_digi_reel_pricing_requires_positive_quantity():
    from digikey_mcp.server import mcp

    tools = _tools(mcp)
    props = tools["get_digi_reel_pricing"].parameters["properties"]
    assert props["requested_quantity"]["minimum"] == 1


def test_recommended_products_limit_positive():
    from digikey_mcp.server import mcp

    tools = _tools(mcp)
    props = tools["get_recommended_products"].parameters["properties"]
    assert props["limit"]["minimum"] == 1


def test_get_category_by_id_positive():
    from digikey_mcp.server import mcp

    tools = _tools(mcp)
    props = tools["get_category_by_id"].parameters["properties"]
    assert props["category_id"]["minimum"] == 1


def test_product_number_bounded_across_tools():
    """Every tool that takes a product_number caps it at 250 chars."""
    from digikey_mcp.server import mcp

    tools = _tools(mcp)
    for name, tool in tools.items():
        props = tool.parameters.get("properties", {})
        if "product_number" in props:
            assert props["product_number"]["maxLength"] == 250, name


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("true", True),
        ("TRUE", True),
        ("1", True),
        ("yes", True),
        ("on", True),
        ("false", False),
        ("0", False),
        ("no", False),
        ("off", False),
        ("", False),
    ],
)
def test_env_bool_parses_common_forms(monkeypatch, value, expected):
    from digikey_mcp.server import _env_bool

    monkeypatch.setenv("X_TEST_FLAG", value)
    assert _env_bool("X_TEST_FLAG", default=not expected) is expected


def test_env_bool_default_when_unset(monkeypatch):
    from digikey_mcp.server import _env_bool

    monkeypatch.delenv("X_TEST_FLAG", raising=False)
    assert _env_bool("X_TEST_FLAG", default=True) is True
    assert _env_bool("X_TEST_FLAG", default=False) is False


def test_env_bool_rejects_garbage(monkeypatch):
    from digikey_mcp.server import _env_bool

    monkeypatch.setenv("X_TEST_FLAG", "maybe")
    with pytest.raises(ValueError, match="boolean-like"):
        _env_bool("X_TEST_FLAG", default=False)


def test_qp_quotes_path_special_chars():
    from digikey_mcp.server import _qp

    # Slash is the path separator — manufacturer PNs containing it must be encoded.
    assert _qp("AB/CD") == "AB%2FCD"
    # Query and fragment markers must not escape the segment.
    assert _qp("foo?bar=baz") == "foo%3Fbar%3Dbaz"
    assert _qp("foo#frag") == "foo%23frag"
    # Path-traversal attempts get encoded too.
    assert _qp("../admin") == "..%2Fadmin"
    # Numbers stringify and pass through cleanly.
    assert _qp(123) == "123"


def test_retry_adapter_configured():
    from digikey_mcp.server import _build_retry_adapter

    adapter = _build_retry_adapter()
    retry = adapter.max_retries
    assert retry.total == 3
    assert 429 in retry.status_forcelist
    assert 503 in retry.status_forcelist


def test_search_options_validator_accepts_known():
    from digikey_mcp.server import KEYWORD_SEARCH_OPTIONS, _parse_search_options

    assert _parse_search_options(
        "InStock,RohsCompliant", KEYWORD_SEARCH_OPTIONS, "search_options"
    ) == ["InStock", "RohsCompliant"]


def test_search_options_validator_rejects_unknown():
    from digikey_mcp.server import KEYWORD_SEARCH_OPTIONS, _parse_search_options

    with pytest.raises(ValueError, match="RoHSCompliant"):
        # Classic capitalization-trap: RoHSCompliant is invalid here;
        # the correct value for keyword_search is RohsCompliant.
        _parse_search_options(
            "InStock,RoHSCompliant", KEYWORD_SEARCH_OPTIONS, "search_options"
        )


def test_search_options_validator_handles_none_and_empty():
    from digikey_mcp.server import KEYWORD_SEARCH_OPTIONS, _parse_search_options

    assert _parse_search_options(None, KEYWORD_SEARCH_OPTIONS, "search_options") == []
    assert _parse_search_options("", KEYWORD_SEARCH_OPTIONS, "search_options") == []
    assert _parse_search_options("  ,  ", KEYWORD_SEARCH_OPTIONS, "search_options") == []


def test_arg_parser_version_flag(capsys):
    from digikey_mcp import __version__
    from digikey_mcp.server import _build_arg_parser

    # argparse's action="version" prints then SystemExit(0)s.
    with pytest.raises(SystemExit) as excinfo:
        _build_arg_parser().parse_args(["--version"])
    assert excinfo.value.code == 0
    captured = capsys.readouterr()
    assert __version__ in (captured.out + captured.err)


def test_arg_parser_recognizes_check_credentials():
    from digikey_mcp.server import _build_arg_parser

    parser = _build_arg_parser()
    args = parser.parse_args(["--check-credentials"])
    assert args.check_credentials is True

    args = parser.parse_args([])
    assert args.check_credentials is False


def test_arg_parser_transport_defaults_and_overrides(monkeypatch):
    from digikey_mcp.server import _build_arg_parser

    monkeypatch.delenv("DIGIKEY_MCP_TRANSPORT", raising=False)
    args = _build_arg_parser().parse_args([])
    assert args.transport == "stdio"
    assert args.host == "127.0.0.1"
    assert args.port == 8000

    args = _build_arg_parser().parse_args(
        ["--transport", "http", "--host", "0.0.0.0", "--port", "9999"]
    )
    assert args.transport == "http"
    assert args.host == "0.0.0.0"
    assert args.port == 9999


def test_arg_parser_transport_env_override(monkeypatch):
    monkeypatch.setenv("DIGIKEY_MCP_TRANSPORT", "http")
    monkeypatch.setenv("DIGIKEY_MCP_PORT", "5555")
    from digikey_mcp.server import _build_arg_parser

    args = _build_arg_parser().parse_args([])
    assert args.transport == "http"
    assert args.port == 5555


def test_recommended_products_has_different_enum():
    from digikey_mcp.server import KEYWORD_SEARCH_OPTIONS, RECOMMENDED_PRODUCTS_OPTIONS

    # The endpoints share a couple of values but the enums genuinely differ.
    assert "LeadFree" in RECOMMENDED_PRODUCTS_OPTIONS
    assert "LeadFree" not in KEYWORD_SEARCH_OPTIONS
    assert "RohsCompliant" in KEYWORD_SEARCH_OPTIONS
    assert "RoHSCompliant" in RECOMMENDED_PRODUCTS_OPTIONS


# ---------- DigiKeyClient.request() lifecycle ----------


class _FakeHTTPResp:
    def __init__(self, status: int, body: dict | None = None, text: str = ""):
        self.status_code = status
        self._body = body or {}
        self.text = text or str(body)

    def json(self):
        return self._body


def _client_with_fixed_token(monkeypatch):
    """Build a client that already has a valid cached token, no network."""
    from digikey_mcp.server import DigiKeyClient

    client = DigiKeyClient("cid", "secret")
    client._token = "at-cached"
    client._token_expires_at = float("inf")  # never expires for this test
    return client


def test_request_returns_json_on_200(monkeypatch):
    client = _client_with_fixed_token(monkeypatch)

    def fake_request(method, url, **kwargs):
        assert method == "GET"
        assert url.endswith("/manufacturers")
        return _FakeHTTPResp(200, {"Manufacturers": [{"Id": 1}]})

    monkeypatch.setattr(client._session, "request", fake_request)
    result = client.request("GET", "/products/v4/search/manufacturers")
    assert result == {"Manufacturers": [{"Id": 1}]}


def test_request_retries_once_on_401_with_fresh_token(monkeypatch):
    client = _client_with_fixed_token(monkeypatch)
    calls: list[tuple[str, str]] = []

    def fake_post(url, data, **kwargs):
        # Token refresh on 401 — return a NEW token.
        return _FakeHTTPResp(200, {"access_token": "at-refreshed", "expires_in": 600})

    def fake_request(method, url, headers, **kwargs):
        calls.append(("request", headers["Authorization"]))
        # First call: 401 with stale token. Second call: 200 with new token.
        if len(calls) == 1:
            return _FakeHTTPResp(401, text="token expired")
        return _FakeHTTPResp(200, {"ok": True})

    monkeypatch.setattr(client._session, "post", fake_post)
    monkeypatch.setattr(client._session, "request", fake_request)

    result = client.request("GET", "/products/v4/search/manufacturers")
    assert result == {"ok": True}
    assert calls[0][1] == "Bearer at-cached"  # first try used stale token
    assert calls[1][1] == "Bearer at-refreshed"  # retry used fresh token


def test_request_raises_digikey_api_error_with_body(monkeypatch):
    from digikey_mcp.server import DigiKeyAPIError

    client = _client_with_fixed_token(monkeypatch)

    def fake_request(method, url, **kwargs):
        return _FakeHTTPResp(429, text='{"error": "rate limit exceeded"}')

    monkeypatch.setattr(client._session, "request", fake_request)

    with pytest.raises(DigiKeyAPIError) as excinfo:
        client.request("GET", "/products/v4/search/manufacturers")
    msg = str(excinfo.value)
    assert "429" in msg
    assert "rate limit" in msg


def test_request_builds_expected_headers(monkeypatch):
    client = _client_with_fixed_token(monkeypatch)
    captured = {}

    def fake_request(method, url, headers, **kwargs):
        captured.update(headers)
        return _FakeHTTPResp(200, {"ok": True})

    monkeypatch.setattr(client._session, "request", fake_request)
    client.request("GET", "/products/v4/search/manufacturers", customer_id="42")

    assert captured["Authorization"] == "Bearer at-cached"
    assert captured["X-DIGIKEY-Client-Id"] == "cid"
    assert captured["X-DIGIKEY-Customer-Id"] == "42"
    assert captured["X-DIGIKEY-Locale-Site"] == "US"
    assert captured["X-DIGIKEY-Locale-Language"] == "en"
    assert captured["X-DIGIKEY-Locale-Currency"] == "USD"


def test_request_wraps_non_json_body(monkeypatch):
    from digikey_mcp.server import DigiKeyAPIError

    client = _client_with_fixed_token(monkeypatch)

    class _HTMLResp(_FakeHTTPResp):
        def json(self):
            raise ValueError("Expecting value")

    monkeypatch.setattr(client._session, "request", lambda *a, **k: _HTMLResp(200, text="<html>"))
    with pytest.raises(DigiKeyAPIError, match="non-JSON"):
        client.request("GET", "/products/v4/search/manufacturers")


def test_customer_id_must_be_numeric():
    from digikey_mcp.server import mcp

    for tool in _tools(mcp).values():
        props = tool.parameters.get("properties", {})
        if "customer_id" in props:
            assert props["customer_id"]["pattern"] == r"^[0-9]{1,20}$", tool.name


# ---------- gap closures ----------


def _capture(monkeypatch):
    """Patch the module client; return list that collects request kwargs."""
    import digikey_mcp.server as srv

    seen: list[dict] = []

    class _C:
        def request(self, method, path, **kw):
            seen.append({"method": method, "path": path, **kw})
            return {}

    monkeypatch.setattr(srv, "_client", _C())
    return seen


def test_keyword_search_extra_filters(monkeypatch):
    from digikey_mcp.server import keyword_search

    seen = _capture(monkeypatch)
    keyword_search(
        "x",
        status_id="0",
        packaging_id="1",
        series_id="2",
        marketplace_filter="ExcludeMarketPlace",
        tariff_filter="ExcludeTariff",
        min_quantity_available=10,
    )
    f = seen[0]["json"]["FilterOptionsRequest"]
    assert f["StatusFilter"] == [{"Id": "0"}]
    assert f["PackagingFilter"] == [{"Id": "1"}]
    assert f["SeriesFilter"] == [{"Id": "2"}]
    assert f["MarketPlaceFilter"] == "ExcludeMarketPlace"
    assert f["TariffFilter"] == "ExcludeTariff"
    assert f["MinimumQuantityAvailable"] == 10


def test_keyword_search_rejects_bad_enum_schema():
    from digikey_mcp.server import mcp

    props = _tools(mcp)["keyword_search"].parameters["properties"]
    assert "ExcludeTariff" in str(props["tariff_filter"])
    assert "MarketPlaceOnly" in str(props["marketplace_filter"])


def test_package_type_by_quantity(monkeypatch):
    from digikey_mcp.server import get_package_type_by_quantity

    seen = _capture(monkeypatch)
    get_package_type_by_quantity("A/B", 500, packaging_preference="CT")
    assert seen[0]["path"] == "/products/v4/search/packagetypebyquantity/A%2FB"
    assert seen[0]["params"] == {"requestedQuantity": 500, "packagingPreference": "CT"}


def test_bad_expires_in_raises_api_error(monkeypatch):
    import pytest

    from digikey_mcp.server import DigiKeyAPIError, DigiKeyClient

    client = DigiKeyClient("cid", "secret")
    monkeypatch.setattr(
        client._session,
        "post",
        lambda *a, **k: _FakeHTTPResp(200, {"access_token": "t", "expires_in": "soon"}),
    )
    with pytest.raises(DigiKeyAPIError):
        client._fetch_token()


def test_get_client_builds_once_across_threads(monkeypatch):
    import threading

    import digikey_mcp.server as srv

    monkeypatch.setattr(srv, "_client", None)
    built = []
    monkeypatch.setattr(srv, "_build_client_from_env", lambda: built.append(1) or object())
    ts = [threading.Thread(target=srv._get_client) for _ in range(20)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(built) == 1


def test_env_file_found_from_cwd(tmp_path, monkeypatch):
    from digikey_mcp.server import _build_client_from_env

    (tmp_path / ".env").write_text("CLIENT_ID=from-dotenv\nCLIENT_SECRET=s\n")
    monkeypatch.delenv("CLIENT_ID", raising=False)
    monkeypatch.delenv("CLIENT_SECRET", raising=False)
    monkeypatch.chdir(tmp_path)
    assert _build_client_from_env().client_id == "from-dotenv"
    monkeypatch.delenv("CLIENT_ID")
    monkeypatch.delenv("CLIENT_SECRET")
