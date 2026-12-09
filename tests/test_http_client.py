"""Tests for server.http_client module."""

from contextlib import contextmanager
from unittest.mock import AsyncMock, patch

import httpx

from server.http_client import (
    APIClient,
    alertmanager_client,
    grafana_client,
    kibana_client,
    prometheus_client,
    quay_client,
)
from tests.url_assertions import assert_url


def open_transport(request_result):
    """Return a mock HTTP transport that yields ``request_result`` from request()."""
    transport = AsyncMock()
    transport.is_closed = False
    transport.request = AsyncMock(return_value=request_result)
    transport.aclose = AsyncMock()
    return transport


@contextmanager
def routed(transport):
    """Serve APIClient requests from ``transport`` instead of a real socket."""
    with patch("server.http_client.httpx.AsyncClient", return_value=transport):
        yield transport


class TestAPIClient:
    """Tests for APIClient class."""

    async def test_build_url_with_base(self):
        """A leading-slash endpoint is appended to the base URL."""
        client = APIClient(base_url="https://api.example.com")
        transport = open_transport(httpx.Response(200, json={}))
        with routed(transport):
            await client.get("/v1/query")
        assert transport.request.call_args.args[1] == "https://api.example.com/v1/query"

    async def test_build_url_strips_trailing_slash(self):
        """A trailing slash on the base URL is not doubled."""
        client = APIClient(base_url="https://api.example.com/")
        transport = open_transport(httpx.Response(200, json={}))
        with routed(transport):
            await client.get("/v1/query")
        assert transport.request.call_args.args[1] == "https://api.example.com/v1/query"

    async def test_build_url_adds_leading_slash(self):
        """An endpoint without a leading slash is still joined with one."""
        client = APIClient(base_url="https://api.example.com")
        transport = open_transport(httpx.Response(200, json={}))
        with routed(transport):
            await client.get("v1/query")
        assert transport.request.call_args.args[1] == "https://api.example.com/v1/query"

    async def test_build_headers_without_token(self):
        """Requests without a token omit Authorization and keep the JSON headers."""
        client = APIClient()
        transport = open_transport(httpx.Response(200, json={}))
        with routed(transport):
            await client.get("/v1")
        headers = transport.request.call_args.kwargs["headers"]
        assert "Authorization" not in headers
        assert headers["Accept"] == "application/json"
        assert headers["Content-Type"] == "application/json"

    async def test_build_headers_with_token(self):
        """A bearer token is sent as an Authorization header."""
        client = APIClient(bearer_token="test-token")
        transport = open_transport(httpx.Response(200, json={}))
        with routed(transport):
            await client.get("/v1")
        headers = transport.request.call_args.kwargs["headers"]
        assert headers["Authorization"] == "Bearer test-token"

    async def test_build_headers_with_extra_headers(self):
        """Extra headers configured on the client are sent with the request."""
        client = APIClient(extra_headers={"X-Custom": "value"})
        transport = open_transport(httpx.Response(200, json={}))
        with routed(transport):
            await client.get("/v1")
        headers = transport.request.call_args.kwargs["headers"]
        assert headers["X-Custom"] == "value"


class TestFactoryFunctions:
    """Tests for factory functions."""

    def test_prometheus_client_creates_client(self):
        """Test prometheus_client factory."""
        client = prometheus_client("https://prometheus.example.com", "token123")
        assert client.base_url == "https://prometheus.example.com"
        assert client.bearer_token == "token123"
        assert "kube s" in client.auth_error_msg

    def test_alertmanager_client_adds_api_prefix(self):
        """Test alertmanager_client factory adds /api/v2."""
        client = alertmanager_client("https://alertmanager.example.com", "token123")
        assert client.base_url == "https://alertmanager.example.com/api/v2"

    def test_kibana_client_has_xsrf_header(self):
        """Test kibana_client factory adds kbn-xsrf header."""
        client = kibana_client("https://kibana.example.com", "token123")
        assert client.extra_headers.get("kbn-xsrf") == "true"

    def test_quay_client_uses_quay_base_url(self):
        """Test quay_client factory uses Quay.io API."""
        client = quay_client()
        assert_url(client.base_url, "https://quay.io/api/v1")

    def test_quay_client_optional_token(self):
        """Test quay_client works without token."""
        client = quay_client()
        assert client.bearer_token is None

        client_with_token = quay_client("my-token")
        assert client_with_token.bearer_token == "my-token"

    def test_grafana_client_creates_client(self):
        """Test grafana_client factory."""
        client = grafana_client("https://grafana.example.com", "tok", timeout=60.0)
        assert client.base_url == "https://grafana.example.com"
        assert client.bearer_token == "tok"
        assert client.timeout == 60.0
        assert "kube" in client.auth_error_msg

    def test_prometheus_client_custom_timeout(self):
        """Test prometheus_client with custom timeout."""
        client = prometheus_client("https://prom.example.com", timeout=120.0)
        assert client.timeout == 120.0

    def test_alertmanager_client_strips_trailing_slash(self):
        """Test alertmanager_client strips trailing slash before appending /api/v2."""
        client = alertmanager_client("https://am.example.com/")
        assert client.base_url == "https://am.example.com/api/v2"


# ---------------------------------------------------------------------------
# Tests for _handle_response
# ---------------------------------------------------------------------------


class TestHandleResponse:
    """HTTP status handling observed through APIClient.get."""

    async def _get(self, client, response):
        """Perform one GET served by a transport that returns ``response``."""
        transport = open_transport(response)
        with routed(transport):
            return await client.get("/check")

    async def test_401_returns_auth_error(self):
        """401 status returns (False, auth_error_msg)."""
        client = APIClient(auth_error_msg="Auth needed")
        success, msg = await self._get(client, httpx.Response(401, text="Unauthorized"))
        assert success is False
        assert msg == "Auth needed"

    async def test_404_returns_not_found(self):
        """404 status returns (False, not_found_msg)."""
        client = APIClient(not_found_msg="Custom not found")
        success, msg = await self._get(client, httpx.Response(404, text="Not Found"))
        assert success is False
        assert msg == "Custom not found"

    async def test_500_returns_http_error(self):
        """500 status returns (False, error string)."""
        client = APIClient()
        success, msg = await self._get(client, httpx.Response(500, text="Internal Server Error"))
        assert success is False
        assert "HTTP 500" in msg

    async def test_400_returns_http_error(self):
        """400 status returns (False, error string)."""
        client = APIClient()
        success, msg = await self._get(client, httpx.Response(400, text="Bad Request"))
        assert success is False
        assert "HTTP 400" in msg

    async def test_200_json_response(self):
        """200 with JSON body returns (True, parsed dict)."""
        client = APIClient()
        success, data = await self._get(
            client,
            httpx.Response(200, json={"status": "ok", "data": [1, 2, 3]}),
        )
        assert success is True
        assert data == {"status": "ok", "data": [1, 2, 3]}

    async def test_200_non_json_response(self):
        """200 with non-JSON body returns (True, text)."""
        client = APIClient()
        success, data = await self._get(client, httpx.Response(200, text="plain text response"))
        assert success is True
        assert data == "plain text response"

    async def test_500_truncates_long_response(self):
        """HTTP error truncates body to 500 chars."""
        client = APIClient()
        success, msg = await self._get(client, httpx.Response(502, text="x" * 1000))
        assert success is False
        assert len(msg) < 600  # "HTTP 502: " + 500 chars


# ---------------------------------------------------------------------------
# Tests for _get_client and lifecycle
# ---------------------------------------------------------------------------


class TestClientLifecycle:
    """Connection reuse, close, and the async context manager."""

    async def test_get_client_creates_instance(self):
        """The first request constructs an HTTP client."""
        client = APIClient(timeout=5.0)
        transport = open_transport(httpx.Response(200, json={}))
        with patch("server.http_client.httpx.AsyncClient", return_value=transport) as factory:
            await client.get("/a")
        assert factory.call_count == 1
        await client.close()

    async def test_get_client_reuses_instance(self):
        """Repeated requests share one HTTP client."""
        client = APIClient()
        transport = open_transport(httpx.Response(200, json={}))
        with patch("server.http_client.httpx.AsyncClient", return_value=transport) as factory:
            await client.get("/a")
            await client.get("/b")
        assert factory.call_count == 1
        await client.close()

    async def test_get_client_recreates_after_close(self):
        """close() drops the client so the next request opens a new one."""
        client = APIClient()
        transport = open_transport(httpx.Response(200, json={}))
        with patch("server.http_client.httpx.AsyncClient", return_value=transport) as factory:
            await client.get("/a")
            await client.close()
            await client.get("/b")
        assert factory.call_count == 2
        assert transport.aclose.await_count == 1
        await client.close()

    async def test_close_no_client_no_error(self):
        """close() does not raise when no client exists."""
        client = APIClient()
        await client.close()

    async def test_context_manager(self):
        """Leaving the async context manager closes the HTTP client."""
        transport = open_transport(httpx.Response(200, json={}))
        with patch("server.http_client.httpx.AsyncClient", return_value=transport) as factory:
            async with APIClient() as client:
                assert isinstance(client, APIClient)
                await client.get("/a")
            await client.get("/b")
        assert factory.call_count == 2
        assert transport.aclose.await_count == 1


# ---------------------------------------------------------------------------
# Tests for request method
# ---------------------------------------------------------------------------


class TestRequest:
    """Tests for APIClient.request method."""

    async def test_get_request(self):
        """GET request returns parsed JSON."""
        client = APIClient(base_url="https://api.example.com")
        mock_response = httpx.Response(200, json={"result": "ok"})
        mock_http = AsyncMock()
        mock_http.request = AsyncMock(return_value=mock_response)
        mock_http.is_closed = False

        with routed(mock_http):
            success, data = await client.get("/test")
        assert success is True
        assert data == {"result": "ok"}

    async def test_post_request_with_json(self):
        """POST request sends JSON body."""
        client = APIClient(base_url="https://api.example.com")
        mock_response = httpx.Response(201, json={"id": 1})
        mock_http = AsyncMock()
        mock_http.request = AsyncMock(return_value=mock_response)
        mock_http.is_closed = False

        with routed(mock_http):
            success, data = await client.post("/items", json={"name": "test"})
        assert success is True
        assert data == {"id": 1}

    async def test_delete_request(self):
        """DELETE request works correctly."""
        client = APIClient(base_url="https://api.example.com")
        mock_response = httpx.Response(200, json={"deleted": True})
        mock_http = AsyncMock()
        mock_http.request = AsyncMock(return_value=mock_response)
        mock_http.is_closed = False

        with routed(mock_http):
            success, data = await client.delete("/items/1")
        assert success is True
        assert data == {"deleted": True}

    async def test_put_request(self):
        """PUT request works correctly."""
        client = APIClient(base_url="https://api.example.com")
        mock_response = httpx.Response(200, json={"updated": True})
        mock_http = AsyncMock()
        mock_http.request = AsyncMock(return_value=mock_response)
        mock_http.is_closed = False

        with routed(mock_http):
            success, data = await client.put("/items/1", json={"name": "updated"})
        assert success is True
        assert data == {"updated": True}

    async def test_request_with_custom_headers(self):
        """Request merges custom headers."""
        client = APIClient(base_url="https://api.example.com", bearer_token="tok")
        mock_response = httpx.Response(200, json={})
        mock_http = AsyncMock()
        mock_http.request = AsyncMock(return_value=mock_response)
        mock_http.is_closed = False

        with routed(mock_http):
            await client.get("/test", headers={"X-Extra": "val"})

        call_kwargs = mock_http.request.call_args
        headers = call_kwargs.kwargs["headers"]
        assert headers["X-Extra"] == "val"
        assert headers["Authorization"] == "Bearer tok"

    async def test_request_with_params(self):
        """Request passes query parameters."""
        client = APIClient(base_url="https://api.example.com")
        mock_response = httpx.Response(200, json={})
        mock_http = AsyncMock()
        mock_http.request = AsyncMock(return_value=mock_response)
        mock_http.is_closed = False

        with routed(mock_http):
            await client.get("/search", params={"q": "test"})

        call_kwargs = mock_http.request.call_args
        assert call_kwargs.kwargs["params"] == {"q": "test"}

    async def test_request_timeout_error(self):
        """Timeout error returns (False, message)."""
        client = APIClient(base_url="https://api.example.com", timeout=5.0)
        mock_http = AsyncMock()
        mock_http.request = AsyncMock(side_effect=httpx.TimeoutException("timed out"))
        mock_http.is_closed = False

        with routed(mock_http):
            success, msg = await client.get("/slow")
        assert success is False
        assert "timed out" in msg.lower()

    async def test_request_connect_error(self):
        """Connection error returns (False, message)."""
        client = APIClient(base_url="https://api.example.com")
        mock_http = AsyncMock()
        mock_http.request = AsyncMock(side_effect=httpx.ConnectError("connection refused"))
        mock_http.is_closed = False

        with routed(mock_http):
            success, msg = await client.get("/down")
        assert success is False
        assert "connection error" in msg.lower()

    async def test_request_http_status_error(self):
        """HTTPStatusError returns (False, message)."""
        client = APIClient(base_url="https://api.example.com")
        mock_response = httpx.Response(503, text="Service Unavailable")
        mock_request = httpx.Request("GET", "https://api.example.com/fail")
        mock_http = AsyncMock()
        mock_http.request = AsyncMock(
            side_effect=httpx.HTTPStatusError("Server Error", request=mock_request, response=mock_response)
        )
        mock_http.is_closed = False

        with routed(mock_http):
            success, msg = await client.get("/fail")
        assert success is False
        assert "HTTP error" in msg

    async def test_request_generic_error(self):
        """Generic RequestError returns (False, message)."""
        client = APIClient(base_url="https://api.example.com")
        mock_http = AsyncMock()
        mock_http.request = AsyncMock(side_effect=httpx.RequestError("something broke"))
        mock_http.is_closed = False

        with routed(mock_http):
            success, msg = await client.get("/broken")
        assert success is False
        assert "request error" in msg.lower()


# ---------------------------------------------------------------------------
# Tests for APIClient dataclass defaults
# ---------------------------------------------------------------------------


class TestAPIClientDefaults:
    """Tests for default field values of APIClient."""

    def test_default_values(self):
        """APIClient has expected defaults."""
        client = APIClient()
        assert client.base_url == ""
        assert client.bearer_token is None
        assert client.timeout == 30.0
        assert client.follow_redirects is True
        assert client.verify_ssl is True
        assert not client.extra_headers

    def test_custom_ssl_and_redirects(self):
        """APIClient accepts custom ssl and redirect settings."""
        client = APIClient(verify_ssl=False, follow_redirects=False)
        assert client.verify_ssl is False
        assert client.follow_redirects is False
