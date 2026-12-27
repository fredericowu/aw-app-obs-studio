# YouTube broadcast lifecycle (OAuth)

## Why

OBS ingesting into a stream key does not make anything visible. YouTube shows a
stream as live only when a **broadcast bound to that key is in the `live`
state**. Before this feature nothing created, bound or transitioned a broadcast,
so a healthy `sending` stream ingested into the void and someone had to press Go
Live in Studio (card 4435bf3b).

`obs_studio_app/youtube_api.py` does it with the YouTube Data API v3:

1. refresh token -> access token (Google token endpoint);
2. `liveStreams.list(mine)`: the stream whose ingest key equals this stream's key;
3. `liveBroadcasts.list(mine)`: reuse the broadcast bound to it (or the pinned
   `youtube_broadcast_id`), else `liveBroadcasts.insert`;
4. `liveBroadcasts.bind`; wait until `streamStatus=active` (YouTube sees the
   ingest), then `transition` to `live` (via `testing` when the broadcast has
   stream monitoring on; created broadcasts have it off);
5. the broadcast id is written back to the registry's `youtube_broadcast_id`.

It runs from `obs_start` (real ingest only, in the background, never fails the
start) and after every monitor auto-restart. Idempotent: a broadcast that is
already bound and live is left alone. A `complete`/`revoked` one is never reused.

## One-time owner steps (an agent cannot do these)

1. Google Cloud Console: create or pick a project owned by the channel's Google account.
2. APIs & Services > Library: enable **YouTube Data API v3**.
3. APIs & Services > OAuth consent screen: set it up, then **Publish app ->
   In production**. A client left in *Testing* has refresh tokens that expire
   after **7 days**, which would silently bring this problem back.
4. Credentials > Create credentials > **OAuth client ID** (Desktop app is
   simplest). Note the client id and client secret.
5. Consent once as the channel owner (pick the right channel/brand account) for
   the scope `https://www.googleapis.com/auth/youtube` (offline access, so a
   refresh token is issued; e.g. OAuth Playground with your own client, or a
   one-off local consent script) and keep the **refresh token**.
6. Store two secrets in Apps > Secrets (default names below; override per stream, see
   "Choosing the secret names"):
   - `youtube_oauth_client`: JSON `{"client_id":"...","client_secret":"..."}`
     (Google's downloaded `client_secret.json` also works), or `client_id:client_secret`.
   - `youtube_oauth_refresh_token`: the refresh token.
7. Let this app read them unattended: add `agent:obs-studio` to each secret's
   `auto_approve_for` (and to the stream key secrets', which the app already reads).

Until both secrets exist, the app does nothing new: `obs_start` reports
`"youtube": "needs_oauth"` and `obs_verify` reports `youtube.status = needs_oauth`
(never ok by default).

## Choosing the secret names

The two names above are the defaults. A stream can point at other secrets (names only,
never values) so every credential stays in aw-secrets and is named in the stream's config:

```
obs_stream_update stream=<id> youtube_oauth_client_secret=<name> youtube_oauth_refresh_secret=<name>
```

Also accepted by `obs_stream_add` and `obs-studio streams add --youtube-oauth-client-secret ...
--youtube-oauth-refresh-secret ...`, and shown by `obs_stream_list`. Unset (or `""` to clear) means
the defaults, so existing streams behave exactly as before. Each name must exist in aw-secrets
(`obs_start` reports `needs_oauth` otherwise) and carry `agent:obs-studio` in `auto_approve_for`.
Edits are refused while the stream runs, like the other secret names.

## Privacy

Created broadcasts are **private** unless the stream sets `youtube_privacy` to
`unlisted` or `public` (`obs_stream_update stream=... youtube_privacy=public`).
Going public is outward-facing: set it only on the owner's explicit go.

## Verify layer

`obs_verify.youtube`: with credentials, `liveBroadcasts.lifeCycleStatus` plus the
bound stream's `streamStatus` / `healthStatus` (`source: api`); a broadcast the
API reports as not live makes `ok` false. Without credentials the watch-page
scraper is used and flagged `oauth: needs_oauth`; if it cannot tell, the status
is `needs_oauth`. A refused refresh token (expired, revoked) is also `needs_oauth`.
The last ensure outcome is in `obs_verify.youtube_lifecycle` (stored in
`data/obs-studio/youtube_lifecycle.json`, no secret in it).

## Never

Keys, tokens, client secret and `cdn.ingestionInfo` are never logged, returned,
or stored by this app; errors carry an HTTP status and Google's reason code only.
