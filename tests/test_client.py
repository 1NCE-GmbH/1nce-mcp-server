import httpx
import pytest
from fastmcp.exceptions import ToolError

from onece_mcp import client as client_mod
from onece_mcp.client import OneNCEClient

from .conftest import BASE


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    async def instant(_):
        return None

    monkeypatch.setattr(client_mod.asyncio, "sleep", instant)


async def test_token_is_cached(api):
    route = api.get("/v1/products").mock(return_value=httpx.Response(200, json=[]))
    c = OneNCEClient("id", "secret", BASE)
    await c.request("GET", "/v1/products")
    await c.request("GET", "/v1/products")
    assert route.call_count == 2
    token_calls = [call for call in api.calls if call.request.url.path.endswith("/oauth/token")]
    assert len(token_calls) == 1
    assert token_calls[0].request.headers["Authorization"].startswith("Basic ")


async def test_401_refreshes_token_once(api):
    api["token"].mock(
        side_effect=[
            httpx.Response(200, json={"access_token": "old", "expires_in": 3600}),
            httpx.Response(200, json={"access_token": "new", "expires_in": 3600}),
        ]
    )
    route = api.get("/v1/products").mock(side_effect=[httpx.Response(401), httpx.Response(200, json=[{"id": 1}])])
    c = OneNCEClient("id", "secret", BASE)
    assert await c.request("GET", "/v1/products") == [{"id": 1}]
    assert [call.request.headers["Authorization"] for call in route.calls] == ["Bearer old", "Bearer new"]


async def test_429_not_retried_for_post(api):
    route = api.post("/v1/orders").mock(return_value=httpx.Response(429, headers={"Retry-After": "1"}))
    c = OneNCEClient("id", "secret", BASE)
    with pytest.raises(ToolError, match="429"):
        await c.request("POST", "/v1/orders", json={})
    assert route.call_count == 1


async def test_429_retried_for_get(api):
    route = api.get("/v1/products").mock(
        side_effect=[httpx.Response(429, headers={"Retry-After": "1"}), httpx.Response(200, json=[])]
    )
    c = OneNCEClient("id", "secret", BASE)
    assert await c.request("GET", "/v1/products") == []
    assert route.call_count == 2


async def test_500_retried_for_get(api):
    route = api.get("/v1/products").mock(side_effect=[httpx.Response(500), httpx.Response(200, json=[])])
    c = OneNCEClient("id", "secret", BASE)
    assert await c.request("GET", "/v1/products") == []
    assert route.call_count == 2


async def test_token_request_retries_on_429(api):
    api["token"].mock(
        side_effect=[httpx.Response(429), httpx.Response(200, json={"access_token": "t", "expires_in": 60})]
    )
    api.get("/v1/products").mock(return_value=httpx.Response(200, json=[]))
    c = OneNCEClient("id", "secret", BASE)
    assert await c.request("GET", "/v1/products") == []
    assert api["token"].call_count == 2


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, text="not json"),
        httpx.Response(200, json=["list"]),
        httpx.Response(200, json={"expires_in": 60}),
        httpx.Response(200, json={"access_token": 5}),
    ],
)
async def test_malformed_auth_response_is_a_tool_error(api, response):
    api["token"].mock(return_value=response)
    c = OneNCEClient("id", "secret", BASE)
    with pytest.raises(ToolError, match="authentication response"):
        await c.request("GET", "/v1/products")


async def test_bad_expires_in_falls_back(api):
    api["token"].mock(return_value=httpx.Response(200, json={"access_token": "t", "expires_in": "soon"}))
    api.get("/v1/products").mock(return_value=httpx.Response(200, json=[]))
    c = OneNCEClient("id", "secret", BASE)
    assert await c.request("GET", "/v1/products") == []


async def test_5xx_not_retried_for_post(api):
    route = api.post("/v1/orders").mock(return_value=httpx.Response(503))
    c = OneNCEClient("id", "secret", BASE)
    with pytest.raises(ToolError, match="503"):
        await c.request("POST", "/v1/orders", json={})
    assert route.call_count == 1


async def test_5xx_retried_for_get(api):
    route = api.get("/v1/products").mock(side_effect=[httpx.Response(503), httpx.Response(200, json=[])])
    c = OneNCEClient("id", "secret", BASE)
    assert await c.request("GET", "/v1/products") == []
    assert route.call_count == 2


async def test_error_messages_are_readable(api):
    api.get("/v1/sims/1").mock(return_value=httpx.Response(404, json={"message": "no such sim"}))
    c = OneNCEClient("id", "secret", BASE)
    with pytest.raises(ToolError) as exc:
        await c.request("GET", "/v1/sims/1")
    assert "404" in str(exc.value) and "no such sim" in str(exc.value)


async def test_empty_body_returns_none(api):
    api.delete("/v1/sims/1/sms/2").mock(return_value=httpx.Response(204))
    c = OneNCEClient("id", "secret", BASE)
    assert await c.request("DELETE", "/v1/sims/1/sms/2") is None


async def test_none_params_are_dropped(api):
    route = api.get("/v1/sims").mock(return_value=httpx.Response(200, json=[]))
    c = OneNCEClient("id", "secret", BASE)
    await c.request("GET", "/v1/sims", params={"page": 1, "q": None})
    assert dict(route.calls[0].request.url.params) == {"page": "1"}


def test_missing_credentials(monkeypatch):
    monkeypatch.delenv("ONCE_CLIENT_ID", raising=False)
    monkeypatch.delenv("ONCE_CLIENT_SECRET", raising=False)
    with pytest.raises(ToolError, match="ONCE_CLIENT_ID"):
        OneNCEClient.from_env()
