# Development

```bash
python -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
```

The tests never reach Haraj: `tests/conftest.py` fails any request that is not to this
machine. They cover the listing and message contracts, confirmations, sign-in and renewal, photo
handling, events with signed callbacks, stdio, and the HTTP
transport with the MCP SDK's own OAuth client.

`.github/workflows/ci.yml` runs them on every push, then publishes
`ghcr.io/fariszr/haraj-mcp` for AMD64 and ARM64: `latest` from `main`, plus a tag per branch
(`branch-…`), commit (`sha-…`) and `v*` release.

## Layout

| Path | Contents |
|---|---|
| `haraj/` | Haraj clients: GraphQL, chat, photo upload. No MCP code. `public_http.py` guards requests to URLs from outside |
| `src/haraj_mcp/seller.py` | Listing and message tools |
| `src/haraj_mcp/tools.py` | The older read tools |
| `src/haraj_mcp/server.py` | Tool descriptions, toolsets, compact output |
| `src/haraj_mcp/http_app.py` | HTTP transport and the token check |
| `src/haraj_mcp/oauth.py` | OAuth for clients that will not connect without it |
| `src/haraj_mcp/auth.py` | Haraj session and renewal |
| `src/haraj_mcp/sign_in.py` | `haraj-mcp login` and the sign-in page |
| `src/haraj_mcp/events.py` | MCP Events: subscriptions and signed callbacks. Knows nothing about Haraj |
| `src/haraj_mcp/watch.py` | Finds new messages and notifications for the events |
| `src/haraj_mcp/confirm.py` | Previews and one-time codes |

## Tool design

Tool definitions sit in the model's context for the whole conversation, so each one has to
earn its place.

- **One tool per thing a seller wants to do**, not per Haraj operation. `create_listing`
  hides five API calls. `conversations` is both the inbox and one thread.
- **Toolsets.** 18 of 31 tools are on by default. Rarely useful ones are in `extras`.
- **Short definitions and results.** Generated schema noise is stripped, JSON is compact and
  lists return summaries. Details need a second call.
- **Reads and writes are separate tools**, so clients can ask for confirmation on exactly the
  writes. The older `notes` tool is the one exception.

| Tool list | Tools | Size, about |
|---|---|---|
| v0.5.0 | 21 | 4,000 tokens |
| Default now, with selling and messages | 18 | 3,900 tokens |
| `HARAJ_MCP_TOOLSETS=seller,messages` | 10 | 2,400 tokens |
| `HARAJ_MCP_TOOLSETS=all` | 31 | 5,400 tokens |

**Why there is no JavaScript layer ("code mode").** Replacing all tools with one that runs
code pays off for APIs with hundreds of operations, or when large results are piped between
calls. [Cloudflare](https://blog.cloudflare.com/code-mode-mcp/) did it for 2,500 endpoints.
Here it would save at most a few thousand tokens, and cost more than that:

- A single `execute` tool hides whether a call reads a listing or deletes one. Clients could
  no longer ask for confirmation per action, and OpenAI's
  [guidance](https://developers.openai.com/plugins/plan/tools) is to keep reads and writes apart.
- It means running model-written code next to a live Haraj session, with text from strangers
  in the same context. That needs a real sandbox.

Loading tools on demand and running code over them is better done by the harness, which can do
it across all servers at once. [Anthropic](https://www.anthropic.com/engineering/code-execution-with-mcp)
describes that approach. Small, well-separated tools work with it unchanged. Reconsider if this
server ever grows past roughly 50 tools.

## Access

One person runs this for one Haraj account, so there is one secret and no user management.
`oauth.py` does what [oauth-to-bearer-mcp-proxy](https://github.com/FarisZR/oauth-to-bearer-mcp-proxy)
does, without a second container: the OAuth steps are real, including PKCE, but the only question
asked is whether you know `HARAJ_MCP_TOKEN`. The page asks for it because the address is public and
anyone can register a client. Nothing is stored. Client ids and access tokens are signed with a key
derived from the token, so a new token ends them all.

## Events

`events.py` follows [OpenAI's page](https://developers.openai.com/plugins/build/mcp-events),
because ChatGPT is the client that uses it today. The official extension
([SEP-3415](https://modelcontextprotocol.io/seps/3415-events-extension)) is newer and differs in
two places. Where they conflict, ChatGPT's version is used:

- ChatGPT wants `webhook-id` to equal `eventId`. The SEP wants a separate id. The `eventId` here is
  unique per subscription, which satisfies the reason for both.
- A callback that fails verification gives error `-32015`. The SEP now says `-32027`.

The extension itself needs protocol 2026-07-28 and version 2 of the Python SDK. ChatGPT also accepts
events over `initialize`, which is what this server speaks, so it advertises `events` there and not
the extension's name. SDK 1.x cannot route unknown methods, so `EventsEndpoint` answers `events/*`
behind the token checks. Moving to SDK 2 would replace that class.
