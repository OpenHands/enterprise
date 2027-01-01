<a name="readme-top"></a>

<div align="center">
  <img src="https://assets.openhands.dev/logo-whitebackground.png" alt="OpenHands logo" width="340">
  <p align="center">
    <strong>OpenHands Enterprise — Backend Codebase</strong>
  </p>
  <p align="center">
    The source-available backend for OpenHands Enterprise, a self-hosted developer control center for coding agents and automations.
  </p>
</div>

<div align="center">
  <a href="https://docs.openhands.dev/enterprise"><img src="https://img.shields.io/badge/Documentation-000?logo=googledocs&logoColor=FFE165&style=for-the-badge" alt="Documentation"></a>
  <a href="https://www.openhands.dev/enterprise"><img src="https://img.shields.io/badge/Website-OpenHands%20Enterprise-3068es?style=for-the-badge" alt="OpenHands Enterprise Website"></a>
  <a href="https://go.openhands.dev/slack"><img src="https://img.shields.io/badge/Slack-Join%20the%20community-611f69?logo=slack&logoColor=white&style=for-the-badge" alt="Join us on Slack"></a>
</div>

<div align="center">
  <a href="https://docs.openhands.dev/enterprise">Docs</a> |
  <a href="https://www.openhands.dev/enterprise">Website</a> |
  <a href="./Development.md">Development Guide</a> |
  <a href="https://go.openhands.dev/slack">Slack</a>
</div>

---

## About OpenHands Enterprise

OpenHands Enterprise brings the power of autonomous coding agents to your organization with the governance, security, and compliance your enterprise demands.

OpenHands Enterprise allows you to run AI coding agents directly on your own servers or in your private cloud.

**This is the source-available, commercially licensed backend codebase for OpenHands Enterprise**. It provides a self-hosted developer control center for coding agents and automations, with additional enterprise features including authentication, billing, and integrations.

### License

> [!WARNING]
> OpenHands Enterprise is commercially licensed under the [Polyform Free Trial License](./LICENSE). This is **not** an open source license. Usage is limited to 30 days per calendar year without a commercial license.

For commercial licensing and pricing inquiries, please [contact us](https://www.openhands.dev/contact).

### What OpenHands Enterprise Offers

- Multi-use RBAC — Manage multiple users from a single platform
- Platform integrations — Invoke OpenHands directly from Slack, Jira, GitHub, GitLab, or Bitbucket
- Scalability — Run unlimited parallel agent conversations without local resource constraints
- Enterprise security — SAML authentication, RBAC, and centralized agent traces
- Usage Monitoring — Track and enforce budgets; monitor usage across all users

> [Choosing between OpenHands Agent Canvas and OpenHands Enterprise](https://docs.openhands.dev/enterprise/enterprise-vs-oss)

### Free 30 Day Trial

The preferred method of installing OpenHands Enterprise is via our Replicated installer.
- Fist, read the [Quick Start guide](https://docs.openhands.dev/enterprise/quick-start) to understand system requirements for OpenHands Enterprise
- Then, [register for a Trial account](https://install.r9.all-hands.dev/openhands/signup) via the Replicated installer portal.

### Run Locally with Docker Compose

For a local evaluation or development, `docker-compose.yml` starts the whole stack (app, worker, automation service, Agent Canvas, PostgreSQL and a reverse proxy) from the released images. Docker with the Compose plugin is the only requirement.

```bash
./scripts/setup.sh
```

The script runs `docker compose up --wait`, shows its output, and then prints the URL to open and the command to read the logs. It passes any options to `docker compose`, such as `-f docker-compose.https.yml`. You can also run `docker compose up -d` yourself.

Open <http://localhost:9043>; the first visit creates the admin account, then add an LLM under **Settings**. To decide who the admin is, set `SUPER_ADMIN_EMAILS` (shell or `.env`) to a comma-separated list of emails: only a listed email can create the admin account, and listed users get the Super Admin role whenever they sign in. Data is kept in named volumes, so it survives `docker compose down`; run `docker compose down -v` to reset everything. `docker compose down`, `stop` and `restart app` pause the running sandboxes, and a paused sandbox resumes when you open its conversation. If you change `APP_PORT` or access it through another hostname, set `WEB_HOST`, `WEB_URL` and `AGENT_CANVAS_LOCK_TO_CLOUD` to match (see the comments in `docker-compose.yml`).

For managed per-user usage and budgets, opt in to the [LiteLLM Compose overlay](docs/compose-litellm.md). The guide covers existing-user migration and notes from an existing-account Okta sign-in test.

To test your local changes, build `app` and `worker` from your checkout instead of pulling the release image:

```bash
docker compose -f docker-compose.yml -f docker-compose.build.yml up -d --build
```

Or put `COMPOSE_FILE=docker-compose.yml:docker-compose.build.yml` in `.env` and run `docker compose up -d --build`.

To run other published versions, set any of these (shell or `.env`):

| Variable | Default | Example |
| --- | --- | --- |
| `APP_IMAGE` | `ghcr.io/openhands/enterprise-server:<release>` | `ghcr.io/openhands/enterprise-server:main` (latest `main`), `:pr-<n>`, `:sha-<sha>` |
| `AUTOMATION_IMAGE` | `ghcr.io/openhands/automation:<version>` | `ghcr.io/openhands/automation:main` |
| `AGENT_CANVAS_IMAGE` | `ghcr.io/openhands/agent-canvas:<version>` | `ghcr.io/openhands/agent-canvas:main` |

To send the automation service's heavy read-only queries to a PostgreSQL read replica instead of the bundled database, set these (shell or `.env`). The replica is optional: leave `AUTOMATION_READ_DB_HOST` unset and everything uses the primary. This needs an automation image that includes OpenHands/automation#891. No release up to 1.42.0 has it, so set `AUTOMATION_IMAGE=ghcr.io/openhands/automation:main` until one does.

| Variable | Default | Notes |
| --- | --- | --- |
| `AUTOMATION_READ_DB_HOST` | unset | Replica host. Setting it turns the replica on. |
| `AUTOMATION_READ_DB_PORT` | `5432` | |
| `AUTOMATION_READ_DB_NAME` | primary's | Database name on the replica. |
| `AUTOMATION_READ_DB_USER` | primary's | Use a read-only role. Compose does not create it. |
| `AUTOMATION_READ_DB_PASS` | primary's | |
| `AUTOMATION_READ_DB_SSL_MODE` | primary's | `disable`, `prefer` or `require`. |

For moving tags such as `main`, add `--pull always` to `docker compose up`. After upgrading from an older checkout, run `docker compose down` first so the proxy picks up the new routing.

#### Use Podman instead of Docker

The stack runs on Podman with no changes to `docker-compose.yml`. Use `podman compose` in place of `docker compose`, and set `DOCKER_SOCKET` (shell or `.env`) to the Podman socket for your setup:

| Podman setup | `DOCKER_SOCKET` | Run |
| --- | --- | --- |
| macOS (`podman machine`) | Leave it unset | `podman compose up -d` |
| Linux, rootless | `$XDG_RUNTIME_DIR/podman/podman.sock`, usually `/run/user/<uid>/podman/podman.sock` | `podman compose up -d` |
| Linux, rootful | `/run/podman/podman.sock` | `sudo podman compose up -d` |

For example, with rootless Podman on Linux:

```bash
echo "DOCKER_SOCKET=$XDG_RUNTIME_DIR/podman/podman.sock" >> .env
podman compose up -d
```

`podman compose` runs Docker Compose against the Podman API socket, so both must be set up. On macOS, we recommend giving the Podman machine 8 GB of memory.

If you need help from OpenHands support, run this from the repository root and send us the archive it creates:

```bash
./scripts/support-bundle.sh
```

It collects the logs of every container in the stack, including the sandboxes, and the state of the stack. If you start the stack with `-f` options, pass the same options to the script. Keys, secrets and passwords in the compose config are masked. Docker deletes the logs of a container when it removes the container, for example on `docker compose down` or an upgrade, so run the script before you do either.

### Learn More

- **Documentation**: [https://docs.openhands.dev/enterprise](https://docs.openhands.dev/enterprise)
- **Website**: [https://www.openhands.dev/enterprise](https://www.openhands.dev/enterprise)

## Contributing

> [!IMPORTANT]
> Contributions from outside, non-OpenHands maintainers are currently not accepted.

If you are interested in collaborating with us or contributing to OpenHands Enterprise, please reach out to discuss a Contributor License Agreement (CLA). You can contact us through our [website](https://www.openhands.dev/contact) or [Slack community](https://go.openhands.dev/slack).

## Development

See the [Development guide](./Development.md) for setup instructions, the repository layout, and development workflows. Python dependencies are managed with [uv](https://docs.astral.sh/uv/).
