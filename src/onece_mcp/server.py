"""1NCE IoT Platform MCP server: tools, resources and prompts."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import date
from typing import Annotated, Any, Literal

from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.context import AcceptedElicitation
from pydantic import Field

from . import __version__
from .client import OneNCEClient
from .models import (
    Confirm,
    DeliveryAddress,
    ExtensionPaymentMethod,
    Fields,
    Iccid,
    IccidRange,
    LimitService,
    OrderProduct,
    SimStatus,
    SimUpdate,
    TopUpPaymentMethod,
)

log = logging.getLogger("onece_mcp")

INSTRUCTIONS = """\
Tools for the 1NCE IoT connectivity platform: SIMs, quotas, usage, SMS, orders and products.

- Start with get_sim_overview for a single SIM; it combines details, status and quotas.
- Paginated list tools (orders, SIMs, events, SMS) return {items, page, page_size, has_more, next_page}.
  Page only when has_more is true. get_all_products returns the full list.
- Use the `fields` argument on list tools to keep responses small.
- Tools that spend money or affect many SIMs (orders, top ups, extensions, transfers, limits)
  need explicit user approval. Never set confirm=true unless the user approved that exact action.
- Write tools are only available when the server runs with ONCE_ENABLE_WRITE_TOOLS=true.
"""

# --------------------------------------------------------------------------
# Client access
# --------------------------------------------------------------------------

_client: OneNCEClient | None = None


def get_client() -> OneNCEClient:
    """Return the shared API client, creating it from the environment on first use."""
    global _client
    if _client is None:
        _client = OneNCEClient.from_env()
    return _client


def set_client(client: OneNCEClient | None) -> None:
    """Replace the shared client (used by tests)."""
    global _client
    _client = client


@asynccontextmanager
async def _lifespan(_server: FastMCP) -> AsyncIterator[None]:
    if not (os.environ.get("ONCE_CLIENT_ID") and os.environ.get("ONCE_CLIENT_SECRET")):
        log.warning("ONCE_CLIENT_ID / ONCE_CLIENT_SECRET are not set; API calls will fail.")
    try:
        yield
    finally:
        global _client
        if _client is not None:
            await _client.aclose()
            _client = None


# --------------------------------------------------------------------------
# Tool registry
# --------------------------------------------------------------------------

_READ_TOOLS: list[tuple[Callable[..., Any], dict[str, Any]]] = []
_WRITE_TOOLS: list[tuple[Callable[..., Any], dict[str, Any]]] = []


def read_tool(fn: Callable[..., Any]) -> Callable[..., Any]:
    _READ_TOOLS.append((fn, {"readOnlyHint": True, "openWorldHint": True}))
    return fn


def write_tool(*, destructive: bool = False, idempotent: bool = False):
    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        _WRITE_TOOLS.append(
            (
                fn,
                {
                    "readOnlyHint": False,
                    "destructiveHint": destructive,
                    "idempotentHint": idempotent,
                    "openWorldHint": True,
                },
            )
        )
        return fn

    return decorator


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def _project(items: list[Any], fields: list[str] | None) -> list[Any]:
    if not fields:
        return items
    keep = set(fields)
    return [{k: v for k, v in item.items() if k in keep} if isinstance(item, dict) else item for item in items]


def _int_header(headers: Any, name: str) -> int | None:
    try:
        return int(headers.get(name))
    except (TypeError, ValueError):
        return None


def _paged(data: Any, headers: Any, page: int, page_size: int, fields: list[str] | None) -> dict[str, Any]:
    """Wrap a list response with pagination hints.

    The API reports totals in ``X-Total-Pages`` / ``X-Total-Count`` headers (and
    ``totalPages`` in the events body). When none are present, a page that is not
    full is final; a full page is assumed to have a successor.
    """
    items = data
    total_items = _int_header(headers, "X-Total-Count")
    total_pages = _int_header(headers, "X-Total-Pages")
    if isinstance(data, dict) and isinstance(data.get("events"), list):
        items = data["events"]
        total_items = total_items if total_items is not None else data.get("totalEvents")
        if total_pages is None and data.get("totalPages") is not None:
            total_pages = int(data["totalPages"])
    if not isinstance(items, list):
        items = []
    has_more = page < total_pages if total_pages is not None else len(items) >= page_size
    result: dict[str, Any] = {
        "items": _project(items, fields),
        "page": page,
        "page_size": page_size,
        "has_more": has_more,
        "next_page": page + 1 if has_more else None,
    }
    if total_items is not None:
        result["total_items"] = total_items
    if total_pages is not None:
        result["total_pages"] = total_pages
    return result


def _ok(message: str, response: Any = None) -> dict[str, Any]:
    result: dict[str, Any] = {"success": True, "message": message}
    if response not in (None, "", [], {}):
        result["response"] = response
    return result


async def _confirm(ctx: Context, message: str, confirm: bool) -> None:
    """Require user approval for an impactful action.

    ``confirm=True`` means the caller already obtained approval. Otherwise the
    client is asked through MCP elicitation. Clients without elicitation support
    get an error that tells the model to ask the user and retry.
    """
    if confirm:
        return
    try:
        result = await ctx.elicit(f"{message}\n\nApprove?", response_type=bool)
    except Exception as exc:  # client lacks elicitation support or the request failed
        log.debug("Elicitation unavailable: %r", exc)
        raise ToolError(
            f"Approval required: {message} Ask the user for explicit approval, "
            "then call this tool again with confirm=true."
        ) from None
    if not isinstance(result, AcceptedElicitation) or result.data is not True:
        raise ToolError("The user did not approve this action. Nothing was changed.")


def _list_iccids(iccids: list[str], limit: int = 25) -> str:
    shown = ", ".join(iccids[:limit])
    return f"{shown} and {len(iccids) - limit} more" if len(iccids) > limit else shown


def _payment(method: str | None) -> str:
    return f"payment method {method}" if method else "the account's default payment method"


async def _api(method: str, path: str, **kwargs: Any) -> Any:
    return await get_client().request(method, path, **kwargs)


async def _api_paged(
    path: str,
    page: int,
    page_size: int,
    fields: list[str] | None,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """GET a paginated list and wrap it with pagination hints."""
    query = {"page": page, "pageSize": page_size, **(params or {})}
    data, headers = await get_client().request_with_headers("GET", path, params=query)
    return _paged(data, headers, page, page_size, fields)


# --------------------------------------------------------------------------
# Read tools: products and orders
# --------------------------------------------------------------------------


@read_tool
async def get_all_products(fields: Fields = None) -> Any:
    """List available 1NCE products with pricing, package sizes and specifications.

    Not paginated: returns the full product list.
    """
    data = await _api("GET", "/v1/products")
    return _project(data, fields) if isinstance(data, list) else data


@read_tool
async def get_all_orders(
    page: Annotated[int, Field(ge=1)] = 1,
    page_size: Annotated[int, Field(ge=1, le=10, description="Max 10.")] = 10,
    sort: Annotated[
        str,
        Field(description="Comma-separated keys: order_number, order_status, order_date."),
    ] = "order_number",
    fields: Fields = None,
) -> dict[str, Any]:
    """List orders of this account, paginated."""
    return await _api_paged("/v1/orders", page, page_size, fields, {"sort": sort})


@read_tool
async def get_order_by_number(order_number: int) -> Any:
    """Get one order by its order number, including products, SIMs and shipping address."""
    return await _api("GET", f"/v1/orders/{order_number}")


# --------------------------------------------------------------------------
# Read tools: SIMs
# --------------------------------------------------------------------------


@read_tool
async def get_all_sims(
    page: Annotated[int, Field(ge=1)] = 1,
    page_size: Annotated[int, Field(ge=1, le=100, description="Max 100.")] = 10,
    query: Annotated[
        str | None,
        Field(description='Filter as "field:value,field:value", e.g. "imei:12345,ip_address:10.0.0.1".'),
    ] = None,
    sort: Annotated[
        str | None, Field(description='Comma-separated keys, "-" prefix for descending, e.g. "ip_address,-imei".')
    ] = None,
    fields: Fields = None,
) -> dict[str, Any]:
    """List SIMs of this account with filtering and pagination."""
    return await _api_paged("/v1/sims", page, page_size, fields, {"q": query, "sort": sort})


@read_tool
async def get_sim_details(iccid: Iccid) -> Any:
    """Get details of one SIM: activation status, IP address, IMEI lock, label."""
    return await _api("GET", f"/v1/sims/{iccid}")


@read_tool
async def get_sim_status(iccid: Iccid) -> Any:
    """Get the current connection status of a SIM (online, attached or offline) and network info."""
    return await _api("GET", f"/v1/sims/{iccid}/status")


@read_tool
async def get_sim_connectivity_info(
    iccid: Iccid,
    subscriber: Annotated[bool | None, Field(description="Include subscriber (HLR) information.")] = None,
    ussd: Annotated[bool | None, Field(description="Include USSD information.")] = None,
) -> Any:
    """Get network connectivity details of a SIM (location, serving network, PDP context)."""
    return await _api(
        "GET",
        f"/v1/sims/{iccid}/connectivity_info",
        params={"subscriber": subscriber, "ussd": ussd},
    )


@read_tool
async def get_sim_data_quota(iccid: Iccid) -> Any:
    """Get the data quota of a SIM: total and remaining volume and expiry date."""
    return await _api("GET", f"/v1/sims/{iccid}/quota/data")


@read_tool
async def get_sim_sms_quota(iccid: Iccid) -> Any:
    """Get the SMS quota of a SIM: total and remaining messages and expiry date."""
    return await _api("GET", f"/v1/sims/{iccid}/quota/sms")


@read_tool
async def get_sim_usage(
    iccid: Iccid,
    start_date: Annotated[date | None, Field(description="Start date, YYYY-MM-DD.")] = None,
    end_date: Annotated[date | None, Field(description="End date, YYYY-MM-DD.")] = None,
) -> Any:
    """Get daily data and SMS usage of a SIM. Without dates the API default range applies."""
    if start_date and end_date and start_date > end_date:
        raise ToolError("start_date must not be after end_date.")
    return await _api(
        "GET",
        f"/v1/sims/{iccid}/usage",
        params={
            "start_dt": start_date.isoformat() if start_date else None,
            "end_dt": end_date.isoformat() if end_date else None,
        },
    )


@read_tool
async def get_sim_events(
    iccid: Iccid,
    page: Annotated[int, Field(ge=1)] = 1,
    page_size: Annotated[int, Field(ge=1, le=1000, description="Max 1000.")] = 10,
    sort: Annotated[str, Field(description='"-timestamp" lists newest first.')] = "-timestamp",
    fields: Fields = None,
) -> dict[str, Any]:
    """List network and status events of a SIM (attach, detach, status changes)."""
    return await _api_paged(f"/v1/sims/{iccid}/events", page, page_size, fields, {"sort": sort})


@read_tool
async def get_sim_overview(iccid: Iccid) -> dict[str, Any]:
    """Get details, connection status, data quota and SMS quota of one SIM in a single call.

    Sections that fail are reported under "errors" so partial results are still returned.
    """
    sections = {
        "details": f"/v1/sims/{iccid}",
        "status": f"/v1/sims/{iccid}/status",
        "data_quota": f"/v1/sims/{iccid}/quota/data",
        "sms_quota": f"/v1/sims/{iccid}/quota/sms",
    }
    results = await asyncio.gather(*(_api("GET", path) for path in sections.values()), return_exceptions=True)
    overview: dict[str, Any] = {"iccid": iccid}
    errors: dict[str, str] = {}
    for name, result in zip(sections, results, strict=True):
        if isinstance(result, ToolError):
            errors[name] = str(result)
        elif isinstance(result, BaseException):
            raise result
        else:
            overview[name] = result
    if len(errors) == len(sections):
        raise ToolError(f"Could not load SIM {iccid}: {next(iter(errors.values()))}")
    if errors:
        overview["errors"] = errors
    return overview


# --------------------------------------------------------------------------
# Read tools: SMS and limits
# --------------------------------------------------------------------------


@read_tool
async def list_sim_sms(
    iccid: Iccid,
    page: Annotated[int, Field(ge=1)] = 1,
    page_size: Annotated[int, Field(ge=1, le=100, description="Max 100.")] = 10,
    sort: str | None = None,
    fields: Fields = None,
) -> dict[str, Any]:
    """List mobile-terminated (MT) and mobile-originated (MO) SMS of a SIM."""
    return await _api_paged(f"/v1/sims/{iccid}/sms", page, page_size, fields, {"sort": sort})


@read_tool
async def get_sim_sms(iccid: Iccid, sms_id: int) -> Any:
    """Get delivery details of one SMS of a SIM."""
    return await _api("GET", f"/v1/sims/{iccid}/sms/{sms_id}")


@read_tool
async def get_global_limits() -> Any:
    """Get the account-wide self-set data and SMS limits that apply to all SIMs."""
    return await _api("GET", "/v1/sims/limits")


@read_tool
async def get_selectable_limits(service: LimitService) -> Any:
    """List the limit options (ids and values) that can be set for data, smsMO or smsMT."""
    return await _api("GET", f"/v1/sims/{service}/limits")


# --------------------------------------------------------------------------
# Write tools: SIM configuration
# --------------------------------------------------------------------------


@write_tool(destructive=True, idempotent=True)
async def update_sim(
    iccid: Iccid,
    ctx: Context,
    status: Annotated[SimStatus | None, Field(description="New status. If omitted the current status is kept.")] = None,
    label: str | None = None,
    imei_lock: bool | None = None,
    confirm: Confirm = False,
) -> dict[str, Any]:
    """Update a SIM's status (Enabled/Disabled), label or IMEI lock.

    Disabling a SIM cuts its connectivity and requires user approval.
    """
    if status is None and label is None and imei_lock is None:
        raise ToolError("Provide at least one of status, label or imei_lock.")
    if status == "Disabled":
        await _confirm(ctx, f"Disable SIM {iccid}? The device will lose connectivity.", confirm)
    if status is None:
        # The API requires a status in every update, so keep the current one.
        current = await _api("GET", f"/v1/sims/{iccid}")
        status = current.get("status") if isinstance(current, dict) else None
        if status not in ("Enabled", "Disabled"):
            raise ToolError("Could not determine the current SIM status; pass status explicitly.")
    body: dict[str, Any] = {"iccid": iccid, "status": status}
    if label is not None:
        body["label"] = label
    if imei_lock is not None:
        body["imei_lock"] = imei_lock
    await _api("PUT", f"/v1/sims/{iccid}", json=body)
    return _ok(f"SIM {iccid} updated.")


@write_tool(destructive=True, idempotent=True)
async def update_sims_bulk(
    updates: Annotated[list[SimUpdate], Field(min_length=1, max_length=1000)],
    ctx: Context,
    confirm: Confirm = False,
) -> dict[str, Any]:
    """Update status, label or IMEI lock of several SIMs in one request."""
    changes = "; ".join(
        f"{u.iccid}: " + ", ".join(f"{k}={v}" for k, v in u.model_dump(exclude={"iccid"}, exclude_none=True).items())
        for u in updates[:25]
    )
    more = f"; and {len(updates) - 25} more" if len(updates) > 25 else ""
    await _confirm(ctx, f"Update the configuration of {len(updates)} SIM(s)? {changes}{more}", confirm)
    body = [u.model_dump(exclude_none=True) for u in updates]
    return _ok(f"{len(updates)} SIM(s) updated.", await _api("POST", "/v1/sims", json=body))


@write_tool(destructive=False)
async def reset_sim_connectivity(iccid: Iccid) -> dict[str, Any]:
    """Trigger a connectivity reset (network re-attach) for a SIM."""
    await _api("POST", f"/v1/sims/{iccid}/reset")
    return _ok(f"Connectivity reset triggered for SIM {iccid}.")


@write_tool(destructive=True, idempotent=True)
async def set_global_limits(
    ctx: Context,
    data_limit_id: Annotated[int | None, Field(description="Id from get_selectable_limits('data').")] = None,
    sms_mt_limit_id: Annotated[int | None, Field(description="Id from get_selectable_limits('smsMT').")] = None,
    sms_mo_limit_id: Annotated[int | None, Field(description="Id from get_selectable_limits('smsMO').")] = None,
    confirm: Confirm = False,
) -> dict[str, Any]:
    """Set the account-wide self-set data and SMS limits. Applies to all SIMs."""
    body = {
        k: v
        for k, v in {
            "dataLimitId": data_limit_id,
            "smsMtLimitId": sms_mt_limit_id,
            "smsMoLimitId": sms_mo_limit_id,
        }.items()
        if v is not None
    }
    if not body:
        raise ToolError("Provide at least one limit id.")
    await _confirm(ctx, f"Change the account-wide limits for ALL SIMs ({body})?", confirm)
    return _ok("Global limits updated.", await _api("POST", "/v1/sims/limits", json=body))


@write_tool(destructive=True)
async def transfer_sims(
    ctx: Context,
    iccids: list[Iccid] | None = None,
    iccid_ranges: list[IccidRange] | None = None,
    target_organisation: Annotated[
        int | None, Field(description="Target organisation id (required for sub-organisations).")
    ] = None,
    confirm: Confirm = False,
) -> dict[str, Any]:
    """Transfer SIMs to another 1NCE organisation or account. Hard to undo."""
    if not iccids and not iccid_ranges:
        raise ToolError("Provide iccids or iccid_ranges.")
    body: dict[str, Any] = {}
    if iccids:
        body["iccids"] = iccids
    if iccid_ranges:
        body["iccid_ranges"] = [r.model_dump(by_alias=True) for r in iccid_ranges]
    if target_organisation is not None:
        body["target_organisation"] = target_organisation
    targets = []
    if iccids:
        targets.append(f"SIMs {_list_iccids(iccids)}")
    if iccid_ranges:
        targets.append("ranges " + ", ".join(f"{r.from_}-{r.to}" for r in iccid_ranges[:25]))
    await _confirm(
        ctx,
        f"Transfer {' and '.join(targets)} to organisation "
        f"{target_organisation or 'of the target account'}? This is hard to undo.",
        confirm,
    )
    return _ok("SIM transfer requested.", await _api("POST", "/v1/sims/simTransfer", json=body))


# --------------------------------------------------------------------------
# Write tools: SMS
# --------------------------------------------------------------------------


@write_tool(destructive=False)
async def send_sms_to_sim(
    iccid: Iccid,
    payload: Annotated[str, Field(min_length=1, description="Message body.")],
    source_address: Annotated[str, Field(description="Sender address. Not used by the 1NCE network.")] = "1234567890",
    source_address_type: Annotated[
        Literal[145, 161, 208],
        Field(description="145 = international, 161 = national, 208 = alphanumeric."),
    ] = 145,
    udh: Annotated[str | None, Field(description="Optional User Data Header as hex string.")] = None,
    dcs: Annotated[int | None, Field(description="Optional Data Coding Scheme.")] = None,
    expiry_date: Annotated[str | None, Field(description="Optional expiry, ISO 8601.")] = None,
) -> dict[str, Any]:
    """Send a mobile-terminated SMS to a SIM."""
    body: dict[str, Any] = {
        "payload": payload,
        "source_address": source_address,
        "source_address_type": {"id": source_address_type},
    }
    if udh is not None:
        body["udh"] = udh
    if dcs is not None:
        body["dcs"] = dcs
    if expiry_date is not None:
        body["expiry_date"] = expiry_date
    return _ok(f"SMS submitted to SIM {iccid}.", await _api("POST", f"/v1/sims/{iccid}/sms", json=body))


@write_tool(destructive=True, idempotent=True)
async def cancel_sim_sms(iccid: Iccid, sms_id: int) -> dict[str, Any]:
    """Cancel a pending mobile-terminated SMS."""
    await _api("DELETE", f"/v1/sims/{iccid}/sms/{sms_id}")
    return _ok(f"SMS {sms_id} for SIM {iccid} cancelled.")


# --------------------------------------------------------------------------
# Write tools: orders, top ups and extensions (these cost money)
# --------------------------------------------------------------------------


@write_tool(destructive=False)
async def create_order(
    products: Annotated[list[OrderProduct], Field(min_length=1)],
    ctx: Context,
    delivery_address: DeliveryAddress | None = None,
    customer_reference: str | None = None,
    confirm: Confirm = False,
) -> dict[str, Any]:
    """Order additional 1NCE products (SIMs). This creates a billable order."""
    summary = ", ".join(f"{p.quantity} x product {p.productId}" for p in products)
    body: dict[str, Any] = {"products": [p.model_dump() for p in products]}
    if delivery_address:
        body["delivery_address"] = delivery_address.model_dump(exclude_none=True)
    if customer_reference:
        body["customer_reference"] = customer_reference
    shipping = f", delivery address {body['delivery_address']}" if "delivery_address" in body else ""
    reference = f", reference {customer_reference!r}" if customer_reference else ""
    await _confirm(ctx, f"Place a billable order: {summary}{shipping}{reference}?", confirm)
    return _ok("Order created.", await _api("POST", "/v1/orders", json=body))


@write_tool(destructive=False)
async def top_up_sim(
    iccid: Iccid,
    ctx: Context,
    payment_method: TopUpPaymentMethod | None = None,
    confirm: Confirm = False,
) -> dict[str, Any]:
    """Top up the data and SMS volume of one SIM. This creates a billable order."""
    await _confirm(ctx, f"Create a billable top up order for SIM {iccid} using {_payment(payment_method)}?", confirm)
    response = await _api("POST", f"/v1/sims/{iccid}/topup", params={"payment_method": payment_method})
    return _ok(f"Top up ordered for SIM {iccid}.", response)


@write_tool(destructive=False)
async def top_up_sims(
    iccids: Annotated[list[Iccid], Field(min_length=1, max_length=1000)],
    ctx: Context,
    payment_method: TopUpPaymentMethod | None = None,
    confirm: Confirm = False,
) -> dict[str, Any]:
    """Top up several SIMs at once. This creates a billable bulk order."""
    await _confirm(
        ctx,
        f"Create a billable top up order for {len(iccids)} SIM(s) using {_payment(payment_method)}: "
        f"{_list_iccids(iccids)}?",
        confirm,
    )
    response = await _api("POST", "/v1/sims/topup", params={"payment_method": payment_method}, json=iccids)
    return _ok(f"Top up ordered for {len(iccids)} SIM(s).", response)


@write_tool(destructive=False, idempotent=True)
async def set_auto_top_up(
    iccids: Annotated[list[Iccid], Field(min_length=1, max_length=1000)],
    enabled: bool,
    ctx: Context,
    confirm: Confirm = False,
) -> dict[str, Any]:
    """Enable or disable automatic top up for SIMs. Enabling can lead to future charges."""
    if enabled:
        await _confirm(
            ctx, f"Enable automatic (billable) top up for {len(iccids)} SIM(s): {_list_iccids(iccids)}?", confirm
        )
    response = await _api("POST", "/v1/sims/autoTopup", json={"enabled": enabled, "iccids": iccids})
    return _ok(f"Auto top up {'enabled' if enabled else 'disabled'} for {len(iccids)} SIM(s).", response)


@write_tool(destructive=False)
async def extend_sims(
    iccids: Annotated[list[Iccid], Field(min_length=1, max_length=1000)],
    ctx: Context,
    product_id: Annotated[int | None, Field(description="Optionally switch to this product while extending.")] = None,
    payment_method: ExtensionPaymentMethod | None = None,
    confirm: Confirm = False,
) -> dict[str, Any]:
    """Extend the lifetime of SIMs. This creates a billable order."""
    await _confirm(
        ctx,
        f"Create a billable extension order for {len(iccids)} SIM(s) using {_payment(payment_method)}"
        f"{f', switching to product {product_id}' if product_id is not None else ''}: {_list_iccids(iccids)}?",
        confirm,
    )
    body: dict[str, Any] = {"iccids": iccids}
    if product_id is not None:
        body["productId"] = product_id
    response = await _api("POST", "/v1/sims/extension", params={"payment_method": payment_method}, json=body)
    return _ok(f"Extension ordered for {len(iccids)} SIM(s).", response)


# --------------------------------------------------------------------------
# Resources and prompts
# --------------------------------------------------------------------------


async def products_resource() -> Any:
    """All available 1NCE products."""
    return await _api("GET", "/v1/products")


async def sim_status_resource(iccid: str) -> Any:
    """Current connection status of one SIM."""
    return await _api("GET", f"/v1/sims/{iccid}/status")


def check_sim_status_prompt(iccid: str) -> str:
    """Check whether a SIM is active, how much data it has used and when its quota expires."""
    return (
        f"Use get_sim_overview for SIM {iccid}. Tell me whether it is enabled and online, "
        "how much data and SMS volume remain, and when the quota expires."
    )


def order_status_prompt(order_number: int) -> str:
    """Check the status of an order."""
    return (
        f"Use get_order_by_number for order #{order_number}. Tell me when it was placed, "
        "which products were ordered and its current status."
    )


def diagnose_offline_sim_prompt(iccid: str) -> str:
    """Walk through diagnosing a SIM that does not connect."""
    return (
        f"SIM {iccid} does not seem to connect. Diagnose it step by step using read-only tools: "
        "1) get_sim_overview: is the SIM enabled, and is quota left and not expired? "
        "2) get_sim_connectivity_info: is it attached to a network? "
        "3) get_sim_events (newest first): any recent detach or error events? "
        "Summarise the most likely cause. Only suggest reset_sim_connectivity if the SIM is "
        "enabled and has quota, and ask me before running it."
    )


# --------------------------------------------------------------------------
# Server factory
# --------------------------------------------------------------------------


def write_tools_enabled() -> bool:
    return os.environ.get("ONCE_ENABLE_WRITE_TOOLS", "").strip().lower() in {"1", "true", "yes", "on"}


def create_server(enable_write: bool | None = None) -> FastMCP:
    """Build the MCP server. Write tools are registered only when enabled."""
    if enable_write is None:
        enable_write = write_tools_enabled()
    server = FastMCP(
        "1NCE IoT Platform MCP",
        instructions=INSTRUCTIONS,
        version=__version__,
        lifespan=_lifespan,
    )
    for fn, hints in _READ_TOOLS:
        server.tool(fn, annotations=hints)
    if enable_write:
        for fn, hints in _WRITE_TOOLS:
            server.tool(fn, annotations=hints)
    else:
        log.info("Write tools are disabled. Set ONCE_ENABLE_WRITE_TOOLS=true to enable them.")

    server.resource("resource://1nce/products", mime_type="application/json")(products_resource)
    server.resource("resource://1nce/sims/{iccid}/status", mime_type="application/json")(sim_status_resource)
    server.prompt()(check_sim_status_prompt)
    server.prompt()(order_status_prompt)
    server.prompt()(diagnose_offline_sim_prompt)
    return server


mcp = create_server()


LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def check_http_bind(host: str, allow_unauthenticated: bool) -> None:
    """Refuse to expose the account-wide credentials on the network by accident."""
    if host not in LOOPBACK_HOSTS and not allow_unauthenticated:
        raise SystemExit(
            f"Refusing to bind to {host}: the HTTP transport has no built-in authentication and the server "
            "holds account-wide 1NCE credentials. Bind to 127.0.0.1 and put an authenticating reverse proxy "
            "in front, or pass --allow-unauthenticated if the network path is already protected."
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="1NCE IoT Platform MCP server")
    parser.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    parser.add_argument("--host", default="127.0.0.1", help="HTTP host (default: loopback only)")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--allow-unauthenticated",
        action="store_true",
        help="Allow binding the HTTP transport to a non-loopback host without authentication",
    )
    parser.add_argument("--enable-write-tools", action="store_true", help="Same as ONCE_ENABLE_WRITE_TOOLS=true")
    args = parser.parse_args()

    if args.transport == "http":
        check_http_bind(args.host, args.allow_unauthenticated)
    server = create_server(True if args.enable_write_tools else None)
    if args.transport == "http":
        server.run(transport="http", host=args.host, port=args.port)
    else:
        server.run()


if __name__ == "__main__":
    main()
