# The SaaS Server

The SaaS/enterprise server (`saas_server.py` plus the `server/`, `storage/`, `integrations/`, `sync/`, `analytics/`
and `utils/` packages at the repository root) is what [OpenHands Cloud](https://github.com/OpenHands/OpenHands-Cloud/)
and self-hosted OpenHands Enterprise installs run. The public OpenHands Cloud is available at
[app.all-hands.dev](https://app.all-hands.dev).

The licence for this repository is described in the top-level [README](../../README.md).

## Roll back Enterprise after a database upgrade

Before deploying an older Enterprise image, set the following in the effective
Helm values for the rollback release, including a Replicated rollback release.

```yaml
databaseMigrations:
  migrate: false
```

Check that the rendered OpenHands Deployment omits the `migrate-db` init
container. If migrations were enabled separately in the application, set
`RUN_MIGRATIONS_ON_STARTUP=false` before starting the older image. Keep the
upgraded database at its current revision during the application rollback.
Re-enable migrations when deploying a release that recognizes that revision.

For example, the Stable 1.105.0 migration code ends at revision `230`.
Against a PostgreSQL database upgraded to `236`, both `alembic current` and
the init container's `alembic upgrade head` fail with
`Can't locate revision identified by '236'`.

## Extension of the OpenHands app server

The SaaS server builds on top of the OpenHands app server (`openhands/`), extending its functionality. The two are
entangled in two ways:

- Enterprise stacks on top of OpenHands. For example, the middleware in `server/` is stacked right on top of the middlewares in `openhands/`. In `SAAS`, the middleware from BOTH layers will be present and running (which can sometimes cause conflicts)

- Enterprise overrides the implementation in OpenHands (only one is present at a time). For example, `server.config.SaaSServerConfig` overrides `ServerConfig` (`openhands/app_server/server_config/server_config.py`). This is done through dynamic imports: `OPENHANDS_CONFIG_CLS` and the `OH_*_KIND` environment variables name the class to load (`saas_server.py` sets `OPENHANDS_CONFIG_CLS=server.config.SaaSServerConfig`; the Docker image defaults the `OH_*_KIND` variables)

Key areas that change on `SAAS` are

- Authentication
- User settings
- etc

### Authentication

| Aspect                    | OpenHands                                              | Enterprise                                                                                                                                 |
| ------------------------- | ------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------- |
| **Authentication Method** | User adds a personal access token (PAT) through the UI | User performs OAuth through the UI. The GitHub app provides a short-lived access token and refresh token                            |
| **Token Storage**         | PAT is stored in **Settings**                          | Token is stored in **TokenManager** (a file store in our backend)                                                             |
| **Authenticated status**  | We simply check if token exists in `Settings`          | We issue a signed cookie with `github_user_id` during OAuth, so subsequent requests with the cookie can be considered authenticated |

Authentication in enterprise uses Keycloak (see `server/auth/constants.py` for the `KEYCLOAK_*` configuration).

### GitHub Service

The github service is responsible for interacting with Github APIs. As a consequence, it uses the user's token and refreshes it if need be

| Aspect                    | OpenHands                               | Enterprise                                            |
| ------------------------- | -------------------------------------- | ---------------------------------------------- |
| **Class used**            | `GitHubService`                        | `SaaSGitHubService`                            |
| **Token used**            | User's PAT fetched from `Settings`     | User's token fetched from `TokenManager` |
| **Refresh functionality** | **N/A**; user provides PAT for the app | Uses the `TokenManager` to refresh       |

NOTE: The `SaaSGitHubService` interacts with Keycloak for authentication.

### Email delivery (SMTP for invitations & budget alerts)

Organization invitation emails and budget alert emails are sent via SMTP when configured. If
`SMTP_HOST` is unset, invitations are still created but no email is sent (the UI surfaces
copyable invite links instead).

| Env var | Purpose | Default |
| --- | --- | --- |
| `SMTP_HOST` | SMTP server hostname | (required) |
| `SMTP_PORT` | SMTP server port | `587` |
| `SMTP_USERNAME` | SMTP auth username | empty |
| `SMTP_PASSWORD` | SMTP auth password | empty |
| `SMTP_FROM_EMAIL` | Sender address | `OpenHands <no-reply@openhands.dev>` |
| `SMTP_USE_SSL` | Use implicit TLS/SSL | `false` |
| `SMTP_USE_TLS` | StartTLS upgrade (ignored if SSL) | `true` |


### Trajectory ingress outbox

The Cloud trajectory publisher reports PostgreSQL publication gaps to DogStatsD
as `openhands.trajectory_ingress.unresolved_gaps`, with `conversation_state`
set to `live` or `deleted`. Each value is a database-wide snapshot. Use the latest
or maximum value across replicas. The `trajectory_ingress_gap_backlog` JSON log
reports the same counts as `unresolved_gap_count` and `deleted_gap_count` while
gaps exist and once when the count returns to zero.
The `trajectory_ingress_gap_parked` and `trajectory_ingress_gap_recovered` logs
identify individual gaps by outbox sequence.

The publisher parks a receipt after a terminal error or 24 failures.
Parked transient failures retry hourly when its lifecycle allows publication.
This includes
temporarily unavailable archive reads during verification. Maintenance also
reschedules known transient failures that exhausted retries on earlier
publishers. Immutable archive conflicts and unknown errors require manual
recovery. Later receipts for the same reference wait for the missing phase.
Use the app server's database configuration to inspect gaps or requeue a
parked sequence after fixing the underlying issue.

```bash
python -m openhands.app_server.event_callback.trajectory_ingress_outbox --list
python -m openhands.app_server.event_callback.trajectory_ingress_outbox --list --after-sequence 123
python -m openhands.app_server.event_callback.trajectory_ingress_outbox --list --deleted
python -m openhands.app_server.event_callback.trajectory_ingress_outbox --retry-deleted
python -m openhands.app_server.event_callback.trajectory_ingress_outbox 123
python -m openhands.app_server.event_callback.trajectory_ingress_outbox --reconcile-deleted "$CONVERSATION_ID" --owner "$ARCHIVE_OWNER"
```

After a pilot conversation is deleted, the publisher writes
`lifecycle/conversation_deleted.json` at its protected conversation archive
root. The marker is independent of journal, witness, admission, and receipt
objects. It covers previously published recordings and needs no new events.
The publisher verifies the marker before automatically delivering remaining
outbox phases in reference order.

Use `--list --deleted` to see conversation IDs, receipt sequences, and retry
status. Transient failures retry automatically. `--retry-deleted` can expedite
up to 100 previously parked receipts with a transient HTTP error or timeout.
It prints the affected sequences in order. Pass the last sequence with
`--after-sequence` to continue, then start a fresh sweep to reach skipped or
phase-blocked rows. Inspect terminal errors and unknown failures individually
before retrying a sequence. The publisher preserves authentic immutable
conflicts for repair.

The receiver records enrollment for authenticated archive writes, and the worker
also recognizes currently enrolled IDs and owners proved by SQL receipts.
Use `--reconcile-deleted` for one previously archived conversation whose old
enrollment and SQL receipts are gone, or to retry a blocked marker after repair.
It requires the original protected archive owner. When the enrollment record
is missing, it verifies the existing journal seal before queuing the marker.
Run a fresh comparison at each delivery boundary to pick up a newly published
lifecycle marker.

After seven days, published receipts are eligible for compaction into one
PostgreSQL row per reference. Replay checks and forwarded receipt validation
need the phase evidence, such as input digests and event identifiers, even
when object storage is unavailable. The database retains that compacted evidence
for the life of the conversation and removes the database copies of successfully
published receipts after deletion.

# Areas that are BRITTLE!

## User ID vs User Token

- In OpenHands, the entire app revolves around the GitHub token the user sets. `openhands/server` uses `request.state.github_token` for the entire app
- On Enterprise, the entire APP resolves around the Github User ID. This is because the cookie sets it, so `openhands/server` AND `server/` depend on it and completely ignore `request.state.github_token` (token is fetched from `GithubTokenManager` instead)

Note that introducing GitHub User ID in OpenHands, for instance, will cause large breakages.
