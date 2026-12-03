# 1NCE IoT Platform MCP Server

A [Model Context Protocol](https://modelcontextprotocol.io) (MCP) server that lets AI agents manage 1NCE IoT connectivity: SIMs, quotas, usage, SMS, orders and products. It wraps the 1NCE Management API (`https://api.1nce.com/management-api`, OpenAPI files in [`spec/`](spec/)).

## Features

- **Full SIM lifecycle**: details, status, connectivity info, quotas, usage, events, SMS, limits, top ups, extensions, transfers.
- **Read-only by default.** Write tools are not even registered unless you opt in with `ONCE_ENABLE_WRITE_TOOLS=true` or the `--enable-write-tools` flag.
- **Approval for anything that costs money or affects many SIMs.** Orders, top ups, extensions, transfers, global limits and disabling a SIM ask the user first (MCP elicitation, or an explicit `confirm=true` fallback).
- **Tool annotations** (`readOnlyHint`, `destructiveHint`, `idempotentHint`) so clients can apply their own permission rules.
- **Typed inputs.** ICCIDs, dates, statuses and order payloads are validated before any request is sent.
- **Context-friendly output.** Paginated list tools return `{items, page, page_size, has_more, next_page}` (taken from the API's `X-Total-Pages` header when present) and all list tools accept a `fields` filter. `get_all_products` is not paginated. `get_sim_overview` replaces four separate calls.
- **Robust HTTP layer.** OAuth token cached until shortly before expiry, one automatic re-auth on 401, retries with backoff on 429 and 5xx for GET, PUT and DELETE (never for POST writes, which have no idempotency key), readable error messages.
- **Transports**: stdio (default) and Streamable HTTP.

## Install

Requires Python 3.11+.

```bash
git clone https://github.com/1NCE-GmbH/1nce-mcp-server.git
cd 1nce-mcp-server
pip install -e .
```

Create API credentials in the 1NCE portal and export them:

```bash
export ONCE_CLIENT_ID="your_client_id"
export ONCE_CLIENT_SECRET="your_client_secret"
# optional, the server is read-only unless you opt in to write tools:
# export ONCE_ENABLE_WRITE_TOOLS=true
```

## Run

```bash
1nce-mcp-server                              # stdio
1nce-mcp-server --transport http --port 8000 # Streamable HTTP on 127.0.0.1
python 1nce_mcp.py                           # same as above, from a checkout
fastmcp run 1nce_mcp.py                      # via the FastMCP CLI
```

### Client configuration

Most MCP clients (Claude Desktop, Kiro, Cursor) accept this form:

```json
{
  "mcpServers": {
    "1nce": {
      "command": "1nce-mcp-server",
      "env": {
        "ONCE_CLIENT_ID": "your_client_id",
        "ONCE_CLIENT_SECRET": "your_client_secret",
        "ONCE_ENABLE_WRITE_TOOLS": "false"
      }
    }
  }
}
```

### Environment variables

| Variable | Required | Description |
|---|---|---|
| `ONCE_CLIENT_ID`, `ONCE_CLIENT_SECRET` | yes | API credentials (OAuth client credentials) |
| `ONCE_ENABLE_WRITE_TOOLS` | no | `true` registers the write tools (same as `--enable-write-tools`). Default: off |
| `ONCE_API_URL` | no | Override the API base URL |

## Tools

### Read-only (always available)

| Tool | Endpoint |
|---|---|
| `get_sim_overview` | details + status + data quota + SMS quota in one call |
| `get_all_sims`, `get_sim_details`, `get_sim_status` | `GET /v1/sims`, `/v1/sims/{iccid}`, `.../status` |
| `get_sim_connectivity_info` | `GET /v1/sims/{iccid}/connectivity_info` |
| `get_sim_data_quota`, `get_sim_sms_quota` | `GET .../quota/data`, `.../quota/sms` |
| `get_sim_usage`, `get_sim_events` | `GET .../usage`, `.../events` |
| `list_sim_sms`, `get_sim_sms` | `GET .../sms`, `.../sms/{id}` |
| `get_global_limits`, `get_selectable_limits` | `GET /v1/sims/limits`, `/v1/sims/{service}/limits` |
| `get_all_products` | `GET /v1/products` |
| `get_all_orders`, `get_order_by_number` | `GET /v1/orders`, `/v1/orders/{n}` |

### Write (need `ONCE_ENABLE_WRITE_TOOLS=true`)

| Tool | Approval | Endpoint |
|---|---|---|
| `update_sim` | when disabling | `PUT /v1/sims/{iccid}` |
| `update_sims_bulk` | always | `POST /v1/sims` |
| `reset_sim_connectivity` | no | `POST .../reset` |
| `send_sms_to_sim`, `cancel_sim_sms` | no | `POST .../sms`, `DELETE .../sms/{id}` |
| `set_global_limits` | always | `POST /v1/sims/limits` |
| `create_order` | always | `POST /v1/orders` |
| `top_up_sim`, `top_up_sims` | always | `POST .../topup`, `/v1/sims/topup` |
| `set_auto_top_up` | when enabling | `POST /v1/sims/autoTopup` |
| `extend_sims` | always | `POST /v1/sims/extension` |
| `transfer_sims` | always | `POST /v1/sims/simTransfer` |

### Resources and prompts

- Resources: `resource://1nce/products`, `resource://1nce/sims/{iccid}/status`
- Prompts: `check_sim_status_prompt`, `order_status_prompt`, `diagnose_offline_sim_prompt`

### How approval works

Tools that need approval first ask the user through MCP elicitation. If the client does not support it, the tool fails with a message telling the model to ask the user and call again with `confirm=true`. Agents must set `confirm=true` only after the user approved that exact action. Clients that apply their own per-tool permissions should also use the tool annotations.

## Example

```python
import asyncio
from fastmcp import Client


async def main():
    async with Client("1nce_mcp.py") as client:
        overview = await client.call_tool("get_sim_overview", {"iccid": "8988280666000000000"})
        print(overview.data)


asyncio.run(main())
```

## Development

```bash
pip install -e ".[dev]"
ruff check . && ruff format --check .
pytest
```

Tests mock the 1NCE API with `respx` and drive the server through the FastMCP in-memory client. `tests/test_tools.py::test_every_api_call_exists_in_spec` checks that every endpoint the server calls exists in `spec/*.json`, so updating the spec files shows drift immediately.

Layout: `src/onece_mcp/client.py` (HTTP, auth, retries), `models.py` (typed inputs), `server.py` (tools, resources, prompts, CLI). `1nce_mcp.py` is a thin entry point for `fastmcp run`.

## Security

See [SECURITY.md](SECURITY.md). In short: credentials are account-wide, write tools are opt-in, and the HTTP transport has no built-in authentication. It binds to loopback and refuses other hosts unless you pass `--allow-unauthenticated`; use an authenticating proxy for remote access.

## Migrating from 1.x

- `update_sim_status` is now `update_sim`; `status` is optional (the current status is kept).
- Paginated list tools return `{items, page, ...}` instead of a bare list.
- `get_sim_usage` dates are optional.
- Write tools are off unless `ONCE_ENABLE_WRITE_TOOLS=true`.
- Spec files moved to `spec/`.

## License

MIT, see [LICENSE](LICENSE).
