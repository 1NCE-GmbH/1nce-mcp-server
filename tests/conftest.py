import httpx
import pytest
import respx

from onece_mcp import server
from onece_mcp.client import OneNCEClient

BASE = "https://api.1nce.com/management-api"
ICCID = "8988280666000000000"


@pytest.fixture
def api():
    """Mock the 1NCE API and install a fresh client for each test."""
    with respx.mock(base_url=BASE, assert_all_called=False) as router:
        router.post("/oauth/token", name="token").mock(
            return_value=httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        )
        client = OneNCEClient("id", "secret", BASE)
        server.set_client(client)
        yield router
        server.set_client(None)


@pytest.fixture
def read_server():
    return server.create_server(enable_write=False)


@pytest.fixture
def write_server():
    return server.create_server(enable_write=True)
