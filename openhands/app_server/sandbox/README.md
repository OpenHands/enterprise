# Sandbox Management

Manages sandbox environments for secure agent execution within OpenHands.

## Overview

Since agents can do things that may harm your system, they are typically run inside a sandbox (like a Docker container). This module provides services for creating, managing, and monitoring these sandbox environments.

## Key Components

- **SandboxService**: Abstract service for sandbox lifecycle management
- **ManagedSandboxService**: The base for the Docker, E2B and k8s agent-sandbox
  services. It owns each sandbox's row, and each backend implements only the
  provider calls.
- **DockerSandboxService**: Docker-based sandbox implementation
- **RemoteSandboxService**: Runtime-API-based sandbox implementation
- **E2BSandboxService**: E2B microVM-based sandbox implementation
- **K8sAgentSandboxService**: Kubernetes sandboxes claimed from an agent-sandbox warm pool
- **ProcessSandboxService**: Local process-based sandbox implementation
- **SandboxSpecService**: Manages sandbox specifications and templates
- **SandboxRouter**: FastAPI router for sandbox endpoints
- **sandbox_store**: The sandbox table (`v1_remote_sandbox`), which records who
  owns each sandbox for every backend and its lifecycle state, and the helper
  that scopes reads to the caller.
- **lifecycle**: The rules and background jobs that pause and delete sandboxes.
- **RoutingSandboxService**: Uses several backends at once. See
  [Several backends at once](#several-backends-at-once).

## Features

- Secure containerized execution environments
- Sandbox lifecycle management (create, start, stop, destroy)
- Multiple sandbox backend support (Docker, Remote, E2B, Kubernetes agent-sandbox, Local)
- User-scoped sandbox access control

## Sandbox-scoped routes

Routes the sandbox calls itself authenticate the sandbox, not the user, and
must not need the plaintext session key (a sandbox may hold only its hash):

- `GET /sandboxes/{id}/settings/secrets` and `.../secrets/{name}` (the
  `LookupSecret` target) take `X-Callback-Key`. A client outside the sandbox
  (the SDK's `workspace.get_secrets()`) keeps using the session key it got from
  the app API. A wrong callback key is never rescued by a valid session key, and
  the two keys are never interchangeable.
- `GET` and `PUT /sandboxes/{id}/credential-bindings/CODEX_AUTH_JSON` take an
  `X-Access-Token` that Enterprise signed for the sandbox
  (`JwtAudience.CODEX_CREDENTIAL_BINDING`). The agent server stores a binding's
  headers inside the sandbox, and Enterprise keeps only the hash of the callback
  key, so the binding cannot carry either key. The token names the sandbox and
  holds a fingerprint of its session key, so it stops working when the sandbox
  resumes; the resume path re-sends the binding with a new token. A binding
  stored before this change still sends the session key, which keeps working
  until then.

Every route checks that the credential belongs to the `{id}` in the path, and
that the sandbox is RUNNING.

## Lifecycle

For Docker, E2B and Kubernetes agent-sandbox, the app pauses and deletes
sandboxes itself. (runtime-api does this for the remote backend, and the
process backend has no lifecycle.) The background worker applies three rules:

- **Idle.** A running sandbox is paused once its agent has done nothing for
  `idle_seconds`. The worker reads `idle_time` from the agent server's
  `GET /server_info`. If the read fails, the worker does nothing.
- **Max session.** A running sandbox is paused `max_session_seconds` after it
  last started or resumed, even if its agent is still working.
- **Delete.** A sandbox is deleted, with its workspace, once it has not run for
  `delete_after_seconds`.

A sandbox counts as active for a full idle period after it starts or resumes.

A running sandbox that the provider reports as broken, such as a Docker
container whose agent server no longer answers its health check, is paused by
the idle and max session rules too. Its `idle_time` can't be read, so the
worker uses the activity recorded on its row instead. It waits two idle periods
rather than one, so a single failed health check doesn't stop a busy sandbox.

| Variable | Default |
| --- | --- |
| `OH_SANDBOX_LIFECYCLE_IDLE_SECONDS` | 1200 (20 minutes) |
| `OH_SANDBOX_LIFECYCLE_MAX_SESSION_SECONDS` | 43200 (12 hours) |
| `OH_SANDBOX_LIFECYCLE_DELETE_AFTER_SECONDS` | 864000 (10 days) |

The defaults match runtime-api's. A value of 0 turns a rule off.

What a pause does depends on the backend:

- **Docker** stops the container. Its files stay, and its processes end.
- **E2B** pauses the microVM, with its memory and processes.
- **Kubernetes agent-sandbox** suspends the Sandbox. The pod is deleted, and
  its volume stays.

The agent server gets `OH_RUNTIME_IDLE_TIMEOUT_SECONDS` set to `idle_seconds`,
and caps a foreground terminal command at 90% of it (18 minutes by default), so
that a long command times out before the sandbox looks idle.

Docker and E2B set the variable only when a sandbox is created. A stopped
container keeps its env, and E2B restores the agent server from memory, so a
resume keeps the old value. Kubernetes agent-sandbox sends it again on every
resume, because the new pod's agent server boots dormant and is initialized
again. So a sandbox created before release 1.69.0, or before `idle_seconds` changed, has
no cap or the old one: on Docker and E2B for as long as it exists, and on
Kubernetes until it next resumes. The worker can pause such a sandbox partway
through a long foreground command.

The rules read three columns of the sandbox table: `lifecycle_state`,
`state_changed_at` and `last_active_at`. `ManagedSandboxService` keeps them
current. Its resume, pause and delete lock the row, call the backend's
provider hook, and then update the row.

### The worker

The worker is a [procrastinate](https://procrastinate.readthedocs.io/) worker
on the app's own database. Run it as its own process, with the same env as the
app server:

```bash
python -m openhands.app_server.worker  # make start-worker
```

It exits when it cannot reach the database.

Every minute a sweep job finds the sandboxes that may be due, and queues one
check job for each. A check locks the sandbox's row, reads the sandbox, and
applies the rules. It skips a row that a pause, resume or delete holds, and a
later sweep checks it again. `OH_WORKER_CONCURRENCY` (default 10) sets how many
jobs run at once. The procrastinate schema is created by the Alembic
migrations.

## Named egress groups (remote runtime-api)

A Sandbox Spec served by runtime-api (a warm runtime config) may name an
egress group, so that the operator's own NetworkPolicies, proxy or firewall can
restrict what its sandboxes reach. Enterprise and runtime-api create and change
no network policy: they only label the pod.

- **Catalog.** The groups a deployment offers are runtime-api configuration,
  `SANDBOX_EGRESS_GROUPS` (comma-separated DNS-label names). runtime-api is the
  authority because it applies the label; Enterprise reads the catalog from
  `GET /api/egress-groups` and the super-admin spec form offers it
  (`GET /api/admin/warm-runtimes/egress-groups`). Org admins cannot set a group.
- **Label.** `sandbox.openhands.dev/egress-group=<group>`, set by runtime-api on
  the Deployment's pod template when the Deployment is created, before the first
  pod exists. It is a reserved key: `RUNTIME_POD_LABELS` and `/start` bodies
  cannot set it, and Enterprise never sends a group in `/start`; runtime-api
  takes it from the named config only.
- **Always fresh.** A grouped start never claims a warm pod, and the reconciler
  keeps no warm pool for a grouped config. Saving a grouped spec with warm
  instances or `fuse_s3_mount` is refused. Pause/resume scales the same
  Deployment, so the label is kept.
- **Refusals happen before allocation.** A grouped spec is refused (409) on any
  backend other than `RemoteSandboxService`, on a runtime-api without the egress
  group endpoint, and when the group is not in the catalog. There is no fallback
  to an unlabelled sandbox. If runtime-api answers a grouped start without the
  group, or from the warm pool, Enterprise stops that runtime and fails (502).
  If runtime-api refuses the grouped start (400), the pending sandbox row is
  dropped from the database session before the 409 is reported, so the start
  task's save does not record a sandbox that was never started.
- **Reuse.** A conversation whose effective spec (agent profile or default) is
  grouped never reuses a running sandbox, and an ungrouped one never reuses a
  grouped sandbox.
- **Explicit `sandbox_id`.** After the usual ownership and organization checks,
  the request's effective spec is resolved as for a new sandbox (Agent Profile
  spec, then the default; `sandbox_id` cannot be combined with
  `sandbox_spec_id`). A child conversation on its parent's sandbox uses the spec
  that sandbox was started from. The sandbox's group is read from runtime-api's
  runtime record (`get_verified_egress_group`), never from the request, and must
  equal the spec's group; otherwise, or when runtime-api cannot report it, the
  start fails with 409 before the sandbox is resumed or any agent work begins.
  When no spec names a group and the attached sandbox shows none, the egress
  check makes no Runtime API group lookup (`get_verified_egress_group`) and
  the attach proceeds as before; the Agent Profile spec lookup that guards a
  missing assigned spec may still run. Known limitation: a sandbox
  started with an explicit `sandbox_spec_id` whose group differs from the
  Agent Profile or default spec cannot be reattached by its `sandbox_id`
  (except by a child conversation of the conversation that started it); the
  409 stands, because the request cannot name the spec it expects.
- **Missing Agent Profile spec.** When an Agent Profile assigns a sandbox spec
  that no longer resolves for the caller (deleted, renamed, or out of the
  organization's reach), the launch is refused with 422
  `agent_profile_sandbox_spec_unavailable` before any running sandbox is
  reused, an explicit `sandbox_id` attached or a sandbox started; the assigned
  spec may have named a group, so it never falls back to the default. This
  holds on the runtime-api backend whatever its egress group catalog shows,
  and on any backend that does not declare `egress_group_support`. Only a
  backend known unable to apply groups (`egress_group_support = False`:
  Docker, E2B, Kubernetes agent sandbox, process) keeps the earlier behavior,
  a warning and the default spec, for new, reused and attached sandboxes
  alike; the attach group check still runs against that default. A
  profile without an assigned spec still uses the default, an explicit
  `sandbox_spec_id` still wins over the profile, and a child conversation on
  its parent's sandbox is not affected. `POST
  /api/v1/sandboxes/start-with-agent-profile` answers the same 422 on every
  backend, as it did before egress groups. This is
  distinct from an organization's default sandbox spec setting: when that
  stops resolving, the existing fallback to the system default still applies,
  since no Agent Profile assigned a spec. With an org allowlist (OHE-4441)
  that fallback stays inside the allowlist: the system default if it is
  allowed, else the first allowed spec, else a refusal.
- **Deleting a grouped spec.** Only a Super Admin assigns or removes a group,
  and only a Super Admin deletes any spec (OHE-4441 removed the org-owned spec
  CRUD).
- **Rollback.** A runtime-api older than egress groups reports specs without
  their group. Its migration downgrade refuses while a DB-backed
  `warm_runtime_configs` row names a group; it does not inspect ConfigMap
  configs, and a `helm rollback` of the image alone does not run it. Before
  rolling runtime-api back, remove groups from DB-backed specs and clear the
  `egress_group` entries from ConfigMap configs.
- Specs without a group behave as before, with or without a catalog.

## Signed init

The E2B, OpenSandbox and Kubernetes agent-sandbox backends start sandboxes from
a template whose agent server is already running, with no user. The app claims one through
`POST /api/init`, and signs a short-lived token for that call. The template
holds only the app's public key, so nothing in it is secret.

The app derives its key pair from `JWT_SECRET`. Print the settings a template
needs by running this in the app server's container:

```bash
python -m openhands.app_server.sandbox.agent_server_init > init.env
```

The agent server image has to be 1.67.0 or later. An older one ignores the
public key and lets anyone claim the sandbox, so the app refuses it.

When you rotate `JWT_SECRET`, templates built before it work as long as the old
secret is in `JWT_SECRET_FALLBACKS`. Rebuild them before you remove it.

## E2B backend

`E2BSandboxService` runs each sandbox as an E2B Firecracker microVM. Select it
with `RUNTIME=e2b`, which also selects `E2BSandboxSpecService`.

| Variable | Purpose |
| --- | --- |
| `E2B_API_KEY` | E2B API key |
| `E2B_DOMAIN` | Domain sandbox ports are exposed under, as `https://{port}-{sandbox_id}.{domain}` |
| `E2B_API_URL` | Control plane URL. Self hosted clusters only; otherwise `https://api.{domain}` |
| `E2B_TEMPLATE` | Template to start sandboxes from. Defaults to `openhands-agent-server` |

Build the template first — sandboxes are created from it, not from an image
reference:

```bash
uv run scripts/e2b/build_template.py --init-env init.env
```

`init.env` holds the app's public key settings, from
[Signed init](#signed-init).

The agent server keeps conversations and bash events at `/var/openhands`,
outside the workspace, so an agent serving its workspace on the app ports
cannot publish them; a pause snapshots the whole filesystem, so they survive it
like everything else.

The template is built with 2 vCPU and 2048 MB, which is what this image has
been exercised at. `--cpu-count` and `--memory-mb` change that, but a cluster
node has to be able to fit the result: E2B rejects a `create()` it cannot
place, with `Failed to place sandbox: sandbox creation failed on N node(s)`.
That failure is permanent rather than transient — the template builds and
lists as `ready`, and then every sandbox fails — so size the template against
the nodes you actually have.

Ownership, spec identity and the session API key live in the app's sandbox
table (see `sandbox_store`), shared with the other backends. The E2B metadata
(`oh_managed`, `oh_user_id`, `oh_spec_id`) tags managed sandboxes so that one
with no row can be found. A row whose sandbox
E2B no longer has reports `MISSING`, which is what archives the conversation —
E2B's own `SandboxState` has no state for a reaped sandbox.

### Known limitations

Headless flows — integration-triggered runs with no browser attached — are not
fully supported by this backend in v1.

**`OH_WEB_URL` must be publicly reachable.** The agent server posts events back
over a webhook, and unlike the remote runtime backend there is no polling
fallback. A sandbox started against a localhost app server runs, but its events
never arrive.

**A sandbox holds a one-hour lease by default.** `timeout_seconds` defaults to
3600. The ceiling above that is set by the E2B plan — one hour on Hobby, 24
hours on Pro — and on a self hosted cluster by the operator, so a rejection
saying `Timeout cannot be greater than 1 hours` is that cluster's configuration
rather than an E2B limit. The lease counts from the last create or resume, and
activity does not extend it. On expiry the sandbox pauses rather than being
destroyed (`on_timeout: pause`), parking as a memory snapshot with its
filesystem and processes intact. It stays paused until `resume_sandbox` runs.
The frontend calls it when the user opens the conversation or returns to its
tab. A run still in progress at expiry stops until then, and a headless run
has no user to resume it.

## OpenSandbox backend

`OpenSandboxSandboxService` runs each sandbox as a Firecracker microVM on
[OpenSandbox](https://github.com/opensandbox-group/OpenSandbox)'s Fast Sandbox
runtime (1.3.1 or later, x86-64 nodes with KVM). Select it with
`RUNTIME=opensandbox`, which also selects `OpenSandboxSandboxSpecService`.

| Variable | Purpose |
| --- | --- |
| `OPENSANDBOX_DOMAIN` | **Required.** Host and port of the OpenSandbox lifecycle server |
| `OPENSANDBOX_PROTOCOL` | `http` (default) or `https`, for the lifecycle server |
| `OPENSANDBOX_API_KEY` | **Required.** The lifecycle server's API key |
| `OPENSANDBOX_TEMPLATE_PUBLISH` | **Required** on `fast-sandbox`. Where OpenSandbox stores the templates: `oci://registry/repository`, or `s3://bucket/prefix`. With a registry, a sandbox loads its disk on demand and a pause uploads only what changed |
| `OPENSANDBOX_SANDBOX_URL_PATTERN` | **Required.** URL of a sandbox port, such as `https://{sandbox_id}-{port}.sandboxes.example.com`. The wildcard domain points at the ingress gateway |
| `OPENSANDBOX_SANDBOX_INTERNAL_URL` | Replaces the origin of that URL when the app calls a sandbox |
| `OPENSANDBOX_RUNTIME` | `fast-sandbox` (default) for microVMs, or `docker` for plain containers. See [`docs/compose-opensandbox.md`](../../../docs/compose-opensandbox.md) |

The ingress gateway has to run with `--fast-sandbox-namespace`. Sandboxes post
events to `OH_SANDBOX_WEB_URL`, or to `OH_WEB_URL` when that is not set.

The background worker builds the templates, so it has to run. Each sandbox spec
in the `opensandbox_spec` table has one template in use. The spec `default` exists
on every install and uses the agent server image of the running release.

A template can't be changed, so the worker builds a new one when a spec changes,
when an upgrade brings another agent server image, and when the app secret changes.
It starts a sandbox from each new template and claims it with a
[signed init](#signed-init). New sandboxes use the previous template until that
test has passed. The worker deletes a replaced template after an hour, which does
not affect the sandboxes started from it.

The first template takes a few minutes. Until it is ready, starting a sandbox
answers 503. OpenSandbox pulls the image and stores the template with the registry
credentials from its own configuration. When a build fails, the reason is in the
log of the pod `<template id>-build-1`.

A pause saves the VM's memory and disk to the artifact store, and a resume may
land on another node. Processes keep running where they stopped, and the session
API key stays the same. While no node has room, OpenSandbox answers 429 or 503,
and the app keeps trying for up to 10 minutes.

## Kubernetes agent-sandbox backend

`K8sAgentSandboxService` claims each sandbox from a
[kubernetes-sigs/agent-sandbox](https://github.com/kubernetes-sigs/agent-sandbox)
warm pool (v1.0 or later, with the extensions), through agent-sandbox's Python
SDK (`k8s-agent-sandbox`). Select it with `RUNTIME=k8s-agent-sandbox`, which
also selects `K8sAgentSandboxSpecService`.

| Variable | Purpose |
| --- | --- |
| `AGENT_SANDBOX_NAMESPACE` | Namespace of the warm pool. The app makes its claims there |
| `AGENT_SANDBOX_WARM_POOL` | The `SandboxWarmPool` to claim from. Defaults to `openhands-agent-server` |
| `AGENT_SANDBOX_STATE_DIR` | Directory the template mounts a volume at for the agent server's state, outside the workspace. `/var/openhands` with the example manifests. Unset, the state stays on the workspace volume next to the project, where an agent serving its workspace on the app ports can publish it |
| `AGENT_SANDBOX_ROUTER_URL` | **Required.** Public URL of the agent-sandbox router's path prefix, for example `https://openhands.example.com/sandbox-router` |
| `AGENT_SANDBOX_WEBHOOK_BASE_URL` | The app URL pods post events to, when it is not `OH_WEB_URL` |

In the cluster, the app uses its pod's ServiceAccount. Outside it, the app
uses the current context of `KUBECONFIG` (or `~/.kube/config`).

The operator creates everything up front, and the app only creates and deletes
`SandboxClaim`s. `scripts/k8s_agent_sandbox/` has example manifests for all of
it. Set the app's host in `40-ingress.yaml` and the app's ServiceAccount in
`50-app-rbac.yaml`, then:

```bash
kubectl apply --server-side -f https://github.com/kubernetes-sigs/agent-sandbox/releases/download/v1.0.3/sandbox-with-extensions.yaml
kubectl apply -f scripts/k8s_agent_sandbox/00-namespace.yaml
kubectl -n openhands-sandboxes create configmap agent-server-init \
  --from-env-file=init.env
kubectl apply -f scripts/k8s_agent_sandbox/
```

`init.env` holds the app's public key settings, from
[Signed init](#signed-init). The manifests set up:

- A `SandboxTemplate` running the agent server image with `OH_DEFERRED_INIT=1`
  and the public key from that ConfigMap, `service: true`, a readiness probe on
  `/ready`, a volume at `/workspace` for the project and one at
  `/var/openhands` for the agent server's state (set
  `AGENT_SANDBOX_STATE_DIR=/var/openhands`). A claim that sets env or volumes is
  cold-started instead of served from the pool, so the app sets neither.
  `envVarsInjectionPolicy` and `volumeClaimTemplatesPolicy` are `Disallowed`,
  so a claim that does fails loudly.
- In that template, `OH_VSCODE_BASE_PATH` set to VSCode's router path,
  `/sandbox-router/$(POD_NAMESPACE)/$(POD_NAME)/8001`, with `POD_NAME` and
  `POD_NAMESPACE` from the downward API. The router strips the path before
  forwarding, and openvscode-server answers with or without it, but it needs
  the path to write its own links.
- A `SandboxWarmPool` on that template. Its name is the sandbox spec id.
- agent-sandbox's router, run with `--path-routing-prefix=/sandbox-router`. A
  browser cannot set the router's `X-Sandbox-*` headers on a WebSocket, so the
  app hands out `{router}/{namespace}/{sandbox}/{port}` URLs. Both frontends
  accept an agent server URL with a path. The prefix has to match in the
  router's flag, `AGENT_SANDBOX_ROUTER_URL` and `OH_VSCODE_BASE_PATH`.
- An Ingress that serves the router on the app's own host at
  `/sandbox-router`, keeping the path. On the app's origin, the browser needs
  no CORS to reach the agent server.
- A Role for the app: `create`, `get`, `watch` and `delete` on
  `sandboxclaims`, and `get`, `watch` and `patch` on `sandboxes`.
- A network policy on the template that admits the router on ports 8000
  (agent server), 8001 (VSCode), 8011 and 8012 (workers). agent-sandbox's
  default policy also blocks cluster DNS and every private address. The
  example allows DNS and public addresses. Pods must reach the app's URL and
  the LLM base URL, so add a rule for either one if it is private.

`start_sandbox` creates a claim on the pool, waits for its Ready condition, and
then completes the same `POST /api/init` handshake as E2B: the pod booted
before any user existed, so everything per user reaches it that way. The claim
name is the sandbox id. Ownership and the session API key live in the sandbox
table. `pause_sandbox` sets the Sandbox's `operatingMode` to `Suspended`, which
deletes the pod and keeps its volume and Service. `resume_sandbox` sets it back
to `Running` and repeats the handshake on the new pod with the stored key. The
SDK has no suspend or resume, so those two patch the Sandbox directly.
The agent server's secret key is the session key, so the secrets it persisted
on the volume still decrypt.

### Known limitations

- A pod that restarts on its own, after a crash or an eviction, boots dormant.
  The app does not initialize it again until the sandbox is paused and resumed.
- As on E2B, pods must be able to reach `OH_WEB_URL` (or
  `AGENT_SANDBOX_WEBHOOK_BASE_URL`), because there is no polling fallback.

## Several backends at once

A deployment can move to a new backend while its old sandboxes keep working.
`RUNTIME` is the active backend, which gets every new sandbox.
`ADDITIONAL_RUNTIMES` lists, separated by commas, the backends that only keep
the sandboxes they already have:

```bash
RUNTIME=opensandbox
ADDITIONAL_RUNTIMES=remote
```

`ADDITIONAL_RUNTIMES` takes `remote`, `docker`, `e2b`, `k8s-agent-sandbox` and
`opensandbox`. Keep every setting of an additional backend, such as
`SANDBOX_API_KEY` and `SANDBOX_REMOTE_RUNTIME_API_URL`. `OH_SANDBOX_SPEC_KIND`,
if it is set, has to match the active backend.

- `RoutingSandboxService` sends each call to the backend named by the `backend`
  column of the sandbox's row. A resume always stays on that backend.
- A user's running limit counts the sandboxes on all backends. When a new one
  has to make room, the oldest is paused, wherever it runs.
- The Sandbox Specs on offer are the active backend's. An Agent Profile that
  names another backend's spec gets the default spec, with a warning in the
  log. If that spec has an egress group, the launch is refused, because the new
  sandbox would not have the group's limits.
- An organization's default spec that belongs to another backend is replaced by
  the active backend's default, whether or not it has an egress group.
- The lifecycle jobs cover every backend except `remote`. The runtime API
  cleans up its own sandboxes.

Take a backend out of `ADDITIONAL_RUNTIMES` once it has no sandboxes left. Its
remaining conversations then show as archived.

[`docs/move-to-opensandbox.md`](../../../docs/move-to-opensandbox.md) has the steps for
a move from the runtime API to OpenSandbox.

## Agent token (`OPENHANDS_API_KEY`)

Each conversation launch and resume hands the agent a signed token
(`sandbox_jwt.py`, `JwtAudience.SANDBOX_AGENT`) as the `OPENHANDS_API_KEY`
secret. It is a bearer credential on the user API, but unlike a stored API key
it is tied to one sandbox. The callback key stays a random key that only the
webhook and sandbox-scoped routes accept, so the two never stand in for each
other: they have different formats, audiences and routes. The runtime API and
OpenSandbox backends support it.

- It names the sandbox, its owner and the org, and acts as the owner in that
  org. Each use is logged as `sandbox_token_used`.
- It carries a fingerprint of the sandbox's session key hash, and it never works
  while the sandbox is paused, stopped or deleted. Every launch and resume mints
  a new one. The check is one read of the sandbox row on each request, with no
  cache.
- On the runtime API a resume replaces the session key, so a token from before it
  never works again. On OpenSandbox the session key and running processes survive
  a pause, so a token from before it works again after the resume, until it
  expires.
- It also stops working when its owner is disabled or leaves the org, and it
  expires after `SANDBOX_AGENT_TOKEN_TTL_SECONDS` (default 14 days).
- Its permission level is the access level of the sandbox, recorded in
  `sandbox_permission_level` when the sandbox starts and enforced with the same
  route list as API-key access levels (`server/auth/access_levels.py`). No level
  means full access. A launch only joins a shared sandbox of its own level.
