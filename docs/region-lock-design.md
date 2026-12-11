# Region lock for public compute and downloads (design, not built)

Status, 2026-12-11 (evening): partly built. The distribution is on the CloudFront flat-rate Pro plan (the plan
attached its own web ACL). Built: the CloudFront rules by `infra/waf_rules.py` (in Count mode first), the
Cognito web ACL (stack parameter RegionLockMode), the circuit breaker level 1 (requests alarm and budget at
80 USD), and the default execute-api address switched off (instead of the secret header of 3.3). Open:
Block mode after one day of Count, downloads through CloudFront (3.4).

Original status: design for review, 2026-12-11. The owner plans public access to compute (cloud jobs)
and downloads, and wants every place on the list below blocked as far as network controls
allow. Nothing here is built yet. Not legal advice.

## 1. Block list (owner decision 2026-12-11)

| Group | Codes |
|---|---|
| US "foreign adversaries", 15 CFR 791.4(a) (text checked 2026-12-11 on the Cornell LII copy; last amendment listed there: 89 FR 96893, Dec. 6, 2024): China incl. Hong Kong and Macau, Cuba, Iran, North Korea, Russia, the Maduro regime (Venezuela) | CN, HK, MO, CU, IR, KP, RU, VE |
| Comprehensive OFAC sanctions regions | UA-43 Crimea, UA-40 Sevastopol, UA-14 Donetsk, UA-09 Luhansk |
| Owner additions | BY Belarus; UA-23 Zaporizhzhia, UA-65 Kherson |

Confirmed by the owner on 2026-12-11.

Known effects: IP location is approximate. Whole oblasts are blocked, so the Ukrainian-held
parts of Donetsk, Zaporizhzhia and Kherson are blocked too. Travellers and people on VPNs in
the blocked places are blocked; people in other places on a VPN that exits in a blocked place
are blocked. The 791.4 list can change: check it before each review of this list.

## 2. What is locked where

| Surface | Today | With this design |
|---|---|---|
| Site, static catalog, CDS tiles (CloudFront) | open | country + region block (WAF on the distribution) |
| `/api/*` (jobs, `/api/me`) | Cognito JWT | + country + region block, anonymizer block, rate limit per IP, country check in the Lambda |
| Default `execute-api` address of the HTTP API | reachable directly (bypasses CloudFront and WAF) | refused: the Lambda requires a secret header that only CloudFront adds |
| Downloads of member results | presigned S3 URLs (direct to S3, no CloudFront, no WAF) | CloudFront signed URLs on `/members/*`; S3 reachable only through CloudFront; presigned access removed |
| Sign-in and sign-up pages (Cognito login domain, its own CloudFront) | open | country + region block (regional WAF web ACL on the user pool) |
| Later: `/live/*` (live tiles, docs/live-preview-design.md) | not built | same rules as `/api/*` |

Anonymizers (commercial VPNs, Tor, open proxies, hosting/cloud ranges) are blocked on `/api/*`
and the downloads only (owner decision). The site, the catalog and the sign-in pages stay
reachable through a VPN.

## 3. Components

### 3.1 WAF web ACL on the CloudFront distribution (scope CLOUDFRONT, us-east-1)

Rules in order:

1. `BlockCountries`: GeoMatch on the 9 country codes -> Block.
2. `LabelUkraine`: GeoMatch UA -> Count (adds the region label
   `awswaf:clientip:geo:region:UA-<code>`).
3. `BlockRegions`: LabelMatch on UA-43, UA-40, UA-14, UA-09, UA-23, UA-65 -> Block. (AWS WAF
   cannot match a region with a geo match rule alone; a geo rule labels, a label rule blocks.)
4. `IpReputation`: AWS managed rule group `AWSManagedRulesAmazonIpReputationList`, scoped to
   `/api/*` and `/members/*`.
5. `Anonymizers`: AWS managed rule group `AWSManagedRulesAnonymousIpList` (VPN, Tor, proxies,
   hosting providers), scoped to `/api/*` and `/members/*`.
6. `ApiRate`: rate-based rule on `/api/*`, counted separately for each client IP (start: 300
   requests per 5 minutes per IP; an IP above it gets 429 until its rate falls). It is abuse
   control for allowed places only: requests from blocked places stop at rules 1–3 and never
   reach it or the API. Jobs keep their own per-account limits.

A blocked request gets a short 403 page: "This service is not available in your region."

### 3.2 WAF web ACL on the Cognito user pool (scope REGIONAL, us-east-1)

Rules 1–3 of 3.1. The pool is on the Essentials plan, which supports AWS WAF on the managed
login pages. For managed login, Cognito sends WAF the headers only, not the body; geo rules
use the client IP, so this is enough. One web ACL per user pool; association through the WAF
API (`AssociateWebACL`).

### 3.3 API: country from CloudFront, and no direct path

- A new origin request policy for `/api/*`: the viewer headers the API needs (no `Host`, which
  API Gateway refuses) plus `CloudFront-Viewer-Country` and `CloudFront-Viewer-Country-Region`.
- An origin custom header with a secret value (SSM SecureString, rotated with the keys). The
  Lambda refuses every request without it (403): this closes the default `execute-api` address.
  HTTP APIs cannot have their own WAF.
- On job submit the Lambda refuses a blocked country or region (403 with the same message) and
  stores the country in the job item. This still holds if a WAF rule is wrong.

### 3.4 Downloads through CloudFront

- New behaviour `/members/*` -> the data bucket (OAC), trusted key group required (CloudFront
  signed URLs), WAF rules of 3.1 apply.
- The API Lambda signs a URL per result file (canned policy, 1 h) with a private key from SSM;
  the public key is in a CloudFront key group (the live-preview design uses the same kind).
- The API role loses `s3:GetObject` on `members/*`, so the old presigned links stop working.

## 4. What this does not stop

- Residential proxies and private VPNs: the anonymizer list catches commercial VPNs, Tor and
  cloud servers, not traffic through ordinary home connections. Only document KYC (an ID check
  by a vendor) stops a determined person.
- The data itself: Roman data is public at MAST for everyone. The lock protects this site's
  compute, bandwidth and downloads.

## 5. Cost

| Option | Month |
|---|---|
| Pay as you go: CloudFront web ACL $5 + 6 rules $6; Cognito web ACL $5 + 3 rules $3; requests $0.60 per million | about $19 + requests |
| CloudFront flat-rate plans (Free $0 / Pro $15; no overage charges) | do not fit, see below |

Chosen (owner, 2026-12-11): pay as you go, with the cost guards in 5.1. The flat-rate plans
would remove overage charges, but this distribution needs features that Free and Pro do not
have (AWS flat-rate plan page, read 2026-12-11): custom cache, origin request and response
headers policies (the CSP and noindex headers; the country headers of 3.3) need Business
($200/month); Origin Shield (CDS tiles) needs Premium; Pro allows 10 cache behaviours, and this
design needs 10 or more. Free allows 5 WAF rules, Pro 25.

### 5.1 Cost guards (the owner does not want surprise bills)

Pay as you go bills every request, also blocked ones: about $1 per million at CloudFront
(above the always-free 10 million per month) plus $0.60 per million at WAF. A flood of 100
million requests would cost about $160. Guards:

1. Rate rule per IP (3.1 rule 6): stops a single source before API Gateway and Lambda charges.
2. Circuit breaker (new): a CloudWatch alarm on the distribution's `Requests` metric (one-minute
   data, near real time) above a threshold starts a small Lambda that sets a WAF rule
   `Emergency` to block everything except the owner's admin path (or disables the
   distribution). A mail goes to the alarm topic; the owner turns it off. This acts in minutes;
   billing data lags by hours.
3. Budget backstop: the existing budget (60 USD) gets an action at a hard limit that starts the
   same Lambda. AWS Cost Anomaly Detection (free) mails unusual spend.
4. Compute and downloads stay behind a login with per-account limits; S3 is reachable only
   through CloudFront (3.4).

## 6. Phases

1. WAF on the distribution (rules 1–3 first in Count mode for one day, then Block), plus the
   Cognito web ACL. Check with a VPN exit in a blocked and in an allowed country.
2. API: origin request policy with the country headers, the secret origin header, the
   country check on submit.
3. Downloads through CloudFront signed URLs; remove presigned access.
4. Anonymizer and IP reputation rules and the rate rule on `/api/*` and `/members/*`
   (Count for one day, then Block).

Each phase: tests, a reviewed change set, the owner's go before the deploy.

## 7. Decisions for the owner

Decided 2026-12-11: the block list in section 1.

Decided 2026-12-11: pay as you go with the cost guards in 5.1; the rate rule (300 requests
per 5 minutes per IP).

Open:

1. The circuit-breaker threshold in 5.1 (proposal: 200,000 requests in 15 minutes, about 220/s;
   a member panning the map makes up to about 20 requests/s, so about 10 heavy users at once) and the budget hard limit (proposal: 100 USD).
