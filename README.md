# haraj-mcp 

[![M8ven Live Monitored](https://m8ven.ai/badge/mcp/bibo242-haraj-mcp-try47z)](https://m8ven.ai/mcp/bibo242-haraj-mcp-try47z)

An [MCP](https://modelcontextprotocol.io) server for [haraj.com.sa](https://haraj.com.sa), the
largest classifieds marketplace in Saudi Arabia. An AI assistant can use it to search listings
and to run your own seller account: publish, edit and close listings, and answer buyers.

It runs locally over stdio (Claude Desktop, Claude Code, Cursor) or in Docker for ChatGPT and other
remote clients.

> **Unofficial, and partly unproven.** Haraj has no public API. The seller and message tools
> follow what Haraj's own web and Android clients send and are tested against fakes, but no
> listing or message has been sent to a real account with them yet. See
> [docs/HARAJ_API.md](docs/HARAJ_API.md) for the status of each tool, account risk and a safe
> first check.

## Tools

18 tools are on by default. Choose with `HARAJ_MCP_TOOLSETS` (comma-separated, or `all`).

| Toolset | Tools |
|---|---|
| `seller` | `my_listings`, `listing_options`, `upload_listing_photo`, `create_listing`, `edit_listing`, `close_listing`, `bump_listing` |
| `messages` | `conversations`, `send_message`, `mark_conversation_read` |
| `market` | `search`, `fetch_feed`, `get_post_details`, `comments`, `user`, `post_contact`, `notes`, `check_auth` |
| `extras` (off) | `promoted_posts`, `related_tags`, `sellers_list`, `post_like_info`, `is_following_tag`, `is_following_user`, `follow_user`, `search_suggest`, `trending_keywords`, `locker_shipment_offer`, `outgoing_buy_requests`, `user_mention_suggestions`, `live_streams` |

**Nothing is published by accident.** `create_listing`, `edit_listing`, `close_listing` and
`send_message` first return a preview with a one-time code. Only a second call with the same
content and that code goes through. Writes are never retried automatically, so a network
problem cannot publish twice. `HARAJ_MCP_READ_ONLY=1` removes every tool that changes something.

**Closing a listing deletes it.** Haraj has no "sold" state, and says you cannot publish a new
listing for 6 hours after deleting one.

## Install

```bash
git clone https://github.com/FarisZR/Haraj-MCP && cd Haraj-MCP
pip install -e .
haraj-mcp login
```

`login` asks for your Haraj username or mobile number and your password. Leave the password
empty to get a code by SMS instead. It goes straight to Haraj and is not saved. The session is
kept in `~/.local/state/haraj-mcp/session.json`, which only you can read, and renews itself.
When it ends one day, the assistant says so and you sign in again.

Haraj accounts that only use Nafath can set `HARAJ_JWT` and `HARAJ_REFRESH_TOKEN` in `.env`
instead, copied from the cookies `accessToken` and `refreshToken` of a signed-in browser.

## Connect a local client

```bash
claude mcp add haraj -- haraj-mcp
```

Claude Desktop, Cursor and others:

```json
{
  "mcpServers": {
    "haraj": {
      "command": "haraj-mcp"
    }
  }
}
```

## Connect ChatGPT or another remote client

Follow **[docs/REMOTE_SETUP.md](docs/REMOTE_SETUP.md)**. The image is
`ghcr.io/fariszr/haraj-mcp`. ChatGPT connects through OpenAI's tunnel, so nothing has to be public.
For clients that insist on OAuth, the server has a small built-in version: you paste one token.

## Alerts for new messages

ChatGPT, including dots, can wait for a buyer to write and then act. The remote server offers
three [MCP Events](https://developers.openai.com/plugins/build/mcp-events):

| Event | Sent when |
|---|---|
| `message.received` | Someone sends you a private message. Can be limited to one conversation |
| `notification.received` | Something new is under the bell icon, such as a comment on a listing |
| `session.ended` | Haraj signed the server out, so the other alerts have stopped |

Ask for it in words: *"When a buyer messages me on Haraj, read the conversation and draft a
reply for me to approve."* Alerts arrive within about a minute. They need the remote setup;
the local stdio server cannot send them.

## Settings

| Variable | Purpose |
|---|---|
| `HARAJ_SESSION_FILE` | Where the session is saved. Treat it like a password |
| `HARAJ_JWT`, `HARAJ_REFRESH_TOKEN` | Tokens from a browser, instead of `haraj-mcp login` |
| `HARAJ_MCP_ENV` | Path of a `.env` file with the settings above |
| `HARAJ_MCP_POLL_SECONDS` | How often to look for new messages while someone is subscribed. Default 60, at least 15 |
| `HARAJ_MCP_TOOLSETS` | Default `seller,messages,market` |
| `HARAJ_MCP_READ_ONLY` | `1` hides every tool that changes something |
| `HARAJ_MCP_IMAGE_DIR` | Folder `upload_listing_photo(path=…)` may read. Off by default |
| `HARAJ_MCP_LOG_LEVEL` | Default `INFO` |
| `HARAJ_MCP_TRANSPORT` | `stdio` (default) or `http`, same as `--transport` |
| `HARAJ_MCP_HOST`, `HARAJ_MCP_PORT` | HTTP address, default `127.0.0.1:8000` |
| `HARAJ_MCP_TOKEN` | Secret that protects the HTTP server, at least 32 characters |
| `HARAJ_MCP_PUBLIC_URL` | HTTPS address of the server. Turns on OAuth and the Haraj sign-in page |
| `HARAJ_MCP_NO_AUTH` | `1` runs HTTP without a token, on a loopback address only |

## More

- [docs/AGENT_GUIDE.md](docs/AGENT_GUIDE.md): when to use which tool, with example workflows
- [docs/HARAJ_API.md](docs/HARAJ_API.md): where the Haraj contracts come from, and account risk
- [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md): tests, code layout, and why the tools look as they do

## Compact results

For `fetch_feed`, `promoted_posts`, and `search`, pass `full=True` to get the entire `Post` object instead of a compact summary. The compact summary has these keys:
```json
{
  "id": 185926519,
  "title": "...",
  "price_sar": 650.0,
  "price_display": "650 SAR",
  "url": "https://haraj.com.sa/...",
  "city": "الشرقيه",
  "geo_city": "الدمام",
  "post_date": 1785729404,
  "has_image": true,
  "image_count": 3,
  "thumb_urls": [
    "https://mimg6cdn.haraj.com.sa/.../a.jpg",
    "https://mimg6cdn.haraj.com.sa/.../b.jpg",
    "https://mimg6cdn.haraj.com.sa/.../c.jpg"
  ],
  "tags": ["شاشات", "..."],
  "has_price": true
}
```

The compact result includes up to **3 image URLs** (`thumb_urls`). Pass any of those URLs to your vision tool to view the post's photos. For posts with more than 3 images, the rest are in the full Post object (`full=True`) or in `get_post_details(post_id)` — `image_count` tells you the total.

## What changed in v0.6.0

- New seller and message tools, an HTTP transport and a Docker image.
- `haraj-mcp login` and a sign-in page replace copying tokens. The session renews itself.
- Alerts for new messages and notifications through MCP Events.
- **13 rarely used tools are off by default.** Set `HARAJ_MCP_TOOLSETS=all` to get them back.
- `get_post_details` now returns the requested post. It used to return only similar posts, about
  29 KB of them; `full=true` adds those.
- Failed calls are now marked as MCP tool errors, and results are compact JSON.
- `follow_user` is no longer retried. It is a toggle, so a retry could undo it.

## What changed in v0.2.0

v0.1.0 had 4 tools (`search_haraj`, `get_post`, `list_regions`, `check_auth`) that I had hallucinated from the live GraphQL schema — many of the supported filters were never used by the real site.

v0.2.0 replaces them with **21 tools** that mirror the actual operations haraj.com.sa uses. Captured from a real browser session on 2026-08-17 (219 requests, 173 GraphQL POSTs). The key fixes:

- `search` no longer has hallucinated filters (`carExtraInfo`, `priceRange`, `userLocation`, `notTag`, `authorUsername`); only the variables the live site actually sends (`search`, `cities`, `city`, `tag`, `tags`, `page`, `limit`, `onlyWithImage`, `onlyWithVideo`, `hideShowRooms`, `orderByPostId`, `duringDate`, `near`)
- `searchSuggest` preserves the live wire's typo `initalChars` (the server requires it)
- The `version` URL param bumped to `2026-08-11 22` (was `2026-08-03 15`)
- Added `sec-ch-ua-platform-version` header (sent on every live call)
- `ViewOptions` has `mustLoginToView` (only present on `posts` op)
- New `live_streams` tool for the non-GraphQL `livestream.haraj.com.sa` endpoint
- `get_post_details` now uses the proper `similarPosts(id:)` endpoint (not the ID-as-keyword hack)

## What changed in v0.3.0

Compact post results now include up to **3 image URLs** (`thumb_urls`) plus an `image_count` field. The agent can pass any of those URLs to its vision tool to view the post's photos. For posts with more than 3 images, the rest are available via `full=True` (entire Post object) or `get_post_details(post_id)`. The cap of 3 keeps the listing response small (a typical photo is 200-500 KB; 3 URLs ≈ 1-2 KB of metadata).

## What changed in v0.4.0

Every tool now declares all four MCP tool-annotation hints (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`) as explicit booleans, so hosts can reason about and warn on tool behaviour (and OpenAI's directory accepts the server). Read-only tools are marked `readOnlyHint=true`; `notes` and `follow_user` are marked as mutating, and `check_auth` is marked local-only (`openWorldHint=false`). Added an MIT `LICENSE` file.

## What changed in v0.5.0

Every tool parameter now carries a human-readable description in its JSON schema (via `Annotated[..., Field(description=...)]`), taking schema description coverage from 0% to 100% across all 52 parameters. This raises the Glama TDQS score for tools that were previously penalized for bare parameter schemas.

## License

MIT — see [`LICENSE`](LICENSE).

