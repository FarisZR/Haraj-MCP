# Remote setup

Two small containers: this server, and OpenAI's tunnel client that connects ChatGPT to it.
Nothing has to be reachable from the internet, and there is no database.

One secret, `HARAJ_MCP_TOKEN`, protects the server. Whoever has it can act on your Haraj
account.

| Client | How it gets in |
|---|---|
| ChatGPT | Through the tunnel, which adds the token. ChatGPT is set to "No authentication" |
| Clients that let you set a header | `Authorization: Bearer <HARAJ_MCP_TOKEN>` |
| Clients that insist on OAuth | OAuth, where you paste the token on one page. Needs an HTTPS address |

## 1. Create the tunnel

In OpenAI's [tunnel settings](https://platform.openai.com/settings/organization/tunnels), create
a tunnel and attach your ChatGPT workspace to it. Then create an
[API key](https://platform.openai.com/settings/organization/api-keys) that is restricted to
Tunnels **Read** and **Use**.

## 2. Start

```bash
mkdir haraj-mcp && cd haraj-mcp
base=https://raw.githubusercontent.com/FarisZR/Haraj-MCP/main/deploy
curl -fsSO $base/compose.yaml && curl -fsS $base/.env.example -o .env && chmod 600 .env
```

Set `HARAJ_MCP_TOKEN` (from `openssl rand -hex 32`), `OPENAI_TUNNEL_ID` and `OPENAI_TUNNEL_KEY`
in `.env`. Then:

```bash
docker compose up -d --wait
docker compose exec haraj-mcp haraj-mcp login
```

The second command signs in to Haraj with your username or mobile number and password, or a
code by SMS. The password goes to Haraj and is not saved. The session renews itself; when it
ends one day, run the command again.

## 3. Connect ChatGPT

An admin or owner of the workspace must enable developer mode first. Then, in
[ChatGPT Plugins](https://chatgpt.com/plugins):

1. **+** → **Add custom MCP server** → **Connection: Tunnel**, and choose your tunnel.
2. Authentication: **No authentication**.
3. Keep ChatGPT's confirmation for write actions on.

**Do not share the plugin or the tunnel** with people who should not use your Haraj account. The
tunnel signs in for everyone who can reach it.

After updating this server, press **Refresh** on the connection, because ChatGPT caches tools.

## 4. Alerts for buyer messages

In a ChatGPT chat that runs in the cloud, or with your dot, say what to watch and what to do:

> When a buyer messages me on Haraj, read the conversation and suggest a reply. Ask me before
> sending anything. Also tell me if the Haraj session ends.

ChatGPT subscribes and the server then checks your inbox once a minute, for as long as someone
is subscribed. Messages that arrive while the server is down are sent when it is back. Nothing
is marked as read. The alerts go from this server straight to ChatGPT, not through the tunnel,
so it must be able to make outbound HTTPS connections.

OpenAI does not say whether ChatGPT offers alerts on a connection without authentication. If it
finds no events after a **Refresh**, connect it with OAuth as below. Workspace admins can also
restrict plugins and event-triggered tasks.

## Clients that need OAuth

Give the server an HTTPS address with the reverse proxy you already run. For Caddy:

```caddyfile
haraj.example.com {
    reverse_proxy 127.0.0.1:8000
}
```

In `.env`, set `HARAJ_MCP_PUBLIC_URL=https://haraj.example.com`. If Caddy runs on another
machine, set `HARAJ_MCP_BIND` to a private address of this one, for example its Tailscale IP, and
use that in the Caddyfile. Run `docker compose up -d`.

Then add `https://haraj.example.com/mcp` in the client, choose OAuth and leave client ID and secret
empty. A page opens: check which app is asking, and paste `HARAJ_MCP_TOKEN`.

This is OAuth for compatibility only. There are no users, permissions or expiry dates: a connected
client stays connected until you change `HARAJ_MCP_TOKEN`, which disconnects all of them. The
address is public, so the token is all that protects your account.

With an HTTPS address, "Check my Haraj sign-in" also gives you a link to sign in to Haraj in the
browser instead of the terminal. It works once and for 15 minutes.

## Clients that can send a header

```bash
claude mcp add --transport http haraj https://haraj.example.com/mcp \
  --header "Authorization: Bearer $HARAJ_MCP_TOKEN"
```

## Settings and updates

`HARAJ_MCP_READ_ONLY=1` removes every tool that changes something. Publishing, editing, closing
and sending otherwise need two calls: the first returns a preview and a one-time code. That
guarantees a preview was made and nothing else is sent, but the model passes the code on, so the
human check is the client's confirmation prompt.

```bash
docker compose pull && docker compose up -d
```

`latest` follows the `main` branch. Set `HARAJ_MCP_VERSION` in `.env` to pin another tag. The
volume `haraj-data` holds the Haraj session and the alert subscriptions.

## When something fails

| Symptom | Cause |
|---|---|
| `tunnel` is not healthy | See `docker compose logs tunnel`. Usually a wrong tunnel ID or key |
| The tunnel is missing in ChatGPT | It is not attached to this workspace, or you lack Tunnels **Use** |
| `401` in the logs of `tunnel` | `HARAJ_MCP_TOKEN` changed. Run `docker compose up -d` |
| "Not signed in to Haraj" | Repeat the `login` command |
| No alerts | See `docker compose logs haraj-mcp`. It names failed callbacks and failed checks |
| A result with `outcome: unknown` | Haraj never answered. Look at `my_listings` before retrying |
