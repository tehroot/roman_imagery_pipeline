# Live preview on the public site: EC2 relay (design, not built)

Status: design for review, 2026-12-11. The owner chose an EC2 relay at the smallest cost
over Cloudflare Tunnel (no third party decrypts the traffic; the login check runs in our
code before the tunnel; one narrow home firewall rule). Nothing here is built yet.

## 1. Goal and limits

A signed-in member sees the same Roman imagery while flying the sky as on the local site:
the dynamic HiPS tiles of the local coadds (`/hips/...`), which the map loads for each view.
The C240 crops the binned cells; the GPU daemon on big-dumb resamples, stretches and encodes
each tile (WebP). Rendered tiles are stored on the C240 and served from disk next time. The public site already has the static catalog
(`data/catalog/`) and the job path (`/api/jobs`).

Scope (owner, 2026-12-11): the live path carries the tiles only. The render buttons
("render view", "render skycell": `/skybox`, GPU on big-dumb) use the job path
(`/api/jobs`, results in S3); they do not go through the relay.

Fixed conditions (owner decisions):

- No user connects to a home host. The home network accepts no inbound connection.
  The C240 opens the only connection, outbound, to the relay.
- All members with a Cognito login use the live path (invite only, MFA); `trusted` gets
  higher limits. To revisit after the first weeks.
- Smallest cost.

## 2. Request path

```
browser ──HTTPS──> CloudFront /live/* ──HTTPS──> relay (EC2, us-east-1)
                                                   │ Caddy (TLS) -> live-gate (auth, routes, limits)
                                                   │
                         WireGuard (the C240 opens it, outbound UDP)
                                                   │
                                        C240: home-gate (routes, limits, X-RP-Token)
                                                   │
                                        local API 127.0.0.1:8770 (unchanged)
```

Each layer stops a request on its own:

| Layer | Stops |
|---|---|
| CloudFront signed cookies (trusted key group) on `/live/*` | every request without a valid session cookie, also cache hits, at the edge |
| Relay security group | every TCP connection to 443 that does not come from CloudFront (managed prefix list `com.amazonaws.global.cloudfront.origin-facing`) |
| live-gate on the relay | a missing or wrong CloudFront secret header; an invalid session; a route outside the allowlist; a user over the limits |
| WireGuard | every packet that is not from the one relay peer; the C240 firewall accepts only the home-gate port on `wg0` and routes nothing from `wg0` into the LAB |
| home-gate on the C240 | a route outside the allowlist, a user over the limits, a missing relay signature. It adds `X-RP-Token`; the token never leaves the C240 |

A compromised relay can therefore act only as a member at member limits, on the allowed
routes. It cannot reach other LAB hosts or other C240 ports.

## 3. Login for image requests

The sky map loads tiles as plain image requests, which cannot carry an `Authorization`
header. Therefore the live path uses cookies:

1. The app (signed in with Cognito) calls `POST /live/session` with the Cognito ID token
   in `Authorization`. This one behaviour does not need signed cookies.
2. live-gate checks the token: signature against the user pool keys, expiry, audience,
   group `members` (tier from `trusted`/`admins`, as in `cloud/api.py`).
3. live-gate answers with:
   - CloudFront signed cookies for `/live/*`, expiry = the token expiry (at most 1 h);
   - its own session cookie `rp_live` (HMAC: user sub, tier, expiry), which CloudFront
     forwards to the relay but leaves out of the cache key.
4. The app renews the session before expiry, as it renews the Cognito token.

The CloudFront signing private key lives only on the relay (SSM SecureString); its public
key is in a CloudFront key group in the template.

## 4. Routes

Only these routes pass (live-gate and home-gate both enforce the list):

| Public path | Local route | Rules |
|---|---|---|
| `POST /live/session` | (relay only) | Cognito token check, section 3 |
| `GET /live/health` | `GET /health` (status word only) | also answers "offline" when the tunnel is down |
| `GET /live/hips` | `GET /hips` | layer list |
| `GET /live/hips/{layer}/properties`, `.../Moc.fits`, `.../Norder{o}/Dir{d}/Npix{n}.webp` | same | cached at CloudFront (section 5) |

Everything else gives 404 at the relay: `/skybox`, `/jobs`, `/renders`, `/files`,
`/downloads`, `/batch`, `/export`, `/composite`, `/jwst/*`. Renders use the job path
(`/api/jobs`, S3), not the tunnel.

## 5. Tile cache

Tiles of the dynamic layers change only when the local data changes. The app adds the
catalog's `data_version` (from `data/catalog/manifest.json`) as a query parameter; the
cache key is the path plus that parameter. New data gives new URLs; old tiles expire.
TTL: 1 day default. Signed cookies still apply on a cache hit, so a cached tile is not
public.

## 6. Limits

Proposed defaults (to tune after the first week):

| Limit (per user, tile requests that reach the relay) | Member | Trusted |
|---|---|---|
| Burst (bucket size: tiles at once) | 60 | 120 |
| Sustained (bucket refill) | 20 tiles/s | 40 tiles/s |
| Data source | local coadds only (the tile route never downloads) | same |

A token bucket per user: a full screen is about 30 tiles, so a member gets two full
screens at once, then 20 tiles/s. CloudFront cache hits never reach the relay and do not
count. A request over the limit waits at the relay up to 2 s for a token, then gets 429
(the map would leave a blank tile until the next view change).

Global limits:

- Tile renders (measured 2026-12-11, 200 new tiles): about 2.5 tiles/s in total, latency
  2–9 s; C240 CPU 2–3 % busy. The limit is the GPU daemon on big-dumb: one global lock
  serialises every tile, with the WebP encode inside the lock. Section 12 has the fix;
  the live path needs it first. Tile sizes: median 13–33 KB.
- Upload: `tc` token bucket at 20 Mbit/s on `wg0` of the C240 (home uplink about
  35 Mbit/s; at least 15 Mbit/s stay free).
- Until the daemon fix, one member at the full rate fills the renderer; the limiter then
  queues requests. Tiles already rendered come from disk and do not use the renderer.

## 7. Components

### AWS (new stack `roman-live`, `infra/live.yaml`)

- VPC with one public subnet and an internet gateway (no NAT gateway; no cost).
- EC2 `t4g.nano` (arm64) as a Spot instance (owner decision 2026-12-11): persistent Spot
  request, interruption behaviour `stop`, maximum price = the on-demand price. After an
  interruption the same instance starts again when capacity returns, with its disk, keys,
  certificate and Elastic IP; the C240 reconnects by itself. While it is stopped, the app
  shows "preview offline" and offers the job path. 8 GB gp3 encrypted, IMDSv2 only, no SSH
  key. Admin through SSM Session Manager. Automatic security updates.
- Elastic IP (stable address for the home firewall rule and the DNS record).
- Security group: TCP 443 from the CloudFront origin-facing prefix list; TCP 80 from
  anywhere (ACME HTTP-01 challenges only; Caddy answers nothing else); UDP 51820 from
  anywhere (the home address is not static; WireGuard does not answer unauthenticated
  packets).
- Instance role: SSM core, read of the relay's SSM parameters, CloudWatch Logs.
- SSM SecureString parameters: CloudFront secret header value, relay-to-home HMAC key,
  session cookie key, CloudFront signing private key.
- Alarm: status check failed or instance stopped -> a mail to the existing alarm topic
  (automatic recovery is not available for Spot instances).

### AWS (stack `roman-sky`, changes)

- Origin `live`: the relay hostname, HTTPS only, custom header with the secret value.
- Behaviours: `/live/session` (no cache, forwards `Authorization`), `/live/hips/*`
  (signed cookies, cache key path + `v`), `/live/*` (signed cookies, no cache, forwards
  the `rp_live` cookie and the body).
- A CloudFront key group with the relay's public key.
- CSP: unchanged (`/live/*` is same-origin).

### DNS

One A record for the relay origin name at Cloudflare, DNS only (not proxied). The name
is only in `deploy/local.env` (public repo rule). Assume it is known; section 2 does not
depend on its secrecy.

### Relay software

- WireGuard `wg0` with one peer (the C240).
- Caddy: TLS with a Let's Encrypt certificate (HTTP-01), reverse proxy to live-gate on
  127.0.0.1.
- live-gate: a small Python ASGI service from this repo (`rp live-gate`), sections 3, 4
  and 6.

### C240

- WireGuard client (`PersistentKeepalive`), started by systemd.
- nftables: on `wg0` accept only TCP to the home-gate port from the relay's tunnel
  address; drop all forwarding from `wg0`.
- home-gate: `rp home-gate`, own service user and sandbox like the other units; checks the
  relay signature, the routes and the limits; forwards to the local API with `X-RP-Token`.
- `tc` 20 Mbit/s on `wg0`.

### Home firewall (OPNsense; owner approval and a changelog entry)

- LAB: the C240 -> the relay Elastic IP, UDP 51820. Nothing else.

## 8. Cost (list prices, us-east-1, checked with the pricing API on 2026-12-11)

| Item | Month |
|---|---|
| EC2 t4g.nano Spot ($0.0015–0.0024/h by zone on 2026-12-11; on demand $0.0042/h) | about $1.10–1.75 |
| Public IPv4 / Elastic IP ($0.005/h) | about $3.65 |
| gp3 8 GB ($0.08/GB-month) | about $0.64 |
| CloudFront from an EC2 origin, WireGuard inbound | no charge for origin fetches and inbound data |
| Relay -> home (requests only, a few KB each) | cents |
| **Total** | **about $5.40–6.00** (on demand: about $7.40) |

Spot (chosen): an interruption stops the live path until the instance returns. The IPv4
address and the disk are charged also while the instance is stopped. The stack picks the
cheapest zone with a low interruption rate (AWS Spot Instance Advisor) at build time.

## 9. Phases

1. Stack `roman-live`, relay, tunnel, `/live/health` only; home firewall rule.
2. Session cookies, the tile routes and the limits; the CloudFront behaviours.
3. App (sky-map session): session call after login, `./live/hips` for the dynamic layers
   when signed in, "preview offline" when the relay or the tunnel is down.

Each phase: tests, a reviewed change set, the owner's go before each AWS deploy and the
firewall change.

## 10. To verify during the build

- `wireguard-tools` on Amazon Linux 2023 arm64 (else Debian 12 arm64 with the SSM agent).
- The t4g.nano interruption rate per zone (Spot Instance Advisor), and the `stop` behaviour
  with a launch template in CloudFormation.
- The security group weight of the CloudFront prefix list against the rule quota.
- CloudFront signed cookies with a key group on a path behaviour, and the cookie scope.

## 11. Decisions for the owner

Decided 2026-12-11: EC2 relay, Spot with `stop`; tiles only (renders use the job path);
all members (revisit later).

Open:

1. The limits in section 6.
2. The home firewall rule in section 7 (the C240 -> the relay Elastic IP, UDP 51820).

## 12. Tile render throughput (prerequisite)

Measured 2026-12-11 on the C240 against the local API, `core` layer, orders 12–13, new tiles:

| Client concurrency | Throughput | Latency median | C240 CPU busy |
|---|---|---|---|
| 12 | 2.6 tiles/s | 2.05 s | 2 % |
| 32 | 2.5 tiles/s | 8.85 s | 3 % |

Cause: `gpu_render_daemon.py` holds one `LOCK` for the whole tile (GPU resample, stretch,
copy to the host and the WebP encode, `method=4`), and it uses one of the two GPUs. About
4 MB go to the daemon per tile (per-pixel `xi`/`eta` as float32 plus the crops); the links
are 1–10 Gbit/s, so the network is not the limit at this rate.

Fix, in this order, with a measurement after each step:

1. Encode the WebP outside the lock (Pillow releases the GIL; big-dumb has 64 threads).
2. Several GPU workers: a small pool with one CUDA stream each, instead of one lock.
3. Optional: a second daemon on GPU 1, and the C240 spreads tiles over both.
4. Raise the C240 limits (`_TILE_SEM` 8, `_TILE_THREADS` 12) to match.
5. Optional: send the tile geometry instead of per-pixel `xi`/`eta` (about 2 MB less per tile).
6. Optional: pre-render the tiles of all local data in the background, so most views come
   from disk.
