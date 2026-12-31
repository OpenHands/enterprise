# Move from the runtime API to OpenSandbox

Both run side by side during the move. New sandboxes start on OpenSandbox, and each
old one stays on the runtime API until it is deleted. No sandbox is moved from one to
the other, and people can keep using their old conversations.

## Before you start

Set up OpenSandbox as described under "OpenSandbox backend" in
[`openhands/app_server/sandbox/README.md`](../openhands/app_server/sandbox/README.md).
The app's background worker has to run, because it builds the templates.

Stay on the runtime API if you need one of these. OpenSandbox does not support them:

| Feature | On OpenSandbox |
| --- | --- |
| Egress groups | Sandboxes have no egress limits. See the warning below |
| Workspace archive | Workspaces are not archived when a conversation is deleted |
| Brokered GitLab access | Conversations that need it do not start |
| Customer LLM gateway | Conversations that need it do not start |

**Egress groups:** the app refuses to start an Agent Profile whose sandbox spec has an
egress group. It does not refuse an organization's default sandbox spec: those
sandboxes start from OpenSandbox's default spec, without the limits. It also accepts an
OpenSandbox spec that has the same name as a spec with an egress group.

## 1. Add OpenSandbox next to the runtime API

Add the `OPENSANDBOX_*` settings and:

```bash
RUNTIME=remote
ADDITIONAL_RUNTIMES=opensandbox
```

Every new sandbox still starts on the runtime API.

## 2. Create the sandbox specs

Open **Super Admin > Sandboxes**. The page has a tab for each provider.

On the **OpenSandbox** tab, create a spec for each runtime API spec that people use,
with the same name. Organization defaults, Agent Profiles and access rules refer to a
spec by its name, so they then apply to the new spec. Without a spec of that name, a
conversation starts from the spec `default`.

Wait until each spec shows **Ready**. The app has then built its template and started a
test sandbox from it. OpenSandbox pulls private images with the registry credentials
from its own configuration.

## 3. Switch

```bash
RUNTIME=opensandbox
ADDITIONAL_RUNTIMES=remote
```

Unset `OH_SANDBOX_SPEC_KIND` if you set it. Keep the runtime API's settings, such as
`SANDBOX_REMOTE_RUNTIME_API_URL` and `SANDBOX_API_KEY`.

Then check that:

- a new conversation starts, and works again after a pause
- a conversation from before the switch still opens and resumes

To go back, swap the two values again and restore `OH_SANDBOX_SPEC_KIND`. Sandboxes on
OpenSandbox then keep working in the same way.

## 4. Turn off the runtime API

**Super Admin > Sandboxes** shows how many sandboxes the runtime API still has. When you
no longer need them, remove `remote` from `ADDITIONAL_RUNTIMES`. Conversations that still
had a sandbox there then show as archived.
