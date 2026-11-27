"""DigiKey Product Search v4 MCP server."""

import argparse
import logging
import os
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass
from typing import Annotated, Any, Literal

import requests
from dotenv import find_dotenv, load_dotenv
from fastmcp import FastMCP
from pydantic import Field
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

logger = logging.getLogger("digikey_mcp")

PROD_HOST = "https://api.digikey.com"
SANDBOX_HOST = "https://sandbox-api.digikey.com"

_TRUE = {"1", "true", "yes", "y", "on"}
_FALSE = {"0", "false", "no", "n", "off", ""}


def _qp(value: Any) -> str:
    """URL-encode a value for safe inclusion in a path segment.

    Manufacturer part numbers can legitimately contain `/`, `?`, `#`, etc.
    Stringify-then-percent-encode so user input never escapes its path segment.
    """
    return urllib.parse.quote(str(value), safe="")


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    val = raw.strip().lower()
    if val in _TRUE:
        return True
    if val in _FALSE:
        return False
    raise ValueError(f"{name} must be a boolean-like value, got {raw!r}")


class DigiKeyAPIError(RuntimeError):
    """A DigiKey HTTP error surfaced as a clean message to the MCP client."""


@dataclass(frozen=True)
class Locale:
    site: str = "US"
    language: str = "en"
    currency: str = "USD"


def _build_retry_adapter() -> HTTPAdapter:
    # Retry transient failures: rate-limits (429) and server errors (5xx).
    # urllib3 honors Retry-After by default. Retry on all our methods —
    # every DigiKey call we make is an idempotent read.
    retry = Retry(
        total=3,
        backoff_factor=0.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET", "POST"}),
        raise_on_status=False,
        respect_retry_after_header=True,
    )
    return HTTPAdapter(max_retries=retry)


class DigiKeyClient:
    """Thin wrapper around DigiKey Product Search v4.

    Owns the OAuth2 client-credentials token and refreshes it on demand. Tokens
    are fetched lazily on first call so the server can start (and list tools)
    even when credentials are temporarily wrong.
    """

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        *,
        use_sandbox: bool = False,
        locale: Locale | None = None,
        api_timeout: float = 30.0,
        oauth_timeout: float = 15.0,
    ) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.api_base = SANDBOX_HOST if use_sandbox else PROD_HOST
        self.token_url = f"{self.api_base}/v1/oauth2/token"
        self.locale = locale or Locale()
        self.api_timeout = api_timeout
        self.oauth_timeout = oauth_timeout
        self._session = requests.Session()
        self._session.mount("https://", _build_retry_adapter())
        self._token: str | None = None
        self._token_expires_at: float = 0.0
        self._token_lock = threading.Lock()

    # Refresh `_TOKEN_REFRESH_SKEW_SEC` seconds before expiry so we never hand
    # out a token that expires mid-flight.
    _TOKEN_REFRESH_SKEW_SEC = 60

    def _redact(self, text: str) -> str:
        """Strip client_id / client_secret substrings before logging.

        DigiKey *probably* doesn't echo secrets back in error bodies, but if
        any future endpoint ever does (or our own request payload ends up in
        a traceback) this prevents the secret from landing in logs.
        """
        for secret in (self.client_id, self.client_secret):
            if secret and len(secret) >= 8:
                text = text.replace(secret, "***")
        return text

    def _fetch_token(self) -> None:
        env = "SANDBOX" if self.api_base == SANDBOX_HOST else "PRODUCTION"
        logger.info("Requesting OAuth token from %s", env)
        resp = self._session.post(
            self.token_url,
            data={
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=self.oauth_timeout,
        )
        if resp.status_code != 200:
            detail = self._redact(resp.text[:200]) if resp.text else f"HTTP {resp.status_code}"
            logger.error("OAuth error %s: %s", resp.status_code, detail)
            raise DigiKeyAPIError(
                f"DigiKey OAuth failed ({resp.status_code}): {detail}. "
                "Check CLIENT_ID/CLIENT_SECRET and USE_SANDBOX."
            )
        # DigiKey returns expires_in in seconds (typically ~600). Fall back to a
        # conservative 5min if missing.
        try:
            payload = resp.json()
            token = payload["access_token"]
            expires_in = int(payload.get("expires_in", 300))
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise DigiKeyAPIError("DigiKey OAuth returned an unexpected response body.") from exc
        self._token = token
        self._token_expires_at = time.monotonic() + expires_in - self._TOKEN_REFRESH_SKEW_SEC
        logger.debug(
            "Token cached for %ds (refresh skew %ds)",
            expires_in,
            self._TOKEN_REFRESH_SKEW_SEC,
        )

    def _token_value(self, *, force_refresh: bool = False) -> str:
        with self._token_lock:
            if (
                force_refresh
                or self._token is None
                or time.monotonic() >= self._token_expires_at
            ):
                self._fetch_token()
            assert self._token is not None, "_fetch_token must set _token or raise"
            return self._token

    def _headers(self, customer_id: str, *, force_refresh: bool = False) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token_value(force_refresh=force_refresh)}",
            "X-DIGIKEY-Client-Id": self.client_id,
            "Content-Type": "application/json",
            "X-DIGIKEY-Locale-Site": self.locale.site,
            "X-DIGIKEY-Locale-Language": self.locale.language,
            "X-DIGIKEY-Locale-Currency": self.locale.currency,
            "X-DIGIKEY-Customer-Id": customer_id,
        }

    def request(
        self,
        method: str,
        path: str,
        *,
        customer_id: str = "0",
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{self.api_base}{path}"
        for attempt in (0, 1):
            resp = self._session.request(
                method,
                url,
                headers=self._headers(customer_id, force_refresh=attempt == 1),
                params=params,
                json=json,
                timeout=self.api_timeout,
            )
            if resp.status_code == 401 and attempt == 0:
                logger.info("Got 401 on %s %s, refreshing token and retrying once", method, path)
                continue
            if resp.status_code != 200:
                detail = self._redact(resp.text[:200]) if resp.text else f"HTTP {resp.status_code}"
                logger.error("DigiKey %s %s -> %s: %s", method, path, resp.status_code, detail)
                raise DigiKeyAPIError(
                    f"DigiKey API {resp.status_code} on {method} {path}: {detail}"
                )
            try:
                payload: dict[str, Any] = resp.json()
            except ValueError as exc:
                raise DigiKeyAPIError(
                    f"DigiKey API returned non-JSON body on {method} {path}"
                ) from exc
            return payload
        raise RuntimeError("unreachable")


def _build_client_from_env() -> DigiKeyClient:
    # usecwd: an installed tool's own path is site-packages, so search from the
    # launching project's directory (MCP clients start servers there).
    load_dotenv(find_dotenv(usecwd=True))
    client_id = os.getenv("CLIENT_ID")
    client_secret = os.getenv("CLIENT_SECRET")
    if not client_id or not client_secret:
        raise RuntimeError(
            "CLIENT_ID and CLIENT_SECRET must be set in the environment (or a .env file)."
        )
    locale = Locale(
        site=os.getenv("DIGIKEY_LOCALE_SITE", "US"),
        language=os.getenv("DIGIKEY_LOCALE_LANGUAGE", "en"),
        currency=os.getenv("DIGIKEY_LOCALE_CURRENCY", "USD"),
    )
    return DigiKeyClient(
        client_id,
        client_secret,
        use_sandbox=_env_bool("USE_SANDBOX", default=False),
        locale=locale,
        api_timeout=float(os.getenv("DIGIKEY_TIMEOUT_SEC", "30")),
        oauth_timeout=float(os.getenv("DIGIKEY_OAUTH_TIMEOUT_SEC", "15")),
    )


mcp = FastMCP("DigiKey MCP Server")
_client: DigiKeyClient | None = None
_client_lock = threading.Lock()


def _get_client() -> DigiKeyClient:
    global _client
    with _client_lock:
        if _client is None:
            _client = _build_client_from_env()
        return _client


# Per swagger: keyword_search's FilterOptionsRequest.SearchOptions enum.
KEYWORD_SEARCH_OPTIONS: frozenset[str] = frozenset({
    "ChipOutpost",
    "Has3DModel",
    "HasCadModel",
    "HasDatasheet",
    "HasProductPhoto",
    "InStock",
    "NewProduct",
    "NonRohsCompliant",
    "NormallyStocking",
    "RohsCompliant",
})

# Per swagger: /recommendedproducts uses a different enum.
RECOMMENDED_PRODUCTS_OPTIONS: frozenset[str] = frozenset({
    "LeadFree",
    "CollapsePackingTypes",
    "ExcludeNonStock",
    "Has3DModel",
    "InStock",
    "ManufacturerPartSearch",
    "NewProductsOnly",
    "RoHSCompliant",
})


def _parse_search_options(raw: str | None, allowed: frozenset[str], param_name: str) -> list[str]:
    if not raw:
        return []
    values = [v.strip() for v in raw.split(",") if v.strip()]
    unknown = [v for v in values if v not in allowed]
    if unknown:
        raise ValueError(
            f"Unknown {param_name} value(s): {unknown}. "
            f"Allowed: {sorted(allowed)}"
        )
    return values


_SEARCH_OPTIONS_DOC = (
    "Comma-delimited values from: ChipOutpost, Has3DModel, HasCadModel, "
    "HasDatasheet, HasProductPhoto, InStock, NewProduct, NonRohsCompliant, "
    "NormallyStocking, RohsCompliant."
)
_SORT_FIELD_DOC = (
    "Sort field. One of: None, Packaging, ProductStatus, DigiKeyProductNumber, "
    "ManufacturerProductNumber, Manufacturer, MinimumQuantity, QuantityAvailable, "
    "Price, Supplier, PriceManufacturerStandardPackage."
)

# Shared field annotations. DigiKey's PN format isn't formally bounded but real
# part numbers are short; 250 matches keyword_search's keyword cap.
ProductNumber = Annotated[
    str,
    Field(description="DigiKey or manufacturer part number.", min_length=1, max_length=250),
]
OptionalManufacturerId = Annotated[
    str | None,
    Field(description="Manufacturer ID (from `search_manufacturers`) for disambiguation."),
]
CustomerId = Annotated[
    str,
    Field(
        description="Customer ID for MyPricing / personalized data; '0' for anonymous.",
        pattern=r"^[0-9]{1,20}$",
    ),
]


@mcp.tool()
def keyword_search(
    keywords: Annotated[
        str,
        Field(description="Search terms or part numbers.", max_length=250),
    ],
    limit: Annotated[
        int,
        Field(description="Max results (DigiKey v4 hard cap is 50).", ge=1, le=50),
    ] = 5,
    offset: Annotated[
        int,
        Field(description="Pagination offset.", ge=0),
    ] = 0,
    manufacturer_id: Annotated[
        str | None,
        Field(description="Restrict to a manufacturer ID (from `search_manufacturers`)."),
    ] = None,
    category_id: Annotated[
        str | None,
        Field(description="Restrict to a category ID (from `search_categories`)."),
    ] = None,
    search_options: Annotated[
        str | None,
        Field(description=_SEARCH_OPTIONS_DOC),
    ] = None,
    sort_field: Annotated[
        str | None,
        Field(description=_SORT_FIELD_DOC),
    ] = None,
    sort_order: Annotated[
        str,
        Field(description="Sort direction.", pattern="^(Ascending|Descending)$"),
    ] = "Ascending",
    status_id: Annotated[
        str | None,
        Field(description="Restrict to a product-status filter ID (from a prior search's facets)."),
    ] = None,
    packaging_id: Annotated[
        str | None,
        Field(description="Restrict to a packaging filter ID (from a prior search's facets)."),
    ] = None,
    series_id: Annotated[
        str | None,
        Field(description="Restrict to a series filter ID (from a prior search's facets)."),
    ] = None,
    marketplace_filter: Annotated[
        Literal["NoFilter", "ExcludeMarketPlace", "MarketPlaceOnly"] | None,
        Field(description="Include/exclude marketplace products."),
    ] = None,
    tariff_filter: Annotated[
        Literal["None", "ExcludeTariff", "TariffOnly"] | None,
        Field(description="Include/exclude products subject to tariffs."),
    ] = None,
    min_quantity_available: Annotated[
        int | None,
        Field(description="Only return products with at least this much stock.", ge=0),
    ] = None,
) -> dict[str, Any]:
    """Search DigiKey products by keyword or part number."""
    body: dict[str, Any] = {"Keywords": keywords, "Limit": limit, "Offset": offset}

    filter_options: dict[str, Any] = {}
    if manufacturer_id:
        filter_options["ManufacturerFilter"] = [{"Id": str(manufacturer_id)}]
    if category_id:
        filter_options["CategoryFilter"] = [{"Id": str(category_id)}]
    for key, value in (
        ("StatusFilter", status_id),
        ("PackagingFilter", packaging_id),
        ("SeriesFilter", series_id),
    ):
        if value:
            filter_options[key] = [{"Id": str(value)}]
    if marketplace_filter:
        filter_options["MarketPlaceFilter"] = marketplace_filter
    if tariff_filter:
        filter_options["TariffFilter"] = tariff_filter
    if min_quantity_available is not None:
        filter_options["MinimumQuantityAvailable"] = min_quantity_available
    parsed_options = _parse_search_options(search_options, KEYWORD_SEARCH_OPTIONS, "search_options")
    if parsed_options:
        filter_options["SearchOptions"] = parsed_options
    if filter_options:
        body["FilterOptionsRequest"] = filter_options

    if sort_field:
        body["SortOptions"] = {"Field": sort_field, "SortOrder": sort_order}

    return _get_client().request("POST", "/products/v4/search/keyword", json=body)


@mcp.tool()
def product_details(
    product_number: ProductNumber,
    manufacturer_id: OptionalManufacturerId = None,
    customer_id: CustomerId = "0",
) -> dict[str, Any]:
    """Get detailed information for a specific product."""
    params = {"manufacturerId": manufacturer_id} if manufacturer_id else None
    return _get_client().request(
        "GET",
        f"/products/v4/search/{_qp(product_number)}/productdetails",
        customer_id=customer_id,
        params=params,
    )


@mcp.tool()
def search_manufacturers() -> dict[str, Any]:
    """List all product manufacturers (IDs usable with `keyword_search`)."""
    return _get_client().request("GET", "/products/v4/search/manufacturers")


@mcp.tool()
def search_categories() -> dict[str, Any]:
    """List all product categories (IDs usable with `keyword_search`)."""
    return _get_client().request("GET", "/products/v4/search/categories")


@mcp.tool()
def get_category_by_id(
    category_id: Annotated[
        int,
        Field(description="The category ID to retrieve.", ge=1),
    ],
) -> dict[str, Any]:
    """Get a specific category by its ID."""
    return _get_client().request("GET", f"/products/v4/search/categories/{_qp(category_id)}")


@mcp.tool()
def search_product_substitutions(
    product_number: ProductNumber,
    includes: Annotated[
        str | None,
        Field(description="Optional projection string (passed through as-is)."),
    ] = None,
) -> dict[str, Any]:
    """Find substitute products for a given part.

    Per DigiKey's Product Search v4 swagger, this endpoint only accepts the
    product number (path) and an optional `includes` query param. Filtering by
    search options or excluding marketplace products must be done client-side
    on the results. Works best with a DigiKey product number.
    """
    params = {"includes": includes} if includes else None
    return _get_client().request(
        "GET",
        f"/products/v4/search/{_qp(product_number)}/substitutions",
        params=params,
    )


@mcp.tool()
def get_alternate_packaging(product_number: ProductNumber) -> dict[str, Any]:
    """Get alternate packaging options for a product (e.g. tape-and-reel vs cut tape).

    Works best with a DigiKey product number.
    """
    return _get_client().request(
        "GET",
        f"/products/v4/search/{_qp(product_number)}/alternatepackaging",
    )


@mcp.tool()
def get_package_type_by_quantity(
    product_number: ProductNumber,
    requested_quantity: Annotated[
        int,
        Field(description="Quantity you want to buy.", ge=1),
    ],
    packaging_preference: Annotated[
        Literal["CT", "DKR"] | None,
        Field(description="Packaging for the remainder outside a full reel: CT or DKR."),
    ] = None,
) -> dict[str, Any]:
    """Split a quantity into standard reels plus a remainder package (CT or DKR)."""
    params: dict[str, Any] = {"requestedQuantity": requested_quantity}
    if packaging_preference:
        params["packagingPreference"] = packaging_preference
    return _get_client().request(
        "GET",
        f"/products/v4/search/packagetypebyquantity/{_qp(product_number)}",
        params=params,
    )


@mcp.tool()
def get_product_associations(product_number: ProductNumber) -> dict[str, Any]:
    """Get associated products for a part (eval boards, mating connectors, accessories).

    Works best with a DigiKey product number.
    """
    return _get_client().request(
        "GET",
        f"/products/v4/search/{_qp(product_number)}/associations",
    )


@mcp.tool()
def get_recommended_products(
    product_number: ProductNumber,
    limit: Annotated[
        int,
        Field(description="Max recommendations.", ge=1),
    ] = 1,
    search_options: Annotated[
        str | None,
        Field(
            description=(
                "Comma-delimited filters from a different enum than keyword_search: "
                "LeadFree, CollapsePackingTypes, ExcludeNonStock, Has3DModel, "
                "InStock, ManufacturerPartSearch, NewProductsOnly, RoHSCompliant."
            ),
        ),
    ] = None,
    exclude_marketplace: Annotated[
        bool,
        Field(description="Exclude marketplace products."),
    ] = False,
) -> dict[str, Any]:
    """Get recommended products (DigiKey's 'you might also like') for a part."""
    parsed_options = _parse_search_options(
        search_options, RECOMMENDED_PRODUCTS_OPTIONS, "search_options"
    )
    params: dict[str, Any] = {"limit": limit, "excludeMarketPlaceProducts": exclude_marketplace}
    if parsed_options:
        params["searchOptionList"] = ",".join(parsed_options)
    return _get_client().request(
        "GET",
        f"/products/v4/search/{_qp(product_number)}/recommendedproducts",
        params=params,
    )


@mcp.tool()
def get_product_media(product_number: ProductNumber) -> dict[str, Any]:
    """Get media (images, datasheets, videos) for a product."""
    return _get_client().request("GET", f"/products/v4/search/{_qp(product_number)}/media")


@mcp.tool()
def get_product_pricing(
    product_number: ProductNumber,
    customer_id: CustomerId = "0",
    limit: Annotated[
        int,
        Field(description="Max products to return (DigiKey caps at 10).", ge=1, le=10),
    ] = 5,
    offset: Annotated[
        int,
        Field(description="Pagination offset.", ge=0),
    ] = 0,
    in_stock: Annotated[
        bool,
        Field(description="Only return in-stock products."),
    ] = False,
    exclude_marketplace: Annotated[
        bool,
        Field(description="Only return DigiKey-fulfilled products."),
    ] = False,
    exclude_tariff: Annotated[
        bool,
        Field(description="Exclude products subject to tariffs."),
    ] = False,
) -> dict[str, Any]:
    """Get pricing information for products matching a product number.

    Returns up to `limit` matched products with pricing tiers. MyPricing is
    included if the customer_id resolves to a registered account. Partial
    matches on `product_number` are allowed.
    """
    return _get_client().request(
        "GET",
        f"/products/v4/search/{_qp(product_number)}/pricing",
        customer_id=customer_id,
        params={
            "limit": limit,
            "offset": offset,
            "inStock": in_stock,
            "excludeMarketplace": exclude_marketplace,
            "excludeTariff": exclude_tariff,
        },
    )


@mcp.tool()
def get_pricing_by_quantity(
    product_number: ProductNumber,
    requested_quantity: Annotated[
        int,
        Field(description="Quantity to price.", ge=1),
    ],
    manufacturer_id: OptionalManufacturerId = None,
    customer_id: CustomerId = "0",
) -> dict[str, Any]:
    """Get pricing for a specific product at a specific quantity.

    Returns up to four pricing options:
    - Exact: priced at the exact quantity requested.
    - MinimumOrderQuantity: rounded up to the part's MOQ.
    - MaxOrderQuantity: rounded down to the part's max.
    - BetterValue: rounded up to a manufacturer standard package when
      the total is cheaper than the exact quantity.
    """
    params = {"manufacturerId": manufacturer_id} if manufacturer_id else None
    return _get_client().request(
        "GET",
        f"/products/v4/search/{_qp(product_number)}/pricingbyquantity/{_qp(requested_quantity)}",
        customer_id=customer_id,
        params=params,
    )


@mcp.tool()
def get_digi_reel_pricing(
    product_number: ProductNumber,
    requested_quantity: Annotated[
        int,
        Field(description="Quantity for DigiReel pricing.", ge=1),
    ],
    customer_id: CustomerId = "0",
) -> dict[str, Any]:
    """Get DigiReel pricing for a product. Product must be DigiReel compatible."""
    return _get_client().request(
        "GET",
        f"/products/v4/search/{_qp(product_number)}/digireelpricing",
        customer_id=customer_id,
        params={"requestedQuantity": requested_quantity},
    )


def _check_credentials() -> int:
    """Verify CLIENT_ID/SECRET work by calling /manufacturers (which forces a token fetch).

    Returns the exit code (0 = OK, 1 = failure). Prints a one-line summary.
    """
    try:
        client = _build_client_from_env()
        result = client.request("GET", "/products/v4/search/manufacturers")
    except Exception as exc:  # noqa: BLE001 — surfacing any failure is the point
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    count = len(result.get("Manufacturers", [])) if isinstance(result, dict) else 0
    env = "SANDBOX" if client.api_base == SANDBOX_HOST else "PRODUCTION"
    print(f"OK: {env} credentials valid; {count} manufacturers reachable.")
    return 0


def _build_arg_parser() -> argparse.ArgumentParser:
    from digikey_mcp import __version__

    parser = argparse.ArgumentParser(
        prog="digikey-mcp",
        description="MCP server for DigiKey's Product Search v4 API.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"digikey-mcp {__version__}",
    )
    parser.add_argument(
        "--check-credentials",
        action="store_true",
        help="Verify CLIENT_ID/SECRET (via a one-shot OAuth + /manufacturers call) and exit.",
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "http"),
        default=os.getenv("DIGIKEY_MCP_TRANSPORT", "stdio"),
        help="Transport mode (default: stdio; env DIGIKEY_MCP_TRANSPORT).",
    )
    parser.add_argument(
        "--host",
        default=os.getenv("DIGIKEY_MCP_HOST", "127.0.0.1"),
        help="Bind host for --transport http (default: 127.0.0.1; env DIGIKEY_MCP_HOST).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.getenv("DIGIKEY_MCP_PORT", "8000")),
        help="Bind port for --transport http (default: 8000; env DIGIKEY_MCP_PORT).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    # stdio transport reserves stdout for JSON-RPC; force logging to stderr.
    # http transport doesn't share stdout but stderr-only is still the safe default.
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        stream=sys.stderr,
        force=True,
    )
    if args.check_credentials:
        return _check_credentials()
    if args.transport == "http":
        logger.info("Starting DigiKey MCP server on http://%s:%d", args.host, args.port)
        mcp.run(transport="http", host=args.host, port=args.port)
    else:
        logger.info("Starting DigiKey MCP server on stdio")
        mcp.run(transport="stdio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
