# Login and MFA: what they mean for development

This document is for the project owner, who has not built a token login or MFA before. It
explains the member login of the cloud front: how it works, what the app must do, what an
administrator does, and what it costs in vendor lock. Status 2026-12-10: the stack has the user
pool, the login pages and the API checks. The app has no login code yet (phase 1c, not
started).

Values in this document are placeholders. The real IDs come from the stack outputs
(`aws cloudformation describe-stacks --stack-name roman-sky`): `UserPoolId`, `UserPoolClientId`,
`LoginDomain`, `ApiUrl`.

## 1. The parts

| Part | What it is | Where |
|---|---|---|
| User pool | Cognito's list of member accounts: e-mail, password, TOTP device, groups. Invite only. | `UserPool` in `infra/template.yaml` |
| Hosted login pages | Cognito's own web pages for sign-in, password change and MFA. The app never shows a password field. | `UserPoolDomain` (classic hosted pages) |
| App client | The app's registration in the pool: allowed redirect URLs, OAuth code flow, no client secret (a browser cannot keep one). | `UserPoolClient` |
| Groups | `members`, `trusted`, `admins`. A group is a claim in the token. | `MembersGroup`, `TrustedGroup`, `AdminsGroup` |
| JWT authorizer | API Gateway checks every `/api/jobs` request: valid signature, issuer = this pool, audience = this app client, not expired. | `HttpApi` → `Auth` |
| API Lambda | Reads the groups from the checked token and applies the member rules and limits. | `src/roman_pipeline/cloud/api.py` |

## 2. The login, step by step

```
 Browser (app)                 Cognito hosted pages                 Job API
 ─────────────                 ────────────────────                 ───────
 1. "Sign in" → redirect ────► 2. e-mail + password
                               3. TOTP: QR code at the first login,
                                  then the 6-digit code
 5. callback URL ?code=… ◄──── 4. redirect back with a one-time code
 6. POST /oauth2/token (code + PKCE verifier) ───► tokens (ID, access, refresh)
 7. GET /api/jobs  Authorization: Bearer <access token> ──────────► 8. JWT authorizer checks it
                                                                    9. Lambda: groups → rules
```

- **Code flow with PKCE.** In step 1 the app makes a random secret (the "verifier") and sends
  only its hash. In step 6 it sends the verifier itself. A stolen code from step 5 is useless
  without the verifier. This replaces the client secret that a browser app cannot keep.
- **The callback URL must match exactly** one of the app client's URLs (scheme, host, port,
  path, trailing slash). If it does not match, Cognito shows an error page (`redirect_mismatch`)
  and the login stops at step 1.
- **MFA is required** (`MfaConfiguration: ON`, TOTP only, no SMS). Verified on 2026-12-10 on a
  test pool: after the password, a member without a TOTP device goes to Cognito's
  `/mfa/register` page with a QR code. The app needs no code for MFA.

## 3. The three tokens

| Token | Lifetime here | What it is for | Who reads it |
|---|---|---|---|
| ID token | 1 hour | Who the member is (e-mail, `sub`, groups). For the app's display only. | The app |
| Access token | 1 hour | Permission to call the API. Sent as `Authorization: Bearer …`. | The API (JWT authorizer) |
| Refresh token | 30 days | Gets new ID and access tokens without a new login. | Cognito only |

- A token is a signed JSON document (JWT). Anyone can read its content; nobody can change it
  without breaking the signature. Do not put secrets into token claims.
- `sub` is the member's permanent ID. The job table stores jobs by `sub`, not by e-mail.
- The groups are in the claim `cognito:groups`. A change of groups takes effect at the next
  token refresh (at most 1 hour).
- The app keeps the tokens in `sessionStorage` (section 4). So a member signs in (password + TOTP
  code) once per browser tab session: closing the tab ends it. Within the tab, the refresh token
  renews the other two tokens for up to 30 days. A new tab soon after a sign-in may not ask
  again while Cognito's own login-session cookie is valid (assumption: about 1 hour; check it).
- Refresh-token rotation is **off** (the template sets no `RefreshTokenRotation`): a refresh
  token stays the same for its 30 days, so two open tabs can refresh at the same time safely.

## 4. What the app must do, and must not do

Must do (phase 1c):

1. Start the login: redirect to the hosted pages with `response_type=code`, the client ID, the
   callback URL, `scope=openid email`, a `state` value and the PKCE challenge.
2. Handle the callback: check `state`, exchange the code at `/oauth2/token` with the verifier.
   Then remove `?code=…&state=…` from the address bar (`history.replaceState`), so a reload does
   not send a used code again. The sky map keeps its view in the URL hash (`#ra=…&dec=…&fov=…`);
   the redirect loses it, so the app must carry it through the login (oidc-client-ts: in the
   state data) and restore it.
3. Keep the tokens in `sessionStorage` (decision for this project; memory alone would lose them
   at each page reload). Note: against a malicious script (XSS), `sessionStorage` is no safer
   than `localStorage`; it only ends with the tab. The protection against XSS is the site's
   Content-Security-Policy (`script-src 'self'`, no `unsafe-inline`, no `unsafe-eval`).
4. Send the access token on each API call. Renew it with the **refresh token** shortly before
   it expires (oidc-client-ts: `automaticSilentRenew` with a refresh token), never with a hidden
   iframe: Cognito's pages refuse framing, and the site CSP has no `frame-src`. On an HTTP 401
   from the API: refresh once, repeat the request once, then send the member to sign-in.
5. Sign out: delete the tokens, then redirect to the `/logout` page of the login domain, so the
   Cognito session cookie ends too.

Must not do:

- Never show a password or TOTP field of its own. Cognito's pages do that.
- Never decide permissions on the client. The app may hide a button for non-members, but the
  API decides (the JWT authorizer and the Lambda).
- Never send the ID token to the API instead of the access token.

Recommendation: use a standard OIDC library (for example `oidc-client-ts`) instead of the AWS
Amplify SDK. The flow above is plain OpenID Connect; a standard library keeps the app portable
(section 9).

## 5. Groups and job limits

The API reads the groups from the access token (`src/roman_pipeline/cloud/jobs.py`).

| Group | Can submit jobs | Limits | Other rights |
|---|---|---|---|
| (none) | No (403) | — | — |
| `members` | Yes | 50 jobs per day, 3 queued or running, 20 GB MAST budget per job, run time 10 min (skybox, composite) or 60 min (batch, export), exports up to 16,384 px per side, uploads up to 2 GB per job | Own jobs only |
| `trusted` | Yes | 500 per day, 10 queued or running, 100 GB budget, 6 h run time, exports up to 65,536 px per side, uploads up to 25 GB | Own jobs only |
| `admins` | Yes | As `trusted` | Can list and read every member's jobs (`?owner=`) |

`trusted` is the whitelist for higher limits; it gives no other right. Put a person in `admins`
only if they must see other members' jobs.

## 6. Administrator tasks (AWS CLI)

Set these once per shell (operator profile, never the worker key):

```sh
A="aws --profile roman --region us-east-1"
POOL=<UserPoolId output>
```

| Task | Command |
|---|---|
| Invite a member | `$A cognito-idp admin-create-user --user-pool-id $POOL --username member@example.org --user-attributes Name=email,Value=member@example.org Name=email_verified,Value=true` (Cognito e-mails a temporary password; the member sets a new password and the TOTP device at the first login) |
| Add to a group | `$A cognito-idp admin-add-user-to-group --user-pool-id $POOL --username member@example.org --group-name members` (or `trusted`, `admins`) |
| Remove from a group | `$A cognito-idp admin-remove-user-from-group --user-pool-id $POOL --username member@example.org --group-name trusted` |
| List members / a group | `$A cognito-idp list-users --user-pool-id $POOL` / `$A cognito-idp list-users-in-group --user-pool-id $POOL --group-name members` |
| Lost TOTP device | `$A cognito-idp admin-set-user-mfa-preference --user-pool-id $POOL --username member@example.org --software-token-mfa-settings Enabled=false,PreferredMfa=false`, then `admin-user-global-sign-out` (below). At the next login the member registers a new device. **Check this flow on a test user before the first real case** (not yet tested). |
| Sign out everywhere | `$A cognito-idp admin-user-global-sign-out --user-pool-id $POOL --username member@example.org` (ends the refresh tokens; access tokens stay valid until they expire, at most 1 hour) |
| Disable / enable | `$A cognito-idp admin-disable-user …` / `admin-enable-user …` (same arguments). A disabled member cannot sign in or refresh. |
| Delete | `$A cognito-idp admin-delete-user …` (the member's jobs stay in the table until they expire) |

The pool has deletion protection (`DeletionProtection: ACTIVE`): to delete the pool itself, an
operator must first switch it off. This protects all member accounts from a stack mistake.

## 7. What a member does

1. Gets an e-mail with a temporary password.
2. Installs an authenticator app on a phone (for example Aegis, 2FAS, Google Authenticator,
   Microsoft Authenticator, or a password manager with TOTP).
3. At the first login: sets a new password, scans the QR code, types one code to confirm.
4. Later: password and code at each new sign-in, in practice once per browser tab session.
5. Lost phone: asks the administrator for a reset (section 6). There is no self-service reset
   for the TOTP device. A forgotten password has a self-service reset by e-mail.

## 8. Trying it locally

1. Make a test user (section 6) with a real mailbox, or with `--message-action SUPPRESS` and
   `admin-set-user-password --permanent`. Put it in `members`.
2. The app's address must be one of the app client's callback URLs. **Today the stack allows
   only `http://localhost:5173/`; the Vite dev server runs on 5174 and the preview on 4174.**
   Phase 1c must add `http://localhost:5174/` and `http://localhost:4174/` (and the public site
   URL, once CloudFront is on) to the stack parameter `CallbackUrls`, then deploy the stack.
   - Open the app at `http://localhost:5174/` for a login test, not at `127.0.0.1`. Cognito
     accepts plain `http` callbacks only for `localhost` (assumption from Cognito's rules; check
     at the first test). Also, the PKCE verifier and `state` live in `sessionStorage`, which is
     per origin: a login started on `127.0.0.1` and returned to `localhost` cannot find them.
   - The same list is also the sign-out list: the template sets `LogoutURLs` to `CallbackUrls`,
     and the `/logout` redirect (`logout_uri` with `client_id`) must match one entry exactly.
3. A wrong callback URL gives Cognito's error page `redirect_mismatch` at once. A wrong
   client ID gives `invalid_client`. An expired access token gives HTTP 401 from the API. A
   member without a group gets HTTP 403 (`your account is not in the members group`).
4. The site's Content-Security-Policy (`SiteContentSecurityPolicy` in the template, equal to
   `skymap/app/csp.txt`; a test fails when they differ) must then allow in `connect-src`:
   the login domain (token endpoint), `https://cognito-idp.us-east-1.amazonaws.com` (OIDC
   discovery and the signing keys, if the library reads them; the alternative is to put the
   metadata in the app's config), and the S3 domain for presigned export downloads. The redirect
   to the hosted pages is a navigation; `connect-src` does not apply to it.
5. API calls from the dev server: the HTTP API has no CORS setting, and the public site calls
   `/api/*` on its own origin through CloudFront (no CORS needed). For dev and preview, the plan
   of the sky-map session is a Vite proxy route `/api` → the site address (`ApiUrl`; execute-api is off since 2026-12-11), so the app always
   calls same-origin `/api` and the stack needs no dev CORS origins.

## 9. Two different tokens: do not mix them

- **Cloud job API** (`/api/*`, AWS): Cognito login, one access token per member, rules by
  `sub` and groups. Member identity exists only here.
- **Local render API on the C240** (port 8770, LAN only): one shared secret in the header
  `X-RP-Token`, added by the sky-map dev and preview proxy. It knows no members. So the local
  `GET /renders` lists the whole server's renders; only the cloud API can give a per-member list
  (by `sub`), and only after it records who made which render.

## 10. Vendor lock (accepted by the owner on 2026-12-10)

- **Cannot be exported:** password hashes and TOTP secrets stay inside Cognito. A move to
  another login provider means that every member sets a new password and registers a new TOTP
  device. The member list (e-mails, groups) can be exported.
- **Stays portable:** the app side, if it uses the plain OIDC code flow with PKCE through a
  standard library, and the API side, which checks a standard JWT (issuer, audience, signature).
  Another OIDC provider then needs new URLs and a new client ID, not new code.
- **Avoid:** AWS-only SDK calls in the app (Amplify Auth, the Cognito `InitiateAuth` API with
  passwords in the app) where a standard OIDC library does the same. A library such as
  `oidc-client-ts` (Apache-2.0) is a choice, not a lock; the lock is only the Cognito user data.
- **Cost:** the pool is on the Essentials tier; the first 10,000 monthly active users are in the
  free tier (assumption from AWS pricing; check before the member count grows).

## 11. References

- `infra/template.yaml`: `UserPool`, `UserPoolClient`, `HttpApi` (authorizer), groups.
- `src/roman_pipeline/cloud/api.py` (groups → rules), `src/roman_pipeline/cloud/jobs.py` (limits).
- AWS: [Adding MFA to a user pool](https://docs.aws.amazon.com/cognito/latest/developerguide/user-pool-settings-mfa.html),
  [SetUserPoolMfaConfig](https://docs.aws.amazon.com/cognito-user-identity-pools/latest/APIReference/API_SetUserPoolMfaConfig.html).
