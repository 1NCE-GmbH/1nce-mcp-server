# Security

## Credentials

The server authenticates with one 1NCE API user (`ONCE_CLIENT_ID` / `ONCE_CLIENT_SECRET`). Anyone who can call the server acts with that user's permissions on the whole account.

- Create a dedicated API user for the MCP server and keep the credentials out of source control.
- Run read-only (the default) unless you need write access. `ONCE_ENABLE_WRITE_TOOLS=true` adds tools that place billable orders, disable SIMs, transfer SIMs and change account-wide limits.
- Configure your MCP client to require approval for tools whose annotations are not `readOnlyHint`.
- Tokens are cached in memory only. Credentials and tokens are never logged.

## HTTP transport

`--transport http` has no built-in authentication and binds to `127.0.0.1` by default. If you expose it beyond loopback, put it behind a reverse proxy or gateway that authenticates callers and uses TLS.

## Reporting a vulnerability

Please report security issues privately to info@1nce.com instead of opening a public issue.
