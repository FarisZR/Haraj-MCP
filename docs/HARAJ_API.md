# How the seller tools talk to Haraj

Haraj has no public API. The operations below were read from the code Haraj ships to
every visitor: the web client, cross-checked against the Android app. This file says
where each one comes from and how far it has been verified.

**No seller write has been run against a real account yet.** Do the
[first live check](#first-live-check) before relying on them.

## Status

| Tool | Haraj operation | Evidence |
|---|---|---|
| `my_listings` | GraphQL `posts(authorUsername)`, `posts(id)`, `user(id)` | `posts` **observed live** on public listings. The username lookup needs a signed-in check |
| `listing_options` | `ListCities`, `ListNeighborhoods`, `tagSuggest` | **Observed live** |
| `create_listing`, preview | `validatePost`, `userRoles` (both queries) | **Observed live** without an account: argument names, types and car values accepted, short text rejected |
| `create_listing`, publish | `submitPost` | Web + Android code |
| `edit_listing` | `editPost` | Web + Android code |
| `close_listing` | `deletePost` | Web code |
| `bump_listing` | `updatePost` | Web code |
| `upload_listing_photo` | `POST …/release/upload`, field `images[]` | Web code |
| `conversations`, `send_message`, `mark_conversation_read` | REST `api-chat.haraj.com.sa/chat/` | Web + Android code |
| `haraj-mcp login`, sign-in page | `login` | Web code. **Observed live** with a made-up account: refused as expected |
| Sign-in by SMS code | `resetPassword`, then `login` with the code | Web code |
| Session renewal | `refreshAccessToken` | Web + Android code |
| Alert `message.received` | The same inbox as `conversations` | Web + Android code |
| Alert `notification.received` | `notes` | As the `notes` tool |
| `notes` and the other older tools | See [AGENT_GUIDE.md](AGENT_GUIDE.md) | Captured by the original author |

"Observed live" means unauthenticated, read-only calls made on 2026-12-24.

## What to know about each operation

- **No "sold" state.** Neither client has one. Closing a sale means deleting the listing
  with a reason of at least 10 characters. The site then offers a survey ("sold on
  Haraj / elsewhere / not sold"). This server puts the outcome in the reason and does not
  answer the survey.
- **Deleting blocks posting.** The delete dialog says a new listing cannot be published
  for 6 hours afterwards. The preview says so too.
- **`submitPost` can succeed and still complain.** An id with a message means the listing
  exists but has a condition, for example "verify your identity through Absher". The tool
  returns `created_with_warning`.
- **An empty HTTP 200** is how Haraj answers a query its schema does not accept.
- **Location** is ids plus coordinates. The tool looks both up, so they always agree.
- **Mileage** is in thousands of kilometres, 1-300.
- **Pasted text.** The posting form reports whether the text was pasted. The server
  reports honestly that all of it was (`didCopyPaste: true`, `countTypedChars: 0`).
- **`Haraj-Browser-Signals`** is a header with browser details that the website adds, apparently for
  bot detection. The server does not send or imitate it. If Haraj starts requiring it, calls
  will fail with an error instead of being disguised.
- **reCAPTCHA.** `submitPost` has an optional `recaptchaToken`. The web form does not fill
  it, and neither does this server.
- **Real estate and jobs** are left out. They need licence or registration fields.
- **Photos** are re-encoded to JPEG before upload, which removes EXIF and GPS data.

## Haraj session

Haraj has no OAuth. Signing in returns an access token (about 10 days) and a refresh token.
`haraj-mcp login` and the sign-in page send what the website's own form sends, with no captcha
involved, and keep the two tokens. The password is not stored.

- **SMS code.** The site has no separate "sign in by code". It uses its forgotten-password step:
  `resetPassword` sends the SMS, and the code then works in place of the password. The site
  offers to set a new password afterwards. Whether the old password keeps working was not
  tested, so prefer the password if you know it.
- **Nafath** is not implemented. Accounts that only use it can copy the two cookies.
- **Renewal.** The website calls `refreshAccessToken` with the refresh token, and the server does
  the same when less than a day is left. When the refresh token itself ends you sign in again.

Two things are unknown until someone tries it with a real account: how long the refresh
token lasts, and whether using it invalidates the old one. The Android app does not even
ask for a new one, which suggests it stays valid. The server saves a new one if it gets one.

## Private messages and monitoring

Reading the inbox, reading a conversation, replying and marking as read are implemented.
Reading does not mark anything as read.

Alerts come from reading the inbox once a minute while someone is subscribed. Haraj's site uses a
websocket, `wss://api-chat.haraj.com.sa/chat/ws`, which would be faster. Reading the inbox was
chosen because it also finds what arrived while the server was down, and because it is the same
call `conversations` makes. If a minute turns out to be too slow, the websocket can be added in
`watch.py` as a signal to look right away.

Two details follow from what the code does not reveal. In a conversation's first change after
subscribing, the unread count decides what is new, so a message you read on your phone within
that minute gives no alert. And notifications have no id, so they are told apart by their text.

## Terms and account risk

From Haraj's usage agreement and rules, read on 2026-12-24 (not legal advice; part of the
Arabic text was only searched by keyword):

- I found no clause that names bots or APIs. The agreement does forbid unlawful means of
  access or of collecting data, letting others use your account, and having several accounts.
- Haraj may suspend an account without notice.
- Sellers pledge to pay a 1% commission within 10 days of a sale, describe items truthfully
  and use photos of the actual item. `create_listing` requires accepting this.

This is an unofficial client, so there is some risk to the account. Use it for your own
listings, at a human pace.

## Android app examined

| | |
|---|---|
| Package | `com.haraj.app` 4.13.15, version code 1162, min SDK 28, target SDK 36 |
| Obtained | 2026-12-24 from APKPure with EFF `apkeep` 1.1.0. Google Play needs a Google sign-in, which was not used |
| XAPK SHA-256 | `f60fb62d4132be4c2bb115050c2bf521e0ba8914a9cc5dc9599ed22e39bef566` |
| Base APK SHA-256 | `866b82c55e9d551ee4c27a1226946bc055cad4bb46b641203ac8aad51a11f386` |
| `config.arm64_v8a` SHA-256 | `460f49182a27e2ce65c562ce0bdd62a012b58d49bcb8292de664a7437cb0df69` |
| Signer SHA-256 | `d631811c18dfdd0e73223093ac2d31e002aac24378d03dead919417d7e115af2` |

It is the genuine app, despite coming from a mirror. `apksigner` verifies both files, and the
signer equals the one Haraj publishes at
[assetlinks.json](https://haraj.com.sa/.well-known/assetlinks.json). Google Play's source
stamp also verifies. The app was decompiled with JADX and never installed or run. Neither the
APK nor any decompiled code is in this repository.

## First live check

With your own account, in this order. Stop at the first surprise.

1. Sign in, then `check_auth`, `my_listings` and `my_listings(post_id)`.
2. `conversations`, then one conversation.
3. `create_listing` without a code. This is a preview and publishes nothing.
4. `edit_listing` on an existing listing: change the price by 1 SAR, then change it back.
5. `upload_listing_photo`, then publish a real item you want to sell.
6. `send_message` to someone who expects it.
7. Subscribe to `message.received` and have someone write to you.
8. `close_listing` when that item sells.
