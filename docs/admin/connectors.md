# Connectors

A connector sends activities into Fedisport for the people who link it, from a service
Fedisport can't reach by itself: a watch or bike computer maker's platform, say, that
only talks to one registered application. The connector is that application; it passes
each activity to the server of the person it belongs to.

Fedisport itself knows no such service. It speaks the small protocol below, so anyone
can run a connector for any service, and each server's admin decides which connectors to
trust.

## Adding one

Admin → Connectors → **Add a connector**, with the descriptor address its operator gives
you. Fedisport reads the descriptor and shows the connector's key fingerprint: compare it
with what the operator tells you. From then on, the connector shows up in everyone's
Settings under **Connected services**.

- **Turn off** stops new links and deliveries, and keeps the links.
- **Remove** disconnects everyone. The connector is told to let go of each of them.
  Activities already received stay.

Only add connectors run by someone you trust: what a connector sends becomes people's
activities, and the connector learns when they're active. It never learns their handle,
email or anything else from Fedisport: links are random tokens.

## What people see

In Settings, each connector offered has a **Connect** button with two choices made up
front: who sees new activities (followers, everyone or only them) and what others see
(map and photos, the map only, the photos only). New activities then come in by
themselves, are shared that way, and are announced to followers like an upload. Each
can be changed afterwards. Activities show "via" the connector, with the device that
recorded them when it's known.

**Disconnect** ends the link and tells the connector. Deleting the account does the
same.

## The protocol (version 1)

Every request between a server and a connector is signed with HTTP Signatures
(draft-cavage-12, `rsa-sha256`, over `(request-target) host date digest`), as in the
fediverse. The server signs with its instance key (`https://<server>/actor#main-key`); the
connector with the key in its descriptor. Requests more than five minutes off are
refused.

### The descriptor

`GET <descriptor URL>` returns:

```json
{
  "type": "fedisport-connector",
  "version": 1,
  "source": "example",
  "name": "Example Sync",
  "key_id": "https://bridge.example/connectors/example#key",
  "public_key_pem": "-----BEGIN PUBLIC KEY-----\n…",
  "link_url": "https://bridge.example/connectors/example/link",
  "unlink_url": "https://bridge.example/connectors/example/unlink"
}
```

`source` is a short name (`a-z`, `0-9`, `-`) used in the server's URLs. The key is RSA,
2048 bits or more. All addresses are https.

### Linking

1. The person presses **Connect**. The server keeps a pending link with a random token
   and sends the browser to `link_url?ticket=<ticket>`.
2. The ticket is `base64url(payload) "." base64url(signature)`: an RSA-SHA256
   (PKCS#1 v1.5) signature by the server's instance key over the first part. The
   payload:

    ```json
    {"site": "https://fedisport.example", "key_id": "https://fedisport.example/actor#main-key",
     "connector": "<descriptor URL>", "link": "<token>",
     "return": "https://fedisport.example/settings?connector=example#connectors",
     "exp": 1767225600}
    ```

    The connector fetches `key_id` (the server's instance actor) for the public key,
    checks the signature, the expiry (ten minutes) and that `connector` is its own
    descriptor. It may also check `site` against a list of servers it serves.
3. The connector does its own sign-in with the service, then reports the link active,
   and sends the browser to `return`.

A link not reported within an hour is forgotten.

### Link state: connector → server

`POST https://<server>/connectors/<source>/links/<token>`

```json
{"state": "active"}
{"state": "paused", "reason": "Sharing is turned off in your account there"}
{"state": "ended", "reason": "You disconnected Fedisport at the service"}
```

`200 {"state": …}` when done (repeats are harmless). `404` unknown token, `410` the link
has ended and can't come back (the person connects again for a new one). The person is
notified when a link they had pauses or ends; `reason` is shown to them.

### Deliveries: connector → server

`POST https://<server>/connectors/<source>/activities`

```json
{
  "link": "<token>",
  "id": "<the activity's id at the service>",
  "file": {"name": "ride.fit", "data": "<base64>"},
  "summary": {
    "sport": "ride",
    "title": "Morning ride",
    "notes": "…",
    "start": "2026-12-27T08:00:00Z",
    "duration_s": 3600,
    "distance_m": 30000,
    "device": "Edge 840"
  }
}
```

- `file` is the original recording (FIT, GPX or TCX). Send it whenever there is one:
  routes, laps and charts come from it. Heart rate is kept only if the person agreed
  to it here.
- Without a file (an activity typed in at the service), `summary.start` and
  `summary.duration_s` are required, and a manual entry is made.
- `sport` is one of Fedisport's: `run`, `ride`, `swim`, `walk`, `hike`, `ski`
  (cross-country), `alpine_ski` (resort, snowboard, touring), `strength`, `yoga`,
  `other`. Anything else is ignored and the file decides.
- Every summary field is optional with a file. `title` beats the file's name.

Answers: `200 {"status": "accepted"}`, or `{"status": "duplicate"}` when that `id` (or
that exact file) came before: safe to send again. `404` unknown link, `409` the link is
pending or paused, `410` it has ended (stop sending), `413` too large, `422` something in
the request is wrong (`{"error": …}` says what), `401` the signature didn't hold. Retry
on anything else.

### Unlinking: server → connector

`POST <unlink_url>`, signed with the server's instance key:

```json
{"site": "https://fedisport.example", "link": "<token>"}
```

Sent when the person disconnects, deletes their account, or the admin removes the
connector, and retried for about three days. The connector lets go at the service's end and forgets the token. It answers 2xx, also
for a token it doesn't know.
