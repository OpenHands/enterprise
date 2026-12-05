# PRD-224 validation handoff: named egress groups on Kubernetes sandboxes

For a separate validation worker on an AWS EKS test cluster with a DeepSeek LLM
configured. Use a disposable test deployment only. This handoff carries no
cluster, account or host details; use the ones you are given.

## What changed

- **runtime-api** (`OpenHands/runtime-api`, branch `agent/prd-224-egress-groups`):
  - `SANDBOX_EGRESS_GROUPS` catalog and `GET /api/egress-groups`.
  - `egress_group` on warm runtime configs, plus migration `ce5371a00001`.
  - Pod-template label `sandbox.openhands.dev/egress-group` (a reserved key).
  - Grouped starts are always fresh, with no warm pool.
- **Enterprise** (`OpenHands/enterprise`, branch `claude/sharp-turing-2f2rkb`):
  - Spec field, catalog proxy and super-admin form select.
  - Pre-allocation checks and a post-start verification.
  - Reuse rules.

Deploy runtime-api first. An Enterprise build against an older runtime-api
refuses grouped specs (409); ungrouped specs keep working.

## Setup (test deployment only)

1. Run the runtime-api migration (`alembic upgrade head`), then set
   `SANDBOX_EGRESS_GROUPS=group-a,group-b` on runtime-api.
2. Write your own NetworkPolicies that select
   `sandbox.openhands.dev/egress-group in (group-a, group-b)`. This change ships
   none.
3. As super admin, create these specs (Settings → Sandbox specs → Network):
   - `spec-a`: group `group-a`, warm instances 0.
   - `spec-b`: group `group-b`, warm instances 0.
   - `spec-open`: no group, warm instances ≥ 1.

## Checks

| # | Action | Expected |
|---|--------|----------|
| 1 | Start a conversation with `spec-a` | The new pod has label `group-a` from its first creation: `kubectl get pods -l sandbox.openhands.dev/egress-group=group-a --watch` shows it from `Pending`. The Deployment's `.spec.template.metadata.labels` contains it. The runtime-api log has no warm claim for it. |
| 2 | Same with `spec-b` | Label `group-b`; the policy for group B applies (try an allowed and a blocked host from the sandbox terminal). |
| 3 | Start with `spec-open` | Warm claim as before; the pod has no egress label. |
| 4 | Agent Profile pointing at `spec-a`; start a conversation from it | Same as check 1. It never reuses a running `spec-open` sandbox, even with grouping strategies that reuse. |
| 5 | Automation run using a grouped spec | Fresh labelled pod, same as check 1. |
| 6 | Second ungrouped conversation with a grouping strategy that reuses sandboxes while a grouped sandbox runs | It reuses only the ungrouped sandbox, never the grouped one. |
| 7 | Save a grouped spec with warm instances > 0, or with fuse S3 mount | Refused (422) with a clear message. Nothing is saved. |
| 8 | Save a spec naming a group not in the catalog (via API) | 422 from Enterprise, 400 from runtime-api directly. |
| 9 | Remove `group-a` from `SANDBOX_EGRESS_GROUPS`, restart runtime-api, start `spec-a` | Refused before any pod or Deployment is created (Enterprise 409, runtime-api 400). No unlabelled pod. |
| 10 | Set `RUNTIME_POD_LABELS` to include the egress label key | The key is dropped with a startup warning (as for other reserved labels); ungrouped pods stay unlabelled and grouped pods keep their config's group. |
| 11 | POST `/start` directly to runtime-api with `egress_group` in the body and an ungrouped config | Body value ignored; pod unlabelled. |
| 12 | Pause and resume a `spec-a` sandbox | Same Deployment scaled back; label still present. |
| 13 | Point Enterprise at a runtime-api without this change and start `spec-a` | 409 "does not support egress groups"; nothing allocated. |
| 14 | Set the Enterprise sandbox backend to Docker/process/E2B and pick a grouped spec | 409 before allocation. |

Record a screenshot of the form, the `kubectl get pod --show-labels` output (redact
names and hosts), and the HTTP status of each refusal. Do not attach raw logs.

## Unit tests prepared (not run in the authoring session)

runtime-api:
```bash
PYTHONPATH=. uv run pytest test/unit/test_egress_groups.py test/unit
```

Enterprise:
```bash
uv run pytest tests/unit/app_server/test_sandbox_egress_groups.py tests/unit/server/routes/test_warm_runtimes.py tests/unit/app_server
cd frontend && npm run test -- sandbox-spec-form
```

Also run the repo linters: `pre-commit run --config ./dev_config/python/.pre-commit-config.yaml --all-files`, plus `npm run lint` and `npm run build` in `frontend`.

## Known gaps

- The Helm chart does not yet pass `SANDBOX_EGRESS_GROUPS` to runtime-api. The
  operator sets the variable through the existing env overrides.
- An explicit `sandbox_id` on conversation start is not checked against the
  group: the caller picked that sandbox.
- Downgrading runtime-api after grouped specs exist hides their groups.
  Enterprise's post-start check still refuses a grouped start whose answer lacks
  the group, but the specs list as ungrouped until runtime-api is upgraded again.
