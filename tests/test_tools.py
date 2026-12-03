import json
import re
from pathlib import Path

import httpx
import pytest
from fastmcp import Client
from fastmcp.client.elicitation import ElicitResult
from fastmcp.exceptions import ToolError

from onece_mcp import server

from .conftest import ICCID

SPEC_DIR = Path(__file__).resolve().parent.parent / "spec"

WRITE_NAMES = {fn.__name__ for fn, _ in server._WRITE_TOOLS}
READ_NAMES = {fn.__name__ for fn, _ in server._READ_TOOLS}


async def test_write_tools_hidden_by_default(api, read_server):
    async with Client(read_server) as c:
        names = {t.name for t in await c.list_tools()}
    assert names == READ_NAMES
    assert not names & WRITE_NAMES


async def test_write_tools_registered_when_enabled(api, write_server):
    async with Client(write_server) as c:
        tools = {t.name: t for t in await c.list_tools()}
    assert set(tools) == READ_NAMES | WRITE_NAMES
    assert tools["get_sim_status"].annotations.read_only_hint is True
    assert tools["create_order"].annotations.read_only_hint is False


async def test_env_flag_enables_write_tools(monkeypatch):
    monkeypatch.setenv("ONCE_ENABLE_WRITE_TOOLS", "true")
    assert server.write_tools_enabled() is True
    monkeypatch.setenv("ONCE_ENABLE_WRITE_TOOLS", "")
    assert server.write_tools_enabled() is False


async def test_pagination_without_headers_uses_page_fill(api, read_server):
    api.get("/v1/sims").mock(
        return_value=httpx.Response(200, json=[{"iccid": "1", "label": "a"}, {"iccid": "2", "label": "b"}])
    )
    async with Client(read_server) as c:
        data = (await c.call_tool("get_all_sims", {"page_size": 2, "fields": ["iccid"]})).data
        assert data["items"] == [{"iccid": "1"}, {"iccid": "2"}]
        assert data["has_more"] is True and data["next_page"] == 2
        short = (await c.call_tool("get_all_sims", {"page_size": 5})).data
    assert short["has_more"] is False


async def test_pagination_prefers_api_headers(api, read_server):
    # A full final page must not claim another page exists.
    api.get("/v1/sims").mock(
        return_value=httpx.Response(
            200,
            json=[{"iccid": "1"}, {"iccid": "2"}],
            headers={"X-Total-Pages": "1", "X-Total-Count": "2", "X-Current-Page": "1"},
        )
    )
    async with Client(read_server) as c:
        data = (await c.call_tool("get_all_sims", {"page_size": 2})).data
    assert data["has_more"] is False and data["next_page"] is None
    assert data["total_items"] == 2 and data["total_pages"] == 1


async def test_products_fields_filter(api, read_server):
    api.get("/v1/products").mock(return_value=httpx.Response(200, json=[{"id": 1, "name": "x", "price": 9}]))
    async with Client(read_server) as c:
        result = await c.call_tool("get_all_products", {"fields": ["id"]})
    assert json.loads(result.content[0].text) == [{"id": 1}]


async def test_event_pagination_uses_total_pages(api, read_server):
    api.get(f"/v1/sims/{ICCID}/events").mock(
        return_value=httpx.Response(200, json={"events": [{"id": 1}], "totalEvents": 5, "totalPages": 3})
    )
    async with Client(read_server) as c:
        data = (await c.call_tool("get_sim_events", {"iccid": ICCID, "page": 3})).data
    assert data["has_more"] is False and data["next_page"] is None and data["total_items"] == 5


async def test_invalid_iccid_rejected(api, read_server):
    async with Client(read_server) as c:
        with pytest.raises(ToolError):
            await c.call_tool("get_sim_status", {"iccid": "abc"})


async def test_usage_dates_optional_and_validated(api, read_server):
    route = api.get(f"/v1/sims/{ICCID}/usage").mock(return_value=httpx.Response(200, json={"stats": []}))
    async with Client(read_server) as c:
        await c.call_tool("get_sim_usage", {"iccid": ICCID})
        assert dict(route.calls[0].request.url.params) == {}
        await c.call_tool("get_sim_usage", {"iccid": ICCID, "start_date": "2026-01-01", "end_date": "2026-01-31"})
        assert dict(route.calls[1].request.url.params) == {"start_dt": "2026-01-01", "end_dt": "2026-01-31"}
        with pytest.raises(ToolError, match="start_date"):
            await c.call_tool("get_sim_usage", {"iccid": ICCID, "start_date": "2026-02-01", "end_date": "2026-01-01"})


async def test_overview_reports_partial_errors(api, read_server):
    api.get(f"/v1/sims/{ICCID}").mock(return_value=httpx.Response(200, json={"iccid": ICCID, "status": "Enabled"}))
    api.get(f"/v1/sims/{ICCID}/status").mock(return_value=httpx.Response(200, json={"status": "online"}))
    api.get(f"/v1/sims/{ICCID}/quota/data").mock(return_value=httpx.Response(200, json={"volume": 1}))
    api.get(f"/v1/sims/{ICCID}/quota/sms").mock(return_value=httpx.Response(404))
    async with Client(read_server) as c:
        data = (await c.call_tool("get_sim_overview", {"iccid": ICCID})).data
    assert data["details"]["status"] == "Enabled"
    assert "sms_quota" in data["errors"] and "sms_quota" not in data


async def test_connectivity_info_flags(api, read_server):
    route = api.get(f"/v1/sims/{ICCID}/connectivity_info").mock(return_value=httpx.Response(200, json={}))
    async with Client(read_server) as c:
        await c.call_tool("get_sim_connectivity_info", {"iccid": ICCID, "subscriber": True})
    assert dict(route.calls[0].request.url.params) == {"subscriber": "true"}


# -- write tools and confirmation -------------------------------------------


async def test_create_order_with_confirm_true_skips_prompt(api, write_server):
    route = api.post("/v1/orders").mock(return_value=httpx.Response(201, json={"order_number": 7}))
    async with Client(write_server) as c:
        result = await c.call_tool(
            "create_order",
            {"products": [{"productId": 1001, "quantity": 5}], "customer_reference": "x", "confirm": True},
        )
    assert result.data["success"] is True
    assert json.loads(route.calls[0].request.content) == {
        "products": [{"productId": 1001, "quantity": 5}],
        "customer_reference": "x",
    }


async def test_elicitation_accept_proceeds(api, write_server):
    route = api.post(f"/v1/sims/{ICCID}/topup").mock(return_value=httpx.Response(201))

    async def handler(message, response_type, params, context):
        assert "top up" in message.lower()
        return ElicitResult(action="accept", content={"value": True})

    async with Client(write_server, elicitation_handler=handler, mode="legacy") as c:
        await c.call_tool("top_up_sim", {"iccid": ICCID, "payment_method": "creditcard"})
    assert route.call_count == 1
    assert dict(route.calls[0].request.url.params) == {"payment_method": "creditcard"}


async def test_elicitation_decline_blocks_call(api, write_server):
    route = api.post(f"/v1/sims/{ICCID}/topup").mock(return_value=httpx.Response(201))

    async def handler(message, response_type, params, context):
        return ElicitResult(action="decline")

    async with Client(write_server, elicitation_handler=handler, mode="legacy") as c:
        with pytest.raises(ToolError, match="did not approve"):
            await c.call_tool("top_up_sim", {"iccid": ICCID})
    assert route.call_count == 0


@pytest.mark.parametrize("value", ["yes", "true", 1])
async def test_confirm_must_be_a_real_boolean(api, write_server, value):
    route = api.post("/v1/orders").mock(return_value=httpx.Response(201, json={}))
    async with Client(write_server) as c:
        with pytest.raises(ToolError):
            await c.call_tool("create_order", {"products": [{"productId": 1, "quantity": 1}], "confirm": value})
    assert route.call_count == 0


async def test_bulk_prompt_shows_targets_and_payment(api, write_server):
    api.post("/v1/sims/topup").mock(return_value=httpx.Response(201))
    seen = []

    async def handler(message, response_type, params, context):
        seen.append(message)
        return ElicitResult(action="accept", content={"value": True})

    other = "8988280666000000001"
    async with Client(write_server, elicitation_handler=handler, mode="legacy") as c:
        await c.call_tool("top_up_sims", {"iccids": [ICCID, other], "payment_method": "creditcard"})
    assert ICCID in seen[0] and other in seen[0] and "creditcard" in seen[0]


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_no_elicitation_support_requires_confirm_flag(api, write_server, mode):
    # "auto" negotiates the 2026-07-28 era (no server-initiated elicitation);
    # "legacy" without a handler models a client that lacks elicitation.
    route = api.post("/v1/orders").mock(return_value=httpx.Response(201, json={}))
    async with Client(write_server, mode=mode) as c:
        with pytest.raises(ToolError, match="confirm=true"):
            await c.call_tool("create_order", {"products": [{"productId": 1, "quantity": 1}]})
    assert route.call_count == 0


async def test_update_sim_keeps_current_status_for_label_change(api, write_server):
    api.get(f"/v1/sims/{ICCID}").mock(return_value=httpx.Response(200, json={"status": "Disabled"}))
    put = api.put(f"/v1/sims/{ICCID}").mock(return_value=httpx.Response(200, json={}))
    async with Client(write_server) as c:
        await c.call_tool("update_sim", {"iccid": ICCID, "label": "pump-3"})
    assert json.loads(put.calls[0].request.content) == {"iccid": ICCID, "status": "Disabled", "label": "pump-3"}


async def test_disabling_sim_needs_approval(api, write_server):
    put = api.put(f"/v1/sims/{ICCID}").mock(return_value=httpx.Response(200, json={}))
    async with Client(write_server) as c:
        with pytest.raises(ToolError, match="confirm=true"):
            await c.call_tool("update_sim", {"iccid": ICCID, "status": "Disabled"})
        assert put.call_count == 0
        await c.call_tool("update_sim", {"iccid": ICCID, "status": "Disabled", "confirm": True})
    assert put.call_count == 1


async def test_send_sms_body(api, write_server):
    route = api.post(f"/v1/sims/{ICCID}/sms").mock(return_value=httpx.Response(201, json={}))
    async with Client(write_server) as c:
        await c.call_tool("send_sms_to_sim", {"iccid": ICCID, "payload": "hi"})
    assert json.loads(route.calls[0].request.content) == {
        "payload": "hi",
        "source_address": "1234567890",
        "source_address_type": {"id": 145},
    }


async def test_transfer_range_uses_from_key(api, write_server):
    route = api.post("/v1/sims/simTransfer").mock(return_value=httpx.Response(201, json={}))
    async with Client(write_server) as c:
        await c.call_tool(
            "transfer_sims",
            {"iccid_ranges": [{"from": ICCID, "to": "8988280666000000010"}], "confirm": True},
        )
    assert json.loads(route.calls[0].request.content) == {
        "iccid_ranges": [{"from": ICCID, "to": "8988280666000000010"}]
    }


async def test_prompts_and_resources_registered(api, read_server):
    async with Client(read_server) as c:
        prompts = {p.name for p in await c.list_prompts()}
        assert {"check_sim_status_prompt", "order_status_prompt", "diagnose_offline_sim_prompt"} <= prompts
        resources = {str(r.uri) for r in await c.list_resources()}
        assert "resource://1nce/products" in resources


# -- spec drift --------------------------------------------------------------


def _spec_operations() -> set[tuple[str, str]]:
    ops = set()
    for f in SPEC_DIR.glob("*.json"):
        for path, item in json.loads(f.read_text())["paths"].items():
            for method in item:
                ops.add((method.upper(), re.sub(r"\{[^}]+\}", "{}", path)))
    return ops


def test_every_api_call_exists_in_spec():
    source = Path(server.__file__).read_text()
    calls = re.findall(r'_api\(\s*"([A-Z]+)",\s*f?"([^"]+)"', source)
    calls += [("GET", path) for path in re.findall(r'_api_paged\(\s*f?"([^"]+)"', source)]
    assert calls, "no API calls found"
    spec = _spec_operations()
    for method, path in calls:
        normalised = re.sub(r"\{[^}]+\}", "{}", path)
        assert (method, normalised) in spec, f"{method} {path} not in spec"


def test_http_bind_guard():
    server.check_http_bind("127.0.0.1", False)
    server.check_http_bind("0.0.0.0", True)
    with pytest.raises(SystemExit):
        server.check_http_bind("0.0.0.0", False)
