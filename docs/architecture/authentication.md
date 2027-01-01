# Authentication Flow (SaaS Deployment)

OpenHands uses Keycloak for identity management in the SaaS deployment. The authentication flow involves multiple services:

```mermaid
sequenceDiagram
    autonumber
    participant User as User (Browser)
    participant App as App Server
    participant KC as Keycloak
    participant IdP as Identity Provider<br/>(GitHub, Google, etc.)
    participant DB as User Database

    Note over User,DB: OAuth 2.0 / OIDC Authentication Flow

    User->>App: Access OpenHands
    App->>User: Redirect to Keycloak
    User->>KC: Login request
    KC->>User: Show login options
    User->>KC: Select provider (e.g., GitHub)
    KC->>IdP: OAuth redirect
    User->>IdP: Authenticate
    IdP-->>KC: OAuth callback + tokens
    Note over KC: Create/update user session
    KC-->>User: Redirect with auth code
    User->>App: Auth code
    App->>KC: Exchange code for tokens
    KC-->>App: Access token + Refresh token
    Note over App: Create signed JWT cookie
    App->>DB: Store/update user record
    App-->>User: Set keycloak_auth cookie

    Note over User,DB: Subsequent Requests

    User->>App: Request with cookie
    Note over App: Verify JWT signature
    App->>KC: Validate token (if needed)
    KC-->>App: Token valid
    Note over App: Extract user context
    App-->>User: Authorized response
```

### Authentication Components

| Component | Purpose | Location |
|-----------|---------|----------|
| **Keycloak** | Identity provider, SSO, token management | External service |
| **UserAuth** | Abstract auth interface | `openhands/server/user_auth/user_auth.py` |
| **SaasUserAuth** | Keycloak implementation | `server/auth/saas_user_auth.py` |
| **JWT Service** | Token signing/verification | `openhands/app_server/services/jwt_service.py` |
| **Auth Routes** | Login/logout endpoints | `server/routes/auth.py` |

### Token Flow

1. **Keycloak Access Token**: Short-lived token for API access
2. **Keycloak Refresh Token**: Long-lived token to obtain new access tokens
3. **Signed JWT Cookie**: App Server's session cookie containing encrypted Keycloak tokens
4. **Provider Tokens**: OAuth tokens for GitHub, GitLab, etc. (stored separately for git operations)

## Cross-origin writes with a session cookie

The session cookies (`openhands_auth`, and the legacy chunked `keycloak_auth`)
are ambient credentials: the browser attaches them to any request it is told to
send. That is dangerous here in a way it usually is not, because sandboxes serve
user-controlled code from a sibling subdomain of the API:

```text
app / API:   https://staging.all-hands.dev
sandbox:     https://work-<id>.staging-runtime.all-hands.dev
```

Those two are *same-site* (same registrable domain), so `SameSite=Lax` -- and
`SameSite=Strict`, which only differs for cross-site requests -- send the cookie
on a request from the sandbox page. CORS does not stop the write either: a
`<form>` POST, a `multipart/form-data` upload and a `text/plain` `fetch` are
simple requests, which the browser sends without a preflight; CORS only decides
whether the page may read the reply. So a sandbox page can change the victim's
data with the victim's own roles.

`CrossOriginWriteGuardMiddleware` (`server/middleware.py`, registered in
`saas_server.py`) refuses that before any handler runs, for every unsafe method
on every route.

### The decision

The check runs only for an unsafe method **and** a request that carries a
session cookie. Presence, not validity: an expired or tampered cookie still
fails authentication on its own, and a request with no session cookie has no
borrowed authority to abuse -- which is why the CLI, the SDK, API-key callers,
signed webhooks and the runtime manager are unaffected without a second
allowlist.

| Request | Verdict |
|---|---|
| `GET` / `HEAD` / `OPTIONS` / `TRACE` | pass |
| no session cookie | pass |
| `POST /saml/{provider_id}/acs` | pass (see the SAML ACS note below) |
| cookie, neither `Origin` nor `Sec-Fetch-Site` | pass (not a browser) |
| `Sec-Fetch-Site: same-origin` / `none` | pass |
| `Origin` on the allowlist | pass |
| `Sec-Fetch-Site: same-site` / `cross-site` | reject |
| no `Sec-Fetch-Site`, and `Origin` host == `Host` host | pass (host only, so a `Host`-rewriting proxy is fine) |
| `Origin: null` | reject, unless `null` is allowlisted on purpose |
| anything else | reject |

The host comparison is a fallback that only applies when the request carries no
`Sec-Fetch-Site`: browsers send that header, page JavaScript cannot forge it (it
is a forbidden header name), and a cookie is not scoped by port -- so a page on
`http://localhost:34567` writing to `http://localhost:9043` is refused rather
than read as same-origin.

A sandbox origin is never on the allowlist: it is the untrusted case, not a
customer front-end.

The SAML Assertion Consumer Service (ACS) is exempt because it never acts on
the cookie: it validates the IdP's signed assertion and the encrypted
`RelayState` instead (`server/routes/saml.py`). An IdP on the app's own site
(for example `sso.example.com` posting to `openhands.example.com`) sends
`Sec-Fetch-Site: same-site` **and** the session cookie, so without the exemption
a user who opens the SSO link while signed in, or finishes signing in from a
second tab, would get a 403 instead of being signed in.

Reads are out of scope. A page can still make the victim's browser `GET` an API
resource and leak the response through a side channel.

### What this does not cover

Two setups serve user code from the app's own origin, where every request is
`Sec-Fetch-Site: same-origin` and the guard cannot tell a sandbox page from the
SPA:

* **Docker Compose.** `SANDBOX_CONTAINER_URL_PATTERN` in `docker-compose.yml` is
  `<WEB_URL>/runtime/{sandbox_id}/{port}`, so a sandbox preview is a path on the
  app's own host and port, and Compose users sign in with the session cookie. A
  page served from `/runtime/...` can write with the victim's cookie.
* **A sandbox served from the same host on a different port**, which
  `Sec-Fetch-Site: same-site` now covers for writes but not for reads.

Neither is fixed by this guard, and neither is fixed by tightening the cookie or
the CORS policy. Isolating a sandbox on its own site, or requiring a
double-submit token for cookie-authenticated writes, is the real fix for those
installs.

### Configuration

| Setting | Default | Meaning |
|---|---|---|
| `CROSS_ORIGIN_WRITE_GUARD` | `enforce` | `enforce` refuses the write with a 403; `report` only logs `cross_origin_write_rejected` and lets it through; `off` disables the check. Empty means `enforce`; any other value fails at startup. |
| `PERMITTED_CORS_ORIGINS` | `https://$WEB_HOST` | Comma-separated allowlist, the same list the credential-carrying CORS layer uses. |
| `OH_PERMITTED_CORS_ORIGINS_0`, `_1`, ... | empty | Extra allowlist entries for the app server's own CORS configuration. |

The allowlist is deliberately the same set of origins the deployment already
has to accept for a browser to read a cookie-authenticated response, so a
front-end that works today is not locked out when the guard is enforcing. The
app's own origin is always accepted (the `Origin` host equals the `Host`).

A deployment that serves its front-end from another origin, for example:

```bash
PERMITTED_CORS_ORIGINS=https://openhands.example.com,https://app.all-hands.dev
```

Keep the app's own origin in the list if the API is also used from the app's
origin. Local development needs nothing: the Vite dev server proxies `/api` and
the websocket to the backend, so the browser sees same-origin requests. A
front-end that calls the API directly on another port is a different origin --
`http://localhost:3000` writing to `http://localhost:8001` is refused unless
`http://localhost:3000` is on the allowlist, and the browser reports it as
`Sec-Fetch-Site: same-site`.

Rollout: start with `CROSS_ORIGIN_WRITE_GUARD=report` if a deployment's front-end
origins are uncertain. Every refusal that *would* have happened is logged with
its decision inputs, so the allowlist can be completed from the log before
switching to `enforce`.

### What a 403 from this guard means

```json
{"error": "Cross-origin write rejected: this request carried a session cookie and came from an origin this deployment does not serve. ..."}
```

The log line next to it is `cross_origin_write_rejected`, with `reason`,
`method`, `path`, `origin`, `host`, `sec_fetch_site`, `mode` and the request ID.
The cookie value is never logged. To diagnose one:

1. Compare `origin` with `host` **at the edge**. A proxy that terminates TLS and
   rewrites `Host` to an upstream service name makes a legitimate same-origin
   write look cross-origin unless the deployment sends `Sec-Fetch-Site:
   same-origin` (browsers do) or the origin is allowlisted.
2. Check the allowlist: `PERMITTED_CORS_ORIGINS` (or `OH_PERMITTED_CORS_ORIGINS_N`)
   must contain the front-end's origin, scheme and host included, and it must be
   an origin -- not a suffix or a pattern.
3. Check the cookie names in the log's request, not the guard: the guard only
   fires when a session cookie is present. If a login flow renamed
   `openhands_auth` or `keycloak_auth`, `server/auth/session_cookies.py` is the
   one place to change.
4. `reason` says which row of the table decided it: `same_site_request` and
   `cross_site_request` are a request from another origin, `opaque_origin` is
   `Origin: null` (sandboxed iframe, `file://`), `untrusted_origin` is an origin
   that is neither the app's own nor allowlisted.
